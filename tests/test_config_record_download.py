"""Configuration records (catalog / config families): whole record, stored values,
scope taken from the parent where the table has none, and local comparison by
value rather than by file."""

import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.tools.source_tools import (
    SOURCE_CONFIG,
    DownloadSourcesParams,
    SearchServerCodeParams,
    download_server_sources,
)
from servicenow_mcp.tools.sync_tools import _diff_local_roots
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig
from servicenow_mcp.utils.sync_anchor import anchor_matches_disk

ID_A = "aaaa1111bbbb2222cccc3333dddd4444"
ID_B = "bbbb2222cccc3333dddd4444eeee5555"
ID_ITEM = "cccc3333dddd4444eeee5555ffff6666"
ID_SECTION = "dddd4444eeee5555ffff6666aaaa7777"


@pytest.fixture()
def config() -> ServerConfig:
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="admin", password="password"),
        ),
    )


class FakeInstance:
    def __init__(self, rows: Dict[str, List[Dict[str, Any]]], extra=None):
        self.rows = rows
        self.extra = extra or {}
        self.calls: List[Dict[str, str]] = []

    def __call__(self, config, auth_manager, *, table, query, fields, **_kw):
        self.calls.append({"table": table, "query": query, "fields": fields})
        if fields.startswith("sys_id,") and table in self.extra:
            return list(self.extra[table])
        return [dict(r) for r in self.rows.get(table, [])]

    def body_calls(self, table):
        return [c for c in self.calls if c["table"] == table and c["fields"] == ""]


def _run(config, tmp_path, fake, **kw):
    params = DownloadSourcesParams(output_dir=str(tmp_path), **kw)
    with (
        patch("servicenow_mcp.tools.source_tools.sn_query_all", side_effect=fake),
        patch("servicenow_mcp.tools.source_tools.sn_query_page", return_value=([], 0)),
        patch(
            "servicenow_mcp.tools.source_tools.apply_scope_namespace",
            side_effect=lambda c, a, p: (p, None),
        ),
    ):
        return download_server_sources(config, MagicMock(), params)


def _choice(sys_id, value, language="en", label="One"):
    return {
        "sys_id": sys_id,
        "name": "incident",
        "element": "state",
        "value": value,
        "language": language,
        "label": label,
        "inactive": "false",
        "sys_updated_on": "2026-01-01 00:00:00",
        "sys_updated_by": "alice",
        "sys_created_on": "2025-01-01 00:00:00",
        "sys_created_by": "alice",
        "sys_mod_count": "",
    }


def _table_dir(tmp_path: Path, table: str) -> Path:
    hits = [p for p in tmp_path.rglob(table) if p.is_dir()]
    assert hits, f"no {table} dir under {tmp_path}"
    return hits[0]


def test_choice_is_read_whole_under_its_table_filter_with_no_scope_condition(config, tmp_path):
    fake = FakeInstance({"sys_choice": [_choice(ID_A, "1"), _choice(ID_B, "1", language="ko")]})
    result = _run(config, tmp_path, fake, scope="global", families=["config"], tables=["incident"])

    calls = fake.body_calls("sys_choice")
    assert calls, "sys_choice was not read whole"
    # sys_choice has no sys_scope column: a condition on it would be dropped
    # and the read would be the whole table.
    assert "sys_scope" not in calls[0]["query"]
    assert "nameINincident" in calls[0]["query"]

    table_dir = _table_dir(tmp_path, "sys_choice")
    folders = sorted(json.loads((table_dir / "_map.json").read_text()))
    assert folders == ["incident.state.1.en", "incident.state.1.ko"]  # languages stay apart
    meta = json.loads((table_dir / "incident.state.1.en" / "_metadata.json").read_text())
    assert meta["collection"] == "incident"
    assert meta["label"] == "One"
    assert not {"sys_updated_on", "sys_created_by", "sys_mod_count"} & set(meta)
    assert list(meta) == sorted(meta)
    assert result["source_types"]["choice"]["count"] == 2


def test_choice_without_a_table_filter_is_never_read(config, tmp_path):
    fake = FakeInstance({"sys_choice": [_choice(ID_A, "1")]})
    result = _run(config, tmp_path, fake, scope="x_app", families=["config"])
    assert "choice" in result["skipped_needs_tables"]
    assert not fake.body_calls("sys_choice")


