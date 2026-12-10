"""wait_for a JS condition, and goto/reload settling like input steps.

One day of scripted screen tests (2026-12-10): 838 fixed `wait` steps, 3.5s
median, 3,158s in all — 40% of the time spent inside act_in_debug_window. They
stood where a condition was the real question ("the prefill is complete",
"the portal page has drawn") and wait_for could only take a selector, so the
caller slept for the worst case every time.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from servicenow_mcp.browser import actions
from servicenow_mcp.tools import browser_debug_tools as tools


class Frame:
    """A document that answers `!!(<condition>)` from a script, one per read."""

    def __init__(self, answers, url="https://dev.example.com/sp"):
        self.answers = list(answers)
        self.url = url
        self.sources = []

    def evaluate(self, script):
        self.sources.append(script)
        answer = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Page(Frame):
    def __init__(self, answers, children=()):
        super().__init__(answers)
        self.children = list(children)
        self.main_frame = object()

    @property
    def frames(self):
        return [self.main_frame, *self.children]


TRUE = {"ok": True, "value": True, "type": "boolean"}
FALSE = {"ok": True, "value": False, "type": "boolean"}
THREW = {"ok": False, "error": "g_form is not defined", "threw": True}


def _condition(value, timeout_ms=None):
    raw = {"action": "wait_for", "value": value}
    if timeout_ms:
        raw["timeout_ms"] = timeout_ms
    return actions.normalize([raw])[0]


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setattr(actions, "_RESOLVE_POLL_S", 0.0)


# --- normalize -----------------------------------------------------------


def test_wait_for_takes_a_condition_instead_of_a_selector():
    step = _condition("g_form.getMissingFields().length == 0")
    assert step["selector"] is None
    assert step["value"] == "g_form.getMissingFields().length == 0"


def test_wait_for_with_neither_says_both_ways():
    with pytest.raises(ValueError, match="selector, or a JS condition in value"):
        actions.normalize([{"action": "wait_for"}])


def test_wait_for_with_both_is_refused_not_guessed():
    with pytest.raises(ValueError, match="not both"):
        actions.normalize([{"action": "wait_for", "selector": "#x", "value": "true"}])


# --- the wait ------------------------------------------------------------


def test_the_condition_ends_the_wait_as_soon_as_it_holds():
    page = Page([FALSE, FALSE, TRUE])

    out = actions._run_step(page, _condition("ready()"), 1)

    assert out["condition"] == "true"
    assert "frame" not in out
    assert len(page.sources) == 3
    # Truthiness is decided in the page, by JavaScript.
    assert "!!(ready())" in page.sources[0]


def test_a_form_in_gsft_main_is_found_in_its_frame():
    form = Frame([FALSE, TRUE], url="https://dev.example.com/universal_request.do?sys_id=1")
    page = Page([THREW], children=[form])

    out = actions._run_step(page, _condition("g_form.getMissingFields().length == 0"), 1)

    assert out["condition"] == "true"
    assert out["frame"] == "universal_request.do"


def test_a_throw_is_not_yet_never_done():
    page = Page([THREW, THREW, TRUE])

    assert actions._run_step(page, _condition("g_form.isNewRecord()"), 1)["condition"] == "true"


def test_a_timeout_says_what_the_last_read_was():
    page = Page([FALSE])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _condition("done()", timeout_ms=100), 4)

    assert excinfo.value.index == 4
    assert "waiting for `done()` to be true" in str(excinfo.value)
    assert "last read: false" in str(excinfo.value)


def test_a_timeout_on_a_condition_that_only_threw_says_so():
    page = Page([THREW])

    with pytest.raises(actions.ActionError, match="last read: threw: g_form is not defined"):
        actions._run_step(page, _condition("g_form.x", timeout_ms=100), 1)


def test_a_statement_fails_at_once_instead_of_polling_to_the_timeout():
    bad = {"ok": False, "error": "Not a single expression: Unexpected token ';'"}
    page = Page([bad])

    with pytest.raises(actions.ActionError, match="Not a single expression"):
        actions._run_step(page, _condition("a = 1; b", timeout_ms=60_000), 1)
    assert len(page.sources) == 1


# --- navigation settles --------------------------------------------------


@pytest.mark.parametrize("step", [{"action": "goto", "value": "/sp"}, {"action": "reload"}])
def test_navigation_settles_before_the_next_step_reads(step):
    steps = actions.normalize([step, {"action": "eval", "value": "1"}])
    assert actions.settles_after(steps, 1) is True


# --- the tool's gates ----------------------------------------------------


def _act(actions_, **extra):
    return tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=actions_, **extra),
    )


def test_a_condition_needs_no_eval_approval(monkeypatch):
    # Same footing as inspect_debug_window(evaluate=...): one expression, read.
    reached = []
    monkeypatch.setattr(tools, "find_window", lambda a: reached.append(1))

    result = _act([{"action": "wait_for", "value": "g_form.getMissingFields().length == 0"}])

    assert "eval_steps" not in result
    assert reached == [1]


def test_a_condition_that_posts_to_the_script_runner_is_gated(monkeypatch):
    monkeypatch.setattr(tools, "find_window", lambda a: pytest.fail("must not reach the window"))

    result = _act([{"action": "wait_for", "value": "fetch('/sys.scripts.do', {method:'POST'})"}])

    assert result["success"] is False
    assert result["script_exec_steps"] == [1]


def test_a_condition_that_impersonates_meets_the_named_approval(monkeypatch):
    monkeypatch.setattr(tools, "find_window", lambda a: pytest.fail("must not reach the window"))

    result = _act(
        [{"action": "wait_for", "value": "fetch('/api/now/ui/impersonate/bob', {method:'POST'})"}]
    )

    assert result["success"] is False
    assert result["needs"] == "confirm_impersonate"
