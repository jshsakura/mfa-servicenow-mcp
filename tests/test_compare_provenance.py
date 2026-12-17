"""diff_local_component(compare_to, provenance=true): where each difference came from."""

import json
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
        return {"sys_script_a": {"update_set.name": "S1", "update_set.state": "complete"}}

    def committed(config, auth, set_names):
        # The right side is asked by the LEFT set's name, as the set travels.
        assert set_names == ["S1"]
        return {"S1": {"name": "S1", "state": "committed", "sys_updated_on": "t"}}

    monkeypatch.setattr(sync_tools, "_latest_rows", rows)
    monkeypatch.setattr(sync_tools, "_committed_sets", committed)
    monkeypatch.setattr(sync_tools, "_note_stale_right_cache", lambda *a: None)

    out = attach_provenance(_result(tmp_path), CTX, CTX)

    origins = [c.get("origin") for c in out["components"]]
    assert origins == ["committed_but_differs", "undetermined", None]
    assert calls[0][0] == ["sys_script_a"]
    assert out["summary"]["origins"] == {"committed_but_differs": 1, "undetermined": 1}
    assert out["summary"]["origins_by_table"] == {
        "sys_script": {"committed_but_differs": 1},
        "sys_choice": {"undetermined": 1},
    }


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


def test_each_root_names_its_own_instance(tmp_path):
    import json

    from servicenow_mcp.tools.sync_tools import _root_instance_url

    root = tmp_path / "qa" / "global"
    (root / "sys_script").mkdir(parents=True)
    (root / "sys_script" / "_download.json").write_text(
        json.dumps({"full": {"instance_url": "https://test.service-now.com"}})
    )
    # A settings file further up names another instance; the root's own
    # download records win.
    (tmp_path / "_settings.json").write_text(json.dumps({"url": "https://other.service-now.com"}))

    assert _root_instance_url(root) == "https://test.service-now.com"


def test_tables_narrows_the_compare_and_counts_per_table(tmp_path):
    import json

    from servicenow_mcp.tools.sync_tools import _diff_local_roots

    def root(label, label_value):
        r = tmp_path / label / "global"
        for table in ("sys_choice", "sys_dictionary"):
            d = r / table / "k"
            d.mkdir(parents=True)
            (d / "_metadata.json").write_text(
                json.dumps({"sys_id": "aaaa1111bbbb2222cccc3333dddd4444", "label": label_value})
            )
            (r / table / "_map.json").write_text(
                json.dumps({"k": "aaaa1111bbbb2222cccc3333dddd4444"})
            )
        return r

    left, right = root("l", "A"), root("r", "B")
    full = _diff_local_roots(left, right, 3)
    assert full["summary"]["by_table"] == {
        "sys_choice": {"different": 1},
        "sys_dictionary": {"different": 1},
    }
    narrowed = _diff_local_roots(left, right, 3, tables=["sys_choice"])
    assert [c["table"] for c in narrowed["components"]] == ["sys_choice"]


def test_a_subclass_row_in_a_parent_download_uses_its_own_class(tmp_path):
    import json

    from servicenow_mcp.tools.sync_tools import _update_name

    meta = tmp_path / "_metadata.json"
    meta.write_text(json.dumps({"sys_class_name": "catalog_ui_policy"}))
    hit = ({"_metadata": meta}, tmp_path, "aaaa1111bbbb2222cccc3333dddd4444")
    assert _update_name("sys_ui_policy", hit) == (
        "catalog_ui_policy_aaaa1111bbbb2222cccc3333dddd4444"
    )


def test_a_right_table_with_no_download_record_is_undetermined_not_old(tmp_path):
    import json
    from unittest.mock import patch

    right = tmp_path / "r"
    (right / "global" / "sp_widget").mkdir(parents=True)
    (right / "global" / "sp_widget" / "_map.json").write_text(json.dumps({}))
    result = {"right": str(right)}
    rows = [{"name": "S1", "sys_updated_on": "2026-01-02 00:00:00"}]
    with patch.object(sync_tools, "sn_query_page", return_value=(rows, 1)):
        sync_tools._note_stale_right_cache(result, CTX, {"sp_widget"})
    assert "older" not in result["cache_freshness"]
    assert "undetermined for sp_widget" in result["cache_freshness"]