def test_config_family_on_global_needs_tables(config, tmp_path):
    fake = FakeInstance({})
    result = _run(config, tmp_path, fake, scope="global", families=["config"])
    assert result["success"] is False
    assert "tables=" in result["message"]
    assert not fake.calls


def test_customer_only_is_refused_for_config_families(config, tmp_path):
    result = _run(
        config,
        tmp_path,
        FakeInstance({}),
        scope="global",
        families=["catalog"],
        customer_only=True,
    )
    assert result["success"] is False
    assert "customer_only" in result["message"]


def test_form_element_takes_its_section_scope_and_table(config, tmp_path):
    element = {
        "sys_id": ID_A,
        "element": "short_description",
        "position": "3",
        "sys_ui_section": ID_SECTION,
        "sys_updated_on": "2026-01-01 00:00:00",
        "sys_mod_count": "2",
    }
    fake = FakeInstance(
        {"sys_ui_element": [element]},
        extra={"sys_ui_element": [{"sys_id": ID_A, "sys_ui_section.name": "incident"}]},
    )
    _run(config, tmp_path, fake, scope="x_app", families=["config"], tables=["incident"])

    query = fake.body_calls("sys_ui_element")[0]["query"]
    assert "sys_ui_section.sys_scope.scope=x_app" in query
    assert "sys_ui_section.nameINincident" in query
    meta = json.loads(
        (
            _table_dir(tmp_path, "sys_ui_element") / "incident.short_description" / "_metadata.json"
        ).read_text()
    )
    assert meta["collection"] == "incident"
    assert meta["sys_ui_section"] == ID_SECTION  # the stored sys_id, not a name


def test_variable_carries_cat_item_and_an_anchor_that_matches_disk(config, tmp_path):
    variable = {
        "sys_id": ID_A,
        "name": "requested_for",
        "cat_item": ID_ITEM,
        "question_text": "Who",
        "sys_scope": "global",
        "sys_updated_on": "2026-01-01 00:00:00",
        "sys_mod_count": "4",
    }
    fake = FakeInstance({"item_option_new": [variable]})
    _run(config, tmp_path, fake, scope="x_app", families=["catalog"])

    table_dir = _table_dir(tmp_path, "item_option_new")
    meta = json.loads((table_dir / "requested_for" / "_metadata.json").read_text())
    assert (meta["collection"], meta["cat_item"]) == ("sc_cat_item", ID_ITEM)
    entry = json.loads((table_dir / "_sync_meta.json").read_text())["requested_for"]
    assert entry["sys_mod_count"] == "4"
    assert entry["metadata_sha"]
    assert anchor_matches_disk(table_dir / "requested_for", entry)

    (table_dir / "requested_for" / "_metadata.json").write_text("{}")
    assert not anchor_matches_disk(table_dir / "requested_for", entry)


def test_catalog_item_leaves_record_producers_to_their_own_type(config, tmp_path):
    fake = FakeInstance({})
    _run(config, tmp_path, fake, scope="x_app", families=["catalog"])
    item_query = fake.body_calls("sc_cat_item")[0]["query"]
    assert "sys_class_name!=sc_cat_item_producer" in item_query
    assert SOURCE_CONFIG["record_producer"]["source_fields"]  # its scripts are files


def test_a_password_property_value_is_not_written(config, tmp_path):
    prop = {
        "sys_id": ID_A,
        "name": "x_app.secret",
        "type": "password2",
        "value": "ciphertext",
        "sys_updated_on": "2026-01-01 00:00:00",
    }
    _run(
        config,
        tmp_path,
        FakeInstance({"sys_properties": [prop]}),
        scope="x_app",
        families=["config"],
    )
    meta = json.loads(
        (_table_dir(tmp_path, "sys_properties") / "secret" / "_metadata.json").read_text()
    )
    assert "ciphertext" not in json.dumps(meta)


def test_searching_a_config_table_points_at_the_read_that_works():
    with pytest.raises(ValueError) as err:
        SearchServerCodeParams(query="x", tables=["sys_ui_policy_action"])
    assert "sn_query" in str(err.value)


def _config_root(base: Path, label: str, value: str, stamp: str) -> Path:
    root = base / label / "global"
    table_dir = root / "sys_choice"
    record = table_dir / "incident.state.1.en"
    record.mkdir(parents=True)
    (table_dir / "_map.json").write_text(json.dumps({"incident.state.1.en": ID_A}))
    (record / "_metadata.json").write_text(
        json.dumps({"label": value, "sys_id": ID_A, "sys_updated_on": stamp}, indent=2)
    )
    (root / "_manifest.json").write_text(json.dumps({"scope": "global"}))
    return root


