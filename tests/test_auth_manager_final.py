"""
Final coverage tests for auth_manager.py — targeting the remaining uncovered lines.

Lines missed (from coverage report):
362, 415, 494-495, 498-499, 601-602, 835, 837, 839, 847-852, 862, 864,
906, 908, 1427-1463, 1489-1811, 1842-1843, 1896, 2004-2022
"""

import asyncio
import json
import os
import threading
import time
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
import requests

from servicenow_mcp.auth.auth_manager import (
    PASSWORD_SELECTORS,
    SUBMIT_SELECTORS,
    USERNAME_SELECTORS,
    AuthManager,
)
from servicenow_mcp.utils.config import AuthConfig, AuthType, BrowserAuthConfig


def _make_browser_manager(
    instance_url: str = "https://example.service-now.com",
    session_ttl_minutes: int = 30,
    headless: bool = True,
) -> AuthManager:
    cfg = AuthConfig(
        type=AuthType.BROWSER,
        browser=BrowserAuthConfig(
            headless=headless,
            timeout_seconds=10,
            session_ttl_minutes=session_ttl_minutes,
        ),
    )
    with (
        patch.object(AuthManager, "_ensure_playwright_ready"),
        patch.object(AuthManager, "_load_session_from_disk"),
    ):
        manager = AuthManager(cfg, instance_url)
    return manager


# ===========================================================================
# Line 362: _ensure_playwright_ready — browser probe opens and closes
# ===========================================================================


class TestEnsurePlaywrightReadyProbeClose:
    def test_browser_probe_success_closes(self):
        """When browser opens successfully, it is probed then closed."""
        mock_browser = MagicMock()
        mock_pw = MagicMock()
        mock_pw.chromium.launch.return_value = mock_browser

        mock_sync_pw = MagicMock()
        mock_sync_pw.__enter__ = MagicMock(return_value=mock_pw)
        mock_sync_pw.__exit__ = MagicMock(return_value=False)

        real_import = __import__

        def _mock_import(name, *args, **kwargs):
            if name == "playwright.sync_api" or (
                name == "playwright" and args and "sync_api" in str(args)
            ):
                mod = MagicMock()
                mod.sync_playwright = MagicMock(return_value=mock_sync_pw)
                return mod
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_mock_import):
            AuthManager._ensure_playwright_ready()

        mock_browser.close.assert_called_once()


# ===========================================================================
# Line 415: _get_default_user_data_dir with browser username
# ===========================================================================


class TestDefaultUserDataDirBrowserUsername:
    def test_browser_username_in_profile_dir(self):
        cfg = AuthConfig(
            type=AuthType.BROWSER,
            browser=BrowserAuthConfig(username="admin@example.com", timeout_seconds=10),
        )
        with (
            patch.object(AuthManager, "_ensure_playwright_ready"),
            patch.object(AuthManager, "_load_session_from_disk"),
        ):
            mgr = AuthManager(cfg, "https://myinst.service-now.com")
        result = mgr._get_default_user_data_dir()
        assert "admin_at_example_com" in result
        assert "profile_" in result


# ===========================================================================
# Lines 494-495, 498-499: _wait_for_other_login — disk load paths
# ===========================================================================


class TestWaitForOtherLoginDiskPaths:
    def test_lock_released_disk_load_succeeds(self, tmp_path):
        """After lock released, _load_session_from_disk returns valid session."""
        mgr = _make_browser_manager()
        mgr._login_lock_path = str(tmp_path / "test.lock")

        # Lock exists initially but will be removed (simulating other process releasing)
        lock_data = {"pid": os.getpid(), "timestamp": time.time()}
        with open(mgr._login_lock_path, "w") as f:
            json.dump(lock_data, f)

        # First call: _reload returns False, then lock released
        # _load_session_from_disk sets cookie (not expired)
        reload_count = {"n": 0}

        def _mock_reload():
            reload_count["n"] += 1
            return False

        def _mock_load():
            # Set cookie after lock released
            mgr._browser_cookie_header = "other=cookie"
            mgr._browser_cookie_expires_at = time.time() + 600

        def _mock_sleep(seconds):
            # Remove lock file to simulate release
            if os.path.exists(mgr._login_lock_path):
                os.remove(mgr._login_lock_path)

        def _mock_expired():
            return False

        with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
            with patch.object(mgr, "_load_session_from_disk", side_effect=_mock_load):
                with patch.object(mgr, "_is_browser_session_expired", side_effect=_mock_expired):
                    with patch(
                        "servicenow_mcp.auth.auth_manager.time.sleep", side_effect=_mock_sleep
                    ):
                        result = mgr._wait_for_other_login(timeout=5)

        assert result is True

    def test_lock_held_fresh_session_on_disk(self, tmp_path):
        """Lock still held but fresh session appeared on disk."""
        mgr = _make_browser_manager()
        mgr._login_lock_path = str(tmp_path / "test.lock")

        # Lock file stays present (other process still has it)
        lock_data = {"pid": 99999999, "timestamp": time.time()}
        with open(mgr._login_lock_path, "w") as f:
            json.dump(lock_data, f)

        reload_count = {"n": 0}

        def _mock_reload():
            reload_count["n"] += 1
            if reload_count["n"] >= 1:
                mgr._browser_cookie_header = "fresh=cookie"
                mgr._browser_cookie_expires_at = time.time() + 600
                return True
            return False

        with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                result = mgr._wait_for_other_login(timeout=2)

        assert result is True


# ===========================================================================
# Line 601-602: _load_session_from_disk — exception handler
# ===========================================================================


class TestLoadSessionFromDiskException:
    def test_corrupt_json_logs_warning(self, tmp_path):
        mgr = _make_browser_manager()
        mgr._session_cache_path = str(tmp_path / "session.json")

        with open(mgr._session_cache_path, "w") as f:
            f.write("{corrupt json!!!")

        mgr._load_session_from_disk()
        assert mgr._browser_cookie_header is None


# ===========================================================================
# Lines 835, 837, 839: get_headers — another thread completed, session not available
# ===========================================================================


class TestGetHeadersAnotherThreadNoSession:
    def test_another_thread_completed_but_no_session(self):
        """Another thread completed login but no cookie set — raises ValueError."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        mock_lock = MagicMock()
        acquired = {"count": 0}

        def _mock_acquire(blocking=False, timeout=-1):
            acquired["count"] += 1
            if acquired["count"] == 1:
                return False  # First call: another thread has lock
            return True

        mock_lock.acquire = _mock_acquire
        mock_lock.release = MagicMock()
        mgr._browser_login_lock = mock_lock

        with pytest.raises(
            ValueError,
            match="Browser login completed in another thread but session is not available",
        ):
            mgr.get_headers()


# ===========================================================================
# Lines 847-852: get_headers — double-check after lock, session valid
# ===========================================================================


class TestGetHeadersDoubleCheckAfterLock:
    def test_double_check_session_valid_after_lock(self):
        """After acquiring lock, double-check finds valid session from another thread."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None
        mgr._browser_user_agent = "TestUA"
        mgr._browser_session_token = "tok123"

        mock_lock = MagicMock()
        acquired = {"count": 0}

        def _mock_acquire(blocking=False, timeout=-1):
            acquired["count"] += 1
            if acquired["count"] == 1:
                mgr._browser_cookie_header = "other=cookie"
                mgr._browser_cookie_expires_at = time.time() + 600
                return True
            return True

        mock_lock.acquire = _mock_acquire
        mock_lock.release = MagicMock()
        mgr._browser_login_lock = mock_lock

        with patch.object(mgr, "_reload_session_from_disk", return_value=False):
            headers = mgr.get_headers()

        assert headers["Cookie"] == "other=cookie"
        assert headers["User-Agent"] == "TestUA"
        assert headers["X-UserToken"] == "tok123"


# ===========================================================================
# Lines 862, 864: get_headers — restore success with user_agent/session_token
# ===========================================================================


