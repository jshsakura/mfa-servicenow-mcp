"""Run sync-Playwright work off the MCP event-loop thread.

The Playwright Sync API refuses to start on a thread that already has a
RUNNING asyncio loop, and MCP dispatches tool calls on exactly that thread.
``utils/chromium.py`` documents the same trap: a naive ``sync_playwright()``
raised "using Playwright Sync API inside the asyncio loop" and the caller
silently no-op'd. Every Playwright entry point in this package funnels
through :func:`run_off_loop` so no caller has to remember the rule.

The off-loop side is ONE long-lived worker thread, not a thread per call.
Sync-Playwright objects are bound to the thread that created them, so a
persistent CDP connection is only possible if every job runs on the same
thread — and that persistence is the point: the per-call model spawned a
Playwright driver subprocess and a fresh CDP websocket for every single
tool call (up to five in one ``open_debug_window``). The worker owns the
driver and a per-endpoint browser cache (:func:`cdp_browser`); a job that
overruns its budget poisons the worker, which tears its state down and is
replaced on the next call — a hung page can slow one call, never wedge the
connection cache into a lying state.

When the caller's thread has no running loop (CLI, tests) jobs run inline
and :func:`cdp_browser` is transient (connect, yield, close) — caching
would pin thread-affine objects to whichever thread happened to call first.
"""

import asyncio
import logging
import queue
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# A CDP attach + read should take well under a second on localhost. The cap
# exists so a hung browser surfaces as a clear error instead of wedging the
# MCP request forever.
DEFAULT_OFFLOAD_TIMEOUT_S = 120.0


class PlaywrightUnavailable(RuntimeError):
    """Playwright is not importable in this interpreter."""


def require_playwright() -> None:
    """Raise :class:`PlaywrightUnavailable` with an actionable message."""
    try:
        import playwright.sync_api  # type: ignore[import-not-found]  # noqa: F401
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise PlaywrightUnavailable(
            "Playwright is not installed in this interpreter. Run the server with "
            "`uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp ...` "
            "or install it manually (`pip install playwright`)."
        ) from exc


class _BrowserWorker:
    """One thread that owns the Playwright driver and every CDP connection.

    Jobs are executed strictly in submission order. ``poison()`` marks the
    worker unusable: the loop tears down its Playwright state after the
    current job (if that job ever returns) and exits; the module spawns a
    fresh worker for the next call. A worker abandoned mid-hang leaks its
    thread exactly as the old per-call model leaked an abandoned thread —
    but never leaks a half-dead connection into a future call.
    """

    def __init__(self) -> None:
        self._jobs: "queue.Queue[Any]" = queue.Queue()
        self._poisoned = threading.Event()
        self._pw: Any = None
        self._browsers: Dict[str, Any] = {}
        self._thread = threading.Thread(target=self._loop, name="sn-debug-browser", daemon=True)
        self._thread.start()

    # -- caller side ---------------------------------------------------------

    def submit(self, fn: Callable[[], T], timeout_s: float) -> T:
        holder: dict[str, Any] = {}
        done = threading.Event()
        self._jobs.put((fn, holder, done))
        if not done.wait(timeout=timeout_s):
            self.poison()
            raise TimeoutError(
                f"Debug browser operation did not finish within {timeout_s:.0f}s. "
                "The window may be blocked on a dialog or an unresponsive page."
            )
        if "error" in holder:
            raise holder["error"]
        return holder["result"]  # type: ignore[no-any-return]

    def poison(self) -> None:
        self._poisoned.set()
        # Wake the loop if it is idle so teardown does not wait for a next job.
        self._jobs.put(None)

    @property
    def usable(self) -> bool:
        return self._thread.is_alive() and not self._poisoned.is_set()

    # -- worker side ---------------------------------------------------------

    def _loop(self) -> None:
        _WORKER_LOCAL.worker = self
        try:
            while True:
                job = self._jobs.get()
                if job is None or self._poisoned.is_set():
                    break
                fn, holder, done = job
                try:
                    holder["result"] = fn()
                except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                    holder["error"] = exc
                finally:
                    done.set()
                if self._poisoned.is_set():
                    break
        finally:
            self._teardown()

    def ensure_pw(self) -> Any:
        """The worker's one started Playwright driver, started on first use.

        Live-verified constraint: starting the sync driver parks a running
        asyncio loop on this thread, after which a second ``sync_playwright()``
        HERE refuses with "inside the asyncio loop". So the worker owns exactly
        one driver and everything on this thread must go through it — see
        :func:`playwright_session`.
        """
        if self._pw is None:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

            self._pw = sync_playwright().start()
        return self._pw

    def get_browser(self, endpoint: str) -> Any:
        """Return a live cached connection to ``endpoint``, or connect fresh.

        Revalidation asks the WINDOW, not the handle. Live-measured:
        ``is_connected()`` stayed True and ``contexts``/``pages`` served the
        old tab list after the window was killed — the sync driver's loop is
        parked between calls, so the disconnect event sits unprocessed and the
        local mirror answers for a dead browser. So a cached entry is handed
        out only after a raw HTTP probe of the endpoint itself (~1ms on
        loopback); a dead one is invalidated and the reconnect raises a real
        connect error instead of a stale success. Dead entries for OTHER
        endpoints are swept by ``is_connected()`` opportunistically — that
        check is free and false-negative-safe there (a swept-late handle is
        re-probed here before reuse anyway).
        """
        for key in [k for k, b in self._browsers.items() if not _is_connected(b)]:
            self._invalidate(key)
        cached = self._browsers.get(endpoint)
        if cached is not None:
            if _endpoint_alive(endpoint):
                return cached
            self._invalidate(endpoint)
        browser = leave_dialogs_to_their_owner(self.ensure_pw().chromium.connect_over_cdp(endpoint))
        self._browsers[endpoint] = browser
        return browser

    def _invalidate(self, endpoint: str) -> None:
        browser = self._browsers.pop(endpoint, None)
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - already dead is fine
                pass

    def _teardown(self) -> None:
        for endpoint in list(self._browsers):
            self._invalidate(endpoint)
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001 - best-effort shutdown
                pass
            self._pw = None


