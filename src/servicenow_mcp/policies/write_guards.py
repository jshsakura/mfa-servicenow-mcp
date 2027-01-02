"""Write guards — block unsafe writes before they reach ServiceNow.

Design philosophy (v1.12.28.1): keep this lean.
Most "write safety" concerns are handled by:
  - ServiceNow session/ACL (user identity, update set selection)
  - The user's own discipline (which update set is current)
  - Existing confirm='approve' gate (action-level intent)

This layer adds only what the above can't catch:

  G3 — Concurrent-edit warning
       sn_write(update|delete) on a record edited by someone else within
       a configurable window. Blocks with a specific, actionable message.

  G8 — Concurrent-edit warning (generalized)
       Same protection for any other write tool that names its target via
       table + sys_id (update_portal_component, manage_portal_component, …) so
       a blind write can't silently overwrite someone else's concurrent edit.
       Conservative: fires only when table + sys_id are explicit. Both G3 and
       G8 share one window and can be disabled together via
       SERVICENOW_CONCURRENT_EDIT_GUARD=off.

  G6 — Flow Designer raw-write block
       sn_write to sys_hub_* tables (or sys_variable_value where
       document=sys_hub_*) corrupts flow snapshots. Force use of
       manage_flow_designer (checkout/save).

  G7 — Publish-class extra confirmation
       publish/commit/push tools require a separate confirm_publish='approve'
       beyond the regular confirm. Prevents accidental rollouts.

  G9 — Duplicate-name create block
       Creating a record whose name already exists, for tables where a duplicate
       name is a real clash (sys_update_set, wf_workflow, sys_user_group,
       sys_user). Override with allow_duplicate='true'. Runs post-confirm; a
       failed/denied existence read fails open (never blocks a create on a
       missing read).

  G11 — Update-set confirmation (ask, don't block)
       The first config write into an update set this process has not seen
       chosen stops ONCE and asks: here is the current set, continue / switch
       to one of yours / create a new one (with your recent set names so a
       name can be proposed in the team's own pattern). A set picked through
       manage_session_context counts as chosen, so create → select → write
       never sees it. Approve with confirm_update_set='<that set's name>'.

Removed (delegated to ServiceNow / session):
  G1, G2, G5 — Update set membership/size policing. Each user's session
               writes only to their own current update set. Self-management.

G3/G8 also accept sn_write.base_mod_count (and its manage-tool counterparts):
a matching freshly fetched record version
replaces the recent-editor heuristic. This is a pre-write check, not an atomic
compare-and-write; a server-side conditional write remains a separate concern.
"""

import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _EditTarget:
    """How to find the record a manage_* tool writes to, for the audit fetch."""

    table: Optional[str]  # static target table, or None when table_fn resolves it
    id_arg: str  # argument key holding the record identifier
    update_actions: frozenset  # action values that edit an EXISTING record
    id_columns: Tuple[str, ...] = ("sys_id",)  # OR-matched columns for the id
    # When a tool writes to one of several tables depending on its args (e.g.
    # manage_widget_dependency target=provider|dependency), derive the table from
    # the arguments. Returns None when it can't be resolved → guard fails open.
    table_fn: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None


# Registry of manage_* write tools that identify their target by a tool-specific
# id arg (not a generic table+sys_id). Only single-record update/delete actions
# on one known table are listed; ambiguous junction/multi-record actions (link,
# add_members, reorder_activities) and creates are deliberately omitted →
# fail-open. Tools whose actions span a SECOND table get an extra entry in
# _CONCURRENT_EDIT_REGISTRY_SECONDARY below.
_CONCURRENT_EDIT_REGISTRY: Dict[str, _EditTarget] = {
    "manage_incident": _EditTarget(
        "incident", "incident_id", frozenset({"update", "comment", "resolve"}), ("sys_id", "number")
    ),
    "manage_change": _EditTarget(
        "change_request", "change_id", frozenset({"update"}), ("sys_id", "number")
    ),
    "manage_changeset": _EditTarget("sys_update_set", "changeset_id", frozenset({"update"})),
    "manage_asset": _EditTarget(
        "alm_asset", "asset_id", frozenset({"update"}), ("sys_id", "asset_tag", "serial_number")
    ),
    "manage_workflow": _EditTarget(
        "wf_workflow",
        "workflow_id",
        frozenset({"update", "activate", "deactivate", "delete"}),
    ),
    "manage_script_include": _EditTarget(
        "sys_script_include",
        "script_include_id",
        frozenset({"update", "delete"}),
        ("sys_id", "name", "api_name"),
    ),
    "manage_user": _EditTarget("sys_user", "user_id", frozenset({"update"})),
    "manage_group": _EditTarget("sys_user_group", "group_id", frozenset({"update"})),
    "manage_flow_designer": _EditTarget("sys_hub_flow", "flow_id", frozenset({"update"})),
    "manage_kb_article": _EditTarget(
        "kb_knowledge", "article_id", frozenset({"update", "publish"}), ("sys_id", "number")
    ),
    "manage_portal_layout": _EditTarget("sp_page", "sys_id", frozenset({"update_page"})),
    "manage_portal_action": _EditTarget(
        None,
        "record_id",
        frozenset({"update", "delete"}),
        table_fn=lambda args: {
            "type": "sn_ex_sp_action_type",
            "action": "sn_ex_sp_action",
            "parameter": "sn_ex_sp_action_parameter",
            "group": "sn_ex_sp_action_group",
            "link": "sn_ex_sp_m2m_action_group",
        }.get(str(args.get("kind") or "").strip().lower()),
    ),
    "manage_mobile_config": _EditTarget(
        None,
        "record_id",
        frozenset({"update"}),
        table_fn=lambda args: str(args.get("table") or "").strip() or None,
    ),
    "manage_config_record": _EditTarget(
        None,
        "record_id",
        frozenset({"update", "delete"}),
        table_fn=lambda args: str(args.get("table") or "").strip() or None,
    ),
    # target=provider|dependency selects the record table; link/unlink touch m2m
    # junctions (ambiguous) and stay fail-open, so they're not listed here.
    "manage_widget_dependency": _EditTarget(
        None,
        "record_id",
        frozenset({"update", "delete"}),
        table_fn=lambda args: {
            "provider": "sp_angular_provider",
            "dependency": "sp_dependency",
        }.get(str(args.get("target") or "provider").strip().lower()),
    ),
}

# Additional per-tool targets for bundles whose actions write MORE than one
# table (each action set must be disjoint from the primary entry's). Checked by
# _g8_registry_concurrent_edit alongside the primary registry.
_CONCURRENT_EDIT_REGISTRY_SECONDARY: Dict[str, Tuple[_EditTarget, ...]] = {
    # Activity-level edits target wf_activity by activity_id; without this a
    # blind overwrite of another user's concurrent activity edit went undetected.
    "manage_workflow": (
        _EditTarget(
            "wf_activity",
            "activity_id",
            frozenset({"update_activity", "delete_activity"}),
        ),
    ),
    # A page route redirects every visit to its from-page, so a blind overwrite
    # of someone else's route change silently re-points their portal traffic.
    "manage_portal_layout": (
        _EditTarget("sp_page_route_map", "route_id", frozenset({"update_route"})),
    ),
}


@dataclass(frozen=True)
class _CreateDupTarget:
    """How to detect a same-name record before a create (G9)."""

    table: str
    name_arg: str  # argument key holding the new record's name
    name_column: str  # ServiceNow column to match on
    # Optional narrowing: some tables scope a name rather than globally owning
    # it. A business rule name repeats once per table BY DESIGN — a family of
    # five rules called "Update Group Count", one per interface table, is the
    # intended pattern. Matching on the name alone would fire on every one of
    # them, and a guard that is wrong every time is a guard people learn to
    # switch off with allow_duplicate. The clash is name AND scope.
    scope_arg: Optional[str] = None  # argument key holding the scope value
    scope_column: Optional[str] = None  # ServiceNow column for the scope


# G9 — block CREATE of a record whose name already exists, ONLY for tables where
# a duplicate name is a genuine problem (functional ambiguity / silent
# duplicate). Deliberately excludes things like rm_story/rm_epic where two items
# legitimately share a short_description — blocking those would be false
# positives. Override per call with allow_duplicate='true'.
_CREATE_DUP_REGISTRY: Dict[str, _CreateDupTarget] = {
    "manage_changeset": _CreateDupTarget("sys_update_set", "name", "name"),
    "manage_workflow": _CreateDupTarget("wf_workflow", "name", "name"),
    "manage_group": _CreateDupTarget("sys_user_group", "name", "name"),
    "manage_user": _CreateDupTarget("sys_user", "user_name", "user_name"),
    # Two rules with the same name on the SAME table both fire, in an order set
    # by `order` alone — the duplicate is silent and shows up as work happening
    # twice.
    "manage_business_rule": _CreateDupTarget(
        "sys_script", "name", "name", scope_arg="collection", scope_column="collection"
    ),
}

