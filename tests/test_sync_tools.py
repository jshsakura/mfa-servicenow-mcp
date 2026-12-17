"""Tests for local source synchronization tools (sync_tools.py)."""

import json
import logging
import time
from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.tools.sn_api import _COLUMNAR_MIN_ROWS, rows_of, to_columnar
from servicenow_mcp.tools.sync_tools import (
    _EDITOR_HISTORY_LIMIT,
    _NO_EDITOR_HISTORY,
    DiffLocalComponentParams,
    PushLocalComponentParams,
    _active_update_sets,
    _alias_for_instance_url,
    _batch_fetch_updated_on,
    _component_field_verdicts,
    _editors_since,
    _find_manifest_json,
    _find_settings_json,
    _find_table_dirs,
    _is_download_root,
    _read_map_json,
    _read_sync_meta,
    _record_update_set_hold,
    _resolve_local_path,
    _resolve_origin_url,
    _resolve_target_by_name,
    _reverse_lookup_map,
    _reverse_lookup_name,
    _scan_download_root,
    _validate_instance_url,
    _write_sync_meta,
    diff_local_component,
    update_remote_from_local,
)
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.sync_anchor import field_sha, mirror_path_for


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def mock_config():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
    )


@pytest.fixture
def mock_auth():
    auth = MagicMock()
    auth.get_headers.return_value = {"Authorization": "Basic ..."}
    return auth