_HELD_DIALOG = "_mcp_held_dialog"
_FORGETS_ON_NAVIGATION = "_mcp_forgets_dialog"
# Long enough for a busy page to run one trivial script; a page held by a
# dialog never runs it (measured: blocked for as long as the dialog is up).
_SCRIPT_PROBE_MS = 1_500


def _forget_dialog(page: Any) -> None:
    try:
        setattr(page, _HELD_DIALOG, None)
    except Exception:  # noqa: BLE001
        pass


def _forget_if_main(page: Any, frame: Any) -> None:
    # Only the page's own navigation ends its dialog; an iframe finishing its
    # load says nothing about what is open on top of the page.
    try:
        if frame.parent_frame is None:
            _forget_dialog(page)
    except Exception:  # noqa: BLE001
        pass


def _leave_dialog(dialog: Any) -> None:
    """Hold a dialog this connection did not raise: neither accept nor dismiss.

    It is remembered on its page, so a caller that finds the page blocked can
    say what is blocking it instead of waiting on it. A navigation ends any
    dialog, so it also ends the memory of one.
    """
    try:
        page = dialog.page
        if page is not None:
            setattr(page, _HELD_DIALOG, dialog)
            if not getattr(page, _FORGETS_ON_NAVIGATION, False):
                setattr(page, _FORGETS_ON_NAVIGATION, True)
                page.on("framenavigated", lambda frame: _forget_if_main(page, frame))
    except Exception as exc:  # noqa: BLE001 - remembering is a courtesy
        logger.debug("Could not remember a held dialog: %s", exc)


def dialog_seen_on(page: Any) -> bool:
    """Did this connection see a dialog open on the page since it last ran scripts?"""
    return getattr(page, _HELD_DIALOG, None) is not None


def scripts_run(page: Any, timeout_ms: float = _SCRIPT_PROBE_MS) -> Optional[bool]:
    """Did a no-op script run in time? None when the page could not be asked."""
    try:
        page.wait_for_function("true", timeout=max(1, int(timeout_ms)))
        return True
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "TimeoutError":
            return False
        # Closed or detached: not a dialog, and the caller's own reads say so.
        return None


def blocking_dialog(page: Any, *, patience_ms: float = 0) -> Optional[Dict[str, Any]]:
    """What holds this page's scripts, or None if they run.

    A native alert/confirm/prompt stops the page: every evaluate waits on it,
    unbounded (measured), so a login that reads the page first times out and
    blames the page. A bounded no-op script tells the two apart without
    touching the dialog.

    Returns ``{"type", "message", "dialog"}`` only for a dialog this
    connection saw open on a page that is not running scripts now. A page that
    is merely slow (a redirect chain, a heavy load) has no such dialog and gets
    ``patience_ms`` more to answer; only after that is it ``{"type":
    "unknown"}``: blocked, by something this connection did not see open.
    """
    ran = scripts_run(page, _SCRIPT_PROBE_MS)
    if ran is False and getattr(page, _HELD_DIALOG, None) is None and patience_ms > 0:
        ran = scripts_run(page, patience_ms)
    if ran is not False:
        if ran:
            # Scripts run, so whatever was held has been answered since.
            _forget_dialog(page)
        return None
    held = getattr(page, _HELD_DIALOG, None)
    if held is None:
        return {"type": "unknown"}
    return {
        "type": str(getattr(held, "type", "") or "unknown"),
        "message": str(getattr(held, "message", "") or "")[:200],
        "dialog": held,
    }