def test_local_compare_names_the_config_value_that_differs(tmp_path):
    left = _config_root(tmp_path, "left", "Open", "2026-01-01")
    right = _config_root(tmp_path, "right", "New", "2026-01-01")
    result = _diff_local_roots(left, right, 3)
    assert result["summary"].get("different") == 1
    assert result["components"][0]["changed_fields"] == ["_metadata.label"]


def test_local_compare_ignores_a_record_that_differs_only_in_its_stamps(tmp_path):
    left = _config_root(tmp_path, "left", "Open", "2026-01-01")
    right = _config_root(tmp_path, "right", "Open", "2026-02-02")
    result = _diff_local_roots(left, right, 3)
    assert result["summary"].get("identical") == 1
    assert result["components"] == []


def test_variables_lead_with_their_item_and_keep_hangul(config, tmp_path):
    def var(sys_id):
        return {
            "sys_id": sys_id,
            "name": "requested_for",
            "cat_item": ID_ITEM,
            "sys_updated_on": "2026-01-01 00:00:00",
        }

    fake = FakeInstance(
        {"item_option_new": [var(ID_A), var(ID_B)]},
        extra={
            "item_option_new": [
                {"sys_id": ID_A, "cat_item.name": "노트북 요청", "variable_set.name": ""},
                {"sys_id": ID_B, "cat_item.name": "노트북 신청", "variable_set.name": ""},
            ]
        },
    )
    result = _run(config, tmp_path, fake, scope="x_app", families=["catalog"])
    folders = sorted(
        json.loads((_table_dir(tmp_path, "item_option_new") / "_map.json").read_text())
    )
    assert folders == ["노트북_신청.requested_for", "노트북_요청.requested_for"]
    assert not [w for w in result.get("warnings", []) if "not unique" in w]


def test_duplicate_config_keys_are_one_warning_per_type(config, tmp_path):
    rows = [_choice(i, "1") for i in (ID_A, ID_B)]
    result = _run(
        config,
        tmp_path,
        FakeInstance({"sys_choice": rows}),
        scope="global",
        families=["config"],
        tables=["incident"],
    )
    dup = [w for w in result["warnings"] if w.startswith("choice:") and "sys_id-suffixed" in w]
    assert len(dup) == 1 and "2 record(s)" in dup[0]


def _subset_root(
    base: Path,
    label: str,
    names,
    *,
    query="nameINincident",
    complete=True,
    written="2026-12-15T01:00:00+00:00",
):
    root = base / label / "global"
    table_dir = root / "sys_choice"
    table_dir.mkdir(parents=True)
    ids = {n: f"{i:04x}" * 8 for i, n in enumerate(names, start=0xAAAA)}
    (table_dir / "_map.json").write_text(json.dumps(ids))
    (table_dir / "_sync_meta.json").write_text(
        json.dumps({n: {"sys_id": ids[n], "downloaded_at": written} for n in names})
    )
    for n in names:
        (table_dir / n).mkdir()
        (table_dir / n / "_metadata.json").write_text(json.dumps({"label": n}))
    (table_dir / "_download.json").write_text(
        json.dumps(
            {
                "last_subset": {
                    "query": query,
                    "complete": complete,
                    "records_read": len(names),
                    "server_total": len(names) + (0 if complete else 1),
                    "downloaded_at": "2026-12-15T00:00:00+00:00",
                }
            }
        )
    )
    (root / "_manifest.json").write_text(json.dumps({"scope": "global"}))
    return root


def test_same_filtered_download_on_both_sides_proves_only_in(tmp_path):
    left = _subset_root(tmp_path, "left", ["a.en", "b.en"])
    right = _subset_root(tmp_path, "right", ["a.en"])
    comp = _diff_local_roots(left, right, 3)["components"]
    assert [c["status"] for c in comp] == ["only_in_left"]


@pytest.mark.parametrize(
    "right_kw, left_kw",
    [
        ({"query": "nameINproblem"}, {}),
        ({"complete": False}, {}),
        ({}, {"written": "2026-12-14T00:00:00+00:00"}),  # left over from an older run
    ],
)
def test_filtered_only_in_stays_unconfirmed_without_the_whole_proof(tmp_path, right_kw, left_kw):
    left = _subset_root(tmp_path, "left", ["a.en", "b.en"], **left_kw)
    right = _subset_root(tmp_path, "right", ["a.en"], **right_kw)
    result = _diff_local_roots(left, right, 3)
    assert not [c for c in result["components"] if c["name"] == "b.en"]
    (gap,) = result["coverage_gaps"]
    assert (gap["missing_in"], gap["table"], gap["records"]) == ("right", "sys_choice", 1)
    assert "download_server_sources(scope='global', families=['config']" in gap["fill"]


