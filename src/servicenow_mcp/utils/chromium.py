"""Chromium presence probe for browser auth.

Centralizes the "is Playwright Chromium installed?" check so the MCP server,
the auth manager, and the sn_health tool all answer the same question without
duplicating logic. Returns user-facing instructions (with the exact install
command) — the caller decides where to surface them.
"""

from __future__ import annotations

import gc
import logging
import os
from typing import Optional, Tuple

from servicenow_mcp.utils.login_browser import (
    BrowserConfigError,
    browser_engine,
    selected_browser,
)

logger = logging.getLogger(__name__)


_MISSING_HINT = (
    "Playwright Chromium browser is not installed (browser auth will fail "
    "on the next tool call). Run this once:\n"
    "  uvx --with playwright playwright install chromium\n"
    "Then retry. To prevent this from recurring after a Playwright release, "
    "pin both packages in your MCP client config:\n"
    '  args = ["--with", "playwright==<version>", '
    '"--from", "mfa-servicenow-mcp==<version>", "servicenow-mcp"]'
)


def check_chromium_install_hint() -> Optional[str]:
    """Install instructions when Chromium is PROVEN missing, else None.

    None is not "ready": the probe may also have been undetermined. Callers that
    report a state (sn_health) use :func:`chromium_status`."""
    state, detail = chromium_status()
    return detail if state == "missing" else None


def chromium_status() -> Tuple[str, Optional[str]]:
    """("ready" | "missing" | "undetermined", hint-or-reason).

    "ready" only when the binary Playwright will launch exists on disk. It used to
    be "the probe did not complain": ``executable_path`` returns the EXPECTED path
    whether or not the file is there, and a timed-out or failed probe returned the
    same None — so sn_health said "chromium: ready" on a machine with no Chromium
    while the login on the next call failed with "binary missing".

    Browser auth requires a Playwright Chromium binary. When it is missing the
    exact install command goes out through every user-visible channel (MCP
    `instructions` + sn_health), so the LLM can guide the user immediately.
    """
    try:
        browser = selected_browser()
        if not browser.playwright_build:
            browser.find_executable()
    except BrowserConfigError as exc:
        return "missing", str(exc)

    try:
        import playwright.sync_api  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return (
            "missing",
            "Playwright Python package is missing. Run the server with "
            "`uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp …` "
            "or install it manually (`pip install playwright`).",
        )

    if not browser.playwright_build:
        return "ready", None  # its executable was found above

    # The Sync API cannot run on a thread that already has a RUNNING asyncio
    # loop — MCP dispatches tools on the event-loop thread (see server.py), so a
    # naive sync_playwright() here always raised "using Playwright Sync API
    # inside the asyncio loop" → the probe silently no-op'd and never caught a
    # missing/mismatched Chromium. Offload to a worker thread when a loop is
    # live (mirrors auth_manager._try_restore_browser_session).
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        import threading

        holder: dict = {}

        def _run() -> None:
            try:
                holder["result"] = _probe_chromium()
            except BaseException as exc:  # noqa: BLE001
                holder["exc"] = exc

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=30)
        if t.is_alive():
            return "undetermined", "Chromium probe did not finish within 30s"
        if "exc" in holder:
            logger.debug("Chromium probe thread failed: %s", holder.get("exc"))
            return "undetermined", f"Chromium probe failed: {holder['exc']}"
        return holder["result"]

    return _probe_chromium()


class _PlaywrightTeardownNoise(logging.Filter):
    """Drop the two ERROR lines Playwright's own shutdown emits, and nothing else.

    Reproduced in isolation: ``check_chromium_install_hint()`` on its own, with
    no server and no browser, prints

        asyncio - ERROR - Task was destroyed but it is pending!
        task: <Task cancelling ... coro=<Connection.run.<locals>.init() ...>>
        asyncio - ERROR - Future exception was never retrieved
        future: <Future finished exception=TargetClosedError(...)>

    every time. It comes from inside ``sync_playwright().stop()``: the driver
    cancels its connection task and closes the loop before the cancellation
    finishes. The probe still returns the right answer — nothing is broken, and
    nothing is being hidden from the person running this.

    Measured over seven days of real sessions: 248 of these, at ERROR, in logs
    that are read to find what went wrong. That is the actual cost — a log where
    ERROR is usually noise is a log where a real ERROR gets skipped, which is how
    the dead progress channel survived two days.

    Two things keep this from being a signal killer. It is installed ONLY around
    the probe call (see :func:`_probe_chromium`), so asyncio is unfiltered for
    the entire life of the server. And it matches on the Playwright evidence in
    the record, not just the asyncio wording — an unrelated destroyed task or
    unretrieved exception in the same instant still gets through. If Playwright
    changes the wording, the noise comes back and is visible again; nothing is
    lost either way.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001 - a record we cannot read is not ours to drop
            return True
        if "Task was destroyed but it is pending" in text:
            return "playwright" not in text.lower()
        if "Future exception was never retrieved" in text:
            return "TargetClosedError" not in text
        return True


def _probe_chromium() -> Tuple[str, Optional[str]]:
    """Actually open Playwright and check the Chromium binary. MUST run on a
    thread with NO running asyncio loop (the Sync API requirement)."""
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    # Scoped to this call and removed in `finally`, including on the error
    # paths below — a filter left behind on the asyncio logger would outlive its
    # justification and start hiding things it was never meant to see.
    asyncio_logger = logging.getLogger("asyncio")
    noise_filter = _PlaywrightTeardownNoise()
    asyncio_logger.addFilter(noise_filter)
    try:
        return _probe_chromium_unfiltered(sync_playwright)
    finally:
        # `Task was destroyed` is emitted from `Task.__del__`, so it fires when
        # the driver's objects are COLLECTED — which is after `stop()` returns
        # and, without this, after the filter has already been taken down. The
        # first attempt removed the filter in `finally` and the noise still came
        # out, in exactly the same place. Collecting here brings the __del__s
        # forward into the window the filter covers, which is the only way to
        # scope this narrowly rather than leaving a filter on asyncio for the
        # life of the process.
        gc.collect()
        asyncio_logger.removeFilter(noise_filter)


def _probe_chromium_unfiltered(sync_playwright) -> Tuple[str, Optional[str]]:  # type: ignore[no-untyped-def]
    try:
        with sync_playwright() as pw:
            path = browser_engine(pw).executable_path
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "executable" in msg or "browser" in msg or "doesn't exist" in msg:
            return "missing", _MISSING_HINT
        logger.debug("Chromium probe raised non-binary error: %s", exc)
        return "undetermined", f"Chromium probe failed: {exc}"
    # executable_path is where Playwright WILL look, not proof anything is there.
    if not path or not os.path.exists(path):
        return "missing", _MISSING_HINT
    return "ready", None
