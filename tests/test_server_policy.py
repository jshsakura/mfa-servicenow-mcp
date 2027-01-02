import asyncio
import json
import logging

import mcp.types as types
import pytest
from pydantic import BaseModel

import servicenow_mcp.server as server_module
from servicenow_mcp.server import ServiceNowMCP


class EmptyParams(BaseModel):
    pass


def _build_server(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ServiceNowMCP:
    config_path = tmp_path / "tool_packages.yaml"
    config_path.write_text(
        "\n".join(
            [
                "none: []",
                "approval_query_only:",
                "  - manage_change",
                "  - manage_incident",
            ]
        )
    )

    monkeypatch.setenv("TOOL_PACKAGE_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("MCP_TOOL_PACKAGE", "approval_query_only")
    # Also patch the global constant in server_module
    monkeypatch.setattr(server_module, "TOOL_PACKAGE_CONFIG_PATH", str(config_path))

    return ServiceNowMCP(
        {
            "instance_url": "https://example.service-now.com",
            "auth": {
                "type": "basic",
                "basic": {
                    "username": "admin",
                    "password": "password",
                },
            },
        }
    )


def test_list_tools_shows_enabled_mutating_tools(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_server(monkeypatch, tmp_path)

    tools = asyncio.run(server._list_tools_impl())
    names = {tool.name for tool in tools}

    assert "manage_incident" in names
    assert "manage_change" in names


def test_list_tools_injects_confirm_field_for_mutating_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_server(monkeypatch, tmp_path)

    tools = {tool.name: tool for tool in asyncio.run(server._list_tools_impl())}

    manage_incident_schema = tools["manage_incident"].input_schema
    confirm_schema = manage_incident_schema["properties"]["confirm"]

    assert confirm_schema["enum"] == ["approve"]
    # No description: field name + single-value enum + the tool description's
    # "(confirm='approve')" suffix are self-explanatory (token saving).
    assert "description" not in confirm_schema
    # Advertised but not required: this tool also hosts reads, and the schema has no
    # per-action form. The call-time gate is what stops an unconfirmed write.
    assert "confirm" not in manage_incident_schema.get("required", [])
    assert "confirm='approve'" in (tools["manage_incident"].description or "")


def test_call_tool_blocks_mutating_tool_without_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_server(monkeypatch, tmp_path)

    called = {"value": False}

    def should_not_run(_config, _auth_manager, _params):
        called["value"] = True
        return {"ok": True}

    server.tool_definitions["manage_incident"] = (
        should_not_run,
        EmptyParams,
        dict,
        "blocked",
        "raw_dict",
    )
    if "manage_incident" not in server.enabled_tool_names:
        server.enabled_tool_names.append("manage_incident")

    # Should raise error because confirm='approve' is missing
    with pytest.raises(ValueError, match="confirm='approve'"):
        asyncio.run(server._call_tool_impl("manage_incident", {}))

    assert called["value"] is False


def test_call_tool_push_confirm_miss_points_to_preview(monkeypatch: pytest.MonkeyPatch, tmp_path):
    # P0-2: a push confirm-miss must hand back the read-only preview step, never a
    # bare dead-end. confirm_publish satisfies G7; the standard confirm is still
    # missing, so the rejection must name diff_local_component — and not run.
    server = _build_server(monkeypatch, tmp_path)

    called = {"value": False}

    def should_not_run(_config, _auth_manager, _params):
        called["value"] = True
        return {"ok": True}

    server.tool_definitions["update_remote_from_local"] = (
        should_not_run,
        EmptyParams,
        dict,
        "blocked",
        "raw_dict",
    )
    if "update_remote_from_local" not in server.enabled_tool_names:
        server.enabled_tool_names.append("update_remote_from_local")

    with pytest.raises(ValueError, match="diff_local_component"):
        asyncio.run(
            server._call_tool_impl("update_remote_from_local", {"confirm_publish": "approve"})
        )

    assert called["value"] is False


def test_call_tool_allows_mutating_tool_with_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_server(monkeypatch, tmp_path)

    called = {"value": False}

    def should_run(_config, _auth_manager, _params):
        called["value"] = True
        return {"ok": True}

    server.tool_definitions["manage_incident"] = (
        should_run,
        EmptyParams,
        dict,
        "allowed-with-confirmation",
        "raw_dict",
    )
    if "manage_incident" not in server.enabled_tool_names:
        server.enabled_tool_names.append("manage_incident")

    # Should work with confirm='approve'
    asyncio.run(
        server._call_tool_impl(
            "manage_incident",
            {
                "confirm": "approve",
            },
        )
    )

    assert called["value"] is True


def test_call_tool_blocks_approve_tool_without_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_server(monkeypatch, tmp_path)

    with pytest.raises(ValueError, match="confirm='approve'"):
        asyncio.run(
            server._call_tool_impl(
                "manage_change", {"action": "approve", "change_id": "CHG0010001"}
            )
        )


def test_list_tools_caches_generated_schemas(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_server(monkeypatch, tmp_path)
    schema_calls = {"count": 0}

    class CountingParams(BaseModel):
        @classmethod
        def model_json_schema(cls, *args, **kwargs):
            schema_calls["count"] += 1
            return {"type": "object", "properties": {}}

    server.current_package_name = "approval_query_only"
    server.enabled_tool_names = ["counted_tool"]
    server.tool_definitions = {
        "counted_tool": (
            lambda _config, _auth_manager, _params: {},
            CountingParams,
            dict,
            "counted",
            "raw_dict",
        )
    }
    server._tool_list_cache = None

    first = asyncio.run(server._list_tools_impl())
    second = asyncio.run(server._list_tools_impl())

    assert any(isinstance(tool, types.Tool) and tool.name == "counted_tool" for tool in first)
    assert any(isinstance(tool, types.Tool) and tool.name == "counted_tool" for tool in second)
    assert schema_calls["count"] == 1


def _build_multi_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    test_allow_writes: bool = False,
) -> ServiceNowMCP:
    config_path = tmp_path / "tool_packages.yaml"
    config_path.write_text(
        "\n".join(
            [
                "none: []",
                "standard:",
                "  - sn_query",
                "platform_developer:",
                "  - sn_query",
                "  - update_foo",
            ]
        )
    )
    monkeypatch.setenv("TOOL_PACKAGE_CONFIG_PATH", str(config_path))
    # Tool surface is global now — set it once via MCP_TOOL_PACKAGE.
    monkeypatch.setenv("MCP_TOOL_PACKAGE", "platform_developer")
    monkeypatch.setenv("SERVICENOW_ACTIVE_INSTANCE", "dev")
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps(
            {
                "dev": {
                    "url": "https://dev.service-now.com",
                    "role": "development",
                    "allow_writes": True,
                },
                "test": {
                    "url": "https://test.service-now.com",
                    "role": "test",
                    "allow_writes": test_allow_writes,
                },
            }
        ),
    )
    monkeypatch.setattr(server_module, "TOOL_PACKAGE_CONFIG_PATH", str(config_path))
    return ServiceNowMCP(
        {
            "instance_url": "https://dev.service-now.com",
            "auth": {
                "type": "basic",
                "basic": {"username": "admin", "password": "password"},
            },
        }
    )


def test_multi_instance_helpers_are_listed(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)

    tools = asyncio.run(server._list_tools_impl())
    names = {tool.name for tool in tools}

    assert "list_instances" in names
    assert "compare_instances" in names
    assert server.current_package_name == "platform_developer"


def test_list_instances_reports_active_and_hosts(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)

    response = asyncio.run(server._call_tool_impl("list_instances", {}))
    payload = json.loads(response[0].text)

    assert payload["active_instance"] == "dev"
    assert payload["ordinary_tools_route_to"] == "dev"
    assert {item["alias"] for item in payload["instances"]} == {"dev", "test"}
    assert any(item["host"] == "test.service-now.com" for item in payload["instances"])
    assert "read_other_instance" in payload
    # Explicit per-instance auth state surfaced (no-network, deterministic).
    for item in payload["instances"]:
        assert item["auth_status"] in {
            "credentials",
            "session_cached",
            "no_session",
            "unknown",
        }


# ---------------------------------------------------------------------------
# instance= routing: read-only calls can target a non-active instance
# ---------------------------------------------------------------------------


def _register_recorder(server, tool_name: str):
    """Register a fake tool that records the config/auth it was dispatched with."""
    seen = {}

    def _impl(config, auth_manager, _params):
        seen["instance_url"] = config.instance_url
        seen["auth_manager"] = auth_manager
        return {"ok": True}

    server.tool_definitions[tool_name] = (_impl, EmptyParams, dict, "desc", "raw_dict")
    if tool_name not in server.enabled_tool_names:
        server.enabled_tool_names.append(tool_name)
    return seen


def test_instance_arg_routes_read_to_named_instance(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_recorder(server, "sn_query")

    asyncio.run(server._call_tool_impl("sn_query", {"instance": "test"}))

    assert seen["instance_url"] == "https://test.service-now.com"
    assert seen["auth_manager"] is server.instance_contexts["test"]["auth_manager"]


def test_no_instance_arg_uses_active(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_recorder(server, "sn_query")

    asyncio.run(server._call_tool_impl("sn_query", {}))

    assert seen["instance_url"] == "https://dev.service-now.com"
    assert seen["auth_manager"] is server.auth_manager


def test_instance_arg_unknown_alias_rejected(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    _register_recorder(server, "sn_query")

    with pytest.raises(ValueError, match="is not configured"):
        asyncio.run(server._call_tool_impl("sn_query", {"instance": "nope"}))


def test_cross_instance_write_without_confirm_instance_rejected(monkeypatch, tmp_path):
    # Active is "dev"; writing with instance="test" but NO confirm_instance is
    # blocked — the strong, target-naming approval is required.
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    seen = _register_recorder(server, "update_foo")

    with pytest.raises(ValueError, match="confirm_instance"):
        asyncio.run(
            server._call_tool_impl("update_foo", {"instance": "test", "confirm": "approve"})
        )
    assert seen == {}  # never executed


def test_cross_instance_evaluate_says_why_a_read_counts_as_a_write(monkeypatch, tmp_path):
    # inspect_debug_window is a read until evaluate is passed; the refusal must say
    # that, or "would write" reads as a mistake and the caller drops the read.
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    seen = _register_recorder(server, "inspect_debug_window")

    with pytest.raises(ValueError) as err:
        asyncio.run(
            server._call_tool_impl(
                "inspect_debug_window", {"instance": "test", "evaluate": "document.title"}
            )
        )
    assert "with evaluate counts as a write" in str(err.value)
    assert "confirm_instance='test'" in str(err.value)
    assert seen == {}


def test_a_plain_cross_instance_write_has_no_evaluate_note(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    _register_recorder(server, "update_foo")

    with pytest.raises(ValueError) as err:
        asyncio.run(server._call_tool_impl("update_foo", {"instance": "test"}))
    assert "counts as a write" not in str(err.value)


def test_cross_instance_write_to_read_only_target_rejected(monkeypatch, tmp_path):
    # Even with confirm_instance, a read-only (allow_writes=false) target is blocked.
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=False)
    seen = _register_recorder(server, "update_foo")

    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(
            server._call_tool_impl(
                "update_foo",
                {"instance": "test", "confirm_instance": "test", "confirm": "approve"},
            )
        )
    assert seen == {}


def test_cross_instance_write_authorized_routes_to_target(monkeypatch, tmp_path):
    # Active is "dev"; a single write to writable "test" with confirm_instance=test
    # routes to test, then the active instance is restored.
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    seen = _register_recorder(server, "update_foo")

    result = asyncio.run(
        server._call_tool_impl(
            "update_foo",
            {"instance": "test", "confirm_instance": "test", "confirm": "approve"},
        )
    )
    # Write executed against the TARGET (test), not the active (dev).
    assert seen["auth_manager"] is server.instance_contexts["test"]["auth_manager"]
    assert seen["instance_url"] == "https://test.service-now.com"
    # Echo makes the cross-instance target explicit.
    payload = json.loads(result[0].text)
    assert payload["instance_target"]["alias"] == "test"
    assert payload["instance_target"]["cross_instance"] is True
    # Active instance was restored — NOT left swapped on test.
    assert server.active_instance_alias == "dev"
    assert server.active_instance_meta.get("alias") == "dev"


def _switch_on(server, call):
    """Three separate named approvals: the first two are refused with the next question."""
    for asked in (1, 2):
        with pytest.raises(ValueError, match=f"Approval {asked}/3"):
            asyncio.run(server._call_tool_impl("act_in_debug_window", dict(call)))
    return asyncio.run(server._call_tool_impl("act_in_debug_window", dict(call)))


def test_a_read_only_instance_lets_the_debug_window_write_but_not_the_api(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    clicked = _register_recorder(server, "act_in_debug_window")
    api = _register_recorder(server, "update_foo")
    named = {"instance": "test", "confirm_instance": "test", "confirm": "approve"}

    _switch_on(server, named)
    assert clicked["instance_url"] == "https://test.service-now.com"

    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(server._call_tool_impl("update_foo", dict(named)))
    assert api == {}
    assert server.active_instance_alias == "dev"


def test_the_debug_window_must_name_the_read_only_instance(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    clicked = _register_recorder(server, "act_in_debug_window")

    with pytest.raises(ValueError, match="REAL DATA") as refused:
        asyncio.run(
            server._call_tool_impl(
                "act_in_debug_window", {"instance": "test", "confirm": "approve"}
            )
        )
    assert clicked == {}
    message = str(refused.value)
    assert "word for word" in message
    # The question comes as fixed text in every docs language, alias filled in.
    assert "[en] Write test data on test through the debug browser?" in message
    assert "[ko] 디버그 브라우저로 test에 테스트 데이터를 쓸까요?" in message
    for lang in ("ja", "zh", "es", "hi"):
        assert f"[{lang}] " in message
    assert "confirm_instance='test'" in message


def test_an_active_read_only_instance_needs_its_name_every_call(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    server.active_instance_meta.update({"allow_writes": False, "alias": "dev"})
    clicked = _register_recorder(server, "act_in_debug_window")

    with pytest.raises(ValueError, match="READ-ONLY"):
        asyncio.run(server._call_tool_impl("act_in_debug_window", {"confirm": "approve"}))
    assert clicked == {}

    _switch_on(server, {"confirm_instance": "dev", "confirm": "approve"})
    assert clicked["instance_url"] == "https://dev.service-now.com"


def test_three_yeses_switch_browser_writes_on_for_the_session(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    clicked = _register_recorder(server, "act_in_debug_window")
    _register_recorder(server, "update_foo")

    first = _switch_on(
        server, {"instance": "test", "confirm_instance": "test", "confirm": "approve"}
    )
    first_reply = json.loads(first[0].text)
    assert "WARNING" in first_reply["browser_writes_on"]
    # The call that flips the switch says so in fixed words, once.
    told = first_reply["browser_writes_unlocked"]["tell_user"]["test"]
    assert told["ko"] == (
        "test 인스턴스의 브라우저 쓰기 옵션이 일시 해제되었습니다. /mcp 전까지 유지되며, "
        "API 쓰기는 계속 막혀 있습니다."
    )
    assert set(told) == {"en", "ko", "ja", "zh", "es", "hi"}
    clicked.clear()

    later = asyncio.run(
        server._call_tool_impl("act_in_debug_window", {"instance": "test", "confirm": "approve"})
    )
    assert clicked["instance_url"] == "https://test.service-now.com"
    # Every call still says it, but after the first in one short line.
    assert json.loads(later[0].text)["browser_writes_on"] == "ON for test: real data, until /mcp."
    assert "browser_writes_unlocked" not in json.loads(later[0].text)

    # The switch is the window's only: the API still cannot write there.
    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(
            server._call_tool_impl(
                "update_foo",
                {"instance": "test", "confirm_instance": "test", "confirm": "approve"},
            )
        )


def test_write_naming_active_instance_is_accepted(monkeypatch, tmp_path):
    # instance="dev" equals the active instance, so the write is NOT a redirect —
    # accept it (no-op) and run against the active config instead of erroring.
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_recorder(server, "update_foo")

    asyncio.run(server._call_tool_impl("update_foo", {"instance": "dev", "confirm": "approve"}))

    assert seen["instance_url"] == "https://dev.service-now.com"
    assert seen["auth_manager"] is server.auth_manager


def test_instance_schema_advertised_on_reads_and_writes(monkeypatch, tmp_path):
    """A write may target a named instance, so its schema has to say so.

    `instance` was advertised on read tools only, on the reasoning that writes
    "only ever run against the active instance". The call handler does not agree:
    given `confirm_instance == instance` it routes one write to the named target,
    scopes the guards and the echo to it, and restores the active instance after.

    Withholding the field did not prevent cross-instance writes; it made them
    undiscoverable. A session read these definitions, concluded that promoting
    dev→test required editing config and restarting, and hand-assembled a deploy
    XML instead — the one thing CLAUDE.md says never to hand-assemble.
    """
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    # update_foo is enabled by the package but has no registered definition;
    # register one so it shows up in list_tools for the write-tool assertion.
    _register_recorder(server, "update_foo")

    tools = {t.name: t for t in asyncio.run(server._list_tools_impl())}

    read_props = tools["sn_query"].input_schema["properties"]
    assert read_props["instance"]["enum"] == ["dev", "test"]
    # A read cannot write, so the write approval must not appear on it.
    assert "confirm_instance" not in read_props

    write_props = tools["update_foo"].input_schema["properties"]
    assert write_props["instance"]["enum"] == ["dev", "test"]
    # ...and the approval the handler demands is advertised with it, so the
    # caller cannot learn its name only by being refused. It lists exactly the
    # targets the handler accepts: the active instance needs no approval.
    assert write_props["confirm_instance"]["enum"] == ["test"]
    assert write_props["confirm"]["enum"] == ["approve"]


def test_confirm_instance_absent_when_no_instance_can_take_a_write(monkeypatch, tmp_path):
    """Every non-active instance is read-only, so no cross-instance write exists.

    Advertising confirm_instance there listed targets the handler refuses
    whatever is passed — a path that does not exist, repeated on every write
    tool, every request. The route to a read-only instance is export_record_xml.
    """
    server = _build_multi_server(monkeypatch, tmp_path)  # test: allow_writes=False
    _register_recorder(server, "update_foo")

    tools = {t.name: t for t in asyncio.run(server._list_tools_impl())}
    write_props = tools["update_foo"].input_schema["properties"]

    assert write_props["instance"]["enum"] == ["dev", "test"]  # reads still route
    assert "confirm_instance" not in write_props
    assert write_props["confirm"]["enum"] == ["approve"]


def test_cross_instance_write_to_read_only_target_still_refused(monkeypatch, tmp_path):
    # The schema no longer offers the field; the handler's refusal is unchanged.
    server = _build_multi_server(monkeypatch, tmp_path)
    _register_recorder(server, "update_foo")

    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(
            server._call_tool_impl(
                "update_foo",
                {"instance": "test", "confirm_instance": "test", "confirm": "approve"},
            )
        )


def test_active_instance_allow_writes_blocks_mutating_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)
    server.active_instance_meta["allow_writes"] = False
    server.tool_definitions["update_foo"] = (
        lambda _config, _auth_manager, _params: {"ok": True},
        EmptyParams,
        dict,
        "test write",
        "raw_dict",
    )
    if "update_foo" not in server.enabled_tool_names:
        server.enabled_tool_names.append("update_foo")

    # Read-only active instance blocks the write, and the message explicitly
    # tells the LLM NOT to edit config/env to bypass (prevents the
    # "edit .mcp.json to flip allow_writes" flailing).
    with pytest.raises(ValueError, match="read-only") as exc_info:
        asyncio.run(server._call_tool_impl("update_foo", {"confirm": "approve"}))
    msg = str(exc_info.value)
    assert "allow_writes" in msg
    assert "Do NOT edit" in msg or "do NOT edit" in msg


def test_compare_instances_reports_changed_and_missing(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)

    def fake_query_page(config, _auth_manager, **_kwargs):
        if "dev" in config.instance_url:
            return (
                [
                    {"api_name": "x_app.A", "script": "return 1;  \n"},
                    {"api_name": "x_app.OnlyDev", "script": "dev"},
                ],
                2,
            )
        return (
            [
                {"api_name": "x_app.A", "script": "return 2;"},
                {"api_name": "x_app.OnlyTest", "script": "test"},
            ],
            2,
        )

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)

    result = server._compare_instances_impl(
        {
            "source": "dev",
            "target": "test",
            "table": "sys_script_include",
            "key_field": "api_name",
            "fields": "api_name,script",
        }
    )

    assert result["changed_count"] == 1
    assert result["only_in_source"] == ["x_app.OnlyDev"]
    assert result["only_in_target"] == ["x_app.OnlyTest"]
    assert result["changed"][0]["key"] == "x_app.A"


def test_compare_instances_keys_on_sys_id_when_the_query_names_sys_ids(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    one, two = "aaaa1111bbbb2222cccc3333dddd4444", "bbbb1111cccc2222dddd3333eeee4444"
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.sn_query_page",
        lambda config, _auth, **kw: ([{"sys_id": one, "name": "a"}], 1),
    )
    base = {"source": "dev", "target": "test", "table": "sp_widget", "fields": "name"}

    for query in (f"sys_id={one}", f"sys_idIN{one},{two}"):
        result = server._compare_instances_impl({**base, "query": query})
        assert result["key_field"] == "sys_id" and result["matched"] == 1

    for query in ("", "name=a", f"sys_id={one}^ORname=a"):
        with pytest.raises(ValueError, match="key_field is required"):
            server._compare_instances_impl({**base, "query": query})


def test_compare_instances_short_page_with_hidden_rows_is_not_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """Row ACLs drop rows from a page after the limit, so a short page with a
    larger server total is not the whole table — a hidden row must not be
    reported as "only in" the other instance."""
    server = _build_multi_server(monkeypatch, tmp_path)

    def fake_query_page(config, _auth_manager, **_kwargs):
        if "dev" in config.instance_url:
            return ([{"api_name": "x_app.A"}, {"api_name": "x_app.B"}], 2)
        return ([{"api_name": "x_app.A"}], 2)  # x_app.B exists but is hidden

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)

    result = server._compare_instances_impl(
        {
            "source": "dev",
            "target": "test",
            "table": "sys_script_include",
            "key_field": "api_name",
            "fields": "api_name",
        }
    )

    assert result["complete"] is False
    assert "ACL" in result["incomplete_because"]["test"]
    assert "only_in_source" not in result
    assert result["only_in_source_within_fetched"] == ["x_app.B"]


def test_compare_instances_ignores_session_language_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """display_value=all cells carry a label in each session's language; only the
    stored value may decide "changed"."""
    server = _build_multi_server(monkeypatch, tmp_path)

    def fake_query_page(config, _auth_manager, **_kwargs):
        if "dev" in config.instance_url:
            return (
                [
                    {
                        "api_name": "x_app.A",
                        "active": {"value": "true", "display_value": "예"},
                        "access": {"value": "public", "display_value": "모든 애플리케이션 범위"},
                    },
                    {
                        "api_name": "x_app.B",
                        "active": {"value": "false", "display_value": "아니오"},
                        "access": {"value": "public", "display_value": "모든 애플리케이션 범위"},
                    },
                ],
                2,
            )
        return (
            [
                {
                    "api_name": "x_app.A",
                    "active": {"value": "true", "display_value": "true"},
                    "access": {"value": "public", "display_value": "All application scopes"},
                },
                {
                    "api_name": "x_app.B",
                    "active": {"value": "true", "display_value": "true"},
                    "access": {"value": "public", "display_value": "All application scopes"},
                },
            ],
            2,
        )

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)

    result = server._compare_instances_impl(
        {
            "source": "dev",
            "target": "test",
            "table": "sys_script_include",
            "key_field": "api_name",
            "fields": "api_name,active,access",
            "output": "full",
        }
    )

    assert result["changed_count"] == 1
    item = result["changed"][0]
    assert item["key"] == "x_app.B"
    assert item["fields_changed"] == ["active"]


def test_compare_instances_leaves_the_same_log_trail_as_any_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
):
    """It returns before the generic path, which is where every other tool's
    arguments and result are logged — so a compare that failed left only its
    "Received" line, and nobody could tell what it compared or that it failed."""
    server = _build_multi_server(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.sn_query_page",
        lambda *_a, **_k: ([{"api_name": "x_app.A", "script": "1"}], 1),
    )
    args = {
        "source": "dev",
        "target": "test",
        "table": "sys_script_include",
        "key_field": "api_name",
        "fields": "api_name,script",
    }

    with caplog.at_level(logging.DEBUG, logger="servicenow_mcp.server"):
        asyncio.run(server._call_tool_impl("compare_instances", args))

    assert "Parsed arguments for tool 'compare_instances'" in caplog.text
    assert "sys_script_include" in caplog.text
    assert "Serialized value for tool 'compare_instances'" in caplog.text


def test_a_failed_compare_instances_is_logged_and_still_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
):
    server = _build_multi_server(monkeypatch, tmp_path)

    def boom(*_a, **_k):
        raise ValueError("LOGIN_CANCELLED_BY_USER (dev)")

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", boom)

    with caplog.at_level(logging.WARNING, logger="servicenow_mcp.server"):
        with pytest.raises(ValueError, match="LOGIN_CANCELLED_BY_USER"):
            asyncio.run(
                server._call_tool_impl(
                    "compare_instances",
                    {
                        "source": "dev",
                        "target": "test",
                        "table": "sys_script_include",
                        "key_field": "api_name",
                        "fields": "api_name,script",
                    },
                )
            )

    assert "Tool 'compare_instances' failed: LOGIN_CANCELLED_BY_USER" in caplog.text


def _build_browser_default_server(
    monkeypatch, tmp_path, *, entries=None, active="dev", keep_global_cred_env=False
):
    """Multi-instance server on the global browser default.

    Default topology: dev/test bare (browser SSO) + prod with its own basic
    creds. Pass ``entries`` to vary the instance map — the ONE fixture for all
    env-reference / broken-entry scenarios; don't re-inline this setup.

    Global credential env is CLEARED by default: profiles legitimately inherit
    SERVICENOW_USERNAME/PASSWORD (v1.18.41), so ambient values — CI exports
    test_user/test_password — would leak into every bare profile and make
    these assertions environment-dependent. Inheritance tests opt in with
    ``keep_global_cred_env=True`` and set the env themselves."""
    if not keep_global_cred_env:
        monkeypatch.delenv("SERVICENOW_USERNAME", raising=False)
        monkeypatch.delenv("SERVICENOW_PASSWORD", raising=False)
    if entries is None:
        entries = {
            "dev": {"url": "https://dev.service-now.com", "allow_writes": True},
            "test": {"url": "https://test.service-now.com", "allow_writes": True},
            "prod": {
                "url": "https://prod.service-now.com",
                "allow_writes": False,
                "username": "svc_prod",
                "password": "pw",
            },
        }
    config_path = tmp_path / "tool_packages.yaml"
    config_path.write_text("none: []\nstandard:\n  - sn_query\n")
    monkeypatch.setenv("TOOL_PACKAGE_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("MCP_TOOL_PACKAGE", "standard")
    monkeypatch.setenv("SERVICENOW_ACTIVE_INSTANCE", active)
    monkeypatch.setenv("SERVICENOW_INSTANCE_CONFIG", json.dumps(entries))
    monkeypatch.setattr(server_module, "TOOL_PACKAGE_CONFIG_PATH", str(config_path))
    return ServiceNowMCP(
        {
            "instance_url": entries[active].get("url", "https://dev.service-now.com"),
            "auth": {"type": "browser", "browser": {"headless": True}},
        }
    )


def test_instance_with_creds_stays_browser_creds_pick_who(monkeypatch, tmp_path):
    # Per-profile creds select WHO (prefill + declared owner for G10), never
    # the auth type: prod with bare username+password stays on the browser
    # default — the old silent basic downgrade broke MFA/SSO instances.
    from servicenow_mcp.utils.config import AuthType

    server = _build_browser_default_server(monkeypatch, tmp_path)

    # Bare instances keep the global browser (headless) default.
    assert server.instance_contexts["dev"]["config"].auth.type == AuthType.BROWSER
    assert server.instance_contexts["test"]["config"].auth.type == AuthType.BROWSER
    prod_auth = server.instance_contexts["prod"]["config"].auth
    assert prod_auth.type == AuthType.BROWSER
    assert prod_auth.browser.username == "svc_prod"
    assert prod_auth.browser.password == "pw"
    # prod's own auth_manager targets prod with those creds.
    assert server.instance_contexts["prod"]["auth_manager"].instance_url == (
        "https://prod.service-now.com"
    )


def test_list_instances_shows_auth_type_and_user_per_profile(monkeypatch, tmp_path):
    server = _build_browser_default_server(monkeypatch, tmp_path)

    out = server._list_instances_impl()
    by_alias = {i["alias"]: i for i in out["instances"]}

    # dev/test: browser SSO, no configured user → labelled 'sso'.
    assert by_alias["dev"]["auth_type"] == "browser"
    assert by_alias["dev"]["user"] == "sso"
    assert by_alias["test"]["auth_type"] == "browser"
    # prod: creds declare the profile owner; auth stays browser.
    assert by_alias["prod"]["auth_type"] == "browser"
    assert by_alias["prod"]["user"] == "svc_prod"
    # write permission per profile still surfaced.
    assert by_alias["dev"]["allow_writes"] is True
    assert by_alias["prod"]["allow_writes"] is False


def test_list_instances_shows_global_env_user_when_inherited(monkeypatch, tmp_path):
    # With global creds in the env (the v1.18.41 inheritance), bare browser
    # profiles carry that identity — and list_instances shows it instead of
    # 'sso'. This is the exact shape CI runs under (test_user exported).
    server = _build_browser_default_server(monkeypatch, tmp_path)
    monkeypatch.setenv("SERVICENOW_USERNAME", "global_a")
    monkeypatch.setenv("SERVICENOW_PASSWORD", "global_pw")
    server_inherited = _build_browser_default_server(
        monkeypatch, tmp_path, keep_global_cred_env=True
    )

    bare = {i["alias"]: i for i in server._list_instances_impl()["instances"]}
    inherited = {i["alias"]: i for i in server_inherited._list_instances_impl()["instances"]}

    assert bare["dev"]["user"] == "sso"
    assert inherited["dev"]["user"] == "global_a"
    # A profile with its own creds is unaffected by the globals.
    assert inherited["prod"]["user"] == "svc_prod"


def test_scaffold_page_treated_as_write_by_dispatch(monkeypatch, tmp_path):
    # Scaffolding creates a page + rows + widget instances. It must be classified
    # a WRITE: naming a non-active instance without confirm_instance is rejected,
    # never routed as a read.
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=True)
    seen = _register_recorder(server, "manage_portal_layout")

    with pytest.raises(ValueError, match="confirm_instance"):
        asyncio.run(
            server._call_tool_impl(
                "manage_portal_layout",
                {"action": "scaffold", "instance": "test", "confirm": "approve"},
            )
        )
    assert seen == {}  # never executed


def _entries_with_prod(prod_entry):
    return {
        "dev": {"url": "https://dev.service-now.com", "allow_writes": True},
        "prod": {"url": "https://prod.service-now.com", **prod_entry},
    }


def test_instance_entry_env_reference_resolved_for_credentials(monkeypatch, tmp_path):
    # ${ENV} indirection must work for per-instance credentials too — otherwise
    # named instances force plaintext passwords into SERVICENOW_INSTANCE_CONFIG.
    from servicenow_mcp.utils.config import AuthType

    monkeypatch.setenv("TEST_SN_PROD_PW", "real-secret")
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        # Explicit basic: the strict (required) credential path. Bare creds
        # without auth_type stay browser, where creds are optional prefill.
        entries=_entries_with_prod(
            {"auth_type": "basic", "username": "svc_prod", "password": "${TEST_SN_PROD_PW}"}
        ),
    )

    prod_auth = server.instance_contexts["prod"]["config"].auth
    assert prod_auth.type == AuthType.BASIC
    assert prod_auth.basic.password == "real-secret"  # resolved, not the literal


def test_broken_instance_entry_does_not_kill_startup(monkeypatch, tmp_path):
    # The Playwright lesson applied to instance config: prod referencing an
    # UNSET env var must not prevent the server from serving dev/test.
    monkeypatch.delenv("NOPE_UNSET_PW", raising=False)
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        entries=_entries_with_prod(
            {"auth_type": "basic", "username": "svc_prod", "password": "${NOPE_UNSET_PW}"}
        ),
    )

    # dev still fully usable.
    assert "config" in server.instance_contexts["dev"]
    # prod is visibly broken, with the reason.
    out = server._list_instances_impl()
    prod = next(i for i in out["instances"] if i["alias"] == "prod")
    assert prod["auth_status"] == "config_error"
    assert "NOPE_UNSET_PW" in prod["config_error"]
    # Targeting prod raises a precise, actionable error (not a KeyError).
    seen = _register_recorder(server, "sn_query")
    with pytest.raises(ValueError, match="unusable"):
        asyncio.run(server._call_tool_impl("sn_query", {"instance": "prod"}))
    assert seen == {}


def test_partial_env_reference_is_rejected_not_used_literally(monkeypatch, tmp_path):
    # "${VAULT}_prod" doesn't full-match the placeholder grammar; using it as
    # the literal password would be a silent mis-auth — must be rejected loudly.
    monkeypatch.setenv("VAULT", "whatever")
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        entries=_entries_with_prod(
            {"auth_type": "basic", "username": "svc_prod", "password": "${VAULT}_prod"}
        ),
    )
    prod = next(i for i in server._list_instances_impl()["instances"] if i["alias"] == "prod")
    assert prod["auth_status"] == "config_error"
    assert "partial" in prod["config_error"]