# --- comparing two instances' caches: natural keys, noise, personal lists ----


def _cache(base: Path, label: str, table: str, records: dict) -> Path:
    """records: folder -> metadata (must carry sys_id)."""
    root = base / label / "global"
    table_dir = root / table
    for folder, meta in records.items():
        (table_dir / folder).mkdir(parents=True, exist_ok=True)
        (table_dir / folder / "_metadata.json").write_text(json.dumps(meta))
    (table_dir / "_map.json").write_text(
        json.dumps({folder: meta["sys_id"] for folder, meta in records.items()})
    )
    (root / "_manifest.json").write_text(json.dumps({"scope": "global"}))
    return root


ID_L = "aaaa1111bbbb2222cccc3333dddd4444"
ID_R = "eeee5555ffff6666aaaa7777bbbb8888"


def test_a_row_recreated_per_instance_pairs_by_its_natural_key(tmp_path):
    # Duplicate keys got the sys_id suffix, which differs per instance; the
    # pair is still one record, and its own identity is not a difference.
    left = _cache(
        tmp_path,
        "l",
        "sys_ui_section",
        {f"incident.Default.{ID_L[:8]}": {"sys_id": ID_L, "sys_update_name": "a", "label": "X"}},
    )
    right = _cache(
        tmp_path,
        "r",
        "sys_ui_section",
        {f"incident.Default.{ID_R[:8]}": {"sys_id": ID_R, "sys_update_name": "b", "label": "X"}},
    )

    result = _diff_local_roots(left, right, 3)

    assert result["summary"] == {"total": 1, "identical": 1}


def test_noise_and_a_reference_with_equal_dot_walks_are_not_differences(tmp_path):
    def meta(sid, view, pkg, size):
        return {
            "sys_id": sid,
            "view": view,
            "view.name": "Default",
            "sys_package": pkg,
            "sys_domain_path": pkg,
            "sizeclass": size,
            "max_length": "40",
        }

    left = _cache(tmp_path, "l", "sys_dictionary", {"incident.x": meta(ID_L, ID_L, "p1", "1")})
    right = _cache(tmp_path, "r", "sys_dictionary", {"incident.x": meta(ID_L, ID_R, "p2", "9")})
    assert _diff_local_roots(left, right, 3)["summary"] == {"total": 1, "identical": 1}

    changed = _cache(
        tmp_path,
        "c",
        "sys_dictionary",
        {"incident.x": {**meta(ID_L, ID_R, "p2", "9"), "max_length": "80"}},
    )
    comp = _diff_local_roots(left, changed, 3)["components"][0]
    assert comp["changed_fields"] == ["_metadata.max_length"]


def test_personal_list_layouts_are_counted_apart(tmp_path):
    left = _cache(
        tmp_path,
        "l",
        "sys_ui_list",
        {
            "incident.Default": {"sys_id": ID_L, "sys_user": ""},
            f"incident.Default.{ID_R[:8]}": {"sys_id": ID_R, "sys_user": "abcd1111"},
        },
    )
    right = _cache(
        tmp_path, "r", "sys_ui_list", {"incident.Default": {"sys_id": ID_L, "sys_user": ""}}
    )

    result = _diff_local_roots(left, right, 3)

    assert result["summary"]["identical"] == 1
    assert result["summary"]["personal_layouts_excluded"] == {"left": 1, "right": 0}
    assert not result["components"] and "coverage_gaps" not in result


# --- askme cross-check of the cache compare (dev vs qa) -----------------------


def _si(base: Path, label: str, folder: str, sid: str, body=None, meta=None, anchor=None, **entry):
    root = base / label / "global"
    td = root / "sys_script_include"
    (td / folder).mkdir(parents=True, exist_ok=True)
    if body is not None:
        (td / folder / "script.js").write_text(body)
    (td / folder / "_metadata.json").write_text(json.dumps({"sys_id": sid, **(meta or {})}))
    maps = json.loads((td / "_map.json").read_text()) if (td / "_map.json").exists() else {}
    maps[folder] = sid
    (td / "_map.json").write_text(json.dumps(maps))
    sm = (
        json.loads((td / "_sync_meta.json").read_text())
        if (td / "_sync_meta.json").exists()
        else {}
    )
    sm[folder] = {"sys_id": sid, **({"field_shas": {"script": anchor}} if anchor else {}), **entry}
    (td / "_sync_meta.json").write_text(json.dumps(sm))
    (root / "_manifest.json").write_text(json.dumps({"scope": "global"}))
    return root


