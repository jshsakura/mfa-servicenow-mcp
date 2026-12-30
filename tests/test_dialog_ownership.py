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


_LEAVE_HANDLERS = {
    "listener": "addEventListener('beforeunload', e => { sessionStorage.ran = 1; e.preventDefault(); })",
    "return_value": "addEventListener('beforeunload', e => { sessionStorage.ran = 1; e.returnValue = 'x'; })",
    "attribute": "onbeforeunload = () => { sessionStorage.ran = 1; return 'x'; }",
}


@pytest.mark.parametrize("kind", sorted(_LEAVE_HANDLERS))
@pytest.mark.parametrize("framed", [False, True])
def test_leaving_an_edited_page_draws_no_native_dialog(tmp_path, kind, framed):
    # The native "Leave site?" pulled the window in front of the user's work.
    from servicenow_mcp.browser.actions import quiet_dialogs, take_dialogs

    sync_api = _page()
    form = f"<input id=i><script>{_LEAVE_HANDLERS[kind]}</script>"
    (tmp_path / "form.html").write_text(form)
    (tmp_path / "shell.html").write_text("<iframe src='form.html'></iframe>")
    (tmp_path / "next.html").write_text("<p>next</p>")
    start = (tmp_path / ("shell.html" if framed else "form.html")).as_uri()
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {exc}")
        try:
            page = launched.new_page()
            native = []
            page.on("dialog", lambda d: (native.append(d.type), d.accept()))

            def edit():
                page.goto(start)
                page.frames[-1].locator("#i").click()
                page.keyboard.type("a")

            edit()
            quiet_dialogs(page)
            page.goto((tmp_path / "next.html").as_uri())
            assert native == []
            got = take_dialogs(page, restore=True)
            assert [(d["type"], d["accepted"]) for d in got] == [("beforeunload", True)]
            assert take_dialogs(page) == []
            if not framed:
                assert page.evaluate("sessionStorage.ran") == "1"

            # Given back: the person leaving by hand is asked again.
            edit()
            quiet_dialogs(page)
            take_dialogs(page, restore=True)
            page.goto((tmp_path / "next.html").as_uri())
            assert native == ["beforeunload"]
        finally:
            launched.close()


def _held_by_a_dialog(kind):
    """A window whose page a dialog holds, seen from a second (server) connection."""
    from servicenow_mcp.browser._offload import blocking_dialog
    from servicenow_mcp.browser.login import _clear_dialog

    sync_api = _page()
    port = _free_port()
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True, args=[f"--remote-debugging-port={port}"])
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {exc}")
        try:
            launched.new_context().new_page()
            leave_dialogs_to_their_owner(launched)
            server = leave_dialogs_to_their_owner(
                p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            )
            page = server.contexts[0].pages[0]
            assert blocking_dialog(page) is None
            assert _clear_dialog(page) == {}
            if kind:
                page.evaluate(f"setTimeout(() => {{ window.r = {kind}('Session expired') }})")
                page.wait_for_timeout(300)
            cleared = _clear_dialog(page)
            still = blocking_dialog(page)
            return cleared, still
        finally:
            launched.close()


def test_an_alert_holding_the_page_is_closed_and_reported():
    cleared, still = _held_by_a_dialog("alert")
    assert cleared == {"dialog": {"type": "alert", "message": "Session expired"}}
    assert still is None


def test_a_confirm_holding_the_page_is_named_and_left_to_the_person():
    cleared, still = _held_by_a_dialog("confirm")
    assert cleared["status"] == "dialog_open"
    assert (cleared["type"], cleared["message"]) == ("confirm", "Session expired")
    assert still is not None and still["type"] == "confirm"


def test_the_login_hint_names_the_dialog_instead_of_a_slow_page():
    from servicenow_mcp.browser.login import describe

    said = describe({"status": "dialog_open", "type": "confirm", "message": "Leave?"})
    assert "'Leave?'" in said and "Answer it in the window" in said
    assert "kept loading" not in said
    assert "dialog" in describe({"status": "page_blocked"})


class _Timeout(Exception):
    pass


_Timeout.__name__ = "TimeoutError"


class _FakePage:
    """Answers the no-op script per a script of outcomes: True runs, False times out."""

    url = "https://test.service-now.com/login.do"

    def __init__(self, outcomes, held=None):
        self.outcomes = list(outcomes)
        self.asked = []
        if held is not None:
            self._mcp_held_dialog = held

    def wait_for_function(self, _expr, timeout=0):
        self.asked.append(timeout)
        if not self.outcomes.pop(0):
            raise _Timeout("blocked")


class _FakeDialog:
    def __init__(self, kind, handled=False):
        self.type, self.message, self.handled, self.accepted = kind, "Hello", handled, 0

    def accept(self):
        if self.handled:
            raise RuntimeError("Cannot accept dialog which is already handled!")
        self.accepted += 1


