"""SERVICENOW_BROWSER_CHANNEL: the bundled Chromium is the default, and any other
browser is one entry in login_browser.BROWSERS that every caller reads."""

from __future__ import annotations

import argparse
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from servicenow_mcp import setup_installer
from servicenow_mcp.auth import _browser_dom
from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.browser import window, window_slot
from servicenow_mcp.utils import chromium, login_browser
from servicenow_mcp.utils.login_browser import BROWSER_ENV_VAR, Browser, BrowserConfigError


@pytest.fixture(autouse=True)
def _no_channel(monkeypatch):
    monkeypatch.delenv(BROWSER_ENV_VAR, raising=False)


@pytest.fixture
def playwright_package(monkeypatch):
    """CI runs without Playwright; only its presence matters here."""
    monkeypatch.setitem(sys.modules, "playwright", MagicMock())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", MagicMock())


def _register(monkeypatch, browser):
    monkeypatch.setitem(login_browser.BROWSERS, browser.name, browser)
    monkeypatch.setenv(BROWSER_ENV_VAR, browser.name)


@pytest.fixture
def edge(monkeypatch, tmp_path):
    """An installed Edge, whatever this machine has."""
    exe = tmp_path / "edge-binary"
    exe.write_text("")
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    _register(monkeypatch, Browser("msedge", "Microsoft Edge", executables={platform: (str(exe),)}))
    return str(exe)


@pytest.fixture
def missing_edge(monkeypatch, tmp_path):
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    gone = str(tmp_path / "nope")
    _register(monkeypatch, Browser("msedge", "Microsoft Edge", executables={platform: (gone,)}))
    return gone


@pytest.fixture
def firefox(monkeypatch):
    """What adding a non-Chromium browser would take: this one entry."""
    _register(
        monkeypatch, Browser("firefox", "Firefox", engine="firefox", playwright_build="firefox")
    )


def _launch(monkeypatch, tmp_path, debug=False):
    monkeypatch.setenv("SERVICENOW_BROWSER_DEBUG", "1" if debug else "")
    engine = MagicMock()
    _browser_dom._launch_persistent_with_retry(engine, str(tmp_path), headless=True)
    return engine.launch_persistent_context.call_args.kwargs


@pytest.mark.parametrize("value", [None, "", "   ", "chromium"])
def test_default_is_the_bundled_chromium(monkeypatch, tmp_path, value):
    if value is not None:
        monkeypatch.setenv(BROWSER_ENV_VAR, value)
    assert login_browser.selected_browser() is login_browser.BUNDLED_CHROMIUM
    assert login_browser.profile_prefix() == ""
    assert _launch(monkeypatch, tmp_path) == {"headless": True}


@pytest.mark.parametrize("value", ["msedge", " MSEdge "])
def test_login_and_debug_window_open_the_same_binary(monkeypatch, tmp_path, edge, value):
    monkeypatch.setenv(BROWSER_ENV_VAR, value)
    kwargs = _launch(monkeypatch, tmp_path)
    assert kwargs == {"headless": True, "channel": "msedge", "executable_path": edge}
    assert window._chromium_executable() == edge


def test_unknown_name_is_refused_everywhere_never_the_default(
    monkeypatch, tmp_path, playwright_package
):
    monkeypatch.setenv(BROWSER_ENV_VAR, "chrome-beta")
    with pytest.raises(BrowserConfigError, match="chromium, msedge, chrome"):
        _launch(monkeypatch, tmp_path)
    with pytest.raises(BrowserConfigError):
        window._chromium_executable()
    with pytest.raises(RuntimeError, match="chrome-beta"):
        AuthManager._ensure_playwright_ready()
    state, detail = chromium.chromium_status()
    assert state == "missing" and "chrome-beta" in detail
    args = argparse.Namespace(skip_chromium=False, auth_type="browser")
    assert setup_installer._install_chromium_if_needed(args).startswith("failed: ")


def test_a_browser_that_is_not_installed_says_where_it_looked(monkeypatch, tmp_path, missing_edge):
    with pytest.raises(BrowserConfigError, match="nope"):
        _launch(monkeypatch, tmp_path)
    state, detail = chromium.chromium_status()
    assert state == "missing" and missing_edge in detail
    assert "playwright install" not in detail


def test_installed_browser_needs_no_chromium(monkeypatch, edge, playwright_package):
    assert chromium.chromium_status() == ("ready", None)
    run = MagicMock()
    monkeypatch.setattr("subprocess.run", run)
    args = argparse.Namespace(skip_chromium=False, auth_type="browser")
    assert "Microsoft Edge" in setup_installer._install_chromium_if_needed(args)
    manager = SimpleNamespace(_browser_setup_error="kept")
    AuthManager._start_background_chromium_install(manager)
    assert manager._browser_setup_error == "kept"
    run.assert_not_called()


def test_each_browser_has_its_own_profile(monkeypatch, tmp_path, edge):
    manager = SimpleNamespace(
        _get_cache_dir=lambda: str(tmp_path), _get_instance_user_suffix=lambda: "host_alice"
    )
    monkeypatch.setattr(window, "_cache_root", lambda _am: str(tmp_path))
    monkeypatch.setattr(window, "_window_key", lambda _am: "alice__w3")

    def names():
        return (
            os.path.basename(AuthManager._get_default_user_data_dir(manager)),
            os.path.basename(window.window_profile_dir(None)),
        )

    with_edge = names()
    assert window._legacy_profile_dir(None) == ""
    # The window number is still read off the end, and still found on disk.
    assert window_slot.number_of(with_edge[1]) == 3
    (tmp_path / with_edge[1]).mkdir()
    assert window_slot._top_number(str(tmp_path), "alice") == 3

    monkeypatch.delenv(BROWSER_ENV_VAR)
    assert names() == ("profile_host_alice", "debug_profile_alice__w3")
    assert with_edge == ("profile_msedge.host_alice", "debug_profile_msedge.alice__w3")


def test_another_engine_is_one_entry(monkeypatch, tmp_path, firefox):
    playwright = MagicMock()
    assert login_browser.browser_engine(playwright) is playwright.firefox
    # DevTools' switch is Chromium's; another engine would refuse to start on it.
    assert _launch(monkeypatch, tmp_path, debug=True) == {"headless": False}
    with pytest.raises(BrowserConfigError, match="debug window needs a Chromium-based browser"):
        window._chromium_executable()
    run = MagicMock()
    monkeypatch.setattr("subprocess.run", run)
    args = argparse.Namespace(skip_chromium=False, auth_type="browser")
    assert setup_installer._install_chromium_if_needed(args) == "installed"
    assert run.call_args.args[0][-2:] == ["install", "firefox"]