def test_save_to_writes_every_component_and_answers_with_the_summary(tmp_path):
    from servicenow_mcp.tools.sync_tools import save_compare_result

    comps = [{"table": "sp_widget", "name": f"w{i}", "status": "modified"} for i in range(300)]
    result = {
        "mode": "compare_local_roots",
        "left": str(tmp_path),
        "right": "/r",
        "components": comps,
        "summary": {"total": 300},
    }

    out = save_compare_result(result, "_compare/dev_vs_qa.json")

    saved = tmp_path / "_compare" / "dev_vs_qa.json"
    assert out["saved_to"] == str(saved) and out["components_saved"] == 300
    assert "components" not in out and out["summary"] == {"total": 300}
    assert len(json.loads(saved.read_text())["components"]) == 300


def test_a_failed_save_keeps_the_inline_answer(tmp_path):
    from servicenow_mcp.tools.sync_tools import save_compare_result

    blocker = tmp_path / "file"
    blocker.write_text("x")
    result = {"mode": "compare_local_roots", "left": str(tmp_path), "components": [{}]}

    out = save_compare_result(result, str(blocker / "out.json"))

    assert "save_error" in out and out["components"] == [{}]


def test_child_rows_take_their_parents_update(tmp_path, monkeypatch):
    # A choice and a list element have no update of their own; the change is
    # recorded under the choice list and the list layout.
    result = {
        "left": str(tmp_path / "l"),
        "right": str(tmp_path / "r"),
        "summary": {},
        "components": [
            {
                "table": "sys_choice",
                "sys_id": "c1",
                "status": "different",
                "update_name": "",
                "parent_ref": {"update_name": "sys_choice_incident_u_state"},
            },
            {
                "table": "sys_ui_list_element",
                "sys_id": "e1",
                "status": "only_in_left",
                "update_name": "",
                "parent_ref": {
                    "table": "sys_ui_list",
                    "sys_id": "aaaa1111bbbb2222cccc3333dddd4444",
                },
            },
            {
                "table": "sys_ui_element",
                "sys_id": "f1",
                "status": "different",
                "update_name": "",
                "parent_ref": {"update_name": "sys_choice_never_recorded"},
            },
        ],
    }
    read = []

    def parents(config, auth, **kw):
        read.append(kw["table"])
        return [
            {"sys_id": "aaaa1111bbbb2222cccc3333dddd4444", "sys_update_name": "sys_ui_list_t_null"}
        ]

    def rows(config, auth, names, extra, fields):
        assert sorted(names) == [
            "sys_choice_incident_u_state",
            "sys_choice_never_recorded",
            "sys_ui_list_t_null",
        ]
        state = {"update_set.name": "S2", "update_set.state": "in progress"}
        return {"sys_choice_incident_u_state": state, "sys_ui_list_t_null": state}

    monkeypatch.setattr(sync_tools, "sn_query_all", parents)
    monkeypatch.setattr(sync_tools, "_latest_rows", rows)
    monkeypatch.setattr(sync_tools, "_committed_sets", lambda *a: {})
    monkeypatch.setattr(sync_tools, "_note_stale_right_cache", lambda *a: None)

    comps = attach_provenance(result, CTX, CTX)["components"]

    assert read == ["sys_ui_list"]
    assert [c["origin"] for c in comps] == ["in_progress_set", "in_progress_set", "undetermined"]
    assert comps[0]["via_parent"] == "sys_choice_incident_u_state"
    assert comps[1]["via_parent"] == "sys_ui_list_t_null"
    assert comps[1]["update_set"]["name"] == "S2"


def test_parent_ref_is_read_off_the_child_row(tmp_path):
    def hit(meta):
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.json"
        path.write_text(json.dumps(meta))
        return ({sync_tools._METADATA_FIELD: path}, tmp_path, "x")

    assert sync_tools._parent_ref("sys_choice", hit({"name": "incident", "element": "state"})) == {
        "update_name": "sys_choice_incident_state"
    }
    assert sync_tools._parent_ref("sys_ui_element", hit({"sys_ui_section": "s1"})) == {
        "table": "sys_ui_section",
        "sys_id": "s1",
    }
    assert sync_tools._parent_ref("sys_ui_element", hit({})) == {}
