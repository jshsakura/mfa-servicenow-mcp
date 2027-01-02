"""No SERVICENOW_BROWSER_CHANNEL: which browser is used, and that it stays used."""

from __future__ import annotations

import os
import plistlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils import login_browser
from servicenow_mcp.utils.login_browser import BROWSER_ENV_VAR, BROWSERS, Browser

# The conftest fixture replaces the probe; keep the real one.
_real_probe = login_browser._has_bundled_chromium


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A machine described by what it has: chromium build, browsers, default."""
    monkeypatch.delenv(BROWSER_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    def describe(chromium=False, installed=(), default=""):
        monkeypatch.setattr(login_browser, "_has_bundled_chromium", lambda: chromium)
        monkeypatch.setattr(login_browser, "_default_browser_id", lambda: default)
        for name in ("msedge", "chrome"):
            exe = tmp_path / name
            if name in installed:
                exe.write_text("")
            real = BROWSERS[name]
            monkeypatch.setitem(
                login_browser.BROWSERS,
                name,
                Browser(
                    name,
                    real.label,
                    executables={"linux": (str(exe),)},
                    default_ids=real.default_ids,
                ),
            )
        login_browser._automatic_browser.cache_clear()

    return describe


BOTH = ("msedge", "chrome")
CHROME = "google-chrome.desktop"


@pytest.mark.parametrize(
    ("has", "expected"),
    [
        (dict(chromium=True, installed=BOTH, default=CHROME), "chromium"),
        (dict(installed=BOTH, default=CHROME), "chrome"),
        (dict(installed=BOTH, default="com.google.chrome.desktop"), "chrome"),
        (dict(installed=BOTH, default="microsoft-edge.desktop"), "msedge"),
        (dict(installed=BOTH, default="firefox.desktop"), "msedge"),
        (dict(installed=("chrome",), default="firefox.desktop"), "chrome"),
        (dict(installed=("chrome",), default=""), "chrome"),
        # The default is set but its program is gone.
        (dict(installed=("msedge",), default=CHROME), "msedge"),
        (dict(default=CHROME), "chromium"),
    ],
)
def test_order(machine, has, expected):
    machine(**has)
    assert login_browser.selected_browser().name == expected
    prefix = "" if expected == "chromium" else f"{expected}."
    assert login_browser.profile_prefix() == prefix


def test_configured_browser_wins(machine, monkeypatch):
    machine(installed=BOTH, default=CHROME)
    monkeypatch.setenv(BROWSER_ENV_VAR, "chromium")
    assert login_browser.selected_browser() is login_browser.BUNDLED_CHROMIUM
    assert login_browser.profile_prefix() == ""


def test_choice_does_not_change_during_a_session(machine, monkeypatch):
    machine(installed=BOTH, default=CHROME)
    assert login_browser.selected_browser().name == "chrome"
    monkeypatch.setattr(login_browser, "_has_bundled_chromium", lambda: True)
    assert login_browser.selected_browser().name == "chrome"


@pytest.mark.parametrize("configured", [False, True])
def test_a_picked_browser_that_does_not_start_gives_way_to_chromium(
    machine, monkeypatch, configured
):
    machine(installed=("chrome",))
    if configured:
        monkeypatch.setenv(BROWSER_ENV_VAR, "chrome")
    api = MagicMock()
    api.sync_playwright.return_value.__enter__.return_value.chromium.launch.side_effect = OSError(
        "blocked by policy"
    )
    monkeypatch.setitem(sys.modules, "playwright", MagicMock())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    with pytest.raises(RuntimeError, match="Google Chrome could not be launched: blocked"):
        AuthManager._ensure_playwright_ready()

    thread = MagicMock()
    monkeypatch.setattr("servicenow_mcp.auth.auth_manager.threading.Thread", thread)
    manager = SimpleNamespace(_browser_setup_error="kept")
    AuthManager._start_background_chromium_install(manager)
    if configured:
        assert login_browser.selected_browser().name == "chrome"
        thread.assert_not_called()
    else:
        assert login_browser.selected_browser() is login_browser.BUNDLED_CHROMIUM
        thread.assert_called_once()


class TestBundledChromiumProbe:
    def test_any_build_counts_but_the_headless_shell_does_not(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
        (tmp_path / "chromium_headless_shell-1").mkdir()
        (tmp_path / "ffmpeg-1").mkdir()
        assert _real_probe() is False
        (tmp_path / "chromium-1").mkdir()
        assert _real_probe() is True

    @pytest.mark.parametrize(
        ("platform", "env", "parts"),
        [
            ("linux", "XDG_CACHE_HOME", ()),
            ("win32", "LOCALAPPDATA", ()),
            ("darwin", "HOME", ("Library", "Caches")),
        ],
    )
    def test_default_folder(self, monkeypatch, tmp_path, platform, env, parts):
        monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setenv(env, str(tmp_path))
        assert _real_probe() is False
        tmp_path.joinpath(*parts, "ms-playwright", "chromium-1").mkdir(parents=True)
        assert _real_probe() is True

    def test_inside_the_package(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "0")
        spec = SimpleNamespace(origin=str(tmp_path / "__init__.py"))
        monkeypatch.setattr(login_browser.importlib.util, "find_spec", lambda _n: spec)
        assert _real_probe() is False
        (tmp_path / "driver/package/.local-browsers/chromium-1").mkdir(parents=True)
        assert _real_probe() is True
        monkeypatch.setattr(login_browser.importlib.util, "find_spec", lambda _n: None)
        assert _real_probe() is False

    def test_an_unreadable_folder_keeps_chromium(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
        monkeypatch.setattr(os, "listdir", MagicMock(side_effect=PermissionError("no")))
        assert _real_probe() is True


class TestDefaultBrowser:
    def test_windows(self, monkeypatch):
        reg = MagicMock()
        reg.QueryValueEx.return_value = ("ChromeHTML.ABC123", 1)
        monkeypatch.setitem(sys.modules, "winreg", reg)
        monkeypatch.setattr(sys, "platform", "win32")
        found = login_browser._default_browser_id()
        assert found in BROWSERS["chrome"].default_ids["win32"]
        path = reg.OpenKey.call_args.args[1]
        assert path.split("\\")[-3:] == ["UrlAssociations", "https", "UserChoice"]

    def test_mac(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert login_browser._default_browser_id() == ""  # Safari leaves no entry
        folder = tmp_path / "Library/Preferences/com.apple.LaunchServices"
        folder.mkdir(parents=True)
        handlers = [
            {"LSHandlerContentType": "public.html", "LSHandlerRoleAll": "x"},
            {"LSHandlerURLScheme": "https", "LSHandlerRoleAll": "com.microsoft.edgemac"},
        ]
        with open(folder / "com.apple.launchservices.secure.plist", "wb") as handle:
            plistlib.dump({"LSHandlers": handlers}, handle)
        assert login_browser._default_browser_id() in BROWSERS["msedge"].default_ids["darwin"]

    def test_linux(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        run = MagicMock(return_value=SimpleNamespace(stdout="com.google.Chrome.desktop\n"))
        monkeypatch.setattr(login_browser.subprocess, "run", run)
        assert login_browser._default_browser_id() in BROWSERS["chrome"].default_ids["linux"]
        run.side_effect = FileNotFoundError("xdg-settings")
        assert login_browser._default_browser_id() == ""