def test_browser_optional_cred_placeholder_does_not_disable_instance(monkeypatch, tmp_path):
    # Browser SSO creds are optional prefill: a stale unset ${ENV} there must
    # NOT take down the instance — warn, drop the field, keep SSO working.
    monkeypatch.delenv("STALE_SSO_PW", raising=False)
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        entries=_entries_with_prod({"auth_type": "browser", "password": "${STALE_SSO_PW}"}),
    )
    prod_ctx = server.instance_contexts["prod"]
    assert "config" in prod_ctx  # usable, not config_error
    assert prod_ctx["config"].auth.browser.password is None  # field dropped


def test_oauth_token_url_env_reference_resolved(monkeypatch, tmp_path):
    # Non-credential auth fields resolve ${ENV} too — a literal "${SN_TOKEN_URL}"
    # would silently break the token request.
    monkeypatch.setenv("SN_TOKEN_URL", "https://prod.service-now.com/oauth_token.do")
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        entries=_entries_with_prod(
            {
                "auth_type": "oauth",
                "client_id": "cid",
                "client_secret": "cs",
                "username": "svc",
                "password": "pw",
                "token_url": "${SN_TOKEN_URL}",
            }
        ),
    )
    prod_auth = server.instance_contexts["prod"]["config"].auth
    assert prod_auth.oauth.token_url == "https://prod.service-now.com/oauth_token.do"