def test_a_slow_page_with_no_dialog_seen_is_waited_for_not_called_blocked():
    from servicenow_mcp.browser.login import PAGE_SETTLE_S, _clear_dialog

    page = _FakePage([False, True])
    assert _clear_dialog(page) == {}
    assert page.asked[1] == int(PAGE_SETTLE_S * 1000)


def test_a_page_that_never_runs_a_script_is_blocked_by_something_unnamed():
    from servicenow_mcp.browser.login import _clear_dialog, describe

    out = _clear_dialog(_FakePage([False, False]))
    assert out["status"] == "page_blocked" and "type" not in out
    assert "Look at the window" in describe(out)


def test_a_dialog_answered_since_is_forgotten_once_scripts_run():
    from servicenow_mcp.browser._offload import blocking_dialog

    page = _FakePage([True, False, True], held=_FakeDialog("confirm"))
    assert blocking_dialog(page) is None
    # A later slow moment is not blamed on the confirm that is long gone.
    assert blocking_dialog(page, patience_ms=5000) is None


def test_an_alert_already_answered_is_not_named_as_what_holds_the_page():
    from servicenow_mcp.browser.login import _clear_dialog

    stale = _FakeDialog("alert", handled=True)
    assert _clear_dialog(_FakePage([False, False, True], held=stale)) == {}
    blocked = _clear_dialog(_FakePage([False, False, False], held=stale))
    assert blocked["status"] == "page_blocked" and "message" not in blocked


def test_a_closed_page_is_not_a_dialog():
    from servicenow_mcp.browser._offload import blocking_dialog

    class Closed:
        def wait_for_function(self, *_a, **_k):
            raise RuntimeError("Target page, context or browser has been closed")

    assert blocking_dialog(Closed()) is None


def test_an_alert_that_comes_up_while_the_login_page_settles_does_not_hang_it():
    from servicenow_mcp.browser import login

    sync_api = _page()
    port = _free_port()
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True, args=[f"--remote-debugging-port={port}"])
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {exc}")
        try:
            launched.new_context().new_page()
            leave_dialogs_to_their_owner(launched)
            server = leave_dialogs_to_their_owner(
                p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            )
            page = server.contexts[0].pages[0]
            assert login._clear_dialog(page) == {}  # the first look is clean
            page.evaluate("setTimeout(() => alert('Your session has expired'), 700)")
            import time

            started = time.time()
            assert login._settle(page, timeout_s=20) is False
            assert time.time() - started < 10
            assert login._clear_dialog(page) == {
                "dialog": {"type": "alert", "message": "Your session has expired"}
            }
            assert login._settle(page, timeout_s=10) is True
        finally:
            launched.close()


def test_only_the_pages_own_navigation_ends_the_memory_of_its_dialog():
    from servicenow_mcp.browser import _offload

    class Page:
        def __init__(self):
            self.handlers = []

        def on(self, event, fn):
            self.handlers.append((event, fn))

    page = Page()
    first, second = _FakeDialog("confirm"), _FakeDialog("alert")
    first.page = second.page = page
    _offload._leave_dialog(first)
    _offload._leave_dialog(second)
    assert len(page.handlers) == 1  # one listener per page, however many dialogs
    _event, navigated = page.handlers[0]
    navigated(types.SimpleNamespace(parent_frame=object()))  # an iframe
    assert _offload.dialog_seen_on(page)
    navigated(types.SimpleNamespace(parent_frame=None))  # the page itself
    assert not _offload.dialog_seen_on(page)


def test_a_dialog_only_the_person_can_answer_is_brought_in_front_of_them():
    from servicenow_mcp.browser.login import _clear_dialog

    page = _FakePage([False, False], held=_FakeDialog("confirm"))
    page.fronted = 0
    page.bring_to_front = lambda: setattr(page, "fronted", page.fronted + 1)
    assert _clear_dialog(page)["status"] == "dialog_open"
    assert page.fronted == 1


def test_the_session_timeout_confirm_is_accepted_so_the_login_goes_on():
    from servicenow_mcp.browser.login import _clear_dialog

    class _Held(_FakePage):
        url = "https://test.service-now.com/session_timeout.do"

        def wait_for_function(self, _expr, timeout=0):
            self.asked.append(timeout)
            if not self.dialog.accepted:
                raise _Timeout("blocked")

    page = _Held([])
    page.dialog = _FakeDialog("confirm")
    page._mcp_held_dialog = page.dialog
    out = _clear_dialog(page)
    assert page.dialog.accepted == 1
    assert out == {"dialog": {"type": "confirm", "message": "Hello"}}


def test_a_confirm_on_any_other_page_is_still_the_persons():
    from servicenow_mcp.browser.login import _clear_dialog

    held = _FakeDialog("confirm")
    out = _clear_dialog(_FakePage([False, False], held=held))
    assert out["status"] == "dialog_open" and held.accepted == 0
