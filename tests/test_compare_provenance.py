"""diff_local_component(compare_to, provenance=true): where each difference came from."""

from unittest.mock import MagicMock

import pytest

from servicenow_mcp.tools import sync_tools
from servicenow_mcp.tools.sync_tools import _classify_origin, attach_provenance

CTX = (MagicMock(), MagicMock())


@pytest.mark.parametrize(
    "left, committed, origin",
    [
        (None, set(), "no_update_record"),
        ({"update_set.name": "Default", "update_set.state": "in progress"}, set(), "default_set"),
        ({"update_set.name": "S1", "update_set.state": "ignore"}, set(), "ignored_set"),
        ({"update_set.name": "S1", "update_set.state": "in progress"}, set(), "in_progress_set"),
        ({"update_set.name": "S1", "update_set.state": "complete"}, set(), "complete_not_on_right"),
        (
            {"update_set.name": "S1", "update_set.state": "complete"},
            {"S1"},
            "committed_but_differs",
        ),
    ],
)
def test_each_origin(left, committed, origin):
    assert _classify_origin(left, committed) == origin


def _result(tmp_path):
    return {
        "left": str(tmp_path / "l"),
        "right": str(tmp_path / "r"),
        "summary": {},
        "components": [
            {
                "table": "sys_script",
                "sys_id": "a",
                "status": "different",
                "update_name": "sys_script_a",
            },
            {"table": "sys_choice", "sys_id": "b", "status": "different", "update_name": ""},
            {"table": "sys_script", "sys_id": "c", "status": "only_in_right", "update_name": "x"},
        ],
    }


def test_a_record_without_an_update_name_is_undetermined_not_unrecorded(tmp_path, monkeypatch):
    calls = []

    def rows(config, auth, names, extra, fields):
        calls.append((names, extra))
        if extra:  # right: committed
            return {"sys_script_a": {"remote_update_set.name": "S1", "sys_updated_on": "t"}}
        return {"sys_script_a": {"update_set.name": "S1", "update_set.state": "complete"}}

    monkeypatch.setattr(sync_tools, "_latest_rows", rows)
    monkeypatch.setattr(sync_tools, "_note_stale_right_cache", lambda *a: None)

    out = attach_provenance(_result(tmp_path), CTX, CTX)

    origins = [c.get("origin") for c in out["components"]]
    assert origins == ["committed_but_differs", "undetermined", None]
    assert calls[0][0] == ["sys_script_a"]
    assert out["summary"]["origins"] == {"committed_but_differs": 1, "undetermined": 1}


def test_a_failed_read_leaves_every_origin_undetermined(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("403")

    monkeypatch.setattr(sync_tools, "_latest_rows", boom)

    out = attach_provenance(_result(tmp_path), CTX, CTX)

    assert out["components"][0]["origin"] == "undetermined"
    assert "403" in out["provenance_error"]


def test_an_unconfigured_instance_says_so(tmp_path):
    out = attach_provenance(_result(tmp_path), None, CTX)
    assert "SERVICENOW_INSTANCE_CONFIG" in out["provenance_error"]