def leave_dialogs_to_their_owner(browser: Any) -> Any:
    """Stop this connection from cancelling dialogs that belong to someone else.

    Playwright cancels any confirm() its connection has no listener for, on
    the driver, at once. Every session sharing the window keeps a warm
    connection, so a confirm that one act was about to accept was already
    cancelled by an idle neighbour: measured live 12 of 12 with a second
    connection, and the action ("Review 단계로 전환하시겠습니까?") silently
    did not happen. A listener that does nothing turns that off: the acting
    connection accepts (6 of 6), and with nobody acting the dialog stays up
    for the person at the window, as it would with no automation attached.
    """
    for context in list(getattr(browser, "contexts", None) or []):
        try:
            context.on("dialog", _leave_dialog)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not hold dialogs on a context: %s", exc)
    return browser


def _is_connected(browser: Any) -> bool:
    try:
        return bool(browser.is_connected())
    except Exception:  # noqa: BLE001 - a handle that cannot answer is dead
        return False


def _endpoint_alive(endpoint: str) -> bool:
    """Ask the DevTools HTTP endpoint itself — never the cached mirror."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"{endpoint}/json/version", timeout=1.0):
            return True
    except Exception:  # noqa: BLE001 - refused/timeout/reset all mean dead
        return False


_WORKER_LOCAL = threading.local()
_worker: Optional[_BrowserWorker] = None
_worker_lock = threading.Lock()


def _get_worker() -> _BrowserWorker:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.usable:
            _worker = _BrowserWorker()
        return _worker


def _reset_worker_for_tests() -> None:
    """Discard the shared worker (tests only)."""
    global _worker
    with _worker_lock:
        if _worker is not None:
            _worker.poison()
            _worker = None


def run_off_loop(fn: Callable[[], T], *, timeout_s: float = DEFAULT_OFFLOAD_TIMEOUT_S) -> T:
    """Call ``fn`` on the persistent worker thread and return its result.

    When the caller's thread has no live loop (CLI, tests) ``fn`` runs inline —
    spawning a thread there would only add latency. Exceptions propagate to the
    caller either way, so error handling is identical on both paths.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is None or not loop.is_running():
        return fn()

    return _get_worker().submit(fn, timeout_s)


@contextmanager
def playwright_session() -> Iterator[Any]:
    """Yield a usable Playwright driver on whichever thread this runs.

    On the worker thread this MUST be the worker's own started driver: its
    sync API parks a running asyncio loop on the thread, and a second
    ``sync_playwright()`` there refuses with "inside the asyncio loop" —
    found live, not in CI (mock drivers nest happily). Off the worker it is
    the old transient context manager.
    """
    worker = getattr(_WORKER_LOCAL, "worker", None)
    if worker is not None:
        yield worker.ensure_pw()
        return

    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    with sync_playwright() as pw:
        yield pw


@contextmanager
def cdp_browser(endpoint: str) -> Iterator[Any]:
    """Yield a CDP-connected browser for ``endpoint``.

    On the worker thread this is the warm cached connection — NOT closed on
    exit, so the next call skips driver spawn and websocket setup entirely.
    Any exception from the body invalidates the cache entry: one reconnect is
    cheaper than ever answering through a connection that just failed.

    Off the worker (inline path) it is transient: connect, yield, close —
    byte-for-byte the old per-call behavior.
    """
    worker = getattr(_WORKER_LOCAL, "worker", None)
    if worker is not None:
        browser = worker.get_browser(endpoint)
        try:
            yield browser
        except BaseException:
            worker._invalidate(endpoint)
            raise
        return

    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    with sync_playwright() as pw:
        browser = leave_dialogs_to_their_owner(pw.chromium.connect_over_cdp(endpoint))
        try:
            yield browser
        finally:
            # Disconnects from the window; does not close it (Playwright: a
            # connected browser is disconnected, a launched one is closed).
            browser.close()