def test_one_sys_id_under_two_folder_names_is_one_record(tmp_path):
    left = _si(tmp_path, "l", "Copy_To_New_Name", ID_L, body="// a\n")
    right = _si(tmp_path, "r", "Copy_To_Old_Name", ID_L, body="// b\n")

    comps = _diff_local_roots(left, right, 3)["components"]

    assert [(c["status"], c.get("right_name")) for c in comps] == [
        ("different", "Copy_To_Old_Name")
    ]


def test_a_record_with_no_body_file_is_still_compared(tmp_path):
    left = _si(tmp_path, "l", "NoBody", ID_L, meta={"roles": "admin"})
    right = _si(tmp_path, "r", "NoBody", ID_L, meta={"roles": ""})

    comps = _diff_local_roots(left, right, 3)["components"]

    assert comps[0]["changed_fields"] == ["_metadata.roles"]


def test_a_copy_its_own_side_no_longer_returns_is_stale_not_only_in(tmp_path):
    left = _si(tmp_path, "l", "Old", ID_L, body="// a\n", outside_query_at="2026-12-15T00:00:00")
    right = _si(tmp_path, "r", "Other", ID_R, body="// b\n")
    right_only = right / "sys_script_include"
    (right_only / "_download.json").write_text(
        json.dumps({"full": {"query": "q", "complete": True, "server_total": 1, "records_read": 1}})
    )

    result = _diff_local_roots(left, right, 3)

    assert [s["name"] for s in result["stale_local"]] == ["Old"]
    assert not [c for c in result["components"] if c["name"] == "Old"]


def test_an_unpushed_local_edit_is_not_an_instance_difference(tmp_path):
    from servicenow_mcp.utils.sync_anchor import field_sha

    server = field_sha("// server\n")
    left = _si(tmp_path, "l", "Edited", ID_L, body="// my edit\n", anchor=server)
    right = _si(tmp_path, "r", "Edited", ID_L, body="// server\n", anchor=server)

    result = _diff_local_roots(left, right, 3)

    assert result["summary"]["identical"] == 1 and not result["components"]
    assert result["local_edits"] == [
        {"table": "sys_script_include", "name": "Edited", "left": ["script"]}
    ]


def test_a_scope_root_is_a_download_root(tmp_path):
    from servicenow_mcp.tools.sync_tools import _is_download_root

    assert _is_download_root(_si(tmp_path, "l", "X", ID_L, body="// x\n"))


def test_whitespace_sys_name_and_plugin_attributes_are_not_differences(tmp_path):
    left = _cache(
        tmp_path,
        "l",
        "sys_dictionary",
        {
            "incident.x": {
                "sys_id": ID_L,
                "sys_name": "Caption",
                "description": "Line one\r\nline   two ",
                "attributes": "max=10,no_sort=true",
            }
        },
    )
    right = _cache(
        tmp_path,
        "r",
        "sys_dictionary",
        {
            "incident.x": {
                "sys_id": ID_L,
                "sys_name": "incident",
                "description": "Line one\nline two",
                "attributes": "no_sort=true,max=10,edge_encryption_enabled=true",
            }
        },
    )

    result = _diff_local_roots(left, right, 3)

    assert result["summary"]["identical"] == 1 and not result["components"]
    assert result["platform_differences"] == [
        {
            "table": "sys_dictionary",
            "name": "incident.x",
            "fields": ["_metadata.attributes.edge_encryption_enabled"],
        }
    ]


def test_a_real_attribute_change_is_named_by_its_key(tmp_path):
    left = _cache(
        tmp_path, "l", "sys_dictionary", {"t.x": {"sys_id": ID_L, "attributes": "max=10"}}
    )
    right = _cache(
        tmp_path, "r", "sys_dictionary", {"t.x": {"sys_id": ID_L, "attributes": "max=20"}}
    )

    comp = _diff_local_roots(left, right, 3)["components"][0]

    assert comp["changed_fields"] == ["_metadata.attributes.max"]