class TestGetHeadersRestoreWithUserAgentToken:
    def test_restore_success_sets_user_agent_and_token(self):
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        def _mock_restore(cfg):
            mgr._browser_cookie_header = "restored=1"
            mgr._browser_cookie_expires_at = time.time() + 600
            mgr._browser_user_agent = "RestoreAgent"
            mgr._browser_session_token = "restore_tok"
            return True

        with patch.object(mgr, "_reload_session_from_disk", return_value=False):
            with patch.object(mgr, "_try_restore_browser_session", side_effect=_mock_restore):
                with patch.object(mgr, "_start_keepalive"):
                    headers = mgr.get_headers()

        assert headers["Cookie"] == "restored=1"
        assert headers["User-Agent"] == "RestoreAgent"
        assert headers["X-UserToken"] == "restore_tok"


# ===========================================================================
# Lines 906, 908: get_headers — waited for other login, has user_agent/token
# ===========================================================================


class TestGetHeadersWaitOtherLoginWithDetails:
    def test_wait_success_with_user_agent_and_token(self):
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        def _mock_wait(timeout):
            mgr._browser_cookie_header = "waited=1"
            mgr._browser_cookie_expires_at = time.time() + 600
            mgr._browser_user_agent = "WaitUA"
            mgr._browser_session_token = "wait_tok"
            return True

        with patch.object(mgr, "_reload_session_from_disk", return_value=False):
            with patch.object(mgr, "_try_restore_browser_session", return_value=False):
                with patch.object(mgr, "_acquire_login_lock", return_value=False):
                    with patch.object(mgr, "_wait_for_other_login", side_effect=_mock_wait):
                        with patch.object(mgr, "_start_keepalive"):
                            # Mock the live validation probe — these are hermetic
                            # unit tests and must not hit the network.
                            with patch.object(mgr, "_is_browser_session_valid", return_value=True):
                                headers = mgr.get_headers()

        assert headers["Cookie"] == "waited=1"
        assert headers["User-Agent"] == "WaitUA"
        assert headers["X-UserToken"] == "wait_tok"


# ===========================================================================
# Lines 1427-1463: _login_with_browser — running event loop thread delegation
# ===========================================================================


