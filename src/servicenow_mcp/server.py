"""
ServiceNow MCP Server

This module provides the main implementation of the ServiceNow MCP server.
"""

import base64
import contextlib
import contextvars
import difflib
import logging
import os
import re
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

import anyio
import anyio.from_thread
import anyio.to_thread
import jsonschema
import mcp.types as types
import yaml
from mcp.server.lowlevel import Server
from pydantic import ValidationError

from servicenow_mcp.auth._login_call_scope import login_call_scope
from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.resources.attachment_resources import (
    AttachmentResourceError,
    AttachmentResourceStore,
    AttachmentResourceTooLarge,
    is_attachment_resource_uri,
)
from servicenow_mcp.resources.skill_resources import build_tool_to_skills_map, load_skills
from servicenow_mcp.tools.sync_tools import set_instance_resolver
from servicenow_mcp.utils import browser_write_text, json_fast, stored_value_check
from servicenow_mcp.utils.chromium import check_chromium_install_hint
from servicenow_mcp.utils.config import (
    ApiKeyConfig,
    AuthConfig,
    AuthType,
    BasicAuthConfig,
    BrowserAuthConfig,
    OAuthConfig,
    ServerConfig,
)
from servicenow_mcp.utils.dry_run_guard import run_with_dry_run_guard
from servicenow_mcp.utils.instances import (
    ACTIVE_INSTANCE_ENV,
    INSTANCE_CONFIG_ENV,
    build_instance_definition,
    coerce_bool,
    has_env_reference,
    load_instance_config_env,
    looks_like_unfilled_placeholder,
    resolve_auth_type,
    resolve_env_reference,
    safe_instance_url,
    select_active_alias,
    split_sso_auth_type,
    sso_locator_url,
)
from servicenow_mcp.utils.progress import use_progress_emitter
from servicenow_mcp.utils.response_budget import enforce_response_budget, get_response_budget
from servicenow_mcp.utils.state_dir import register_state_dir
from servicenow_mcp.utils.text_diff import paged_diff
from servicenow_mcp.utils.tool_utils import get_tool_definitions
from servicenow_mcp.utils.write_journal import record_write
from servicenow_mcp.version import get_version

logger = logging.getLogger(__name__)

# A query that is nothing but sys_ids: the records are already named by their key.
_SYS_ID_QUERY = re.compile(r"sys_id(?:=|IN)[0-9a-f]{32}(?:,[0-9a-f]{32})*")

FastMCP = Server

# The in-flight request's context for the code under the tools/call handler.
# mcp 1.x exposed it as `Server.request_context`; 2.x hands it to the handler
# as an argument instead, and the progress bridge sits several calls below the
# handler. Each request runs in its own task, so a ContextVar is per request.
_REQUEST_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "servicenow_mcp_request_ctx", default=None
)


def _tool_error_result(message: str) -> types.CallToolResult:
    """A failed tool call as a tool RESULT, the shape mcp 1.x produced.

    1.x's `call_tool` decorator turned every exception into this; 2.x passes a
    raised exception through as a JSON-RPC error, which clients show to the
    model differently (or not at all). Keep the 1.x contract.
    """
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        is_error=True,
    )


# Tools heavy enough that streaming mid-call progress is worth a worker thread.
# MUST be pure data tools — NEVER browser/auth tools, which have to run on the
# event-loop thread (Playwright requires the thread that created its loop). The
# whitelist is the hard guarantee behind that invariant; see CLAUDE.md's note on
# why asyncio.to_thread() was removed for the default dispatch path.
# download_app_sources already runs these two as sub-steps on the worker thread,
# so streaming them when invoked directly adds no new thread-safety risk.
PROGRESS_STREAMING_TOOLS = frozenset(
    {
        "download_app_sources",
        "download_server_sources",
        "download_portal_sources",
        "audit_local_sources",
    }
)

# Deprecated tool name -> current name. Routed at call time but NOT advertised in
# list_tools, so an old name keeps working without cluttering the tool surface.
_DEPRECATED_TOOL_ALIASES = {"download_sources": "download_server_sources"}


def _journal_username(config: ServerConfig) -> str:
    """Best-effort identity for the write journal — config-derived only.

    Never a network lookup: journaling must add zero latency to a write. For
    browser/SSO auth without a configured username this stays empty; the
    journal's instance+timestamp still anchor the event to the session logs.
    """
    auth = config.auth
    auth_type = getattr(auth.type, "value", str(auth.type))
    if auth_type == "basic" and auth.basic:
        return auth.basic.username or ""
    if auth_type == "oauth" and auth.oauth:
        return auth.oauth.username or ""
    if auth_type == "browser" and auth.browser:
        return auth.browser.username or ""
    return ""


def _should_stream_progress(name: str, progress_token: Optional[Union[str, int]]) -> bool:
    """Stream progress only when the client subscribed (token present) AND the
    tool is a whitelisted heavy data tool. Everything else keeps the legacy
    synchronous on-loop path — zero behaviour change."""
    return progress_token is not None and name in PROGRESS_STREAMING_TOOLS


# Define path for the configuration file
TOOL_PACKAGE_CONFIG_PATH = os.getenv("TOOL_PACKAGE_CONFIG_PATH", "config/tool_packages.yaml")

# Write classification lives in policies.write_guards — the SINGLE source of
# truth shared with the guard pipeline. It was duplicated here once and the
# copies drifted (get_action_source); see tests/test_write_classification.py.
from servicenow_mcp.policies.write_guards import (  # noqa: E402
    _PUBLISH_CLASS_TOOLS,
    ALLOW_DUPLICATE_FIELD,
    ARG_TRIGGERED_WRITE_ARGS,
    BASE_MOD_COUNT_FIELD,
    CONFIRM_PUBLISH_FIELD,
    CONFIRM_PUBLISH_VALUE,
    MANAGE_READ_ACTIONS,
    MUTATING_TOOL_NAMES,
    MUTATING_TOOL_PREFIXES,
    READ_ONLY_MANAGE_TOOLS,
    is_arg_triggered_write,
    supports_version_precondition,
)


def _entry_cred(entry: Dict[str, Any], key: str, fallback: Any, *, required: bool = True) -> Any:
    """Config field from a named-instance entry, with ``${ENV}`` indirection.

    Missing key → fallback (the active config's value). A reference that does
    not resolve — unset/empty/self-referential ``${VAR}``, or a partial/embedded
    one like ``"${VAULT}_prod"`` (only full ``${VAR}`` values are expanded) —
    NEVER silently degrades to a literal or to another instance's secret:
    - required=True (basic/oauth/api_key credentials, URLs): raise, so the
      operator gets "set the variable", not a confusing auth failure.
    - required=False (browser SSO username/password/login_url — optional
      prefill; identity lives in the IDP session): warn and treat as absent,
      so one stale reference doesn't take down a working SSO instance.
    """
    if key not in entry:
        return fallback
    raw = entry.get(key)
    if not isinstance(raw, str):
        return raw
    resolved = resolve_env_reference(raw)
    if resolved is not None and not has_env_reference(resolved):
        # An un-substituted template placeholder (e.g. REPLACE_WITH_PROD_USERNAME)
        # is never a real value: fail fast instead of logging in / creating a
        # browser profile named after the placeholder (observed 2026-07-02).
        if looks_like_unfilled_placeholder(resolved):
            if not required:
                logger.warning(
                    "Instance config %s=%r is an un-substituted template placeholder; "
                    "ignoring this optional field.",
                    key,
                    raw,
                )
                return None
            raise ValueError(
                f"Instance config {key}='{raw}' is an un-substituted template placeholder. "
                "Replace it with the real value (or set the referenced environment variable)."
            )
        return resolved
    if not required:
        logger.warning(
            "Instance config %s=%r has an unresolvable ${ENV} reference; "
            "ignoring this optional field.",
            key,
            raw,
        )
        return None
    raise ValueError(
        f"Instance config {key}='{raw}' contains an environment reference that does not "
        "resolve (the variable is unset/empty/self-referential, or the reference is "
        "partial — only a full '${VAR}' value is expanded). Set the variable or inline "
        "the value."
    )


INSTANCE_HELPER_TOOLS = {"list_instances", "compare_instances"}

CONFIRM_FIELD = "confirm"
CONFIRM_VALUE = "approve"
# Strong, target-naming approval for a SINGLE cross-instance write: must equal
# the `instance=` alias. Routes exactly one write to a named non-active instance
# (via a scoped active-swap so guards + write + echo all see the target), then
# the active instance is restored. No persistent state to forget to revert.
CONFIRM_INSTANCE_FIELD = "confirm_instance"
# Tools that write only through the debug window's own signed-in session. On a
# read-only (allow_writes=false) instance they may still write, as a person at
# that screen would, when the call names the instance in confirm_instance. The
# API never writes there.
BROWSER_WRITE_TOOLS = frozenset({"act_in_debug_window", "inspect_debug_window"})
# Writes a read-only instance takes when its owner agrees to that one call.
# Grouping update sets for the move changes no source: an empty set, and the
# parent pointer on existing ones. Nothing else of the tool is opened.
OWNER_APPROVED_ACTIONS: Dict[str, frozenset] = {
    "manage_changeset": frozenset({"create", "set_parent"}),
}

# Reserved arg: route a single read-only call to a named non-active instance.
# Stripped before the tool's Pydantic model sees it (like CONFIRM_FIELD).
INSTANCE_FIELD = "instance"

_TOOL_SCHEMA_CACHE: Dict[tuple[type[Any], str], Dict[str, Any]] = {}


def _parse_package_entry(entry: Any) -> tuple[str, Optional[frozenset[str]]] | None:
    """Parse one tool_packages.yaml list element.

    Accepts ``"tool_name"`` (no restriction) or
    ``{"tool_name": {"actions": [...]}}`` (action allowlist). Returns
    ``None`` for malformed entries.
    """
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, dict) and len(entry) == 1:
        tool_name, restriction = next(iter(entry.items()))
        if not isinstance(tool_name, str) or not isinstance(restriction, dict):
            return None
        actions = restriction.get("actions")
        if actions is None:
            return tool_name, None
        if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            return None
        return tool_name, frozenset(actions) if actions else None
    return None


def _flatten_package_entries(
    entries: List[Any],
) -> tuple[List[str], Dict[str, Optional[frozenset[str]]]]:
    """Split raw YAML entries into a name list + action map. Last entry wins
    on duplicates (rare; YAML is hand-edited)."""
    names: List[str] = []
    actions: Dict[str, Optional[frozenset[str]]] = {}
    for entry in entries:
        parsed = _parse_package_entry(entry)
        if parsed is None:
            logger.warning("Skipping malformed package entry: %r", entry)
            continue
        tool_name, allowlist = parsed
        if tool_name not in actions:
            names.append(tool_name)
        actions[tool_name] = allowlist
    return names, actions


def _package_rules(package_name: str) -> List[str]:
    """The rules documents of the active packages (``a+b`` when combined), in order."""
    from importlib.resources import files

    found = []
    for name in (package_name or "").split("+"):
        try:
            text = files("servicenow_mcp.config").joinpath(f"{name}.rules.md").read_text("utf-8")
        except (FileNotFoundError, OSError, ValueError):
            continue
        if text.strip():
            found.append(text.strip())
    return found


@lru_cache(maxsize=1)
def _load_packaged_package_definitions() -> Dict[str, List[Any]]:
    """Load packaged tool definitions once for installed/default usage.

    Returns the raw YAML form (mix of strings and single-key dicts) per
    package. Flattening to a name list + action map happens later in
    ``_load_yaml_config`` / instance state, so callers always see the same
    raw shape regardless of whether the YAML was loaded via importlib or
    from disk.
    """
    from importlib.resources import files

    pkg_file = files("servicenow_mcp.config").joinpath("tool_packages.yaml")
    loaded_config = yaml.safe_load(pkg_file.read_text(encoding="utf-8"))
    if not isinstance(loaded_config, dict):
        raise ValueError(f"Expected dict package config, got {type(loaded_config)}")
    result = {str(k).lower(): v for k, v in loaded_config.items()}
    # Resolve _extends inheritance — concatenate raw entry lists; flattening
    # happens later so dict-form entries (action allowlists) survive intact.
    for pkg_name, pkg_def in list(result.items()):
        if isinstance(pkg_def, dict) and "_extends" in pkg_def:
            base = list(result.get(pkg_def["_extends"], []))
            result[pkg_name] = base + pkg_def.get("_tools", [])
    return result


_MAX_DEFAULT_STR = 60  # Long string defaults are *dropped* (never truncated)
_INCLUDE_SKILL_HINTS_ENV = "MCP_INCLUDE_SKILL_HINTS"

# Schema verbosity: minimal (no descriptions), compact (default), full (all details).
_SCHEMA_DETAIL_ENV = "MCP_SCHEMA_DETAIL"
_SCHEMA_DETAIL_MINIMAL = "minimal"
_SCHEMA_DETAIL_COMPACT = "compact"
_SCHEMA_DETAIL_FULL = "full"

# Fields whose name is self-explanatory — description is redundant for the LLM.
# Keep this list VERY conservative: name must be unambiguous across every tool that
# uses it. Anything domain-specific (e.g. "scope", "name") stays descripted.
# `query` and `fields` used to be here. They fail the test above: `query` is an encoded
# query on sn_query and a name search on manage_script_include, and with the description
# gone a caller guessed. A strong model recovers; a cheap one sends SQL.
_SELF_EXPLANATORY_FIELDS = frozenset(
    {
        "dry_run",
        "sys_id",
        "count_only",
        "limit",
        "offset",
        "page_size",
        "only_active",
        "include_schema",
        "active",
        "table",
        "order",
    }
)


# The Table API's own parameter names, which a caller who knows ServiceNow reaches for.
_ARGUMENT_ALIASES = {
    "sysparm_query": "query",
    "sysparm_fields": "fields",
    "sysparm_limit": "limit",
    "sysparm_offset": "offset",
    "sysparm_display_value": "display_value",
}
# Per tool: the names callers reach for when they have not seen the schema (a
# deferred tool is often called before it is loaded). Counted in the logs: these
# were refused 60 times, every one answered by the same call under the real name.
# Only unambiguous renames; the tool's own validator maps a table to its type.
_TOOL_ARGUMENT_ALIASES: Dict[str, Dict[str, str]] = {
    "get_metadata_source": {"sys_id": "source_id", "name": "source_id", "table": "source_type"},
    "search_server_code": {
        "table": "tables",
        "source_types": "tables",
        "types": "tables",
    },
    "sn_aggregate": {"limit": "group_limit", "type": "aggregate"},
    "act_in_debug_window": {"steps": "actions"},
    "sn_query": {"order_by": "orderby", "sort": "orderby"},
    "sn_discover": {"query": "keyword", "search": "keyword"},
    "export_record_xml": {"sys_id": "sys_ids", "name": "names"},
}


def _source_type_of(value: Any) -> Any:
    from servicenow_mcp.tools.source_tools import _type_of

    return _type_of(value)


_ARGUMENT_VALUE_MAPPERS: Dict[str, Dict[str, Any]] = {
    # Measured: get_metadata_source(table='sys_script_include') was refused by the
    # enum, though the model maps the table to 'script_include' itself.
    "get_metadata_source": {"source_type": _source_type_of},
}


def _scalar_from_text(value: str, kind: Any) -> Any:
    """'3' as 3 for an integer field, 'true' as True for a boolean; else unchanged."""
    text = value.strip()
    if kind == "integer" and re.fullmatch(r"-?\d+", text):
        return int(text)
    if kind == "number" and re.fullmatch(r"-?\d+(\.\d+)?", text):
        return float(text) if "." in text else int(text)
    if kind == "boolean" and text.lower() in ("true", "false"):
        return text.lower() == "true"
    # '["script_include"]' for an array field: JSON written as text (measured on
    # search_server_code). Only a parse that yields the declared kind is taken.
    if (kind == "array" and text.startswith("[")) or (kind == "object" and text.startswith("{")):
        try:
            parsed = json_fast.loads(text)
        except Exception:  # noqa: BLE001 - not JSON: left for the schema to refuse
            return value
        if isinstance(parsed, list if kind == "array" else dict):
            return parsed
    return value