def test_broken_active_instance_fails_closed(monkeypatch, tmp_path):
    # If the ACTIVE alias itself is a definition-less config_error entry, the
    # write gate must fail CLOSED (allow_writes False), never fall through to
    # the permissive legacy default.
    server = _build_browser_default_server(
        monkeypatch,
        tmp_path,
        entries={
            "dev": {"allow_writes": True},  # no url → build_instance_definition fails
            "test": {"url": "https://test.service-now.com"},
        },
        active="dev",
    )
    assert "config_error" in server.instance_contexts["dev"]
    meta = server.active_instance_meta
    assert meta["allow_writes"] is False  # fail closed
    # A write with no instance= arg is blocked by the read-only gate.
    seen = _register_recorder(server, "update_foo")
    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(server._call_tool_impl("update_foo", {"confirm": "approve"}))
    assert seen == {}


def test_flow_publish_reachable_end_to_end_via_guards(monkeypatch, tmp_path):
    # Pins issue #66 (first seen on Flow Designer publish): a publish-class call
    # was UNREACHABLE — the tool-local confirm collided with the stripped server
    # confirm field. Approval is deterministic: server confirm='approve' + G7
    # confirm_publish='approve' → the tool runs.
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_recorder(server, "manage_changeset")

    # With BOTH approvals the publish-class call reaches the tool body.
    asyncio.run(
        server._call_tool_impl(
            "manage_changeset",
            {
                "action": "commit",
                "changeset_id": "c1",
                "confirm": "approve",
                "confirm_publish": "approve",
            },
        )
    )
    assert seen.get("instance_url") == "https://dev.service-now.com"