class TestLoginWithBrowserEventLoop:
    def test_running_event_loop_offloads_to_thread(self):
        """When called inside a running event loop, offloads to a thread."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)
        sync_called = {"interactive": None}

        def _mock_sync(cfg, interactive=False):
            sync_called["interactive"] = interactive

        # Simulate being called from within a running event loop
        async def _run_in_loop():
            with patch.object(mgr, "_login_with_browser_sync", side_effect=_mock_sync):
                mgr._login_with_browser(browser_cfg, force_interactive=True)

        loop = asyncio.new_event_loop()
        loop.run_until_complete(_run_in_loop())
        loop.close()

        assert sync_called["interactive"] is True

    def test_running_event_loop_thread_error_propagated(self):
        """Error from thread in running event loop is re-raised."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)

        def _mock_sync(cfg, interactive=False):
            raise ValueError("sync login failed")

        async def _run_in_loop():
            with patch.object(mgr, "_login_with_browser_sync", side_effect=_mock_sync):
                mgr._login_with_browser(browser_cfg, force_interactive=True)

        loop = asyncio.new_event_loop()
        with pytest.raises(ValueError, match="sync login failed"):
            loop.run_until_complete(_run_in_loop())
        loop.close()

    def test_running_event_loop_thread_timeout(self):
        """Thread still running after join_timeout raises ValueError."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)

        # Create a slow sync login that takes longer than join_timeout
        barrier = threading.Barrier(2, timeout=30)

        def _mock_sync(cfg, interactive=False):
            # Block forever to simulate long MFA
            barrier.wait()

        async def _run_in_loop():
            with patch.object(mgr, "_login_with_browser_sync", side_effect=_mock_sync):
                mgr._login_with_browser(browser_cfg, force_interactive=True)

        loop = asyncio.new_event_loop()

        # join_timeout = max(10 + 120, 600) = 600
        # We need thread.join to return with thread still alive

        def _mock_thread_join(self_thread, timeout=None):
            # Don't actually wait — just return (thread stays "alive")
            pass

        with patch.object(threading.Thread, "join", _mock_thread_join):
            with patch.object(mgr, "_login_with_browser_sync", side_effect=_mock_sync):
                with pytest.raises(ValueError, match="still in progress after"):
                    loop.run_until_complete(_run_in_loop())

        loop.close()
        # Release the barrier so the background thread can finish
        try:
            barrier.abort()
        except Exception:
            pass


# ===========================================================================
# Lines 1489-1811: _login_with_browser_sync — full browser auth flow
# ===========================================================================


@pytest.fixture(autouse=True)
def _disable_profile_cookie_probe():
    """v1.11.49: most TestLoginWithBrowserSync cases pre-date the
    profile-cookie pre-check that runs before the real login flow.
    Bypass it so the existing assertions about the login dance still
    fire. Tests that specifically exercise the new helper opt back in."""
    with patch.object(AuthManager, "_try_profile_cookies_directly", return_value=False):
        yield


class TestLoginWithBrowserSync:
    def _make_playwright_mocks(
        self,
        page_url="https://example.service-now.com/now/nav/ui",
        cookies=None,
        g_ck="g_ck_token",
        user_agent="TestAgent/1.0",
        probe_status=200,
        probe_url="https://example.service-now.com/api/now/table/sys_user?sysparm_limit=1",
    ):
        """Helper to create Playwright mock chain."""
        if cookies is None:
            # Include MFA-remembered cookie by default so the headless gate
            # (which bails out when this cookie is absent) does not trip in
            # tests that exercise the post-gate login flow.
            cookies = [
                {
                    "name": "JSESSIONID",
                    "value": "abc123",
                    "domain": "example.service-now.com",
                },
                {
                    "name": "glide_mfa_remembered_browser",
                    "value": "remembered",
                    "domain": "example.service-now.com",
                    "expires": time.time() + 86400,
                },
            ]

        mock_page = MagicMock()
        mock_page.url = page_url
        mock_page.evaluate.side_effect = lambda expr: {
            "navigator.userAgent": user_agent,
            "window.g_ck": g_ck,
        }.get(expr, None)
        mock_page.is_closed.return_value = False

        mock_context = MagicMock()
        mock_context.pages = [mock_page]
        mock_context.cookies.return_value = cookies

        mock_pw = MagicMock()
        mock_pw.chromium.launch_persistent_context.return_value = mock_context

        mock_sync = MagicMock()
        mock_sync.__enter__ = MagicMock(return_value=mock_pw)
        mock_sync.__exit__ = MagicMock(return_value=False)

        mock_probe = MagicMock()
        mock_probe.status_code = probe_status
        mock_probe.headers = {}
        mock_probe.url = probe_url
        mock_probe.text = '{"result": []}'

        return mock_sync, mock_page, mock_context, mock_probe

    def test_no_instance_url_raises(self):
        mgr = _make_browser_manager()
        mgr.instance_url = None
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)
        with pytest.raises(ValueError, match="Instance URL is required"):
            mgr._login_with_browser_sync(browser_cfg)

    def test_playwright_import_fails(self):
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)
        real_import = __import__

        def _mock_import(name, *args, **kwargs):
            if "playwright" in name:
                raise ImportError("no playwright")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_mock_import):
            with pytest.raises(ValueError, match="Playwright is required"):
                mgr._login_with_browser_sync(browser_cfg)

    def test_min_login_interval_blocks_back_to_back(self):
        """v1.12.0 baseline: a second login within _MIN_LOGIN_INTERVAL_SECONDS
        is refused with LOGIN_COOLDOWN to keep the account out of brute-force
        territory."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)
        mgr._last_login_started_at = time.time() - 5  # well under the 60s floor
        mgr._last_login_was_born_dead = False

        with pytest.raises(ValueError, match="LOGIN_COOLDOWN"):
            mgr._login_with_browser_sync(browser_cfg)

    def test_born_dead_flag_does_not_bypass_min_login_interval(self):
        """v1.12.17: bypass removed. The born-dead flag (which used to
        skip the 60s rate-limit) is no longer set anywhere, but defensive
        setting it to True must NOT punch through the gate. Field logs
        proved the bypass was load-bearing for an MFA-fatigue loop that
        kicked in when ServiceNow's single-session policy + multi-MCP
        contention turned every retry into another born-dead session.
        """
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10)
        mgr._last_login_started_at = time.time() - 5
        # Even with the legacy flag set, the gate must still fire.
        mgr._last_login_was_born_dead = True

        with pytest.raises(ValueError, match="LOGIN_COOLDOWN"):
            mgr._login_with_browser_sync(browser_cfg)

    def test_full_login_no_credentials(self):
        """Login without username/password — waits for manual completion."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # Simulate polling: first iteration finds cookies and probe succeeds twice
        probe_count = {"n": 0}

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            probe_count["n"] += 1
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mgr._browser_cookie_header is not None
        assert "JSESSIONID=abc123" in mgr._browser_cookie_header
        assert mgr._browser_user_agent == "TestAgent/1.0"
        assert mgr._browser_session_token == "g_ck_token"
        # v1.10.22: success path closes twice — once before final_probe, once
        # after — to defeat the "window stays open after login" race observed
        # by users where in-flight navigation deferred teardown.
        assert mock_context.close.call_count >= 1

    def test_full_login_with_credentials_filled(self):
        """Login with username/password — fills form fields."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # Set up fill/click behavior
        mock_locator_user = MagicMock()
        mock_locator_user.count.return_value = 1
        mock_locator_pass = MagicMock()
        mock_locator_pass.count.return_value = 1
        mock_locator_submit = MagicMock()
        mock_locator_submit.count.return_value = 1

        def _mock_locator(selector):
            if selector in USERNAME_SELECTORS:
                return mock_locator_user
            if selector in PASSWORD_SELECTORS:
                return mock_locator_pass
            if selector in SUBMIT_SELECTORS:
                return mock_locator_submit
            return MagicMock()

        mock_page.locator = _mock_locator
        mock_page.frames = []  # Only main frame

        # probe succeeds on first iteration
        probe_count = {"n": 0}

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            probe_count["n"] += 1
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mgr._browser_cookie_header is not None

    def test_identifier_first_login_types_the_password_on_step_two(self):
        """ServiceNow's IFL login: step 1 has no password field, only "Next".

        Filling both fields and clicking the first submit stopped after Next, so
        the password page waited for a person (measured on a PDI). Pins the
        bug fix: after Next, the password step is filled and submitted.
        """
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()
        step = {"n": 1}

        def _counting(present):
            loc = MagicMock()
            loc.count.side_effect = lambda: 1 if present() else 0
            return loc

        def _mock_locator(selector):
            if selector in ("input#user_name", "button#sysverb_ifl_login"):
                return _counting(lambda: step["n"] == 1)
            if selector == "button[type='submit']":
                return _counting(lambda: True)
            if selector == "input#user_password":
                return _counting(lambda: step["n"] == 2)
            return _counting(lambda: False)

        def _click(selector):
            if step["n"] == 1:
                step["n"] = 2  # Next lands on ifl_password_login.do

        mock_page.locator = _mock_locator
        mock_page.click.side_effect = _click
        mock_page.frames = []

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        fills = [c.args for c in mock_page.fill.call_args_list]
        assert fills[0] == ("input#user_name", "admin")
        assert ("input#user_password", "secret") in fills
        assert mock_page.click.call_count >= 2, "Next, then Log In"

    def test_a_single_step_login_never_waits_for_a_password_step(self):
        """No IFL Next button on the page: the new branch must not run."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin", password="secret", timeout_seconds=10, headless=True
        )
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()
        present = {"input#user_name", "input#user_password", "button#sysverb_login"}

        def _mock_locator(selector):
            loc = MagicMock()
            loc.count.return_value = 1 if selector in present else 0
            return loc

        mock_page.locator = _mock_locator
        mock_page.frames = []
        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        with patch(
                            "servicenow_mcp.auth.auth_manager._await_ifl_password_step"
                        ) as awaited:
                            mgr._login_with_browser_sync(browser_cfg)

        awaited.assert_not_called()

    def test_login_with_credentials_enter_submit(self):
        """When no submit button found, Enter key on password field submits."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # No submit selector matches, but password matches
        mock_locator_user = MagicMock()
        mock_locator_user.count.return_value = 1
        mock_locator_pass = MagicMock()
        mock_locator_pass.count.return_value = 1

        def _mock_locator(selector):
            if selector in USERNAME_SELECTORS:
                return mock_locator_user
            if selector in PASSWORD_SELECTORS:
                return mock_locator_pass
            # Submit selectors return count 0
            loc = MagicMock()
            loc.count.return_value = 0
            return loc

        mock_page.locator = _mock_locator
        mock_page.frames = []

        # Press Enter on password field works
        MagicMock()
        mock_page.locator.return_value = None  # won't be used for press

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

    def test_login_no_matching_selectors_logs_warning(self):
        """When no username/password selectors match, logs warning."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # All selectors return count 0
        def _mock_locator(selector):
            loc = MagicMock()
            loc.count.return_value = 0
            return loc

        mock_page.locator = _mock_locator
        mock_page.frames = []

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

    def test_login_matched_but_not_submitted(self):
        """When credentials filled but can't submit, logs warning."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # Username matches, password matches, but no submit, and Enter fails
        mock_locator_user = MagicMock()
        mock_locator_user.count.return_value = 1
        mock_locator_pass = MagicMock()
        mock_locator_pass.count.return_value = 1

        def _mock_locator(selector):
            if selector in USERNAME_SELECTORS:
                return mock_locator_user
            if selector in PASSWORD_SELECTORS:
                return mock_locator_pass
            loc = MagicMock()
            loc.count.return_value = 0
            return loc

        mock_page.locator = _mock_locator
        mock_page.frames = []

        # Enter key raises exception (suppressed)
        pass_loc = MagicMock()
        pass_loc.press.side_effect = Exception("press failed")

        def _mock_locator_for_press(selector):
            if selector in PASSWORD_SELECTORS:
                return pass_loc
            if selector in USERNAME_SELECTORS:
                return mock_locator_user
            loc = MagicMock()
            loc.count.return_value = 0
            return loc

        # Override locator for this test
        mock_page.locator = _mock_locator_for_press

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

    def test_login_browser_closed_by_user(self):
        """Browser closed by user raises ValueError."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()
        mock_page.is_closed.return_value = True

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="closed"):
                    mgr._login_with_browser_sync(browser_cfg)

    def test_login_context_disposed(self):
        """Target disposed error during polling raises ValueError."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()
        # page.url raises "disposed" error
        type(mock_page).url = PropertyMock(side_effect=Exception("Target page has been disposed"))

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="Target page"):
                    mgr._login_with_browser_sync(browser_cfg)

    def test_login_no_cookies_raises(self):
        """Page state confirms login but no instance-scoped cookies were
        captured — raises after capture step."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        # MFA-remembered cookie on a non-instance domain → headless gate
        # passes; page state confirms login (g_ck non-empty by default);
        # but capture finds no instance-scoped cookies and raises.
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(
            cookies=[
                {
                    "name": "glide_mfa_remembered_browser",
                    "value": "remembered",
                    "domain": "other.com",
                    "expires": time.time() + 86400,
                }
            ]
        )
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="No instance-scoped secure cookies"):
                    mgr._login_with_browser_sync(browser_cfg)

    def test_login_no_instance_cookies_raises(self):
        """Cookies exist but none for this instance — raises after capture."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(
            cookies=[
                {"name": "other", "value": "x", "domain": "other.com"},
                {
                    "name": "glide_mfa_remembered_browser",
                    "value": "remembered",
                    "domain": "other.com",
                    "expires": time.time() + 86400,
                },
            ]
        )
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="No instance-scoped secure cookies"):
                    mgr._login_with_browser_sync(browser_cfg)

    def test_browser_state_detection_skips_probe_loop_when_g_ck_present(self):
        """Page-state confirmation: when ``window.g_ck`` is non-empty and
        the URL has been on the instance host on a non-login page for
        ``STABLE_TICKS_REQUIRED`` ticks, declare login complete. The wait
        loop never issues HTTP probes; only ``final_probe`` runs after
        capture to validate the cookie header end-to-end."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        # g_ck is non-empty by default; URL on instance host, non-login.
        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        final_probe = MagicMock()
        final_probe.status_code = 200
        final_probe.headers = {"Content-Type": "application/json"}
        final_probe.url = "https://example.service-now.com/api/now/table/sys_user_preference"
        final_probe.text = '{"result": []}'

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(
                mgr, "_probe_browser_api_with_cookie", return_value=final_probe
            ) as mock_probe_fn:
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        # session_token must equal the captured g_ck.
        assert mgr._browser_session_token == "g_ck_token"
        # final_probe is the only HTTP probe in the new flow.
        assert mock_probe_fn.call_count == 1

    def test_browser_state_detection_does_not_confirm_on_mfa_prompt(self):
        """Regression: v1.11.8 declared login complete the moment
        `window.g_ck` was set and the URL was non-login — but
        `/validate_multifactor_auth_code.do` (the page where the user is
        still typing the MFA code) was not classified as a login URL,
        so we'd "succeed" with a half-authenticated session and the
        first real API call would 401.

        Fix: `_is_login_page_url` now recognises the MFA challenge URL
        family. With that URL, browser-state detection must NOT trigger
        — the loop continues polling until the user finishes MFA and
        the URL transitions to the dashboard."""
        from servicenow_mcp.auth.auth_manager import _is_login_page_url

        # Direct unit assertion on the URL classifier — the contract.
        assert (
            _is_login_page_url("https://example.service-now.com/validate_multifactor_auth_code.do")
            is True
        )
        assert (
            _is_login_page_url("https://example.service-now.com/multi_factor_auth_view.do") is True
        )
        # Path-based "multifactor" substring catches instance variants
        # we have not seen explicitly listed.
        assert _is_login_page_url("https://example.service-now.com/x_multifactor_challenge") is True
        # And the dashboard URL must remain not-a-login-page.
        assert (
            _is_login_page_url(
                "https://example.service-now.com/now/nav/ui/classic/params/target/$pa_dashboard.do"
            )
            is False
        )

    def test_login_probe_unauthorized_after_login(self):
        """Page state confirms login but final_probe returns redirect —
        invalidates and raises."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        # g_ck non-empty (default) → page-state confirms login. The single
        # post-capture final_probe then returns a redirect, which must
        # invalidate the session and raise.
        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        final_probe = MagicMock()
        final_probe.status_code = 302
        final_probe.headers = {"Location": "/login.do"}
        final_probe.url = "https://example.service-now.com/login.do"
        final_probe.text = "<html>login</html>"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=final_probe):
                with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                    with patch.object(mgr, "_save_session_to_disk"):
                        with patch.object(mgr, "invalidate_browser_session"):
                            with pytest.raises(ValueError, match="API auth is still unauthorized"):
                                mgr._login_with_browser_sync(browser_cfg)

    def test_login_final_probe_403_logs_info(self):
        """Final probe returns 403 — still accepted, logs info."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
            probe_path="/api/now/table/sys_user",
        )

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        poll_probe = MagicMock()
        poll_probe.status_code = 200
        poll_probe.headers = {}
        poll_probe.url = "https://example.service-now.com/api/now/table/sys_user"

        final_probe = MagicMock()
        final_probe.status_code = 403
        final_probe.headers = {}
        final_probe.url = "https://example.service-now.com/api/now/table/sys_user"
        final_probe.text = "Forbidden"

        probe_count = {"n": 0}

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            probe_count["n"] += 1
            if probe_count["n"] <= 2:
                return poll_probe
            return final_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                    with patch.object(mgr, "_save_session_to_disk"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mgr._browser_cookie_header is not None

    def test_login_final_probe_logout_invalidates_without_auto_arm(self):
        """v1.12.17: the v1.12.15 auto-arm-full-purge behaviour was reverted.
        Field logs proved the assumption wrong — even after dropping
        mfa_remembered and forcing full MFA, the next session minted was
        equally born-dead (ServiceNow single-session policy + multi-MCP
        contention + F5 BIG-IP backend mismatch were the real causes, none
        of which mfa_remembered purge fixes). The auto-arm just produced
        an extra MFA prompt per retry for no benefit.

        New contract: final_probe redirect through /logout_success.do
        invalidates the just-captured session and raises with full
        diagnostics, but does NOT touch _needs_full_profile_purge. The
        caller decides whether to retry; the rate-limit gate handles
        back-pressure.
        """
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
            probe_path="/api/now/table/sys_user_preference",
        )
        # Flag explicitly cleared so we can prove the login flow does
        # NOT set it as a side effect of the failed probe.
        mgr._needs_full_profile_purge = False

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/now/nav/ui"

        # _login_with_browser_sync's polling loop never calls
        # _probe_browser_api_with_cookie — only the final_probe retry loop
        # does. So every invocation here represents a final_probe attempt.
        # Returning the logout-redirected response from the first call
        # exercises the v1.12.15 auto-purge branch directly.
        #
        # `requests` silently follows 302→/logout_success.do and surfaces
        # the logout HTML with status 200, which is exactly the shape that
        # would have fooled status-only validation. The history hop carries
        # the Location header that _response_redirected_through_logout
        # actually inspects.
        final_probe = MagicMock()
        final_probe.status_code = 200
        final_probe.headers = {"Location": "/logout_success.do"}
        final_probe.url = "https://example.service-now.com/logout_success.do"
        final_probe.text = "<html>You have been logged out</html>"
        hop = MagicMock()
        hop.headers = {"Location": "/logout_success.do"}
        final_probe.history = [hop]

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=final_probe):
                with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                    with patch.object(mgr, "_save_session_to_disk"):
                        with pytest.raises(
                            ValueError,
                            match="Browser login completed, but API auth is still unauthorized",
                        ):
                            mgr._login_with_browser_sync(browser_cfg)

        # v1.12.17: NO auto-arm. The caller's next attempt goes through
        # the normal flow — _purge_stale_profile_cookies preserves
        # mfa_remembered, and the rate-limit gate spaces retries.
        assert mgr._needs_full_profile_purge is False
        # Session was still invalidated — the failure is real.
        assert mgr._browser_cookie_header is None

    def test_login_timeout_headless(self):
        """Timeout in headless mode raises specific error."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=2,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/login.do"  # Still on login page
        mock_page.is_closed.return_value = False

        # MFA-remembered cookie on a non-instance domain → headless gate
        # passes; instance cookie header stays empty so the loop times out.
        mock_context.cookies.return_value = [
            {
                "name": "glide_mfa_remembered_browser",
                "value": "remembered",
                "domain": "other.com",
                "expires": time.time() + 86400,
            }
        ]

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with patch.object(AuthManager, "MAX_HEADLESS_LOGIN_WAIT_BUDGET_MS", 50):
                    with pytest.raises(ValueError, match="headless mode"):
                        mgr._login_with_browser_sync(browser_cfg)

    def test_login_timeout_non_headless(self):
        """Timeout in non-headless mode raises specific error.

        Non-headless now requires force_interactive=True: the first attempt
        is headless-first by default, so we pass force_interactive to exercise
        the visible timeout path.
        """
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=2,
            headless=False,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/login.do"
        mock_page.is_closed.return_value = False
        mock_context.cookies.return_value = []

        # Non-headless wait budget is normally 60 s minimum (MFA entry
        # needs human time). Drop it to 50 ms for the test so we don't
        # sit through a real minute on every CI run. The page sits on
        # login.do (an auth-flow page), so also drop the auth-page hard
        # cap — otherwise the extension keeps the loop alive for its
        # full real-time span.
        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with patch.object(AuthManager, "MIN_VISIBLE_LOGIN_WAIT_BUDGET_MS", 50):
                    with patch.object(AuthManager, "VISIBLE_AUTH_PAGE_HARD_CAP_MS", 60):
                        with pytest.raises(
                            ValueError,
                            match="Timed out waiting for manual browser login",
                        ):
                            mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

    def test_poll_helper_extends_only_visible_auth_page(self):
        """v1.18.45 invariant: past-budget waiting is allowed ONLY for a
        visible window still on a login/MFA page, and only until the hard
        cap. Headless never extends."""
        from servicenow_mcp.auth.auth_manager import _login_poll_should_keep_waiting

        common = dict(wait_budget_ms=1_000, hard_cap_ms=5_000)
        # Within budget: always keep waiting.
        assert _login_poll_should_keep_waiting(
            elapsed_ms=500, use_headless=True, on_auth_flow_page=False, **common
        )
        # Past budget, visible, on MFA page: extend.
        assert _login_poll_should_keep_waiting(
            elapsed_ms=2_000, use_headless=False, on_auth_flow_page=True, **common
        )
        # Past budget, headless: never extend, even on an MFA page.
        assert not _login_poll_should_keep_waiting(
            elapsed_ms=2_000, use_headless=True, on_auth_flow_page=True, **common
        )
        # Past budget, visible, but NOT on an auth page: no extension.
        assert not _login_poll_should_keep_waiting(
            elapsed_ms=2_000, use_headless=False, on_auth_flow_page=False, **common
        )
        # Hard cap reached: stop even mid-MFA.
        assert not _login_poll_should_keep_waiting(
            elapsed_ms=5_000, use_headless=False, on_auth_flow_page=True, **common
        )

    def test_visible_window_mid_auth_covers_external_sso_idp(self):
        """#67-3 invariant: the past-budget extension covers a visible window on
        an EXTERNAL SSO IdP host (Okta/Azure), not just ServiceNow *.do login
        URLs — else IdP-MFA windows are ripped away at budget on federated
        instances. A foreign host counts as mid-auth; the instance host and an
        empty host do not."""
        from servicenow_mcp.auth.auth_manager import _visible_window_mid_auth

        inst = "acme.service-now.com"
        # ServiceNow login URL always counts (regardless of host).
        assert _visible_window_mid_auth(on_login_url=True, current_host=inst, instance_host=inst)
        # External IdP host, no ServiceNow login URL → still mid-auth.
        assert _visible_window_mid_auth(
            on_login_url=False, current_host="login.microsoftonline.com", instance_host=inst
        )
        assert _visible_window_mid_auth(
            on_login_url=False, current_host="acme.okta.com", instance_host=inst
        )
        # Back on the instance host, not a login URL → authenticated, no extend.
        assert not _visible_window_mid_auth(
            on_login_url=False, current_host=inst, instance_host=inst
        )
        # Empty/unknown host (about:blank) must NOT hold the loop open.
        assert not _visible_window_mid_auth(on_login_url=False, current_host="", instance_host=inst)
        # Case-insensitive host comparison.
        assert not _visible_window_mid_auth(
            on_login_url=False, current_host=inst.upper(), instance_host=inst
        )

    def test_visible_mfa_entry_extends_past_budget_then_confirms(self):
        """v1.18.45 invariant: a visible window on the MFA challenge page is
        NOT closed when wait_budget_ms expires — the user is typing a TOTP
        code (2026-07-05 field logs: poll.timeout on
        validate_multifactor_auth_code.do killed the window mid-entry). The
        loop keeps polling and the login confirms once the user completes."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=2, headless=False, session_ttl_minutes=30)

        cookies = [
            {"name": "JSESSIONID", "value": "abc123", "domain": "example.service-now.com"},
            {"name": "glide_user_session", "value": "s1", "domain": "example.service-now.com"},
        ]
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(
            cookies=cookies
        )
        # First reads: user still on the MFA page, well past the 2 s budget
        # (the fake clock below advances 1 s per poll sleep). Then the user
        # submits the code and lands on the dashboard.
        url_reads = {"n": 0}

        def _url_read():
            url_reads["n"] += 1
            if url_reads["n"] <= 5:
                return "https://example.service-now.com/validate_multifactor_auth_code.do"
            return "https://example.service-now.com/now/nav/ui/home"

        type(mock_page).url = PropertyMock(side_effect=_url_read)

        clock = {"t": 1_000_000.0}
        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch(
                        "servicenow_mcp.auth.auth_manager.time.time",
                        side_effect=lambda: clock["t"],
                    ):
                        with patch(
                            "servicenow_mcp.auth.auth_manager.time.sleep",
                            side_effect=lambda s: clock.__setitem__(
                                "t", clock["t"] + max(float(s), 1.0)
                            ),
                        ):
                            mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

        # Login confirmed even though the MFA page outlived the budget.
        assert mgr._browser_cookie_header is not None
        assert "JSESSIONID=abc123" in mgr._browser_cookie_header
        assert url_reads["n"] > 5  # loop really survived past the MFA reads

    def test_visible_auth_page_extension_hard_cap_still_times_out(self):
        """v1.18.45 invariant: the auth-page extension is bounded — a window
        abandoned on the MFA page still times out at
        VISIBLE_AUTH_PAGE_HARD_CAP_MS (and rides the existing walk-away
        cooldown path via the timeout error marker)."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=2, headless=False, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/validate_multifactor_auth_code.do"
        mock_context.cookies.return_value = []

        clock = {"t": 1_000_000.0}
        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch(
                "servicenow_mcp.auth.auth_manager.time.time",
                side_effect=lambda: clock["t"],
            ):
                with patch(
                    "servicenow_mcp.auth.auth_manager.time.sleep",
                    side_effect=lambda s: clock.__setitem__("t", clock["t"] + max(float(s), 1.0)),
                ):
                    with pytest.raises(
                        ValueError,
                        match="Timed out waiting for manual browser login",
                    ):
                        mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

    def test_headless_first_gate_reject_restores_cooldown_clock(self):
        """The first attempt is headless-first by default. With no valid
        remembered cookie the gate bails (MFA_REQUIRED) WITHOUT firing a real
        login.do, and restores _last_login_started_at so the visible fallback
        in the wrapper is not refused by LOGIN_COOLDOWN (the v1.15.10 trap)."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=False, session_ttl_minutes=30)
        sentinel = 12345.0  # an old timestamp → cooldown check passes
        mgr._last_login_started_at = sentinel

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks(cookies=[])

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="MFA_REQUIRED"):
                    mgr._login_with_browser_sync(browser_cfg)

        launch = mock_spw.return_value.__enter__.return_value.chromium.launch_persistent_context
        # First attempt ran headless even though config headless=False ...
        assert launch.call_args.kwargs.get("headless") is True
        # ... and the cooldown clock was restored (not advanced to "now").
        assert mgr._last_login_started_at == sentinel

    def test_headless_mfa_page_fast_detect_restores_clock(self):
        """Cookie present (gate passes) but the server lands us on the MFA
        challenge page in headless → abort fast with MFA_REQUIRED and restore
        the cooldown clock so the visible fallback opens immediately."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=False, session_ttl_minutes=30)
        sentinel = 12345.0
        mgr._last_login_started_at = sentinel

        # Default mocks include a valid remembered cookie → gate passes.
        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/validate_multifactor_auth_code.do"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="MFA_REQUIRED"):
                    mgr._login_with_browser_sync(browser_cfg)

        assert mgr._last_login_started_at == sentinel

    def test_login_interactive_forces_non_headless(self):
        """force_interactive=True overrides headless setting."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

        # Verify launch was called with headless=False (forced interactive)
        launch_call = (
            mock_spw.return_value.__enter__.return_value.chromium.launch_persistent_context
        )
        launch_call.assert_called_once()
        call_kwargs = launch_call.call_args
        assert call_kwargs.kwargs.get("headless") is False

    # ------------------------------------------------------------------
    # Invariant-pinning tests (auth_manager.py is FROZEN — see CLAUDE.md).
    # Each test nails one branch that history shows breaks in production,
    # not in CI: cooldown-clock restore on every headless bail path, and
    # "every raise path closes the browser window" (no leaked windows).
    # ------------------------------------------------------------------

    def test_headless_timeout_restores_cooldown_clock_and_closes_window(self):
        """Invariant: the headless-timeout bail path must restore
        _last_login_started_at (else the wrapper's immediate visible fallback
        is refused by LOGIN_COOLDOWN — the v1.15.10 trap) AND close the
        context so no invisible browser leaks."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=2, headless=True, session_ttl_minutes=30)
        sentinel = 12345.0  # old timestamp → cooldown gate passes
        mgr._last_login_started_at = sentinel

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/login.do"  # never confirms
        # Valid remembered cookie on a non-instance domain → gate passes,
        # but no instance cookies → the wait loop runs out its budget.
        mock_context.cookies.return_value = [
            {
                "name": "glide_mfa_remembered_browser",
                "value": "remembered",
                "domain": "other.com",
                "expires": time.time() + 86400,
            }
        ]

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with patch.object(AuthManager, "MAX_HEADLESS_LOGIN_WAIT_BUDGET_MS", 50):
                    with pytest.raises(ValueError, match="headless mode"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mgr._last_login_started_at == sentinel
        assert mock_context.close.called

    def test_gate_reject_closes_window_and_never_navigates(self):
        """Invariant: the cookie-gate MFA_REQUIRED bail fires BEFORE any
        navigation (no login.do submission burned) and closes the context."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=False, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks(cookies=[])

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="MFA_REQUIRED"):
                    mgr._login_with_browser_sync(browser_cfg)

        mock_page.goto.assert_not_called()
        assert mock_context.close.called

    def test_mfa_fast_detect_closes_window(self):
        """Invariant: the headless MFA fast-detect bail closes the context
        (clock restore is pinned by test_headless_mfa_page_fast_detect_restores_clock)."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=False, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/validate_multifactor_auth_code.do"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="MFA_REQUIRED"):
                    mgr._login_with_browser_sync(browser_cfg)

        assert mock_context.close.called

    def test_page_closed_during_wait_raises_and_closes_window(self):
        """Invariant: user closing the page mid-poll raises a closed-marker
        message (matched by the user-close marker list) AND still closes the
        context — no half-dead window left behind.

        Note the inner 'Browser was closed before login completed' raise is
        itself caught by the poll except (its text contains 'closed') and
        re-raised as 'Target page, context or browser has been closed' — both
        carry user-close markers, so the wrapper classification is identical.
        Pin the ACTUAL surfaced message."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=True, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.is_closed.return_value = True

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="has been closed"):
                    mgr._login_with_browser_sync(browser_cfg)

        assert mock_context.close.called

    def test_poll_target_closed_error_raises_and_closes_window(self):
        """Invariant: a closed-target/connection error while polling maps to
        the 'Target page, context or browser has been closed' message and
        closes the context."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=True, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.is_closed.side_effect = Exception("TargetClosedError: target closed")

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="has been closed"):
                    mgr._login_with_browser_sync(browser_cfg)

        assert mock_context.close.called

    def test_no_instance_scoped_cookies_raises_and_closes_window(self):
        """Invariant: login confirmed but no instance-scoped secure cookies
        captured → raise AND close the window (raise path at the capture
        stage must not leak the context)."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=10, headless=True, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_build_instance_cookie_header", return_value=""):
                with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                    with pytest.raises(ValueError, match="No instance-scoped secure cookies"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mock_context.close.called

    def test_no_cookies_captured_raises_and_closes_window(self):
        """Invariant: login confirmed (stable ticks) but the context yields
        zero cookies at capture → raise AND close the window. Uses
        force_interactive to skip the cookie gate (which would otherwise
        reject the empty jar first)."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(timeout_seconds=2, headless=True, session_ttl_minutes=30)

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks(cookies=[])

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                with pytest.raises(ValueError, match="no cookies were captured"):
                    mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

        assert mock_context.close.called

    def test_login_interactive_stable_main_ui_no_longer_confirms_login(self):
        """Interactive mode now also requires a successful probe before confirmation."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, _ = self._make_playwright_mocks()
        mock_page.url = "https://example.service-now.com/now/nav/ui/classic"

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            raise requests.RequestException("blocked")

        fake_now = {"value": 0.0}

        def _fake_time():
            fake_now["value"] += 60.0
            return fake_now["value"]

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        with patch(
                            "servicenow_mcp.auth.auth_manager.time.time", side_effect=_fake_time
                        ):
                            with pytest.raises(
                                ValueError,
                                match="Timed out waiting for manual browser login/MFA completion",
                            ):
                                mgr._login_with_browser_sync(browser_cfg, force_interactive=True)

        assert mgr._browser_cookie_header is None

    def test_login_non_interactive_confirms_via_page_state_without_g_ck(self):
        """Page-state confirmation does not require ``window.g_ck``: when
        the page is on the instance host on a non-login URL for enough
        ticks, login is confirmed and the captured cookies are validated
        by the single ``final_probe``."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        # g_ck=None — confirmation must still trigger from page state alone.
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(g_ck=None)
        mock_page.url = "https://example.service-now.com/now/nav/ui/classic"

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg, force_interactive=False)

        # Page state confirmed login despite g_ck being None.
        assert mgr._browser_cookie_header is not None
        assert mgr._browser_session_token is None

    def test_login_polls_for_g_ck_until_set(self):
        """v1.11.44: window.g_ck is sometimes populated a tick or two after
        post-login navigation. The bounded retry loop should pick it up
        within GCK_CAPTURE_MAX_ATTEMPTS instead of giving up after one try."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(g_ck=None)
        mock_page.url = "https://example.service-now.com/now/nav/ui/classic"

        # First two evaluate("window.g_ck") calls return None, third returns
        # the real token. navigator.userAgent always answers immediately.
        gck_calls = {"n": 0}

        def _evaluate(expr):
            if expr == "window.g_ck":
                gck_calls["n"] += 1
                if gck_calls["n"] >= 3:
                    return "captured_after_polling"
                return None
            if expr == "navigator.userAgent":
                return "TestAgent/1.0"
            return None

        mock_page.evaluate.side_effect = _evaluate

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg, force_interactive=False)

        assert mgr._browser_session_token == "captured_after_polling"
        assert gck_calls["n"] >= 3

    def test_login_captures_g_ck_from_iframe(self):
        """v1.11.44: when window.g_ck is empty on the main page but set
        inside an iframe (some SSO bounces stash it there), the polling
        loop should pick it up via page.frames."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks(g_ck=None)
        mock_page.url = "https://example.service-now.com/now/nav/ui/classic"

        mock_iframe = MagicMock()
        mock_iframe.evaluate.return_value = "iframe_token"
        mock_page.frames = [mock_page, mock_iframe]

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg, force_interactive=False)

        assert mgr._browser_session_token == "iframe_token"

    def test_login_with_frames(self):
        """Login with iframe targets — fills in frames too."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            username="admin",
            password="secret",
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        # All locators return count 0 (no matching)
        def _mock_locator(selector):
            loc = MagicMock()
            loc.count.return_value = 0
            return loc

        mock_page.locator = _mock_locator

        mock_frame = MagicMock()
        mock_frame.url = "https://sso.example.com/login"
        mock_frame.locator = _mock_locator
        mock_page.frames = [mock_page.main_frame, mock_frame]
        mock_page.main_frame = mock_page  # Not a real main_frame, but fine

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

    def test_login_custom_login_url(self):
        """Custom login URL is used instead of default."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
            login_url="https://sso.example.com/login",
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        # Verify the login goto was called with the custom URL. There may
        # be a second goto("about:blank") just before close — that is the
        # SW/WebSocket teardown step on success and is not what this test
        # is asserting. v1.11.18 also navigates to /logout.do BEFORE the
        # login URL to flush server-side phantom session state.
        non_blank_gotos = [
            call.args[0]
            for call in mock_page.goto.call_args_list
            if call.args and call.args[0] != "about:blank"
        ]
        assert "https://sso.example.com/login" in non_blank_gotos
        assert any("/logout.do" in url for url in non_blank_gotos)

    def _run_with_goto(self, goto_side_effect):
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
            login_url="https://sso.example.com/login",
        )
        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()
        mock_page.goto.side_effect = goto_side_effect
        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)
        return [c for c in mock_page.goto.call_args_list if c.args and c.args[0] != "about:blank"]

    def test_interrupted_login_navigation_is_retried_once(self):
        """A login.do goto cut off by another navigation goes again (2026-12-01 log)."""
        state = {"login_calls": 0}

        def _goto(url, **kw):
            if url == "https://sso.example.com/login":
                state["login_calls"] += 1
                if state["login_calls"] == 1:
                    raise RuntimeError(
                        'Page.goto: Navigation to "x" is interrupted by another '
                        'navigation to "about:blank"'
                    )

        self._run_with_goto(_goto)
        assert state["login_calls"] == 2

    def test_other_login_navigation_errors_still_raise(self):
        def _goto(url, **kw):
            if url == "https://sso.example.com/login":
                raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")

        with pytest.raises(Exception, match="ERR_NAME_NOT_RESOLVED"):
            self._run_with_goto(_goto)

    def test_logout_flush_waits_at_most_three_seconds(self):
        calls = self._run_with_goto(None)
        logout = [c for c in calls if "/logout.do" in c.args[0]]
        assert logout and logout[0].kwargs["timeout"] == 3_000

    def test_login_g_ck_eval_fails(self):
        """When window.g_ck eval fails, login is still confirmed by page
        state alone; only session_token (used for X-UserToken) is None."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, mock_page, mock_context, mock_probe = self._make_playwright_mocks()

        def _mock_evaluate(expr):
            if "userAgent" in expr:
                return "TestAgent"
            raise Exception("g_ck not found")

        mock_page.evaluate = _mock_evaluate

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", return_value=mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        assert mgr._browser_session_token is None
        assert mgr._browser_cookie_header is not None

    def test_login_no_existing_pages(self):
        """When context has no pages, creates a new one."""
        mgr = _make_browser_manager()
        browser_cfg = BrowserAuthConfig(
            timeout_seconds=10,
            headless=True,
            session_ttl_minutes=30,
        )

        mock_sync, _, mock_context, mock_probe = self._make_playwright_mocks()

        mock_new_page = MagicMock()
        mock_new_page.url = "https://example.service-now.com/now/nav/ui"
        mock_new_page.evaluate.side_effect = lambda expr: {
            "navigator.userAgent": "TestAgent",
            "window.g_ck": "tok",
        }.get(expr, None)
        mock_new_page.is_closed.return_value = False

        mock_context.pages = []
        mock_context.new_page.return_value = mock_new_page

        def _mock_probe(cookie_header, timeout_seconds=10, browser_config=None):
            return mock_probe

        mock_spw = MagicMock(return_value=mock_sync)
        with patch.dict(
            "sys.modules",
            {"playwright.sync_api": MagicMock(sync_playwright=mock_spw)},
        ):
            with patch.object(mgr, "_probe_browser_api_with_cookie", side_effect=_mock_probe):
                with patch.object(mgr, "_save_session_to_disk"):
                    with patch("servicenow_mcp.auth.auth_manager.time.sleep"):
                        mgr._login_with_browser_sync(browser_cfg)

        mock_context.new_page.assert_called_once()
        assert mgr._browser_cookie_header is not None


# ===========================================================================
# Lines 1842-1843: invalidate_browser_session — file removal error
# ===========================================================================


class TestInvalidateSessionRemoveError:
    def test_remove_cache_file_permission_error(self, tmp_path):
        mgr = _make_browser_manager()
        cache_path = str(tmp_path / "session.json")
        mgr._session_cache_path = cache_path
        mgr._browser_cookie_header = "my=cookie"

        # Write a matching session file
        with open(cache_path, "w") as f:
            json.dump({"cookie_header": "my=cookie"}, f)

        with patch("os.remove", side_effect=PermissionError("denied")):
            mgr.invalidate_browser_session()

        # Should not raise — just logs warning


class TestInvalidateSetsProfilePurgeFlag:
    """invalidate_browser_session must arm the next browser launch to purge
    stale session cookies from the persistent Chromium profile.

    Without this, the next ``login.do`` submission rides on top of the dead
    server-side session and ServiceNow 302s every probe to
    ``/logout_success.do`` (the v1.11.11 repeat-login-window field bug).
    """

    def test_invalidate_arms_purge_flag(self, tmp_path):
        mgr = _make_browser_manager()
        mgr._session_cache_path = str(tmp_path / "session.json")
        assert mgr._needs_profile_cookie_purge is False

        mgr.invalidate_browser_session()

        assert mgr._needs_profile_cookie_purge is True

    def test_purge_flag_survives_when_disk_cache_belongs_to_other_terminal(self, tmp_path):
        # Even when a sibling terminal's session is preserved on disk, the
        # in-memory invalidate must still flag the profile for purge so this
        # process's next browser launch starts clean.
        mgr = _make_browser_manager()
        cache_path = str(tmp_path / "session.json")
        mgr._session_cache_path = cache_path
        mgr._browser_cookie_header = "mine=now"
        with open(cache_path, "w") as f:
            json.dump({"cookie_header": "sibling=now"}, f)

        mgr.invalidate_browser_session()

        assert mgr._needs_profile_cookie_purge is True


class TestPurgeStaleProfileCookies:
    """_purge_stale_profile_cookies clears server-bound session cookies
    while preserving glide_mfa_remembered_browser (v1.11.20)."""

    def test_clears_session_cookies_but_preserves_mfa_remembered(self):
        from servicenow_mcp.auth.auth_manager import _STALE_PROFILE_COOKIE_NAMES

        mgr = _make_browser_manager()
        cleared_names: list[str] = []

        ctx = MagicMock()
        ctx.clear_cookies = lambda **kwargs: cleared_names.append(kwargs.get("name"))

        mgr._purge_stale_profile_cookies(ctx, "test.service-now.com")

        assert sorted(cleared_names) == sorted(_STALE_PROFILE_COOKIE_NAMES)
        assert "glide_mfa_remembered_browser" not in cleared_names

    def test_swallows_clear_cookies_exception(self):
        # Older Playwright versions can raise on filtered clear_cookies.
        mgr = _make_browser_manager()
        ctx = MagicMock()
        ctx.clear_cookies.side_effect = Exception("playwright sad")

        cleared = mgr._purge_stale_profile_cookies(ctx, "test.service-now.com")

        assert cleared == 0


# ===========================================================================
# Line 1896: make_request — debug cookie logging
# ===========================================================================


class TestMakeRequestDebugLogging:
    def test_cookie_names_logged_at_debug(self):

        mgr = _make_browser_manager()
        mgr._browser_cookie_header = "JSESSIONID=abc; glide=xyz"
        mgr._browser_cookie_expires_at = time.time() + 600
        mgr._browser_last_validated_at = time.time()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {}
        mock_resp.url = "https://example.service-now.com/api"

        with patch.object(mgr._http_session, "request", return_value=mock_resp):
            with patch.object(
                mgr,
                "logger",
            ) as mock_logger:
                # Enable DEBUG level
                mock_logger.isEnabledFor.return_value = True
                mock_logger.debug = MagicMock()
                mock_logger.info = MagicMock()
                mock_logger.warning = MagicMock()
                mock_logger.error = MagicMock()

                # Patch the module-level logger
                with patch("servicenow_mcp.auth.auth_manager.logger") as mod_logger:
                    mod_logger.isEnabledFor.return_value = True
                    mod_logger.debug = MagicMock()
                    mod_logger.info = MagicMock()
                    mod_logger.warning = MagicMock()
                    mod_logger.error = MagicMock()

                    resp = mgr.make_request(
                        "GET",
                        "https://example.service-now.com/api",
                        timeout=10,
                    )

        assert resp.status_code == 200


# ===========================================================================
# Lines 2004-2022: make_request — 401 another process re-authenticating
# ===========================================================================


class TestMakeRequest401OtherProcess:
    def test_401_another_process_waits_and_retries(self):
        """Another process is re-authenticating; wait and retry succeeds."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = "old=1"
        mgr._browser_cookie_expires_at = time.time() + 600
        mgr._browser_last_validated_at = time.time()
        mgr._browser_last_login_at = None

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.headers = {}
        resp_401.url = "https://example.service-now.com/api"

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.headers = {}
        resp_200.url = "https://example.service-now.com/api"

        request_count = {"n": 0}

        def _mock_request(*args, **kwargs):
            request_count["n"] += 1
            if request_count["n"] <= 1:
                return resp_401
            return resp_200

        def _mock_reload():
            mgr._browser_cookie_header = "new=1"
            return True

        def _mock_get_headers():
            return {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Cookie": "new=1",
            }

        with patch.object(mgr._http_session, "request", side_effect=_mock_request):
            with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
                with patch.object(mgr, "get_headers", side_effect=_mock_get_headers):
                    with patch.object(mgr, "_acquire_login_lock", return_value=False):
                        with patch.object(mgr, "_wait_for_other_login", return_value=True):
                            with patch.object(mgr, "_mark_browser_session_recently_valid"):
                                resp = mgr.make_request(
                                    "GET",
                                    "https://example.service-now.com/api",
                                    timeout=10,
                                    max_retries=1,
                                )

        assert resp.status_code == 200

    def test_401_another_process_wait_fails_reauth_falls_through(self):
        """Another process re-auth fails, falls through to own re-auth."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = "old=1"
        mgr._browser_cookie_expires_at = time.time() + 600
        mgr._browser_last_validated_at = time.time()
        mgr._browser_last_login_at = None

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.headers = {}
        resp_401.url = "https://example.service-now.com/api"

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.headers = {}
        resp_200.url = "https://example.service-now.com/api"

        request_count = {"n": 0}

        def _mock_request(*args, **kwargs):
            request_count["n"] += 1
            if request_count["n"] <= 2:
                return resp_401
            return resp_200

        get_headers_count = {"n": 0}

        def _mock_get_headers():
            get_headers_count["n"] += 1
            if get_headers_count["n"] == 1:
                return {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Cookie": "old=1",
                }
            mgr._browser_cookie_header = "reauthed=1"
            return {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Cookie": "reauthed=1",
            }

        with patch.object(mgr._http_session, "request", side_effect=_mock_request):
            with patch.object(mgr, "_reload_session_from_disk", return_value=True):
                with patch.object(mgr, "get_headers", side_effect=_mock_get_headers):
                    with patch.object(mgr, "_acquire_login_lock", return_value=True):
                        with patch.object(mgr, "_release_login_lock"):
                            with patch.object(mgr, "invalidate_browser_session"):
                                with patch.object(mgr, "_mark_browser_session_recently_valid"):
                                    resp = mgr.make_request(
                                        "GET",
                                        "https://example.service-now.com/api",
                                        timeout=10,
                                        max_retries=1,
                                    )

        assert resp.status_code == 200

    def test_401_other_process_no_reload_falls_through(self):
        """Wait succeeds but reload fails — falls through to own re-auth."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = "old=1"
        mgr._browser_cookie_expires_at = time.time() + 600
        mgr._browser_last_validated_at = time.time()
        mgr._browser_last_login_at = None

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.headers = {}
        resp_401.url = "https://example.service-now.com/api"

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.headers = {}
        resp_200.url = "https://example.service-now.com/api"

        request_count = {"n": 0}

        def _mock_request(*args, **kwargs):
            request_count["n"] += 1
            if request_count["n"] <= 2:
                return resp_401
            return resp_200

        reload_count = {"n": 0}

        def _mock_reload():
            reload_count["n"] += 1
            if reload_count["n"] == 1:
                # First reload (before _acquire_login_lock) succeeds
                return True
            # Second reload (after wait) fails
            return False

        get_headers_count = {"n": 0}

        def _mock_get_headers():
            get_headers_count["n"] += 1
            return {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Cookie": "final=1",
            }

        with patch.object(mgr._http_session, "request", side_effect=_mock_request):
            with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
                with patch.object(mgr, "get_headers", side_effect=_mock_get_headers):
                    with patch.object(mgr, "_acquire_login_lock", return_value=False):
                        with patch.object(mgr, "_wait_for_other_login", return_value=True):
                            with patch.object(mgr, "invalidate_browser_session"):
                                with patch.object(mgr, "_mark_browser_session_recently_valid"):
                                    resp = mgr.make_request(
                                        "GET",
                                        "https://example.service-now.com/api",
                                        timeout=10,
                                        max_retries=1,
                                    )

        assert resp.status_code == 200