ALLOW_DUPLICATE_FIELD = "allow_duplicate"
_ALLOW_DUPLICATE_TRUE = {"true", "yes", "approve", "1"}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ENV_WRITE_GUARDS = "SERVICENOW_WRITE_GUARDS"  # master toggle ("off" disables all)
ENV_CONCURRENT_WINDOW_MIN = "SERVICENOW_CONCURRENT_EDIT_WINDOW_MIN"
ENV_CONCURRENT_GUARD = "SERVICENOW_CONCURRENT_EDIT_GUARD"  # disables G3+G8 only
DEFAULT_CONCURRENT_WINDOW_MIN = 10
BASE_MOD_COUNT_FIELD = "base_mod_count"

# Opt-in fail-CLOSED for the concurrent-edit guard. Default is fail-open: if the
# pre-write audit read cannot run (network error, ACL denial, 5xx), the guard
# lets the write through rather than blocking a legitimate write on missing data.
# Security-sensitive callers can flip this to "closed" so a guard that *could not
# verify* blocks instead of silently passing — trading availability for the
# guarantee that a lost-update check never silently no-ops. Scoped to the
# read-FAILED case only; a read that succeeds and finds no conflict still passes.
ENV_WRITE_GUARDS_FAIL = "SERVICENOW_WRITE_GUARDS_FAIL"  # "closed" ⇒ fail-closed
_FAIL_CLOSED_VALUES = ("closed", "close", "strict", "1", "true", "yes")

# G6 — tables that must only be written via scaffold tools.
FLOW_DESIGNER_INTERNAL_TABLES = frozenset(
    {
        "sys_hub_flow",
        "sys_hub_flow_base",
        "sys_hub_flow_snapshot",
        "sys_hub_flow_component",
        "sys_hub_flow_block",
        "sys_hub_action_instance",
        "sys_hub_action_instance_v2",
        "sys_hub_flow_logic",
        "sys_hub_flow_logic_instance_v2",
        "sys_hub_trigger_instance",
        "sys_hub_trigger_instance_v2",
        "sys_hub_sub_flow_instance",
        "sys_hub_sub_flow_instance_v2",
        "sys_hub_pill_compound",
        "sys_hub_snapshot",
        "sys_hub_snapshot_chunk",
        "sys_hub_action_plan",
        "sys_hub_action_plan_chunk",
    }
)

# G7 — publish-class tools requiring extra confirmation.
CONFIRM_PUBLISH_FIELD = "confirm_publish"
CONFIRM_PUBLISH_VALUE = "approve"

# tool_name → publish-class trigger condition. None=always publish-class.
# Otherwise dict of arg matches (all must match).
_PUBLISH_CLASS_TOOLS: Dict[str, Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]] = {
    "update_remote_from_local": None,
    "manage_change": {"action": ("submit", "approve")},
    "manage_changeset": {"action": ("commit",)},
}


# tool_name → a read-only way to PREVIEW the pending change, so a confirm/publish
# rejection is never a dead-end: it tells the caller exactly how to see what would
# happen, then retry. Empty for tools with no obvious read-only preview.
_PREVIEW_HINTS: Dict[str, str] = {
    "update_remote_from_local": (
        "Preview first with diff_local_component(path=...): it shows the exact line "
        "diff, whether the remote drifted, and who last edited it — then retry."
    ),
}


def preview_hint(tool_name: str) -> str:
    """Read-only-preview guidance for *tool_name*, or '' if none. Appended to
    confirm/publish rejections so they hand back the next actionable step."""
    return _PREVIEW_HINTS.get(tool_name, "")


# ---------------------------------------------------------------------------
# Write classification — SINGLE SOURCE OF TRUTH.
#
# server.py imports these (module-level import is safe: this module only
# imports stdlib at module level). History: this table used to be a hand
# mirror of server.MANAGE_READ_ACTIONS "to avoid circular import" — and it
# drifted (get_action_source was read-only in server but a write here, so a
# pure read ran the concurrent-edit guards). Never fork these tables again;
# tests/test_write_classification.py pins identity.
# ---------------------------------------------------------------------------

# Tool-name prefixes that mean "this call mutates ServiceNow data".
# manage_* is a write bundle by default; read-only sub-actions are exempted
# via MANAGE_READ_ACTIONS below.
MUTATING_TOOL_PREFIXES = (
    "create_",
    "update_",
    "delete_",
    "remove_",
    "add_",
    "move_",
    "activate_",
    "deactivate_",
    "commit_",
    "publish_",
    "submit_",
    "approve_",
    "reject_",
    "resolve_",
    "reorder_",
    "execute_",
    "assign_",
    "manage_",
)

# Mutating tools whose NAME matches no prefix above. Any new tool that writes
# but doesn't match a prefix MUST be listed here, or it silently bypasses the
# confirm gate AND the allow_writes read-only guard (the scaffold_page bug).
MUTATING_TOOL_NAMES = frozenset(
    {
        "sn_batch",
        "sn_write",
        # Clicks Save in an authenticated browser session. No Table API call is
        # involved, which is exactly why the name-prefix gate would miss it —
        # and why it belongs here: the record gets created either way.
        "act_in_debug_window",
    }
)

# manage_* bundles whose EVERY action is a read. The manage_ prefix alone marks a
# tool as a write, so a bundle that lost its last write action kept demanding
# confirm='approve' on every call (and, through G7, a confirm_publish for actions
# it no longer has) — schema weight on every request and an approval prompt for a
# read. tests/test_write_classification.py pins each entry's action enum inside
# MANAGE_READ_ACTIONS, so adding a write action back fails CI instead of
# silently skipping the gate.
READ_ONLY_MANAGE_TOOLS = frozenset({"manage_flow_designer"})

# manage_<X>: per-tool set of action values that are read-only (no confirm).
# Bundles whose actions are all writes don't appear here — the prefix gate
# applies.
MANAGE_READ_ACTIONS: Dict[str, frozenset] = {
    "manage_incident": frozenset({"get"}),
    "manage_change": frozenset({"get", "list_templates"}),
    "manage_asset": frozenset({"get"}),
    "manage_hardware_disposal": frozenset({"get"}),
    "manage_data_update": frozenset({"preview", "list_snapshots", "preview_revert"}),
    # Deletes and multi-record updates run only with a token from these.
    "manage_portal_action": frozenset({"preview_update", "preview_delete"}),
    "manage_mobile_config": frozenset({"get"}),
    "manage_config_record": frozenset({"get", "preview_delete"}),
    "manage_changeset": frozenset({"get"}),
    "manage_user": frozenset({"get", "list"}),
    "manage_group": frozenset({"list"}),
    "manage_workflow": frozenset(
        {"list", "get", "list_versions", "get_activities", "export", "verify"}
    ),
    "manage_script_include": frozenset({"list", "get"}),
    "manage_session_context": frozenset({"get"}),
    "manage_scripted_rest": frozenset({"list", "get"}),
    "manage_business_rule": frozenset({"list", "get"}),
    "manage_widget_dependency": frozenset({"list", "get"}),
    "manage_ux_list": frozenset({"list", "get"}),
    "manage_notification": frozenset(
        {
            "list",
            "get",
            "list_templates",
            "get_template",
            "list_mail_scripts",
            "get_mail_script",
            "list_layouts",
            "get_layout",
        }
    ),
    "manage_rest_message": frozenset({"list", "get", "get_method"}),
    "manage_scheduled_job": frozenset({"list", "get"}),
    "manage_catalog": frozenset(
        {"list_items", "get_item", "list_categories", "list_item_variables", "collect_structure"}
    ),
    "manage_kb_article": frozenset({"list_kbs", "list_articles", "get_article", "list_categories"}),
    "manage_flow_designer": frozenset(
        {
            "list",
            "get_detail",
            "get_executions",
            "compare",
            "edit_status",
            "get_action_source",
            "read_action",
        }
    ),
    "manage_ui_policy": frozenset({"list", "get"}),
    "manage_problem": frozenset({"get"}),
    "manage_task_rule": frozenset({"list", "get"}),
    "manage_choice": frozenset({"list"}),
    "manage_acl": frozenset({"list"}),
    "manage_dictionary": frozenset({"get"}),
    "manage_form_layout": frozenset({"get"}),
    "manage_list_layout": frozenset({"get"}),
    "manage_request_item": frozenset({"get"}),
    "manage_approval": frozenset({"list"}),
    "manage_project": frozenset({"list"}),
    "manage_epic": frozenset({"list"}),
    "manage_scrum_task": frozenset({"list"}),
    "manage_story": frozenset({"list", "list_dependencies"}),
}


# ---------------------------------------------------------------------------
# Exception + context
# ---------------------------------------------------------------------------


