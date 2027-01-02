"""Read-version preconditions should make fresh retries possible, not blind writes."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from servicenow_mcp.policies import PolicyViolation, run_post_confirm_guards, strip_guard_fields
from servicenow_mcp.policies import write_guards as guards
from servicenow_mcp.server import ServiceNowMCP
from servicenow_mcp.tools.sn_api import SnWriteParams


@pytest.fixture
def audit(monkeypatch):
    for setting in (
        guards.ENV_WRITE_GUARDS,
        guards.ENV_CONCURRENT_GUARD,
        guards.ENV_WRITE_GUARDS_FAIL,
    ):
        monkeypatch.delenv(setting, raising=False)
    now = datetime.now(timezone.utc)
    row = {
        "sys_updated_by": "system",
        "sys_updated_on": now.strftime("%Y-%m-%d %H:%M:%S"),
        "sys_mod_count": "7",
    }
    fetch = Mock(side_effect=lambda *args: (row, now))
    monkeypatch.setattr(guards, "_fetch_record_audit", fetch)
    monkeypatch.setattr(guards, "_current_username", lambda server: "writer")
    return SimpleNamespace(row=row, now=now, fetch=fetch, server=SimpleNamespace())


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("sn_write", {"table": "incident", "sys_id": "record", "action": "update"}),
        ("sn_write", {"table": "incident", "sys_id": "record", "action": "delete"}),
        (
            "manage_portal_component",
            {"table": "sys_script", "sys_id": "record", "action": "update_code"},
        ),
        ("manage_incident", {"incident_id": "INC001", "action": "update"}),
        ("manage_incident", {"incident_id": "INC001", "action": "comment"}),
        ("manage_incident", {"incident_id": "INC001", "action": "resolve"}),
        ("manage_workflow", {"activity_id": "record", "action": "update_activity"}),
    ],
)
def test_matching_live_version_allows_recent_system_edit(audit, tool, arguments):
    run_post_confirm_guards(audit.server, tool, {**arguments, "base_mod_count": 7})
    audit.fetch.assert_called_once()


def test_unversioned_write_keeps_recent_editor_protection(audit):
    with pytest.raises(PolicyViolation, match=r"\[G3\].*Concurrent edit detected"):
        run_post_confirm_guards(
            audit.server, "sn_write", {"table": "incident", "sys_id": "record", "action": "update"}
        )


@pytest.mark.parametrize("same_user,old_edit", [(False, False), (True, False), (False, True)])
def test_stale_version_blocks_even_self_or_old_edit(audit, same_user, old_edit):
    if same_user:
        audit.row["sys_updated_by"] = "writer"
    if old_edit:
        audit.row["sys_updated_on"] = (audit.now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    with pytest.raises(PolicyViolation, match=r"expected incident.sys_mod_count=6, found 7"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {"table": "incident", "sys_id": "record", "action": "update", "base_mod_count": 6},
        )


@pytest.mark.parametrize("version", [None, True, False, -1, 7.0, "7"])
def test_invalid_caller_version_is_rejected_before_read(audit, version):
    with pytest.raises(PolicyViolation, match="non-negative integer"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {
                "table": "incident",
                "sys_id": "record",
                "action": "update",
                "base_mod_count": version,
            },
        )
    audit.fetch.assert_not_called()


@pytest.mark.parametrize("version", [None, "", "unknown", True, -1, 7.5])
def test_missing_or_invalid_live_version_never_fails_open(audit, version):
    audit.row["sys_mod_count"] = version
    with pytest.raises(PolicyViolation, match="did not return a valid incident.sys_mod_count"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {"table": "incident", "sys_id": "record", "action": "update", "base_mod_count": 7},
        )


@pytest.mark.parametrize("server_time", [None, datetime(2026, 1, 1, tzinfo=timezone.utc)])
def test_failed_read_or_absent_record_cannot_satisfy_precondition(audit, server_time):
    audit.fetch.side_effect = None
    audit.fetch.return_value = (None, server_time)
    with pytest.raises(PolicyViolation, match="Could not verify"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {"table": "incident", "sys_id": "record", "action": "delete", "base_mod_count": 7},
        )


def test_zero_is_a_valid_version(audit):
    audit.row["sys_mod_count"] = "0"
    run_post_confirm_guards(
        audit.server,
        "sn_write",
        {"table": "incident", "sys_id": "record", "action": "update", "base_mod_count": 0},
    )


@pytest.mark.parametrize(
    "tool,args",
    [
        ("sn_write", {"table": "incident", "action": "create"}),
        ("sn_write", {"table": "incident", "action": "update"}),
        ("manage_incident", {"action": "create"}),
        ("manage_workflow", {"action": "update_activity"}),
    ],
)
def test_precondition_is_not_silently_ignored_without_target(audit, tool, args):
    with pytest.raises(PolicyViolation, match="requires one existing-record target"):
        run_post_confirm_guards(audit.server, tool, {**args, "base_mod_count": 7})


def test_disabled_concurrency_guard_does_not_silently_ignore_precondition(audit, monkeypatch):
    monkeypatch.setenv(guards.ENV_CONCURRENT_GUARD, "off")
    with pytest.raises(PolicyViolation, match="guard is disabled"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {"table": "incident", "sys_id": "record", "action": "update", "base_mod_count": 7},
        )


def test_disabled_master_guard_does_not_silently_ignore_precondition(audit, monkeypatch):
    monkeypatch.setenv(guards.ENV_WRITE_GUARDS, "off")
    with pytest.raises(PolicyViolation, match="Cannot check"):
        run_post_confirm_guards(
            audit.server,
            "sn_write",
            {"table": "incident", "sys_id": "record", "action": "update", "base_mod_count": 7},
        )


@pytest.mark.parametrize("tool", ["sn_write", "manage_incident", "manage_workflow"])
def test_schema_advertises_optional_integer_version(tool):
    schema = ServiceNowMCP._inject_confirmation_schema({"properties": {}}, tool)
    assert schema["properties"]["base_mod_count"]["type"] == "integer"
    assert schema["properties"]["base_mod_count"]["minimum"] == 0
    assert "base_mod_count" not in schema["required"]


def test_generic_schema_only_exposes_version_when_target_is_understood():
    target = {"properties": {"table": {"type": "string"}, "sys_id": {"type": "string"}}}
    assert (
        "base_mod_count"
        in ServiceNowMCP._inject_confirmation_schema(target, "update_code")["properties"]
    )
    assert (
        "base_mod_count"
        not in ServiceNowMCP._inject_confirmation_schema(
            {"properties": {}}, "update_remote_from_local"
        )["properties"]
    )


def test_version_reaches_guard_but_not_tool_payload():
    arguments = {
        "table": "incident",
        "action": "update",
        "sys_id": "record",
        "fields": {"short_description": "synthetic"},
        "base_mod_count": 7,
    }
    before_guard = strip_guard_fields(arguments)
    assert before_guard["base_mod_count"] == 7
    payload = guards.strip_post_confirm_fields(before_guard)
    assert payload["fields"] == arguments["fields"]
    assert "base_mod_count" not in payload
    assert SnWriteParams(**payload).fields == arguments["fields"]


def test_audit_projection_requests_raw_live_version():
    response = Mock()
    response.json.return_value = {"result": [{"sys_mod_count": "3"}]}
    response.headers = {}
    auth = Mock()
    auth.make_request.return_value = response
    server = SimpleNamespace(
        config=SimpleNamespace(instance_url="https://example.invalid", request_timeout=30),
        auth_manager=auth,
    )
    row, _ = guards._fetch_record_audit(
        guards.WriteGuardContext(server, "sn_write", {}), "incident", "sys_id=record"
    )
    assert row["sys_mod_count"] == "3"
    params = auth.make_request.call_args.kwargs["params"]
    assert "sys_mod_count" in params["sysparm_fields"].split(",")
    assert params["sysparm_display_value"] == "false"