@pytest.fixture
def download_root(tmp_path):
    """Create a realistic download directory structure."""
    root = tmp_path / "output"
    root.mkdir()

    # _settings.json
    (root / "_settings.json").write_text(
        json.dumps({"name": "test", "url": "https://test.service-now.com", "g_ck": ""}),
        encoding="utf-8",
    )

    scope = root / "global"
    scope.mkdir()

    # Widget
    widget_dir = scope / "sp_widget" / "my-widget"
    widget_dir.mkdir(parents=True)
    (widget_dir / "template.html").write_text("<div>hello</div>", encoding="utf-8")
    (widget_dir / "script.js").write_text("var x = 1;", encoding="utf-8")
    (widget_dir / "client_script.js").write_text("function go(){}", encoding="utf-8")
    (widget_dir / "css.scss").write_text(".a{}", encoding="utf-8")

    (scope / "sp_widget" / "_map.json").write_text(
        json.dumps({"my-widget": "wid-1"}), encoding="utf-8"
    )
    (scope / "sp_widget" / "_sync_meta.json").write_text(
        json.dumps(
            {
                "my-widget": {
                    "sys_id": "wid-1",
                    "sys_updated_on": "2025-01-10 10:00:00",
                    "downloaded_at": "2025-01-10T10:05:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )

    # Provider
    prov_dir = scope / "sp_angular_provider"
    prov_dir.mkdir(parents=True)
    (prov_dir / "myService.script.js").write_text(
        "angular.module('x').factory('myService',function(){});", encoding="utf-8"
    )
    (prov_dir / "_map.json").write_text(json.dumps({"myService": "prov-1"}), encoding="utf-8")
    (prov_dir / "_sync_meta.json").write_text(
        json.dumps(
            {
                "myService": {
                    "sys_id": "prov-1",
                    "sys_updated_on": "2025-01-10 10:00:00",
                    "downloaded_at": "2025-01-10T10:05:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )

    # Script Include
    si_dir = scope / "sys_script_include"
    si_dir.mkdir(parents=True)
    (si_dir / "MyUtil.script.js").write_text("var gr = new GlideRecord('task');", encoding="utf-8")
    (si_dir / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")
    (si_dir / "_sync_meta.json").write_text(
        json.dumps(
            {
                "MyUtil": {
                    "sys_id": "si-1",
                    "sys_updated_on": "2025-01-10 10:00:00",
                    "downloaded_at": "2025-01-10T10:05:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )

    # Business Rule (folder table: script + condition)
    br_dir = scope / "sys_script" / "MyRule"
    br_dir.mkdir(parents=True)
    (br_dir / "script.js").write_text("(function(){ gs.info('x'); })();", encoding="utf-8")
    (br_dir / "condition.js").write_text("current.state.changesTo('3')", encoding="utf-8")
    (scope / "sys_script" / "_map.json").write_text(
        json.dumps({"MyRule": "br-1"}), encoding="utf-8"
    )
    (scope / "sys_script" / "_sync_meta.json").write_text(
        json.dumps(
            {
                "MyRule": {
                    "sys_id": "br-1",
                    "sys_updated_on": "2025-01-10 10:00:00",
                    "downloaded_at": "2025-01-10T10:05:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )

    return root


@pytest.fixture
def download_root_extended(tmp_path):
    root = tmp_path / "output"
    root.mkdir()
    (root / "_settings.json").write_text(
        json.dumps({"name": "test", "url": "https://test.service-now.com", "g_ck": ""}),
        encoding="utf-8",
    )
    scope = root / "global"
    scope.mkdir()

    # sp_header_footer (folder-based)
    hf_dir = scope / "sp_header_footer" / "main-header"
    hf_dir.mkdir(parents=True)
    (hf_dir / "template.html").write_text("<header/>", encoding="utf-8")
    (hf_dir / "css.scss").write_text(".hdr{}", encoding="utf-8")
    (scope / "sp_header_footer" / "_map.json").write_text(
        json.dumps({"main-header": "hf-1"}), encoding="utf-8"
    )

    # sp_css (single-file)
    css_dir = scope / "sp_css"
    css_dir.mkdir(parents=True)
    (css_dir / "dark-theme.css.scss").write_text("body{background:#000}", encoding="utf-8")
    (css_dir / "_map.json").write_text(json.dumps({"dark-theme": "css-1"}), encoding="utf-8")

    # sp_ng_template (single-file)
    ngt_dir = scope / "sp_ng_template"
    ngt_dir.mkdir(parents=True)
    (ngt_dir / "card.template.html").write_text("<div class='card'/>", encoding="utf-8")
    (ngt_dir / "_map.json").write_text(json.dumps({"card": "ngt-1"}), encoding="utf-8")

    # sys_ui_page (folder-based)
    uip_dir = scope / "sys_ui_page" / "processor-page"
    uip_dir.mkdir(parents=True)
    (uip_dir / "html.html").write_text("<jelly/>", encoding="utf-8")
    (uip_dir / "client_script.js").write_text("cs()", encoding="utf-8")
    (uip_dir / "processing_script.js").write_text("ps()", encoding="utf-8")
    (scope / "sys_ui_page" / "_map.json").write_text(
        json.dumps({"processor-page": "uip-1"}), encoding="utf-8"
    )

    return root


# ---------------------------------------------------------------------------
# Helper tests
# ---------------------------------------------------------------------------
class TestHelpers:
    def test_find_settings_json_walks_up(self, download_root):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        settings = _find_settings_json(widget_dir)
        assert settings["url"] == "https://test.service-now.com"

    def test_find_settings_json_returns_empty_if_missing(self, tmp_path):
        settings = _find_settings_json(tmp_path)
        assert settings == {}

    def test_read_map_json(self, download_root):
        table_dir = download_root / "global" / "sp_widget"
        data = _read_map_json(table_dir)
        assert data == {"my-widget": "wid-1"}

    def test_read_map_json_missing(self, tmp_path):
        assert _read_map_json(tmp_path) == {}

    def test_read_sync_meta(self, download_root):
        table_dir = download_root / "global" / "sp_widget"
        meta = _read_sync_meta(table_dir)
        assert "my-widget" in meta
        assert meta["my-widget"]["sys_id"] == "wid-1"

    def test_read_sync_meta_missing(self, tmp_path):
        assert _read_sync_meta(tmp_path) == {}

    def test_write_sync_meta(self, tmp_path):
        _write_sync_meta(tmp_path, {"comp": {"sys_id": "x", "sys_updated_on": "ts"}})
        data = json.loads((tmp_path / "_sync_meta.json").read_text())
        assert data["comp"]["sys_id"] == "x"

    def test_is_download_root_with_settings(self, download_root):
        assert _is_download_root(download_root) is True

    def test_is_download_root_false(self, tmp_path):
        assert _is_download_root(tmp_path) is False

    def test_reverse_lookup_map(self):
        data = {"My Widget": "sys-1"}
        assert _reverse_lookup_map(data, "My_Widget") == "sys-1"
        assert _reverse_lookup_map(data, "My Widget") == "sys-1"
        assert _reverse_lookup_map(data, "nonexistent") is None

    def test_reverse_lookup_name(self):
        data = {"My Widget": "sys-1"}
        assert _reverse_lookup_name(data, "My_Widget") == "My Widget"
        assert _reverse_lookup_name(data, "nonexistent") is None


# ---------------------------------------------------------------------------
# Path resolution tests
# ---------------------------------------------------------------------------
class TestResolveLocalPath:
    def test_resolve_widget_file(self, download_root):
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sp_widget"
        assert resolved.sys_id == "wid-1"
        assert resolved.name == "my-widget"
        assert "script" in resolved.fields
        assert resolved.instance_url == "https://test.service-now.com"

    def test_resolve_widget_directory(self, download_root):
        path = download_root / "global" / "sp_widget" / "my-widget"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sp_widget"
        assert resolved.sys_id == "wid-1"
        assert len(resolved.fields) >= 3  # template, script, client_script, css

    def test_resolve_provider_file(self, download_root):
        path = download_root / "global" / "sp_angular_provider" / "myService.script.js"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sp_angular_provider"
        assert resolved.sys_id == "prov-1"
        assert resolved.name == "myService"
        assert "script" in resolved.fields

    def test_resolve_script_include_file(self, download_root):
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sys_script_include"
        assert resolved.sys_id == "si-1"
        assert "script" in resolved.fields

    def test_resolve_business_rule_file(self, download_root):
        # A BR is a folder table — condition.js maps to the condition field so the
        # behaviour (not just the script body) round-trips through sync push.
        path = download_root / "global" / "sys_script" / "MyRule" / "condition.js"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sys_script"
        assert resolved.sys_id == "br-1"
        assert resolved.name == "MyRule"
        assert resolved.fields == {"condition": path}

    def test_resolve_business_rule_directory(self, download_root):
        path = download_root / "global" / "sys_script" / "MyRule"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sys_script"
        assert resolved.sys_id == "br-1"
        assert set(resolved.fields) == {"script", "condition"}

    def test_resolve_scripted_rest_operation_file(self, download_root):
        # sys_ws_operation/<name>/operation_script.js — the Scripted REST resource
        # file-based workflow now resolves (was 'Cannot resolve').
        op_dir = download_root / "global" / "sys_ws_operation" / "get"
        op_dir.mkdir(parents=True)
        (op_dir / "_metadata.json").write_text(
            json.dumps({"sys_id": "op-exact", "name": "get"}), encoding="utf-8"
        )
        (op_dir / "operation_script.js").write_text("(function(){})();", encoding="utf-8")
        resolved = _resolve_local_path(op_dir / "operation_script.js")
        assert resolved.table == "sys_ws_operation"
        assert "operation_script" in resolved.fields

    def test_metadata_sys_id_wins_over_colliding_map(self, download_root):
        # operation names aren't globally unique; the per-folder _metadata.json
        # sys_id must win over a name-keyed _map.json (collision-proof).
        op_dir = download_root / "global" / "sys_ws_operation" / "get"
        op_dir.mkdir(parents=True)
        (op_dir / "_metadata.json").write_text(
            json.dumps({"sys_id": "op-exact", "name": "get"}), encoding="utf-8"
        )
        (op_dir / "operation_script.js").write_text("x", encoding="utf-8")
        (download_root / "global" / "sys_ws_operation" / "_map.json").write_text(
            json.dumps({"get": "op-WRONG-from-other-webservice"}), encoding="utf-8"
        )
        resolved = _resolve_local_path(op_dir / "operation_script.js")
        assert resolved.sys_id == "op-exact"  # _metadata wins, not the colliding _map

    def test_qualified_folder_resolves_bare_remote_name_and_qualifier(self, download_root):
        # A qualified folder ('updateSOSAP.end') keeps folder identity for local
        # lookups but exposes the record's own name + parent qualifier for
        # cross-instance target resolution.
        op_dir = download_root / "global" / "sys_ws_operation" / "updateSOSAP.end"
        op_dir.mkdir(parents=True)
        (op_dir / "_metadata.json").write_text(
            json.dumps(
                {
                    "sys_id": "op-real",
                    "name": "end",
                    "web_service_definition.name": "updateSOSAP",
                }
            ),
            encoding="utf-8",
        )
        (op_dir / "operation_script.js").write_text("x", encoding="utf-8")
        resolved = _resolve_local_path(op_dir / "operation_script.js")
        assert resolved.name == "updateSOSAP.end"  # local folder key (sync_meta/_map)
        assert resolved.remote_name == "end"  # ServiceNow identity
        assert resolved.qualifier == ("web_service_definition.name", "updateSOSAP")

    def test_resolve_target_by_name_appends_qualifier_clause(self, mock_config, mock_auth):
        # Without the parent qualifier, name=end is ambiguous on the target; the
        # qualifier scopes it to the right web service.
        captured = {}

        def _fake_query(config, auth, params):
            captured["query"] = params.query
            return {"results": [{"sys_id": "target-end", "name": "end"}]}

        with patch("servicenow_mcp.tools.sync_tools.sn_query", side_effect=_fake_query):
            matches = _resolve_target_by_name(
                mock_config,
                mock_auth,
                "sys_ws_operation",
                "end",
                ("web_service_definition.name", "updateSOSAP"),
            )
        assert captured["query"] == "name=end^web_service_definition.name=updateSOSAP"
        assert matches == [{"sys_id": "target-end", "name": "end"}]

    def test_widget_json_sys_id_wins_over_colliding_map(self, download_root):
        # Portal/bulk download writes _widget.json (NOT _metadata.json) with a
        # top-level sys_id. Push must use that exact sys_id, not fall back to the
        # name-keyed _map.json — otherwise the collision-proof path silently does
        # not apply to the most common widget case (download_app_sources).
        w_dir = download_root / "global" / "sp_widget" / "cool-widget"
        w_dir.mkdir(parents=True)
        (w_dir / "_widget.json").write_text(
            json.dumps({"sys_id": "wid-exact", "name": "Cool Widget"}), encoding="utf-8"
        )
        (w_dir / "script.js").write_text("x", encoding="utf-8")
        (download_root / "global" / "sp_widget" / "_map.json").write_text(
            json.dumps({"cool-widget": "wid-WRONG-from-map"}), encoding="utf-8"
        )
        resolved = _resolve_local_path(w_dir / "script.js")
        assert resolved.sys_id == "wid-exact"  # _widget.json wins, not the _map

    def test_resolve_unknown_file_raises(self, tmp_path):
        (tmp_path / "random.txt").write_text("hello")
        with pytest.raises(ValueError, match="Cannot resolve"):
            _resolve_local_path(tmp_path / "random.txt")

    def test_resolve_unknown_widget_file_raises(self, download_root):
        unknown = download_root / "global" / "sp_widget" / "my-widget" / "unknown.txt"
        unknown.write_text("test")
        with pytest.raises(ValueError, match="doesn't recognize"):
            _resolve_local_path(unknown)

    def test_resolve_missing_map_entry_raises(self, download_root):
        # Create a widget folder not in _map.json
        orphan = download_root / "global" / "sp_widget" / "orphan"
        orphan.mkdir()
        (orphan / "script.js").write_text("x")
        with pytest.raises(ValueError, match="not found"):
            _resolve_local_path(orphan)

    def test_resolve_nonexistent_path_raises(self, tmp_path):
        with pytest.raises(ValueError, match="does not exist"):
            _resolve_local_path(tmp_path / "nope.js")

    def test_resolve_bare_table_directory_raises(self, download_root):
        # Passing the TABLE dir (not a record dir) is still unresolvable: its
        # parent ("global") is not a known table.
        path = download_root / "global" / "sp_angular_provider"
        with pytest.raises(ValueError, match="File-based push doesn't cover"):
            _resolve_local_path(path)

    def test_resolve_provider_folder_layout_file(self, download_root):
        # Download writes providers as a folder per record: <name>/script.js.
        # Push must resolve that layout directly (no record-lookup fallback).
        rec_dir = download_root / "global" / "sp_angular_provider" / "myService"
        rec_dir.mkdir(parents=True)
        (rec_dir / "script.js").write_text("angular.module('x');", encoding="utf-8")

        resolved = _resolve_local_path(rec_dir / "script.js")
        assert resolved.table == "sp_angular_provider"
        assert resolved.sys_id == "prov-1"
        assert "script" in resolved.fields

    def test_resolve_provider_folder_layout_dir(self, download_root):
        # The whole record folder resolves too. sp_angular_provider has no
        # client_script column (probed live), so a stray client_script.js is not
        # collected as a field the push would send to a column that is not there.
        rec_dir = download_root / "global" / "sp_angular_provider" / "myService"
        rec_dir.mkdir(parents=True)
        (rec_dir / "script.js").write_text("angular.module('x');", encoding="utf-8")
        (rec_dir / "client_script.js").write_text("function(){}", encoding="utf-8")

        resolved = _resolve_local_path(rec_dir)
        assert resolved.table == "sp_angular_provider"
        assert resolved.sys_id == "prov-1"
        assert resolved.fields.keys() == {"script"}

    def test_resolve_provider_flat_layout_still_supported(self, download_root):
        # Back-compat: the historical flat "<name>.script.js" layout still works.
        path = download_root / "global" / "sp_angular_provider" / "myService.script.js"
        resolved = _resolve_local_path(path)
        assert resolved.table == "sp_angular_provider"
        assert resolved.sys_id == "prov-1"
        assert "script" in resolved.fields

    def test_resolve_widget_directory_safe_name_fallback(self, download_root):
        # Widget id with special chars: _map.json key = "My Widget [v2]",
        # but folder on disk = _safe_name("My Widget [v2]") = "My_Widget_v2"
        widget_dir = download_root / "global" / "sp_widget" / "My_Widget_v2"
        widget_dir.mkdir(parents=True)
        (widget_dir / "script.js").write_text("var x = 1;", encoding="utf-8")
        map_path = download_root / "global" / "sp_widget" / "_map.json"
        existing = json.loads(map_path.read_text(encoding="utf-8"))
        existing["My Widget [v2]"] = "wid-2"
        map_path.write_text(json.dumps(existing), encoding="utf-8")

        resolved = _resolve_local_path(widget_dir)
        assert resolved.sys_id == "wid-2"
        assert resolved.table == "sp_widget"

    def test_resolve_widget_file_safe_name_fallback(self, download_root):
        # Same as above but resolving a specific file inside the folder
        widget_dir = download_root / "global" / "sp_widget" / "My_Widget_v2"
        widget_dir.mkdir(parents=True)
        (widget_dir / "template.html").write_text("<div/>", encoding="utf-8")
        map_path = download_root / "global" / "sp_widget" / "_map.json"
        existing = json.loads(map_path.read_text(encoding="utf-8"))
        existing["My Widget [v2]"] = "wid-2"
        map_path.write_text(json.dumps(existing), encoding="utf-8")

        resolved = _resolve_local_path(widget_dir / "template.html")
        assert resolved.sys_id == "wid-2"
        assert resolved.table == "sp_widget"
        assert "template" in resolved.fields


# ---------------------------------------------------------------------------
# diff_local_component tests
# ---------------------------------------------------------------------------
class TestDiffLocalComponent:
    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_single_file_modified(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 2;",  # different from local "var x = 1;"
            "sys_updated_on": "2025-01-10 10:00:00",
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )

        assert result["mode"] == "diff"
        assert result["component"]["table"] == "sp_widget"
        assert result["conflict_warning"] is None
        assert len(result["diffs"]) == 1
        assert result["diffs"][0]["status"] == "modified"
        assert "diff" in result["diffs"][0]

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_single_file_unchanged(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",  # same as local
            "sys_updated_on": "2025-01-10 10:00:00",
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )

        assert result["diffs"][0]["status"] == "unchanged"

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_crlf_only_delta_is_unchanged_not_phantom(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        # Local reads as LF (read_text normalizes), remote stores CRLF — identical
        # text. Before the fix this reported status "modified" with an EMPTY diff
        # (the phantom). It must now be "unchanged".
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        path.write_text("var x = 1;\nvar y = 2;\n", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;\r\nvar y = 2;\r\n",  # remote CRLF, same content
            "sys_updated_on": "2025-01-10 10:00:00",
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )

        assert result["diffs"][0]["status"] == "unchanged"

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_detects_conflict_warning(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",  # newer than download
            "sys_updated_by": "carol",
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )

        assert result["conflict_warning"] is not None
        assert "2025-01-15" in result["conflict_warning"]
        # Surfaces who last changed the remote — the actionable signal.
        assert "carol" in result["conflict_warning"]
        assert result["remote_updated_by"] == "carol"

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on_multi")
    def test_diff_directory_mode_scan(self, mock_batch, mock_config, mock_auth, download_root):
        # Scan mode fuses ALL tables' timestamp reads into ONE multi call
        # (issue #68 item 1) — pin that it is called exactly once.
        mock_batch.return_value = {
            "sp_widget": {"wid-1": {"on": "2025-01-10 10:00:00", "by": "alice"}},
            "sp_angular_provider": {"prov-1": {"on": "2025-01-10 10:00:00", "by": "alice"}},
            "sys_script_include": {"si-1": {"on": "2025-01-10 10:00:00", "by": "alice"}},
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )

        assert result["mode"] == "scan"
        assert result["summary"]["total"] >= 3
        assert "components" in result
        mock_batch.assert_called_once()  # whole scan = one fused fetch

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on_multi")
    def test_diff_directory_mode_detects_remote_newer(
        self, mock_batch, mock_config, mock_auth, download_root
    ):
        mock_batch.return_value = {
            "sp_widget": {"wid-1": {"on": "2025-01-20 12:00:00", "by": "bob"}},  # newer
            "sp_angular_provider": {"prov-1": {"on": "2025-01-10 10:00:00", "by": "alice"}},
            "sys_script_include": {"si-1": {"on": "2025-01-10 10:00:00", "by": "alice"}},
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )

        comps = {c["name"]: c for c in result["components"]}
        # File mtime is newer than downloaded_at (2025-01-10), so if remote is also
        # newer, status is "conflict" (both sides changed). If only remote changed
        # and local files are untouched, it would be "remote_newer".
        assert comps["my-widget"]["status"] in ("remote_newer", "conflict")
        # The drifted component surfaces who last changed the remote.
        assert comps["my-widget"]["remote_updated_by"] == "bob"

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_diff_directory_mode_detects_local_modified(
        self, mock_batch, mock_config, mock_auth, download_root
    ):
        mock_batch.return_value = {
            "wid-1": {"on": "2025-01-10 10:00:00", "by": "alice"},
            "prov-1": {"on": "2025-01-10 10:00:00", "by": "alice"},
            "si-1": {"on": "2025-01-10 10:00:00", "by": "alice"},
        }
        # Touch a file to make it newer than downloaded_at
        script = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        time.sleep(0.05)
        script.write_text("var x = 999;", encoding="utf-8")

        # Update downloaded_at to be in the past relative to mtime
        meta_path = download_root / "global" / "sp_widget" / "_sync_meta.json"
        meta = json.loads(meta_path.read_text())
        meta["my-widget"]["downloaded_at"] = "2025-01-10T10:05:00+00:00"
        meta_path.write_text(json.dumps(meta))

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )

        statuses = {c["name"]: c["status"] for c in result["components"]}
        assert statuses["my-widget"] == "local_modified"

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on_multi")
    def test_scan_judges_local_edits_by_content_sha_not_file_mtime(
        self, mock_batch, mock_config, mock_auth, download_root
    ):
        """A freshly downloaded tree must not report itself as locally edited.

        The scan used to compare file mtime against downloaded_at. The downloaders
        stamp downloaded_at ONCE, before the loop that writes the files, so every
        record written after that instant looked edited the moment the download
        finished — and this surface then disagreed with sn_health and the push
        gate, which both judge by the per-field content sha. Sha is the authority
        here too now; mtime survives only for trees that have no sha to compare.
        """
        from servicenow_mcp.utils.sync_anchor import field_sha

        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        table_dir = widget_dir.parent
        meta = _read_sync_meta(table_dir)
        meta["my-widget"]["field_shas"] = {
            "template": field_sha((widget_dir / "template.html").read_text()),
            "script": field_sha((widget_dir / "script.js").read_text()),
            "client_script": field_sha((widget_dir / "client_script.js").read_text()),
            "css": field_sha((widget_dir / "css.scss").read_text()),
        }
        # Deliberately ancient, and every file's mtime is "now" — the exact shape
        # that produced the false positive.
        meta["my-widget"]["downloaded_at"] = "2025-01-10T10:05:00+00:00"
        _write_sync_meta(table_dir, meta)
        mock_batch.return_value = {
            "sp_widget": {"wid-1": {"on": "2025-01-10 10:00:00", "by": "alice"}}
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )
        statuses = {c["name"]: c["status"] for c in result["components"]}
        assert statuses["my-widget"] == "unchanged"

        # And a real edit is still caught, with no help from the clock.
        (widget_dir / "script.js").write_text("var x = 999;", encoding="utf-8")
        result2 = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )
        statuses2 = {c["name"]: c["status"] for c in result2["components"]}
        assert statuses2["my-widget"] == "local_modified"

    def test_diff_nonexistent_path_returns_error(self, mock_config, mock_auth, tmp_path):
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(tmp_path / "nope"))
        )
        assert "error" in result

    def test_diff_instance_mismatch_returns_error(self, mock_auth, download_root):
        wrong_config = ServerConfig(
            instance_url="https://other.service-now.com",
            auth={"type": "basic", "basic": {"username": "a", "password": "b"}},
        )
        result = diff_local_component(
            wrong_config, mock_auth, DiffLocalComponentParams(path=str(download_root))
        )
        assert "error" in result
        # Leads with the actionable retry (issue #65/P2-1).
        assert "instance=<alias>" in result["error"]

    # --- compare_to: local-vs-local (dev-vs-test), no network ---
    def test_compare_to_roots_summary(self, mock_config, mock_auth, download_root, tmp_path):
        # A 2nd download root with one widget field changed. Root-vs-root returns
        # per-component status only (bodies stay on disk) and hits NO network.
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        (right / "global" / "sp_widget" / "my-widget" / "script.js").write_text(
            "var x = 999;", encoding="utf-8"
        )

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        assert result["mode"] == "compare_local_roots"
        comps = {(c["table"], c["name"]): c for c in result["components"]}
        widget = comps[("sp_widget", "my-widget")]
        assert widget["status"] == "different"
        assert "script" in widget["changed_fields"]
        # summary only — field names, no diff bodies
        assert set(widget.keys()) == {
            "table",
            "name",
            "sys_id",
            "status",
            "changed_fields",
            "update_name",
        }
        # Identical components are counted, not listed.
        assert ("sys_script_include", "MyUtil") not in comps
        assert result["summary"]["identical"] >= 1

    def test_compare_to_roots_only_in_one_side(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        # Add a widget only present on the right.
        extra = right / "global" / "sp_widget" / "right-only"
        extra.mkdir(parents=True)
        (extra / "script.js").write_text("var only = 1;", encoding="utf-8")
        (right / "global" / "sp_widget" / "_map.json").write_text(
            json.dumps({"my-widget": "wid-1", "right-only": "wid-2"}), encoding="utf-8"
        )

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        comps = {(c["table"], c["name"]): c for c in result["components"]}
        # The left side never proved it read sp_widget completely, so the
        # record may exist there: unconfirmed, with the reason.
        assert ("sp_widget", "right-only") not in comps
        (gap,) = result["coverage_gaps"]
        assert gap["missing_in"] == "left" and "complete-download record" in gap["because"]
        assert "coverage_note" in result and result["summary"]["unproven"] == 1

    @staticmethod
    def _download_json(table_dir, *, complete=True, query="sys_scope.scope=global", url=""):
        record = {
            "query": query,
            "server_total": 2,
            "records_read": 2 if complete else 1,
            "capped": False,
            "complete": complete,
            "instance_url": url,
        }
        (table_dir / "_download.json").write_text(json.dumps({"full": record}), encoding="utf-8")

    def _right_only_setup(self, download_root, tmp_path):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        extra = right / "global" / "sp_widget" / "right-only"
        extra.mkdir(parents=True)
        (extra / "script.js").write_text("var only = 1;", encoding="utf-8")
        (right / "global" / "sp_widget" / "_map.json").write_text(
            json.dumps({"my-widget": "wid-1", "right-only": "aaaa1111bbbb2222cccc3333dddd4444"}),
            encoding="utf-8",
        )
        return right

    def test_compare_to_roots_only_in_is_confirmed_by_a_complete_read(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        right = self._right_only_setup(download_root, tmp_path)
        self._download_json(download_root / "global" / "sp_widget")
        self._download_json(right / "global" / "sp_widget", url="https://test.service-now.com")

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        entry = {(c["table"], c["name"]): c for c in result["components"]}[
            ("sp_widget", "right-only")
        ]
        assert entry["status"] == "only_in_right"
        assert "because" not in entry
        assert entry["right_url"] == (
            "https://test.service-now.com/sp_widget.do?sys_id=aaaa1111bbbb2222cccc3333dddd4444"
        )

    def test_compare_to_roots_only_in_stays_unconfirmed_on_a_short_read(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        right = self._right_only_setup(download_root, tmp_path)
        self._download_json(download_root / "global" / "sp_widget", complete=False)
        self._download_json(right / "global" / "sp_widget")

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        # Not proven absent: a per-table coverage gap, not a per-record verdict.
        assert not [c for c in result["components"] if c["name"] == "right-only"]
        (gap,) = result["coverage_gaps"]
        assert (gap["missing_in"], gap["table"], gap["records"]) == ("left", "sp_widget", 1)
        assert "read 1 of 2" in gap["because"]
        assert gap["fill"].startswith("download_portal_sources(scope='global')")

    def test_compare_to_roots_a_scope_never_downloaded_there_is_a_gap_not_only_in(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        # A whole scope only on the right, as a non-global scope root.
        scoped = right / "x_myapp" / "sp_widget"
        (scoped / "only-scoped").mkdir(parents=True)
        (scoped / "only-scoped" / "script.js").write_text("var s = 1;", encoding="utf-8")
        (scoped / "_map.json").write_text(
            json.dumps({"only-scoped": "aaaa1111bbbb2222cccc3333dddd4444"}), encoding="utf-8"
        )

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        assert not [c for c in result["components"] if c["name"] == "only-scoped"]
        (gap,) = result["coverage_gaps"]
        assert (gap["missing_in"], gap["scope"], gap["table"]) == ("left", "x_myapp", "sp_widget")
        assert "never downloaded" in gap["because"] and "scope" in gap["because"]
        assert gap["fill"].startswith("download_portal_sources(scope='x_myapp')")
        assert result["summary"]["never_downloaded_on_other_side"] == 1

    def test_compare_to_roots_respaced_code_is_not_a_difference(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        (download_root / "global" / "sp_widget" / "my-widget" / "client_script.js").write_text(
            "function go(){\n  \n}", encoding="utf-8"
        )
        (right / "global" / "sp_widget" / "my-widget" / "client_script.js").write_text(
            "function go(){  }", encoding="utf-8"
        )

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        assert result["summary"].get("different", 0) == 0

    def test_compare_to_roots_one_record_in_two_scope_folders_is_one_record(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        # Left also holds the widget under a second scope folder; the right holds
        # it only there.
        shutil.copytree(download_root / "global", download_root / "x_myapp")
        shutil.rmtree(right / "global" / "sp_widget")
        shutil.copytree(download_root / "x_myapp" / "sp_widget", right / "x_myapp" / "sp_widget")

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        assert not result.get("coverage_gaps")
        assert not [c for c in result["components"] if c["table"] == "sp_widget"]
        assert result["summary"]["duplicate_copies_skipped"] >= 1

    def test_compare_to_roots_a_gap_names_its_records(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        right = self._right_only_setup(download_root, tmp_path)

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        (gap,) = result["coverage_gaps"]
        assert gap["names"] == ["right-only"]

    def test_compare_to_roots_different_queries_are_not_proof(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        right = self._right_only_setup(download_root, tmp_path)
        self._download_json(download_root / "global" / "sp_widget", query="active=true")
        self._download_json(right / "global" / "sp_widget")

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        # Not proven absent: a per-table coverage gap, not a per-record verdict.
        assert not [c for c in result["components"] if c["name"] == "right-only"]
        (gap,) = result["coverage_gaps"]
        assert (gap["missing_in"], gap["table"], gap["records"]) == ("left", "sp_widget", 1)
        assert "different queries" in gap["because"]
        assert gap["fill"].startswith("download_portal_sources(scope='global')")

    def test_compare_to_roots_links_both_sides_of_a_difference(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        (right / "global" / "sp_widget" / "my-widget" / "script.js").write_text(
            "var x = 999;", encoding="utf-8"
        )
        self._download_json(download_root / "global" / "sp_widget", url="https://dev.example.com")
        self._download_json(right / "global" / "sp_widget", url="https://qa.example.com/")

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(right)),
        )

        widget = {(c["table"], c["name"]): c for c in result["components"]}[
            ("sp_widget", "my-widget")
        ]
        assert widget["left_url"] == "https://dev.example.com/sp_widget.do?sys_id=wid-1"
        assert widget["right_url"] == "https://qa.example.com/sp_widget.do?sys_id=wid-1"

    def test_compare_to_component_returns_bodies(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        import shutil

        right = tmp_path / "right_root"
        shutil.copytree(download_root, right)
        (right / "global" / "sp_widget" / "my-widget" / "script.js").write_text(
            "var x = 999;", encoding="utf-8"
        )

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(path), compare_to=str(right)),
        )

        assert result["mode"] == "compare_local_component"
        # single-file path -> only the script field, with full diff body
        assert {d["field"] for d in result["diffs"]} == {"script"}
        script_diff = result["diffs"][0]
        assert script_diff["status"] == "modified"
        assert "diff" in script_diff

    def test_compare_to_missing_path_errors(self, mock_config, mock_auth, download_root):
        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to="/no/such/root"),
        )
        assert "error" in result

    def test_compare_to_file_not_dir_errors_cleanly(
        self, mock_config, mock_auth, download_root, tmp_path
    ):
        # compare_to pointing at a regular file must return a clean error dict,
        # not raise a raw NotADirectoryError from iterdir().
        a_file = tmp_path / "afile.txt"
        a_file.write_text("x", encoding="utf-8")
        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(download_root), compare_to=str(a_file)),
        )
        assert "error" in result
        assert "must be a download root" in result["error"]


# ---------------------------------------------------------------------------
# update_remote_from_local tests
# ---------------------------------------------------------------------------
class TestUpdateRemoteFromLocal:
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_success(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        mock_fetch.side_effect = [
            # First call: fetch remote for comparison
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",  # different from local "var x = 1;"
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            # Second call: post-write re-read for landing verification + sync_meta
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",  # matches local → landing confirmed
                "sys_updated_on": "2025-01-10 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is True
        assert result["fields_pushed"] == ["script"]
        assert result["sys_id"] == "wid-1"
        mock_update.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_success_ack_is_compact(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # A success returns no bodies (they are on disk), so it must not return
        # packaging either: no prose that paraphrases its own fields, no echo of
        # the caller's own input, no absolute path. Every key here is either a
        # result, a handle, or a safety signal — that is the whole contract.
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {"sys_id": "wid-1", "script": "var x = 1;", "sys_updated_on": "2025-01-10 11:00:00"},
        ]
        mock_update.return_value = {
            "message": "Update successful",
            "sys_id": "wid-1",
            "fields": ["script"],
            "validation": {
                "verified_fields": ["script"],
                "mismatched_fields": [],
                "post_update_name": "my-widget",
            },
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert set(result) == {
            "success",
            "landed",
            "target_instance",
            "sys_id",
            "fields_pushed",
            "risk_level",
            "change_ratio",
        }
        assert result["risk_level"] == "none"  # nothing drifted → nothing at stake
        # The local path the caller supplied is never echoed back at any depth.
        assert str(download_root) not in json.dumps(result)

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_silent_non_landing_reported_not_success(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # THE trust bug: the Table API returns no error, but the post-write re-read
        # shows the field did NOT persist (sp_* silent drop). A 200 + bumped
        # mod_count is NOT proof of landing — the tool must report success:False
        # and must NOT poison _sync_meta (which would hide the non-landing forever).
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",  # differs from local "var x = 1;" → something to push
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            # post-write re-read: the write was accepted but the field STILL reads
            # the old value → it silently did not land.
            {
                "sys_id": "wid-1",
                "script": "var x = 0;",  # unchanged → NOT landed
                "sys_updated_on": "2025-01-10 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert result["landed"] is False
        assert result["error"] == "WRITE_NOT_LANDED"
        assert result["fields_not_landed"] == ["script"]
        assert result["target_instance"] == "https://test.service-now.com"
        mock_write_meta.assert_not_called()  # baseline NOT poisoned

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_success_echoes_target_instance_and_landed(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # A confirmed push echoes WHERE it landed (multi-instance safety) and that
        # the content was verified present.
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {"sys_id": "wid-1", "script": "var x = 1;", "sys_updated_on": "2025-01-10 11:00:00"},
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result["success"] is True
        assert result["landed"] is True
        assert result["target_instance"] == "https://test.service-now.com"

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_reads_remote_untruncated_full_true(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # INVARIANT: push must read the remote body via full=True (raw untruncated
        # GET), exactly like diff_local_component. The default sn_query path clips
        # any field >50k chars (truncate_results) — a CONTEXT-budget safeguard that
        # has no business inside an internal Python comparison. If it leaks in, a
        # >50KB widget client_script comes back capped and compares against the FULL
        # local copy as a bogus "~100% replacement" conflict / false WRITE_NOT_LANDED.
        # Both reads (pre-push gate AND post-push landing verify) must be untruncated.
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {"sys_id": "wid-1", "script": "var x = 1;", "sys_updated_on": "2025-01-10 11:00:00"},
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        update_remote_from_local(mock_config, mock_auth, PushLocalComponentParams(path=str(path)))

        assert mock_fetch.call_count >= 2
        for call in mock_fetch.call_args_list:
            assert call.kwargs.get("full") is True, (
                "push must fetch the remote with full=True — a truncated sn_query "
                "read corrupts the local-vs-remote comparison for >50KB fields"
            )

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_conflict_includes_risk_naming_other_user(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        # Remote drifted AND the last editor is someone else → blocked, with a
        # graduated risk score that NAMES them so the overwrite is never silent.
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "// remote rewrote this\n// many\n// new\n// lines\nvar a = 1;\n",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "alice",
            "sys_scope": "global",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result["error"] == "CONFLICT_OTHER_USER"
        assert result["risk"]["other_user"] is True
        assert result["risk"]["level"] in ("high", "critical")
        # The risk prose ships once, in the top-level message — the risk dict
        # carries the structured signals without repeating ~350 tokens of it.
        assert "alice" in result["message"]
        assert "message" not in result["risk"]
        # P1-1: the rejection carries the line-level diff of what would be
        # overwritten, so the caller can decide without a second round-trip.
        modified = [d for d in result["diffs"] if d.get("status") == "modified"]
        assert modified, "CONFLICT must include the line diff of the pending push"
        assert "script" in {d["field"] for d in modified}
        assert "@@" in modified[0]["diff"] or "+" in modified[0]["diff"]

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_force_overwrite_still_reports_risk(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # force=true overwrites, but the risk it overrode stays visible in the
        # success result — accident-prevention even on a deliberate overwrite.
        mock_fetch.side_effect = [
            {
                "sys_id": "si-1",
                "name": "MyUtil",
                "script": "// remote changed\nvar a = 1;\n",
                "sys_updated_on": "2025-01-12 10:00:00",
                "sys_updated_by": "alice",
                "sys_scope": "global",
            },
            {
                "sys_id": "si-1",
                "script": "var gr = new GlideRecord('task');",  # landed = local
                "sys_updated_on": "2025-01-12 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "si-1"}

        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path), force=True)
        )
        assert result["success"] is True
        assert result["risk"]["other_user"] is True

    @patch("servicenow_mcp.tools.sync_tools._resolve_current_user")
    @patch("servicenow_mcp.tools.sync_tools._push_actor_username")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_live_resolved_self_is_not_flagged_as_other_user(
        self, mock_fetch, mock_actor, mock_live, mock_config, mock_auth, download_root
    ):
        # SSO/browser: no configured username, but the live session says we ARE
        # 'alice'. alice's own later edit must NOT be flagged as a coworker's —
        # this is the "another user committed your update set" bug, fixed.
        mock_actor.return_value = ""  # nothing configured
        mock_live.return_value = "alice"  # server: you are alice
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "// my own later edit\nvar a = 1;\n",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "alice",
            "sys_scope": "global",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result["risk"]["identity"] == "confirmed"
        assert result["risk"]["other_user"] is False
        assert result["error"] != "CONFLICT_OTHER_USER"

    @patch("servicenow_mcp.tools.sync_tools._resolve_current_user")
    @patch("servicenow_mcp.tools.sync_tools._push_actor_username")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_unconfirmed_identity_hedges_not_accuses(
        self, mock_fetch, mock_actor, mock_live, mock_config, mock_auth, download_root
    ):
        # Identity truly unresolvable (config empty AND live lookup failed) →
        # block on drift, but NEVER assert "bob overwrote you". Hedge instead.
        mock_actor.return_value = ""
        mock_live.return_value = ""
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "// changed\nvar a = 1;\n",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "bob",
            "sys_scope": "global",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result["error"] == "CONFLICT"  # NOT CONFLICT_OTHER_USER
        assert result["risk"]["identity"] == "unconfirmed"
        assert result["risk"]["other_user"] is False
        # Hedge prose ships once, in the top-level message (risk.message deduped).
        assert "confirm" in result["message"].lower()

    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_flags_another_editor_named_by_the_server(
        self, mock_fetch, mock_editors, mock_config, mock_auth, download_root
    ):
        # The handoff is a SERVER fact, read from the record's own version
        # history — not inferred from an editor name cached in _sync_meta at
        # download time, which is stale by construction.
        mock_editors.return_value = {
            "checked": True,
            "complete": True,
            "attributable": True,
            "others": ["bob"],
            "versions": 2,
        }
        si_meta = download_root / "global" / "sys_script_include" / "_sync_meta.json"
        si_meta.write_text(
            json.dumps(
                {
                    "MyUtil": {
                        "sys_id": "si-1",
                        "sys_updated_on": "2025-01-10 10:00:00",
                        "sys_updated_by": "alice",
                        "downloaded_at": "2025-01-10T10:05:00+00:00",
                    }
                }
            ),
            encoding="utf-8",
        )
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "// changed remotely\nvar a = 1;\n",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "alice",
            "sys_scope": "global",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result["risk"]["attribution"] == "ownership_changed"
        assert result["risk"]["ownership_changed"] is True
        assert "bob" in result["message"]
        assert result["other_editors_since_your_copy"] == ["bob"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_holding_the_last_stamp_yourself_does_not_clear_someone_elses_work(
        self, mock_fetch, mock_editors, mock_update, mock_config, mock_auth, download_root
    ):
        """The case sys_updated_by structurally cannot see.

        Download v1 -> bob edits v2 -> you push anything -> sys_updated_by is you
        again and bob is gone from that one field, while his change is still on
        the server. The gate read that as your own edit ("no one else's work is
        at stake") and would revert him.
        """
        mock_editors.return_value = {
            "checked": True,
            "complete": True,
            "attributable": True,
            "others": ["bob"],
            "versions": 3,
        }
        si_meta = download_root / "global" / "sys_script_include" / "_sync_meta.json"
        si_meta.write_text(
            json.dumps(
                {
                    "MyUtil": {
                        "sys_id": "si-1",
                        "sys_updated_on": "2025-01-10 10:00:00",
                        "downloaded_at": "2025-01-10T10:05:00+00:00",
                    }
                }
            ),
            encoding="utf-8",
        )
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "// bob's change is in here\nvar a = 1;\n",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "admin",  # the last stamp is MINE
            "sys_created_by": "admin",
            "sys_scope": "global",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["error"] == "CONFLICT_OTHER_USER"
        assert result["other_editors_since_your_copy"] == ["bob"]
        assert result["risk"]["level"] in ("high", "critical")
        mock_update.assert_not_called()
        # And the "clean fast-forward, force is safe" line must not appear.
        assert "clean fast-forward" not in result["message"]

    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_surfaces_attribution_before_push(
        self, mock_fetch, mock_editors, mock_config, mock_auth, download_root
    ):
        # The handoff must be visible at REVIEW time (diff), before any push.
        mock_editors.return_value = {
            "checked": True,
            "complete": True,
            "attributable": True,
            "others": ["bob"],
            "versions": 1,
        }
        si_meta = download_root / "global" / "sys_script_include" / "_sync_meta.json"
        si_meta.write_text(
            json.dumps(
                {
                    "MyUtil": {
                        "sys_id": "si-1",
                        "sys_updated_on": "2025-01-10 10:00:00",
                        "sys_updated_by": "alice",
                        "downloaded_at": "2025-01-10T10:05:00+00:00",
                    }
                }
            ),
            encoding="utf-8",
        )
        mock_fetch.return_value = {
            "sys_id": "si-1",
            "name": "MyUtil",
            "script": "var gr = new GlideRecord('task');",
            "sys_updated_on": "2025-01-12 10:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "alice",
        }
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )
        assert result["attribution"]["attribution"] == "ownership_changed"

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_protected_record_is_not_pre_blocked(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # sys_policy='read' must NOT pre-block the push on our own guess — the
        # record is protected against the API but may still be editable in this
        # scope (it's UI-editable). The write goes through to the writer; the SERVER
        # decides. (Earlier this hard-blocked, falsely calling an editable record
        # uneditable.)
        mock_fetch.side_effect = [
            {
                "sys_id": "si-1",
                "name": "MyUtil",
                "script": "// changed\nvar a = 1;\n",
                "sys_updated_on": "2025-01-10 10:00:00",
                "sys_policy": "read",
                "sys_scope": "global",
            },
            {"sys_id": "si-1", "sys_updated_on": "2025-01-10 11:00:00"},
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "si-1"}
        path = download_root / "global" / "sys_script_include" / "MyUtil.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert result.get("error") != "PROTECTED_RECORD"
        mock_update.assert_called_once()  # write reached the server, not pre-refused

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_crlf_only_delta_is_no_change(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # Local (LF) vs remote (CRLF) with identical text must NOT push — pushing
        # pure line-ending noise can spuriously trip ACL/conflict paths.
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        path.write_text("var x = 1;\nvar y = 2;\n", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;\r\nvar y = 2;\r\n",
            "sys_updated_on": "2025-01-10 10:00:00",
        }

        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert "No changes to push" in result["message"]
        mock_update.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_403_sp_table_hint_mentions_service_portal(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_sn_query,
        mock_config,
        mock_auth,
        download_root,
    ):
        # sp_* tables carry protections beyond role/ACL; the 403 hint must call
        # that out so the user doesn't chase update-set/role red herrings.
        mock_fetch.side_effect = [
            {
                "sys_id": "prov-1",
                "name": "myService",
                "script": "angular.module('x').factory('myService',function(){ /* old */ });",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {"sys_scope": {"value": "scope-1", "display_value": "x_app_testapp"}},
        ]
        mock_update.return_value = {
            "error": "ACL Exception Update Failed due to security constraints",
            "status": 403,
        }
        mock_sn_query.return_value = {"results": []}

        path = download_root / "global" / "sp_angular_provider" / "myService.script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert result["status"] == 403
        assert "Service Portal" in result["hint"]
        assert "SP Designer" in result["hint"]
        mock_write_meta.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_business_rule_condition(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # Editing only condition.js pushes the BR condition field — the gap that
        # forced manual reapply because sys_script wasn't a sync-supported table.
        mock_fetch.side_effect = [
            {
                "sys_id": "br-1",
                "name": "MyRule",
                "condition": "current.state.changesTo('4')",  # differs from local
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {
                "sys_id": "br-1",
                "condition": "current.state.changesTo('3')",  # landed = local
                "sys_updated_on": "2025-01-10 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "br-1"}

        path = download_root / "global" / "sys_script" / "MyRule" / "condition.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is True
        assert result["fields_pushed"] == ["condition"]
        pushed_params = mock_update.call_args.args[2]
        assert pushed_params.table == "sys_script"
        assert "condition" in pushed_params.update_data

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_403_acl_does_not_poison_sync_meta(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # ServiceNow rejects (e.g. update set held by another user). The wrapper
        # must NOT mark sync_meta as updated, and must return actionable guidance.
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 0;",  # differs from local -> there is something to push
            "sys_updated_on": "2025-01-10 10:00:00",
        }
        mock_update.return_value = {
            "error": 'Update failed: {"error":{"detail":"ACL Exception Update Failed '
            'due to security constraints"}}',
            "status": 403,
        }
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert result["status"] == 403
        assert result["sync_meta_updated"] is False
        assert "update set" in result["hint"].lower()
        mock_write_meta.assert_not_called()  # local sync state NOT poisoned

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_403_surfaces_active_update_set_owner(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_sn_query,
        mock_config,
        mock_auth,
        download_root,
    ):
        # On 403, the tool internally resolves who holds the scope's in-progress
        # update set so the caller sees the likely culprit without a manual lookup.
        mock_fetch.side_effect = [
            # conflict-comparison fetch (before push)
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            # scope fetch on the 403 path
            {"sys_scope": {"value": "scope-1", "display_value": "x_app_testapp"}},
        ]
        mock_update.return_value = {
            "error": "Update failed: ACL Exception Update Failed due to security constraints",
            "status": 403,
        }
        mock_sn_query.side_effect = [
            # 1) _active_update_sets — in-progress sets in the component's scope
            {
                "results": [
                    {
                        "name": "KH refactor",
                        "sys_created_by": "jane.doe",
                        "sys_updated_by": "jane.doe",
                        "sys_updated_on": "2026-05-27 09:00:00",
                    }
                ]
            },
            # 2) _record_update_set_hold — no open set holds THIS record
            {"results": []},
        ]
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert result["active_update_sets"][0]["name"] == "KH refactor"
        assert result["active_update_sets"][0]["updated_by"] == "jane.doe"
        # in-progress update sets queried for the component's scope (FIRST sn_query call)
        assert "scope-1" in mock_sn_query.call_args_list[0].args[2].query
        # the record-level hold lookup queries sys_update_xml for THIS record
        assert mock_sn_query.call_args_list[1].args[2].table == "sys_update_xml"
        mock_write_meta.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_403_surfaces_cross_user_update_set_hold(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_sn_query,
        mock_config,
        mock_auth,
        download_root,
    ):
        # 403 where THIS record is held in ANOTHER user's UNCOMMITTED update set.
        # The tool must name the holder + set and say it is NOT the caller's own
        # update set/scope — the exact misdiagnosis this change fixes.
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",  # == baseline, no drift
            },
            {"sys_scope": {"value": "scope-1", "display_value": "x_app_testapp"}},
        ]
        mock_update.return_value = {
            "error": "ACL Exception Update Failed due to security constraints",
            "status": 403,
        }
        mock_sn_query.side_effect = [
            {"results": []},  # _active_update_sets (scope-wide)
            {
                "results": [
                    {
                        "update_set.name": "Sprint 12 fixes",
                        "update_set.state": "in progress",
                        "sys_updated_by": "other.dev",
                    }
                ]
            },  # _record_update_set_hold — held by another user, open
        ]
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert result["record_hold"]["held_by"] == "other.dev"
        assert result["record_hold"]["update_set"] == "Sprint 12 fixes"
        hint = result["hint"].lower()
        # The hold is named as a CANDIDATE, neither asserted as the cause nor ruled
        # out. Ruling it out ("does not lock", "verify roles") was measured wrong:
        # the held records were exactly the ones that 403'd.
        assert "other.dev" in hint
        assert "candidate cause (not confirmed)" in hint
        assert "does not by itself lock" not in hint
        assert "verify roles" not in hint
        # Deterministic next step: the save that moves the record into the
        # caller's own set, then re-diff — never "don't bother with the update set".
        assert result["blocked_reason"] == "target_write_acl_denied"
        action = result["recommended_action"].lower()
        assert "do not wait on any user's update set" not in action
        assert "your current update set" in action
        assert "sprint 12 fixes" in action
        assert "diff_local_component" in action
        assert "ui" in action
        mock_write_meta.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_403_no_hold_when_update_set_committed(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_sn_query,
        mock_config,
        mock_auth,
        download_root,
    ):
        # The holding set is COMMITTED -> released -> not a live hold. The hint
        # must NOT blame another user and must point at ACL/SP protection instead.
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {"sys_scope": {"value": "scope-1", "display_value": "x_app_testapp"}},
        ]
        mock_update.return_value = {
            "error": "ACL Exception Update Failed due to security constraints",
            "status": 403,
        }
        mock_sn_query.side_effect = [
            {"results": []},  # _active_update_sets
            {
                "results": [
                    {
                        "update_set.name": "Sprint 12 fixes",
                        "update_set.state": "complete",  # committed -> released
                        "sys_updated_by": "other.dev",
                    }
                ]
            },
        ]
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is False
        assert "record_hold" not in result
        # No live hold → the hint must NOT name/ blame another user, and must point
        # at the real likely cause (Service Portal protection) instead.
        hint = result["hint"].lower()
        assert "other.dev" not in hint
        assert "service portal" in hint

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_conflict_live_note_released(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        # Remote moved since download (drift), but NO ONE holds it now -> frame it
        # as a clean fast-forward, not a stale download-baseline "someone holds it".
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",  # newer than 2025-01-10 baseline
        }
        mock_sn_query.side_effect = [
            # 1. version history: the change is recorded, and it was mine
            {"results": [{"sys_created_by": "admin", "sys_created_on": "2025-01-15 12:00:00"}]},
            {"results": []},  # 2. no live hold
        ]
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["error"] in ("CONFLICT", "CONFLICT_OTHER_USER")
        assert result["record_hold"] is None
        msg = result["message"].lower()
        assert "fast-forward" in msg
        assert "force=true" in msg

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_an_empty_history_is_not_a_clean_bill_of_health(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        """sys_update_version exists for records captured in update sets, not for
        every table. We only ask about a record the server ALREADY said moved — so
        a history with no record of that change is not tracking it, and an empty
        result would otherwise read as the cleanest possible answer."""
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",
        }
        mock_sn_query.return_value = {"results": []}  # untracked table, and no hold
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        msg = result["message"].lower()
        assert "fast-forward" not in msg
        assert "not tracked in update sets" in msg
        assert result["editor_history"]["covers_full_range"] is False

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_conflict_live_note_held(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        # Drift AND the record is still actively held by another user -> warn loudly.
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",
        }
        mock_sn_query.return_value = {
            "results": [
                {
                    "update_set.name": "Sprint 12 fixes",
                    "update_set.state": "in progress",
                    "sys_updated_by": "other.dev",
                }
            ]
        }
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["record_hold"]["held_by"] == "other.dev"
        assert "still held by" in result["message"].lower()

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_conflict_rejected(self, mock_fetch, mock_config, mock_auth, download_root):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",  # newer than download
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["error"] == "CONFLICT"
        assert "force" in result["message"].lower()

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_force_overrides_conflict(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 99;",
                "sys_updated_on": "2025-01-15 12:00:00",  # newer
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",  # landed = local
                "sys_updated_on": "2025-01-15 13:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path), force=True)
        )

        assert "error" not in result
        mock_update.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_no_changes_detected(self, mock_fetch, mock_config, mock_auth, download_root):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",  # same as local
            "sys_updated_on": "2025-01-10 10:00:00",
        }

        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert "No changes to push" in result["message"]

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_widget_directory(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "template": "<div>old</div>",
                "script": "var x = 0;",
                "client_script": "function go(){}",
                "css": ".a{}",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {
                "sys_id": "wid-1",
                "template": "<div>hello</div>",  # landed = local
                "script": "var x = 1;",  # landed = local
                "sys_updated_on": "2025-01-10 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        path = download_root / "global" / "sp_widget" / "my-widget"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )

        assert result["success"] is True
        pushed = result["fields_pushed"]
        assert "template" in pushed
        assert "script" in pushed

    def test_push_instance_mismatch(self, mock_auth, download_root):
        wrong_config = ServerConfig(
            instance_url="https://other.service-now.com",
            auth={"type": "basic", "basic": {"username": "a", "password": "b"}},
        )
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            wrong_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert "error" in result


# ---------------------------------------------------------------------------
# Download _sync_meta.json generation test
# ---------------------------------------------------------------------------
class TestDownloadSyncMeta:
    @patch("servicenow_mcp.tools.portal_tools.sn_query_all")
    def test_download_creates_sync_meta_files(
        self, mock_sn_query_all, mock_config, mock_auth, tmp_path
    ):
        from servicenow_mcp.tools.portal_tools import (
            DownloadPortalSourcesParams,
            download_portal_sources,
        )

        mock_sn_query_all.side_effect = [
            [
                {
                    "sys_id": "wid-1",
                    "name": "Test Widget",
                    "id": "test_widget",
                    "sys_scope": "global",
                    "template": "<div/>",
                    "script": "var t = new TestUtil();",
                    "client_script": "",
                    "link": "",
                    "css": "",
                    "option_schema": "",
                    "demo_data": "",
                    "sys_updated_on": "2025-06-01 09:00:00",
                }
            ],
            # M2M
            [{"sp_widget": {"value": "wid-1"}, "sp_angular_provider": {"value": "prov-1"}}],
            # Providers
            [
                {
                    "sys_id": "prov-1",
                    "name": "testService",
                    "script": "angular.module('x').factory('testService',function(){});",
                    "sys_updated_on": "2025-06-01 08:00:00",
                }
            ],
            # m2m_sp_widget_dependency: no CSS/JS dependency edges
            [],
            # Script includes
            [
                {
                    "sys_id": "si-1",
                    "name": "TestUtil",
                    "api_name": "global.TestUtil",
                    "script": "var gr = new GlideRecord('task');",
                    "sys_updated_on": "2025-06-01 07:00:00",
                }
            ],
        ]

        result = download_portal_sources(
            mock_config,
            mock_auth,
            DownloadPortalSourcesParams(
                output_dir=str(tmp_path / "global"),
                include_linked_script_includes=True,
                include_linked_angular_providers=True,
            ),
        )

        assert result["success"] is True
        scope = tmp_path / "global"

        # Widget sync meta
        widget_sync = scope / "sp_widget" / "_sync_meta.json"
        assert widget_sync.exists()
        data = json.loads(widget_sync.read_text())
        assert "test_widget" in data
        assert data["test_widget"]["sys_id"] == "wid-1"
        assert data["test_widget"]["sys_updated_on"] == "2025-06-01 09:00:00"
        assert "downloaded_at" in data["test_widget"]

        # Provider sync meta
        prov_sync = scope / "sp_angular_provider" / "_sync_meta.json"
        assert prov_sync.exists()
        pdata = json.loads(prov_sync.read_text())
        assert "testService" in pdata
        assert pdata["testService"]["sys_updated_on"] == "2025-06-01 08:00:00"

        # SI sync meta
        si_sync = scope / "sys_script_include" / "_sync_meta.json"
        assert si_sync.exists()
        sdata = json.loads(si_sync.read_text())
        assert "TestUtil" in sdata
        assert sdata["TestUtil"]["sys_updated_on"] == "2025-06-01 07:00:00"


# ---------------------------------------------------------------------------
# Extended coverage tests
# ---------------------------------------------------------------------------
class TestExtendedSyncCoverage:
    """Tests targeting previously uncovered lines in sync_tools.py."""

    # --- Lines 164-165: _read_sync_meta with corrupt JSON ---
    def test_read_sync_meta_corrupt_json(self, tmp_path):
        meta_file = tmp_path / "_sync_meta.json"
        meta_file.write_text("{invalid json!!!", encoding="utf-8")
        result = _read_sync_meta(tmp_path)
        assert result == {}

    # --- Lines 176-177: _read_map_json with corrupt JSON ---
    def test_read_map_json_corrupt_json(self, tmp_path):
        map_file = tmp_path / "_map.json"
        map_file.write_text("{broken!!!", encoding="utf-8")
        result = _read_map_json(tmp_path)
        assert result == {}

    # --- Lines 192-195: _is_download_root detecting scope/table structure ---
    def test_is_download_root_scope_table_structure(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        # No _settings.json, but has scope/table/_map.json structure
        scope = root / "global"
        scope.mkdir()
        table_dir = scope / "sp_widget"
        table_dir.mkdir()
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        assert _is_download_root(root) is True

    # --- Lines 235: _resolve_local_path folder-based table with dot-file skip ---
    def test_resolve_folder_table_skips_dot_prefix_files(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        hf_dir = scope / "sp_header_footer" / "my-hf"
        hf_dir.mkdir(parents=True)
        # Only dot-prefixed file in TABLE_FILE_FIELD_MAP for sp_header_footer:
        # there are no dot-prefixed entries for sp_header_footer, so just test
        # that non-editable files are skipped by providing only unsupported files
        (hf_dir / "random.txt").write_text("data", encoding="utf-8")
        (scope / "sp_header_footer" / "_map.json").write_text(
            json.dumps({"my-hf": "hf-1"}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="No editable source files"):
            _resolve_local_path(hf_dir)

    # --- Lines 240: _resolve_local_path folder with no editable files ---
    def test_resolve_folder_no_editable_files(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        widget_dir = scope / "sp_widget" / "empty-widget"
        widget_dir.mkdir(parents=True)
        # No template.html, script.js, etc.
        (widget_dir / "readme.md").write_text("docs", encoding="utf-8")
        (scope / "sp_widget" / "_map.json").write_text(
            json.dumps({"empty-widget": "wid-x"}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="No editable source files"):
            _resolve_local_path(widget_dir)

    # --- Lines 275: _resolve_local_path folder-based file where component not in _map.json ---
    def test_resolve_folder_file_not_in_map(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        widget_dir = scope / "sp_widget" / "ghost"
        widget_dir.mkdir(parents=True)
        (widget_dir / "template.html").write_text("<div/>", encoding="utf-8")
        # _map.json exists but does not contain 'ghost'
        (scope / "sp_widget" / "_map.json").write_text(
            json.dumps({"other": "wid-99"}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="not found"):
            _resolve_local_path(widget_dir / "template.html")

    # --- Lines 305: _resolve_local_path single-file table with wrong filename suffix ---
    def test_resolve_single_file_wrong_suffix(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        si_dir = scope / "sys_script_include"
        si_dir.mkdir()
        (si_dir / "MyUtil.wrong.txt").write_text("data", encoding="utf-8")
        (si_dir / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")
        with pytest.raises(ValueError, match="Cannot parse filename"):
            _resolve_local_path(si_dir / "MyUtil.wrong.txt")

    # --- Lines 313: _resolve_local_path single-file table where component not in _map.json ---
    def test_resolve_single_file_not_in_map(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        si_dir = scope / "sys_script_include"
        si_dir.mkdir()
        (si_dir / "Orphan.script.js").write_text("code", encoding="utf-8")
        # Map does not contain 'Orphan'
        (si_dir / "_map.json").write_text(json.dumps({"Other": "si-99"}), encoding="utf-8")
        with pytest.raises(ValueError, match="not found"):
            _resolve_local_path(si_dir / "Orphan.script.js")

    # --- Lines 368-387: _batch_fetch_updated_on ---
    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_batch_fetch_updated_on(self, mock_sn_query, mock_config, mock_auth):
        mock_sn_query.return_value = {
            "results": [
                {
                    "sys_id": "wid-1",
                    "sys_updated_on": "2025-01-10 10:00:00",
                    "sys_updated_by": "alice",
                },
                {
                    "sys_id": "wid-2",
                    "sys_updated_on": "2025-01-11 11:00:00",
                    "sys_updated_by": "bob",
                },
            ]
        }
        result = _batch_fetch_updated_on(mock_config, mock_auth, "sp_widget", ["wid-1", "wid-2"])
        assert result == {
            "wid-1": {"on": "2025-01-10 10:00:00", "by": "alice"},
            "wid-2": {"on": "2025-01-11 11:00:00", "by": "bob"},
        }
        mock_sn_query.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_batch_fetch_updated_on_empty(self, mock_sn_query, mock_config, mock_auth):
        result = _batch_fetch_updated_on(mock_config, mock_auth, "sp_widget", [])
        assert result == {}
        mock_sn_query.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_batch_fetch_updated_on_handles_empty_rows(self, mock_sn_query, mock_config, mock_auth):
        mock_sn_query.return_value = {"results": [{"sys_id": "", "sys_updated_on": ""}]}
        result = _batch_fetch_updated_on(mock_config, mock_auth, "sp_widget", ["bad-id"])
        # Empty sys_id should be skipped
        assert result == {}

    # --- Lines 401: _find_table_dirs direct table dir (not under scope) ---
    def test_find_table_dirs_direct(self, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        # Direct table dir under root (no scope subdirectory)
        table_dir = root / "sp_widget"
        table_dir.mkdir()
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        result = _find_table_dirs(root, "sp_widget")
        assert len(result) == 1
        assert result[0] == table_dir

    # --- Lines 428: _scan_download_root with empty map_data ---
    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_scan_download_root_empty_map(self, mock_batch, mock_config, mock_auth, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        table_dir = scope / "sp_widget"
        table_dir.mkdir()
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        result = _scan_download_root(mock_config, mock_auth, root)
        assert result["mode"] == "scan"
        assert result["summary"]["total"] == 0
        mock_batch.assert_not_called()

    # --- Lines 461: _scan_download_root with no local files ---
    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_scan_download_root_no_local_files(self, mock_batch, mock_config, mock_auth, tmp_path):
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        table_dir = scope / "sys_script_include"
        table_dir.mkdir()
        (table_dir / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")
        # No actual script file exists, so local_files will be empty
        mock_batch.return_value = {"si-1": {"on": "2025-01-10 10:00:00", "by": "alice"}}
        result = _scan_download_root(mock_config, mock_auth, root)
        assert result["mode"] == "scan"
        assert result["summary"]["total"] == 0

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_scan_download_root_finds_provider_folder_layout(
        self, mock_batch, mock_config, mock_auth, tmp_path
    ):
        """A provider downloaded as a folder (<name>/script.js) used to be
        skipped by the scope scan because it only looked for the flat layout."""
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        prov_dir = scope / "sp_angular_provider"
        prov_dir.mkdir()
        (prov_dir / "_map.json").write_text(json.dumps({"myService": "prov-1"}), encoding="utf-8")
        rec = prov_dir / "myService"
        rec.mkdir()
        (rec / "script.js").write_text("angular.module('x');", encoding="utf-8")
        mock_batch.return_value = {"prov-1": {"on": "2025-01-10 10:00:00", "by": "alice"}}

        result = _scan_download_root(mock_config, mock_auth, root)

        names = {c["name"] for c in result["components"]}
        assert "myService" in names

    # --- Lines 472-473, 485-488: _scan_download_root status transitions ---
    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_scan_download_root_unknown_status(self, mock_batch, mock_config, mock_auth, tmp_path):
        """Component with no sync_meta (has_sync_meta=False) -> status 'unknown'."""
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        si_dir = scope / "sys_script_include"
        si_dir.mkdir()
        (si_dir / "MyUtil.script.js").write_text("code", encoding="utf-8")
        (si_dir / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")
        # No _sync_meta.json -> has_sync_meta=False -> status='unknown'
        mock_batch.return_value = {"si-1": {"on": "2025-01-10 10:00:00", "by": "alice"}}
        result = _scan_download_root(mock_config, mock_auth, root)
        assert result["mode"] == "scan"
        statuses = {c["name"]: c["status"] for c in result["components"]}
        assert statuses.get("MyUtil") == "unknown"

    @patch("servicenow_mcp.tools.sync_tools._batch_fetch_updated_on")
    def test_scan_download_root_unchanged_status(
        self, mock_batch, mock_config, mock_auth, tmp_path
    ):
        """Component with matching timestamps and unmodified local files -> 'unchanged'."""
        root = tmp_path / "output"
        root.mkdir()
        (root / "_settings.json").write_text(
            json.dumps({"name": "t", "url": "https://test.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        scope = root / "global"
        scope.mkdir()
        si_dir = scope / "sys_script_include"
        si_dir.mkdir()
        script_file = si_dir / "MyUtil.script.js"
        script_file.write_text("var gr = new GlideRecord('task');", encoding="utf-8")
        (si_dir / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        now_iso = _datetime.now(_UTC).isoformat()
        (si_dir / "_sync_meta.json").write_text(
            json.dumps(
                {
                    "MyUtil": {
                        "sys_id": "si-1",
                        "sys_updated_on": "2025-01-10 10:00:00",
                        "downloaded_at": now_iso,
                    }
                }
            ),
            encoding="utf-8",
        )
        mock_batch.return_value = {"si-1": {"on": "2025-01-10 10:00:00", "by": "alice"}}
        result = _scan_download_root(mock_config, mock_auth, root)
        statuses = {c["name"]: c["status"] for c in result["components"]}
        assert statuses.get("MyUtil") == "unchanged"

    # --- Lines 543-544: diff_local_component - invalid path ---
    def test_diff_resolve_error(self, mock_config, mock_auth, tmp_path):
        bad_path = tmp_path / "random" / "file.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(bad_path))
        )
        assert "error" in result

    # --- Lines 548-549: diff_local_component - instance mismatch (component mode) ---
    def test_diff_component_instance_mismatch(self, mock_auth, download_root):
        wrong_config = ServerConfig(
            instance_url="https://other.service-now.com",
            auth={"type": "basic", "basic": {"username": "a", "password": "b"}},
        )
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            wrong_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )
        assert "error" in result
        # Leads with the actionable retry (issue #65/P2-1).
        assert "instance=<alias>" in result["error"]

    # --- Lines 556-557: diff_local_component - fetch error ---
    @patch(
        "servicenow_mcp.tools.sync_tools._fetch_portal_component_record",
        side_effect=ValueError("API error"),
    )
    def test_diff_fetch_error(self, mock_fetch, mock_config, mock_auth, download_root):
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(path))
        )
        assert "error" in result
        assert "API error" in result["error"]

    # --- Lines 575: diff_local_component - missing file (file_path doesn't exist) ---
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_missing_local_file_skipped(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "sys_updated_on": "2025-01-10 10:00:00",
        }
        # Delete the local file so file_path.exists() is False (line 574-575)
        script = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        script.unlink()
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(script))
        )
        # The file is gone, so _resolve_local_path raises ValueError
        assert "error" in result

    # --- Lines 594: diff_local_component - diff truncation ---
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_truncation(self, mock_fetch, mock_config, mock_auth, download_root):
        # Create a large local file to trigger diff truncation (MAX_DIFF_LINES=120)
        long_lines = "\n".join(f"line {i}" for i in range(200))
        script = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        script.write_text(long_lines, encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "original",
            "sys_updated_on": "2025-01-10 10:00:00",
        }
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(script))
        )
        diffs = result.get("diffs", [])
        assert len(diffs) == 1
        assert diffs[0]["status"] == "modified"
        # The budget bounds what is SHOWN, never what is KNOWN: totals cover the
        # whole diff, and the cut hunk can be requested whole.
        assert "request hunk=1" in diffs[0]["diff"]
        assert (diffs[0]["lines_added"], diffs[0]["lines_removed"]) == (200, 1)
        assert diffs[0]["hunk_index"][0]["added"] == 200

        whole = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(script), hunk=1)
        )["diffs"][0]
        assert whole["hunk_shown"] == 1
        assert "+line 199" in whole["diff"]

    # --- Lines 637-638: update_remote_from_local resolve error ---
    def test_push_resolve_error(self, mock_config, mock_auth, tmp_path):
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(tmp_path / "nope.js"))
        )
        assert "error" in result

    # --- Lines 651-652: update_remote_from_local fetch error ---
    @patch(
        "servicenow_mcp.tools.sync_tools._fetch_portal_component_record",
        side_effect=ValueError("fetch err"),
    )
    def test_push_fetch_error(self, mock_fetch, mock_config, mock_auth, download_root):
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert "error" in result
        assert "fetch err" in result["error"]

    # --- Lines 682: update_remote_from_local - file_path doesn't exist during push ---
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_no_changes(self, mock_fetch, mock_config, mock_auth, download_root):
        """All local files match remote content -> no changes to push."""
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "template": "<div>hello</div>",
            "client_script": "function go(){}",
            "css": ".a{}",
            "sys_updated_on": "2025-01-10 10:00:00",
        }
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(widget_dir))
        )
        assert "No changes to push" in result["message"]

    # --- Lines 723-724: update_remote_from_local - push failure ---
    @patch(
        "servicenow_mcp.tools.sync_tools.update_portal_component",
        side_effect=RuntimeError("network error"),
    )
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_update_failure(
        self,
        mock_fetch,
        mock_update,
        mock_config,
        mock_auth,
        download_root,
    ):
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 0;",
            "sys_updated_on": "2025-01-10 10:00:00",
        }
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        assert "error" in result
        assert "Push failed" in result["error"]

    # --- Lines 743-744: update_remote_from_local - sync meta update failure ---
    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta", side_effect=OSError("write err"))
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_sync_meta_failure(
        self,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-10 10:00:00",
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",  # landed = local
                "sys_updated_on": "2025-01-10 11:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"
        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(path))
        )
        # Should still succeed despite sync meta update failure
        assert result["success"] is True


# ---------------------------------------------------------------------------
# Origin provenance: app-source downloads (manifest-only) must be cross-instance
# checked too. The hard block is sound here — origin URL is recorded at download,
# so comparing it to the push target is provenance, not a sys_id heuristic.
# ---------------------------------------------------------------------------


class TestOriginProvenance:
    def _cfg(self, url):
        return ServerConfig(
            instance_url=url,
            auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
        )

    def test_resolve_origin_prefers_settings(self, tmp_path):
        (tmp_path / "_settings.json").write_text(
            json.dumps({"url": "https://portal.service-now.com"}), encoding="utf-8"
        )
        (tmp_path / "_manifest.json").write_text(
            json.dumps({"instance": "https://app.service-now.com"}), encoding="utf-8"
        )
        assert _resolve_origin_url(tmp_path) == "https://portal.service-now.com"

    def test_resolve_origin_falls_back_to_manifest(self, tmp_path):
        # download_app_sources writes only _manifest.json (no _settings.json).
        (tmp_path / "_manifest.json").write_text(
            json.dumps({"instance": "https://app.service-now.com"}), encoding="utf-8"
        )
        assert _find_settings_json(tmp_path) == {}
        assert _resolve_origin_url(tmp_path) == "https://app.service-now.com"

    def test_resolve_origin_empty_without_provenance(self, tmp_path):
        assert _resolve_origin_url(tmp_path) == ""

    def test_find_manifest_walks_up(self, tmp_path):
        (tmp_path / "_manifest.json").write_text(
            json.dumps({"instance": "https://app.service-now.com"}), encoding="utf-8"
        )
        nested = tmp_path / "global" / "sys_script_include"
        nested.mkdir(parents=True)
        assert _find_manifest_json(nested).get("instance") == "https://app.service-now.com"

    def test_manifest_only_blocks_cross_instance_push(self, tmp_path):
        """The previously-silent gap: app-source tree (manifest, no settings)
        downloaded from prod, then resolved while connected to dev → must block."""
        root = tmp_path / "out"
        root.mkdir()
        (root / "_manifest.json").write_text(
            json.dumps({"instance": "https://prod.service-now.com"}), encoding="utf-8"
        )
        si = root / "global" / "sys_script_include"
        si.mkdir(parents=True)
        (si / "MyUtil.script.js").write_text("var x = 1;", encoding="utf-8")
        (si / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")

        resolved = _resolve_local_path(si / "MyUtil.script.js")
        assert resolved.instance_url == "https://prod.service-now.com"

        with pytest.raises(ValueError, match="Retry this call with instance=<alias>"):
            _validate_instance_url(resolved, self._cfg("https://dev.service-now.com"))

    def test_manifest_only_same_instance_passes(self, tmp_path):
        root = tmp_path / "out"
        root.mkdir()
        (root / "_manifest.json").write_text(
            json.dumps({"instance": "https://dev.service-now.com"}), encoding="utf-8"
        )
        si = root / "global" / "sys_script_include"
        si.mkdir(parents=True)
        (si / "MyUtil.script.js").write_text("var x = 1;", encoding="utf-8")
        (si / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")

        resolved = _resolve_local_path(si / "MyUtil.script.js")
        # Same instance → validation passes (no raise).
        _validate_instance_url(resolved, self._cfg("https://dev.service-now.com"))

    def test_no_provenance_resolves_empty_origin(self, tmp_path):
        """No _settings.json and no _manifest.json → origin unknown ("") so the
        push fails open with a warning rather than a hard block."""
        si = tmp_path / "global" / "sys_script_include"
        si.mkdir(parents=True)
        (si / "MyUtil.script.js").write_text("var x = 1;", encoding="utf-8")
        (si / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")

        resolved = _resolve_local_path(si / "MyUtil.script.js")
        assert resolved.instance_url == ""
        # Unknown origin never blocks.
        _validate_instance_url(resolved, self._cfg("https://dev.service-now.com"))

    def test_directory_scan_blocks_manifest_only_mismatch(self, tmp_path):
        """diff_local_component directory-mode also honors manifest provenance:
        a prod-origin app-source dir scanned while connected to dev → error,
        before any remote fetch."""
        root = tmp_path / "out"
        root.mkdir()
        (root / "_manifest.json").write_text(
            json.dumps({"instance": "https://prod.service-now.com"}), encoding="utf-8"
        )
        result = _scan_download_root(self._cfg("https://dev.service-now.com"), MagicMock(), root)
        # Leads with the actionable retry (issue #65/P2-1), names the origin.
        assert result.get("error", "").startswith("Retry this diff with instance=<alias>")
        assert "prod.service-now.com" in result["error"]


# ---------------------------------------------------------------------------
# Wrong-instance routing: the message names the alias when the registry knows
# it. Sending the caller to list_instances costs a round trip to learn what this
# process already holds — and the observed failure was the caller re-issuing the
# same broken call instead of taking that detour.
# ---------------------------------------------------------------------------
class TestInstanceAliasInRetryHint:
    _REGISTRY = json.dumps(
        {
            "dev": {"url": "https://dev.service-now.com"},
            "prod": {"url": "https://prod.service-now.com/"},
        }
    )

    def _cfg(self, url):
        return ServerConfig(
            instance_url=url,
            auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
        )

    def _tree(self, tmp_path, origin):
        root = tmp_path / "out"
        root.mkdir()
        (root / "_manifest.json").write_text(json.dumps({"instance": origin}), encoding="utf-8")
        return root

    def test_resolves_alias_by_host(self, monkeypatch):
        monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", self._REGISTRY)
        # Trailing slash on the registry side, none on the origin side — the host
        # is what identifies the instance, not the exact string.
        assert _alias_for_instance_url("https://prod.service-now.com") == "prod"
        assert _alias_for_instance_url("https://dev.service-now.com/") == "dev"

    def test_unregistered_origin_has_no_alias(self, monkeypatch):
        monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", self._REGISTRY)
        assert _alias_for_instance_url("https://sandbox.service-now.com") == ""

    def test_malformed_registry_degrades_instead_of_raising(self, monkeypatch):
        """A diagnostic must never be the thing that raises — a broken config
        loses the alias, it does not replace a useful error with a parse error."""
        monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", "{not json")
        assert _alias_for_instance_url("https://prod.service-now.com") == ""

    def test_no_registry_keeps_the_lookup_instruction(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SERVICENOW_INSTANCE_CONFIG", raising=False)
        result = _scan_download_root(
            self._cfg("https://dev.service-now.com"),
            MagicMock(),
            self._tree(tmp_path, "https://prod.service-now.com"),
        )
        assert "instance=<alias> (run list_instances to find it)" in result["error"]

    def test_scan_names_the_alias(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", self._REGISTRY)
        result = _scan_download_root(
            self._cfg("https://dev.service-now.com"),
            MagicMock(),
            self._tree(tmp_path, "https://prod.service-now.com"),
        )
        assert result["error"].startswith("Retry this diff with instance='prod'.")
        assert "list_instances" not in result["error"]

    def test_push_gate_names_the_alias_for_both_params(self, monkeypatch, tmp_path):
        """The push path needs TWO routed params — a caller told only the first
        comes back for a second failure on confirm_instance."""
        monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", self._REGISTRY)
        root = self._tree(tmp_path, "https://prod.service-now.com")
        si = root / "global" / "sys_script_include"
        si.mkdir(parents=True)
        (si / "MyUtil.script.js").write_text("var x = 1;", encoding="utf-8")
        (si / "_map.json").write_text(json.dumps({"MyUtil": "si-1"}), encoding="utf-8")

        resolved = _resolve_local_path(si / "MyUtil.script.js")
        with pytest.raises(ValueError) as excinfo:
            _validate_instance_url(resolved, self._cfg("https://dev.service-now.com"))
        message = str(excinfo.value)
        assert message.startswith("Retry this call with instance='prod'.")
        assert "confirm_instance='prod'" in message
        assert "list_instances" not in message


# ---------------------------------------------------------------------------
# Hardened baseline-drift conflict gate — cross-user overwrite protection.
# Baseline for "my-widget" in download_root is 2025-01-10 10:00:00; me = admin.
# ---------------------------------------------------------------------------
class TestPushConflictGate:
    def _widget_path(self, download_root):
        return download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    def _remote(self, *, updated_by, updated_on="2025-01-12 09:00:00", script="var x = 0;"):
        return {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": script,  # differs from local "var x = 1;"
            "sys_updated_on": updated_on,  # newer than baseline → drift
            "sys_updated_by": updated_by,
        }

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_cross_user_drift_blocks_without_confirm(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        mock_fetch.return_value = self._remote(updated_by="coworker@corp.com")
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root))),
        )
        assert result["error"] == "CONFLICT_OTHER_USER"
        assert "coworker@corp.com" in result["message"]
        assert result["remote_updated_by"] == "coworker@corp.com"
        mock_update.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_force_overrides_cross_user(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # Verification gate, not a hard block: once you've seen who/when (the
        # un-forced call surfaces it), force=true overrides a coworker's edit too.
        mock_fetch.side_effect = [
            self._remote(updated_by="coworker@corp.com"),
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",  # landed = local
                "sys_updated_on": "2025-01-12 10:00:00",
            },  # post-update meta
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root)), force=True),
        )
        assert result.get("success") is True
        mock_update.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_self_drift_uses_force_gate_not_cross_user(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        # Remote edited by ME (admin) after download → lighter CONFLICT, force-able.
        mock_fetch.return_value = self._remote(updated_by="admin")
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root))),
        )
        assert result["error"] == "CONFLICT"  # not CONFLICT_OTHER_USER
        mock_update.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_self_drift_force_proceeds(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        mock_fetch.side_effect = [
            self._remote(updated_by="admin"),
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",  # landed = local
                "sys_updated_on": "2025-01-12 10:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root)), force=True),
        )
        assert result.get("success") is True
        mock_update.assert_called_once()


# ---------------------------------------------------------------------------
# Cross-instance deploy — push dev-origin local source to a different (test)
# instance, re-resolving the target record BY NAME (no re-download, sys_id-safe).
# Origin is forced to dev; mock_config targets test.
# ---------------------------------------------------------------------------
class TestCrossInstanceDeploy:
    def _widget_path(self, root):
        return root / "global" / "sp_widget" / "my-widget" / "script.js"

    def _set_origin_dev(self, root):
        (root / "_settings.json").write_text(
            json.dumps({"name": "dev", "url": "https://dev.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_no_changes_on_a_cross_instance_deploy_names_what_it_compared(
        self, mock_resolve, mock_fetch, mock_config, mock_auth, download_root
    ):
        """ "No changes to push" must not read as "the deploy is done".

        The target of a push is the ACTIVE instance unless the call is routed
        with instance=<alias>, and write tools did not advertise that field until
        v1.23.5. So a promotion of a test-origin file ran against dev, found the
        change already there, and answered "No changes to push — local files
        match remote." Nothing reached test. It was recorded as deployed.

        This is the most reassuring sentence the tool can print, which is exactly
        why it has to say which server it is about.
        """
        self._set_origin_dev(download_root)
        path = self._widget_path(download_root)
        body = path.read_text(encoding="utf-8")
        mock_resolve.return_value = [{"sys_id": "target-sys-id", "name": "my-widget"}]
        # Target already holds the identical body -> nothing to push.
        mock_fetch.return_value = {
            "sys_id": "target-sys-id",
            "name": "my-widget",
            "script": body,
            "sys_updated_on": "2026-08-04 00:00:00",
            "sys_updated_by": "alice",
            "sys_mod_count": "3",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(path), cross_instance_deploy=True),
        )

        assert result.get("nothing_was_deployed") is True
        assert result["compared_against"] == "https://test.service-now.com"
        assert result["local_came_from"] == "https://dev.service-now.com"
        # It has to point at the routing that would actually deploy it.
        assert "instance=" in result["message"] and "confirm_instance=" in result["message"]

    def test_the_refusal_names_the_alias_and_both_directions(
        self, mock_config, mock_auth, download_root, monkeypatch
    ):
        """A hint the caller has to resolve first is a hint they will skip.

        The refusal used to name one option — promote INTO the active instance —
        and told nobody that the usual intent, pushing a downloaded copy back to
        where it came from, is a single parameter away. A session read it,
        concluded cross-instance deploys were impossible from MCP, and
        hand-assembled a deploy XML: the one path this repo forbids outright.

        And "pass the alias of that instance" is not usable as written. The
        measured failure for that shape is not looking the alias up, it is
        retrying the same call, so the alias is resolved and printed.
        """
        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps(
                {
                    "dev": {"url": "https://dev.service-now.com", "allow_writes": True},
                    "test": {"url": "https://test.service-now.com", "allow_writes": True},
                }
            ),
        )
        self._set_origin_dev(download_root)

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root))),
        )

        assert result["error"] == "CROSS_INSTANCE"
        assert result["origin_alias"] == "dev"
        # Direction 1: back to where it came from, spelled out, alias filled in.
        assert "instance='dev'" in result["message"]
        assert "confirm_instance='dev'" in result["message"]
        # Direction 2: promote into the active instance, still offered.
        assert "cross_instance_deploy=true" in result["message"]

    def test_the_gate_answers_the_question_instead_of_naming_a_tool(self):
        """ "Am I overwriting someone, or catching the target up" is answerable here.

        A cross-instance push has no shared baseline, so the conflict machinery
        cannot run and the gate could only say "go run compare_instances". But the
        unified diff is already computed at that point, and pure-addition vs
        also-removes-lines is the whole question — a real promotion today was
        classified by hand across four extra round trips to learn exactly this.
        """
        from servicenow_mcp.tools.sync_tools import _promotion_verdict

        catch_up = _promotion_verdict(
            [{"field": "script", "diff": "--- a\n+++ b\n@@ -1,1 +1,3 @@\n ctx\n+one\n+two"}],
            "bob",
        )
        assert catch_up["verdict"] == "target_is_behind"
        assert catch_up["lines_removed"] == 0
        assert "UP TO DATE" in catch_up["intent"]

        replaces = _promotion_verdict(
            [{"field": "script", "diff": "--- a\n+++ b\n@@ -1,2 +1,2 @@\n ctx\n-theirs\n+mine"}],
            "bob",
        )
        assert replaces["verdict"] == "replaces_target_content"
        assert replaces["lines_removed"] == 1
        assert replaces["fields_losing_lines"] == ["script"]
        # It must not claim the last editor wrote those lines — sys_updated_by
        # names only the last writer, the claim that has misled this repo before.
        assert "not necessarily the author" in replaces["intent"]

    def test_the_diff_header_lines_are_not_counted_as_changes(self):
        """`---`/`+++` are the diff's own header, not content."""
        from servicenow_mcp.tools.sync_tools import _promotion_verdict

        v = _promotion_verdict(
            [{"field": "script", "diff": "--- remote/script\n+++ local/script\n@@ -1 +1 @@\n ctx"}],
            "bob",
        )
        assert (v["lines_added"], v["lines_removed"]) == (0, 0)

    def test_a_copy_behind_its_own_origin_is_named_before_the_promotion(self, monkeypatch):
        """A promotion ships whatever the local tree holds, however old that is.

        The drift check is off on this path by construction — there is no shared
        baseline with the TARGET — which also left "my copy is behind its ORIGIN"
        undetectable. That is not hypothetical: a promotion run today was three
        days behind its origin and carried a crash the origin had already fixed,
        and the push path had nothing that could see it.
        """
        import servicenow_mcp.tools.sync_tools as st

        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps({"dev": {"url": "https://dev.service-now.com", "allow_writes": True}}),
        )
        monkeypatch.setattr(st, "_INSTANCE_RESOLVER", lambda alias: (MagicMock(), MagicMock()))
        monkeypatch.setattr(
            st,
            "sn_query_page",
            lambda *a, **k: (
                [
                    {
                        "sys_id": "s1",
                        "sys_mod_count": "9",
                        "sys_updated_on": "2026-08-04 10:00:00",
                        "sys_updated_by": "bob",
                    }
                ],
                1,
            ),
        )

        out = st._origin_freshness(
            "https://dev.service-now.com",
            "sp_widget",
            "s1",
            {"sys_mod_count": "6", "sys_updated_on": "2026-08-01 10:00:00"},
        )

        assert out["checked"] is True
        assert out["stale"] is True
        assert out["origin_alias"] == "dev"
        assert out["origin_last_editor"] == "bob"

    def test_a_bumped_counter_alone_is_not_called_a_source_change(self, monkeypatch):
        """mod_count rises for an unrelated field, a stamp, or your own last push.

        Reading "the body moved" off the counter is an inference presented as a
        reading. With a per-field sha in the anchor the origin's actual body is
        compared, and the verdict says which field moved and that it was proven
        by content.
        """
        import servicenow_mcp.tools.sync_tools as st
        from servicenow_mcp.utils.sync_anchor import field_sha

        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps({"dev": {"url": "https://dev.service-now.com", "allow_writes": True}}),
        )
        monkeypatch.setattr(st, "_INSTANCE_RESOLVER", lambda alias: (MagicMock(), MagicMock()))
        body = "unchanged body"
        # Counter jumped 6 -> 99, body identical: NOT a source change.
        monkeypatch.setattr(
            st,
            "sn_query_page",
            lambda *a, **k: ([{"sys_id": "s1", "sys_mod_count": "99", "script": body}], 1),
        )

        out = st._origin_freshness(
            "https://dev.service-now.com",
            "sp_widget",
            "s1",
            {"sys_mod_count": "6", "field_shas": {"script": field_sha(body)}},
            ["script"],
        )

        assert out["verified_by"] == "content"
        assert out["stale"] is False  # the counter moved; the source did not
        assert out["fields_changed_on_origin"] == []

    def test_without_a_sha_the_counter_verdict_is_labelled_as_such(self, monkeypatch):
        """A legacy tree still gets an answer — flagged as stamp-level, not content."""
        import servicenow_mcp.tools.sync_tools as st

        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps({"dev": {"url": "https://dev.service-now.com", "allow_writes": True}}),
        )
        monkeypatch.setattr(st, "_INSTANCE_RESOLVER", lambda alias: (MagicMock(), MagicMock()))
        monkeypatch.setattr(
            st, "sn_query_page", lambda *a, **k: ([{"sys_id": "s1", "sys_mod_count": "9"}], 1)
        )

        out = st._origin_freshness(
            "https://dev.service-now.com", "sp_widget", "s1", {"sys_mod_count": "6"}, ["script"]
        )

        assert out["verified_by"] == "stamp"
        assert out["stale"] is True

    def test_a_current_copy_is_not_called_stale(self, monkeypatch):
        import servicenow_mcp.tools.sync_tools as st

        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps({"dev": {"url": "https://dev.service-now.com", "allow_writes": True}}),
        )
        monkeypatch.setattr(st, "_INSTANCE_RESOLVER", lambda alias: (MagicMock(), MagicMock()))
        monkeypatch.setattr(
            st,
            "sn_query_page",
            lambda *a, **k: ([{"sys_id": "s1", "sys_mod_count": "6"}], 1),
        )

        out = st._origin_freshness(
            "https://dev.service-now.com", "sp_widget", "s1", {"sys_mod_count": "6"}
        )
        assert (out["checked"], out["stale"]) == (True, False)

    @pytest.mark.parametrize(
        "setup,expected",
        [
            ("no_resolver", "no instance registry"),
            ("unknown_alias", "not a configured alias"),
            ("no_anchor", "no anchor"),
            ("read_failed", "could not read"),
            ("not_there", "not on"),
        ],
    )
    def test_every_failure_says_not_checked_never_current(self, setup, expected, monkeypatch):
        """ "We could not ask" and "the origin has not moved" must not be one value.

        Five distinct reasons collapse to the same empty result if the return is
        a bare bool, and the caller picks the reassuring reading — the exact shape
        this codebase keeps finding.
        """
        import servicenow_mcp.tools.sync_tools as st

        monkeypatch.setenv(
            "SERVICENOW_INSTANCE_CONFIG",
            json.dumps({"dev": {"url": "https://dev.service-now.com", "allow_writes": True}}),
        )
        url, meta = "https://dev.service-now.com", {"sys_mod_count": "6"}
        if setup == "no_resolver":
            monkeypatch.setattr(st, "_INSTANCE_RESOLVER", None)
        else:
            monkeypatch.setattr(st, "_INSTANCE_RESOLVER", lambda a: (MagicMock(), MagicMock()))
        if setup == "unknown_alias":
            url = "https://elsewhere.service-now.com"
        if setup == "no_anchor":
            meta = {}
        if setup == "read_failed":
            monkeypatch.setattr(st, "sn_query_page", MagicMock(side_effect=RuntimeError("boom")))
        if setup == "not_there":
            monkeypatch.setattr(st, "sn_query_page", lambda *a, **k: ([], 0))

        out = st._origin_freshness(url, "sp_widget", "s1", meta)

        assert out["checked"] is False
        assert "stale" not in out  # never a verdict it did not earn
        assert expected in out["reason"]

    def test_blocked_without_optin_informs_not_walls(self, mock_config, mock_auth, download_root):
        self._set_origin_dev(download_root)
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(download_root))),
        )
        assert result["error"] == "CROSS_INSTANCE"
        assert result["origin_instance"] == "https://dev.service-now.com"
        assert result["target_instance"] == "https://test.service-now.com"
        assert "cross_instance_deploy=true" in result["message"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_an_unreviewed_cross_instance_overwrite_is_stopped_before_the_write(
        self, mock_resolve, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        """A promotion never reached the drift gate — `drifted` is False there by
        construction — so it took no force, no content confirmation and no review,
        and the warning describing what it replaced rode the SUCCESS ack: delivered
        after the write had landed. That is how another developer's revisions went
        to a target and were reported afterwards."""
        self._set_origin_dev(download_root)
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.return_value = {
            "sys_id": "TEST-wid-99",
            "name": "my-widget",
            "script": "var x = 0; // someone's work on the target",
            "sys_updated_on": "2025-01-12 09:00:00",
            "sys_updated_by": "other.dev",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )

        assert result["error"] == "CROSS_INSTANCE_UNREVIEWED"
        mock_update.assert_not_called()  # BEFORE the write, not after
        assert result["fields_to_overwrite"] == ["script"]
        assert result["diffs"]  # what the target loses, without another round trip
        assert result["risk"]["level"] != "none"
        assert "compare_instances" in result["message"]
        # The risk prose is embedded verbatim in the top-level message — the
        # attached risk dict must not ship the same ~350 tokens a second time.
        assert "message" not in result["risk"]

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_promotion_that_changes_nothing_is_not_gated(
        self, mock_resolve, mock_fetch, mock_update, _meta, mock_config, mock_auth, download_root
    ):
        """Nothing to overwrite => no decision to gate. The block must not become
        noise on an already-in-sync target."""
        self._set_origin_dev(download_root)
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.return_value = {
            "sys_id": "TEST-wid-99",
            "name": "my-widget",
            "script": "var x = 1;",  # identical to local
            "sys_updated_on": "2025-01-12 09:00:00",
            "sys_updated_by": "other.dev",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )

        assert "error" not in result
        mock_update.assert_not_called()  # no changes to push

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_target_not_found(self, mock_resolve, mock_config, mock_auth, download_root):
        self._set_origin_dev(download_root)
        mock_resolve.return_value = []
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )
        assert result["error"] == "TARGET_NOT_FOUND"

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_target_ambiguous(self, mock_resolve, mock_config, mock_auth, download_root):
        self._set_origin_dev(download_root)
        mock_resolve.return_value = [
            {"sys_id": "a", "name": "my-widget"},
            {"sys_id": "b", "name": "my-widget"},
        ]
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )
        assert result["error"] == "TARGET_AMBIGUOUS"
        assert len(result["candidates"]) == 2

    # ---------------------------------------------------------------------
    # A name is not unique across APPLICATIONS either
    #
    # Hit in real use: a widget existed twice on the target — once in the app
    # being deployed, once in an unrelated vendor app that must not be touched.
    # The lookup selected only sys_id and name, so the refusal listed two
    # 32-char ids and one name and the operator had to go look the records up to
    # learn what this process already had on disk. The single-match case was
    # worse: one namesake in the WRONG application was pushed to without a word.
    # ---------------------------------------------------------------------

    def _set_manifest_scope(self, root, scope):
        (root / "global" / "_manifest.json").write_text(
            json.dumps({"scope": scope, "instance": "https://dev.service-now.com"}),
            encoding="utf-8",
        )

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_the_scope_picks_the_right_one_of_two_namesakes(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        mock_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        self._set_origin_dev(download_root)
        self._set_manifest_scope(download_root, "x_myapp")
        mock_resolve.return_value = [
            {"sys_id": "theirs", "name": "my-widget", "sys_scope.scope": "x_vendor"},
            {"sys_id": "ours", "name": "my-widget", "sys_scope.scope": "x_myapp"},
        ]
        mock_fetch.side_effect = [
            {
                "sys_id": "ours",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-12 09:00:00",
                "sys_updated_by": "other.dev",
            },
            {
                "sys_id": "ours",
                "script": "var x = 1;",  # landed
                "sys_updated_on": "2025-01-12 10:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "ours"}

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)),
                cross_instance_deploy=True,
                force=True,
            ),
        )

        assert result.get("success") is True, result
        # The vendor app's record was never written to.
        assert mock_update.call_args.args[2].sys_id == "ours"

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_lone_namesake_in_another_app_is_refused_not_deployed_to(
        self, mock_resolve, mock_fetch, mock_config, mock_auth, download_root
    ):
        """The dangerous half. One match used to mean "deploy to it", whatever
        application it belonged to — a silent write into somebody else's app."""
        self._set_origin_dev(download_root)
        self._set_manifest_scope(download_root, "x_myapp")
        mock_resolve.return_value = [
            {"sys_id": "theirs", "name": "my-widget", "sys_scope.scope": "x_vendor"},
        ]

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )

        assert result["error"] == "TARGET_WRONG_SCOPE"
        assert result["local_scope"] == "x_myapp"
        assert result["candidates"][0]["scope"] == "x_vendor"
        mock_fetch.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_an_unrecorded_local_scope_never_turns_a_working_push_into_a_refusal(
        self, mock_resolve, mock_config, mock_auth, download_root
    ):
        """No _manifest.json means the scope is unknowable, not wrong.

        A guess here would refuse legitimate pushes, so the absence of a
        recorded scope falls back to exactly the old behaviour — and the
        candidates still carry the scope, which is the half that was missing
        from the refusal.
        """
        self._set_origin_dev(download_root)  # no manifest written
        mock_resolve.return_value = [
            {"sys_id": "a", "name": "my-widget", "sys_scope.scope": "x_one"},
            {"sys_id": "b", "name": "my-widget", "sys_scope.scope": "x_two"},
        ]

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)), cross_instance_deploy=True
            ),
        )

        assert result["error"] == "TARGET_AMBIGUOUS"
        assert result["local_scope"] is None
        assert {c["scope"] for c in result["candidates"]} == {"x_one", "x_two"}
        assert "_manifest.json" in result["message"]

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_table_that_reports_no_scope_is_unchanged(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        mock_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        """Not every table carries sys_scope. A row that reports none is an
        unanswered question, and an unanswered question must not block."""
        self._set_origin_dev(download_root)
        self._set_manifest_scope(download_root, "x_myapp")
        mock_resolve.return_value = [{"sys_id": "only", "name": "my-widget"}]
        mock_fetch.side_effect = [
            {
                "sys_id": "only",
                "name": "my-widget",
                "script": "var x = 0;",
                "sys_updated_on": "2025-01-12 09:00:00",
                "sys_updated_by": "other.dev",
            },
            {
                "sys_id": "only",
                "script": "var x = 1;",  # landed
                "sys_updated_on": "2025-01-12 10:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "only"}

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)),
                cross_instance_deploy=True,
                force=True,
            ),
        )

        assert result.get("success") is True, result

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_deploys_to_target_own_sys_id(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        mock_write_meta,
        mock_config,
        mock_auth,
        download_root,
    ):
        self._set_origin_dev(download_root)
        # Target (test) has its OWN sys_id for "my-widget", different from dev's wid-1.
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.side_effect = [
            {
                "sys_id": "TEST-wid-99",
                "name": "my-widget",
                "script": "var x = 0;",  # differs from local "var x = 1;"
                "sys_updated_on": "2025-01-12 09:00:00",  # newer than dev baseline — but
                "sys_updated_by": "whoever",  # drift gate is skipped for cross-instance
            },
            {
                "sys_id": "TEST-wid-99",
                "script": "var x = 1;",  # landed = local on the target instance
                "sys_updated_on": "2025-01-12 10:00:00",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "TEST-wid-99"}
        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(self._widget_path(download_root)),
                cross_instance_deploy=True,
                # Overwriting content the target holds now takes the same second
                # approval as any other overwrite (CROSS_INSTANCE_UNREVIEWED).
                force=True,
            ),
        )
        assert result.get("success") is True
        mock_update.assert_called_once()
        pushed = mock_update.call_args.args[2]
        assert pushed.sys_id == "TEST-wid-99"  # target's own sys_id, not dev's wid-1


class TestDerivedDiffPushCoverage:
    """Batch 3: downloadable single-script tables are diffable/pushable by path,
    derived from SOURCE_CONFIG (no hand-authored second list)."""

    def test_ui_action_folder_resolves_for_push(self, download_root):
        # A downloaded sys_ui_action (single 'script' field) must resolve to its
        # component identity — previously rejected as 'File-based push doesn't cover'.
        op_dir = download_root / "global" / "sys_ui_action" / "My UI Action"
        op_dir.mkdir(parents=True)
        (op_dir / "_metadata.json").write_text(
            json.dumps({"sys_id": "uia-1", "name": "My UI Action"}), encoding="utf-8"
        )
        (op_dir / "script.js").write_text("gs.addInfoMessage('x');", encoding="utf-8")
        resolved = _resolve_local_path(op_dir / "script.js")
        assert resolved.table == "sys_ui_action"
        assert resolved.sys_id == "uia-1"
        assert "script" in resolved.fields

    def test_derived_map_excludes_update_xml(self):
        from servicenow_mcp.tools.sync_tools import _folder_layout_field_map

        assert _folder_layout_field_map("sys_update_xml") is None

    def test_hand_authored_tables_take_precedence(self):
        from servicenow_mcp.tools.sync_tools import _folder_layout_field_map

        # sys_script is folder-based with a condition file — the hand map wins
        # over a naive derived {script.js: script}.
        m = _folder_layout_field_map("sys_script")
        assert m.get("condition.js") == "condition"

    def test_all_downloadable_source_tables_are_supported(self):
        # The push/diff surface must equal the downloadable-with-source set minus
        # the deliberate excludes — no silent gap.
        from servicenow_mcp.tools.source_tools import SOURCE_CONFIG
        from servicenow_mcp.tools.sync_tools import _DIFF_PUSH_EXCLUDE_TABLES, _all_supported_tables

        downloadable = {cfg["table"] for cfg in SOURCE_CONFIG.values() if cfg.get("source_fields")}
        expected = downloadable - _DIFF_PUSH_EXCLUDE_TABLES
        assert expected <= set(_all_supported_tables())

    def test_derived_filenames_are_canonical(self):
        # Every derived filename must match the canonical field_filename the
        # downloader writes, or push can't find the file on disk.
        from servicenow_mcp.tools.sync_tools import _derived_folder_field_maps
        from servicenow_mcp.utils.source_layout import field_filename

        for table, file_map in _derived_folder_field_maps().items():
            for filename, field in file_map.items():
                assert filename == field_filename(field), (table, filename, field)


# ---------------------------------------------------------------------------
# sp_header_footer ↔ sp_widget field parity (v1.19.1)
# ---------------------------------------------------------------------------
# Headers/footers share sp_widget's five code fields. The old template+css-only
# maps made server script/client_script/link invisible to download/diff/push,
# forcing raw by-sys_id field writes. Pin parity in all three gates.


def test_header_footer_sync_map_is_widget_parity() -> None:
    from servicenow_mcp.tools.sync_tools import TABLE_FILE_FIELD_MAP, WIDGET_FILE_FIELD_MAP

    assert TABLE_FILE_FIELD_MAP["sp_header_footer"] == WIDGET_FILE_FIELD_MAP


def test_header_footer_editable_fields_are_widget_parity() -> None:
    from servicenow_mcp.tools.portal_tools import PORTAL_COMPONENT_EDITABLE_FIELDS

    assert (
        PORTAL_COMPONENT_EDITABLE_FIELDS["sp_header_footer"]
        == PORTAL_COMPONENT_EDITABLE_FIELDS["sp_widget"]
    )


def test_every_pushable_folder_field_is_accepted_by_the_writer() -> None:
    # diff and the push folder map derive from SOURCE_CONFIG; the writer kept a
    # hand list. Live, a ticket page action diffed fine and then failed with
    # "Unsupported table", and a BR filter_condition edit could never be sent.
    from servicenow_mcp.tools.portal_tools import portal_component_editable_fields
    from servicenow_mcp.tools.sync_tools import _all_supported_tables, _folder_layout_field_map

    editable = portal_component_editable_fields()
    gaps = {}
    for table in sorted(_all_supported_tables()):
        fields = set((_folder_layout_field_map(table) or {}).values())
        missing = fields - editable.get(table, set())
        if missing:
            gaps[table] = sorted(missing)
    assert gaps == {}


def test_header_footer_download_fetches_all_code_fields() -> None:
    from servicenow_mcp.tools.source_tools import SOURCE_CONFIG

    assert set(SOURCE_CONFIG["sp_header_footer"]["source_fields"]) == {
        "template",
        "script",
        "client_script",
        "link",
        "css",
    }


class TestQualifiedFolderResolution:
    """Qualified types nest as <table>/<qualifier>/<name>/, so the pusher must read
    the table from _metadata.json instead of counting directories."""

    @staticmethod
    def _write_record(record_dir, table, sys_id, name, **extra):
        record_dir.mkdir(parents=True)
        (record_dir / "script.js").write_text("gs.info('x');", encoding="utf-8")
        (record_dir / "_metadata.json").write_text(
            json.dumps({"table": table, "sys_id": sys_id, "name": name, **extra}),
            encoding="utf-8",
        )

    def test_nested_record_dir_resolves_table_and_relative_name(self, tmp_path):
        rec = tmp_path / "x_app" / "sys_script" / "x_app_request" / "MyRule"
        self._write_record(rec, "sys_script", "br-1", "MyRule", collection="x_app_request")

        resolved = _resolve_local_path(rec)

        assert resolved.table == "sys_script"
        assert resolved.sys_id == "br-1"
        # name doubles as the _map.json / _sync_meta.json key -> POSIX relpath.
        assert resolved.name == "x_app_request/MyRule"
        assert resolved.remote_name == "MyRule"
        assert resolved.qualifier == ("collection", "x_app_request")
        assert set(resolved.fields) == {"script"}

    def test_nested_field_file_resolves_same_identity(self, tmp_path):
        rec = tmp_path / "x_app" / "sys_script" / "x_app_request" / "MyRule"
        self._write_record(rec, "sys_script", "br-1", "MyRule", collection="x_app_request")

        resolved = _resolve_local_path(rec / "script.js")

        assert (resolved.table, resolved.sys_id) == ("sys_script", "br-1")
        assert resolved.name == "x_app_request/MyRule"
        assert set(resolved.fields) == {"script"}

    def test_qualifier_that_shadows_a_real_table_does_not_hijack_the_push(self, tmp_path):
        # A business rule ON sys_script_include nests under a directory named for a
        # REAL source table. Parent-name resolution would push it as a script
        # include — wrong table, wrong record. Metadata must win.
        rec = tmp_path / "x_app" / "sys_script" / "sys_script_include" / "GuardRule"
        self._write_record(rec, "sys_script", "br-9", "GuardRule", collection="sys_script_include")

        for target in (rec, rec / "script.js"):
            resolved = _resolve_local_path(target)
            assert resolved.table == "sys_script", target
            assert resolved.sys_id == "br-9", target

    def test_shadowed_table_field_does_not_misroute_a_client_script(self, tmp_path):
        # client_script's qualifier field is literally named 'table' and holds the
        # table it RUNS ON, so _metadata.json['table'] is 'incident', not
        # 'sys_script_client'. Resolving on it would push the script as an
        # incident record. 'source_table' is the un-shadowable key.
        rec = tmp_path / "x_app" / "sys_script_client" / "incident" / "SetDefaultState"
        rec.mkdir(parents=True)
        (rec / "script.js").write_text("function onLoad() {}", encoding="utf-8")
        (rec / "_metadata.json").write_text(
            json.dumps(
                {
                    "source_type": "client_script",
                    "table": "incident",  # the shadowing summary field
                    "source_table": "sys_script_client",
                    "sys_id": "cs-1",
                    "name": "SetDefaultState",
                }
            ),
            encoding="utf-8",
        )

        for target in (rec, rec / "script.js"):
            resolved = _resolve_local_path(target)
            assert resolved.table == "sys_script_client", target
            assert resolved.sys_id == "cs-1", target
            assert resolved.name == "incident/SetDefaultState", target

    def test_legacy_flat_record_without_metadata_still_resolves(self, tmp_path):
        # Trees downloaded before nesting have no _metadata.json; the historical
        # parent-name heuristic must keep working for them.
        table_dir = tmp_path / "x_app" / "sys_script"
        rec = table_dir / "OldRule"
        rec.mkdir(parents=True)
        (rec / "script.js").write_text("gs.info('x');", encoding="utf-8")
        (table_dir / "_map.json").write_text(json.dumps({"OldRule": "br-2"}), encoding="utf-8")

        resolved = _resolve_local_path(rec)

        assert (resolved.table, resolved.sys_id, resolved.name) == (
            "sys_script",
            "br-2",
            "OldRule",
        )


class TestModCountDriftAuthority:
    """The LIVE sys_mod_count is the authority for "did the server move" — a local
    snapshot (baseline or otherwise) can go stale and must never override it. This
    pins the fix for 'baseline over-trust': bodies matching a possibly-stale local
    copy no longer buy a free 'no drift' pass when the server's own counter advanced.
    """

    def test_mod_count_moved_helper(self):
        from servicenow_mcp.tools.sync_tools import _mod_count_moved

        assert _mod_count_moved("5", "6") == (True, True)
        assert _mod_count_moved("6", "6") == (False, True)
        assert _mod_count_moved("7", "6") == (False, True)  # never backward
        assert _mod_count_moved("", "6") == (False, False)  # unknown → caller falls back
        assert _mod_count_moved("x", "6") == (False, False)

    @staticmethod
    def _resolved(tmp_path):
        from servicenow_mcp.tools.sync_tools import _ResolvedComponent

        f = tmp_path / "script.js"
        f.write_text("local body", encoding="utf-8")
        return _ResolvedComponent("sp_widget", "w1", "w", {"script": f}, tmp_path, "")

    def test_live_mod_count_advance_is_drift_even_when_body_matches(self, tmp_path):
        """No baseline on disk + body identical to local, but the server counter
        advanced → drifted. A stale local copy cannot mask the live movement."""
        from servicenow_mcp.tools.sync_tools import _assess_server_drift

        resolved = self._resolved(tmp_path)
        d = _assess_server_drift(
            resolved,
            {"script": "local body"},
            "2025-01-01 00:00:00",
            "2025-01-01 00:00:00",
            local_mod_count="4",
            remote_mod_count="5",
        )
        assert d["drifted"] is True
        assert d["mod_count_known"] and d["mod_count_moved"]

    def test_equal_mod_count_with_stamp_bump_is_benign(self, tmp_path):
        from servicenow_mcp.tools.sync_tools import _assess_server_drift

        resolved = self._resolved(tmp_path)
        d = _assess_server_drift(
            resolved,
            {"script": "local body"},
            "2025-01-01 00:00:00",
            "2025-01-09 00:00:00",  # stamp advanced …
            local_mod_count="5",
            remote_mod_count="5",  # … but the real counter did not
        )
        assert d["drifted"] is False
        assert d["timestamp_only"] is True

    def test_falls_back_to_timestamp_without_anchor(self, tmp_path):
        """Legacy tree (no mod_count anchor, no baseline) → timestamp fallback,
        never a silent pass."""
        from servicenow_mcp.tools.sync_tools import _assess_server_drift

        resolved = self._resolved(tmp_path)
        d = _assess_server_drift(
            resolved,
            {"script": "local body"},
            "2025-01-01 00:00:00",
            "2025-01-09 00:00:00",
        )
        assert d["drifted"] is True
        assert d["mod_count_known"] is False


class TestEditorHistoryLimits:
    """What a bounded, best-effort history read is allowed to CLAIM.

    This guard exists to remove a false safety claim ("last editor is me, so
    nobody else is at stake"). It must not manufacture a new one out of a read
    that was capped, unattributable, or never happened.
    """

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_unconfirmed_identity_names_nobody(self, mock_query, mock_config, mock_auth):
        """With an unresolved session every author trivially "is not me".

        Counting them as other editors reintroduces the false accusation the push
        gate hedges against everywhere else — a user whose SSO identity did not
        resolve would get CONFLICT_OTHER_USER over their own history rows.
        """
        mock_query.return_value = {
            "results": [
                {"sys_created_by": "admin", "sys_created_on": "2026-07-30 10:00:00"},
                {"sys_created_by": "bob", "sys_created_on": "2026-07-29 10:00:00"},
            ]
        }

        out = _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2026-07-01 00:00:00", "", False
        )

        assert out["attributable"] is False
        assert out["others"] == []  # never blame on an unconfirmed identity

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_a_full_page_that_never_reaches_the_anchor_is_incomplete(
        self, mock_query, mock_config, mock_auth
    ):
        """A coworker edit can hide behind a wall of your own later versions.

        Newest-first, capped: if the page fills without reaching back past your
        anchor, "no other editor" is not available to say.
        """
        mock_query.return_value = {
            "results": [
                {"sys_created_by": "me", "sys_created_on": f"2026-07-{30 - i:02d} 10:00:00"}
                for i in range(_EDITOR_HISTORY_LIMIT)
            ]
        }

        out = _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2020-01-01 00:00:00", "me", True
        )

        assert out["checked"] is True
        assert out["others"] == []
        assert out["complete"] is False  # ran out of page, not out of history

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_reaching_past_the_anchor_completes_the_range(self, mock_query, mock_config, mock_auth):
        mock_query.return_value = {
            "results": [
                {"sys_created_by": "me", "sys_created_on": "2026-07-30 10:00:00"},
                # At/older than the anchor: everything after it has been seen.
                {"sys_created_by": "bob", "sys_created_on": "2026-06-01 10:00:00"},
            ]
            + [
                {"sys_created_by": "x", "sys_created_on": "2026-05-01 10:00:00"}
                for _ in range(_EDITOR_HISTORY_LIMIT - 2)
            ]
        }

        out = _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2026-07-01 00:00:00", "me", True
        )

        assert out["complete"] is True
        assert out["versions"] == 1  # only the one version after the anchor counts
        assert out["others"] == []  # bob's edit predates your copy — not a conflict

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_the_version_your_copy_came_from_is_not_an_edit_since(
        self, mock_query, mock_config, mock_auth
    ):
        """The version row is written a beat after the record save.

        Measured live: record sys_updated_on 01:38:49, its version row 01:38:50.
        Cut strictly, the author of the version you DOWNLOADED was named as having
        changed the record since — CONFLICT_OTHER_USER on a record only you had
        touched, and a force log blaming them for your own save.
        """
        mock_query.return_value = {
            "results": [
                {"sys_created_by": "alice", "sys_created_on": "2026-10-14 02:01:03"},
                {"sys_created_by": "bob", "sys_created_on": "2026-09-30 01:38:50"},
                {"sys_created_by": "carol", "sys_created_on": "2026-09-22 06:10:33"},
            ]
        }

        out = _editors_since(
            mock_config,
            mock_auth,
            "sp_widget",
            "wid-1",
            "2026-09-30 01:38:49",
            "alice",
            True,
            since_by="bob",
        )

        assert out["others"] == []
        assert out["versions"] == 1  # only alice's own later save
        assert out["complete"] is True

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_a_later_real_edit_by_the_anchor_editor_still_counts(
        self, mock_query, mock_config, mock_auth
    ):
        """Only the OLDEST in-range row can be the anchor's own version."""
        mock_query.return_value = {
            "results": [
                {"sys_created_by": "bob", "sys_created_on": "2026-09-30 01:38:53"},
                {"sys_created_by": "bob", "sys_created_on": "2026-09-30 01:38:50"},
            ]
        }

        out = _editors_since(
            mock_config,
            mock_auth,
            "sp_widget",
            "wid-1",
            "2026-09-30 01:38:49",
            "alice",
            True,
            since_by="bob",
        )

        assert out["others"] == ["bob"]
        assert out["versions"] == 1

    @pytest.mark.parametrize(
        "since_by, created_on",
        [
            ("", "2026-09-30 01:38:50"),  # no recorded anchor editor: cannot tell
            ("carol", "2026-09-30 01:38:50"),  # someone else's row in the window
            ("bob", "2026-09-30 01:40:00"),  # same editor, far past any write skew
            ("bob", "not a date"),
        ],
    )
    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_anything_short_of_the_anchor_version_still_counts(
        self, mock_query, since_by, created_on, mock_config, mock_auth
    ):
        mock_query.return_value = {
            "results": [{"sys_created_by": "bob", "sys_created_on": created_on}]
        }

        out = _editors_since(
            mock_config,
            mock_auth,
            "sp_widget",
            "wid-1",
            "2026-09-30 01:38:49",
            "alice",
            True,
            since_by=since_by,
        )

        assert out["others"] == ["bob"]

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_the_range_is_cut_locally_not_by_an_encoded_date_query(
        self, mock_query, mock_config, mock_auth
    ):
        """Pin the query. A wrong/unsupported date form fails by returning NOTHING,
        which would read as "no other editor" — a broken query becoming a safety
        claim. So the query carries no date filter at all and the cut is local."""
        mock_query.return_value = {"results": []}

        _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2026-07-01 00:00:00", "me", True
        )

        params = mock_query.call_args.args[2]
        assert params.query == "name=sp_widget_wid-1"
        assert "javascript:" not in params.query
        assert "sys_created_on" in params.fields
        assert params.orderby == "-sys_created_on"

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_a_failed_read_is_not_a_clearance(self, mock_query, mock_config, mock_auth):
        mock_query.side_effect = RuntimeError("ACL")

        out = _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2026-07-01 00:00:00", "me", True
        )

        assert out["checked"] is False
        assert out["complete"] is False
        assert out["others"] == []

    @patch("servicenow_mcp.tools.sync_tools._record_update_set_hold", return_value=(None, True))
    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_inconclusive_history_never_prints_a_clean_fast_forward(
        self, mock_fetch, mock_editors, _hold, mock_config, mock_auth, download_root
    ):
        mock_editors.return_value = {
            "checked": True,
            "complete": False,  # capped read
            "attributable": True,
            "others": [],
            "versions": _EDITOR_HISTORY_LIMIT,
        }
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "clean fast-forward" not in result["message"]
        assert "inconclusive" in result["message"]
        assert str(_EDITOR_HISTORY_LIMIT) in result["message"]  # says WHICH limit
        assert result["editor_history"]["covers_full_range"] is False


class TestGuardsReadTheShapeSnQueryActuallyReturns:
    """The guards must survive the wire shape ``sn_query`` really produces.

    ``sn_query`` re-encodes results as ``{columns, data}`` from three rows up and
    leaves them a list of dicts below it, so the payload shape depends on the row
    COUNT. Every fixture in this file hand-wrote the list form with one or two
    rows, which no amount of green could distinguish from correct: iterating the
    columnar dict yields its two KEYS as strings, and ``row.get(...)`` raises.
    Live, that took down the conflict attribution on any record with a second
    version and the update-set hold in any scope with three open sets.

    So these fixtures are built by ``to_columnar`` — the encoder ``sn_query``
    itself calls — instead of by hand. A fixture written independently of the
    producer is exactly what let the shapes drift apart.
    """

    @staticmethod
    def _as_sn_query_would(rows):
        """Encode rows the way sn_query does, thresholding on the same constant."""
        if len(rows) >= _COLUMNAR_MIN_ROWS:
            return {"format": "columnar", "results": to_columnar(rows)}
        return {"results": rows}

    def test_round_trip_through_the_real_encoder(self):
        rows = [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}, {"a": "5", "b": "6"}]
        assert self._as_sn_query_would(rows)["format"] == "columnar"
        assert rows_of(self._as_sn_query_would(rows)) == rows

    def test_a_ragged_row_reads_as_empty_not_as_a_crash(self):
        rows = [{"a": "1", "b": "2"}, {"a": "3"}, {"a": "5", "b": "6"}]
        assert rows_of(self._as_sn_query_would(rows)) == [
            {"a": "1", "b": "2"},
            {"a": "3", "b": None},
            {"a": "5", "b": "6"},
        ]

    def test_non_dict_and_empty_payloads_yield_no_rows(self):
        for payload in (None, [], "results", {}, {"results": None}):
            assert rows_of(payload) == []

    @pytest.mark.parametrize("n_versions", [1, 2, _COLUMNAR_MIN_ROWS, 7])
    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_editors_since_survives_every_row_count(
        self, mock_query, n_versions, mock_config, mock_auth
    ):
        """The crossing of the threshold must not change the answer."""
        rows = [
            {"sys_created_by": "bob", "sys_created_on": f"2026-07-{30 - i:02d} 10:00:00"}
            for i in range(n_versions)
        ]
        mock_query.return_value = self._as_sn_query_would(rows)

        out = _editors_since(
            mock_config, mock_auth, "sp_widget", "wid-1", "2026-07-01 00:00:00", "alice", True
        )

        assert out["checked"] is True
        assert out["others"] == ["bob"]
        assert out["versions"] == n_versions

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_update_set_hold_survives_three_open_sets(self, mock_query, mock_config, mock_auth):
        """Three in-progress sets in a scope is ordinary, and it was the trigger."""
        rows = [
            {
                "name": f"set-{i}",
                "sys_created_by": f"dev{i}",
                "sys_updated_by": f"dev{i}",
                "sys_updated_on": "2026-08-01 10:00:00",
            }
            for i in range(_COLUMNAR_MIN_ROWS)
        ]
        mock_query.return_value = self._as_sn_query_would(rows)

        out = _active_update_sets(mock_config, mock_auth, "scope-sys-id")

        assert [s["name"] for s in out] == ["set-0", "set-1", "set-2"]
        assert out[0]["created_by"] == "dev0"


class TestSidecarIsVerifiedNotAssumed:
    """Every surface that points at a '.remote' sidecar holds the live body, so
    the sidecar it points at is made current first — the claim and the file agree."""

    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_refreshes_a_stale_sidecar_from_the_live_body(
        self, mock_fetch, mock_editors, mock_config, mock_auth, download_root
    ):
        mock_editors.return_value = dict(_NO_EDITOR_HISTORY)
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        script = widget_dir / "script.js"
        table_dir = widget_dir.parent
        meta = _read_sync_meta(table_dir)
        meta["my-widget"]["field_shas"] = {"script": field_sha("var x = 1;")}
        _write_sync_meta(table_dir, meta)
        script.write_text("var x = 2; // mine", encoding="utf-8")
        # A sidecar left behind by an older download — the server has moved since.
        mirror = mirror_path_for(script)
        mirror.write_text("var x = 50; // YESTERDAY", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99; // what the server has NOW",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(script))
        )

        # The file you are told to merge from is the server's CURRENT body...
        assert mirror.read_text(encoding="utf-8") == "var x = 99; // what the server has NOW"
        # ...and your own work was not touched on the way.
        assert script.read_text(encoding="utf-8") == "var x = 2; // mine"
        assert "diverged_both_changed" in result["three_way"]

    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_does_not_invent_a_sidecar_that_was_not_there(
        self, mock_fetch, mock_editors, mock_config, mock_auth, download_root
    ):
        mock_editors.return_value = dict(_NO_EDITOR_HISTORY)
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        script = widget_dir / "script.js"
        script.write_text("var x = 2;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        diff_local_component(mock_config, mock_auth, DiffLocalComponentParams(path=str(script)))

        assert not mirror_path_for(script).exists()


class TestATruncatedBodyNeverOverwritesAMirror:
    """The bulk/Batch read clips large field bodies. Refreshing a sidecar from one
    would replace a merely STALE server copy with a CORRUPT one — you would then
    merge from a clipped body. Only an untruncated read may write the mirror."""

    def test_verdict_scan_reads_the_sidecar_but_never_rewrites_it(self, tmp_path):
        f = tmp_path / "script.js"
        f.write_text("my local edit", encoding="utf-8")
        mirror = mirror_path_for(f)
        mirror.write_text("the full server body, all 80kb of it", encoding="utf-8")

        # remote_is_complete defaults False — the bulk-scan caller's shape.
        _rows, _states, sidecars = _component_field_verdicts(
            {"script": f},
            {"script": "the full server body, all 8"},  # clipped by the bulk read
            {"script": field_sha("something else")},
        )

        assert sidecars == [mirror.name]  # still reported as unresolved
        assert mirror.read_text(encoding="utf-8") == "the full server body, all 80kb of it"

    def test_an_untruncated_read_may_refresh_it(self, tmp_path):
        f = tmp_path / "script.js"
        f.write_text("my local edit", encoding="utf-8")
        mirror = mirror_path_for(f)
        mirror.write_text("yesterday's server body", encoding="utf-8")

        _component_field_verdicts(
            {"script": f},
            {"script": "today's server body"},
            {"script": field_sha("something else")},
            remote_is_complete=True,
        )

        assert mirror.read_text(encoding="utf-8") == "today's server body"


class TestADeniedReadIsNotAClearance:
    """ "We could not find out" and "there is nothing" must never render alike.

    _record_update_set_hold returned a bare None for six reasons — three of them
    "the read did not come back" (no ACL on sys_update_xml, a failed query, a row
    with an unreadable set name) — and the caller printed all six as "no one is
    holding this record now", immediately before offering a forced overwrite as a
    clean fast-forward.
    """

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_a_failed_hold_query_is_undetermined_not_unheld(
        self, mock_query, mock_config, mock_auth
    ):
        mock_query.side_effect = RuntimeError("ACL: sys_update_xml")

        hold, determined = _record_update_set_hold(
            mock_config, mock_auth, "sp_widget", "wid-1", "me"
        )

        assert hold is None
        assert determined is False

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    def test_no_capture_at_all_is_determined(self, mock_query, mock_config, mock_auth):
        mock_query.return_value = {"results": []}

        hold, determined = _record_update_set_hold(
            mock_config, mock_auth, "sp_widget", "wid-1", "me"
        )

        assert hold is None
        assert determined is True  # asked, and the answer really is "nobody"

    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._record_update_set_hold")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_an_undetermined_hold_never_reads_as_a_clean_fast_forward(
        self, mock_fetch, mock_hold, mock_editors, mock_config, mock_auth, download_root
    ):
        mock_hold.return_value = (None, False)  # the read did not come back
        mock_editors.return_value = {
            "checked": True,
            "complete": True,
            "attributable": True,
            "others": [],
            "versions": 2,
        }
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        msg = result["message"]
        assert "no one is holding" not in msg
        assert "clean fast-forward" not in msg
        assert "could not determine" in msg


class TestBareForceIsStillTheApproval:
    """Explicit decision: `force=true` alone REMAINS an approval, not a re-gate.

    The history guard makes the REJECTION accurate and the audit log truthful; it
    is deliberately not a second wall in front of force. Force is how a human says
    "yes, overwrite that" — turning it into a block would just push people to a
    cruder tool. What it must never do is overwrite someone quietly, or record the
    overwrite against the wrong person.
    """

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._editors_since")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_bare_force_pushes_but_logs_the_editor_the_history_names(
        self,
        mock_fetch,
        mock_editors,
        mock_update,
        _meta,
        mock_config,
        mock_auth,
        download_root,
        caplog,
    ):
        mock_editors.return_value = {
            "checked": True,
            "complete": True,
            "attributable": True,
            "others": ["bob"],
            "versions": 2,
        }
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 999;",
                "sys_updated_on": "2026-07-30 12:00:00",
                # The last stamp is MINE — logging this name would record the
                # overwrite against the wrong person.
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": "global",
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2026-07-30 13:00:00",
                "sys_updated_by": "admin",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        with caplog.at_level(logging.WARNING, logger="servicenow_mcp.tools.sync_tools"):
            result = update_remote_from_local(
                mock_config,
                mock_auth,
                PushLocalComponentParams(path=str(widget_dir / "script.js"), force=True),
            )

        assert "error" not in result
        mock_update.assert_called_once()  # force remains an approval
        assert any("bob" in r.getMessage() for r in caplog.records)


class TestContentFirstDriftGate:
    """The gate answers "did the SERVER BODY move since my baseline?" by hashing
    content against the pristine _baseline/ snapshot — NOT by comparing
    sys_updated_on.

    The bug this pins: a stamp also bumps for your own push, a re-save, or an edit
    to an unrelated field on the record. Gating on the stamp turned the ordinary
    edit -> push -> edit-again loop (same file, same session) into a fake
    "someone changed this on the server, pushing is risky" every single time. The
    timestamp survives only as the fallback for legacy trees with no baseline —
    never as a silent pass.
    """

    @staticmethod
    def _seed_baseline(widget_dir, **field_bodies):
        """Record what the server had at the last sync as the per-field content-sha
        anchor in _sync_meta, and write the matching working file (a fresh download
        of that server body). Replaces the old frozen _baseline/ snapshot."""
        from servicenow_mcp.utils.sync_anchor import field_sha

        table_dir = widget_dir.parent
        name = widget_dir.name
        meta = _read_sync_meta(table_dir)
        entry = dict(meta.get(name, {"sys_id": "wid-1", "sys_updated_on": "2025-01-10 10:00:00"}))
        shas = dict(entry.get("field_shas", {}))
        widget_dir.mkdir(parents=True, exist_ok=True)
        for filename, body in field_bodies.items():
            (widget_dir / filename).write_text(body, encoding="utf-8")
            shas[filename.rsplit(".", 1)[0]] = field_sha(body)
        entry["field_shas"] = shas
        meta[name] = entry
        _write_sync_meta(table_dir, meta)

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_timestamp_bump_with_identical_body_is_not_a_conflict(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        # The server body still equals my baseline; only the stamp advanced (my own
        # earlier push). Local carries my new edit and must push through cleanly.
        self._seed_baseline(widget_dir, **{"script.js": "var x = 1;"})
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 1;",
                "sys_updated_on": "2025-01-15 12:00:00",  # newer than _sync_meta
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": "global",
            },
            # Post-write landing verification re-read: the body I pushed is there.
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2025-01-15 13:00:00",
                "sys_updated_by": "admin",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "error" not in result
        assert result["risk_level"] == "none"
        mock_update.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_real_body_change_still_blocks_even_when_stamp_looks_old(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._seed_baseline(widget_dir, **{"script.js": "var x = 1;"})
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        # Stamp is NOT newer than the download watermark, but the body diverged
        # from the baseline: the server really moved. Content wins over the clock.
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999; // someone else",
            "sys_updated_on": "2025-01-10 10:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["error"] in ("CONFLICT", "CONFLICT_OTHER_USER")
        assert result["server_changed_fields"] == ["script"]
        assert result["drift_verified_by"] == "content"

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_legacy_tree_without_baseline_falls_back_to_timestamp(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        # No _baseline/ (downloaded before baselines existed) → we cannot verify
        # content, so the stamp must still block. Never a silent pass.
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 99;",
            "sys_updated_on": "2025-01-15 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["error"] in ("CONFLICT", "CONFLICT_OTHER_USER")
        assert result["drift_verified_by"] == "timestamp"

    @staticmethod
    def _drop_anchor(widget_dir):
        """The state a mixed-outcome / legacy download leaves: files, no anchor."""
        table_dir = widget_dir.parent
        meta = _read_sync_meta(table_dir)
        meta.pop(widget_dir.name, None)
        _write_sync_meta(table_dir, meta)

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_unanchored_local_copy_cannot_silently_overwrite_the_server(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        """No anchor is not "no drift" — it is "no evidence", and it must block.

        With no _sync_meta entry every signal reads empty: no mod_count, no sha,
        and timestamp_moved is False because there is no local stamp to be older
        than. The gate scored that as "nothing moved" and pushed an ancient local
        body over another developer's current work at risk_level 'none'.
        """
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._drop_anchor(widget_dir)
        widget_dir.mkdir(parents=True, exist_ok=True)
        (widget_dir / "script.js").write_text("var x = 1; // ANCIENT", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999; // bob's current work",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "42",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["error"] == "CONFLICT_NO_ANCHOR"
        mock_update.assert_not_called()
        # A re-download cannot anchor a copy that differs (reconcile keeps it
        # unanchored), so the answer is a decision, not a detour: the server's
        # current body is written next to the copy and each choice is a call.
        mirror = widget_dir / "script.remote.js"
        assert mirror.read_text(encoding="utf-8") == "var x = 999; // bob's current work"
        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 1; // ANCIENT"
        decision = result["decision_required"]
        assert decision["sidecars"] == ["script.remote.js"]
        assert "force=true" in decision["options"]["keep_mine"]
        assert (
            "confirm_overwrite_updated_on='2026-07-30 12:00:00'" in decision["options"]["keep_mine"]
        )
        assert "on_local_edits='stash'" in decision["options"]["take_server"]
        assert "download_portal_sources" not in result["message"]
        # Re-download is the loop; the message must not send the caller there.
        assert "re-download" not in result["message"].lower()
        # No anchor means no download time: the risk must not order the server's
        # last edit relative to a download that was never recorded.
        assert "after your download" not in result["risk"].get("message", "")

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_take_server_option_ends_the_no_anchor_loop(
        self, mock_fetch, mock_update, mock_sn_query, mock_config, mock_auth, download_root
    ):
        """The take_server call the decision names must actually anchor the copy;
        the detour it replaced (re-download) left it unanchored, so the next push
        refused again — forever."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._drop_anchor(widget_dir)
        (widget_dir / "script.js").write_text("var x = 1; // ANCIENT", encoding="utf-8")
        live = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999; // current",
            "template": "<div>hello</div>",
            "client_script": "function go(){}",
            "css": ".a{}",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "42",
        }
        mock_fetch.return_value = live
        path = str(widget_dir / "script.js")

        first = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=path)
        )
        assert first["error"] == "CONFLICT_NO_ANCHOR"

        diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=path, refresh=True, on_local_edits="stash"),
        )
        assert (widget_dir / "script.js").read_text(encoding="utf-8") == live["script"]
        assert not (widget_dir / "script.remote.js").exists()
        assert _read_sync_meta(widget_dir.parent)["my-widget"]["field_shas"]["script"]

        again = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=path)
        )
        assert again.get("error") != "CONFLICT_NO_ANCHOR", again
        mock_update.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_record_missing_from_local_map_is_looked_up_by_name(
        self, mock_fetch, mock_update, mock_by_name, mock_config, mock_auth, download_root
    ):
        """No local file names the sys_id: ask the server by name instead of
        stopping at 'not found in _map.json'. Unanchored, so it still asks."""
        table_dir = download_root / "global" / "sp_widget"
        widget_dir = table_dir / "my-widget"
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        self._drop_anchor(widget_dir)
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_by_name.return_value = [
            {"sys_id": "wid-1", "name": "my-widget", "sys_scope.scope": "global"}
        ]
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "3",
        }

        result = update_remote_from_local(
            mock_config, mock_auth, PushLocalComponentParams(path=str(widget_dir / "script.js"))
        )

        assert result["error"] == "CONFLICT_NO_ANCHOR"
        assert result["resolved_by_name"] is True
        assert result["component"]["sys_id"] == "wid-1"
        mock_update.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_by_name_lookup_with_no_match_says_so(
        self, mock_by_name, mock_config, mock_auth, download_root
    ):
        table_dir = download_root / "global" / "sp_widget"
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        mock_by_name.return_value = []

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(table_dir / "my-widget" / "script.js")),
        )

        assert result["error"] == "TARGET_NOT_FOUND"
        assert result["message"].startswith("Not in the local map")

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_of_a_folder_missing_from_the_map_looks_it_up_by_name(
        self, mock_fetch, mock_by_name, mock_config, mock_auth, download_root
    ):
        """Measured: a hand-made folder stopped the diff at 'not found in
        _map.json' with no next step. Now the diff runs, and says unanchored."""
        table_dir = download_root / "global" / "sp_widget"
        widget_dir = table_dir / "my-widget"
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        self._drop_anchor(widget_dir)
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_by_name.return_value = [
            {"sys_id": "wid-1", "name": "my-widget", "sys_scope.scope": "global"}
        ]
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "3",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "error" not in result, result
        assert result["component"]["sys_id"] == "wid-1"
        assert "No sync anchor" in (result["conflict_warning"] or "")
        assert mock_fetch.call_args[0][3] == "wid-1"

    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_diff_by_name_lookup_with_no_match_says_so(
        self, mock_by_name, mock_config, mock_auth, download_root
    ):
        table_dir = download_root / "global" / "sp_widget"
        (table_dir / "_map.json").write_text("{}", encoding="utf-8")
        self._drop_anchor(table_dir / "my-widget")
        mock_by_name.return_value = []

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(table_dir / "my-widget" / "script.js")),
        )

        assert result["error"] == "TARGET_NOT_FOUND"
        assert result["message"].startswith("Not in the local map")

    @staticmethod
    def _rename_to_unsafe_name(download_root):
        """A record whose name is not folder-safe: map/meta keyed 'my widget',
        files in folder 'my_widget' — what download writes for such a record."""
        table_dir = download_root / "global" / "sp_widget"
        (table_dir / "my-widget").rename(table_dir / "my_widget")
        (table_dir / "_map.json").write_text(json.dumps({"my widget": "wid-1"}), encoding="utf-8")
        meta = _read_sync_meta(table_dir)
        meta["my widget"] = meta.pop("my-widget")
        _write_sync_meta(table_dir, meta)
        return table_dir / "my_widget"

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_an_anchor_keyed_by_the_records_name_is_found_from_its_folder(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        widget_dir = self._rename_to_unsafe_name(download_root)
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my widget",
            "script": "var x = 1;",
            "sys_updated_on": "2025-01-10 10:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }
        mock_update.return_value = {"success": True}

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result.get("error") != "CONFLICT_NO_ANCHOR", result
        mock_update.assert_called_once()
        meta = _read_sync_meta(widget_dir.parent)
        # One entry for the record, under the key download uses — no folder-keyed twin.
        assert [k for k, v in meta.items() if v.get("sys_id") == "wid-1"] == ["my widget"]

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_finds_the_name_keyed_anchor_too(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        widget_dir = self._rename_to_unsafe_name(download_root)
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my widget",
            "script": "var x = 1;",
            "sys_updated_on": "2025-01-10 10:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
            "sys_scope": "global",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "no sync anchor" not in str(result.get("conflict_warning") or "").lower()

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_says_no_anchor_rather_than_blaming_the_server(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        """ "No evidence" must not be reported as "the server changed"."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._drop_anchor(widget_dir)
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 999;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "42",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "no sync anchor" in result["conflict_warning"].lower()
        assert "download_portal_sources(scope=" in result["conflict_warning"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_unanchored_copy_identical_to_the_server_is_not_blocked(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        """Nothing to overwrite => no decision to gate. The block must not be noise."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._drop_anchor(widget_dir)
        widget_dir.mkdir(parents=True, exist_ok=True)
        (widget_dir / "script.js").write_text("var x = 1;", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "sys_updated_on": "2026-07-30 12:00:00",
            "sys_updated_by": "bob",
            "sys_created_by": "admin",
            "sys_scope": "global",
            "sys_mod_count": "42",
        }

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert "error" not in result
        mock_update.assert_not_called()  # no changes to push

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_unanchored_push_goes_through_on_the_deliberate_second_approval(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        """A gate, not a wall: force + confirm still lets a human say "yes, overwrite"."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._drop_anchor(widget_dir)
        widget_dir.mkdir(parents=True, exist_ok=True)
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 999;",
                "sys_updated_on": "2026-07-30 12:00:00",
                "sys_updated_by": "bob",
                "sys_created_by": "admin",
                "sys_scope": "global",
                "sys_mod_count": "42",
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2026-07-30 13:00:00",
                "sys_updated_by": "admin",
                "sys_mod_count": "43",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        result = update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(
                path=str(widget_dir / "script.js"),
                force=True,
                confirm_overwrite_updated_on="2026-07-30 12:00:00",
            ),
        )

        assert "error" not in result
        mock_update.assert_called_once()

    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_diff_reports_stale_watermark_instead_of_phantom_conflict(
        self, mock_fetch, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._seed_baseline(widget_dir, **{"script.js": "var x = 1;"})
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 1;",
            "sys_updated_on": "2025-01-15 12:00:00",
            "sys_updated_by": "admin",
            "sys_created_by": "admin",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["conflict_warning"] is None
        assert "no server-side source change" in result["stale_watermark"]

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_push_records_editor_so_next_diff_has_a_real_baseline_owner(
        self, mock_fetch, mock_update, mock_write_meta, mock_config, mock_auth, download_root
    ):
        # Dropping sys_updated_by here is what made a settled push re-litigate
        # itself: the next diff compared the current editor (me) against a
        # baseline owner still holding the ORIGINAL author's name.
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "name": "my-widget",
                "script": "var x = 1;",
                "sys_updated_on": "2025-01-10 10:00:00",
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": "global",
            },
            # Landing verification re-read: the pushed body persisted, and the
            # editor rides along on the SAME fetch (no extra call) to become the
            # baseline owner.
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2025-01-16 09:00:00",
                "sys_updated_by": "admin",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        written = mock_write_meta.call_args[0][1]
        assert written["my-widget"]["sys_updated_by"] == "admin"
        assert written["my-widget"]["sys_updated_on"] == "2025-01-16 09:00:00"


# ---------------------------------------------------------------------------
# refresh=True — per-component fast-forward (Feature 2)
# ---------------------------------------------------------------------------
class TestDiffRefreshFastForward:
    """diff_local_component(refresh=True) is the WRITE side of diff: it advances a
    provably-clean working copy to the live server body while never clobbering an
    unpushed edit. The safety comes from reconcile_field, so what is pinned here is
    the wiring — per-FIELD granularity, the two-step anchor advance, and the fact
    that the diff reported back describes the state AFTER the fast-forward.
    """

    @staticmethod
    def _anchor(widget_dir, **field_bodies):
        """Anchor the component at *field_bodies* (a clean download of that body)."""
        from servicenow_mcp.utils.sync_anchor import field_sha

        table_dir = widget_dir.parent
        meta = _read_sync_meta(table_dir)
        entry = dict(meta.get(widget_dir.name, {"sys_id": "wid-1"}))
        entry.update({"sys_updated_on": "2025-01-10 10:00:00", "sys_mod_count": "5"})
        shas = dict(entry.get("field_shas", {}))
        for filename, body in field_bodies.items():
            (widget_dir / filename).write_text(body, encoding="utf-8")
            shas[filename.rsplit(".", 1)[0]] = field_sha(body)
        entry["field_shas"] = shas
        meta[widget_dir.name] = entry
        _write_sync_meta(table_dir, meta)

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_clean_local_fast_forwards_and_advances_the_anchor(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._anchor(widget_dir, **{"script.js": "var x = 1;"})
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "script": "var x = 99; // theirs",
            "sys_updated_on": "2025-01-20 08:00:00",
            "sys_updated_by": "bob",
            "sys_mod_count": "9",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js"), refresh=True),
        )

        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 99; // theirs"
        assert result["refresh"]["refreshed"] == ["script"]
        assert result["refresh"]["sync_meta_updated"] is True
        # The reported diff describes what is LEFT after the fast-forward, not the
        # state we just replaced.
        assert result["diffs"][0]["status"] == "unchanged"
        assert result["conflict_warning"] is None
        entry = _read_sync_meta(widget_dir.parent)["my-widget"]
        assert entry["sys_mod_count"] == "9"
        assert entry["sys_updated_by"] == "bob"

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_unpushed_local_edit_is_never_overwritten(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._anchor(widget_dir, **{"script.js": "var x = 1;"})
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "script": "var x = 1;",  # server never moved
            "sys_updated_on": "2025-01-10 10:00:00",
            "sys_updated_by": "admin",
            "sys_mod_count": "5",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js"), refresh=True),
        )

        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 2; // mine"
        assert result["refresh"]["kept_local_edits"] == ["script"]
        assert result["diffs"][0]["status"] == "modified"
        assert result["three_way"]["your_local_edits"] == ["script"]

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_held_edit_asks_and_clean_answer_takes_the_server(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        """A held edit comes back as a question with ready calls; answering
        'clean' takes the server body and the record is in sync again — no
        folder deletion needed to get out of the edited state."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._anchor(widget_dir, **{"script.js": "var x = 1;"})
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "script": "var x = 99; // theirs",
            "sys_updated_on": "2025-01-20 08:00:00",
            "sys_updated_by": "bob",
            "sys_mod_count": "9",
        }
        path = str(widget_dir / "script.js")

        asked = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=path, refresh=True)
        )
        decision = asked["refresh"]["local_edits_decision"]
        assert decision["files"] == [path]
        assert "on_local_edits='clean'" in decision["options"]["clean"]

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=path, refresh=True, on_local_edits="clean"),
        )
        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 99; // theirs"
        assert not (widget_dir / "script.remote.js").exists()
        assert result["refresh"]["took_server_dropped_edits"] == ["script"]
        assert "local_edits_decision" not in result["refresh"]
        assert _read_sync_meta(widget_dir.parent)["my-widget"]["sys_mod_count"] == "9"

    def test_on_local_edits_needs_refresh(self, mock_config, mock_auth, download_root):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js"), on_local_edits="stash"),
        )
        assert "refresh=True" in result["error"]

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_true_conflict_mirrors_the_server_and_holds_the_watermark(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        """Both sides moved: keep my file, write the server's CURRENT body beside it,
        and do NOT advance sys_mod_count — advancing it would tell the next drift
        gate 'the server never moved' and bury the conflict."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._anchor(widget_dir, **{"script.js": "var x = 1;"})
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "script": "var x = 99; // theirs",
            "sys_updated_on": "2025-01-20 08:00:00",
            "sys_updated_by": "bob",
            "sys_mod_count": "9",
        }

        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(path=str(widget_dir / "script.js"), refresh=True),
        )

        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 2; // mine"
        mirror = widget_dir / "script.remote.js"
        assert mirror.read_text(encoding="utf-8").strip() == "var x = 99; // theirs"
        assert result["refresh"]["conflicts_mirrored"] == ["script"]
        assert _read_sync_meta(widget_dir.parent)["my-widget"]["sys_mod_count"] == "5"
        assert result["three_way"]["diverged_both_changed"] == ["script"]
        assert "*.remote.*" in result["rebase_guidance"]

    @patch("servicenow_mcp.tools.sync_tools.sn_query")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_mixed_fields_refresh_per_field_without_advancing_the_watermark(
        self, mock_fetch, mock_sn_query, mock_config, mock_auth, download_root
    ):
        """The reason this is per-component rather than a bulk re-download: one
        edited file and one clean file in the SAME component take different paths.
        The clean field's new sha is still recorded — omitting it would make the
        next diff report the SERVER's content as 'your local edit'."""
        from servicenow_mcp.utils.sync_anchor import field_sha

        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        self._anchor(widget_dir, **{"script.js": "var x = 1;", "css.scss": ".a{}"})
        (widget_dir / "script.js").write_text("var x = 2; // mine", encoding="utf-8")
        mock_fetch.return_value = {
            "sys_id": "wid-1",
            "script": "var x = 1;",
            "css": ".a{color:red}",  # server moved this one only
            "sys_updated_on": "2025-01-20 08:00:00",
            "sys_updated_by": "bob",
            "sys_mod_count": "9",
        }

        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(widget_dir), refresh=True)
        )

        assert (widget_dir / "css.scss").read_text(encoding="utf-8") == ".a{color:red}"
        assert (widget_dir / "script.js").read_text(encoding="utf-8") == "var x = 2; // mine"
        assert result["refresh"]["refreshed"] == ["css"]
        assert result["refresh"]["kept_local_edits"] == ["script"]
        entry = _read_sync_meta(widget_dir.parent)["my-widget"]
        assert entry["field_shas"]["css"] == field_sha(".a{color:red}")
        assert entry["sys_mod_count"] == "5"  # a field still diverges → held back

    def test_refresh_rejected_with_compare_to(self, mock_config, mock_auth, download_root):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        result = diff_local_component(
            mock_config,
            mock_auth,
            DiffLocalComponentParams(
                path=str(widget_dir), compare_to=str(download_root), refresh=True
            ),
        )
        assert "compare_to" in result["error"]

    def test_refresh_rejected_on_a_download_root(self, mock_config, mock_auth, download_root):
        """A root has no single component to fast-forward — point at download_*
        instead of half-doing it."""
        result = diff_local_component(
            mock_config, mock_auth, DiffLocalComponentParams(path=str(download_root), refresh=True)
        )
        assert "download_app_sources" in result["error"]


# ---------------------------------------------------------------------------
# rebase_guidance (Feature 3)
# ---------------------------------------------------------------------------
class TestRebaseGuidance:
    def test_silent_unless_a_field_actually_diverged(self):
        from servicenow_mcp.tools.sync_tools import _rebase_guidance

        assert _rebase_guidance({}) is None
        assert _rebase_guidance({"your_local_edits": ["script"]}) is None
        assert _rebase_guidance({"server_changed_local_untouched": ["script"]}) is None

    def test_points_at_the_sidecar_when_one_is_on_disk(self):
        from servicenow_mcp.tools.sync_tools import _rebase_guidance

        out = _rebase_guidance(
            {
                "diverged_both_changed": ["script"],
                "conflict_sidecars_on_disk": ["script.remote.js"],
            }
        )
        assert "script.remote.js" not in out  # names the pattern, not the listing
        assert "*.remote.*" in out
        assert "never edit or push the sidecar" in out

    def test_tells_you_how_to_materialize_the_sidecar_when_absent(self):
        """'Merge the .remote file' is a dead end when no .remote file exists."""
        from servicenow_mcp.tools.sync_tools import _rebase_guidance

        out = _rebase_guidance({"diverged_both_changed": ["script"]})
        assert "refresh=True" in out


# ---------------------------------------------------------------------------
# Update-set capture warning on push (Feature 1)
# ---------------------------------------------------------------------------
class TestPushUpdateSetWarning:
    """Where is this push captured, and is it where the record was last worked?
    The push flow surfaces two things and fixes neither by writing a set — an
    unrequested create/switch is its own accident: (1) 'Default' → won't ship,
    (2) the session set switched since this record's last capture → confirm intent.
    """

    @pytest.fixture(autouse=True)
    def _session_already_in_the_records_app(self):
        # These tests are about the warning; the app switch and its own G11 are
        # covered in TestPushIntoAnotherAppsSet.
        with patch("servicenow_mcp.tools.sync_tools._session_app_id", return_value="global"):
            yield

    @staticmethod
    def _browser_config():
        return ServerConfig(
            instance_url="https://test.service-now.com",
            auth={
                "type": "browser",
                "browser": {
                    "username": "admin",
                    "instance_url": "https://test.service-now.com",
                },
            },
        )

    @staticmethod
    def _push_fetches():
        return [
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",
                "sys_updated_on": "2025-01-10 10:00:00",
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": "global",
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2025-01-16 09:00:00",
                "sys_updated_by": "admin",
            },
        ]

    @patch("servicenow_mcp.tools.session_context_tools.set_application_scope")
    @patch("servicenow_mcp.tools.session_context_tools.get_current_update_set")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_default_update_set_warns_on_a_successful_push(
        self, mock_fetch, mock_update, mock_us, mock_scope, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = self._push_fetches()
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        mock_scope.return_value = {"success": True}
        mock_us.return_value = {"sys_id": "us-def", "name": "Default"}

        result = update_remote_from_local(
            self._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["success"] is True  # a warning, never a block
        assert result["update_set_warning"]["update_set"] == "Default"
        assert "recommended_action" in result["update_set_warning"]
        # Read AFTER the scope align: switching the app switches the set with it,
        # so asking earlier answers about a session state that no longer exists.
        assert mock_scope.called and mock_us.called

    @patch("servicenow_mcp.tools.session_context_tools.get_last_update_set_for_record")
    @patch("servicenow_mcp.tools.session_context_tools.set_application_scope")
    @patch("servicenow_mcp.tools.session_context_tools.get_current_update_set")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_current_set_matches_last_worked_set_stays_silent(
        self, mock_fetch, mock_update, mock_us, mock_scope, mock_last, mock_auth, download_root
    ):
        """Same set the record was last captured into → nothing to confirm."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = self._push_fetches()
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        mock_scope.return_value = {"success": True}
        mock_us.return_value = {"sys_id": "us-1", "name": "My Feature"}
        mock_last.return_value = {"sys_id": "us-1", "name": "My Feature"}

        result = update_remote_from_local(
            self._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["success"] is True
        assert "update_set_warning" not in result

    @patch("servicenow_mcp.tools.session_context_tools.get_last_update_set_for_record")
    @patch("servicenow_mcp.tools.session_context_tools.set_application_scope")
    @patch("servicenow_mcp.tools.session_context_tools.get_current_update_set")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_first_edit_no_prior_capture_stays_silent(
        self, mock_fetch, mock_update, mock_us, mock_scope, mock_last, mock_auth, download_root
    ):
        """No prior sys_update_xml for this record → nothing to have switched from."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = self._push_fetches()
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        mock_scope.return_value = {"success": True}
        mock_us.return_value = {"sys_id": "us-1", "name": "My Feature"}
        mock_last.return_value = None

        result = update_remote_from_local(
            self._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["success"] is True
        assert "update_set_warning" not in result

    @patch("servicenow_mcp.tools.session_context_tools.get_last_update_set_for_record")
    @patch("servicenow_mcp.tools.session_context_tools.set_application_scope")
    @patch("servicenow_mcp.tools.session_context_tools.get_current_update_set")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_switched_away_from_last_worked_set_asks_to_confirm(
        self, mock_fetch, mock_update, mock_us, mock_scope, mock_last, mock_auth, download_root
    ):
        """Current session set differs from where this record was last captured →
        a confirmation (not a block): switching may be deliberate, but doing it by
        accident splits one change across two sets."""
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = self._push_fetches()
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        mock_scope.return_value = {"success": True}
        mock_us.return_value = {"sys_id": "us-new", "name": "Other Feature"}
        mock_last.return_value = {"sys_id": "us-old", "name": "Original Feature"}

        result = update_remote_from_local(
            self._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js")),
        )

        assert result["success"] is True  # a confirmation, never a block
        warn = result["update_set_warning"]
        assert warn["current_update_set"] == "Other Feature"
        assert warn["last_worked_update_set"] == "Original Feature"
        assert "Original Feature" in warn["confirm"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_basic_auth_push_never_touches_the_session_endpoints(
        self, mock_fetch, mock_update, mock_config, mock_auth, download_root
    ):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = self._push_fetches()
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}

        with patch("servicenow_mcp.tools.session_context_tools.get_current_update_set") as mock_us:
            result = update_remote_from_local(
                mock_config,
                mock_auth,
                PushLocalComponentParams(path=str(widget_dir / "script.js")),
            )

        assert result["success"] is True
        assert "update_set_warning" not in result
        mock_us.assert_not_called()


# ---------------------------------------------------------------------------
# Promotion lineage — a cross-instance push proves the target is merely behind
# its origin by content, instead of stopping on every edited line.
# ---------------------------------------------------------------------------
class TestPromotionLineage:
    EDITED = "var x = 1;"  # local == what was pushed to the origin
    PRE_EDIT = "var x = 0;"  # the origin's body before that push

    def _widget_path(self, root):
        return root / "global" / "sp_widget" / "my-widget" / "script.js"

    def _arrange(self, root, history):
        from servicenow_mcp.utils.sync_anchor import field_sha

        (root / "_settings.json").write_text(
            json.dumps({"name": "dev", "url": "https://dev.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )
        (root / "global" / "sp_widget" / "_sync_meta.json").write_text(
            json.dumps(
                {
                    "my-widget": {
                        "sys_id": "wid-1",
                        "sys_updated_on": "2025-01-10 10:00:00",
                        "sys_mod_count": "7",
                        "field_shas": {"script": field_sha(self.EDITED)},
                        "field_sha_history": {"script": [field_sha(t) for t in history]},
                    }
                }
            ),
            encoding="utf-8",
        )

    def _target(self, script):
        return {
            "sys_id": "TEST-wid-99",
            "name": "my-widget",
            "script": script,
            "sys_updated_on": "2025-01-12 09:00:00",
            "sys_updated_by": "other.dev",
            "sys_mod_count": "3",
        }

    def _push(self, mock_config, mock_auth, root):
        return update_remote_from_local(
            mock_config,
            mock_auth,
            PushLocalComponentParams(path=str(self._widget_path(root)), cross_instance_deploy=True),
        )

    def test_history_keeps_the_superseded_body(self):
        from servicenow_mcp.utils.sync_anchor import SHA_HISTORY_CAP, advance_sha_history

        history = advance_sha_history(
            {
                "field_shas": {"script": "aaa", "css": "ccc"},
                "field_sha_history": {"script": ["zzz"]},
            },
            {"script": "bbb", "css": "ccc"},
        )
        assert history["script"] == ["aaa", "zzz"]
        assert "css" not in history  # unchanged field adds nothing

        long = {
            "field_shas": {"script": "new0"},
            "field_sha_history": {"script": [f"h{i}" for i in range(40)]},
        }
        assert len(advance_sha_history(long, {"script": "new1"})["script"]) == SHA_HISTORY_CAP

    def test_record_sync_meta_carries_the_history_forward(self, tmp_path):
        from servicenow_mcp.tools.sync_tools import _record_sync_meta

        _record_sync_meta(tmp_path, "w", "s1", "t1", "alice", "1", {"script": "aaa"})
        _record_sync_meta(tmp_path, "w", "s1", "t2", "alice", "2", {"script": "bbb"})
        _record_sync_meta(tmp_path, "w", "s1", "t3", "alice", "3", {"script": "ccc"})

        entry = _read_sync_meta(tmp_path)["w"]
        assert entry["field_shas"] == {"script": "ccc"}
        assert entry["field_sha_history"] == {"script": ["bbb", "aaa"]}

    @patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_target_holding_a_version_the_origin_held_is_promoted_without_force(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        mock_write_meta,
        monkeypatch,
        mock_config,
        mock_auth,
        download_root,
    ):
        """edit -> push dev -> promote test: changing a line removes the old one,
        so the line-count verdict always stopped here, and the model compared
        67 KB by hand until a truncation and an MFA prompt ended it. The target
        holds the origin's pre-edit body; that is provable, so it is proven."""
        import servicenow_mcp.tools.sync_tools as st

        self._arrange(download_root, history=[self.PRE_EDIT])
        monkeypatch.setattr(
            st, "_origin_freshness", lambda *a, **k: {"checked": True, "stale": False}
        )
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.side_effect = [self._target(self.PRE_EDIT), self._target(self.EDITED)]
        mock_update.return_value = {"message": "Update successful", "sys_id": "TEST-wid-99"}

        result = self._push(mock_config, mock_auth, download_root)

        assert result.get("success") is True, result
        assert result["promotion"]["verdict"] == "target_is_behind_origin"
        assert "script" in result["promotion"]["fields_matched"]
        mock_update.assert_called_once()
        # The tree's anchor describes its ORIGIN; the target's counter must not
        # be written into it.
        mock_write_meta.assert_not_called()

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_target_body_the_origin_never_held_still_stops(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        monkeypatch,
        mock_config,
        mock_auth,
        download_root,
    ):
        import servicenow_mcp.tools.sync_tools as st

        self._arrange(download_root, history=[self.PRE_EDIT])
        monkeypatch.setattr(
            st, "_origin_freshness", lambda *a, **k: {"checked": True, "stale": False}
        )
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.return_value = self._target("var x = 2; // edited on the target")

        result = self._push(mock_config, mock_auth, download_root)

        assert result["error"] == "CROSS_INSTANCE_UNREVIEWED"
        mock_update.assert_not_called()
        assert result["promotion"]["lineage"]["fields_unproven"] == ["script"]
        assert "NOT PROVEN" in result["promotion"]["target_lineage"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_proven_lineage_with_an_unchecked_origin_still_stops(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        monkeypatch,
        mock_config,
        mock_auth,
        download_root,
    ):
        """The target loses nothing, but whether the copy is the origin's latest
        was not established — that half is not proven, so it is not passed."""
        import servicenow_mcp.tools.sync_tools as st

        self._arrange(download_root, history=[self.PRE_EDIT])
        monkeypatch.setattr(
            st, "_origin_freshness", lambda *a, **k: {"checked": False, "reason": "offline"}
        )
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.return_value = self._target(self.PRE_EDIT)

        result = self._push(mock_config, mock_auth, download_root)

        assert result["error"] == "CROSS_INSTANCE_UNREVIEWED"
        mock_update.assert_not_called()
        assert result["promotion"]["target_lineage"].startswith("PROVEN")
        assert "ORIGIN NOT CHECKED" in result["message"]

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    @patch("servicenow_mcp.tools.sync_tools._resolve_target_by_name")
    def test_a_copy_with_no_recorded_versions_is_not_checked_not_cleared(
        self,
        mock_resolve,
        mock_fetch,
        mock_update,
        monkeypatch,
        mock_config,
        mock_auth,
        download_root,
    ):
        import servicenow_mcp.tools.sync_tools as st

        self._set_settings_only(download_root)
        monkeypatch.setattr(
            st, "_origin_freshness", lambda *a, **k: {"checked": True, "stale": False}
        )
        mock_resolve.return_value = [{"sys_id": "TEST-wid-99", "name": "my-widget"}]
        mock_fetch.return_value = self._target(self.PRE_EDIT)

        result = self._push(mock_config, mock_auth, download_root)

        assert result["error"] == "CROSS_INSTANCE_UNREVIEWED"
        mock_update.assert_not_called()
        assert "NOT CHECKED" in result["promotion"]["target_lineage"]

    def _set_settings_only(self, root):
        # The fixture's anchor has no field_shas at all (legacy tree).
        (root / "_settings.json").write_text(
            json.dumps({"name": "dev", "url": "https://dev.service-now.com", "g_ck": ""}),
            encoding="utf-8",
        )


class TestHistorySurvivesRedownload:
    """A re-download replaced the whole _sync_meta entry and erased the history,
    so "edit, push origin, re-download, promote" lost the very version the
    target still held."""

    def _merge(self, path, entry):
        from servicenow_mcp.utils.download_map import merge_map_file

        def writer(p, data):
            p.write_text(json.dumps(data), encoding="utf-8")

        return merge_map_file(path, {"my-widget": entry}, writer=writer, label="test_sync_meta")

    def test_a_download_folds_the_replaced_anchor_into_history(self, tmp_path):
        path = tmp_path / "_sync_meta.json"
        self._merge(path, {"sys_id": "s1", "field_shas": {"script": "v1"}})
        self._merge(path, {"sys_id": "s1", "field_shas": {"script": "v2"}})
        merged = self._merge(path, {"sys_id": "s1", "field_shas": {"script": "v3"}})

        assert merged["my-widget"]["field_sha_history"] == {"script": ["v2", "v1"]}

    def test_a_recreated_record_does_not_inherit_the_old_records_history(self, tmp_path):
        path = tmp_path / "_sync_meta.json"
        self._merge(path, {"sys_id": "s1", "field_shas": {"script": "v1"}})
        merged = self._merge(path, {"sys_id": "s2", "field_shas": {"script": "v9"}})

        assert "field_sha_history" not in merged["my-widget"]

    def test_push_then_redownload_keeps_the_pre_edit_version(self, tmp_path):
        from servicenow_mcp.tools.sync_tools import _record_sync_meta

        path = tmp_path / "_sync_meta.json"
        self._merge(path, {"sys_id": "s1", "field_shas": {"script": "pre-edit"}})  # download
        _record_sync_meta(tmp_path, "my-widget", "s1", "t2", "alice", "2", {"script": "edited"})
        merged = self._merge(path, {"sys_id": "s1", "field_shas": {"script": "edited"}})

        assert "pre-edit" in merged["my-widget"]["field_sha_history"]["script"]


class TestRedownloadCall:
    """The no-anchor fix is named as the narrowest call, so it is not guessed wide."""

    @pytest.mark.parametrize(
        "table,expected",
        [
            ("sysauto_script", "download_server_sources(scope='x_myapp', families=['admin'])"),
            ("sys_script_include", "families=['script_includes']"),
            ("sp_widget", "download_portal_sources(scope='x_myapp')"),
            ("x_myapp_unknown", "download_app_sources(scope='x_myapp')"),
        ],
    )
    def test_table_picks_its_family(self, tmp_path, table, expected):
        from servicenow_mcp.tools.sync_tools import _redownload_call, _ResolvedComponent

        (tmp_path / "_manifest.json").write_text('{"scope": "x_myapp"}', encoding="utf-8")
        resolved = _ResolvedComponent(
            table=table,
            sys_id="aaaa1111bbbb2222cccc3333dddd4444",
            name="n",
            fields={},
            scope_root=tmp_path,
            instance_url="https://test.service-now.com",
        )
        assert expected in _redownload_call(resolved)


# ---------------------------------------------------------------------------
# Editing a ServiceNow-delivered record asks first (utils/record_origin.py)
# ---------------------------------------------------------------------------

_SN_OWNED = {
    "verdict": "servicenow",
    "package": "Employee Center",
    "package_class": "sys_store_app",
    "vendor": "ServiceNow",
    "record_class": "sp_widget",
}


def _push_mocks(mock_fetch, mock_update):
    mock_fetch.side_effect = [
        {
            "sys_id": "wid-1",
            "name": "my-widget",
            "script": "var x = 0;",
            "sys_updated_on": "2025-01-10 10:00:00",
        },
        {"sys_id": "wid-1", "script": "var x = 1;", "sys_updated_on": "2025-01-10 11:00:00"},
    ]
    mock_update.return_value = {
        "message": "Update successful",
        "sys_id": "wid-1",
        "fields": ["script"],
        "validation": {"verified_fields": ["script"], "mismatched_fields": []},
    }


@patch("servicenow_mcp.utils.record_origin.record_origin", return_value=_SN_OWNED)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_a_servicenow_owned_widget_is_not_pushed_without_approval(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config, mock_auth, PushLocalComponentParams(path=str(path))
    )

    assert result["error"] == "SERVICENOW_OWNED"
    mock_update.assert_not_called()
    options = result["decision_required"]["options"]
    assert options[0]["call"].endswith("confirm_servicenow_edit='approve')")
    clone = options[1]["calls"][0]
    assert "action='clone_widget'" in clone and "source='wid-1'" in clone
    assert "replace_widget" in options[1]["calls"][1]


@patch(
    "servicenow_mcp.utils.record_origin.record_origin",
    return_value={
        **_SN_OWNED,
        "history": "no_local_birth",
        "created_on": "2026-11-16 07:58:16",
        "created_by": "alice",
    },
)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_a_widget_moved_in_from_another_instance_is_not_called_delivered(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    # Made by the user on one instance, XML-imported into another: edited here,
    # not created here. The gate still asks, but must not claim ServiceNow made it.
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config, mock_auth, PushLocalComponentParams(path=str(path))
    )

    assert result["error"] == "SERVICENOW_OWNED"
    mock_update.assert_not_called()
    assert "delivered by ServiceNow" not in result["message"]
    assert "2026-11-16 07:58:16 by alice" in result["message"]
    assert "another instance" in result["message"]


@patch("servicenow_mcp.utils.record_origin.record_origin", return_value=_SN_OWNED)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_an_approved_edit_of_a_servicenow_widget_pushes_and_says_so(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config,
        mock_auth,
        PushLocalComponentParams(path=str(path), confirm_servicenow_edit="approve"),
    )

    assert result["success"] is True
    mock_update.assert_called_once()
    assert "upgrade will skip it" in result["servicenow_owned_edited"]


@patch(
    "servicenow_mcp.utils.record_origin.record_origin",
    return_value={
        "verdict": "customer",
        "package": "Employee Center",
        "package_class": "sys_store_app",
        "created_in_vendor_scope": "created on this instance by alice at 2026-11-12 01:04:10",
    },
)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_a_widget_created_here_in_a_servicenow_scope_pushes_and_says_why(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config, mock_auth, PushLocalComponentParams(path=str(path))
    )

    assert result["success"] is True
    mock_update.assert_called_once()
    assert "servicenow_owned_edited" not in result
    assert "created on this instance by alice" in result["origin_note"]
    assert "Employee Center" in result["origin_note"]


@patch(
    "servicenow_mcp.utils.record_origin.record_origin",
    return_value={"verdict": "undetermined", "reason": "package not readable"},
)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_an_undetermined_origin_pushes_but_never_reads_as_checked(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config, mock_auth, PushLocalComponentParams(path=str(path))
    )

    assert result["success"] is True
    assert "package not readable" in result["origin_undetermined"]


@patch(
    "servicenow_mcp.utils.record_origin.record_origin",
    return_value={**_SN_OWNED, "record_class": "sp_header_footer"},
)
@patch("servicenow_mcp.tools.sync_tools._write_sync_meta")
@patch("servicenow_mcp.tools.sync_tools.update_portal_component")
@patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
def test_a_header_downloaded_as_a_widget_is_cloned_as_a_header(
    mock_fetch, mock_update, _meta, _origin, mock_config, mock_auth, download_root
):
    _push_mocks(mock_fetch, mock_update)
    path = download_root / "global" / "sp_widget" / "my-widget" / "script.js"

    result = update_remote_from_local(
        mock_config, mock_auth, PushLocalComponentParams(path=str(path))
    )

    calls = result["decision_required"]["options"][1]["calls"]
    assert "action='clone_header_footer'" in calls[0]
    assert "theme" in calls[1]


class TestPushIntoAnotherAppsSet:
    """Measured: a push into a scoped widget switched the session into that app,
    landed in the app's set unasked, and the next push of the same widget was
    then asked about the set the first had already written to."""

    GLB = "aaaa1111bbbb2222cccc3333dddd0001"
    SCOPED_SET = "aaaa1111bbbb2222cccc3333dddd0002"
    APP = "aaaa1111bbbb2222cccc3333dddd0003"

    @pytest.fixture
    def session(self):
        from servicenow_mcp.policies import write_guards as wg

        state = {"app": "global", "set": self.GLB, "app_calls": []}
        sets = {
            "global": (self.GLB, "glb_work"),
            self.APP: (self.SCOPED_SET, "scoped_work"),
        }

        def scope(config, auth, app_id):
            state["app"] = app_id
            state["set"] = sets[app_id][0]
            return {"success": True}

        def back(config, auth, app_id):
            state["app_calls"].append(app_id)
            state["app"] = app_id
            state["set"] = sets[app_id][0]
            return {"switched": True}

        def current_set(config, auth):
            sid = state["set"]
            return {"sys_id": sid, "name": "glb_work" if sid == self.GLB else "scoped_work"}

        wg._CONFIRMED_UPDATE_SETS.add(("https://test.service-now.com", self.GLB))
        with (
            patch(
                "servicenow_mcp.tools.sync_tools._session_app_id",
                side_effect=lambda *a: state["app"],
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.set_application_scope",
                side_effect=scope,
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.ensure_current_app", side_effect=back
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.get_current_update_set",
                side_effect=current_set,
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.check_update_set_for_push",
                return_value=None,
            ),
            patch.object(wg, "_fetch_one", return_value=None),
            patch.object(wg, "_current_username", return_value="admin"),
            patch.object(wg, "_recent_update_sets", return_value=[]),
        ):
            yield state

    def _push(self, mock_auth, download_root, mock_fetch, mock_update, **extra):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",
                "sys_updated_on": "2025-01-10 10:00:00",
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": self.APP,
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2025-01-16 09:00:00",
                "sys_updated_by": "admin",
            },
        ]
        mock_update.return_value = {"message": "Update successful", "sys_id": "wid-1"}
        return update_remote_from_local(
            TestPushUpdateSetWarning._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js"), **extra),
        )

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_the_apps_set_is_asked_about_and_the_session_goes_back(
        self, mock_fetch, mock_update, session, mock_auth, download_root
    ):
        result = self._push(mock_auth, download_root, mock_fetch, mock_update)
        assert result["error"] == "UPDATE_SET_QUESTION" and result["written"] is False
        assert "scoped_work" in result["message"]
        assert not mock_update.called
        assert (session["app"], session["set"]) == ("global", self.GLB)
        assert result["session_application"]["restored"] is True

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_naming_the_set_writes_and_the_next_push_is_not_asked_again(
        self, mock_fetch, mock_update, session, mock_auth, download_root
    ):
        first = self._push(
            mock_auth, download_root, mock_fetch, mock_update, confirm_update_set="scoped_work"
        )
        assert first["success"] is True, first
        assert mock_update.call_count == 1
        # The next push into that set is not asked again: the approval is kept.
        from servicenow_mcp.policies.write_guards import update_set_question_after_switch

        assert (
            update_set_question_after_switch(
                TestPushUpdateSetWarning._browser_config(),
                mock_auth,
                "update_remote_from_local",
                None,
            )
            is None
        )

    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_a_session_already_in_the_records_app_is_not_asked_here(
        self, mock_fetch, mock_update, session, mock_auth, download_root
    ):
        from servicenow_mcp.policies import write_guards as wg

        session["app"], session["set"] = self.APP, self.SCOPED_SET
        wg._CONFIRMED_UPDATE_SETS.discard(("https://test.service-now.com", self.SCOPED_SET))
        result = self._push(mock_auth, download_root, mock_fetch, mock_update)
        # The server's G11 ran on this same set before the tool; not asked twice.
        assert result["success"] is True, result


class TestPushIntoANamedSet:
    """Measured: three askme sessions on one user share one current update set,
    so each push landed in (and was asked about) whatever set another session
    had switched to last. A push that names its set writes there and puts the
    session back."""

    GLB = "aaaa1111bbbb2222cccc3333dddd0011"
    APP_SET = "aaaa1111bbbb2222cccc3333dddd0012"
    NAMED = "aaaa1111bbbb2222cccc3333dddd0013"
    GLB_SAME_NAME = "aaaa1111bbbb2222cccc3333dddd0014"
    APP_DEFAULT = "aaaa1111bbbb2222cccc3333dddd0015"
    APP = "aaaa1111bbbb2222cccc3333dddd0016"

    SETS = [
        {"sys_id": GLB, "name": "glb_work", "state": "in progress", "application": "global"},
        {"sys_id": APP_SET, "name": "app_work", "state": "in progress", "application": APP},
        {"sys_id": NAMED, "name": "ticket_fix", "state": "in progress", "application": APP},
        {
            "sys_id": GLB_SAME_NAME,
            "name": "glb_only",
            "state": "in progress",
            "application": "global",
        },
        {"sys_id": APP_DEFAULT, "name": "Default", "state": "in progress", "application": APP},
    ]

    @pytest.fixture
    def session(self):
        state = {"app": "global", "remembered": {"global": self.GLB, self.APP: self.APP_SET}}

        def current_set(config, auth):
            sid = state["remembered"][state["app"]]
            return {"sys_id": sid, "name": sid}

        def to_app(config, auth, app_id):
            if state["app"] == app_id:
                return {"switched": False, "already_current": True}
            state["app"] = app_id
            return {"switched": True}

        def to_set(config, auth, set_id):
            row = next(r for r in self.SETS if r["sys_id"] == set_id)
            if row["application"] != state["app"]:
                return {"switched": False, "error": "x", "message": "Cannot set update set"}
            state["remembered"][state["app"]] = set_id
            return {"switched": True}

        def query(config, auth, *, table, query, **kw):
            assert table == "sys_update_set"
            if query.startswith("sys_id="):
                rows = [r for r in self.SETS if r["sys_id"] == query[7:]]
            else:
                name = query.split("^")[0][5:]
                rows = [r for r in self.SETS if r["name"] == name]
            return rows, len(rows)

        with (
            patch(
                "servicenow_mcp.tools.sync_tools._session_app_id",
                side_effect=lambda *a: state["app"],
            ),
            patch("servicenow_mcp.tools.sync_tools.sn_query_page", side_effect=query),
            patch(
                "servicenow_mcp.tools.session_context_tools.ensure_current_app", side_effect=to_app
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.ensure_current_update_set",
                side_effect=to_set,
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.get_current_update_set",
                side_effect=current_set,
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.check_update_set_for_push",
                return_value=None,
            ),
            patch(
                "servicenow_mcp.tools.session_context_tools.set_application_scope",
                side_effect=AssertionError("a named push must not take the unpinned path"),
            ),
            patch(
                "servicenow_mcp.tools.mobile_config_tools._captured_in",
                side_effect=lambda c, a, t, s, expected: (
                    ("ticket_fix", None)
                    if state["written_into"] == expected
                    else ("app_work", "captured in app_work, not in the verified update set")
                ),
            ),
        ):
            yield state

    def _push(self, session, mock_auth, download_root, mock_fetch, mock_update, update_set):
        widget_dir = download_root / "global" / "sp_widget" / "my-widget"
        (widget_dir / "script.js").write_text("var x = 2;", encoding="utf-8")
        mock_fetch.side_effect = [
            {
                "sys_id": "wid-1",
                "script": "var x = 1;",
                "sys_updated_on": "2025-01-10 10:00:00",
                "sys_updated_by": "admin",
                "sys_created_by": "admin",
                "sys_scope": self.APP,
            },
            {
                "sys_id": "wid-1",
                "script": "var x = 2;",
                "sys_updated_on": "2025-01-16 09:00:00",
                "sys_updated_by": "admin",
            },
        ]

        def write(*a, **k):
            session["written_into"] = session["remembered"][session["app"]]
            return {"message": "Update successful", "sys_id": "wid-1"}

        session["written_into"] = None
        mock_update.side_effect = write
        return update_remote_from_local(
            TestPushUpdateSetWarning._browser_config(),
            mock_auth,
            PushLocalComponentParams(path=str(widget_dir / "script.js"), update_set=update_set),
        )

    @pytest.mark.parametrize("named", ["ticket_fix", NAMED])
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_writes_into_the_named_set_and_puts_the_session_back(
        self, mock_fetch, mock_update, named, session, mock_auth, download_root
    ):
        result = self._push(session, mock_auth, download_root, mock_fetch, mock_update, named)
        assert result["success"] is True, result
        assert session["written_into"] == self.NAMED
        assert result["update_set_capture"]["verified"] is True
        # The session is where it was, and the app's own current set is untouched.
        assert session["app"] == "global"
        assert session["remembered"] == {"global": self.GLB, self.APP: self.APP_SET}
        assert result["session_restored"]["restored"] is True

    @pytest.mark.parametrize(
        "named, said",
        [
            ("glb_only", "not in this record's app"),
            ("Default", "Default never promotes"),
            ("no_such_set", "No update set 'no_such_set'"),
        ],
    )
    @patch("servicenow_mcp.tools.sync_tools.update_portal_component")
    @patch("servicenow_mcp.tools.sync_tools._fetch_portal_component_record")
    def test_a_set_that_cannot_capture_it_writes_nothing(
        self, mock_fetch, mock_update, named, said, session, mock_auth, download_root
    ):
        result = self._push(session, mock_auth, download_root, mock_fetch, mock_update, named)
        assert result["error"] == "UPDATE_SET_REFUSED" and result["written"] is False
        assert said in result["message"]
        assert not mock_update.called
        assert session["app"] == "global"
        assert session["remembered"] == {"global": self.GLB, self.APP: self.APP_SET}
