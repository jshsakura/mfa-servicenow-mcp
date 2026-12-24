"""manage_mobile_config — Now Mobile / Mobile App Builder records (sys_sg_* tables).

Data items, list streams, list item configs, segments, functions (buttons),
write-back actions, parameter maps, button instances: everything Mobile App
Builder saves lives in a sys_sg_* table. There was no tool for any of them, so
a mobile change arrived as a debug-window click path or a hand-run Background
Script.

One record per call, any sys_sg_* table. What keeps that safe:

- OOTB records are read-only. Measured on a PDI: all 3,380 shipped sys_sg_*
  rows carry a sys_package of class sys_plugins or sys_store_app, while a
  customer's record carries Global (class sys_scope) or a custom app (sys_app).
  Changing a shipped record makes it skip upgrades, so update refuses anything
  that is not provably the customer's unless confirm_shipped names the shipping
  package (a gate, not a wall: setting an OOTB flag is sometimes the standard way). A NEW record may point at an OOTB one
  (e.g. a stream linked into the OOTB "Submitted" segment) — that is how the
  builder extends shipped screens.
- Field names come from the live dictionary (inherited columns included): the
  Table API drops an unknown column without a word, so a typo would report
  success with the value missing.
- A reference must hold a sys_id that exists in the referenced table.
- Never into a Default update set; the result names the set the change was
  captured in, read from sys_update_xml rather than assumed.
- Every write is read back; a field that did not land is reported.
"""

import logging
import re
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.query_fields import table_ancestry, table_columns
from servicenow_mcp.utils.registry import register_tool

from .portal_action_tools import _insert, _patch, _raw, _read, _verify
from .portal_crud_tools import align_session_for_create
from .session_context_tools import get_current_update_set, is_default_update_set

logger = logging.getLogger(__name__)

_PREFIX = "sys_sg_"
_SYS_ID = re.compile(r"^[0-9a-f]{32}$")
# sys_package classes a customer's own record carries: Global and custom apps.
_CUSTOMER_PACKAGE_CLASSES = frozenset({"sys_scope", "sys_app"})
_GET_LIMIT_MAX = 50
_META = "sys_id,sys_scope,sys_package,sys_package.name,sys_package.sys_class_name"


class ManageMobileConfigParams(BaseModel):
    """Now Mobile config records."""

    action: Literal["get", "create", "update"] = Field(
        ..., description="get = read; create / update one record (dry_run shows it first)"
    )
    table: str = Field(..., description="sys_sg_* table, e.g. sys_sg_data_item")
    record_id: Optional[str] = Field(default=None, description="sys_id of one record")
    query: Optional[str] = Field(
        default=None, description="get: encoded query instead of record_id"
    )
    columns: Optional[str] = Field(
        default=None, description="get: comma-separated columns (default: all)"
    )
    limit: int = Field(default=10, description="get: max rows (50)")
    fields: Dict[str, Any] = Field(
        default_factory=dict,
        description="create / update: column values; references take a sys_id",
    )
    scope: str = Field(default="global", description="create: sys_scope sys_id the record lands in")
    update_set: Optional[str] = Field(
        default=None, description="Update set name or sys_id to capture the write into"
    )
    dry_run: bool = Field(default=False, description="create / update: show, write nothing")
    confirm_shipped: Optional[str] = Field(
        default=None,
        description="OOTB record, owner-approved only: its package name. It then skips upgrades",
    )

    _FIELDS_BY_ACTION: ClassVar[Dict[str, frozenset]] = {
        "get": frozenset({"table", "record_id", "query", "columns", "limit"}),
        "create": frozenset({"table", "fields", "scope", "update_set", "dry_run"}),
        "update": frozenset(
            {"table", "record_id", "fields", "update_set", "dry_run", "confirm_shipped"}
        ),
    }

    @model_validator(mode="after")
    def _validate(self) -> "ManageMobileConfigParams":
        self.table = self.table.strip()
        if not self.table.startswith(_PREFIX) or not re.fullmatch(r"[a-z0-9_]+", self.table):
            raise ValueError(f"table must be a {_PREFIX}* table name")
        if self.record_id and not _SYS_ID.match(self.record_id):
            raise ValueError("record_id must be a 32-character sys_id")
        if self.action == "get":
            if not self.record_id and not self.query:
                raise ValueError("get needs record_id or query")
            if self.record_id and self.query:
                raise ValueError("pass record_id or query, not both")
            if not 1 <= self.limit <= _GET_LIMIT_MAX:
                raise ValueError(f"limit must be 1..{_GET_LIMIT_MAX}")
            return self
        if not self.fields:
            raise ValueError(f"{self.action} needs fields")
        if "sys_id" in self.fields or any(k.startswith("sys_") for k in self.fields):
            raise ValueError("system columns (sys_*) are set by the platform, not by fields")
        if self.action == "update" and not self.record_id:
            raise ValueError("update needs record_id")
        return self