def _normalize_arguments(
    tool_name: str, arguments: Dict[str, Any], schema: Dict[str, Any]
) -> Dict[str, Any]:
    """Map known aliases, and refuse a name the tool does not have.

    Pydantic ignores what it does not recognize, so `sn_query(table=t, filter="a=1")`
    ran with no filter at all and returned unrelated rows as the answer. A parameter
    that was never read must not look like one that came back clean.

    Approval fields are left alone: guards read them whether or not this package's
    schema advertises them, and they have messages of their own.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return arguments
    normalized: Dict[str, Any] = {}
    tool_aliases = _TOOL_ARGUMENT_ALIASES.get(tool_name, {})
    for key, value in arguments.items():
        target = tool_aliases.get(key.lower()) or _ARGUMENT_ALIASES.get(key.lower(), key)
        if target in properties and target not in arguments:
            # One sys_id under a list parameter's singular name: the list of one.
            if (
                target != key
                and isinstance(value, str)
                and not value.lstrip().startswith("[")
                and isinstance(properties.get(target), dict)
                and properties[target].get("type") == "array"
            ):
                value = [value]
            normalized[target] = value
        else:
            normalized[key] = value
    # An enum is checked against the schema before the params model's own
    # before-validators run, so a value those would have mapped (a table name for
    # its source type) was refused at the door. Map it here first.
    for field, mapper in _ARGUMENT_VALUE_MAPPERS.get(tool_name, {}).items():
        if field in normalized:
            normalized[field] = mapper(normalized[field])
    # Same door: '3' for an integer was refused (measured on sn_aggregate) though
    # the params model would have read it as 3.
    for field, value in normalized.items():
        spec = properties.get(field)
        if isinstance(value, str) and isinstance(spec, dict):
            normalized[field] = _scalar_from_text(value, spec.get("type"))
    unknown = sorted(
        key
        for key in normalized
        # Read by the gates rather than the tool, so no schema lists them. Refusing
        # one would turn a second approval into a wall.
        if key not in properties
        and key not in (INSTANCE_FIELD, ALLOW_DUPLICATE_FIELD)
        and not key.startswith("confirm")
    )
    if not unknown:
        return normalized
    valid = sorted(properties)
    suggestions = {
        key: found for key in unknown if (found := difflib.get_close_matches(key, valid, 1))
    }
    advice = "".join(
        f" Did you mean '{found[0]}' for '{key}'?" for key, found in suggestions.items()
    )
    raise ValueError(
        f"'{tool_name}' has no parameter named {', '.join(repr(k) for k in unknown)}, and nothing "
        f"was run.{advice} Valid parameters: {', '.join(valid)}."
    )


def _compact_schema(schema: Any, *, _top_level: bool = False, _array_item: bool = False) -> Any:
    """Strip Pydantic noise from JSON schema to minimize LLM context tokens.

    Removes: title, long defaults (str/list), verbose anyOf, long descriptions,
    redundant top-level boilerplate, and descriptions of universally-understood
    parameter names (dry_run, limit, etc.).
    """
    if isinstance(schema, list):
        return [_compact_schema(i) for i in schema]
    if not isinstance(schema, dict):
        return schema

    # Flatten anyOf nullable (Optional[X] → X). For a property that is safe:
    # null and "omitted" mean the same thing. For an ARRAY ELEMENT it is not —
    # List[Optional[str]] uses null as a positional "empty slot", and flattening
    # it to a plain string made clients reject the very value the description
    # asked for. So an element keeps null as a type alternative.
    if "anyOf" in schema:
        types = schema["anyOf"]
        non_null = [t for t in types if t.get("type") != "null"]
        if len(non_null) == 1:
            merged = {k: v for k, v in schema.items() if k != "anyOf"}
            merged.update(non_null[0])
            if _array_item and len(non_null) < len(types) and isinstance(merged.get("type"), str):
                merged["type"] = [merged["type"], "null"]
            return _compact_schema(merged, _top_level=_top_level)

    result: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "title":
            continue
        # Drop empty required arrays at top level (noise)
        if _top_level and k == "required" and isinstance(v, list) and not v:
            continue
        # Drop additionalProperties=false — MCP clients assume it
        if k == "additionalProperties" and v is False:
            continue
        # Drop self-evident defaults: None/False/0/empty-list/empty-dict.
        # These add no information the LLM can't infer from the description/type.
        # Non-empty list/dict defaults are preserved because they often carry
        # domain meaning (e.g. default source_types=["widget"]).
        if k == "default" and (v is None or v is False or v == 0 or v == [] or v == {}):
            continue
        # Drop long string defaults entirely — never truncate.
        # A truncated default is a value the LLM might copy-paste back, so
        # "…" inside a regex/path/JSON would corrupt the tool call. Dropping
        # the key signals "omit to use server-side default".
        if k == "default" and isinstance(v, str) and len(v) > _MAX_DEFAULT_STR:
            continue
        # Param descriptions are forwarded verbatim. Truncating them silently
        # dropped routing hints (e.g. "use portal tracing/search tools when ...")
        # and changed semantic meaning (e.g. dropped "or sys_id of the parent
        # table" from a parent-id description), causing the LLM to mis-route
        # tool calls.
        #
        # This used to add "CLAUDE.md asks authors to keep descriptions ≤80
        # chars, but enforce that at author time" — and nothing enforces it, at
        # author time or anywhere else. A comment claiming a guard that does not
        # exist is the same defect this repo keeps finding in its data paths, so
        # it is gone rather than backed by a linter: descriptions have a floor,
        # and a length check would only produce ones written for the checker.
        # CLAUDE.md carries the budget and where the real savings actually are.
        # Recurse into properties with per-field filler stripping
        if k == "properties" and isinstance(v, dict):
            result[k] = {
                prop_name: _strip_field_filler(prop_name, _compact_schema(prop_schema))
                for prop_name, prop_schema in v.items()
            }
            continue
        result[k] = _compact_schema(v, _array_item=(k == "items"))
    return result


def _strip_field_filler(field_name: str, field_schema: Any) -> Any:
    """Remove description for universally-understood field names."""
    if not isinstance(field_schema, dict):
        return field_schema
    if _is_self_explanatory_field(field_name, field_schema) and "description" in field_schema:
        field_schema = {k: v for k, v in field_schema.items() if k != "description"}
    return field_schema


def _is_self_explanatory_field(field_name: str, field_schema: Dict[str, Any]) -> bool:
    """Return True when the field name/type already tells the LLM enough."""
    # A name says what a field is, not that it must be sent. A field left optional
    # so a handler can answer its absence helpfully says so in prose, and keeps it.
    if "(REQUIRED)" in str(field_schema.get("description", "")):
        return False
    if field_name in _SELF_EXPLANATORY_FIELDS:
        return True

    field_type = field_schema.get("type")
    if field_type == "boolean" and (
        field_name.startswith("include_") or field_name.endswith("_only")
    ):
        return True
    if field_type == "integer" and (field_name.startswith("max_") or field_name.startswith("min_")):
        return True
    return False


def _get_schema_detail() -> str:
    """Read schema verbosity level from env. Returns 'minimal', 'compact', or 'full'."""
    return os.getenv(_SCHEMA_DETAIL_ENV, _SCHEMA_DETAIL_COMPACT).strip().lower()


def _narrow_action_enum(schema: Dict[str, Any], allowed: frozenset[str]) -> Dict[str, Any]:
    """Return a shallow copy of ``schema`` with the ``action`` enum reduced
    to ``allowed``. Returns the original ref when narrowing is a no-op."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    action_schema = properties.get("action")
    if not isinstance(action_schema, dict):
        return schema
    existing = action_schema.get("enum")
    if not isinstance(existing, list):
        return schema
    narrowed = [v for v in existing if v in allowed]
    if narrowed == existing:
        return schema
    return {
        **schema,
        "properties": {**properties, "action": {**action_schema, "enum": narrowed}},
    }


def _narrow_action_schema(
    schema: Dict[str, Any],
    allowed: frozenset[str],
    fields_by_action: Optional[Dict[str, frozenset[str]]],
) -> Dict[str, Any]:
    """Narrow action enum + drop properties not used by any allowed action.

    When ``fields_by_action`` maps each action to its fieldset, properties not
    referenced by any allowed action are dropped from the schema. Fields not
    appearing in the mapping at all are preserved (treated as universally
    applicable) so undeclared fields don't silently disappear.
    """
    schema = _narrow_action_enum(schema, allowed)
    if not fields_by_action:
        return schema
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema

    declared: set[str] = set()
    for fs in fields_by_action.values():
        declared |= set(fs)
    used: set[str] = {"action"}
    for act in allowed:
        used |= set(fields_by_action.get(act, frozenset()))

    narrowed_props = {
        name: ps for name, ps in properties.items() if name not in declared or name in used
    }
    if narrowed_props == properties:
        return schema

    new_schema = {**schema, "properties": narrowed_props}
    required = schema.get("required")
    if isinstance(required, list):
        new_schema["required"] = [r for r in required if r in narrowed_props]
    return new_schema


def _get_tool_schema(params_model: type[Any]) -> Dict[str, Any]:
    """Cache compacted Pydantic schema for LLM-optimal context usage.

    Cache key includes the MCP_SCHEMA_DETAIL level so runtime changes
    (e.g. tests flipping the env var) don't return stale schemas.
    """
    detail = _get_schema_detail()
    cache_key = (params_model, detail)
    cached_schema = _TOOL_SCHEMA_CACHE.get(cache_key)
    if cached_schema is None:
        raw = params_model.model_json_schema()
        if detail == _SCHEMA_DETAIL_FULL:
            cached_schema = raw
        else:
            cached_schema = _compact_schema(raw, _top_level=True)
            if detail == _SCHEMA_DETAIL_MINIMAL:
                # Strip ALL property descriptions — field names + types are enough.
                props = cached_schema.get("properties", {})
                for prop_schema in props.values():
                    if isinstance(prop_schema, dict):
                        prop_schema.pop("description", None)
        # Remove top-level docstring (tool description covers this)
        cached_schema.pop("description", None)
        # Strip docstrings that survived inside $defs/definitions (nested
        # Pydantic submodels). They restate model-level docstrings the LLM
        # doesn't need — leaf field descriptions are still preserved.
        if detail != _SCHEMA_DETAIL_FULL:
            for defs_key in ("$defs", "definitions"):
                sub = cached_schema.get(defs_key)
                if isinstance(sub, dict):
                    for sub_schema in sub.values():
                        if isinstance(sub_schema, dict):
                            sub_schema.pop("description", None)
        _TOOL_SCHEMA_CACHE[cache_key] = cached_schema
    return cached_schema


def _compact_json(obj: Any) -> str:
    """Dump *obj* to compact JSON with no indentation or extra whitespace.

    Uses orjson (via json_fast) when available for 2-4x faster serialization.
    """
    return json_fast.dumps(obj)


def _compact_with_budget(obj: Any, tool_name: str) -> str:
    """Compact-serialize *obj*, abridging oversized values first so the client
    never silently truncates the result to a scratchpad file.

    The common (small) case pays a single serialization; only an over-budget
    result (measured in UTF-8 bytes, matching the client ceiling) is walked and
    re-serialized.
    """
    budget = get_response_budget()
    compact = _compact_json(obj)
    if len(compact.encode("utf-8")) <= budget:
        return compact
    bounded, abridged = enforce_response_budget(obj, tool_name=tool_name, budget=budget)
    return _compact_json(bounded) if abridged else compact


def serialize_tool_output(result: Any, tool_name: str) -> str:
    """Serialize tool output to compact JSON for LLM token efficiency.

    No indentation or extra whitespace — saves 20-30% tokens on typical responses.
    """
    try:
        if isinstance(result, str):
            # Fast path: if string looks like compact JSON already, return as-is.
            # Avoids an expensive parse→re-serialize round-trip.
            stripped = result.lstrip()
            if stripped and stripped[0] in ("{", "["):
                if " : " not in result and "\n" not in result:
                    return result
                # Has whitespace — re-compact it
                try:
                    return _compact_json(json_fast.loads(result))
                except Exception:
                    return result
            return result
        elif isinstance(result, (dict, list)):
            return _compact_with_budget(result, tool_name)
        elif hasattr(result, "model_dump"):
            # Route Pydantic results through the budget too, so an oversized model
            # body is abridged rather than silently truncated by the client.
            # mode="json" matches model_dump_json's encoders (datetime -> str).
            try:
                return _compact_with_budget(result.model_dump(mode="json"), tool_name)
            except Exception:
                if hasattr(result, "model_dump_json"):
                    return result.model_dump_json()
                raise
        elif hasattr(result, "model_dump_json"):
            # Defensive: an object exposing only model_dump_json (no model_dump).
            # Real Pydantic v2 models always have both, so this bypasses the budget
            # only for unusual shims — never the normal record-bearing models.
            return result.model_dump_json()
        else:
            logger.warning(
                f"Could not serialize result for tool '{tool_name}' to JSON, falling back to str(). Type: {type(result)}"
            )
            return str(result)
    except Exception as e:
        logger.error(f"Error during serialization for tool '{tool_name}': {e}", exc_info=True)
        return _compact_json(
            {"error": f"Serialization failed for tool {tool_name}", "details": str(e)}
        )


def _restore_session_if_set_named(name: str, impl_func: Any, params: Any) -> Any:
    """A write that names its update set puts the session back afterwards.

    The current app and set are shared by every session of the user, so a
    switch left in place sends the next session's write into this set. The
    push restores on its own (it also verifies its capture), so it is skipped.
    """
    from servicenow_mcp.policies.write_guards import _SWITCHES_TO_NAMED_SET

    if (
        name in _SWITCHES_TO_NAMED_SET
        and name != "update_remote_from_local"
        and str(getattr(params, "update_set", "") or "").strip()
    ):
        from servicenow_mcp.tools.session_context_tools import run_with_session_restored

        return run_with_session_restored(impl_func)
    return impl_func


