"""A tab waiting for a login or an MFA code comes to the front; nothing else does.

Tabs open behind on purpose (quiet_tab.py) so work in the debug window never
takes the keyboard. Measured: an MFA challenge then sat in a background tab
while the agent said "enter the code in tab 2" — the person had no idea one
was open. The sign-in is the one state that must be in front.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from servicenow_mcp.browser import login

HOST = "test.service-now.com"


class FakePage:
    def __init__(self, url, fields=()):
        self.url = url
        self.fields = set(fields)
        self.fronted = 0
        self.main_frame = object()
        self.frames = [self.main_frame]

    def wait_for_load_state(self, *a, **k):
        return None

    def locator(self, selector):
        hit = any(s.strip() in self.fields for s in selector.split(","))
        return SimpleNamespace(count=lambda: 1 if hit else 0)

    def bring_to_front(self):
        self.fronted += 1


class TestNeedsThePerson:
    @pytest.mark.parametrize(
        "url",
        [
            f"https://{HOST}/login.do",
            f"https://{HOST}/validate_multifactor_auth_code.do",
            f"https://{HOST}/multi_factor_auth_view.do?sysparm_x=1",
            f"https://{HOST}/session_timeout.do",
        ],
    )
    def test_login_and_mfa_urls(self, url):
        assert login.needs_the_person(FakePage(url)) is True

    def test_login_form_rendered_at_the_requested_url(self):
        page = FakePage(f"https://{HOST}/incident_list.do", fields={"input#user_password"})
        assert login.needs_the_person(page) is True

    def test_the_stop_after_a_login_that_worked_does_not(self):
        # Measured: auto-login succeeded and the window came forward at
        # login_redirect.do, on its way to the requested page.
        page = FakePage(f"https://{HOST}/login_redirect.do?sysparm_stack=no")
        assert login.needs_the_person(page) is False

    def test_a_form_on_that_stop_still_does(self):
        page = FakePage(f"https://{HOST}/login_redirect.do", fields={"input#user_password"})
        assert login.needs_the_person(page) is True

    def test_a_signed_in_page_does_not(self):
        assert login.needs_the_person(FakePage(f"https://{HOST}/now/nav/ui/home")) is False

    def test_a_password_field_on_a_page_under_test_does_not(self):
        # Taking focus for any password input is exactly the interruption the
        # quiet tabs exist to prevent.
        page = FakePage(f"https://{HOST}/sp?id=form", fields={"input[type='password']"})
        assert login.needs_the_person(page) is False

    def test_the_driven_tab_at_the_identity_provider(self):
        page = FakePage("https://idp.example.com/authorize")
        assert login.needs_the_person(page, HOST) is True

    def test_blank_tab_does_not(self):
        assert login.needs_the_person(FakePage("about:blank"), HOST) is False


class TestBringForward:
    def test_waiting_tab_is_brought_forward(self):
        page = FakePage(f"https://{HOST}/validate_multifactor_auth_code.do")
        assert login.bring_forward_for_sign_in(page) is True
        assert page.fronted == 1

    def test_working_tab_stays_behind(self):
        page = FakePage(f"https://{HOST}/incident.do")
        assert login.bring_forward_for_sign_in(page) is False
        assert page.fronted == 0


def _state():
    return SimpleNamespace(cdp_endpoint="http://127.0.0.1:9", instance_host=HOST)


def _with_pages(pages):
    @contextmanager
    def fake_cdp(endpoint):
        yield SimpleNamespace(contexts=[SimpleNamespace(pages=pages)])

    return patch.object(login, "cdp_browser", fake_cdp)


class TestShowSignIn:
    def test_the_mfa_tab_among_several_comes_forward(self):
        other = FakePage("https://example.com/mine")
        work = FakePage(f"https://{HOST}/incident.do")
        mfa = FakePage(f"https://{HOST}/validate_multifactor_auth_code.do")
        with _with_pages([other, work, mfa]):
            assert login.show_sign_in(_state()) == mfa.url
        assert (other.fronted, work.fronted, mfa.fronted) == (0, 0, 1)

    def test_someone_elses_tab_is_never_brought_forward(self):
        theirs = FakePage("https://example.com/login.do")
        with _with_pages([theirs, FakePage(f"https://{HOST}/home.do")]):
            assert login.show_sign_in(_state()) is None
        assert theirs.fronted == 0

    def test_nothing_pending_takes_nothing(self):
        work = FakePage(f"https://{HOST}/home.do")
        with _with_pages([work]):
            assert login.show_sign_in(_state(), driven_url=work.url) is None
        assert work.fronted == 0

    def test_a_broken_connection_is_not_an_error(self):
        @contextmanager
        def broken(endpoint):
            raise RuntimeError("gone")
            yield  # pragma: no cover

        with patch.object(login, "cdp_browser", broken):
            assert login.show_sign_in(_state()) is None


def test_both_doors_into_a_tab_check_for_a_pending_sign_in():
    """open_debug_window (after auto-login) and a navigation into a new tab."""
    import inspect

    from servicenow_mcp.browser import capture
    from servicenow_mcp.tools import browser_debug_tools as bdt

    assert "show_sign_in(state" in inspect.getsource(bdt.open_debug_window)
    assert inspect.getsource(capture).count("bring_forward_for_sign_in(page)") == 2
