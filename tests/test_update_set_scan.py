"""commit runs the Update Set Scan itself and completes only on a proved-clean result."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from servicenow_mcp.services import changeset
from servicenow_mcp.services import update_set_scan as scan
from servicenow_mcp.utils.config import AuthType

SET_ID = "aaaa1111bbbb2222cccc3333dddd4444"
PROGRESS = "bbbb2222cccc3333dddd4444eeee5555"
RESULT = "cccc3333dddd4444eeee5555ffff6666"


def _config(auth=AuthType.BROWSER):
    return SimpleNamespace(
        auth=SimpleNamespace(type=auth), instance_url="https://dev.example.com", timeout=30
    )


def _wire(monkeypatch, *, tracker=("2",), result_state="complete", findings=(), total=None):
    """tracker: the states the tracker reports on successive polls."""
    polls = list(tracker)
    reads = []

    def _read(config, auth_manager, table, query, fields, limit):
        reads.append((table, query))
        if table == "sys_execution_tracker":
            state = polls.pop(0) if len(polls) > 1 else polls[0]
            return [{"state": state, "percent_complete": "40", "message": ""}], 1
        if table == "scan_result":
            return [{"sys_id": RESULT, "number": "SR0010", "state": result_state}], 1
        if table == "scan_finding":
            rows = [
                {
                    "check.name": f"check {i}",
                    "check.priority": "1",
                    "source_table": "sys_script",
                    "source": SET_ID,
                    "finding_details": "detail",
                }
                for i in range(len(findings))
            ]
            return rows, (len(rows) if total is None else total)
        raise AssertionError(table)

    monkeypatch.setattr(scan, "_trigger", lambda c, a, s: {"progress_id": PROGRESS})
    monkeypatch.setattr(scan, "_read", _read)
    return reads


def test_the_processor_answer_is_read_from_the_glideajax_xml():
    body = '<?xml version="1.0"?><xml answer="{&quot;status&quot;:0,&quot;progressId&quot;:&quot;abc&quot;}"/>'

    assert scan._answer_of(body) == {"status": 0, "progressId": "abc"}
    assert scan._answer_of("<html>login</html>") is None


def test_a_clean_scan_is_proved_step_by_step(monkeypatch):
    reads = _wire(monkeypatch, tracker=("1", "2"))

    out = scan.scan_update_set(_config(), MagicMock(), SET_ID, sleep=lambda s: None)

    assert out["clean"] is True and out["unmuted_findings"] == 0
    assert out["result"]["number"] == "SR0010"
    assert ("scan_result", f"progress_id={PROGRESS}") in reads
    assert ("scan_finding", f"result={RESULT}^muted=false") in reads


def test_findings_are_listed_and_the_set_is_not_clean(monkeypatch):
    _wire(monkeypatch, findings=[1, 2], total=40)

    out = scan.scan_update_set(_config(), MagicMock(), SET_ID, sleep=lambda s: None)

    assert out["clean"] is False and out["unmuted_findings"] == 40
    assert out["findings"][0]["check"] == "check 0"
    assert out["findings_omitted"] == 38


def test_a_scan_still_running_at_the_deadline_is_not_a_pass(monkeypatch):
    _wire(monkeypatch, tracker=("1",))

    out = scan.scan_update_set(_config(), MagicMock(), SET_ID, deadline_s=0, sleep=lambda s: None)

    assert out["clean"] is False and "still running" in out["why"]


def test_a_result_that_did_not_complete_is_not_a_pass(monkeypatch):
    _wire(monkeypatch, result_state="failed")

    out = scan.scan_update_set(_config(), MagicMock(), SET_ID, sleep=lambda s: None)

    assert out["clean"] is False and "failed" in out["why"]


def test_without_a_browser_session_the_scan_is_unproved_not_skipped():
    out = scan.scan_update_set(_config(AuthType.BASIC), MagicMock(), SET_ID)

    assert out == {"ran": False, "clean": False, "why": out["why"]}
    assert "browser" in out["why"]


# ---------------------------------------------------------------------------
# commit — the gate
# ---------------------------------------------------------------------------


def _commit(monkeypatch, scan_result, entries=3, **kw):
    info = {
        "set": {
            "sys_id": SET_ID,
            "name": "my set",
            "state": "in progress",
            "application": "global",
        },
        "description": "",
        "entries": entries,
        "entries_by_type": {"Business Rule": entries},
        "you": "alice",
        "is_current": False,
    }
    monkeypatch.setattr(changeset, "_commit_preflight", lambda c, a, s: dict(info))
    scans = []

    def _scan_it(c, a, s):
        scans.append(s)
        return scan_result

    monkeypatch.setattr(scan, "scan_update_set", _scan_it)
    written = []
    monkeypatch.setattr(
        changeset,
        "_write_in_set_app",
        lambda c, a, s, fn, set_app: written.append(s) or {"success": True, "written": True},
    )
    out = changeset.commit(_config(), MagicMock(), changeset_id=SET_ID, **kw)
    return out, scans, written


_FOUND = {"ran": True, "clean": False, "unmuted_findings": 2, "findings": [{"check": "x"}]}


def test_a_set_with_findings_is_not_completed(monkeypatch):
    out, scans, written = _commit(monkeypatch, _FOUND)

    assert scans == [SET_ID] and written == []
    assert out["error"] == "SCAN_NOT_CLEAN"
    assert out["approvals_needed"]["confirm_scan"] == "my set"
    assert out["preflight"]["scan"]["unmuted_findings"] == 2


def test_the_user_can_accept_the_findings_by_naming_the_set(monkeypatch):
    out, _, written = _commit(monkeypatch, _FOUND, confirm_scan="My Set")

    assert written == [SET_ID]


def test_a_clean_scan_lets_the_commit_through(monkeypatch):
    out, _, written = _commit(monkeypatch, {"ran": True, "clean": True, "unmuted_findings": 0})

    assert written == [SET_ID]


def test_the_preview_writes_nothing_so_it_points_at_the_scan_action(monkeypatch):
    # The scan writes its own result records; dry_run promises nothing is written.
    out, scans, written = _commit(monkeypatch, _FOUND, dry_run=True)

    assert scans == [] and written == []
    assert out["dry_run"] is True and out["success"] is True
    assert any("action='scan'" in note for note in out["notes"])


def test_the_scan_action_reports_without_completing(monkeypatch):
    monkeypatch.setattr(scan, "scan_update_set", lambda c, a, s: _FOUND)

    out = changeset.scan(_config(), MagicMock(), changeset_id=SET_ID)

    assert out["success"] is False and out["scan"]["unmuted_findings"] == 2
    assert "2 unmuted" in out["message"]


def test_an_unrunnable_scan_blocks_like_findings_do(monkeypatch):
    out, _, written = _commit(
        monkeypatch, {"ran": False, "clean": False, "why": "the scan processor gave no answer"}
    )

    assert written == [] and out["error"] == "SCAN_NOT_CLEAN"
    assert any("gave no answer" in note for note in out["notes"])


def test_an_empty_set_has_nothing_to_scan(monkeypatch):
    out, scans, written = _commit(monkeypatch, _FOUND, entries=0)

    assert scans == [] and written == [SET_ID]


def test_a_dry_run_scan_starts_nothing(monkeypatch):
    from servicenow_mcp.tools import changeset_tools

    monkeypatch.setattr(scan, "_trigger", lambda *a: (_ for _ in ()).throw(AssertionError("ran")))
    params = changeset_tools.ManageChangesetParams(action="scan", changeset_id=SET_ID, dry_run=True)

    out = changeset_tools.manage_changeset(_config(), MagicMock(), params)

    assert out["dry_run"] is True and out["written"] is False
