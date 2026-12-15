"""login.sign_in_state: the tool decides whether a sign-in page waits for a person.

A runner stopped a whole run on a "multi-factor verification" title in a window
whose session was signed in — the next goto went straight through. The url and
title alone were handed over; the caller guessed.
"""

from unittest.mock import patch

from servicenow_mcp.browser import login
from servicenow_mcp.browser.login import _SESSION_PROBE_JS, sign_in_state

MFA = "https://test.service-now.com/validate_multifactor_auth_code.do"
FORM = "https://test.service-now.com/sc_task.do?sys_id=aaaa1111bbbb2222cccc3333dddd4444"


class _Locator:
    def count(self):
        return 0


class FakePage:
    """Answers location.href from a list of urls (one per read) and the probe."""

    def __init__(self, urls, probe=None):
        self.urls = list(urls)
        self.probe = probe
        self.probed = 0
        self.frames = []
        self.main_frame = None
        self.url = self.urls[0]

    def evaluate(self, expression):
        if expression == "location.href":
            return self.urls.pop(0) if len(self.urls) > 1 else self.urls[0]
        if expression == _SESSION_PROBE_JS:
            self.probed += 1
            return self.probe
        raise AssertionError(f"unexpected evaluate: {expression[:40]}")

    def locator(self, _selector):
        return _Locator()


def _state(page, settle_s=1.0):
    with patch.object(login.time, "sleep", lambda _s: None):
        return sign_in_state(page, settle_s=settle_s)


def test_a_tab_off_any_sign_in_page_says_nothing():
    page = FakePage([FORM])
    assert _state(page) is None
    assert page.probed == 0


def test_a_tab_that_moves_on_by_itself_passed_through():
    page = FakePage([MFA, MFA, FORM])
    assert _state(page) == {"needed": False, "state": "passed_through"}
    assert page.probed == 0


def test_a_leftover_sign_in_page_in_a_signed_in_window_needs_nobody():
    page = FakePage([MFA], probe={"status": 200, "token": True})
    verdict = _state(page, settle_s=0)
    assert verdict["needed"] is False
    assert verdict["state"] == "signed_in"
    assert "Navigate on" in verdict["because"]


def test_a_refused_session_with_its_own_token_needs_the_person():
    page = FakePage([MFA], probe={"status": 401, "token": True})
    verdict = _state(page, settle_s=0)
    assert (verdict["needed"], verdict["state"]) == (True, "signed_out")


def test_a_refusal_without_a_token_is_undetermined_never_signed_in():
    page = FakePage([MFA], probe={"status": 401, "token": False})
    verdict = _state(page, settle_s=0)
    assert verdict["needed"] is None
    assert verdict["state"] == "undetermined"
    assert "401" in verdict["because"]


def test_a_probe_that_raises_is_undetermined():
    page = FakePage([MFA])

    def boom(expression):
        if expression == "location.href":
            return MFA
        raise RuntimeError("Execution context was destroyed")

    page.evaluate = boom
    verdict = _state(page, settle_s=0)
    assert verdict["state"] == "undetermined"


def test_the_verdict_reaches_the_report():
    from servicenow_mcp.browser.report import compact

    verdict = {"needed": False, "state": "signed_in", "because": "x"}
    report = compact({"url": MFA, "sign_in": verdict}, artifacts_dir="/nonexistent-dir")
    assert report["sign_in"] == verdict
    assert "sign_in" not in compact({"url": FORM}, artifacts_dir="/nonexistent-dir")