class PolicyViolation(ValueError):
    """Raised when a write guard blocks an action."""

    def __init__(self, guard: str, message: str):
        self.guard = guard
        super().__init__(f"[{guard}] {message}")


class WriteGuardContext:
    """Per-call context — holds server, tool, args; caches lookups."""

    def __init__(self, server: Any, tool_name: str, arguments: Dict[str, Any]):
        self.server = server
        self.tool_name = tool_name
        self.arguments = arguments
        self.version_checked = False


def supports_version_precondition(tool_name: str, schema: Dict[str, Any]) -> bool:
    """Whether a tool has a single-record target understood by G3/G8.

    The schema advertises the option for mixed-action tools; the guard rejects
    it on actions without an existing-record target instead of silently
    ignoring a precondition.
    """
    return (
        tool_name == "sn_write"
        or tool_name in _CONCURRENT_EDIT_REGISTRY
        or tool_name in _CONCURRENT_EDIT_REGISTRY_SECONDARY
        or {"table", "sys_id"} <= schema.get("properties", {}).keys()
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _guards_enabled() -> bool:
    return os.getenv(ENV_WRITE_GUARDS, "on").lower() not in ("off", "false", "0", "no")


def _concurrent_guard_enabled() -> bool:
    """Targeted off-switch for concurrent-edit detection (G3 + G8), leaving the
    flow-designer (G6) and publish (G7) guards intact."""
    return os.getenv(ENV_CONCURRENT_GUARD, "on").lower() not in ("off", "false", "0", "no")


def _fail_closed() -> bool:
    """True when the operator opted the concurrent-edit guard into fail-CLOSED —
    an audit read that could not run blocks the write instead of passing."""
    return os.getenv(ENV_WRITE_GUARDS_FAIL, "").strip().lower() in _FAIL_CLOSED_VALUES


# Tools that read by default but can mutate when a particular argument is
# supplied. The classic name-prefix gate cannot see this: the tool name is the
# same either way.
#
# inspect_debug_window(evaluate=...) evaluates a JS EXPRESSION in the signed-in
# window. It is meant for questions ("what is $scope.data.items.length"), and
# the parser rejects statement bodies — but `fetch(...)` is an expression too,
# so it cannot be promised side-effect-free. Rather than pretend, the argument
# flips the call to a write, which is what makes allow_writes=false a real
# guarantee instead of a naming convention.
ARG_TRIGGERED_WRITE_ARGS: Dict[str, frozenset] = {
    "inspect_debug_window": frozenset({"evaluate"}),
}


def is_arg_triggered_write(tool_name: str, arguments: Dict[str, Any]) -> bool:
    """True when an otherwise-read-only tool was called with a mutating argument."""
    triggers = ARG_TRIGGERED_WRITE_ARGS.get(tool_name)
    if not triggers:
        return False
    return any(arguments.get(name) for name in triggers)


def _is_read_only(tool_name: str, arguments: Dict[str, Any]) -> bool:
    """True if this call doesn't mutate ServiceNow data."""
    if tool_name in MUTATING_TOOL_NAMES:
        return False
    if is_arg_triggered_write(tool_name, arguments):
        return False
    if tool_name.startswith("manage_"):
        read_actions = MANAGE_READ_ACTIONS.get(tool_name)
        if read_actions is not None:
            return arguments.get("action") in read_actions
        return False
    if tool_name.startswith(MUTATING_TOOL_PREFIXES):
        return False
    return True


def _matches_publish_cond(cond: Dict[str, Any], arguments: Dict[str, Any]) -> bool:
    """True when every (key, expected) in *cond* matches *arguments* (AND).
    A tuple expected value matches membership; a scalar matches equality."""
    for key, expected in cond.items():
        actual = arguments.get(key)
        if isinstance(expected, tuple):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def _is_publish_class(tool_name: str, arguments: Dict[str, Any]) -> bool:
    cond = _PUBLISH_CLASS_TOOLS.get(tool_name, "__nope__")
    if cond == "__nope__":
        return False
    if cond is None:
        return True
    # A list of match-dicts is OR: publish-class if ANY matches.
    if isinstance(cond, list):
        return any(_matches_publish_cond(c, arguments) for c in cond)
    if isinstance(cond, dict):
        return _matches_publish_cond(cond, arguments)
    return False


def _current_username(server: Any) -> Optional[str]:
    """Best-effort: return the auth user's user_name.

    Must resolve the SAME identity ServiceNow stamps into sys_updated_by, or the
    G3/G8 same-user exemption never matches and every post-push retouch inside
    the window blocks on your own edit. basic/oauth read the configured
    username (no network); browser asks the live session (TTL-cached)."""
    try:
        from servicenow_mcp.tools.sn_api import _authenticated_user

        return _authenticated_user(server.config, server.auth_manager, allow_live=True)
    except Exception:
        return None


def _parse_http_date(date_header: Optional[str]) -> Optional[datetime]:
    """Parse an HTTP ``Date`` response header (RFC 7231, GMT) into an aware UTC
    datetime, or None if absent/unparseable. This is ServiceNow's OWN clock at
    the moment it answered — used as the reference 'now' so the concurrent-edit
    window never depends on the local machine clock (which may have drifted)."""
    if not date_header:
        return None
    try:
        parsed = parsedate_to_datetime(date_header)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _fetch_record_audit(
    ctx: WriteGuardContext, table: str, query: str
) -> Tuple[Optional[Dict[str, str]], Optional[datetime]]:
    """LIVE fetch of the record's current audit and modification count from
    ServiceNow — NOT local cache, NOT the downloaded copy. A fresh remote
    table-API read at write time (encoded `query`, e.g. ``sys_id=...`` or
    ``sys_id=...^ORnumber=...``), so the concurrent-edit decision is made against
    the record's real present state.

    Returns ``(record, server_now)`` where ``server_now`` is parsed from the
    response ``Date`` header — ServiceNow's own clock. Both ``sys_updated_on``
    (raw UTC, display_value=false) and ``server_now`` come from the SAME response,
    so the elapsed-time calc is server-vs-server and immune to local clock drift.
    Both ``None`` on any failure (fail-open). No extra round-trip — the Date
    header rides on the audit fetch we already make."""
    try:
        url = f"{ctx.server.config.instance_url}/api/now/table/{table}"
        params: Dict[str, Any] = {
            "sysparm_limit": 1,
            "sysparm_offset": 0,
            "sysparm_display_value": "false",  # sys_updated_on stays raw UTC
            "sysparm_exclude_reference_link": "true",
            "sysparm_fields": "sys_updated_by,sys_updated_on,sys_mod_count",
        }
        if query:
            params["sysparm_query"] = query

        response = ctx.server.auth_manager.make_request(
            "GET", url, params=params, timeout=ctx.server.config.request_timeout
        )
        response.raise_for_status()
        server_now = _parse_http_date(response.headers.get("Date"))
        rows = (response.json() or {}).get("result", [])
        record = rows[0] if rows else None
        return record, server_now
    except Exception:
        logger.debug("Audit fetch failed for %s (%s)", table, query, exc_info=True)
        return None, None


def _elapsed_minutes(
    timestamp_str: Optional[str], now: Optional[datetime] = None
) -> Optional[float]:
    """Minutes between ``sys_updated_on`` and *now*.

    ServiceNow datetimes are UTC ("YYYY-MM-DD HH:MM:SS"). Pass the SERVER's time
    (from the audit response ``Date`` header) as *now* so the result is
    server-vs-server and never depends on the local machine clock; falls back to
    local UTC only when the server time is unavailable."""
    if not timestamp_str:
        return None
    try:
        ts = datetime.fromisoformat(timestamp_str.replace(" ", "T"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        reference = now or datetime.now(timezone.utc)
        return (reference - ts).total_seconds() / 60.0
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def _g6_flow_designer_raw_write(ctx: WriteGuardContext) -> None:
    """G6 — block raw writes to sys_hub_* tables via sn_write."""
    if ctx.tool_name != "sn_write":
        return
    table = (ctx.arguments.get("table") or "").lower()
    if not table or table not in FLOW_DESIGNER_INTERNAL_TABLES:
        return
    raise PolicyViolation(
        "G6",
        f"Direct write to Flow Designer internal table '{table}' is blocked.\n"
        f"Use manage_flow_designer with the appropriate action instead.\n"
        f"Reason: raw INSERTs to sys_hub_* leave the flow in an inconsistent state.",
    )


def _g6_variable_value_for_flow(ctx: WriteGuardContext) -> None:
    """G6 extension — block sn_write to sys_variable_value when its
    document is a sys_hub_* table (Flow Designer input value)."""
    if ctx.tool_name != "sn_write":
        return
    table = (ctx.arguments.get("table") or "").lower()
    if table != "sys_variable_value":
        return
    fields = ctx.arguments.get("fields") or {}
    document = (fields.get("document") or "").lower()
    if not document.startswith("sys_hub_"):
        return
    raise PolicyViolation(
        "G6",
        f"Direct write to sys_variable_value with document='{document}' is blocked.\n"
        f"Flow Designer input values must be set via manage_flow_designer "
        f"(checkout → set_* → save) to keep snapshots consistent.",
    )


def _g7_publish_extra_confirm(ctx: WriteGuardContext) -> None:
    """G7 — publish/commit/push class needs separate confirm field."""
    if not _is_publish_class(ctx.tool_name, ctx.arguments):
        return
    val = ctx.arguments.get(CONFIRM_PUBLISH_FIELD)
    if str(val).lower().strip() == CONFIRM_PUBLISH_VALUE:
        return
    hint = preview_hint(ctx.tool_name)
    raise PolicyViolation(
        "G7",
        f"Publish-class action '{ctx.tool_name}' requires BOTH "
        f"confirm='approve' AND {CONFIRM_PUBLISH_FIELD}='{CONFIRM_PUBLISH_VALUE}'. "
        f"This prevents accidental publish/commit/push. "
        f"Review what will be published before adding these flags." + (f" {hint}" if hint else ""),
    )


def _check_concurrent_edit(
    ctx: WriteGuardContext, table: str, query: str, label: str, *, guard: str
) -> None:
    """Check a last-read version, or fall back to the recent-editor heuristic.

    An explicit version needs a matching fresh audit read and fails closed on
    uncertainty. Without one, retain the time-window check and its configured
    fail-open/closed behaviour. The label is for the message only.
    """
    versioned = BASE_MOD_COUNT_FIELD in ctx.arguments
    expected = ctx.arguments.get(BASE_MOD_COUNT_FIELD)
    if versioned and (type(expected) is not int or expected < 0):
        raise PolicyViolation(
            guard, f"{ctx.tool_name}.{BASE_MOD_COUNT_FIELD} must be a non-negative integer."
        )

    target, server_now = _fetch_record_audit(ctx, table, query)
    if versioned:
        # An explicit precondition must never fail open, even when the default
        # time-based heuristic does. Also check self-edits and old edits: the
        # caller asked for this exact version, not merely a quiet time window.
        actual: Any = (target or {}).get("sys_mod_count")
        if isinstance(actual, str) and re.fullmatch(r"[0-9]+", actual):
            actual = int(actual)
        if type(actual) is not int or actual < 0:
            raise PolicyViolation(
                guard,
                f"Could not verify {label} against {ctx.tool_name}.{BASE_MOD_COUNT_FIELD}: "
                f"the live read did not return a valid {table}.sys_mod_count. "
                f"Nothing was written; re-read the record before retrying.",
            )
        if actual != expected:
            raise PolicyViolation(
                guard,
                f"Record version changed on {label}: expected {table}.sys_mod_count="
                f"{expected}, found {actual}. Nothing was written. Re-read the affected "
                f"fields, reapply your change, and pass the new version as "
                f"{ctx.tool_name}.{BASE_MOD_COUNT_FIELD}.",
            )
        ctx.version_checked = True
        return

    if target is None:
        # Distinguish "read FAILED" from "record legitimately absent":
        # _fetch_record_audit returns (None, None) only when the request itself
        # raised; a successful read with no matching row still parses the Date
        # header, so server_now is set. Fail-closed applies ONLY to the former —
        # a genuine record-not-found has nothing to conflict with.
        if server_now is None and _fail_closed():
            raise PolicyViolation(
                guard,
                f"Concurrent-edit guard could not verify {label}: the pre-write "
                f"audit read failed (network, ACL, or 5xx). Fail-closed mode "
                f"({ENV_WRITE_GUARDS_FAIL}=closed) blocks rather than risk a "
                f"silent lost update. Retry, or set {ENV_WRITE_GUARDS_FAIL} back "
                f"to its default (fail-open) if this instance denies audit reads.",
            )
        return  # fail-open (default): audit fetch failed or record absent

    other = (target.get("sys_updated_by") or "").strip()
    me = (_current_username(ctx.server) or "").strip()
    if not other or not me or other.lower() == me.lower():
        # Same user — never block your own work. Unknown identity (either side)
        # is uncertainty, and this guard fails open on uncertainty: it may only
        # block a CONFIRMED clash with someone else.
        return

    # server_now is ServiceNow's clock from the same response — drift-proof.
    elapsed = _elapsed_minutes(target.get("sys_updated_on"), now=server_now)
    if elapsed is None:
        return

    try:
        window = int(os.getenv(ENV_CONCURRENT_WINDOW_MIN, str(DEFAULT_CONCURRENT_WINDOW_MIN)))
    except ValueError:
        window = DEFAULT_CONCURRENT_WINDOW_MIN

    if elapsed > window:
        return

    raise PolicyViolation(
        guard,
        f"Concurrent edit detected on {label}.\n"
        f"  Last edited by '{other}' ~{int(elapsed)} min ago "
        f"(window: {window} min, current user: '{me}').\n"
        f"Re-fetch {table}.sys_mod_count and the affected fields, reapply your change, "
        f"then retry with {ctx.tool_name}.{BASE_MOD_COUNT_FIELD} set to that integer "
        f"— or wait out the window. The version is checked against a fresh live read; "
        f"it is not an atomic lock.",
    )


def _g3_concurrent_edit(ctx: WriteGuardContext) -> None:
    """G3 — block sn_write(update|delete) when the target was recently edited
    by someone else."""
    if not _concurrent_guard_enabled():
        return
    if ctx.tool_name != "sn_write":
        return
    action = (ctx.arguments.get("action") or "").lower()
    if action not in ("update", "delete"):
        return
    table = ctx.arguments.get("table")
    sys_id = ctx.arguments.get("sys_id")
    if not (table and sys_id):
        # Missing required args — let sn_write itself reject; guard skips.
        return
    _check_concurrent_edit(ctx, str(table), f"sys_id={sys_id}", f"{table}/{sys_id}", guard="G3")


def _g8_generic_concurrent_edit(ctx: WriteGuardContext) -> None:
    """G8 — extend concurrent-edit protection beyond sn_write to ANY write tool
    that names its target explicitly via `table` + `sys_id` args (e.g.
    update_portal_component, manage_portal_component update actions).

    Deliberately conservative: fires ONLY when both `table` and `sys_id` are
    present and non-empty, so the audited record is exactly the one being
    written — no risk of blocking the wrong record. Tools that identify records
    another way (e.g. by `number`) are covered by the registry guard instead.
    sn_write is handled by G3; registry tools by _g8_registry — skip both here
    to avoid a duplicate audit fetch."""
    if not _concurrent_guard_enabled():
        return
    if ctx.tool_name == "sn_write" or ctx.tool_name in _CONCURRENT_EDIT_REGISTRY:
        return
    table = str(ctx.arguments.get("table") or "").strip()
    sys_id = str(ctx.arguments.get("sys_id") or "").strip()
    if not (table and sys_id):
        return
    _check_concurrent_edit(ctx, table, f"sys_id={sys_id}", f"{table}/{sys_id}", guard="G8")


def _g8_registry_concurrent_edit(ctx: WriteGuardContext) -> None:
    """G8 (registry) — concurrent-edit protection for the manage_* write tools
    that identify their target by a tool-specific id arg (incident_id, change_id,
    workflow_id, …) rather than a generic `table`+`sys_id`.

    Only single-record update/delete actions on a known table are registered;
    ambiguous junction / multi-table actions (link, add_members, …) and create
    actions are intentionally left out → they fail-open (pass through). The audit
    query ORs the id across its possible columns (sys_id / number / name) so it
    matches the exact record regardless of which identifier form was passed."""
    if not _concurrent_guard_enabled():
        return
    primary = _CONCURRENT_EDIT_REGISTRY.get(ctx.tool_name)
    targets = ([primary] if primary else []) + list(
        _CONCURRENT_EDIT_REGISTRY_SECONDARY.get(ctx.tool_name, ())
    )
    action = str(ctx.arguments.get("action") or "").lower()
    for target in targets:
        if action not in target.update_actions:
            continue
        value = str(ctx.arguments.get(target.id_arg) or "").strip()
        if not value:
            continue
        # Resolve the target table — static, or derived from args for multi-table
        # tools. An unresolvable table fails open (skip) rather than guessing.
        table = target.table_fn(ctx.arguments) if target.table_fn else target.table
        if not table:
            continue
        # `sys_id:<id>` is an identifier these tools accept, not a value in any column.
        plain = str(value).removeprefix("sys_id:")
        query = "^OR".join(f"{col}={plain}" for col in target.id_columns)
        _check_concurrent_edit(ctx, table, query, f"{table}/{value}", guard="G8")


def _fetch_existing_by_name(
    ctx: WriteGuardContext,
    table: str,
    column: str,
    name: str,
    scope_column: Optional[str] = None,
    scope_value: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """LIVE remote check for an existing record with this name. Returns the first
    match (sys_id + name) or None. None ALSO on any failure — including a read
    denied by ACL — so the guard is permission-flexible: it never blocks a create
    just because it couldn't look first."""
    try:
        from servicenow_mcp.tools.sn_api import sn_query_page

        # name values shouldn't contain encoded-query operators; strip to be safe.
        safe = name.replace("^", "").replace("=", "")
        query = f"{column}={safe}"
        fields = f"sys_id,{column}"
        if scope_column and scope_value:
            safe_scope = str(scope_value).replace("^", "").replace("=", "")
            query += f"^{scope_column}={safe_scope}"
            fields += f",{scope_column}"
        records, _ = sn_query_page(
            ctx.server.config,
            ctx.server.auth_manager,
            table=table,
            query=query,
            fields=fields,
            limit=1,
            offset=0,
            display_value=False,
            fail_silently=True,
        )
        if records:
            return records[0]
    except Exception:
        logger.debug("Duplicate-name check failed for %s.%s=%s", table, column, name, exc_info=True)
    return None


def _g9_duplicate_create(ctx: WriteGuardContext) -> None:
    """G9 — block creating a record whose name already exists, for the registered
    tables where a duplicate name is a real problem (sys_update_set, wf_workflow,
    sys_user_group, sys_user). Override with allow_duplicate='true'. Fail-open if
    the existence check can't run (no read access, transient error)."""
    target = _CREATE_DUP_REGISTRY.get(ctx.tool_name)
    if target is None:
        return
    if str(ctx.arguments.get("action") or "").lower() != "create":
        return
    name = str(ctx.arguments.get(target.name_arg) or "").strip()
    if not name:
        return
    if str(ctx.arguments.get(ALLOW_DUPLICATE_FIELD) or "").lower().strip() in _ALLOW_DUPLICATE_TRUE:
        return  # explicit, deliberate duplicate

    scope_value: Optional[str] = None
    if target.scope_arg:
        scope_value = str(ctx.arguments.get(target.scope_arg) or "").strip() or None
        if scope_value is None:
            # The clash is name AND scope; without the scope this check can only
            # ask a broader question than the one it is registered for, and a
            # name-only match here would block a legitimate same-name sibling.
            return

    existing = _fetch_existing_by_name(
        ctx,
        target.table,
        target.name_column,
        name,
        scope_column=target.scope_column,
        scope_value=scope_value,
    )
    if existing is None:
        return  # none found, or check couldn't run — fail-open

    where = f" on {target.scope_column}='{scope_value}'" if scope_value else ""
    raise PolicyViolation(
        "G9",
        f"A {target.table} with {target.name_column}='{name}'{where} already exists "
        f"(sys_id={existing.get('sys_id')}). Creating another would make a silent "
        f"duplicate. If that is intended, add {ALLOW_DUPLICATE_FIELD}='true'; "
        f"otherwise update the existing record instead.",
    )


def _g10_session_identity(ctx: WriteGuardContext) -> None:
    """G10 — the live session user must match the profile's declared owner.

    Multi-user setups run each instance under a known person (declared via the
    browser auth ``username``). Browser SSO sessions are adopted from a shared
    per-instance disk cache, so after a reconnect the live session can silently
    belong to a DIFFERENT user — every write would then be recorded under that
    user and captured into THEIR active update set. One identity read (TTL-
    cached, ~free); only runs for browser auth with a declared username.

    Fail-open on an unresolvable identity (transient blip — the write itself
    would 401 on a truly dead session); SERVICENOW_WRITE_GUARDS_FAIL=closed
    blocks instead.
    """
    try:
        auth = ctx.server.config.auth
        if auth.type.value != "browser" or not auth.browser:
            return
        declared = str(auth.browser.username or "").strip()
    except Exception:
        return
    if not declared:
        return

    from servicenow_mcp.tools.sn_api import resolve_live_username

    try:
        actual = str(resolve_live_username(ctx.server.config, ctx.server.auth_manager) or "")
    except Exception:
        actual = ""
    actual = actual.strip()

    if not actual:
        if _fail_closed():
            raise PolicyViolation(
                "G10",
                f"Could not verify who this session is logged in as, and "
                f"{ENV_WRITE_GUARDS_FAIL}=closed blocks unverified writes. This "
                f"instance is declared for user '{declared}'. Run sn_health, "
                f"re-login if needed, then retry.",
            )
        return

    if actual.lower() == declared.lower():
        return

    raise PolicyViolation(
        "G10",
        f"Blocked: this session is logged in as '{actual}', but this instance is "
        f"declared for user '{declared}'. The write would be recorded as "
        f"'{actual}' and captured into their active update set. Log in again as "
        f"'{declared}' (or correct the declared username in the instance config), "
        f"then retry.",
    )


# ---------------------------------------------------------------------------
# G11 — Update-set confirmation (asks once per set, never a wall)
# ---------------------------------------------------------------------------
# The update set is session state that outlives the task that picked it: the
# previous task's set is still current when the next task starts, another
# terminal can switch it, and a fresh session sits in Default. The post-write
# stamp (update_set_context) only reports that AFTER the change was captured,
# when the fix is a move_file instead of a choice. G11 moves the question in
# front of the first write — once per (instance, set), so a deliberate choice
# costs one round-trip and then gets out of the way.

CONFIRM_UPDATE_SET_FIELD = "confirm_update_set"

# Writes to tables ServiceNow does not capture into update sets (task / data
# records), plus the tools that ARE the remedy. A tool not listed here is
# assumed to be captured: asking about a set that did not matter costs one
# retry, skipping one that did costs the deploy.
_UPDATE_SET_EXEMPT_TOOLS = frozenset(
    {
        "manage_changeset",
        "manage_session_context",
        "manage_incident",
        "manage_change",
        "approve_change",
        "submit_change_for_approval",
        "manage_problem",
        "manage_request_item",
        "manage_approval",
        "manage_asset",
        "manage_procurement",
        "manage_hardware_disposal",
        # Refuses sys_* and every table extending sys_metadata, so what it writes
        # is data — never captured in an update set.
        "manage_data_update",
        "manage_user",
        "manage_group",
        "manage_kb_article",
        "manage_project",
        "create_project",
        "update_project",
        "manage_epic",
        "create_epic",
        "update_epic",
        "manage_story",
        "create_story",
        "update_story",
        "create_story_dependency",
        "delete_story_dependency",
        "manage_scrum_task",
        "create_scrum_task",
        "update_scrum_task",
        # The debug browser's own session has its own picker; the API session's
        # set says nothing about where a click in that window is captured.
        "act_in_debug_window",
        "inspect_debug_window",
    }
)

# How long an approval of a set outlives the process that took it. A restart
# used to forget every approval, and the commonest restart is the user's own
# /mcp reconnect in the middle of a task: the set they had just approved was
# asked about again right after (measured live). Half a day covers a working
# session; the next morning's leftover set is asked about again.
_APPROVAL_TTL_S = 12 * 3600.0
_APPROVALS_FILE = "update_set_approvals.json"


def _approvals_file() -> Any:
    from servicenow_mcp.utils.state_dir import state_dir

    return state_dir() / _APPROVALS_FILE


class _ApprovedSets:
    """(instance_url, update_set sys_id) pairs chosen or approved, kept on disk.

    Set-shaped on purpose (``add``, ``in``, ``clear``) so every caller reads it
    as before. Shared by this user's MCP processes on this machine; the current
    set is per user on the instance as well, so one answer holds for them all.
    Default is never added (the callers refuse it). A file that cannot be read
    or written degrades to this process's memory: the worst case is a repeated
    question, never a write into a set nobody approved.
    """

    def __init__(self) -> None:
        self._memory: Dict[Tuple[str, str], float] = {}

    @staticmethod
    def _key(item: Tuple[str, str]) -> str:
        return f"{item[0]}|{item[1]}"

    def _load(self) -> Dict[str, float]:
        try:
            import json

            raw = json.loads(_approvals_file().read_text(encoding="utf-8"))
            return {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001 - missing or unreadable: memory only
            return {}

    def _save(self, data: Dict[str, float]) -> None:
        try:
            import json

            path = _approvals_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001 - memory still holds it for this process
            logger.debug("G11 approval file write failed", exc_info=True)

    def add(self, item: Tuple[str, str]) -> None:
        now = time.time()
        self._memory[item] = now
        data = {k: t for k, t in self._load().items() if now - t < _APPROVAL_TTL_S}
        data[self._key(item)] = now
        self._save(data)

    def __contains__(self, item: object) -> bool:
        if not (isinstance(item, tuple) and len(item) == 2):
            return False
        now = time.time()
        seen = self._memory.get(item)  # type: ignore[arg-type]
        if seen is not None and now - seen < _APPROVAL_TTL_S:
            return True
        stored = self._load().get(self._key(item))  # type: ignore[arg-type]
        if stored is not None and now - stored < _APPROVAL_TTL_S:
            self._memory[item] = stored  # type: ignore[index]
            return True
        return False

    def discard(self, item: Tuple[str, str]) -> None:
        self._memory.pop(item, None)
        data = self._load()
        if data.pop(self._key(item), None) is not None:
            self._save(data)

    def clear(self) -> None:
        self._memory.clear()
        self._save({})


_CONFIRMED_UPDATE_SETS = _ApprovedSets()
# When each set was last asked about, unanswered. Seven parallel pushes into one
# set got the full question seven times (measured in a live log): one answer
# covers them all, so a repeat inside the window says only that.
_ASKED_UPDATE_SETS: Dict[Tuple[str, str], float] = {}
_G11_REPEAT_WINDOW_S = 600.0

# Tools whose `update_set` argument switches the session to that set before the
# write, and abort when it cannot. The current set is then not where the write
# lands, so asking about it is asking the wrong question (measured: a create with
# update_set=<new set> was refused over the set it was about to leave).
_SWITCHES_TO_NAMED_SET = frozenset(
    {
        "manage_portal_action",
        "manage_portal_component",
        "manage_portal_layout",
        "manage_mobile_config",
        "manage_config_record",
        "update_remote_from_local",
    }
)


def _names_a_non_default_set(ctx: WriteGuardContext, named: str) -> bool:
    """True only when *named* is proven to be a set other than Default.

    A name is checked as written (the tool resolves it among in-progress sets and
    aborts on no match). A sys_id is read: an unread or missing row proves
    nothing, so the normal question stands.
    """
    from servicenow_mcp.tools.session_context_tools import is_default_update_set

    is_sys_id = len(named) == 32 and all(c in "0123456789abcdef" for c in named.lower())
    if not is_sys_id:
        return not is_default_update_set({"name": named})
    rec = _fetch_one(ctx.server, "sys_update_set", f"sys_id={named}", "sys_id,name")
    name = _flat((rec or {}).get("name")).strip()
    if not name or is_default_update_set({"name": name}):
        return False
    # Named by sys_id and read: the same choice as set_update_set, so it is
    # remembered — the NEXT write (often by a tool with no update_set argument)
    # lands in this set and must not be asked about it again.
    _CONFIRMED_UPDATE_SETS.add((_instance_key(ctx.server.config), named))
    return True


def _instance_key(config: Any) -> str:
    return str(getattr(config, "instance_url", "") or "").rstrip("/").lower()


def note_update_set_chosen(config: Any, sys_id: str, name: str = "") -> None:
    """Record that the caller explicitly picked this set (manage_session_context).

    Picking Default is not a choice worth remembering — it is the one set whose
    captures never ship, so it keeps asking.
    """
    if not sys_id:
        return
    from servicenow_mcp.tools.session_context_tools import is_default_update_set

    if is_default_update_set({"name": name}):
        return
    _CONFIRMED_UPDATE_SETS.add((_instance_key(config), sys_id))


def _recent_update_sets(
    ctx: WriteGuardContext, created_by: Optional[str]
) -> Optional[List[Dict[str, str]]]:
    """Most recently created sets (any state) — by *created_by*, or by anyone
    except Default when None. None when unreadable."""
    try:
        from servicenow_mcp.tools.sn_api import sn_query_page

        if created_by:
            query = "sys_created_by=" + created_by.replace("^", "").replace("=", "")
        else:
            query = "name!=Default"
        rows, _ = sn_query_page(
            ctx.server.config,
            ctx.server.auth_manager,
            table="sys_update_set",
            query=query,
            fields="sys_id,name,state,application",
            limit=8,
            offset=0,
            display_value="all",
            orderby="-sys_created_on",
            fail_silently=False,
        )
    except Exception:
        logger.debug("G11 recent update set read failed", exc_info=True)
        return None
    out = []
    for row in rows or []:
        state_raw, state_label = _ref_pair(row.get("state"))
        _app_id, app = _ref_pair(row.get("application"))
        out.append(
            {
                "sys_id": _flat(row.get("sys_id")),
                "name": _flat(row.get("name")),
                # Raw choice value first ("in progress"), so it compares against
                # the fixed closed-state vocabulary rather than a localized label.
                "state": (state_raw or state_label).strip().lower(),
                "application": app,
            }
        )
    return out


def _g11_update_set_confirmation(ctx: WriteGuardContext) -> None:
    """G11 — ask which update set before the first captured write into it.

    Browser auth only (the current set is session state the Table API cannot
    see). Fail-open when the set cannot be read; SERVICENOW_WRITE_GUARDS_FAIL=
    closed asks instead.
    """
    if ctx.tool_name in _UPDATE_SET_EXEMPT_TOOLS:
        return
    try:
        if ctx.server.config.auth.type.value != "browser":
            return
    except Exception:
        return

    from servicenow_mcp.tools.session_context_tools import (
        get_current_update_set,
        is_default_update_set,
        names_update_set,
        split_picker_label,
    )

    config = ctx.server.config
    named = str(ctx.arguments.get("update_set") or "").strip()
    if named and ctx.tool_name in _SWITCHES_TO_NAMED_SET and _names_a_non_default_set(ctx, named):
        # Naming the set in the call IS the choice; Default still asks below.
        return

    us = get_current_update_set(config, ctx.server.auth_manager)
    if not us or not us.get("sys_id"):
        if _fail_closed():
            raise PolicyViolation(
                "G11",
                f"Could not read this session's current update set, and "
                f"{ENV_WRITE_GUARDS_FAIL}=closed blocks writes whose capture target is "
                f"unknown. Check it with manage_session_context(action='get'), then retry.",
            )
        return

    sys_id = us["sys_id"]
    key = (_instance_key(config), sys_id)
    if key in _CONFIRMED_UPDATE_SETS:
        return

    name, _ = split_picker_label(str(us.get("name") or ""))
    name = name.strip() or sys_id
    approval = str(ctx.arguments.get(CONFIRM_UPDATE_SET_FIELD) or "").strip().lower()
    if names_update_set(approval, us):
        if not is_default_update_set(us):
            _CONFIRMED_UPDATE_SETS.add(key)
        return

    asked_at = _ASKED_UPDATE_SETS.get(key)
    if asked_at is not None and time.time() - asked_at < _G11_REPEAT_WINDOW_S:
        mismatch = (
            f"You approved '{ctx.arguments.get(CONFIRM_UPDATE_SET_FIELD)}', not this set. "
            if approval
            else ""
        )
        raise PolicyViolation(
            "G11",
            f"{mismatch}Same question as the earlier G11 refusal, still unanswered: this "
            f"write would be captured into update set '{name}' (sys_id {sys_id}). One answer "
            f"covers every write into it — ask the user once, then retry with "
            f"{CONFIRM_UPDATE_SET_FIELD}='{name}', or switch sets first. Nothing was written.",
        )

    rec = _fetch_one(
        ctx.server, "sys_update_set", f"sys_id={sys_id}", "sys_id,application,sys_created_by"
    )
    _scope_id, scope = _ref_pair((rec or {}).get("application"))
    owner = _flat((rec or {}).get("sys_created_by")).strip()
    me = (_current_username(ctx.server) or "").strip()

    lines: List[str] = []
    if approval:
        # The approval named a set, just not this one — say so, or the caller
        # reads the repeated question as the approval being ignored.
        lines.append(
            f"You approved '{ctx.arguments.get(CONFIRM_UPDATE_SET_FIELD)}', but this "
            f"write would be captured into '{name}' (sys_id {sys_id}). An approval only "
            f"counts for the set the write actually lands in."
        )
    if is_default_update_set(us):
        lines.append(
            f"Current update set is 'Default'{f' ({scope})' if scope else ''}. Changes "
            f"captured there never promote — this write would land on this instance only."
        )
    else:
        whose = ""
        if owner and me and owner.lower() != me.lower():
            whose = f", created by {owner}, not you ('{me}')"
        lines.append(
            f"This write would be captured into update set '{name}' "
            f"(sys_id {sys_id}{f', scope {scope}' if scope else ''}{whose}). It has not "
            f"been chosen in this session — it may be left over from an earlier task "
            f"or switched by another session."
        )

    recent = _recent_update_sets(ctx, me) if me else None
    if recent is None:
        lines.append(
            "Your other update sets could not be listed"
            + ("" if me else " (session user unresolved)")
            + " — check manually before choosing."
        )
    else:
        open_sets = [
            r for r in recent if r["sys_id"] != sys_id and r["state"] not in _CLOSED_STATES_FOR_G11
        ]
        if open_sets:
            listed = "; ".join(
                f"'{r['name']}' ({r['application'] or 'scope ?'}, {r['state'] or 'state ?'}, "
                f"{r['sys_id']})"
                for r in open_sets[:5]
            )
            lines.append(f"Your open sets: {listed}.")
        elif not recent:
            # Said, not omitted: a missing list reads as "nothing to choose from"
            # only when the reader is told the list was read and came back empty.
            lines.append(f"You ('{me}') have created no update sets on this instance.")
        names = [r["name"] for r in recent if r["name"]]
        if names:
            lines.append(
                "Your recent set names (newest first, for a new name in the same "
                f"pattern): {', '.join(repr(n) for n in names[:6])}."
            )
        if len(names) < 3:
            # Too few of your own to show a pattern — the team's naming lives in
            # everyone's sets, so show the instance's latest instead.
            team = _recent_update_sets(ctx, None)
            team_names = list(
                dict.fromkeys(
                    r["name"] for r in (team or []) if r["name"] and r["name"] not in names
                )
            )
            if team_names:
                lines.append(
                    "Recent set names on this instance (anyone, newest first — the team's "
                    f"naming pattern): {', '.join(repr(n) for n in team_names[:6])}."
                )

    # The current set is one per user, shared by every session: a tool that can
    # name its set in the call is pointed there rather than at a session switch.
    names_in_call = ctx.tool_name in _SWITCHES_TO_NAMED_SET
    switch = (
        "(2) another set: retry with update_set=<name|sys_id>; "
        if names_in_call
        else "(2) switch: manage_session_context(action='set_update_set', update_set_id=...); "
    )
    lines.append(
        "ASK THE USER which of these — do not pick for them: "
        f"(1) continue in '{name}': retry with {CONFIRM_UPDATE_SET_FIELD}='{name}'; "
        f"{switch}"
        "(3) new set: propose a name, get approval, then manage_changeset(action='create', "
        "name=..., application=<scope>) and "
        + ("pass it as update_set. " if names_in_call else "set_update_set. ")
        + "Nothing was written."
    )
    _ASKED_UPDATE_SETS[key] = time.time()
    raise PolicyViolation("G11", " ".join(lines))


def update_set_question_after_switch(
    config: Any, auth_manager: Any, tool_name: str, approval: Optional[str]
) -> Optional[str]:
    """G11 again, for a tool that switched the session's app itself.

    The server runs G11 before the tool, on the set that is current THEN. A tool
    that moves the session into a record's app (the push does, or the server
    refuses the write) lands the write in that app's set instead, which G11 never
    saw. Measured live: a push into a scoped widget went into that app's set
    unasked, and the next push of the same widget was asked about the set the
    first one had already written to. Call this after the switch and before the
    write: None means go ahead, a string is the question, and nothing may be
    written.
    """
    if not _guards_enabled():
        return None
    from types import SimpleNamespace

    ctx = WriteGuardContext(
        SimpleNamespace(config=config, auth_manager=auth_manager),
        tool_name,
        {CONFIRM_UPDATE_SET_FIELD: approval} if approval else {},
    )
    try:
        _g11_update_set_confirmation(ctx)
    except PolicyViolation as exc:
        return str(exc)
    return None


# States that cannot receive a capture — same vocabulary as the push check.
_CLOSED_STATES_FOR_G11 = frozenset({"complete", "committed", "closed", "ignore", "released"})


# ---------------------------------------------------------------------------
# Update-set awareness (NON-blocking)
# ---------------------------------------------------------------------------
# Surface WHERE a write is captured (which update set + scope) so the user is
# fully aware — especially when another session changed the current update set,
# or it points at a different app / Default. We never block: the ServiceNow UI
# lets the user do the same, so we inform rather than prevent. Fail-open: any
# read failure / basic auth → no field, write proceeds unchanged.


_REF_SYS_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def _ref_pair(value: Any) -> Tuple[str, str]:
    """(sys_id, display) from a Table API reference field (dict or bare string).

    A bare string is classified by SHAPE, never assumed to be both halves. It
    used to return ``(s, s)``, so when the read collapsed a reference to its
    LABEL the label became the sys_id — and `aligned` below, which reads as a
    sys_id comparison, was in fact comparing two display names. Two different
    scopes that share a name would have scored as aligned: a guard claiming
    more than it read. Unknown now yields an empty sys_id, so the comparison
    declines to run instead of answering from a name.
    """
    if isinstance(value, dict):
        return str(value.get("value") or ""), str(value.get("display_value") or "")
    s = str(value or "").strip()
    if _REF_SYS_ID_RE.match(s):
        return s, ""
    return "", s


def _flat(value: Any) -> str:
    """A plain (non-reference) field's text, raw or as a {value, display_value} pair."""
    sys_id, display = _ref_pair(value)
    return display or sys_id


def _fetch_one(server: Any, table: str, query: str, fields: str) -> Optional[Dict[str, Any]]:
    try:
        from servicenow_mcp.tools.sn_api import sn_query_page

        rows, _ = sn_query_page(
            server.config,
            server.auth_manager,
            table=table,
            query=query,
            fields=fields,
            limit=1,
            offset=0,
            # "all", not True: `true` collapses every reference to its display
            # label, and the scope comparison below needs the sys_id half. Plain
            # fields arrive as {value, display_value} pairs under "all", so read
            # them through _flat.
            display_value="all",
            fail_silently=True,
        )
        return rows[0] if rows else None
    except Exception:
        return None


def _resolve_write_record(
    tool_name: str, arguments: Dict[str, Any], result: Any
) -> Optional[Tuple[str, str]]:
    """Best-effort (table, sys_id) of the record a write targeted, for the scope
    comparison. None when it can't be determined → base awareness only."""
    target = _CONCURRENT_EDIT_REGISTRY.get(tool_name)
    table = target.table if target else ""
    table = table or str(arguments.get("table") or "").strip()
    sys_id = ""
    if isinstance(result, dict):
        sys_id = str(result.get("sys_id") or "").strip()
        comp = result.get("component")
        if isinstance(comp, dict):
            table = table or str(comp.get("table") or "").strip()
            sys_id = sys_id or str(comp.get("sys_id") or "").strip()
    sys_id = sys_id or str(arguments.get("sys_id") or "").strip()
    return (table, sys_id) if (table and sys_id) else None


# ServiceNow auto-names each user's personal update set "<Display Name> <N>"
# (e.g. "Jane Doe 1") the first time they touch one. Matched by shape, not a
# fixed list — display names are unbounded, so this can only ever say "looks
# like" one. A renamed personal set or a shared set that happens to end in a
# number is a false negative or false positive this stays silent about either
# way; that is the same trade `is_default_update_set` already makes on 'Default'.
_PERSONAL_UPDATE_SET_NAME_RE = re.compile(r"^.+\s\d+$")


def _looks_like_personal_update_set(name: str) -> bool:
    return bool(_PERSONAL_UPDATE_SET_NAME_RE.match((name or "").strip()))


def update_set_context(
    server: Any, tool_name: str, arguments: Dict[str, Any], result: Any
) -> Optional[Dict[str, Any]]:
    """Awareness stamp merged into a write's result: which update set (+ scope)
    the change is captured into, whether that scope matches the record, and
    whether the set looks like someone else's personal working set.

    The scope check alone misses a real incident: current update set and the
    record you are writing both sitting in the SAME (wrong) scope reads as
    `aligned=True` — internally consistent, but silent about whose update set
    that scope's records are landing in. A personal set left current by an
    earlier, unrelated task reads as perfectly aligned right up until someone
    else's "<Name> <N>" set is promoted or discarded and every change captured
    into it goes with it.

    Browser auth only (the current update set is session state). Never raises —
    returns None to skip on any uncertainty so a write is never affected.
    """
    try:
        from servicenow_mcp.utils.config import AuthType

        if getattr(getattr(server.config, "auth", None), "type", None) != AuthType.BROWSER:
            return None

        from servicenow_mcp.tools.session_context_tools import (
            get_current_update_set,
            is_default_update_set,
        )

        us = get_current_update_set(server.config, server.auth_manager)
        if not us or not us.get("sys_id"):
            return None

        usrec = _fetch_one(
            server,
            "sys_update_set",
            f"sys_id={us['sys_id']}",
            "sys_id,name,application,sys_created_by",
        )
        us_scope_id, us_scope_name = _ref_pair(usrec.get("application")) if usrec else ("", "")

        # The record's own name, not the picker's "Name [App]" label: the label
        # is not what sys_update_set stores and cannot be passed back to
        # update_set_name. The sys_id rides along because two sets in different
        # applications are routinely given the same name, and then the name
        # identifies nothing.
        us_name = _flat((usrec or {}).get("name")).strip() or us.get("name") or us["sys_id"]
        ctx: Dict[str, Any] = {
            "update_set": us_name,
            "update_set_id": us["sys_id"],
            "update_set_scope": us_scope_name or us_scope_id or "unknown",
        }

        # Opportunistic scope comparison when the record is resolvable.
        aligned: Optional[bool] = None
        record = _resolve_write_record(tool_name, arguments, result)
        if record:
            rec = _fetch_one(server, record[0], f"sys_id={record[1]}", "sys_id,sys_scope")
            if rec is not None:
                rec_scope_id, rec_scope_name = _ref_pair(rec.get("sys_scope"))
                if rec_scope_id and us_scope_id:
                    aligned = rec_scope_id == us_scope_id
                    ctx["record_scope"] = rec_scope_name or rec_scope_id

        notes: List[str] = []
        if is_default_update_set(us):
            ctx["aligned"] = False
            notes.append(
                "⚠ Current update set is 'Default' — changes are usually captured here by "
                "accident. Verify this is where you want them before relying on it."
            )
        elif aligned is False:
            ctx["aligned"] = False
            notes.append(
                f"⚠ Captured into update set '{ctx['update_set']}' (scope "
                f"{ctx['update_set_scope']}), but the record is in scope "
                f"{ctx.get('record_scope')}. Another session may have changed your current "
                "update set — verify this is the intended target."
            )
        elif aligned is True:
            ctx["aligned"] = True

        # Orthogonal to the scope check above: a personal set can sit in the
        # RIGHT scope (so `aligned` reads True or is never even resolvable) and
        # still be the WRONG set, because it belongs to someone else. Scope
        # agreement only proves internal consistency between the set and the
        # record — never that this is the set you meant to be working in.
        owner = _flat((usrec or {}).get("sys_created_by")).strip()
        me = _current_username(server)
        if (
            owner
            and me
            and owner.lower() != me.lower()
            and _looks_like_personal_update_set(us_name)
        ):
            ctx["update_set_owner"] = owner
            notes.append(
                f"⚠ '{ctx['update_set']}' looks like {owner}'s personal update set, not "
                f"yours ('{me}') — changes captured here can be lost or reverted when "
                "they close or promote it. Verify this is the update set you meant to be in."
            )

        # No note in the benign case: it only ever restated update_set and
        # update_set_scope, which are right here. A note in this stamp MEANS
        # "something is off" — spending it on "everything is fine" both costs
        # every single write and dulls the cases above, which are the ones
        # that must read as alarming.
        # The current update set is a USER preference, not per session: the
        # debug window (Workflow Studio autosaving into a scoped app) and every
        # other session of the same account move it. Measured: it flipped at the
        # exact seconds the window saved, with one terminal working. Say so on
        # the write where it is first seen, not on the next wrong capture.
        instance = str(getattr(server.config, "instance_url", "") or "")
        before = _LAST_SEEN_UPDATE_SET.get(instance)
        # Every app has its own "Default": a bare name cannot say which one moved
        # where ('Default' → 'Default' was printed live), so the scope rides along.
        label = f"'{us_name}' ({ctx['update_set_scope']})"
        _LAST_SEEN_UPDATE_SET[instance] = (us["sys_id"], us_name, label)
        # A deliberate pick is the caller's own move, not news — and so is a tool
        # that switched the session app itself and says so in its own response
        # (manage_changeset create lands the session in the set's app). Blaming
        # the debug window or another session for that names a cause never read.
        moved_by_this_call = isinstance(result, dict) and bool(result.get("session_application"))
        if (
            before
            and before[0] != us["sys_id"]
            and tool_name != "manage_session_context"
            and not moved_by_this_call
        ):
            ctx["changed_from"] = before[1]
            notes.append(
                f"⚠ Current update set changed since your last write: {before[2]} → "
                f"{label}. It is per USER, not per session: the debug window (Workflow "
                "Studio saving in a scoped app switches it) or another session of the same "
                "user moved it. Switch back with "
                f"manage_session_context(action='set_update_set', update_set_id='{before[0]}') "
                "if this is not where the next change belongs."
            )

        if notes:
            ctx["note"] = " ".join(notes)
            return ctx
        # Benign and the same set as the previous write: the full stamp only
        # restates what the caller was told one write ago. It was still READ
        # live above — only the repetition is dropped. Measured: a Workflow
        # Studio session stamped every one of 126 clicks with the same block.
        if before and before[0] == us["sys_id"]:
            return {"update_set": us_name, "unchanged": True}
        return ctx
    except Exception:
        logger.debug("update_set_context computation failed", exc_info=True)
        return None


# instance_url -> (sys_id, name) of the current update set at this process's last write.
_LAST_SEEN_UPDATE_SET: Dict[str, Tuple[str, str, str]] = {}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_write_guards(
    server: Any, tool_name: str, arguments: Dict[str, Any], *, preview: bool = False
) -> None:
    """Local pre-confirm guards (G6, G7) — NO network. Raises PolicyViolation on
    first failure. Called from server._call_tool_impl BEFORE the confirm gate so
    structural violations fail with a specific message.

    ``preview`` is a dry_run the dry-run guard holds to no write. G6 still runs (a
    write that will be refused must not preview as one that would go out); G7 does
    not: its second approval is for a publish, and a preview publishes nothing.
    Demanding it made `commit dry_run=true` unreachable without the approval the
    preview was meant to inform.

    Concurrent-edit detection (G3/G8) is intentionally NOT here: it makes a live
    audit fetch, so it must run only AFTER the confirm gate passes — see
    run_post_confirm_guards. This keeps the invariant "an unconfirmed mutation
    touches the network zero times".
    """
    if not _guards_enabled():
        return
    if _is_read_only(tool_name, arguments):
        return

    ctx = WriteGuardContext(server, tool_name, arguments)
    _g6_flow_designer_raw_write(ctx)
    _g6_variable_value_for_flow(ctx)
    if not preview:
        _g7_publish_extra_confirm(ctx)


def run_post_confirm_guards(server: Any, tool_name: str, arguments: Dict[str, Any]) -> None:
    """Post-confirm network guards. Each makes ONE live remote read, so they run
    AFTER the confirm gate — an unconfirmed write is rejected first and never
    reaches the network. Covers:
      • G10 — session identity: block writes when the live session user differs
        from the profile's declared owner (browser auth with username set).
      • G3/G8 — concurrent edit: block overwriting a DIFFERENT user's recent edit
        on an update/delete (creates pass through).
      • G9 — duplicate create: block creating a same-name record where that is a
        real clash (override with allow_duplicate='true').
    Raises PolicyViolation on a confirmed violation."""
    if not _guards_enabled():
        if BASE_MOD_COUNT_FIELD in arguments:
            raise PolicyViolation(
                "G8",
                f"Cannot check {tool_name}.{BASE_MOD_COUNT_FIELD} while write guards are "
                f"disabled. Enable the guards before using an explicit version precondition.",
            )
        return
    if _is_read_only(tool_name, arguments):
        return

    ctx = WriteGuardContext(server, tool_name, arguments)
    # Identity first: with the wrong user logged in, the concurrent-edit and
    # duplicate reads below would themselves run (and reason) as that user.
    _g10_session_identity(ctx)
    _g11_update_set_confirmation(ctx)
    _g3_concurrent_edit(ctx)
    _g8_generic_concurrent_edit(ctx)
    _g8_registry_concurrent_edit(ctx)
    if BASE_MOD_COUNT_FIELD in arguments and not ctx.version_checked:
        raise PolicyViolation(
            "G8",
            f"{tool_name}.{BASE_MOD_COUNT_FIELD} requires one existing-record target "
            f"checked by the concurrent-edit guard. This action has no such target "
            f"or that guard is disabled; remove the precondition only if it is unintended.",
        )
    _g9_duplicate_create(ctx)


def strip_guard_fields(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Remove pre-confirm guard fields before the confirm gate. (allow_duplicate
    is consumed by the POST-confirm G9 guard, so it is stripped later, alongside
    the confirm field.)"""
    return {k: v for k, v in arguments.items() if k != CONFIRM_PUBLISH_FIELD}


def strip_post_confirm_fields(
    arguments: Dict[str, Any], keep: Iterable[str] = ()
) -> Dict[str, Any]:
    """Remove post-confirm guard fields (allow_duplicate, confirm_update_set)
    before the tool runs — except those the tool's own params model declares
    (``keep``). A tool that runs its own check on the same field (the portal
    per-record update-set gate) must still receive it, or that check can never
    pass."""
    kept = set(keep)
    return {
        k: v
        for k, v in arguments.items()
        if k in kept
        or k not in (ALLOW_DUPLICATE_FIELD, CONFIRM_UPDATE_SET_FIELD, BASE_MOD_COUNT_FIELD)
    }