# ===========================================================================
# Edge case: get_headers — reload session from disk (fast path)
# ===========================================================================


class TestGetHeadersDiskReloadFastPath:
    def test_fast_path_disk_reload_returns_headers(self):
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        def _mock_reload():
            mgr._browser_cookie_header = "disk=1"
            mgr._browser_cookie_expires_at = time.time() + 600
            mgr._browser_user_agent = "DiskUA"
            mgr._browser_session_token = "disk_tok"
            return True

        with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
            # Mock the live validation probe — hermetic test, no network.
            with patch.object(mgr, "_is_browser_session_valid", return_value=True):
                headers = mgr.get_headers()

        assert headers["Cookie"] == "disk=1"
        assert headers["User-Agent"] == "DiskUA"
        assert headers["X-UserToken"] == "disk_tok"


# ===========================================================================
# Edge case: get_headers — post-restore disk check
# ===========================================================================


class TestGetHeadersPostRestoreDiskCheck:
    def test_post_restore_disk_reload_succeeds(self):
        """After restore fails, disk reload succeeds."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        reload_count = {"n": 0}

        def _mock_reload():
            reload_count["n"] += 1
            if reload_count["n"] == 2:
                # Second reload (post-restore check) succeeds
                mgr._browser_cookie_header = "postrestore=1"
                mgr._browser_cookie_expires_at = time.time() + 600
                mgr._browser_user_agent = "PostRestoreUA"
                mgr._browser_session_token = "post_tok"
                return True
            return False

        with patch.object(mgr, "_reload_session_from_disk", side_effect=_mock_reload):
            with patch.object(mgr, "_try_restore_browser_session", return_value=False):
                with patch.object(mgr, "_start_keepalive"):
                    # Mock the live validation probe — hermetic test, no network.
                    with patch.object(mgr, "_is_browser_session_valid", return_value=True):
                        headers = mgr.get_headers()

        assert headers["Cookie"] == "postrestore=1"
        assert headers["User-Agent"] == "PostRestoreUA"
        assert headers["X-UserToken"] == "post_tok"


# ===========================================================================
# Edge case: get_headers — validation triggers re-auth with restore
# ===========================================================================


class TestGetHeadersValidationRestorePath:
    def test_validation_restore_with_keepalive(self):
        """Validation triggers restore which succeeds, keepalive starts."""
        mgr = _make_browser_manager()
        mgr._browser_cookie_header = None
        mgr._browser_cookie_expires_at = None

        def _mock_restore(cfg):
            mgr._browser_cookie_header = "restored=1"
            mgr._browser_cookie_expires_at = time.time() + 600
            return True

        with patch.object(mgr, "_reload_session_from_disk", return_value=False):
            with patch.object(mgr, "_try_restore_browser_session", side_effect=_mock_restore):
                with patch.object(mgr, "_start_keepalive"):
                    headers = mgr.get_headers()

        assert headers["Cookie"] == "restored=1"
        assert mgr._browser_reauth_failure_count == 0
