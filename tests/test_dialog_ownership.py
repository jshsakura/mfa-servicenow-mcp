"""A confirm() belongs to the connection that raised it, not to every connection.

Each session sharing the debug window keeps a warm CDP connection, and
Playwright cancels any dialog its connection has no listener for. So an idle
neighbour cancelled the confirm an act was about to accept — the action silently
did not happen and the next wait timed out at 30s. The real-Chromium test below
reproduces that with two connections; CI has no browser, so it skips there.
"""

import socket
import types

import pytest

from servicenow_mcp.browser._offload import leave_dialogs_to_their_owner
from servicenow_mcp.browser.actions import cancelled_dialog


def test_an_accepted_dialog_is_not_a_failure():
    assert cancelled_dialog([{"type": "confirm", "message": "Go?", "accepted": True}]) is None
    assert cancelled_dialog([]) is None


def test_a_cancelled_dialog_says_the_action_did_not_happen_and_why():
    why = cancelled_dialog(
        [
            {"type": "confirm", "message": "Go?", "accepted": True},
            {"type": "confirm", "message": "Move to review?", "accepted": False},
        ]
    )
    assert "'Move to review?'" in why
    assert "did not happen" in why
    assert "/mcp reconnect" in why


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _confirm_results(other_holds_dialogs):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not isinstance(sync_api, types.ModuleType) or not getattr(sync_api, "__file__", None):
        pytest.skip("playwright.sync_api is a test stub, not the real package")
    port = _free_port()
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True, args=[f"--remote-debugging-port={port}"])
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {exc}")
        try:
            launched.new_context().new_page()
            # The launching connection is one more neighbour without a listener.
            leave_dialogs_to_their_owner(launched)
            endpoint = f"http://127.0.0.1:{port}"
            other = p.chromium.connect_over_cdp(endpoint)  # an idle neighbour
            if other_holds_dialogs:
                leave_dialogs_to_their_owner(other)
            actor = p.chromium.connect_over_cdp(endpoint)
            page = actor.contexts[0].pages[0]
            page.on("dialog", lambda d: d.accept())
            out = []
            for _ in range(3):
                page.evaluate("window.r = 'pending'; setTimeout(() => { window.r = confirm('x') })")
                page.wait_for_function("window.r !== 'pending'", timeout=5000)
                out.append(page.evaluate("window.r"))
            return out
        finally:
            launched.close()


def test_an_idle_neighbour_without_the_hold_cancels_the_confirm():
    # The failure, pinned: if this ever stops reproducing, Playwright changed.
    assert _confirm_results(other_holds_dialogs=False) == [False, False, False]


def test_with_the_hold_the_acting_connection_gets_to_accept():
    assert _confirm_results(other_holds_dialogs=True) == [True, True, True]


def _page():
    sync_api = pytest.importorskip("playwright.sync_api")
    if not isinstance(sync_api, types.ModuleType) or not getattr(sync_api, "__file__", None):
        pytest.skip("playwright.sync_api is a test stub, not the real package")
    return sync_api


def test_dialogs_are_answered_in_the_page_so_no_native_one_is_drawn():
    from servicenow_mcp.browser.actions import quiet_dialogs, take_dialogs

    sync_api = _page()
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {exc}")
        try:
            page = launched.new_page()
            page.set_content("<iframe srcdoc='<p>x</p>'></iframe>")
            native = []
            page.on("dialog", lambda d: (native.append(d.message), d.dismiss()))
            quiet_dialogs(page)
            assert page.evaluate("confirm('Move to review?')") is True
            assert page.frames[1].evaluate("prompt('n', 'd')") == "d"
            page.evaluate("alert('saved')")
            got = take_dialogs(page, restore=True)
            assert [(d["type"], d["message"]) for d in got] == [
                ("confirm", "Move to review?"),
                ("alert", "saved"),
                ("prompt", "n"),
            ]
            assert native == []
            # Given back: the next confirm is the page's own again.
            assert page.evaluate("confirm('by hand')") is False
            assert native == ["by hand"]
            assert take_dialogs(page, restore=True) == []
        finally:
            launched.close()