def _reference_targets(config, auth_manager, table: str, names: List[str]) -> Dict[str, str]:
    """column -> referenced table, for the reference columns among *names*. Raises."""
    ancestry = table_ancestry(config, auth_manager, table)
    if not ancestry:
        raise ValueError(f"could not read the table hierarchy of {table}")
    rows = _read(
        config,
        auth_manager,
        "sys_dictionary",
        f"nameIN{','.join(ancestry)}^internal_type=reference^elementIN{','.join(names)}",
        "element,reference",
        200,
    )
    return {_raw(r.get("element")): _raw(r.get("reference")) for r in rows if r.get("reference")}


def _check_fields(config, auth_manager, table: str, fields: Dict[str, Any]) -> Optional[str]:
    """None when every field exists and every reference resolves; else why not."""
    columns = table_columns(config, auth_manager, table)
    if columns is None:
        return f"Could not read the columns of {table} (is it a table?); nothing was written."
    unknown = sorted(set(fields) - columns)
    if unknown:
        return f"{table} has no column(s) {unknown}; nothing was written."
    refs = _reference_targets(config, auth_manager, table, sorted(fields))
    for column, target in refs.items():
        value = _raw(fields.get(column))
        if not value:
            continue
        if not _SYS_ID.match(value):
            return f"{column} references {target}: pass a sys_id, not '{value}'."
        if not _read(config, auth_manager, target, f"sys_id={value}", "sys_id", 1):
            return f"{column}: no {target} record {value}; nothing was written."
    return None


def _ownership(row: Dict[str, Any]) -> Optional[str]:
    """None when the record is the customer's to change; else the refusal."""
    package_class = _raw(row.get("sys_package.sys_class_name"))
    if package_class in _CUSTOMER_PACKAGE_CLASSES:
        return None
    name = _raw(row.get("sys_package.name")) or "unknown package"
    if not package_class:
        return "Could not tell who owns this record (no sys_package read); not changing it."
    return (
        f"This record ships with '{name}' ({package_class}). Changing it makes it skip "
        "upgrades. Create a new record that points at it instead."
    )


def _shipped_gate(
    row: Dict[str, Any], confirm_shipped: Optional[str] = None
) -> Tuple[Optional[str], Optional[str]]:
    """(refusal, shipped_note). Both None when the record is the customer's.

    A shipped record is a gate, not a wall: changing one is sometimes the
    standard way (an OOTB flag the platform expects you to set), and the owner
    accepts the skipped upgrade. The approval names the package, so it is given
    knowing which app's upgrades will pass this record by.
    """
    package_class = _raw(row.get("sys_package.sys_class_name"))
    if package_class in _CUSTOMER_PACKAGE_CLASSES:
        return None, None
    if not package_class:
        return "Could not tell who owns this record (no sys_package read); not changing it.", None
    name = _raw(row.get("sys_package.name"))
    if not name:
        # The approval is the package's name; with none read there is nothing
        # the person could knowingly approve.
        return (
            f"This record ships with a {package_class} package whose name could not be "
            "read; not changing it."
        ), None
    note = (
        f"WARNING — this record ships with '{name}' ({package_class}). Changing it "
        f"customizes a delivered record: every later upgrade or patch of '{name}' will "
        "SKIP this record (logged in the upgrade skip list), so fixes ServiceNow ships for "
        "it no longer arrive until someone reviews the skip or reverts it to the base "
        "version. That review is the owner's job on every upgrade."
    )
    if confirm_shipped and confirm_shipped.strip().lower() == name.lower():
        return None, note
    return (
        f"{note} Usually the better route is a new record that points at this one. "
        f"Only if the instance owner has decided to customize this record: retry with "
        f"confirm_shipped='{name}'. Do not supply that on your own — ask the user first, "
        "and show them this warning."
    ), note


def _gate_update_set(config, auth_manager, update_set: Optional[str], scope: str) -> Dict:
    """Align scope + set, then refuse Default or an unreadable set. {'error':...} or extras."""
    aligned = align_session_for_create(config, auth_manager, scope=scope, update_set=update_set)
    if aligned.get("error"):
        return aligned
    current = get_current_update_set(config, auth_manager)
    # The picker read returns {"sys_id": "", "name": ""} when it cannot parse the
    # answer: a dict, so truthy, and not named Default — an unread set scored as a
    # safe one. Both halves must come back before the set can be called not-Default.
    if not current or not current.get("sys_id") or not current.get("name"):
        return {
            "error": {
                "success": False,
                "message": (
                    "Could not read the current update set, so it cannot be shown not to be "
                    "Default; nothing was written. Pick one with manage_session_context."
                ),
            }
        }
    if is_default_update_set(current):
        return {
            "error": {
                "success": False,
                "message": (
                    "The current update set is Default; nothing was written. Create one with "
                    "manage_changeset action=create, or pass update_set=<name|sys_id>."
                ),
            }
        }
    extras = {k: v for k, v in aligned.items() if v}
    extras["update_set_verified"] = {"sys_id": current["sys_id"], "name": current["name"]}
    return extras


