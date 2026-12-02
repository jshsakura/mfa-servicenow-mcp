"""One login window per tool call.

Measured: ONE sn_health(deep=True) call opened the MFA window three times. The
base probe caught the walked-away login; each later request in the same call
re-entered get_headers, waited out the 15s cooldown and opened another window
(~5 min each) while the client had already given up on the call.

Pinned here:
- a closed / walked-away window in a call is never followed by a second window
  inside that same call — restore and login are not even attempted;
- the NEXT call opens exactly one window (the cancellation message tells the
  model to do that, so the two must not fight);
- a sibling's fresh session on disk is still picked up inside the same call;
- with no scope (background thread, direct library use) nothing changes;
- the MCP tools/call handler opens a fresh scope per call.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from servicenow_mcp.auth._login_call_scope import (
    carry_call_scope,
    login_call_scope,
    login_cancelled_this_call,
    note_login_cancelled,
)
from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import AuthConfig, AuthType, BrowserAuthConfig

_WALK_AWAY = ValueError(
    "Timed out waiting for manual browser login/MFA completion. "
    "Increase SERVICENOW_BROWSER_TIMEOUT and try again."
)


def _browser_manager(profile_label=None) -> AuthManager:
    cfg = AuthConfig(
        type=AuthType.BROWSER,
        browser=BrowserAuthConfig(headless=False, timeout_seconds=10, session_ttl_minutes=30),
    )
    with (
        patch.object(AuthManager, "_ensure_playwright_ready"),
        patch.object(AuthManager, "_load_session_from_disk"),
    ):
        mgr = AuthManager(cfg, "https://test.service-now.com", profile_label=profile_label)
    mgr._browser_cookie_header = None
    mgr._browser_cookie_expires_at = None
    mgr._browser_login_in_progress = False
    mgr._browser_reauth_failure_count = 0
    return mgr


def _get_headers_twice(mgr, *, reload_second=False):
    """Two requests in a row; the first login window is walked away from."""
    errors = []
    reload_results = iter([False, False, reload_second, reload_second])
    with (
        patch.object(mgr, "_try_restore_browser_session", return_value=False) as restore,
        patch.object(mgr, "_acquire_login_lock", return_value=True),
        patch.object(mgr, "_can_attempt_browser_reauth", return_value=True),
        patch.object(mgr, "_login_with_browser", side_effect=_WALK_AWAY) as login,
        patch.object(mgr, "_release_login_lock"),
        patch.object(mgr, "_mark_browser_reauth_attempt"),
        patch.object(mgr, "_reload_session_from_disk", side_effect=lambda: next(reload_results)),
        patch.object(mgr, "_is_browser_session_valid", return_value=True),
    ):
        for _ in range(2):
            try:
                errors.append(("ok", mgr.get_headers()))
            except ValueError as exc:
                errors.append(("error", str(exc)))
    return errors, restore, login


class TestOneWindowPerCall:
    def test_second_request_in_same_call_does_not_reopen(self):
        mgr = _browser_manager()
        with login_call_scope():
            outcomes, restore, login = _get_headers_twice(mgr)
        assert [kind for kind, _ in outcomes] == ["error", "error"]
        assert all("LOGIN_CANCELLED_BY_USER" in msg for _, msg in outcomes)
        assert login.call_count == 1
        assert restore.call_count == 1

    def test_next_call_opens_exactly_one_window(self):
        mgr = _browser_manager()
        with login_call_scope():
            _get_headers_twice(mgr)
        with login_call_scope():
            outcomes, _restore, login = _get_headers_twice(mgr)
        assert login.call_count == 1
        assert all("LOGIN_CANCELLED_BY_USER" in msg for _, msg in outcomes)

    def test_sibling_session_on_disk_still_wins_in_same_call(self):
        mgr = _browser_manager()

        def _adopt():
            mgr._browser_cookie_header = "glide_user_activity=abc"
            mgr._browser_cookie_expires_at = None
            return True

        with login_call_scope():
            outcomes, _restore, login = _get_headers_twice(mgr)
            # Another terminal finishes the login; this call may use it.
            with (
                patch.object(mgr, "_reload_session_from_disk", side_effect=_adopt),
                patch.object(mgr, "_is_browser_session_expired", return_value=False),
                patch.object(mgr, "_is_browser_session_valid", return_value=True),
                patch.object(mgr, "_maybe_adopt_sibling_session_update"),
            ):
                mgr._browser_cookie_header = None
                headers = mgr.get_headers()
        assert login.call_count == 1
        assert isinstance(headers, dict)

    def test_another_profile_on_the_same_host_still_gets_its_window(self):
        # Two profiles on one host are two logins; a walk-away on one says
        # nothing about the other, and its message names the wrong profile.
        first = _browser_manager(profile_label="dev_a")
        second = _browser_manager(profile_label="dev_b")
        with login_call_scope():
            _get_headers_twice(first)
            _outcomes, _restore, login = _get_headers_twice(second)
        assert login.call_count == 1

    def test_without_a_scope_behaviour_is_unchanged(self):
        mgr = _browser_manager()
        outcomes, _restore, login = _get_headers_twice(mgr)
        assert login.call_count == 2
        assert login_cancelled_this_call(mgr._instance_profile_label()) is None
        assert all("LOGIN_CANCELLED_BY_USER" in msg for _, msg in outcomes)


class TestScopeIsPerCall:
    def test_note_outside_a_scope_is_dropped(self):
        note_login_cancelled("https://a", "x")
        assert login_cancelled_this_call("https://a") is None

    def test_scope_is_cleared_on_exit(self):
        with login_call_scope():
            note_login_cancelled("https://a", "x")
            assert login_cancelled_this_call("https://a") == "x"
        assert login_cancelled_this_call("https://a") is None

    def test_a_walk_away_on_one_instance_does_not_refuse_another(self):
        # compare_instances reads two instances in one call.
        with login_call_scope():
            note_login_cancelled("https://a", "walked away from a")
            assert login_cancelled_this_call("https://b") is None

    def test_a_pool_worker_shares_the_calling_scope(self):
        """A ThreadPoolExecutor worker does not inherit context; without carrying
        the scope a walk-away in one worker let every other worker reopen."""
        from concurrent.futures import ThreadPoolExecutor

        def worker(i):
            if i == 0:
                note_login_cancelled("https://a", "walked away")
            return login_cancelled_this_call("https://a")

        with login_call_scope():
            with ThreadPoolExecutor(max_workers=1) as pool:
                seen = list(pool.map(carry_call_scope(worker), range(3)))
            assert login_cancelled_this_call("https://a") == "walked away"
        assert seen == ["walked away"] * 3

    def test_without_a_scope_carry_is_a_no_op(self):
        def fn():
            return 1

        assert carry_call_scope(fn) is fn

    def test_tools_call_handler_opens_a_fresh_scope_per_call(self):
        from servicenow_mcp.server import ServiceNowMCP

        seen = []

        async def _impl(name, arguments):
            seen.append(login_cancelled_this_call("https://a"))
            note_login_cancelled("https://a", "walked away")
            return []

        server = ServiceNowMCP.__new__(ServiceNowMCP)
        server._list_tools_impl = AsyncMock(return_value=[])
        server._call_tool_impl = _impl
        params = SimpleNamespace(name="sn_health", arguments={})

        async def _two_calls():
            await server._on_call_tool(MagicMock(), params)
            await server._on_call_tool(MagicMock(), params)

        asyncio.run(_two_calls())
        # Each call starts clean: the first call's cancellation never leaks.
        assert seen == [None, None]
        assert login_cancelled_this_call("https://a") is None


def test_every_thread_pool_in_the_package_carries_the_call_scope():
    """Pinned statically: a new pool that submits bare work re-opens the
    one-window-per-call hole in every worker it starts.

    Every file is scanned — not only those naming ThreadPoolExecutor: the shared
    page executor is reached through _get_page_executor() from other modules,
    and two bare submissions hid in a file that only imported as_completed.
    """
    import re
    from pathlib import Path

    import servicenow_mcp

    root = Path(servicenow_mcp.__file__).parent
    submit = re.compile(
        r"\b(?:\w*pool|\w*executor|_get_page_executor\(\))\.(?:submit|map)\(\s*([A-Za-z_][\w.]*)"
    )
    bare = []
    for path in root.rglob("*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            code = line.split("#", 1)[0]
            call = submit.search(code)
            if not call or "carry_call_scope" in code:
                continue
            # A name bound from carry_call_scope on the line before is fine.
            previous = lines[number - 2] if number > 1 else ""
            if f"{call.group(1)} = carry_call_scope(" not in previous:
                bare.append(f"{path.relative_to(root)}:{number}")
    assert bare == [], f"pool work submitted without carry_call_scope: {bare}"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
        yield