def test_flow_publish_blocked_without_confirm_publish(monkeypatch, tmp_path):
    # G7 covers publish: confirm alone is not enough, the publish-class extra
    # gate must fire so publish can't run on a bare confirm='approve'.
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_recorder(server, "manage_changeset")

    with pytest.raises(ValueError, match="G7"):
        asyncio.run(
            server._call_tool_impl(
                "manage_changeset",
                {"action": "commit", "changeset_id": "c1", "confirm": "approve"},
            )
        )
    assert seen == {}


def test_compare_instances_full_shows_a_difference_deep_in_a_long_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """output=full used to show the first 1,200 chars of each side — nothing at
    all when two long bodies part ways deep inside. It is a line diff now."""
    server = _build_multi_server(monkeypatch, tmp_path)
    shared = "\n".join(f"line {i}" for i in range(3000))

    def fake_query_page(config, _auth_manager, **_kwargs):
        tail = "dev tail" if "dev" in config.instance_url else "test tail"
        row = {
            "sys_id": {"value": "aaaa1111bbbb2222cccc3333dddd4444"},
            "script": {"value": shared + "\n" + tail},
        }
        return ([row], 1)

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)

    result = server._compare_instances_impl(
        {
            "source": "dev",
            "target": "test",
            "table": "sp_widget",
            "key_field": "sys_id",
            "fields": "sys_id,script",
            "output": "full",
        }
    )

    diff = result["changed"][0]["diffs"]["script"]
    assert "-test tail" in diff["diff"] and "+dev tail" in diff["diff"]
    assert (diff["lines_added"], diff["lines_removed"], diff["hunks_total"]) == (1, 1, 1)