def _capture(config, auth_manager, table: str, sys_id: str, expected_set_id: str) -> Dict[str, Any]:
    """Where THIS write was captured: ``{"name", "problem", "stray"}``.

    Proof is an entry stamped no earlier than the record's own write, in the set
    the gate verified. The newest entry alone was not: an entry left by last
    week's edit in another set read as "this write was captured there".

    The entry is found by the record's own ``sys_update_name``. ``<table>_<sys_id>``
    is only the common form: a field label is captured as
    ``sys_documentation_<table>_<element>_<language>``, and looking that up by
    sys_id found nothing and reported a captured write as uncaptured.

    ``stray`` lists the entries of this write that sit in another set, so the
    caller can name the call that moves them.
    """
    try:
        record = _read(
            config, auth_manager, table, f"sys_id={sys_id}", "sys_updated_on,sys_update_name", 1
        )
        entry_name = (_raw(record[0].get("sys_update_name")) if record else "") or (
            f"{table}_{sys_id}"
        )
        rows = _read(
            config,
            auth_manager,
            "sys_update_xml",
            f"name={entry_name}^ORDERBYDESCsys_updated_on",
            "sys_id,update_set,update_set.name,sys_updated_on",
            10,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not read sys_update_xml for %s %s: %s", table, sys_id, e)
        return {"name": None, "problem": f"could not read the update set capture: {e}"}
    written_at = _raw(record[0].get("sys_updated_on")) if record else ""
    if not written_at:
        return {
            "name": None,
            "problem": (
                "could not read the record's sys_updated_on, so no capture is tied to this write"
            ),
        }
    # ServiceNow stamps are "YYYY-MM-DD HH:MM:SS" UTC: string order is time order.
    fresh = [r for r in rows if _raw(r.get("sys_updated_on")) >= written_at]
    if not fresh:
        return {
            "name": None,
            "problem": (
                "no sys_update_xml entry was written by this write "
                f"(looked for name={entry_name})"
            ),
        }
    for row in fresh:
        if expected_set_id and _raw(row.get("update_set")) == expected_set_id:
            return {"name": _raw(row.get("update_set.name")), "problem": None}
    names = sorted({_raw(r.get("update_set.name")) or _raw(r.get("update_set")) for r in fresh})
    return {
        "name": names[0],
        "problem": f"captured in {', '.join(names)}, not in the verified update set",
        "stray": [
            {"entry": _raw(r.get("sys_id")), "set": _raw(r.get("update_set"))}
            for r in fresh
            if _raw(r.get("sys_id")) and _raw(r.get("update_set"))
        ],
    }


def _captured_in(
    config, auth_manager, table: str, sys_id: str, expected_set_id: str
) -> Tuple[Optional[str], Optional[str]]:
    """(update set name, problem) for the capture of THIS write."""
    found = _capture(config, auth_manager, table, sys_id, expected_set_id)
    return found["name"], found["problem"]


def _move_calls(stray: List[Dict[str, str]], expected_set_id: str) -> List[str]:
    """One move_file call per set that holds an entry of this write."""
    by_set: Dict[str, List[str]] = {}
    for item in stray:
        by_set.setdefault(item["set"], []).append(item["entry"])
    return [
        f"manage_changeset(action='move_file', changeset_id='{source}', "
        f"entry_ids={entries}, target_changeset_id='{expected_set_id}')"
        for source, entries in by_set.items()
    ]


def _get(config, auth_manager, params: ManageMobileConfigParams) -> Dict[str, Any]:
    query = f"sys_id={params.record_id}" if params.record_id else str(params.query)
    columns = params.columns or ""
    if columns:
        columns = ",".join(sorted({*columns.split(","), "sys_id", "sys_package.name"}))
    try:
        rows = _read(config, auth_manager, params.table, query, columns, params.limit)
    except Exception as e:
        return {"success": False, "message": f"Could not read {params.table}: {e}"}
    return {"success": True, "table": params.table, "count": len(rows), "records": rows}


def _write_result(config, auth_manager, table, sys_id, body, verb, extras) -> Dict[str, Any]:
    problems = _verify(config, auth_manager, table, sys_id, body)
    expected_set_id = str((extras.get("update_set_verified") or {}).get("sys_id") or "")
    found = _capture(config, auth_manager, table, sys_id, expected_set_id)
    captured, capture_problem = found["name"], found["problem"]
    if capture_problem:
        problems.append(capture_problem)
    # Another session of the same account can switch the current set between
    # this tool's switch and its write; the entry then sits in that set.
    moves = _move_calls(found.get("stray") or [], expected_set_id) if expected_set_id else []
    return {
        **({"next": moves} if moves else {}),
        "success": True,
        "complete": not problems,
        "message": (
            f"{verb} {table} {sys_id}"
            if not problems
            else f"{verb} but NOT confirmed: " + "; ".join(problems)
        ),
        "sys_id": sys_id,
        "table": table,
        "update_set": captured,
        "missing": problems,
        **extras,
    }


def _create(config, auth_manager, params: ManageMobileConfigParams) -> Dict[str, Any]:
    body = {k: _raw(v) for k, v in params.fields.items()}
    try:
        bad = _check_fields(config, auth_manager, params.table, body)
    except Exception as e:
        return {"success": False, "message": f"Could not check the fields: {e}"}
    if bad:
        return {"success": False, "message": bad}
    if params.dry_run:
        return {
            "success": True,
            "dry_run": True,
            "operation": "create",
            "table": params.table,
            "fields": body,
        }
    gate = _gate_update_set(config, auth_manager, params.update_set, params.scope)
    if gate.get("error"):
        return gate["error"]
    try:
        sys_id = _raw(_insert(config, auth_manager, params.table, body).get("sys_id"))
    except Exception as e:
        logger.error("Error creating %s: %s", params.table, e)
        return {"success": False, "message": f"Error creating {params.table}: {e}", **gate}
    if not sys_id:
        return {"success": False, "message": f"{params.table} insert returned no sys_id", **gate}
    return _write_result(config, auth_manager, params.table, sys_id, body, "Created", gate)


def _update(config, auth_manager, params: ManageMobileConfigParams) -> Dict[str, Any]:
    body = {k: _raw(v) for k, v in params.fields.items()}
    try:
        rows = _read(
            config,
            auth_manager,
            params.table,
            f"sys_id={params.record_id}",
            ",".join(sorted({*_META.split(","), *body})),
            1,
        )
        bad = None if rows else f"No {params.table} record {params.record_id}."
        refusal, shipped = _shipped_gate(rows[0], params.confirm_shipped) if rows else (None, None)
        bad = bad or _check_fields(config, auth_manager, params.table, body)
    except Exception as e:
        return {"success": False, "message": f"Could not read the record: {e}"}
    if bad:
        return {"success": False, "message": bad}
    if refusal and not (params.dry_run and shipped):
        # An unreadable owner stays a stop; a shipped one is previewable.
        return {"success": False, "message": refusal}
    row = rows[0]
    changes = {
        k: {"from": _raw(row.get(k)), "to": v} for k, v in body.items() if _raw(row.get(k)) != v
    }
    if not changes:
        return {"success": True, "message": "Nothing to change; every field already matches."}
    if params.dry_run:
        preview: Dict[str, Any] = {
            "success": True,
            "dry_run": True,
            "operation": "update",
            "table": params.table,
            "sys_id": params.record_id,
            "changes": changes,
        }
        if refusal:
            preview["needs_approval"] = refusal
        elif shipped:
            preview["shipped_record"] = shipped
        return preview
    scope = _raw(row.get("sys_scope")) or "global"
    gate = _gate_update_set(config, auth_manager, params.update_set, scope)
    if gate.get("error"):
        return gate["error"]
    assert params.record_id
    try:
        _patch(config, auth_manager, params.table, params.record_id, body)
    except Exception as e:
        logger.error("Error updating %s %s: %s", params.table, params.record_id, e)
        return {"success": False, "message": f"Error updating {params.table}: {e}", **gate}
    if shipped:
        gate = {**gate, "shipped_record": shipped}
    return _write_result(
        config, auth_manager, params.table, params.record_id, body, "Updated", gate
    )


@register_tool(
    name="manage_mobile_config",
    params=ManageMobileConfigParams,
    description=(
        "Now Mobile / Mobile App Builder config (sys_sg_* tables): get, create, update. "
        "OOTB records need confirm_shipped; dry_run first."
    ),
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_mobile_config(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageMobileConfigParams,
) -> Dict[str, Any]:
    if params.action == "get":
        return _get(config, auth_manager, params)
    if params.action == "create":
        return _create(config, auth_manager, params)
    return _update(config, auth_manager, params)
