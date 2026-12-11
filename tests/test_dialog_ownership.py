"""A confirm() belongs to the connection that raised it, not to every connection.

Each session sharing the debug window keeps a warm CDP connection, and
Playwright cancels any dialog its connection has no listener for. So an idle
neighbour cancelled the confirm an act was about to accept — the action silently
did not happen and the next wait timed out at 30s. The real-Chromium test below
reproduces that with two connections; CI has no browser, so it skips there.
"""

import socket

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
    if not hasattr(sync_api, "sync_playwright"):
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