def _cmp_args(**extra):
    base = {
        "source": "dev",
        "target": "test",
        "table": "sys_script_include",
        "key_field": "name",
        "fields": "name,script",
    }
    base.update(extra)
    return base


def _scoped(name, script, scope):
    return {"name": name, "script": script, "sys_scope": {"value": scope, "display_value": scope}}


def test_compare_instances_same_name_in_other_scope_is_not_the_same_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)

    def fake(config, _auth, **_kw):
        scope = "x_app_one" if "dev" in config.instance_url else "x_app_two"
        return ([_scoped("Util", "a" if "dev" in config.instance_url else "b", scope)], 1)

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake)
    result = server._compare_instances_impl(_cmp_args())

    assert result["scope_checked"] is True
    assert result["matched"] == 0 and result["changed_count"] == 0
    assert result["cross_scope_name_matches"] == [
        {"key": "Util", "source_scopes": ["x_app_one"], "target_scopes": ["x_app_two"]}
    ]
    assert result["only_in_source"] == [] and result["only_in_target"] == []


def test_compare_instances_says_when_scope_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.sn_query_page",
        lambda *_a, **_k: ([{"name": "A", "script": "x"}], 1),
    )
    assert server._compare_instances_impl(_cmp_args())["scope_checked"] is False


