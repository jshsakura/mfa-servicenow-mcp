"""SERVICENOW_BROWSER_CHANNEL: launch an installed Edge/Chrome instead of the
bundled Playwright Chromium, and stop insisting that Chromium be installed."""

from __future__ import annotations

import argparse

import pytest

from servicenow_mcp import setup_installer
from servicenow_mcp.auth import _browser_dom
from servicenow_mcp.browser import window
from servicenow_mcp.utils import chromium


@pytest.fixture(autouse=True)
def _no_channel(monkeypatch):
    monkeypatch.delenv("SERVICENOW_BROWSER_CHANNEL", raising=False)


def test_unset_or_blank_means_bundled_chromium(monkeypatch):
    assert _browser_dom.browser_channel() is None
    assert _browser_dom.browser_channel_kwargs() == {}
    monkeypatch.setenv("SERVICENOW_BROWSER_CHANNEL", "   ")
    assert _browser_dom.browser_channel() is None
    assert _browser_dom.browser_channel_kwargs() == {}


def test_channel_is_passed_to_playwright(monkeypatch):
    monkeypatch.setenv("SERVICENOW_BROWSER_CHANNEL", " msedge ")
    assert _browser_dom.browser_channel() == "msedge"
    assert _browser_dom.browser_channel_kwargs() == {"channel": "msedge"}


def test_debug_window_uses_the_channel_executable(monkeypatch, tmp_path):
    exe = tmp_path / "msedge"
    exe.write_text("")
    monkeypatch.setenv("SERVICENOW_BROWSER_CHANNEL", "msedge")
    monkeypatch.setattr(window.sys, "platform", "linux")
    monkeypatch.setitem(window._CHANNEL_EXECUTABLES, "msedge", {"linux": [str(exe)]})
    assert window._chromium_executable() == str(exe)


def test_missing_channel_browser_names_where_it_looked(monkeypatch, tmp_path):
    monkeypatch.setattr(window.sys, "platform", "linux")
    monkeypatch.setitem(window._CHANNEL_EXECUTABLES, "msedge", {"linux": [str(tmp_path / "nope")]})
    with pytest.raises(RuntimeError, match="nope"):
        window._channel_executable("msedge")
    with pytest.raises(RuntimeError, match="no known locations"):
        window._channel_executable("firefox")


def test_chromium_status_does_not_ask_for_an_install(monkeypatch):
    monkeypatch.setenv("SERVICENOW_BROWSER_CHANNEL", "msedge")
    state, detail = chromium.chromium_status()
    assert state == "undetermined"
    assert "msedge" in detail
    assert chromium.check_chromium_install_hint() is None


def test_setup_skips_the_chromium_install(monkeypatch):
    monkeypatch.setenv("SERVICENOW_BROWSER_CHANNEL", "chrome")
    args = argparse.Namespace(skip_chromium=False, auth_type="browser")
    assert setup_installer._install_chromium_if_needed(args) == (
        "skipped (SERVICENOW_BROWSER_CHANNEL set)"
    )
