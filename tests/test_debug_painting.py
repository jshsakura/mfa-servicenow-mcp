"""A window that stopped drawing says so, and never costs the steps their results."""

import pytest

from servicenow_mcp.browser import capture, painting, report


class _Page:
    def __init__(self, drew, shot_error=""):
        self.drew, self.shot_error = drew, shot_error

    def evaluate(self, script, *args):
        if "requestAnimationFrame(() => done" in script:
            if isinstance(self.drew, Exception):
                raise self.drew
            return self.drew
        return None

    def screenshot(self, **kwargs):
        raise RuntimeError(self.shot_error)


def test_a_dark_display_is_named_as_the_cause(monkeypatch):
    monkeypatch.setattr(painting, "display_asleep", lambda: True)

    assert "display is off" in painting.not_drawing(_Page(False))


@pytest.mark.parametrize("asleep", [False, None])
def test_no_frame_with_no_dark_display_is_only_a_possible_cause(monkeypatch, asleep):
    monkeypatch.setattr(painting, "display_asleep", lambda: asleep)

    said = painting.not_drawing(_Page(False))
    assert "can be the cause" in said and "display is off" not in said


@pytest.mark.parametrize("answer", [True, None, RuntimeError("navigating")])
def test_a_drawn_frame_or_no_answer_says_nothing(monkeypatch, answer):
    monkeypatch.setattr(painting, "display_asleep", lambda: True)

    assert painting.not_drawing(_Page(answer)) == ""


def test_a_stuck_screenshot_is_a_note_not_an_exception(monkeypatch, tmp_path):
    # It used to raise, and the caller lost what every step had already done.
    monkeypatch.setattr(painting, "display_asleep", lambda: True)
    page = _Page(False, "Page.screenshot: Timeout 15000ms exceeded.\nCall log:\n  - noise")

    shot, note = capture._screenshot(
        page, mode="viewport", selector=None, destination=str(tmp_path / "s.png")
    )

    assert shot is None
    assert "Timeout 15000ms" in note["not_captured"]
    assert "display is off" in note["not_captured"]
    assert "Call log" not in note["not_captured"]


def test_the_display_read_never_raises():
    assert painting.display_asleep() in (True, False, None)


def test_the_report_says_a_picture_was_asked_for_and_not_taken(tmp_path):
    raw = {"screenshot": None, "screenshot_note": {"not_captured": "Timeout"}, "events": []}

    out = report.compact(raw, artifacts_dir=str(tmp_path))

    assert out["screenshot_note"] == {"not_captured": "Timeout"}
    assert "screenshot" not in out