def test_compare_instances_duplicate_keys_are_listed_and_excluded(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)

    def fake(config, _auth, **_kw):
        if "dev" in config.instance_url:
            return ([{"name": "D", "script": "1"}, {"name": "D", "script": "2"}], 2)
        return ([{"name": "D", "script": "3"}], 1)

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake)
    result = server._compare_instances_impl(_cmp_args())

    assert result["duplicate_keys"]["source"] == {"D": 2}
    assert result["matched"] == 0 and result["changed_count"] == 0
    assert result["only_in_target"] == []


def test_compare_instances_cut_fetch_is_not_complete_and_only_in_is_not_a_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = {}

    def fake(config, _auth, **kw):
        seen["orderby"] = kw.get("orderby")
        if "dev" in config.instance_url:
            return ([{"name": "A", "script": "x"}, {"name": "B", "script": "x"}], 50)
        return ([{"name": "A", "script": "x"}, {"name": "C", "script": "x"}], 2)

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake)
    result = server._compare_instances_impl(_cmp_args(limit=2))

    assert seen["orderby"] == "name"
    assert result["complete"] is False
    assert (result["source_total"], result["target_total"]) == (50, 2)
    assert "only_in_source" not in result and "only_in_source_count" not in result
    assert result["only_in_source_within_fetched"] == ["B"]
    assert "only_in_unreliable_because" in result


