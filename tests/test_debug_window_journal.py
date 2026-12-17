"""The run journal: one line of facts per act_in_debug_window call."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from servicenow_mcp.browser import journal, window
from servicenow_mcp.tools import browser_debug_tools as tools


def _state():
    return window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=1.0
    )


def _wire(monkeypatch, tmp_path, raw):
    state = _state()
    seen = {}
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: str(tmp_path / "imp.json"))
    monkeypatch.setattr(tools, "_window_account", lambda c, a, s: "alice")

    def _act(state, **kw):
        seen.update(kw)
        out = dict(raw)
        if kw.get("screenshot") != "none" or (kw.get("shot_on_fail") and raw.get("failed_step")):
            out["screenshot"] = kw["screenshot_path"]
        return out

    monkeypatch.setattr(tools, "act", _act)
    return seen


def _call(actions, **extra):
    return tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=actions, **extra),
    )


_RAN = {
    "url_before": "https://dev.example.com/change_request.do?sys_id=aaaa1111bbbb2222cccc3333dddd4444",
    "title_before": "CHG0001",
    "url": "https://dev.example.com/esc?id=ticket&table=change_request&sys_id=aaaa1111bbbb2222cccc3333dddd4444",
    "title": "Ticket",
    "seq": 3,
    "events": [
        {"kind": "console", "level": "error", "msg": "boom"},
        {"kind": "xhr", "method": "POST", "url": "/api/x", "status": 403},
    ],
    "steps": [
        {
            "step": 1,
            "action": "fill",
            "ok": True,
            "target": {"tag": "input", "id": "pw", "type": "password"},
        },
        {
            "step": 2,
            "action": "fill",
            "ok": True,
            "target": {"tag": "input", "id": "short_description", "type": "text"},
        },
        {
            "step": 3,
            "action": "click",
            "ok": True,
            "target": {"tag": "button", "text": "Approve", "id": "approve"},
        },
    ],
    "page_state": {"alerts": ["Change approved"]},
    "dialogs": [],
    "failed_step": None,
    "skipped": 0,
    "effective_user": {"user": "bob"},
    "form_record": {
        "table": "change_request",
        "sys_id": "aaaa1111bbbb2222cccc3333dddd4444",
        "number": "CHG0001",
    },
}

_ACTIONS = [
    {"action": "fill", "selector": "#pw", "value": "hunter2"},
    {"action": "fill", "selector": "#short_description", "value": "sample text"},
    {"action": "click", "selector": "#approve"},
]


def _lines(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def test_each_call_appends_one_line_of_facts(monkeypatch, tmp_path):
    seen = _wire(monkeypatch, tmp_path, _RAN)
    path = str(tmp_path / "run.jsonl")

    result = _call(_ACTIONS, journal=path, journal_step="3 Approve change")
    _call(_ACTIONS, journal=path)

    assert result["journal"] == {"written": True, "path": path, "lines": 1}
    assert seen["journal"] is True
    line = _lines(path)[0]
    assert line["step"] == "3 Approve change"
    assert line["instance"] and line["host"] == "dev.example.com"
    assert line["impersonating"] == {"as": "bob", "original": "alice"}
    assert line["before"]["screen"] == "platform"
    assert (
        "/now/nav/ui/classic/params/target/change_request.do%3Fsys_id%3D"
        in line["before"]["framed_url"]
    )
    assert line["after"]["screen"] == "portal"
    assert line["after"]["record"]["number"] == "CHG0001"
    assert [s["action"] for s in line["steps"]] == ["fill", "fill", "click"]
    assert line["steps"][2]["target"]["text"] == "Approve"
    assert line["outcome"]["alerts"] == ["Change approved"]
    assert line["outcome"]["console_errors"] == 1
    assert line["outcome"]["failed_requests"][0]["status"] == 403
    assert len(_lines(path)) == 2


def test_a_password_is_never_written_and_an_unread_field_is_masked(monkeypatch, tmp_path):
    raw = dict(_RAN)
    raw["steps"] = [
        dict(_RAN["steps"][0]),
        dict(_RAN["steps"][1]),
        {"step": 3, "action": "fill", "ok": True},
    ]
    _wire(monkeypatch, tmp_path, raw)
    path = str(tmp_path / "run.jsonl")

    _call(
        _ACTIONS[:2] + [{"action": "fill", "selector": "#x", "value": "maybe secret"}], journal=path
    )

    text = open(path, encoding="utf-8").read()
    assert "hunter2" not in text and "maybe secret" not in text
    steps = _lines(path)[0]["steps"]
    assert steps[0]["value"] == journal.MASK
    assert steps[1]["value"] == "sample text"
    assert "unread" in steps[2]["value_note"]


def test_the_response_does_not_carry_journal_only_fields(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _RAN)

    result = _call(_ACTIONS, journal=str(tmp_path / "run.jsonl"), journal_screenshot="always")

    assert all("target" not in step for step in result["steps"])
    # Taken for the journal; the caller asked for no screenshot to look at.
    assert "screenshot" not in result and "screenshot_cost" not in result
    shot = _lines(str(tmp_path / "run.jsonl"))[0]["screenshot"]
    assert shot.startswith(str(tmp_path / "run_shots"))


def test_a_failed_step_is_captured_beside_the_journal(monkeypatch, tmp_path):
    raw = dict(_RAN, failed_step=3)
    raw["steps"] = _RAN["steps"][:2] + [
        {"step": 3, "action": "click", "ok": False, "error": "covered"}
    ]
    seen = _wire(monkeypatch, tmp_path, raw)

    _call(_ACTIONS, journal=str(tmp_path / "run.jsonl"))

    assert seen["shot_on_fail"] is True and seen["screenshot"] == "none"
    line = _lines(str(tmp_path / "run.jsonl"))[0]
    assert line["outcome"]["ok"] is False and line["outcome"]["failed_step"] == 3
    assert line["steps"][2]["error"] == "covered"
    assert "run_shots" in line["screenshot"]


def test_no_journal_means_no_extra_reads(monkeypatch, tmp_path):
    seen = _wire(monkeypatch, tmp_path, _RAN)

    result = _call(_ACTIONS)

    assert seen["journal"] is False and seen["shot_on_fail"] is False
    assert "journal" not in result


def test_a_call_that_stops_early_says_its_line_is_missing(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, _RAN)
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: None)

    result = _call(_ACTIONS, journal=str(tmp_path / "run.jsonl"))

    assert result["journal"]["written"] is False


def test_a_run_name_lands_under_debug_journals(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert journal.resolve_path("sr test 1") == str(tmp_path / "debug_journals" / "sr test 1.jsonl")
    assert journal.resolve_path("out/run.jsonl") == str(tmp_path / "out" / "run.jsonl")
    with pytest.raises(ValueError):
        journal.resolve_path("  ")


@pytest.mark.parametrize(
    "url, screen",
    [
        ("https://x/incident.do?sys_id=aaaa1111bbbb2222cccc3333dddd4444", "platform"),
        ("https://x/now/nav/ui/classic/params/target/incident.do", "platform"),
        ("https://x/now/sow/home", "workspace"),
        ("https://x/esc?id=sc_cat_item&sys_id=1", "portal"),
    ],
)
def test_the_screen_is_named_from_the_url(url, screen):
    assert journal.screen_of(url)["screen"] == screen


def test_a_bad_screenshot_mode_is_refused():
    result = _call(_ACTIONS, journal="r", journal_screenshot="sometimes")

    assert result["success"] is False and "on_fail" in result["error"]


# ---------------------------------------------------------------------------
# actions.py — what a journaled step reads before it acts
# ---------------------------------------------------------------------------


def _step(**overrides):
    base = {
        "action": "click",
        "selector": "#approve",
        "value": None,
        "key": None,
        "ms": 0,
        "timeout_ms": 500,
        "state": "visible",
    }
    base.update(overrides)
    return base


def test_a_journaled_click_reads_what_it_pressed_first(monkeypatch):
    from test_debug_window import FakeLocator, FakePage

    from servicenow_mcp.browser import actions

    monkeypatch.setattr(
        FakeLocator,
        "evaluate",
        lambda self, js, timeout=None: {"tag": "button", "text": "Approve"},
        raising=False,
    )
    page = FakePage(known=["#approve"])

    journaled = actions._run_step(page, _step(), 1, {"journal": True})
    plain = actions._run_step(page, _step(), 1, {})

    assert journaled["target"] == {"tag": "button", "text": "Approve"}
    assert "target" not in plain


def test_a_target_that_cannot_be_read_never_fails_the_step():
    from test_debug_window import FakePage

    from servicenow_mcp.browser import actions

    page = FakePage(known=["#approve"])

    out = actions._run_step(page, _step(), 1, {"journal": True})

    assert "target" not in out


def test_emails_and_phone_numbers_never_reach_the_journal_file(tmp_path):
    from servicenow_mcp.browser import journal as jr

    path = str(tmp_path / "run" / "journal.jsonl")
    line = {
        "steps": [{"result": "Alice alice@example.com"}],
        "contact": ["010-1234-5678", "02 123 4567", "010•1234•5678", "01012345678"],
        "keep": {
            "sys_id": "aaaa1111bbbb2222cccc3333dddd4444",
            "at": 1797480419.64,
            "n": "RITM0010001",
        },
    }
    jr.append(path, line)
    text = open(path, encoding="utf-8").read()

    assert "example.com" not in text and "1234" not in text and "5678" not in text
    kept = json.loads(text)
    assert kept["keep"] == line["keep"]
    assert kept["steps"][0]["result"] == "Alice ••••@••••"