class ServiceNowMCP:
    """
    ServiceNow MCP Server implementation.

    This class provides a Model Context Protocol (MCP) server for ServiceNow,
    allowing LLMs to interact with ServiceNow data and functionality.
    It supports loading specific tool packages via the MCP_TOOL_PACKAGE env var.
    """

    def __init__(self, config: Union[Dict, ServerConfig]):
        """
        Initialize the ServiceNow MCP server.

        Args:
            config: Server configuration, either as a dictionary or ServerConfig object.
        """
        if isinstance(config, dict):
            self.config = ServerConfig(**config)
        else:
            self.config = config
        # State files (download roots, xml dirs, write journal) are per-process:
        # follow the BASE browser user_data_dir, not per-instance overrides.
        register_state_dir(
            self.config.auth.browser.user_data_dir if self.config.auth.browser else None
        )

        self.mcp_server: Server = FastMCP(
            self.config.server_name, version=get_version()
        )  # Use low-level Server
        self.name = self.config.server_name
        self.instance_entries = load_instance_config_env(os.getenv(INSTANCE_CONFIG_ENV))
        self.active_instance_alias = select_active_alias(
            self.instance_entries,
            active_alias=os.getenv(ACTIVE_INSTANCE_ENV),
            legacy_instance_url=os.getenv("SERVICENOW_INSTANCE_URL"),
        )
        # Key the base (active-instance) auth manager by its profile alias so it
        # shares ONE session file with that alias's instance-context manager and
        # is isolated from other profiles — even when profiles share a host or
        # account (issue #64). None for legacy single-instance (host-keyed).
        self.auth_manager = AuthManager(
            self.config.auth,
            self.config.instance_url,
            profile_label=self.active_instance_alias,
        )
        stored_value_check.watch(self.auth_manager)
        self.instance_contexts: Dict[str, Dict[str, Any]] = self._build_instance_contexts()
        # Read-only instances the user switched browser writes ON for, in this
        # session: one named approval, then on until this process ends.
        self.browser_writes_on: Set[str] = set()
        # Switched on by the call in flight: its reply carries the fixed notice once.
        self.browser_writes_unlocked_now: Set[str] = set()
        self.browser_writes_warned: Set[str] = set()
        # How many separate times the user has said yes to switching it on.
        self.browser_write_asks: Dict[str, int] = {}
        self.active_instance_meta = self._active_instance_meta()
        # The push path holds only the write target, so a promotion had no way to
        # ask its ORIGIN whether the copy being shipped is still current. Hand the
        # sync guards a read-only lookup for the other configured instances; they
        # report "not checked" when it is absent rather than assuming freshness.
        set_instance_resolver(self._instance_read_context)

        self.package_definitions: Dict[str, List[str]] = {}
        # Per-package per-tool action allowlists. Populated when YAML uses the
        # dict form ({tool: {actions: [...]}}). None or missing entry = no
        # restriction.
        self.package_action_maps: Dict[str, Dict[str, Optional[frozenset[str]]]] = {}
        # Active (post-merge) allowlists for the currently selected package(s).
        self._active_action_allowlists: Dict[str, Optional[frozenset[str]]] = {}
        self.enabled_tool_names: List[str] = []
        self.current_package_name: str = "none"
        self._tool_list_cache: List[types.Tool] | None = None
        self._include_skill_hints = os.getenv(_INCLUDE_SKILL_HINTS_ENV, "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._skill_entries = load_skills()
        self._tool_to_skills = build_tool_to_skills_map()
        # Opaque, process-local links to the exact files written by
        # download_attachment. The store keeps paths and hashes, never bytes.
        self._attachment_resources = AttachmentResourceStore()
        self._load_package_config()
        self._determine_enabled_tools()

        # Lazy-discover only the tool modules needed for the active package.
        # Skips importing unused modules for faster startup.
        self.tool_definitions = get_tool_definitions(
            enabled_names=set(self.enabled_tool_names) if self.enabled_tool_names else None
        )

        self._register_handlers()
        self._register_tools()
        self._register_resources()

    def _register_tools(self):
        tool_decorator = getattr(self.mcp_server, "tool", None)
        if not callable(tool_decorator):
            return

        for tool_name, definition in self.tool_definitions.items():
            # Only register tools that are in the enabled list for the current package
            if tool_name not in self.enabled_tool_names:
                continue

            impl_func, _params_model, _return_annotation, description, _serialization = definition
            try:
                decorator = tool_decorator(name=tool_name, description=description)
                if callable(decorator):
                    decorator(impl_func)
            except Exception:
                logger.debug(
                    "Legacy tool registration shim failed for %s", tool_name, exc_info=True
                )

    def _register_resources(self):
        resource_decorator = getattr(self.mcp_server, "resource", None)
        if not callable(resource_decorator):
            return

        for resource_path in ("catalog://items", "catalog://categories", "catalog://{item_id}"):
            try:
                resource_decorator(resource_path)
            except Exception:
                logger.debug(
                    "Legacy resource registration shim failed for %s", resource_path, exc_info=True
                )

    def _register_handlers(self):
        """Register the list_tools, call_tool, and resource handlers."""
        add = self.mcp_server.add_request_handler
        add("tools/list", types.PaginatedRequestParams, self._on_list_tools)
        add("tools/call", types.CallToolRequestParams, self._on_call_tool)
        add("resources/list", types.PaginatedRequestParams, self._on_list_resources)
        add("resources/read", types.ReadResourceRequestParams, self._on_read_resource)
        add(
            "resources/templates/list",
            types.PaginatedRequestParams,
            self._on_list_resource_templates,
        )
        logger.info("Registered list_tools, call_tool, and resource handlers.")

    # mcp 2.x handlers take (ctx, params) and return the result model. Each one
    # is a thin adapter over the matching _*_impl, which keep their 1.x shapes.

    async def _on_list_tools(self, ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await self._list_tools_impl())

    async def _on_list_resources(self, ctx, params) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=await self._list_resources_impl())

    async def _on_list_resource_templates(self, ctx, params) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(
            resource_templates=await self._list_resource_templates_impl()
        )

    async def _on_read_resource(self, ctx, params) -> types.ReadResourceResult:
        # 1.x's read_resource wrapper re-wrapped each item from `.content` /
        # `.mime_type` (its ReadResourceContents helper), which the
        # Text/BlobResourceContents returned here do not have, so every read
        # through the SDK raised AttributeError. Return the contents as built.
        return types.ReadResourceResult(contents=await self._read_resource_impl(params.uri))

    async def _on_call_tool(self, ctx, params) -> types.CallToolResult:
        """tools/call, with what mcp 1.x's `call_tool` decorator did implicitly.

        That wrapper validated arguments against the listed inputSchema, wrapped
        the returned content in a CallToolResult, and turned any exception into
        an is_error result. 2.x does none of it, so each is done here.
        """
        name = params.name
        arguments = params.arguments or {}
        token = _REQUEST_CTX.set(ctx)
        try:
            listed = {tool.name: tool for tool in await self._list_tools_impl()}
            tool = listed.get(name)
            if tool is not None:
                arguments = _normalize_arguments(name, arguments, tool.input_schema)
                try:
                    jsonschema.validate(instance=arguments, schema=tool.input_schema)
                except jsonschema.ValidationError as exc:
                    return _tool_error_result(f"Input validation error: {exc.message}")
            # One login window per tool call: a window the user closed or walked
            # away from is not reopened by a later request inside this call.
            with login_call_scope():
                content = await self._call_tool_impl(name, arguments)
            return types.CallToolResult(content=list(content), is_error=False)
        except Exception as exc:
            return _tool_error_result(str(exc))
        finally:
            _REQUEST_CTX.reset(token)

    def _instance_read_context(self, alias: str) -> Optional[Tuple[Any, Any]]:
        """(config, auth_manager) for a configured alias, or None if unusable.

        Read-only helper for the sync guards. Returns None — never a partially
        built pair — for an unknown alias or one that failed to initialize, so
        the caller reports "could not check" instead of silently proceeding.
        """
        ctx = self.instance_contexts.get(alias)
        if not ctx or "config_error" in ctx:
            return None
        return ctx["config"], ctx["auth_manager"]

    def _build_instance_contexts(self) -> Dict[str, Dict[str, Any]]:
        """Build named instance contexts for read-only comparison helpers.

        Legacy single-instance mode has no named peers. The active server config
        remains the source of truth for ordinary tools.
        """
        contexts: Dict[str, Dict[str, Any]] = {}
        for alias, entry in self.instance_entries.items():
            # One broken peer entry (bad auth_type, missing creds, unset ${ENV}
            # var) must NOT kill server startup — the Playwright lesson: a
            # session that never touches that instance keeps working. The
            # broken alias stays visible (list_instances → config_error) and
            # raises a precise error only when actually targeted.
            try:
                definition = build_instance_definition(alias, entry)
            except ValueError as exc:
                logger.error("Instance '%s' config invalid, marked unusable: %s", alias, exc)
                contexts[alias] = {"alias": alias, "config_error": str(exc)}
                continue
            try:
                config = ServerConfig(
                    instance_url=definition.url,
                    auth=self._auth_for_instance_entry(entry),
                    debug=self.config.debug,
                    timeout=self.config.timeout,
                    connect_timeout=self.config.connect_timeout,
                )
                peer_auth = AuthManager(config.auth, config.instance_url, profile_label=alias)
                stored_value_check.watch(peer_auth)
                contexts[alias] = {
                    "alias": alias,
                    "definition": definition,
                    "config": config,
                    "auth_manager": peer_auth,
                }
            except Exception as exc:  # noqa: BLE001 — isolate per-entry failures
                # Broad on purpose (one broken peer must never kill startup), but
                # say "initialization" not "config": AuthManager __init__ does
                # filesystem I/O, so a transient FS fault can land here too.
                logger.error("Instance '%s' initialization failed, marked unusable: %s", alias, exc)
                contexts[alias] = {
                    "alias": alias,
                    "definition": definition,
                    "config_error": str(exc),
                }
        return contexts

    def _auth_for_instance_entry(self, entry: Dict[str, Any]) -> AuthConfig:
        """Return auth config for a named instance, falling back to active auth."""
        base = self.config.auth
        # Browser stays the default when the entry says nothing. Per-profile
        # username/password select WHO (prefill + declared owner for G10),
        # never the auth type — only an explicit auth_type changes it.
        # An entry that says nothing follows the base's auth type, SSO included
        # (as it would follow basic) — but its login PAGE is its own, below.
        base_type = "sso" if (base.browser and base.browser.login == "sso") else base.type.value
        auth_type, login_mode = split_sso_auth_type(resolve_auth_type(entry, base_type))
        parsed = AuthType(auth_type)
        if parsed == AuthType.BROWSER:
            base_browser = base.browser or BrowserAuthConfig()
            password = _entry_cred(
                entry,
                "password",
                base_browser.password or os.getenv("SERVICENOW_PASSWORD"),
                required=False,
            )
            login_url = _entry_cred(entry, "login_url", base_browser.login_url, required=False)
            if login_mode == "sso":
                # Warn only about a password written on THIS entry; a global
                # one may well belong to the other instances.
                if entry.get("password"):
                    logger.warning(
                        "auth_type 'sso': the configured password is ignored; "
                        "sign in through the SSO page instead"
                    )
                password = None
                # The base login_url belongs to another instance's host; only
                # the entry's own override, else this entry's locator page.
                entry_login_url = _entry_cred(entry, "login_url", None, required=False)
                entry_url = str(entry.get("url") or entry.get("instance_url") or "")
                login_url = entry_login_url or (sso_locator_url(entry_url) if entry_url else None)
            return AuthConfig(
                type=parsed,
                browser=BrowserAuthConfig(
                    # required=False: browser creds/URLs are optional prefill —
                    # one stale ${ENV} must not disable a working SSO instance.
                    # Inheritance: entry → active browser config → global env,
                    # so a profile with nothing follows the global identity.
                    username=_entry_cred(
                        entry,
                        "username",
                        base_browser.username or os.getenv("SERVICENOW_USERNAME"),
                        required=False,
                    ),
                    password=password,
                    login_url=login_url,
                    login=login_mode,
                    probe_path=_entry_cred(
                        entry, "probe_path", base_browser.probe_path, required=False
                    ),
                    headless=coerce_bool(entry.get("headless"), base_browser.headless),
                    timeout_seconds=int(entry.get("timeout_seconds", base_browser.timeout_seconds)),
                    user_data_dir=entry.get("user_data_dir", base_browser.user_data_dir),
                    session_ttl_minutes=int(
                        entry.get("session_ttl_minutes", base_browser.session_ttl_minutes)
                    ),
                ),
            )
        if parsed == AuthType.BASIC:
            base_basic = base.basic
            # Inheritance chain: entry → active config → global env. A profile
            # that writes nothing follows the globals; only when NO level
            # supplies credentials is basic auth truly unusable.
            username = _entry_cred(
                entry,
                "username",
                (base_basic.username if base_basic else None) or os.getenv("SERVICENOW_USERNAME"),
            )
            password = _entry_cred(
                entry,
                "password",
                (base_basic.password if base_basic else None) or os.getenv("SERVICENOW_PASSWORD"),
            )
            if not username or not password:
                raise ValueError(
                    "Named basic-auth instance requires username and password "
                    "(set them on the entry, the active config, or "
                    "SERVICENOW_USERNAME/SERVICENOW_PASSWORD)"
                )
            return AuthConfig(
                type=parsed,
                basic=BasicAuthConfig(username=str(username), password=str(password)),
            )
        if parsed == AuthType.API_KEY:
            base_api = base.api_key
            api_key = _entry_cred(entry, "api_key", base_api.api_key if base_api else None)
            header = _entry_cred(
                entry, "api_key_header", base_api.header_name if base_api else None
            )
            if not api_key:
                raise ValueError("Named api_key instance requires api_key")
            return AuthConfig(
                type=parsed,
                api_key=ApiKeyConfig(
                    api_key=str(api_key),
                    header_name=str(header or "X-ServiceNow-API-Key"),
                ),
            )
        if parsed == AuthType.OAUTH:
            base_oauth = base.oauth
            client_id = _entry_cred(
                entry, "client_id", base_oauth.client_id if base_oauth else None
            )
            client_secret = _entry_cred(
                entry, "client_secret", base_oauth.client_secret if base_oauth else None
            )
            username = _entry_cred(entry, "username", base_oauth.username if base_oauth else None)
            password = _entry_cred(entry, "password", base_oauth.password if base_oauth else None)
            token_url = _entry_cred(
                entry, "token_url", base_oauth.token_url if base_oauth else None
            )
            if not client_id or not client_secret or not username or not password:
                raise ValueError("Named oauth instance requires OAuth credentials")
            return AuthConfig(
                type=parsed,
                oauth=OAuthConfig(
                    client_id=str(client_id),
                    client_secret=str(client_secret),
                    username=str(username),
                    password=str(password),
                    token_url=str(token_url) if token_url else None,
                ),
            )
        return base

    def _active_instance_meta(self) -> Dict[str, Any]:
        if self.active_instance_alias and self.active_instance_alias in self.instance_contexts:
            ctx = self.instance_contexts[self.active_instance_alias]
            definition = ctx.get("definition")
            if definition is not None:
                return {
                    "alias": definition.alias,
                    "allow_writes": definition.allow_writes,
                    "url": definition.url,
                }
            # The ACTIVE alias is a broken (definition-less) config_error entry.
            # FAIL CLOSED: falling through to the legacy default would report
            # allow_writes=True and let writes proceed against the base config —
            # a read-only-intended instance silently becoming writable is the
            # worst direction to fail in.
            return {
                "alias": self.active_instance_alias,
                "allow_writes": False,
                "url": self.config.instance_url,
                "config_error": ctx.get("config_error", "instance configuration invalid"),
            }
        return {
            "alias": "default",
            "allow_writes": True,
            "url": self.config.instance_url,
        }

    def _load_package_config(self):
        """Load tool package definitions from the YAML configuration file."""
        # Priority 1: Environment variable with absolute path
        config_path = os.getenv("TOOL_PACKAGE_CONFIG_PATH")

        if config_path:
            logger.info(f"Loading tool package config from env: {config_path}")
            self._load_yaml_config(config_path)
            self._finalize_package_definitions()
            return

        # Priority 2: importlib.resources (works reliably in pip-installed packages)
        try:
            raw = _load_packaged_package_definitions()
            # raw values may include dict-form entries; copy so we don't mutate
            # the lru_cache result during finalization.
            self.package_definitions = {k: list(v) for k, v in raw.items()}
            logger.info(
                f"Successfully loaded {len(self.package_definitions)} package definitions via importlib.resources"
            )
            self._finalize_package_definitions()
            return
        except Exception:
            logger.debug("importlib.resources lookup failed, falling back to file paths")

        # Priority 3: File-system fallback (development / editable installs)
        repo_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "config", "tool_packages.yaml")
        )
        pkg_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "config", "tool_packages.yaml")
        )
        fallback = repo_path if os.path.exists(repo_path) else pkg_path
        self._load_yaml_config(fallback)
        self._finalize_package_definitions()

    def _finalize_package_definitions(self):
        """Flatten raw YAML entries into name lists + per-tool action maps."""
        flattened: Dict[str, List[str]] = {}
        action_maps: Dict[str, Dict[str, Optional[frozenset[str]]]] = {}
        for pkg_name, raw_entries in self.package_definitions.items():
            if not isinstance(raw_entries, list):
                flattened[pkg_name] = []
                action_maps[pkg_name] = {}
                continue
            names, actions = _flatten_package_entries(raw_entries)
            flattened[pkg_name] = names
            action_maps[pkg_name] = actions
        self.package_definitions = flattened
        self.package_action_maps = action_maps

    def _load_yaml_config(self, config_path: str):
        """Load and parse a YAML tool-package config file."""
        logger.info(f"Attempting to load tool package config from: {config_path}")
        try:
            if not os.path.exists(config_path):
                logger.error(f"Tool package config file NOT FOUND at {config_path}")
                self.package_definitions = {}
                return

            with open(config_path, "r") as f:
                loaded_config = yaml.safe_load(f)
                if isinstance(loaded_config, dict):
                    self.package_definitions = {str(k).lower(): v for k, v in loaded_config.items()}
                    # Resolve _extends inheritance: {_extends: "parent", _tools: [...]}
                    for pkg_name, pkg_def in list(self.package_definitions.items()):
                        if isinstance(pkg_def, dict):
                            parent = pkg_def.get("_extends")
                            if parent is None:
                                continue
                            base = list(self.package_definitions.get(str(parent), []))
                            extra = pkg_def.get("_tools", [])
                            self.package_definitions[pkg_name] = base + extra
                    logger.info(
                        f"Successfully loaded {len(self.package_definitions)} package definitions from {config_path}"
                    )
                else:
                    logger.error(
                        f"Invalid format in {config_path}: Expected dict, got {type(loaded_config)}"
                    )
                    self.package_definitions = {}
        except Exception as e:
            logger.exception(f"Unexpected error loading tool package config: {e}")
            self.package_definitions = {}

    def _determine_enabled_tools(self):
        """Determine which tool packages and tools to enable based on environment variable.

        MCP_TOOL_PACKAGE accepts either a single package name ("service_desk") or a
        comma-separated list ("standard,workflow_write,incident_ops"). When multiple
        packages are given, their tool sets are merged (preserving order, de-duplicated).
        Unknown package names emit a warning and are skipped — the merge continues so
        one typo does not wipe out the session.
        """
        # Tool surface is global: one MCP_TOOL_PACKAGE per server process.
        # Per-instance tool packages were removed — only one instance is ever
        # active at a time, so an alias-scoped package was effectively global
        # anyway (and implied a per-instance profile that never coexisted).
        # Per-instance differentiation is allow_writes, enforced at call time.
        env_package = os.getenv("MCP_TOOL_PACKAGE")
        if env_package:
            raw = env_package.strip()
            logger.info(f"MCP_TOOL_PACKAGE found: '{raw}'")
        else:
            raw = "standard"
            logger.info("MCP_TOOL_PACKAGE not set, defaulting to 'standard'")

        requested = [p.strip().lower() for p in raw.split(",") if p.strip()]

        if len(requested) == 1:
            name = requested[0]
            if name in self.package_definitions:
                self.current_package_name = name
                self.enabled_tool_names = self.package_definitions[name]
                self._active_action_allowlists = dict(self.package_action_maps.get(name, {}))
                logger.info(f"Loaded package '{name}' with {len(self.enabled_tool_names)} tools.")
                return
            # Single unknown package → same fallback behavior as before
            self.current_package_name = "none"
            self.enabled_tool_names = []
            self._active_action_allowlists = {}
            available = list(self.package_definitions.keys())
            logger.warning(
                f"Requested package '{name}' not found. Available: {available}. "
                "Loading 'none' (no tools enabled)."
            )
            return

        # Multi-package merge
        merged: List[str] = []
        seen: set = set()
        resolved_names: List[str] = []
        merged_allowlists: Dict[str, Optional[frozenset[str]]] = {}
        for name in requested:
            if name not in self.package_definitions:
                logger.warning(f"Skipping unknown package '{name}' in multi-package config")
                continue
            resolved_names.append(name)
            for t in self.package_definitions[name]:
                if t not in seen:
                    merged.append(t)
                    seen.add(t)
            # Action-allowlist merge: least-restrictive wins. If any package
            # opens an action up (None or larger set), the merged profile must
            # match — combining packages should never make a profile stricter
            # than any of its parts.
            for tool, allowlist in self.package_action_maps.get(name, {}).items():
                if tool not in merged_allowlists:
                    merged_allowlists[tool] = allowlist
                    continue
                existing = merged_allowlists[tool]
                if existing is None or allowlist is None:
                    merged_allowlists[tool] = None
                else:
                    merged_allowlists[tool] = existing | allowlist

        if not resolved_names:
            self.current_package_name = "none"
            self.enabled_tool_names = []
            self._active_action_allowlists = {}
            logger.warning(
                f"No valid packages in '{raw}'. Loading 'none'. "
                f"Available: {list(self.package_definitions.keys())}"
            )
            return

        self.current_package_name = "+".join(resolved_names)
        self.enabled_tool_names = merged
        self._active_action_allowlists = merged_allowlists
        logger.info(
            f"Loaded {len(resolved_names)} packages ({self.current_package_name}) "
            f"with {len(self.enabled_tool_names)} merged tools."
        )

    @staticmethod
    def _is_blocked_mutating_tool(tool_name: str) -> bool:
        if tool_name in READ_ONLY_MANAGE_TOOLS:
            return False
        return tool_name.startswith(MUTATING_TOOL_PREFIXES) or tool_name in MUTATING_TOOL_NAMES

    @staticmethod
    def _result_outcome(result: Any) -> str:
        """Journal outcome from a tool result: honor explicit success/error keys."""
        if isinstance(result, dict):
            if result.get("dry_run") is True and result.get("success") is not False:
                # A preview wrote nothing; "success" would read as a write that landed.
                return "dry_run"
            if result.get("error"):
                return "rejected"
            if result.get("success") is False:
                return "rejected"
        return "success"

    @staticmethod
    def _tool_requires_confirmation(tool_name: str) -> bool:
        return ServiceNowMCP._is_blocked_mutating_tool(tool_name)

    def _auto_route_diff_to_origin(self, name: str, arguments: Dict[str, Any]) -> str:
        """Set instance=<origin alias> on a plain diff of another instance's copy.

        Only diff_local_component, only when the caller named no instance and
        asked for no cross-instance/compare_to view, and only when the tree's
        recorded origin resolves to a configured alias. Returns that alias, or "".
        """
        if name != "diff_local_component" or not self.instance_contexts:
            return ""
        if arguments.get(INSTANCE_FIELD) or arguments.get("cross_instance"):
            return ""
        if arguments.get("compare_to"):
            return ""
        path = str(arguments.get("path") or "").strip()
        if not path:
            return ""
        from pathlib import Path

        from servicenow_mcp.tools.sync_tools import _alias_for_instance_url, _resolve_origin_url

        local = Path(path).expanduser()
        if not local.exists():
            return ""
        alias = _alias_for_instance_url(_resolve_origin_url(local))
        if not alias or alias == self.active_instance_alias or alias not in self.instance_contexts:
            return ""
        arguments[INSTANCE_FIELD] = alias
        return alias

    def _exposes_writes(self, tool_name: str) -> bool:
        """True if this package lets *tool_name* write (not only its read actions)."""
        if not self._tool_requires_confirmation(tool_name):
            return False
        allowed = self._active_action_allowlists.get(tool_name)
        return allowed is None or not allowed <= MANAGE_READ_ACTIONS.get(tool_name, frozenset())

    def _package_has_writes(self) -> bool:
        return any(self._exposes_writes(t) for t in self.enabled_tool_names)

    def _packages_with_more_actions(self, tool_name: str) -> List[str]:
        """Packages that expose MORE of *tool_name*'s actions than this one does.

        A narrowed bundle hides actions the user may still need; naming where
        they live turns "the tool cannot do that" into "switch to X".
        """
        here = self._active_action_allowlists.get(tool_name)
        if here is None:
            return []
        if not self._package_has_writes():
            # A read-only package (core/standard) hides writes by design; the
            # caller already knows a write means another package.
            return []
        out = []
        for pkg, tools in self.package_definitions.items():
            if tool_name not in tools:
                continue
            there = self.package_action_maps.get(pkg, {}).get(tool_name)
            if there is None or not there <= here:
                # Full surface first, then the smallest package: the first name
                # is the one the description carries.
                out.append((there is not None, len(tools), pkg))
        return [pkg for _, _, pkg in sorted(out)]

    @staticmethod
    def _inject_confirmation_schema(schema: Dict[str, Any], tool_name: str = "") -> Dict[str, Any]:
        # Shallow copy top-level and only the mutable sub-keys we modify,
        # avoiding an expensive copy.deepcopy of the entire Pydantic schema.
        schema_with_confirm = {**schema}
        properties = {**schema.get("properties", {})}
        # No description: the field name `confirm`, the single-value enum
        # ["approve"], and the tool description's "(confirm='approve')" suffix
        # already say everything. Repeated on every write tool, every request —
        # dropping it is a systematic per-package saving.
        properties[CONFIRM_FIELD] = {
            "type": "string",
            "enum": [CONFIRM_VALUE],
        }
        required = list(schema.get("required", []))
        # A tool that also hosts reads cannot require it: the schema has no per-action
        # form, so "required" rejected `list` before the gate that lets `list` through
        # ever ran, and taught every caller to stamp approve on plain reads. The
        # gate still stops an unconfirmed write, with a message naming this field.
        if CONFIRM_FIELD not in required and tool_name not in MANAGE_READ_ACTIONS:
            required.append(CONFIRM_FIELD)

        # G7 demands a SECOND approval on publish-class tools, and no params model
        # declares it — so the schema never mentioned it and the caller could not
        # know it existed. Every push, publish and commit therefore cost one
        # guaranteed rejected call to discover a field the server already knew the
        # name of. A guard is allowed to stop you; it is not allowed to hide the
        # way through.
        publish_condition = _PUBLISH_CLASS_TOOLS.get(tool_name, "__not_publish__")
        if publish_condition != "__not_publish__":
            properties[CONFIRM_PUBLISH_FIELD] = {
                "type": "string",
                "enum": [CONFIRM_PUBLISH_VALUE],
            }
            # None means the tool is publish-class on every call, so the field is
            # simply required. A condition dict/list means only some actions
            # publish (manage_changeset get, manage_flow_designer list), and
            # marking it required would block the reads that share the tool.
            if publish_condition is None and CONFIRM_PUBLISH_FIELD not in required:
                required.append(CONFIRM_PUBLISH_FIELD)

        if supports_version_precondition(tool_name, schema):
            properties[BASE_MOD_COUNT_FIELD] = {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "Optional last-read version for one existing record. A matching fresh "
                    "server version avoids the recent-editor wait; a stale or unverifiable "
                    "version blocks. Pre-write check, not an atomic lock."
                ),
            }

        schema_with_confirm["properties"] = properties
        schema_with_confirm["required"] = required
        return schema_with_confirm

    def _cross_instance_write_targets(self, browser: bool = False) -> List[str]:
        """Aliases a write may name in confirm_instance: non-active with
        allow_writes; for a debug-window tool every alias except an active
        writable one (a read-only active one is named there on every call)."""
        out = []
        for alias, ctx in self.instance_contexts.items():
            definition = ctx.get("definition")
            if "config_error" in ctx or definition is None:
                continue
            browser_ok = browser
            if alias == self.active_instance_alias:
                if browser_ok and not definition.allow_writes:
                    out.append(alias)
                continue
            if getattr(definition, "allow_writes", False) or browser_ok:
                out.append(alias)
        return sorted(out)

    def _inject_instance_schema(
        self, schema: Dict[str, Any], *, writable: bool = False, tool_name: str = ""
    ) -> Dict[str, Any]:
        """Advertise the optional `instance` arg, and on write tools its approval.

        Only called in multi-instance mode. Lets the LLM target a named non-active
        instance for a single call without switching the server's active instance.
        The enum is the configured alias list.

        ``writable`` adds ``confirm_instance``, which the call handler already
        requires for a cross-instance write. It used to be advertised on read
        tools ONLY, on the reasoning that writes "only ever run against the active
        instance" — but that is not what the handler does. It routes a single
        write to a named target given ``confirm_instance == instance``, guards and
        echo scoped to that target, active restored afterwards.

        So the capability was real and invisible, and the tool definitions said
        the opposite. A session concluded from them that MCP writes cannot leave
        the active instance and that changing it needs a config edit and a
        restart, then hand-built a deployment XML instead — the one path this
        repo documents as never safe to hand-assemble. Hiding a capability does
        not make callers do without it; it makes them route around it.
        """
        aliases = sorted(self.instance_contexts)
        schema_with_instance = {**schema}
        properties = {**schema.get("properties", {})}
        # No per-tool description — it would repeat on every tool, every request.
        # The field name + alias enum are self-explanatory, and the one-time
        # multi-instance `instructions` block carries the steer (default-to-
        # active, no fan-out). Keeps the per-request schema lean.
        properties[INSTANCE_FIELD] = {"type": "string", "enum": aliases}
        # The approval lists exactly the targets the handler would accept: a
        # NON-active instance that allows writes. The active one needs no
        # approval, and a read-only one is refused whatever is passed — listing
        # either advertised a path that does not exist, on every write tool.
        # With no such target the field is absent, which is the truth: the
        # route to a read-only instance is export_record_xml, not this field.
        # A tool with owner-approved actions lists read-only aliases too: for
        # those actions the field is the owner's approval of that one call.
        targets = self._cross_instance_write_targets(
            browser=tool_name in BROWSER_WRITE_TOOLS or tool_name in OWNER_APPROVED_ACTIONS
        )
        if writable and targets:
            properties[CONFIRM_INSTANCE_FIELD] = {"type": "string", "enum": targets}
        schema_with_instance["properties"] = properties
        return schema_with_instance

    def _augment_tool_description(
        self,
        tool_name: str,
        description: str,
        requires_confirm: Optional[bool] = None,
        more_in: Optional[List[str]] = None,
    ) -> str:
        """Append confirmation notice and skill guide hint (if any) to description."""
        if requires_confirm is None:
            requires_confirm = self._tool_requires_confirmation(tool_name)
        if requires_confirm:
            description = f"{description} (confirm='approve')"
        if more_in:
            description = f"{description} More actions: {'/'.join(more_in)} package."
        # Append skill guide hint — lightweight pointer, ~5 tokens.
        # Skip generic tools referenced by 3+ skills (e.g. sn_query) — hint would be arbitrary.
        skill_uris = self._tool_to_skills.get(tool_name)
        if self._include_skill_hints and skill_uris and len(skill_uris) <= 2:
            description = f"{description} → {skill_uris[0]}"
        return description

    # ------------------------------------------------------------------
    # Resource handlers (skills as MCP resources)
    # ------------------------------------------------------------------

    async def _list_resources_impl(self) -> List[types.Resource]:
        """Return all skill guides as MCP resources."""
        resources: List[types.Resource] = []
        for uri, name, description, category, _tools, content in self._skill_entries:
            resources.append(
                types.Resource(
                    uri=str(uri),
                    name=f"{category}/{name}",
                    description=description,
                    mime_type="text/markdown",
                    size=len(content.encode("utf-8")),
                )
            )
        return resources

    async def _list_resource_templates_impl(self) -> List[types.ResourceTemplate]:
        """Advertise the skill URI template for discovery."""
        if not self._skill_entries:
            return []
        return [
            types.ResourceTemplate(
                uri_template="skill://{category}/{name}",
                name="Skill Guide",
                description="Workflow guide for ServiceNow operations. Pull on-demand for SOP details.",
                mime_type="text/markdown",
            )
        ]

    def _attach_downloaded_resources(
        self, result: Dict[str, Any]
    ) -> tuple[Dict[str, Any], List[types.ResourceLink]]:
        """Add pull-based MCP links to successful attachment download results."""
        updated: Dict[str, Any] = {**result}
        direct = bool(updated.get("success") and updated.get("saved_path"))
        if direct:
            file_results = [updated]
        else:
            original_files = updated.get("files")
            if not isinstance(original_files, list):
                return updated, []
            copied_files = [
                dict(item) if isinstance(item, dict) else item for item in original_files
            ]
            updated["files"] = copied_files
            file_results = [
                item
                for item in copied_files
                if isinstance(item, dict) and item.get("success") and item.get("saved_path")
            ]

        source = updated.get("instance_source")
        source_instance = source.get("alias", "") if isinstance(source, dict) else ""
        links: List[types.ResourceLink] = []
        for item in file_results:
            try:
                entry = self._attachment_resources.register(
                    item["saved_path"],
                    file_name=str(item.get("file_name") or "attachment"),
                    mime_type=item.get("content_type"),
                    source_instance=source_instance,
                )
            except AttachmentResourceTooLarge as exc:
                item["resource_available"] = False
                item["resource_unavailable_reason"] = (
                    f"File saved to {item['saved_path']}; MCP resource not created: {exc}"
                )
                item["resource_next_action"] = (
                    "Use saved_path when the MCP server and agent share a filesystem."
                )
                continue
            except AttachmentResourceError as exc:
                logger.warning("Could not register downloaded attachment resource: %s", exc)
                item["resource_available"] = False
                item["resource_unavailable_reason"] = str(exc)
                continue

            item["resource_available"] = True
            item["resource_uri"] = entry.uri
            item["resource_expires_in_seconds"] = self._attachment_resources.ttl_seconds
            item["resource_next_action"] = (
                "When file content is needed, read resource_uri with MCP resources/read."
            )
            links.append(
                types.ResourceLink(
                    type="resource_link",
                    uri=str(entry.uri),
                    name=entry.file_name,
                    description=(
                        "Downloaded ServiceNow attachment. Read this resource only when the file "
                        "content is needed."
                    ),
                    mime_type=entry.mime_type,
                    size=entry.size_bytes,
                )
            )

        if links:
            updated["safety_notice"] = (
                "File written to saved_path; bytes are not in this response. "
                "Use the returned ResourceLink only when file content is needed."
            )
        return updated, links

    async def _read_resource_impl(self, uri) -> list:
        """Read a skill guide or an explicitly requested attachment resource."""
        uri_str = str(uri)
        if is_attachment_resource_uri(uri_str):
            if "download_attachment" not in self.enabled_tool_names:
                raise ValueError(
                    "Attachment resources are unavailable because download_attachment "
                    "is disabled in the current tool package."
                )
            try:
                entry, attachment_bytes = self._attachment_resources.read(uri_str)
            except AttachmentResourceError as exc:
                raise ValueError(str(exc)) from exc
            return [
                types.BlobResourceContents(
                    uri=str(entry.uri),
                    mime_type=entry.mime_type,
                    blob=base64.b64encode(attachment_bytes).decode("ascii"),
                )
            ]
        for skill_uri, _name, _desc, _cat, _tools, content in self._skill_entries:
            if skill_uri == uri_str:
                return [
                    types.TextResourceContents(uri=uri, text=content, mime_type="text/markdown")
                ]
        raise ValueError(f"Resource not found: {uri_str}")

    async def _list_tools_impl(self) -> List[types.Tool]:
        """Implementation for the list_tools MCP endpoint."""
        if self._tool_list_cache is not None:
            return list(self._tool_list_cache)

        tool_list: List[types.Tool] = []

        logger.info(
            f"Listing tools for package '{self.current_package_name}'. Enabled tool count: {len(self.enabled_tool_names)}"
        )
        if not self.enabled_tool_names and self.current_package_name != "none":
            logger.warning(
                f"No tools enabled for package '{self.current_package_name}'! Check tool_packages.yaml names."
            )

        # Add the introspection tool if not 'none' package
        if self.current_package_name != "none":
            # (introspection tool code remains)
            tool_list.append(
                types.Tool(
                    name="list_tool_packages",
                    description="Lists available tool packages and the currently loaded one.",
                    input_schema={
                        "type": "object",
                        "properties": {},
                    },
                )
            )
            if self.instance_contexts:
                tool_list.append(
                    types.Tool(
                        name="list_instances",
                        description="List configured ServiceNow instances and the active instance.",
                        input_schema={"type": "object", "properties": {}},
                    )
                )
                tool_list.append(
                    types.Tool(
                        name="compare_instances",
                        description="Read-only compare records across two instances. Batch: scope_file/tables + save_dir writes files.",
                        input_schema={
                            "type": "object",
                            "properties": {
                                "source": {"type": "string"},
                                "target": {"type": "string"},
                                "table": {"type": "string"},
                                "key_field": {"type": "string"},
                                "query": {"type": "string"},
                                "fields": {"type": "string"},
                                "ignore_fields": {"type": "array", "items": {"type": "string"}},
                                "hunk": {
                                    "type": "integer",
                                    "description": "output=full: show only this diff hunk (1-based).",
                                },
                                "limit": {"type": "integer", "default": 100},
                                "output": {
                                    "type": "string",
                                    "enum": ["summary", "compact", "full"],
                                    "default": "compact",
                                },
                                "normalize_strings": {"type": "boolean", "default": True},
                                "scope_file": {
                                    "type": "string",
                                    "description": "Batch: JSON {noise_fields, live:[{table,query,content_fields}]}.",
                                },
                                "tables": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "Batch: [{table, query?, content_fields?}], whole tables.",
                                },
                                "noise_fields": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Batch: a row differing only in these counts as same.",
                                },
                                "save_dir": {
                                    "type": "string",
                                    "description": "Batch: writes <table>.json + apps.json here; returns totals.",
                                },
                            },
                            "required": ["source", "target"],
                        },
                    )
                )

        # Iterate through defined tools and add enabled ones
        for tool_name, definition in self.tool_definitions.items():
            if tool_name in self.enabled_tool_names:
                (
                    _impl_func,
                    params_model,
                    _return_annotation,
                    description,
                    _serialization,
                ) = definition
                try:
                    schema = _get_tool_schema(params_model)
                    allowed = self._active_action_allowlists.get(tool_name)
                    if allowed is not None:
                        fields_by_action = getattr(params_model, "_FIELDS_BY_ACTION", None)
                        schema = _narrow_action_schema(schema, allowed, fields_by_action)
                    # A package that exposes only a bundle's read actions needs no
                    # confirm: the call handler already lets those through without
                    # an approval, so advertising it is dead weight on every request.
                    is_write = self._exposes_writes(tool_name)
                    if is_write:
                        schema = self._inject_confirmation_schema(schema, tool_name)
                    if self.instance_contexts:
                        # Multi-instance: any tool may target a named instance.
                        # Writes additionally get `confirm_instance`, which the
                        # call handler already demands to route one write to a
                        # non-active target. Advertising it on reads only is what
                        # made cross-instance deploys look impossible.
                        schema = self._inject_instance_schema(
                            schema, writable=is_write, tool_name=tool_name
                        )
                    tool_list.append(
                        types.Tool(
                            name=tool_name,
                            description=self._augment_tool_description(
                                tool_name,
                                description,
                                requires_confirm=is_write,
                                more_in=self._packages_with_more_actions(tool_name)[:1],
                            ),
                            input_schema=schema,
                        )
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to generate schema for tool '{tool_name}': {e}", exc_info=True
                    )

        logger.debug(f"Listing {len(tool_list)} tools for package '{self.current_package_name}'.")
        self._tool_list_cache = tool_list
        return tool_list

    async def _call_tool_impl(self, name: str, arguments: dict) -> list[types.ContentBlock]:
        """
        Implementation for the call_tool MCP endpoint.
        Handles argument parsing, tool execution, result serialization (to string),
        and returning a list containing a single TextContent object.

        Args:
            name: The name of the tool to call.
            arguments: The arguments for the tool as a dictionary.

        Returns:
            A TextContent result, plus ResourceLink items for downloaded attachments.

        Raises:
            ValueError: If the tool is unknown, disabled, or if arguments are invalid.
        """
        logger.info(f"Received call_tool request for tool '{name}'")
        # Back-compat: route deprecated tool names to their replacement WITHOUT
        # listing the old name (keeps the tool surface clean; old callers/allowlists
        # still work). The renamed tool's clearer name is the only one advertised.
        if name in _DEPRECATED_TOOL_ALIASES:
            new_name = _DEPRECATED_TOOL_ALIASES[name]
            logger.info("Tool '%s' is deprecated; routing to '%s'.", name, new_name)
            name = new_name
        # Handle the introspection tool separately
        if name == "list_tool_packages":
            if self.current_package_name == "none":
                raise ValueError(
                    "Tool 'list_tool_packages' is not available in the 'none' package."
                )
            result_dict = self._list_tool_packages_impl()
            serialized_string = json_fast.dumps(result_dict)
            # Return a list with a TextContent object
            return [types.TextContent(type="text", text=serialized_string)]
        if name == "list_instances":
            if not self.instance_contexts:
                raise ValueError("Tool 'list_instances' is available only in multi-instance mode.")
            return self._logged_builtin_result(name, arguments, self._list_instances_impl)
        if name == "compare_instances":
            if not self.instance_contexts:
                raise ValueError(
                    "Tool 'compare_instances' is available only in multi-instance mode."
                )
            if arguments.get("scope_file") or arguments.get("tables"):
                return self._logged_builtin_result(
                    name, arguments, lambda: self._compare_instances_batch(arguments)
                )
            return self._logged_builtin_result(
                name, arguments, lambda: self._compare_instances_impl(arguments)
            )

        # Check enabled-set FIRST. With lazy discovery `tool_definitions` only
        # holds enabled tools, so the "Unknown tool" check below would eclipse
        # the friendlier "available in <pkg>" message if we checked it first.
        if name not in self.enabled_tool_names:
            available_in = [
                pkg
                for pkg, tools in self.package_definitions.items()
                if tools and name in tools and pkg != "none"
            ]
            if available_in:
                raise ValueError(
                    f"Tool '{name}' is not available in the current package '{self.current_package_name}'. "
                    f"This tool is available in: {available_in}. "
                    f"Switch by setting MCP_TOOL_PACKAGE environment variable. "
                    f"Alternatively, use sn_query for basic read operations."
                )
            # Tool name is genuinely unknown OR registered but not packaged
            if name not in self.tool_definitions:
                raise ValueError(f"Unknown tool: {name}")
            raise ValueError(
                f"Tool '{name}' exists but is not included in any active package. "
                f"Use sn_query to access the underlying table directly."
            )
        if name not in self.tool_definitions:
            raise ValueError(f"Unknown tool: {name}")

        # Reserved `instance` arg: route this one read-only call to a named
        # non-active instance (e.g. peek at test while active is dev). Write
        # tools are never redirected — switching write targets needs a server
        # restart with SERVICENOW_ACTIVE_INSTANCE. Resolve + strip here so the
        # tool's Pydantic model never sees `instance`.
        call_config = self.config
        call_auth_manager = self.auth_manager
        # Set when an authorized single-call cross-instance write routes to a
        # named non-active instance; used to scope the guards + echo to it.
        cross_instance_ctx: Optional[Dict[str, Any]] = None
        # A read-only diff of a local copy has exactly one meaningful server: the
        # one it was downloaded from, which the tree records. Refusing with
        # "retry with instance='dev'" made the caller spend a round trip to tell
        # us what we already knew (8 of them in a week of logs). Writes are not
        # routed here — a push to another instance keeps its explicit approval.
        auto_routed_to = self._auto_route_diff_to_origin(name, arguments)
        target_alias = arguments.pop(INSTANCE_FIELD, None)
        if target_alias is not None:
            target_alias = str(target_alias).strip()
            ctx = self.instance_contexts.get(target_alias)
            if not ctx:
                available = sorted(self.instance_contexts) or ["(none configured)"]
                raise ValueError(
                    f"instance '{target_alias}' is not configured. "
                    f"Set it in SERVICENOW_INSTANCE_CONFIG. Available: {available}."
                )
            if "config_error" in ctx:
                raise ValueError(
                    f"instance '{target_alias}' is configured but unusable: "
                    f"{ctx['config_error']} Fix SERVICENOW_INSTANCE_CONFIG (or set the "
                    "referenced environment variable) and restart the MCP server."
                )
            if self._is_read_only_call(name, arguments):
                # Read-only: route this single call to the named instance.
                call_config = ctx["config"]
                call_auth_manager = ctx["auth_manager"]
            elif target_alias != self.active_instance_alias:
                # Single-call cross-instance write. Allowed ONLY with a strong,
                # target-naming approval (confirm_instance == target) AND the
                # target allowing writes. Routed below via a scoped active-swap so
                # the write guards, the write, and the echo ALL see the target —
                # never "guard dev, write test". The active instance is restored
                # right after this call (no persistent swap to forget to revert).
                confirm_instance = str(arguments.get(CONFIRM_INSTANCE_FIELD, "")).strip()
                switched_on = self._browser_write_switch(name, target_alias, confirm_instance)
                if (
                    name in BROWSER_WRITE_TOOLS
                    and not switched_on
                    and not ctx["definition"].allow_writes
                ):
                    raise ValueError(self._browser_write_question(target_alias))
                owner_call = not ctx["definition"].allow_writes and self._is_owner_action(
                    name, arguments
                )
                if owner_call and not self._owner_approved(name, arguments, target_alias):
                    raise ValueError(self._owner_question(name, arguments, target_alias))
                if not owner_call and confirm_instance != target_alias and not switched_on:
                    # A read flipped to a write by one argument (evaluate) must say
                    # so, or "would write" reads as a wrong refusal and the caller
                    # drops the read instead of passing the approval.
                    why = (
                        f"'{name}' with {'/'.join(sorted(ARG_TRIGGERED_WRITE_ARGS[name]))} counts "
                        "as a write (a JS expression can fetch or post), so "
                        if is_arg_triggered_write(name, arguments)
                        else ""
                    )
                    raise ValueError(
                        f"{why}'{name}' would write to the NON-active instance '{target_alias}' "
                        f"(active is '{self.active_instance_alias}'). This needs explicit "
                        f"acknowledgement of the target: pass {CONFIRM_INSTANCE_FIELD}="
                        f"'{target_alias}' AND {CONFIRM_FIELD}='{CONFIRM_VALUE}'. Only this one "
                        "write goes there. Do NOT edit config/env to switch instances. For "
                        "promoting many records, prefer an Update Set."
                    )
                if (
                    not ctx["definition"].allow_writes
                    and name not in BROWSER_WRITE_TOOLS
                    and not owner_call
                ):
                    raise ValueError(
                        f"Instance '{target_alias}' is read-only (allow_writes=false); "
                        "cannot write to it. To ship a change there, export it from the "
                        "source instance with export_record_xml(table=..., sys_ids=[...]) "
                        "and have the user import the .xml on the target — or promote via "
                        "an Update Set. There is no skill or setting that writes to a "
                        "read-only instance; do not invent one."
                    )
                cross_instance_ctx = ctx
                call_config = ctx["config"]
                call_auth_manager = ctx["auth_manager"]
            # else: write naming the already-active instance — accept it as-is
            # (no redirect needed; falls through to the active config).

        # Per-package action allowlist: defense-in-depth against an LLM
        # invoking an action the schema didn't advertise. Runs before the
        # confirm gate so out-of-allowlist calls fail cleanly even if
        # confirm='approve' was passed.
        allowed_actions = self._active_action_allowlists.get(name)
        if allowed_actions is not None:
            action_val = arguments.get("action")
            if action_val not in allowed_actions:
                raise ValueError(
                    f"Action '{action_val}' is not available for '{name}' "
                    f"in package '{self.current_package_name}'. "
                    f"Allowed: {sorted(allowed_actions)}."
                    + (
                        f" It is available in: {', '.join(more)} — ask the user to switch "
                        "MCP_TOOL_PACKAGE and restart; do not work around it with sn_query."
                        if (more := self._packages_with_more_actions(name))
                        else ""
                    )
                )

        if not self._active_instance_allows_tool_write(name, arguments):
            if name in BROWSER_WRITE_TOOLS:
                raise ValueError(
                    self._browser_write_question(str(self.active_instance_meta.get("alias")))
                )
            if self._is_owner_action(name, arguments):
                raise ValueError(
                    self._owner_question(
                        name, arguments, str(self.active_instance_meta.get("alias"))
                    )
                )
            raise ValueError(
                f"Active instance '{self.active_instance_meta.get('alias')}' is read-only "
                "(allow_writes=false). This is fixed at server startup and CANNOT be changed "
                "at runtime. Do NOT edit .mcp.json / config / env files to flip allow_writes "
                "or switch SERVICENOW_ACTIVE_INSTANCE — it has no effect until a restart and "
                "is not a valid workaround. Ask the user to restart the server with the target "
                "instance active (allow_writes=true), or to make the change directly in "
                "ServiceNow. To ship an already-made change here, export it from the source "
                "instance with export_record_xml(table=..., sys_ids=[...]) and have the user "
                "import the .xml — or promote via an Update Set. There is no skill that "
                "writes to a read-only instance; do not invent one."
            )

        # Write guards: block writes against wrong/denied/bloated update sets,
        # raw Flow Designer table writes, and publish-class actions without
        # extra confirmation. Read-only calls skip this. Runs before confirm
        # so unsafe writes fail with a specific, actionable message.
        from servicenow_mcp.policies import (
            run_post_confirm_guards,
            run_write_guards,
            strip_guard_fields,
            update_set_context,
        )
        from servicenow_mcp.policies.write_guards import strip_post_confirm_fields

        with self._scoped_active_instance(cross_instance_ctx):
            run_write_guards(
                self, name, arguments, preview=self._is_guarded_dry_run(name, arguments)
            )
        arguments = strip_guard_fields(arguments)

        # Safety check for mutating actions: require confirmation
        requires_confirmation = self._is_blocked_mutating_tool(name)
        # manage_X tools: bypass confirm for declared read-only sub-actions.
        # This keeps the prefix-based gate simple while still letting the
        # bundle host list/get without per-call confirm friction.
        if requires_confirmation and name.startswith("manage_"):
            read_actions = MANAGE_READ_ACTIONS.get(name)
            if read_actions and arguments.get("action") in read_actions:
                requires_confirmation = False

        is_guarded_preview = requires_confirmation and self._is_guarded_dry_run(name, arguments)
        if is_guarded_preview:
            # A preview writes nothing: run_with_dry_run_guard stops the first
            # write for any tool whose params carry dry_run. Asking for approval
            # to look made callers skip the preview and guess from a query.
            requires_confirmation = False

        if requires_confirmation:
            confirmation = str(arguments.get(CONFIRM_FIELD, "")).lower().strip()
            if confirmation != CONFIRM_VALUE:
                from servicenow_mcp.policies.write_guards import preview_hint

                hint = preview_hint(name)
                raise ValueError(
                    f"This action for '{name}' will modify or delete data. "
                    f"To proceed, please add the parameter {CONFIRM_FIELD}='{CONFIRM_VALUE}' to your request "
                    "to confirm you want to execute this." + (f" {hint}" if hint else "")
                )
            logger.info("Executing confirmed action: tool=%s", name)

        # Post-confirm network guards (concurrent-edit G3/G8, duplicate-create
        # G9) run HERE — after the confirm gate — so an unconfirmed mutation is
        # rejected above without any network call. They make one live remote read
        # to block a blind overwrite of a concurrent edit or a silent duplicate.
        # The same holds for these guards: each answers "may this WRITE land?"
        # (update set G11, concurrent edit, duplicate), and a preview lands
        # nothing. Running them made a scaffold dry_run stop on the update-set
        # question before it could show what it would create.
        if not is_guarded_preview:
            with self._scoped_active_instance(cross_instance_ctx):
                run_post_confirm_guards(self, name, arguments)
        arguments = strip_post_confirm_fields(
            arguments, keep=self.tool_definitions[name][1].model_fields
        )

        # Strip the confirmation fields before passing to the tool
        arguments = {
            k: v for k, v in arguments.items() if k not in (CONFIRM_FIELD, CONFIRM_INSTANCE_FIELD)
        }

        # Get tool definition (we don't need the serialization hint anymore)
        definition = self.tool_definitions[name]
        impl_func, params_model, _return_annotation, _description, _serialization = definition

        # Validate and parse arguments using the Pydantic model
        try:
            params = params_model(**arguments)
            logger.debug(f"Parsed arguments for tool '{name}': {params}")
        except ValidationError as e:
            logger.error(f"Invalid arguments for tool '{name}': {e}", exc_info=True)
            raise ValueError(f"Invalid arguments for tool '{name}': {e}") from e
        except Exception as e:
            logger.error(
                f"Unexpected error parsing arguments for tool '{name}': {e}", exc_info=True
            )
            raise ValueError(f"Failed to parse arguments for tool '{name}': {e}") from e

        # Execute the tool implementation function.
        # DEFAULT: synchronously on the event-loop thread. asyncio.to_thread() was
        # removed from the default path because Playwright (browser auth) requires
        # execution on the thread that created its event loop — a separate thread
        # crashes MFA/SSO login flows. Whitelisted heavy DATA tools (no Playwright)
        # may opt into a worker thread to stream progress; see _invoke_impl.
        try:
            cut_token = stored_value_check.begin()
            try:
                result = await self._invoke_impl(
                    name, impl_func, call_config, call_auth_manager, params
                )
            finally:
                cut_on_save = stored_value_check.end(cut_token)
            logger.debug(f"Raw result type from tool '{name}': {type(result)}")
            # Local write journal (append-only, ~/.mfa_servicenow_mcp/write_journal):
            # guards prevent accidents, the journal PROVES what happened. Only
            # confirmed writes are recorded; best-effort, never blocks the call.
            if requires_confirmation:
                record_write(
                    call_config.instance_url,
                    _journal_username(call_config),
                    name,
                    arguments,
                    outcome=self._result_outcome(result),
                    target_alias=target_alias,
                )
        except Exception as e:
            logger.error(f"Error executing tool '{name}': {e}", exc_info=True)
            # A bare assert has no text, and an empty error tells the caller nothing.
            error_str = str(e) or f"{type(e).__name__} inside {name}, with no message"
            if requires_confirmation:
                record_write(
                    call_config.instance_url,
                    _journal_username(call_config),
                    name,
                    arguments,
                    outcome="error",
                    error=error_str,
                    target_alias=target_alias,
                )
            # Detect auth-related failures and provide actionable guidance to the LLM
            is_auth_error = any(
                marker in error_str.lower()
                for marker in [
                    "browser session expired",
                    "browser login",
                    "re-authentication",
                    "mfa",
                    "login is currently in progress",
                ]
            )
            if is_auth_error:
                error_result = {
                    "success": False,
                    "error": error_str,
                    "error_type": "auth_session_expired",
                    "tool": name,
                    "action_required": (
                        "The ServiceNow browser session needs re-authentication. "
                        "A browser window should open (or has opened) for the user to complete MFA/SSO login. "
                        "Please inform the user and retry this tool call after they complete authentication. "
                        "Do NOT repeatedly call tools while authentication is pending."
                    ),
                }
            else:
                error_result = {"success": False, "error": error_str, "tool": name}
            serialized_string = json_fast.dumps(error_result)
            return [types.TextContent(type="text", text=serialized_string)]

        if (
            name == "diff_local_component"
            and arguments.get("provenance")
            and isinstance(result, dict)
            and result.get("mode") == "compare_local_roots"
        ):
            result = self._attach_provenance(result, call_config, call_auth_manager)
        if (
            name == "diff_local_component"
            and arguments.get("save_to")
            and isinstance(result, dict)
            and result.get("mode") == "compare_local_roots"
        ):
            from servicenow_mcp.tools.sync_tools import save_compare_result

            result = save_compare_result(result, str(arguments["save_to"]))

        # Multi-instance visibility: stamp the instance this call actually hit
        # so a wrong-target action can't pass silently. New dict — never mutate
        # the tool result. Echo wins on the (practically impossible) key clash so
        # the stamp always reflects reality.
        echo = self._instance_echo(name, arguments, target_alias)
        if echo and isinstance(result, dict):
            result = {**result, **echo}
        if name in BROWSER_WRITE_TOOLS and self.browser_writes_on and isinstance(result, dict):
            # Said on every call while on, so nobody forgets the switch is up — in
            # full the first time, then one short line (a run makes hundreds of calls).
            on = ", ".join(sorted(self.browser_writes_on))
            full = on not in self.browser_writes_warned
            self.browser_writes_warned.add(on)
            result = {
                **result,
                "browser_writes_on": (
                    f"WARNING: browser writes are ON for {on}"
                    " (read-only to the API). Every save, submit or approval in the debug window "
                    "there is REAL data under the signed-in user, until this MCP session ends "
                    "(/mcp). Stay inside what the user asked to test."
                    if full
                    else f"ON for {on}: real data, until /mcp."
                ),
            }
            if self.browser_writes_unlocked_now:
                # The switch went up on this call: the person is told so, in the
                # same words every time, not whatever this session improvises.
                unlocked = sorted(self.browser_writes_unlocked_now)
                self.browser_writes_unlocked_now.clear()
                result["browser_writes_unlocked"] = {
                    "relay": browser_write_text.RELAY_RULE,
                    "tell_user": {
                        alias: browser_write_text.localized(browser_write_text.UNLOCKED, alias)
                        for alias in unlocked
                    },
                }

        if auto_routed_to and isinstance(result, dict):
            result = {
                **result,
                "auto_routed": (
                    f"Read from '{auto_routed_to}', the instance this local copy was "
                    f"downloaded from (active is '{self.active_instance_alias}')."
                ),
            }

        # Awareness (non-blocking): stamp which update set + scope this write
        # landed in, so a write captured into the wrong set — e.g. one another
        # terminal switched the session to — is fully visible rather than silent.
        # Writes only; new dict (never mutate the tool result); fail-open.
        if not self._is_read_only_call(name, arguments):
            # Any write can change what a cached expensive read (flow get_detail)
            # returns — including a click in the debug window, which is how a flow
            # is edited at all. The cache had no caller of this: "verify with
            # get_detail" right after a Workflow Studio edit could get the tree
            # from before it, for up to the TTL. A re-read is cheap; that is not.
            from servicenow_mcp.tools.sn_api import invalidate_read_cache

            invalidate_read_cache()
        if cut_on_save and isinstance(result, dict):
            # The write landed, but not as sent (cut, ignored, or changed): a
            # "Created 'X'" over a cut X sent the caller back three times.
            result = {
                **result,
                "stored_not_as_sent": cut_on_save,
                "stored_note": stored_value_check.describe(cut_on_save),
            }
        if isinstance(result, dict) and not self._is_read_only_call(name, arguments):
            with self._scoped_active_instance(cross_instance_ctx):
                us_ctx = update_set_context(self, name, arguments, result)
            if us_ctx:
                result = {**result, "update_set_context": us_ctx}

        resource_links: List[types.ResourceLink] = []
        if name == "download_attachment" and isinstance(result, dict):
            result, resource_links = self._attach_downloaded_resources(result)

        # Serialize the result to a string (preferably JSON) using the helper
        serialized_string = serialize_tool_output(result, name)
        # Observability: the debug line below shows only the first 500 chars, so a
        # per-field clip (marker sits at ~char 50000) is invisible there — which is
        # exactly why source-body truncation could bite silently. Surface a signal
        # (marker count + size) WITHOUT dumping the body, so truncation is auditable.
        _clip_count = serialized_string.count("(truncated, original length:")
        if _clip_count:
            logger.info(
                "tool '%s': output carries %d truncated field(s) (serialized %d chars) — "
                "a source-body read may be clipped; verify the tool uses an untruncated fetch",
                name,
                _clip_count,
                len(serialized_string),
            )
        logger.debug(f"Serialized value for tool '{name}': {serialized_string[:500]}...")

        # Keep the JSON TextContent first for backwards compatibility. Resource
        # links are pointers only; bytes move on a separate resources/read call.
        return [types.TextContent(type="text", text=serialized_string), *resource_links]

    def _logged_builtin_result(
        self, name: str, arguments: Dict[str, Any], impl: Callable[[], Dict[str, Any]]
    ) -> list[types.ContentBlock]:
        """Run a server-owned tool with the same log trail as the generic path.

        These tools return before the generic path, which is where arguments,
        results and the outcome are logged. Without this a compare_instances call
        that waited out another terminal's login and failed left only its
        "Received" line: nothing said what it compared, or that it failed.
        """
        logger.debug(f"Parsed arguments for tool '{name}': {arguments}")
        try:
            serialized_string = json_fast.dumps(impl())
        except Exception as exc:
            logger.warning("Tool '%s' failed: %s", name, exc)
            raise
        logger.debug(f"Serialized value for tool '{name}': {serialized_string[:500]}...")
        return [types.TextContent(type="text", text=serialized_string)]

    def _progress_channel(self):
        """Return (progress_token, session) for the in-flight request, or
        (None, None) when there is no request context or the client did not
        request progress (no progressToken in the call's _meta)."""
        ctx = _REQUEST_CTX.get()
        if ctx is None:
            return None, None
        # 2.x parses `_meta` into a dict keyed by field name, not the wire alias.
        meta = getattr(ctx, "meta", None) or {}
        token = meta.get("progress_token")
        if token is None:
            return None, None
        return token, getattr(ctx, "session", None)

    async def _invoke_impl(self, name, impl_func, call_config, call_auth_manager, params):
        """Dispatch a tool, streaming progress when it is worthwhile and safe.

        Default path (everything except whitelisted heavy data tools, or any tool
        when the client did not subscribe): run synchronously on the event-loop
        thread — preserves the browser-auth invariant (Playwright needs its
        creating thread).

        Streaming path (whitelisted DATA tool + subscribed client): run in a
        worker thread and bridge each emit_progress() call back to the loop as an
        MCP progress notification. A failed notification never breaks the tool.
        """
        impl_func = _restore_session_if_set_named(name, impl_func, params)
        progress_token, session = self._progress_channel()
        if session is None or not _should_stream_progress(name, progress_token):
            return run_with_dry_run_guard(impl_func, call_config, call_auth_manager, params)

        # One warning per CALL, not per emit: a client that dropped its
        # notification socket fails on every milestone, and the second message
        # says nothing the first did not. Per-call because `_report` is built
        # per call, so the cell resets on its own.
        announced = []

        def _report(progress, total, message):
            # Runs in the worker thread; hop back to the loop to send the notice.
            # report_progress rides THIS request's channel and stamps the
            # caller's token itself. The connection-wide channel 1.x used
            # (send_progress_notification without a request id) is a no-op
            # sentinel on a 2026-07-28 HTTP connection: the notice would be
            # dropped at debug level with nothing raised.
            try:
                anyio.from_thread.run(session.report_progress, progress, total, message)
            except Exception as exc:  # noqa: BLE001 - progress must never break the tool
                # Swallowed on purpose — but not silently. This channel went
                # dead for two days under anyio 4.15 (its lazy imports meant
                # `anyio.from_thread` was only ever an attribute because some
                # other library happened to import it) and the only trace was a
                # debug line nobody runs at. A subscribed client that receives
                # nothing is exactly the absence-reported-as-fine shape this
                # repo keeps finding, so the first failure of a call says so at
                # a level that is on by default.
                if not announced:
                    announced.append(True)
                    logger.warning(
                        "Progress notifications are not reaching the client for %s "
                        "(%s: %s); the tool itself is unaffected.",
                        name,
                        type(exc).__name__,
                        exc,
                    )
                logger.debug("send_progress_notification failed; ignoring", exc_info=True)

        def _worker():
            with use_progress_emitter(_report):
                return run_with_dry_run_guard(impl_func, call_config, call_auth_manager, params)

        return await anyio.to_thread.run_sync(_worker)

    def _is_guarded_dry_run(self, name: str, arguments: Dict[str, Any]) -> bool:
        """True when this call is a preview the dry-run guard will hold to no write.

        Only for a tool whose params model HAS dry_run: on any other tool the
        argument is dropped by validation, the guard never engages, and the call
        writes for real — so it keeps its confirm.
        """
        value = arguments.get("dry_run")
        if not (value is True or str(value).strip().lower() == "true"):
            return False
        definition = self.tool_definitions.get(name)
        params_model = definition[1] if definition else None
        fields = getattr(params_model, "model_fields", {}) or {}
        return "dry_run" in fields

    @contextlib.contextmanager
    def _scoped_active_instance(self, ctx: Optional[Dict[str, Any]]):
        """Temporarily make `ctx`'s instance the active one, then restore.

        Used to scope an authorized single-call cross-instance write so the
        write guards and the update-set echo read the SAME instance the write
        targets — never "guard the active instance, write a different one". A
        no-op when ctx is None. Restores on every exit path (return or raise),
        so the active instance is never left swapped. Safe because tool dispatch
        is serialized on the event-loop thread (impl funcs run synchronously).
        """
        if ctx is None:
            yield
            return
        saved = (
            self.config,
            self.auth_manager,
            self.active_instance_alias,
            self.active_instance_meta,
        )
        try:
            self.config = ctx["config"]
            self.auth_manager = ctx["auth_manager"]
            self.active_instance_alias = ctx["definition"].alias
            self.active_instance_meta = self._active_instance_meta()
            yield
        finally:
            (
                self.config,
                self.auth_manager,
                self.active_instance_alias,
                self.active_instance_meta,
            ) = saved

    def _is_read_only_call(self, tool_name: str, arguments: Dict[str, Any]) -> bool:
        if is_arg_triggered_write(tool_name, arguments):
            # A read tool called with a mutating argument. Consulted from the
            # same table write_guards uses, so the two classifiers cannot drift.
            return False
        if tool_name in MANAGE_READ_ACTIONS:
            return arguments.get("action") in MANAGE_READ_ACTIONS[tool_name]
        return not self._is_blocked_mutating_tool(tool_name)

    def _active_instance_allows_tool_write(self, tool_name: str, arguments: Dict[str, Any]) -> bool:
        if self._is_read_only_call(tool_name, arguments):
            return True
        if self.active_instance_meta.get("allow_writes", True):
            return True
        alias = str(self.active_instance_meta.get("alias") or "")
        if self._is_owner_action(tool_name, arguments):
            return self._owner_approved(tool_name, arguments, alias)
        # The debug window may write on a read-only instance once it is named.
        return self._browser_write_switch(
            tool_name, alias, str(arguments.get(CONFIRM_INSTANCE_FIELD, "")).strip()
        )

    @staticmethod
    def _is_owner_action(tool_name: str, arguments: Dict[str, Any]) -> bool:
        return arguments.get("action") in OWNER_APPROVED_ACTIONS.get(tool_name, frozenset())

    def _owner_approved(self, tool_name: str, arguments: Dict[str, Any], alias: str) -> bool:
        """A preview writes nothing; the write needs the instance named for this call."""
        if self._is_guarded_dry_run(tool_name, arguments):
            return True
        return bool(alias) and str(arguments.get(CONFIRM_INSTANCE_FIELD, "")).strip() == alias

    @staticmethod
    def _owner_question(tool_name: str, arguments: Dict[str, Any], alias: str) -> str:
        return (
            f"'{alias}' is READ-ONLY to this MCP (allow_writes=false). {tool_name} "
            f"action='{arguments.get('action')}' may still run there for this one call, "
            "because it only groups update sets and changes no source. Run it with "
            "dry_run=true first (no approval needed), show the user what it would write "
            f"on '{alias}', and ask. Only on a yes that names {alias}, retry with "
            f"{CONFIRM_INSTANCE_FIELD}='{alias}'. Never answer for them; every call is "
            "asked again."
        )

    # Each yes is a separate call the tool refuses until the last, so switching
    # on takes three questions put to the user, not one flag the model sets.
    BROWSER_WRITE_QUESTIONS = browser_write_text.QUESTIONS

    def _browser_write_question(self, alias: str) -> str:
        asked = self.browser_write_asks.get(alias, 0)
        question = self.BROWSER_WRITE_QUESTIONS[min(asked, 2)]
        return (
            f"{self._browser_write_warning(alias)} Approval {asked}/3 so far. Ask the user "
            f"this question and wait for their answer. {browser_write_text.RELAY_RULE}\n"
            f"{browser_write_text.as_lines(question, alias)}\n"
            f"Only on a yes that names {alias}, retry with {CONFIRM_INSTANCE_FIELD}='{alias}'."
        )

    @staticmethod
    def _browser_write_warning(alias: str) -> str:
        return (
            f"STOP — '{alias}' is READ-ONLY to this MCP (allow_writes=false). Someone decided "
            "nothing here gets written. The debug window can still click and type on it, and "
            f"every Save / Submit / Order / Approve it presses CREATES OR CHANGES REAL DATA on "
            f"'{alias}', recorded under the signed-in (or impersonated) user, and it may fire "
            "notifications, approvals and workflows to real people. Nothing undoes it. Ask the "
            "user — three separate questions, one per retry; the third yes switches browser "
            "writes ON for the rest of this MCP session (until /mcp). Never answer them on "
            "your own judgment, and never for a production instance unless the user says "
            "production by name."
        )

    def _browser_write_switch(self, tool_name: str, alias: str, confirm_instance: str) -> bool:
        """Whether the debug window may write on ``alias`` now. Naming it in
        confirm_instance turns it on for the rest of this session."""
        if tool_name not in BROWSER_WRITE_TOOLS or not alias:
            return False
        if confirm_instance == alias and alias not in self.browser_writes_on:
            self.browser_write_asks[alias] = self.browser_write_asks.get(alias, 0) + 1
            if self.browser_write_asks[alias] >= len(self.BROWSER_WRITE_QUESTIONS):
                self.browser_writes_on.add(alias)
                self.browser_writes_unlocked_now.add(alias)
        return alias in self.browser_writes_on

    def _instance_echo(
        self, tool_name: str, arguments: Dict[str, Any], target_alias: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Stamp which instance a call actually hit (multi-instance mode only).

        Deterministic visibility, not an LLM-supplied arg, so the model can't
        ignore or spoof it: every write echoes its target instance, and any read
        routed elsewhere via `instance=` echoes its source. This lets a
        wrong-instance action surface in the response instead of relying on the
        LLM to track the active target. Returns None in legacy single-instance
        mode (no ambiguity, no token cost).
        """
        if not self.instance_contexts:
            return None
        if self._is_read_only_call(tool_name, arguments):
            # Only reads explicitly redirected to a non-active peer are ambiguous.
            if not target_alias or target_alias == self.active_instance_alias:
                return None
            ctx = self.instance_contexts.get(target_alias)
            if not ctx:
                return None
            definition = ctx["definition"]
            return {
                "instance_source": {
                    "alias": definition.alias,
                    "host": safe_instance_url(definition.url),
                }
            }
        # An authorized single-call cross-instance write echoes its ACTUAL
        # target (the active instance was already restored by now), so the
        # response makes "this write landed on test, not dev" explicit.
        if target_alias and target_alias != self.active_instance_alias:
            ctx = self.instance_contexts.get(target_alias)
            if ctx:
                definition = ctx["definition"]
                return {
                    "instance_target": {
                        "alias": definition.alias,
                        "host": safe_instance_url(definition.url),
                        "cross_instance": True,
                    }
                }
        # Otherwise the write went to the active instance.
        meta = self.active_instance_meta
        return {
            "instance_target": {
                "alias": meta.get("alias"),
                "host": safe_instance_url(str(meta.get("url", ""))),
            }
        }

    @staticmethod
    def _configured_identity(auth) -> tuple:
        """(auth_type, configured user label) for a profile — NO network.

        The user is whatever the config carries. Browser SSO usually has no
        configured username (the identity lives in the IDP session), so it reads
        as 'sso' here — sn_health surfaces the LIVE logged-in user for those.
        """
        auth_type = auth.type.value
        user = None
        if getattr(auth, "browser", None) and auth.browser.username:
            user = auth.browser.username
        elif getattr(auth, "basic", None) and auth.basic.username:
            user = auth.basic.username
        elif getattr(auth, "oauth", None) and auth.oauth.username:
            user = auth.oauth.username
        if not user and auth_type == "browser":
            user = "sso"
        return auth_type, user

    def _list_instances_impl(self) -> Dict[str, Any]:
        instances = []
        for alias, ctx in self.instance_contexts.items():
            # A broken entry (unset ${ENV} var, bad auth_type) is surfaced, not
            # hidden — the operator sees WHY it's unusable without a failed call.
            if "config_error" in ctx:
                broken_def = ctx.get("definition")
                instances.append(
                    {
                        "alias": alias,
                        "active": alias == self.active_instance_alias,
                        "allow_writes": broken_def.allow_writes if broken_def else None,
                        "auth_status": "config_error",
                        "config_error": ctx["config_error"],
                        "host": safe_instance_url(broken_def.url) if broken_def else None,
                    }
                )
                continue
            definition = ctx["definition"]
            # Explicit, no-network auth state per instance so the caller sees
            # which instance needs a login without trial-and-error sn_health
            # probes. `session_cached` = local cookies held (verified live on
            # use), `no_session` = login required, `credentials` = non-browser.
            auth_status = "unknown"
            auth_manager = ctx.get("auth_manager")
            session_status = getattr(auth_manager, "session_status", None)
            if callable(session_status):
                try:
                    auth_status = session_status()
                except Exception:
                    auth_status = "unknown"
            auth_type, configured_user = self._configured_identity(ctx["config"].auth)
            instances.append(
                {
                    "alias": alias,
                    "active": alias == self.active_instance_alias,
                    # allow_writes = write permission for this profile (read is
                    # always allowed); auth_type + user = how it's configured.
                    "allow_writes": definition.allow_writes,
                    "auth_type": auth_type,
                    "user": configured_user,
                    "auth_status": auth_status,
                    "host": safe_instance_url(definition.url),
                }
            )
        return {
            "success": True,
            "active_instance": self.active_instance_meta.get("alias"),
            "tool_package": self.current_package_name,
            "instances": instances,
            "ordinary_tools_route_to": self.active_instance_meta.get("alias"),
            "compare_instances": "read_only",
            "read_other_instance": (
                "Pass instance=<alias> to any read tool (e.g. sn_query, sn_health) to run "
                "that single read against a non-active instance. Writes stay on the active instance."
            ),
        }

    @staticmethod
    def _record_key_value(record: Dict[str, Any], key_field: str) -> str:
        value = record.get(key_field)
        if isinstance(value, dict):
            value = value.get("value") or value.get("display_value")
        return str(value or "")

    @staticmethod
    def _stored_value(value: Any) -> Any:
        """Stored value of a display_value=all cell.

        The display label follows each session's language ("예" vs "true"), so
        comparing it across instances reports identical records as changed.
        """
        if isinstance(value, dict) and "value" in value:
            return value.get("value")
        return value

    @staticmethod
    def _normalize_compare_value(value: Any, *, normalize_strings: bool) -> Any:
        if isinstance(value, str) and normalize_strings:
            return "\n".join(line.rstrip() for line in value.replace("\r\n", "\n").split("\n"))
        if isinstance(value, dict):
            return {
                key: ServiceNowMCP._normalize_compare_value(
                    val, normalize_strings=normalize_strings
                )
                for key, val in sorted(value.items())
            }
        if isinstance(value, list):
            return [
                ServiceNowMCP._normalize_compare_value(item, normalize_strings=normalize_strings)
                for item in value
            ]
        return value

    @staticmethod
    def _truncate_compare_value(value: Any, max_len: int = 1200) -> Any:
        if not isinstance(value, str) or len(value) <= max_len:
            return value
        return value[:max_len] + f"... (truncated, original length: {len(value)})"

    def _attach_provenance(
        self, result: Dict[str, Any], call_config: ServerConfig, call_auth: Any
    ) -> Dict[str, Any]:
        """Each root's origin instance, from its _download.json, for the lookup."""
        from pathlib import Path

        from servicenow_mcp.tools.sync_tools import (
            _alias_for_instance_url,
            _root_instance_url,
            attach_provenance,
        )

        def context_for(root: str) -> Optional[Tuple[ServerConfig, Any]]:
            url = _root_instance_url(Path(root)).rstrip("/")
            if not url:
                return None
            alias = _alias_for_instance_url(url)
            ctx = self.instance_contexts.get(alias) if alias else None
            if ctx and "config" in ctx:
                return ctx["config"], ctx["auth_manager"]
            if url == str(call_config.instance_url or "").rstrip("/"):
                return call_config, call_auth
            return None

        try:
            return attach_provenance(
                result, context_for(result["left"]), context_for(result["right"])
            )
        except Exception as exc:  # noqa: BLE001 - the comparison stands without it
            logger.warning("provenance lookup failed: %s", exc)
            return {**result, "provenance_error": str(exc)[:200]}

    def _compare_instances_batch(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Whole tables, both instances, one JSON file per table; totals back."""
        from servicenow_mcp.tools.instance_batch_compare import batch_compare, load_scope

        source = str(arguments.get("source") or "").strip()
        target = str(arguments.get("target") or "").strip()
        for alias in (source, target):
            ctx = self.instance_contexts.get(alias)
            if not ctx:
                raise ValueError(
                    f"Unknown instance alias {alias!r}. Available: {sorted(self.instance_contexts)}"
                )
            if ctx.get("config_error"):
                raise ValueError(f"instance '{alias}' is configured but unusable")
        scope: Dict[str, Any] = {}
        if arguments.get("scope_file"):
            scope = load_scope(str(arguments["scope_file"]))
        tables = list(arguments.get("tables") or scope.get("live") or [])
        tables = [t if isinstance(t, dict) else {"table": str(t)} for t in tables]
        if not tables:
            raise ValueError(
                "no tables: pass tables=[{table, query?, content_fields?}] or a scope_file"
            )
        noise = list(arguments.get("noise_fields") or scope.get("noise_fields") or [])
        save_dir = str(arguments.get("save_dir") or "").strip()
        if not save_dir:
            raise ValueError("save_dir is required in batch mode (where the per-table files go)")
        return batch_compare(
            source=source,
            target=target,
            tables=tables,
            noise_fields=noise,
            save_dir=save_dir,
            contexts={
                a: (self.instance_contexts[a]["config"], self.instance_contexts[a]["auth_manager"])
                for a in (source, target)
            },
        )

    def _compare_instances_impl(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        from servicenow_mcp.tools.sn_api import (
            _field_check,
            invalidate_query_cache,
            sn_query_page,
        )

        source = str(arguments.get("source") or "").strip()
        target = str(arguments.get("target") or "").strip()
        table = str(arguments.get("table") or "").strip()
        key_field = str(arguments.get("key_field") or "").strip()
        fields = str(arguments.get("fields") or "").strip()
        query = str(arguments.get("query") or "").strip()
        if not key_field and _SYS_ID_QUERY.fullmatch(query):
            key_field = "sys_id"  # the query names the records by it; the reply says so
        limit = min(max(int(arguments.get("limit") or 100), 1), 500)
        output = str(arguments.get("output") or "compact").strip().lower()
        normalize_strings = coerce_bool(arguments.get("normalize_strings"), True)
        ignore_fields = set(arguments.get("ignore_fields") or [])
        hunk_arg = arguments.get("hunk")
        hunk = int(hunk_arg) if hunk_arg is not None and hunk_arg != "" else None
        if output not in {"summary", "compact", "full"}:
            raise ValueError("output must be one of: summary, compact, full")
        for required_name, value in {
            "source": source,
            "target": target,
            "table": table,
            "key_field": key_field,
            "fields": fields,
        }.items():
            if not value:
                raise ValueError(f"{required_name} is required")
        if source not in self.instance_contexts or target not in self.instance_contexts:
            raise ValueError(f"Unknown instance alias. Available: {sorted(self.instance_contexts)}")
        for alias in (source, target):
            err = self.instance_contexts[alias].get("config_error")
            if err:
                raise ValueError(f"instance '{alias}' is configured but unusable: {err}")

        field_names = [f.strip() for f in fields.split(",") if f.strip()]
        if key_field not in field_names:
            field_names.insert(0, key_field)
        effective_fields = ",".join(dict.fromkeys(field_names))

        # sn_query_page answers from a 30 s cache; a rerun after an outside import
        # would diff a stale body. Same drop verify_deployment_xml does.
        invalidate_query_cache(table=table)

        for alias in (source, target):
            ctx = self.instance_contexts[alias]
            refusal, _clean = _field_check(ctx["config"], ctx["auth_manager"], table, query)
            if refusal is not None:
                return {**refusal, "instance": alias}

        want_scope = "sys_scope" not in field_names
        fetch_fields = effective_fields + (",sys_scope" if want_scope else "")

        def fetch(alias: str) -> Tuple[List[Dict[str, Any]], Optional[int]]:
            ctx = self.instance_contexts[alias]
            rows, total = sn_query_page(
                ctx["config"],
                ctx["auth_manager"],
                table=table,
                query=query,
                fields=fetch_fields,
                limit=limit,
                offset=0,
                display_value="all",
                orderby=key_field,
                fail_silently=False,
            )
            return rows, total

        source_rows, source_total = fetch(source)
        target_rows, target_total = fetch(target)

        def cut_reason(rows: List[Dict[str, Any]], total: Optional[int]) -> Optional[str]:
            # A short page is NOT the whole answer: row ACLs drop rows from a
            # page after the limit is applied, so only the server's total can
            # say nothing is missing. Read as complete, those hidden rows came
            # out as "only in <other instance>".
            if total is None:
                return "server total unknown"
            if total <= len(rows):
                return None
            if len(rows) < min(limit, total):
                return f"{total - len(rows)} of {total} rows not readable by this session (ACL)"
            return "fetched less than the server total"

        cut = {
            source: cut_reason(source_rows, source_total),
            target: cut_reason(target_rows, target_total),
        }
        complete = not any(cut.values())

        def scope_of(row: Dict[str, Any]) -> str:
            value = row.get("sys_scope")
            if isinstance(value, dict):
                value = value.get("display_value") or value.get("value")
            return str(value or "")

        # Scope is only usable if the column came back on every row of both sides.
        scope_checked = bool(source_rows or target_rows) and all(
            "sys_scope" in row for row in (*source_rows, *target_rows)
        )

        def index(rows: List[Dict[str, Any]]):
            seen: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for row in rows:
                key = self._record_key_value(row, key_field)
                if key:
                    seen.setdefault((key, scope_of(row) if scope_checked else ""), []).append(row)
            by_id = {i: rs[0] for i, rs in seen.items() if len(rs) == 1}
            dups = {i: len(rs) for i, rs in seen.items() if len(rs) > 1}
            return by_id, dups

        def label(ident: Tuple[str, str]) -> str:
            return f"{ident[0]} [{ident[1]}]" if scope_checked and ident[1] else ident[0]

        source_by_key, source_dups = index(source_rows)
        target_by_key, target_dups = index(target_rows)
        dup_idents = set(source_dups) | set(target_dups)
        # A duplicate on either side cannot be paired honestly: leave it out.
        source_keys = set(source_by_key) - dup_idents
        target_keys = set(target_by_key) - dup_idents
        cross_scope: List[Dict[str, Any]] = []
        if scope_checked:
            s_scopes: Dict[str, set] = {}
            t_scopes: Dict[str, set] = {}
            for k, sc in source_keys:
                s_scopes.setdefault(k, set()).add(sc)
            for k, sc in target_keys:
                t_scopes.setdefault(k, set()).add(sc)
            for k in sorted(set(s_scopes) & set(t_scopes)):
                if not (s_scopes[k] & t_scopes[k]):
                    cross_scope.append(
                        {
                            "key": k,
                            "source_scopes": sorted(s_scopes[k]),
                            "target_scopes": sorted(t_scopes[k]),
                        }
                    )
            moved = {c["key"] for c in cross_scope}
            only_source = {i for i in source_keys - target_keys if i[0] not in moved}
            only_target = {i for i in target_keys - source_keys if i[0] not in moved}
        else:
            only_source = source_keys - target_keys
            only_target = target_keys - source_keys
        shared_keys = sorted(source_keys & target_keys)
        compared_fields = [f for f in field_names if f != key_field and f not in ignore_fields]

        changed = []
        for ident in shared_keys:
            key = ident[0]
            srow = source_by_key[ident]
            trow = target_by_key[ident]
            changed_fields = []
            diffs: Dict[str, Dict[str, Any]] = {}
            for field in compared_fields:
                sval = self._normalize_compare_value(
                    self._stored_value(srow.get(field)), normalize_strings=normalize_strings
                )
                tval = self._normalize_compare_value(
                    self._stored_value(trow.get(field)), normalize_strings=normalize_strings
                )
                if sval != tval:
                    changed_fields.append(field)
                    if output == "full":
                        stext = sval.get("value") if isinstance(sval, dict) else sval
                        ttext = tval.get("value") if isinstance(tval, dict) else tval
                        if isinstance(stext, str) and isinstance(ttext, str):
                            # A line diff of the WHOLE values, paged by hunk. The
                            # old form showed the first 1,200 chars of each side,
                            # which says nothing when two bodies part ways deep in.
                            diffs[field] = paged_diff(
                                ttext,
                                stext,
                                old_label=f"{target}/{field}",
                                new_label=f"{source}/{field}",
                                hunk=hunk,
                                more_hint=f" (with fields='{field}' and query narrowed to this record)",
                            )
                        else:
                            diffs[field] = {
                                "source": self._truncate_compare_value(sval),
                                "target": self._truncate_compare_value(tval),
                            }
            if changed_fields:
                item: Dict[str, Any] = {"key": key, "fields_changed": changed_fields}
                if scope_checked:
                    item["scope"] = ident[1]
                if output == "full":
                    item["diffs"] = diffs
                changed.append(item)

        result: Dict[str, Any] = {
            "success": True,
            "source": source,
            "target": target,
            "table": table,
            "key_field": key_field,
            "query": query,
            "compared_fields": compared_fields,
            "source_count": len(source_rows),
            "target_count": len(target_rows),
            "matched": len(shared_keys),
            "changed_count": len(changed),
            "complete": complete,
            "scope_checked": scope_checked,
            "source_total": source_total,
            "target_total": target_total,
        }
        if not complete:
            result["incomplete_because"] = {a: r for a, r in cut.items() if r}
            result["only_in_unreliable_because"] = (
                "a side was not read completely (cut at limit, or rows this session's ACLs "
                "hide); a record missing from one side may be among them. Raise limit or "
                "narrow query; only_in_*_within_fetched are not facts."
            )
            result["only_in_source_within_fetched_count"] = len(only_source)
            result["only_in_target_within_fetched_count"] = len(only_target)
        else:
            result["only_in_source_count"] = len(only_source)
            result["only_in_target_count"] = len(only_target)
        if dup_idents:
            result["duplicate_keys"] = {
                "source": {label(i): n for i, n in sorted(source_dups.items())},
                "target": {label(i): n for i, n in sorted(target_dups.items())},
                "note": "excluded from the diff",
            }
        if cross_scope:
            result["cross_scope_name_matches"] = cross_scope[:50]
        if output != "summary":
            suffix = "" if complete else "_within_fetched"
            result.update(
                {
                    f"only_in_source{suffix}": sorted(map(label, only_source))[:50],
                    f"only_in_target{suffix}": sorted(map(label, only_target))[:50],
                    "changed": changed[:50],
                    "truncated": {
                        "changed": len(changed) > 50,
                        f"only_in_source{suffix}": len(only_source) > 50,
                        f"only_in_target{suffix}": len(only_target) > 50,
                    },
                }
            )
        return result

    def _list_tool_packages_impl(self) -> Dict[str, Any]:
        """Implementation logic for the list_tool_packages tool."""
        available_packages = list(self.package_definitions.keys())
        return {
            "current_package": self.current_package_name,
            "available_packages": available_packages,
            "active_instance": self.active_instance_meta.get("alias"),
            "message": (
                f"Currently loaded package: '{self.current_package_name}'. "
                f"Set MCP_TOOL_PACKAGE env var to one of {available_packages} to switch."
            ),
        }

    def start(self) -> Server:
        """
        Prepares and returns the configured low-level MCP Server instance.

        The caller (e.g., cli.py) is responsible for obtaining the server
        instance from this method and running it within an appropriate
        async transport context (e.g., mcp.server.stdio.stdio_server).

        Returns:
            The configured mcp.server.lowlevel.Server instance.
        """
        logger.info(
            "ServiceNowMCP instance configured. Returning low-level server instance for external execution."
        )
        # Canonical local-sync workflow, stated once via MCP `instructions`
        # (cheaper than repeating it in every sync tool's description) so the
        # LLM stops fumbling the edit/diff/push order or touching only one file.
        # Gated to packages that actually expose the push tool — core/standard
        # users never see sync tools, so they shouldn't pay for this hint.
        if "update_remote_from_local" in self.enabled_tool_names:
            # The widget file list only where widgets can be downloaded; a server-side
            # sync add-on has script includes and business rules, one body each.
            edit_step = (
                "(2) edit the file(s) — a widget has template.html, css.scss, "
                "client_script.js, link.js AND script.js; change every file the task "
                "needs, not just script.js, "
                if "download_portal_sources" in self.enabled_tool_names
                else "(2) edit the file(s), "
            )
            sync_flow = (
                "Local source edit flow: (1) download the component to disk, "
                f"{edit_step}(3) run diff_local_component to review, "
                "(4) update_remote_from_local to push. Never push without diffing first."
            )
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = f"{existing}\n\n{sync_flow}" if existing else sync_flow

        # NOTE deliberately NO standing workspace steer here: a static paragraph
        # is per-session noise for users who never touch local sources.
        # Discovery is data-driven instead — sn_health's `workspace` summary
        # appears ONLY when unfinished local work actually exists, and the
        # push/diff gates re-check the live remote at upload time anyway.

        # Persona split (the tool's identity is a FAST LIVE ANALYZER first):
        # local-first guidance is the privilege of packages that can EDIT
        # sources (update_remote_from_local present — portal/platform
        # developer). Analysis-only packages (standard, service_desk) keep the
        # download tools available but get zero steering toward them: an
        # incident-handling session must never be nudged into bulk downloads
        # to answer a live question.
        can_edit_sources = "update_remote_from_local" in self.enabled_tool_names
        if "audit_local_sources" in self.enabled_tool_names and not can_edit_sources:
            live_first = (
                "Live-first: answer questions with live queries (sn_query, "
                "sn_aggregate, sn_discover, targeted reads). Source downloads "
                "(download_app_sources / download_portal_sources) are optional for "
                "deep offline analysis — never a prerequisite for answering."
            )
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = f"{existing}\n\n{live_first}" if existing else live_first

        # After a local download+audit, the relationship graphs live on disk.
        # Tell the LLM so it answers relationship questions by reading those
        # files instead of re-querying the instance with the live resolvers.
        # Gated to source-EDITING packages (see persona split above); for
        # analysis-only packages the same graphs still work when present, but
        # we do not advertise them as a standing instruction.
        if "audit_local_sources" in self.enabled_tool_names and can_edit_sources:
            offline_hint = (
                "Local analysis reuse: once download_app_sources + audit_local_sources "
                "have run, relationship data is on disk under the scope root — "
                "_graph.json (widget→Angular provider), _page_graph.json (page→widget), "
                "_cross_references.json (SI/table call chains). For those questions read "
                "the files directly instead of re-calling the live resolver "
                "(manage_widget_dependency action=list). "
                "audit_local_sources' offline_analysis field names the exact file per question."
            )
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = (
                f"{existing}\n\n{offline_hint}" if existing else offline_hint
            )

        # Flow/Action Designer stores published+draft version copies in the
        # *_base and *_snapshot tables under the SAME name/internal_name as the
        # live record. Without this note the LLM reads two same-named rows from
        # sys_hub_action_type_base (or *_snapshot) and wrongly reports a
        # "duplicate". Gated to flow packages so others don't pay for it.
        if "manage_flow_designer" in self.enabled_tool_names:
            snapshot_note = (
                "Flow/Action Designer versioning: the *_base and *_snapshot tables "
                "(e.g. sys_hub_action_type_base, sys_hub_flow_snapshot) hold published/draft "
                "version copies sharing the SAME name/internal_name as the live record — "
                "multiple same-named rows there are versions, NOT duplicates. Query the "
                "*_definition table (e.g. sys_hub_action_type_definition) for the one live record."
            )
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = (
                f"{existing}\n\n{snapshot_note}" if existing else snapshot_note
            )

        # Domain knowledge is a document, not code: a package that needs rules ships
        # config/<package>.rules.md and it rides the instructions, once per session.
        # A client without skills, or a model that will not load one, still gets it.
        for rules in _package_rules(self.current_package_name):
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = f"{existing}\n\n{rules}" if existing else rules

        # Multi-instance only: steer default-to-active reads. The `instance`
        # arg on read tools otherwise reads as an invitation to fan out (e.g.
        # health-checking test while dev is active), which forces a separate
        # instance login and slows the response. One-time here, not repeated
        # per read tool per request.
        if len(self.instance_contexts) > 1:
            multi_instance_steer = (
                "Multiple ServiceNow instances are configured but only one is active. "
                "Default every read to the active instance — do NOT fan out (e.g. don't "
                "also health-check or query the others). Pass the read tools' optional "
                "instance=<alias> arg ONLY when the user explicitly names a non-active one. "
                "Writes default to the active instance. To write to a NON-active instance "
                "for a single call, pass BOTH instance=<alias> AND confirm_instance=<alias> "
                "(the same alias) plus confirm='approve' — that one write is routed there and "
                "the active instance is restored afterwards; only works if that instance has "
                "allow_writes=true. NEVER edit .mcp.json / config / env files to switch "
                "instances or flip allow_writes: that has no effect until a restart and is not "
                "a valid workaround. If the target is read-only, ask the user to change it in "
                "config and restart, or to apply the change directly in ServiceNow."
            )
            existing = getattr(self.mcp_server, "instructions", None) or ""
            self.mcp_server.instructions = (
                f"{existing}\n\n{multi_instance_steer}" if existing else multi_instance_steer
            )

        # When browser auth is selected and Chromium is missing, surface a
        # clear notice through MCP `instructions` so the client/LLM sees the
        # exact remediation command on the initialize response — instead of
        # silently failing on the first browser tool call.
        if self.config.auth and self.config.auth.type.value == "browser":
            # Prefer the precise remediation the auth manager captured at startup
            # (it knows missing-vs-version-mismatch); fall back to a fresh probe.
            chromium_notice = (
                getattr(self.auth_manager, "_browser_setup_error", None)
                or check_chromium_install_hint()
            )
            if chromium_notice:
                existing = getattr(self.mcp_server, "instructions", None) or ""
                self.mcp_server.instructions = (
                    f"{existing}\n\n{chromium_notice}" if existing else chromium_notice
                )
        return self.mcp_server