def test_compare_instances_drops_the_query_cache_first(monkeypatch: pytest.MonkeyPatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    dropped = []
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.invalidate_query_cache",
        lambda **kw: dropped.append(kw),
    )
    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", lambda *_a, **_k: ([], 0))
    server._compare_instances_impl(_cmp_args())
    assert dropped == [{"table": "sys_script_include"}]


def test_compare_instances_refuses_a_query_naming_an_unknown_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    server = _build_multi_server(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api._field_check",
        lambda *_a, **_k: ({"success": False, "error": "unknown_query_fields"}, False),
    )
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.sn_query_page",
        lambda *_a, **_k: pytest.fail("must not fetch"),
    )
    result = server._compare_instances_impl(_cmp_args(query="nopeLIKEx"))
    assert result["error"] == "unknown_query_fields"


class _PathParams(BaseModel):
    path: str = ""


def _register_path_recorder(server, tool_name: str):
    seen = {}

    def _impl(config, auth_manager, params):
        seen["instance_url"] = config.instance_url
        return {"ok": True}

    server.tool_definitions[tool_name] = (_impl, _PathParams, dict, "desc", "raw_dict")
    if tool_name not in server.enabled_tool_names:
        server.enabled_tool_names.append(tool_name)
    return seen


def _tree_from(tmp_path, origin_url):
    root = tmp_path / "temp" / "x_myapp"
    (root / "sp_widget" / "w").mkdir(parents=True)
    (root / "_manifest.json").write_text(json.dumps({"instance": origin_url, "scope": "x_myapp"}))
    return root / "sp_widget" / "w"


def test_diff_of_another_instances_copy_reads_from_its_origin(monkeypatch, tmp_path):
    """No more "retry with instance='test'": the tree says where it came from."""
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_path_recorder(server, "diff_local_component")
    path = _tree_from(tmp_path, "https://test.service-now.com")

    result = asyncio.run(server._call_tool_impl("diff_local_component", {"path": str(path)}))

    assert seen["instance_url"] == "https://test.service-now.com"
    assert "auto_routed" in result[0].text


