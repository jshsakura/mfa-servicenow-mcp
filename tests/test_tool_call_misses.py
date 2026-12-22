"""Calls the logs showed missing on the first try, and what the tools now do with them.

Each case is a shape real sessions sent: a name guessed for the real one, a key
nothing read, a failure that did not say what was in the way."""

import pytest
from pydantic import ValidationError

from servicenow_mcp.browser.actions import _cover_of
from servicenow_mcp.server import _normalize_arguments
from servicenow_mcp.tools.browser_debug_tools import ActInDebugWindowParams, DebugAction
from servicenow_mcp.tools.source_tools import DownloadSourcesParams


class TestDebugSteps:
    @pytest.mark.parametrize(
        "step, field, value",
        [
            ({"action": "goto", "url": "/esc"}, "value", "/esc"),
            ({"action": "eval", "script": "1"}, "value", "1"),
            ({"action": "wait_for", "selector": "#a", "timeout": 15000}, "timeout_ms", 15000),
        ],
    )
    def test_a_key_callers_reach_for_lands_on_the_real_one(self, step, field, value):
        assert getattr(DebugAction(**step), field) == value

    @pytest.mark.parametrize(
        "step",
        [
            # A click's position clicked the centre; a tool-level flag inside a
            # step never reached the check it was meant for.
            {"action": "click", "selector": "#a", "position": {"x": 1, "y": 2}},
            {"action": "goto", "value": "/esc", "discard_unsaved_input": True},
        ],
    )
    def test_a_key_nothing_reads_is_refused(self, step):
        with pytest.raises(ValidationError, match="not read"):
            DebugAction(**step)

    def test_the_schema_has_no_step_limit(self):
        schema = ActInDebugWindowParams.model_json_schema()
        assert "maxItems" not in schema["properties"]["actions"]

    def test_steps_is_read_as_actions(self):
        schema = {"properties": {"actions": {}, "window": {}}}
        out = _normalize_arguments("act_in_debug_window", {"steps": []}, schema)
        assert out == {"actions": []}


def test_a_covered_click_names_what_covers_it():
    log = (
        "Locator.click: Timeout 5000ms exceeded.\nCall log:\n"
        '  - <div class="modal-backdrop fade in"></div> intercepts pointer events\n'
        "  - retrying click action\n"
        '  - <span class="tooltip">Card</span> from <div id="a">…</div> subtree '
        "intercepts pointer events\n"
    )
    assert _cover_of(log) == '<span class="tooltip">'
    assert _cover_of("Locator.click: Timeout 5000ms exceeded.") == ""


def test_aggregate_names_map_to_the_real_ones():
    schema = {"properties": {"table": {}, "aggregate": {}, "group_limit": {}}}
    out = _normalize_arguments("sn_aggregate", {"table": "t", "type": "COUNT", "limit": 5}, schema)
    assert out == {"table": "t", "aggregate": "COUNT", "group_limit": 5}


@pytest.mark.parametrize(
    "asked, family",
    [
        ("script_include", "script_includes"),  # sent twice, refused twice
        ("sys_script", "server_scripts"),
        ("business_rule", "server_scripts"),
        ("theme", "theme"),
    ],
)
def test_a_type_or_table_is_read_as_its_family(asked, family):
    assert DownloadSourcesParams(scope="global", families=[asked]).families == [family]


def test_an_unknown_family_is_left_for_the_tool_to_refuse():
    assert DownloadSourcesParams(scope="global", families=["bogus"]).families == ["bogus"]


class TestUnknownColumn:
    """Half of 144 refusals had no near name, and the next call guessed again."""

    def _refusal(self, unknown, columns):
        from unittest.mock import MagicMock, patch

        from servicenow_mcp.tools import sn_api

        with (
            patch.object(sn_api, "unknown_query_fields", return_value=unknown),
            patch.object(sn_api, "table_columns", return_value=columns),
        ):
            refusal, clean = sn_api._field_check(MagicMock(), MagicMock(), "t", "q")
        assert clean is False
        return refusal

    def test_no_near_name_returns_the_real_columns(self):
        out = self._refusal(["parent_config"], {"sys_id", "tab_name", "order"})
        assert out["columns"] == ["order", "sys_id", "tab_name"]
        assert "columns lists" in out["hint"]

    def test_a_near_name_is_enough(self):
        out = self._refusal(["stat"], {"state", "sys_id"})
        assert out["did_you_mean"] == {"stat": ["state"]} and "columns" not in out

    def test_a_wide_table_keeps_pointing_at_sn_schema(self):
        out = self._refusal(["zzz"], {f"u_col_{i}" for i in range(400)})
        assert "columns" not in out and "sn_schema" in out["hint"]


def test_measured_renames_reach_the_real_parameter():
    query = {"properties": {"table": {"type": "string"}, "orderby": {"type": "string"}}}
    assert _normalize_arguments("sn_query", {"table": "t", "order_by": "-x"}, query) == {
        "table": "t",
        "orderby": "-x",
    }
    discover = {"properties": {"keyword": {"type": "string"}}}
    assert _normalize_arguments("sn_discover", {"query": "sg"}, discover) == {"keyword": "sg"}


def test_one_sys_id_under_a_list_parameter_becomes_a_list_of_one():
    schema = {
        "properties": {
            "table": {"type": "string"},
            "sys_ids": {"type": "array", "items": {"type": "string"}},
        }
    }
    out = _normalize_arguments("export_record_xml", {"table": "t", "sys_id": "abc"}, schema)
    assert out == {"table": "t", "sys_ids": ["abc"]}