def test_diff_honours_an_explicit_instance_and_cross_instance(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_path_recorder(server, "diff_local_component")
    path = _tree_from(tmp_path, "https://test.service-now.com")

    asyncio.run(
        server._call_tool_impl("diff_local_component", {"path": str(path), "instance": "dev"})
    )
    assert seen["instance_url"] == "https://dev.service-now.com"


def test_diff_of_an_active_instance_copy_is_not_rerouted(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_path_recorder(server, "diff_local_component")
    path = _tree_from(tmp_path, "https://dev.service-now.com")

    result = asyncio.run(server._call_tool_impl("diff_local_component", {"path": str(path)}))
    assert seen["instance_url"] == "https://dev.service-now.com"
    assert "auto_routed" not in result[0].text


def test_a_push_is_never_auto_routed(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    path = _tree_from(tmp_path, "https://test.service-now.com")
    assert server._auto_route_diff_to_origin("update_remote_from_local", {"path": str(path)}) == ""


class _DryRunParams(BaseModel):
    action: str = "update"
    dry_run: bool = False


def _register_writer(server, name, params_model):
    sent = []

    def _impl(_config, auth_manager, _params):
        auth_manager.make_request(
            "PATCH", "https://dev.service-now.com/api/now/table/x/1", json={"a": 1}
        )
        sent.append("PATCH")
        return {"success": True}

    server.tool_definitions[name] = (_impl, params_model, dict, "desc", "raw_dict")
    if name not in server.enabled_tool_names:
        server.enabled_tool_names.append(name)
    return sent


def test_a_dry_run_preview_needs_no_confirm_and_writes_nothing(monkeypatch, tmp_path):
    server = _build_server(monkeypatch, tmp_path)
    sent = _register_writer(server, "manage_incident", _DryRunParams)

    blocks = asyncio.run(server._call_tool_impl("manage_incident", {"dry_run": True}))

    out = json.loads(blocks[0].text)
    assert out["dry_run"] is True and out["would_send"]["method"] == "PATCH"
    assert sent == []


def test_a_dry_run_preview_skips_the_post_confirm_write_guards(monkeypatch, tmp_path):
    # G11 asked "which update set?" before a scaffold dry_run could show what it
    # would create. Those guards decide whether a WRITE may land; a preview lands
    # nothing. A real confirmed write still meets them.
    import servicenow_mcp.policies as policies

    calls = []
    monkeypatch.setattr(policies, "run_post_confirm_guards", lambda *a, **k: calls.append(a[1]))
    server = _build_server(monkeypatch, tmp_path)
    sent = _register_writer(server, "manage_incident", _DryRunParams)

    asyncio.run(server._call_tool_impl("manage_incident", {"dry_run": True, "confirm": "approve"}))
    assert calls == [] and sent == []

    # The confirmed write itself is not the point here (the stub would go to the
    # network); that the guards were consulted for it is.
    try:
        asyncio.run(server._call_tool_impl("manage_incident", {"confirm": "approve"}))
    except Exception:
        pass
    assert calls == ["manage_incident"]


def test_a_commit_preview_needs_no_publish_approval_but_the_commit_does(monkeypatch, tmp_path):
    # `commit dry_run=true` was refused by G7 thirty times in the logs: the preview
    # the refusal told the caller to look at could not be taken without the approval.
    server = _build_server(monkeypatch, tmp_path)
    sent = _register_writer(server, "manage_changeset", _DryRunParams)

    blocks = asyncio.run(
        server._call_tool_impl("manage_changeset", {"action": "commit", "dry_run": True})
    )
    assert json.loads(blocks[0].text)["dry_run"] is True
    assert sent == []

    with pytest.raises(ValueError, match="G7"):
        asyncio.run(
            server._call_tool_impl("manage_changeset", {"action": "commit", "confirm": "approve"})
        )
    assert sent == []


def test_dry_run_on_a_tool_without_the_field_still_needs_confirm(monkeypatch, tmp_path):
    # The argument would be dropped by validation and the write would go out.
    server = _build_server(monkeypatch, tmp_path)
    sent = _register_writer(server, "manage_incident", EmptyParams)

    with pytest.raises(ValueError, match="confirm='approve'"):
        asyncio.run(server._call_tool_impl("manage_incident", {"dry_run": True}))
    assert sent == []


class _ConfirmSetParams(BaseModel):
    confirm_update_set: str | None = None


@pytest.mark.parametrize(
    "version,approved,allowed", [(7, True, True), (6, True, False), (7, False, False)]
)
def test_record_version_precondition_through_dispatch(
    monkeypatch, tmp_path, version, approved, allowed
):
    from unittest.mock import Mock

    from servicenow_mcp.policies import write_guards

    server = _build_server(monkeypatch, tmp_path)

    class IncidentCommentParams(BaseModel):
        model_config = {"extra": "forbid"}
        action: str
        incident_id: str
        comment: str

    seen = []

    def record_comment(_config, _auth_manager, params):
        seen.append(params.model_dump())
        return {"success": True}

    server.tool_definitions["manage_incident"] = (
        record_comment,
        IncidentCommentParams,
        dict,
        "comment test",
        "raw_dict",
    )
    audit_read = Mock(return_value=({"sys_mod_count": "7"}, None))
    monkeypatch.setattr(write_guards, "_fetch_record_audit", audit_read)
    monkeypatch.setattr(
        server.auth_manager,
        "make_request",
        Mock(side_effect=AssertionError("No live HTTP in test")),
    )
    arguments = {
        "action": "comment",
        "incident_id": "INC001",
        "comment": "synthetic",
        "base_mod_count": version,
    }
    if approved:
        arguments["confirm"] = "approve"

    if allowed:
        asyncio.run(server._call_tool_impl("manage_incident", arguments))
        assert seen == [{"action": "comment", "incident_id": "INC001", "comment": "synthetic"}]
    else:
        with pytest.raises(ValueError, match="Record version changed|confirm"):
            asyncio.run(server._call_tool_impl("manage_incident", arguments))
        assert seen == []
    assert audit_read.call_count == int(approved)


def test_confirm_update_set_reaches_a_tool_that_declares_it(monkeypatch, tmp_path):
    """The per-record gate in manage_portal_component reads confirm_update_set
    itself. The server used to strip it as a G11-only field before dispatch, so
    the tool always saw None and refused every confirmed retry."""
    import servicenow_mcp.policies as policies

    monkeypatch.setattr(policies, "run_write_guards", lambda *a, **k: None)
    monkeypatch.setattr(policies, "run_post_confirm_guards", lambda *a, **k: None)
    server = _build_server(monkeypatch, tmp_path)
    seen = {}

    def _impl(_config, _auth, params):
        seen["value"] = params.confirm_update_set
        return {"ok": True}

    for tool, model in (("manage_incident", _ConfirmSetParams), ("manage_change", EmptyParams)):
        server.tool_definitions[tool] = (_impl, model, dict, "desc", "raw_dict")
        if tool not in server.enabled_tool_names:
            server.enabled_tool_names.append(tool)

    asyncio.run(
        server._call_tool_impl(
            "manage_incident", {"confirm": "approve", "confirm_update_set": "approve"}
        )
    )
    assert seen["value"] == "approve"

    # A tool that does not declare it still never sees it (no extra-field error).
    seen.clear()
    server.tool_definitions["manage_change"] = (
        lambda *_a: seen.setdefault("ran", True) and {"ok": True},
        EmptyParams,
        dict,
        "desc",
        "raw_dict",
    )
    asyncio.run(
        server._call_tool_impl(
            "manage_change", {"confirm": "approve", "confirm_update_set": "approve"}
        )
    )
    assert seen == {"ran": True}


def test_each_browser_write_question_and_the_notice_exist_in_every_language():
    from servicenow_mcp.utils import browser_write_text as text

    for entry in (*text.QUESTIONS, text.UNLOCKED):
        assert set(entry) == set(text.LANGS)
        for line in text.localized(entry, "qa").values():
            assert "qa" in line and "{" not in line
    # The person answers with the alias, so every question asks for it.
    for question in text.QUESTIONS:
        for line in text.localized(question, "qa").values():
            assert any(quoted in line for quoted in ('"qa"', "「qa」", "“qa”"))


class _BatchParams(BaseModel):
    action: str
    dry_run: bool = False


def _register_batch_tool(server):
    seen = {}

    def _impl(config, auth_manager, params):
        seen["instance_url"] = config.instance_url
        seen["action"] = params.action
        return {"ok": True}

    server.tool_definitions["manage_changeset"] = (_impl, _BatchParams, dict, "desc", "raw_dict")
    if "manage_changeset" not in server.enabled_tool_names:
        server.enabled_tool_names.append("manage_changeset")
    return seen


def _batch_call(server, **arguments):
    return asyncio.run(server._call_tool_impl("manage_changeset", dict(arguments)))


def test_grouping_update_sets_on_a_read_only_instance_asks_the_owner(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=False)
    seen = _register_batch_tool(server)

    with pytest.raises(ValueError) as err:
        _batch_call(server, action="set_parent", instance="test", confirm="approve")
    assert "confirm_instance='test'" in str(err.value) and "dry_run=true" in str(err.value)
    assert seen == {}


def test_the_preview_runs_on_a_read_only_instance_without_approval(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=False)
    seen = _register_batch_tool(server)

    _batch_call(server, action="set_parent", instance="test", dry_run=True)
    assert seen["instance_url"] == "https://test.service-now.com"


@pytest.mark.parametrize("action", ["create", "set_parent"])
def test_naming_the_read_only_instance_lets_that_one_call_through(monkeypatch, tmp_path, action):
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=False)
    seen = _register_batch_tool(server)

    _batch_call(server, action=action, instance="test", confirm_instance="test", confirm="approve")
    assert seen == {"instance_url": "https://test.service-now.com", "action": action}
    # Nothing is remembered: the next call is asked again.
    with pytest.raises(ValueError, match="READ-ONLY"):
        _batch_call(server, action=action, instance="test", confirm="approve")


@pytest.mark.parametrize("action", ["update", "commit", "move_file", "remove_file"])
def test_every_other_update_set_write_stays_refused_there(monkeypatch, tmp_path, action):
    server = _build_multi_server(monkeypatch, tmp_path, test_allow_writes=False)
    seen = _register_batch_tool(server)

    with pytest.raises(ValueError, match="read-only"):
        _batch_call(
            server,
            action=action,
            instance="test",
            confirm_instance="test",
            confirm="approve",
            confirm_publish="approve",
        )
    assert seen == {}


def test_the_active_read_only_instance_takes_the_same_approval(monkeypatch, tmp_path):
    server = _build_multi_server(monkeypatch, tmp_path)
    seen = _register_batch_tool(server)
    server.active_instance_meta = {**server.active_instance_meta, "allow_writes": False}

    with pytest.raises(ValueError, match="confirm_instance='dev'"):
        _batch_call(server, action="set_parent", confirm="approve")
    with pytest.raises(ValueError, match="read-only"):
        _batch_call(server, action="update", confirm_instance="dev", confirm="approve")
    assert seen == {}
    _batch_call(server, action="set_parent", confirm_instance="dev", confirm="approve")
    assert seen["action"] == "set_parent"
