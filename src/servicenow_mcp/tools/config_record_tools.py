"""manage_config_record — one configuration record in any table no other tool covers.

Configuration lives in tables that extend sys_metadata: every one is captured
by update sets, and there are hundreds of them. A tool per table never caught
up — a ticket page's tab, a widget's option row, a UX setting each arrived as a
debug-window click path because no kind existed yet. This tool takes the table
name and checks everything against the LIVE instance instead of a list written
in advance:

- Only sys_metadata tables. Data (tickets, users, assets) has its own tools and
  manage_data_update.
- A table another tool owns is sent there (that tool knows its dependents, its
  source sync or its gate). Security and platform tables are refused outright.
- Code fields (script types) are refused: code is written through the source
  tools, which detect a coworker's change; a value written here would not.
- Field names, types, references, dropdown choices and mandatory fields come
  from sys_dictionary. The Table API drops an unknown column and stores an
  invalid choice without a word, and it does not enforce mandatory fields.
- A shipped (OOTB) record is never changed or deleted — it would stop upgrading.
- Never into Default; the write is read back, its scope checked, and the update
  set it was captured in is read from sys_update_xml rather than assumed.
- Delete is preview-then-token, refused while any row still references the
  record (found through every reference column the dictionary declares).
"""

import logging
import re
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.encoded_query import safe_value
from servicenow_mcp.utils.query_fields import near_matches, table_ancestry
from servicenow_mcp.utils.registry import register_tool

from .mobile_config_tools import _gate_update_set, _ownership, _write_result
from .portal_action_tools import (
    KINDS,
    _insert,
    _norm,
    _patch,
    _raw,
    _read,
    _recovery,
    _token,
)
from .sn_api import invalidate_query_cache

logger = logging.getLogger(__name__)

# Columns the platform stamps on every record. Not every sys_* name: a table's
# own reference columns can carry the prefix (sys_push_notif_default_reg has
# nothing else), so a prefix rule made such a table unwritable.
_PLATFORM_SET_COLUMNS = frozenset(
    {
        "sys_id",
        "sys_created_on",
        "sys_created_by",
        "sys_updated_on",
        "sys_updated_by",
        "sys_mod_count",
        "sys_class_name",
        "sys_scope",
        "sys_package",
        "sys_update_name",
        "sys_name",
        "sys_policy",
        "sys_domain",
        "sys_domain_path",
        "sys_customer_update",
        "sys_replace_on_upgrade",
        "sys_tags",
    }
)

_SYS_ID = re.compile(r"^[0-9a-f]{32}$")
_TABLE = re.compile(r"^[a-z][a-z0-9_]*$")
_GET_LIMIT_MAX = 50
_META = (
    "sys_id,sys_scope,sys_mod_count,sys_created_on,sys_created_by,sys_update_name,"
    "sys_package.name,sys_package.sys_class_name"
)
# A record made through a local update set gets its first version at creation.
_CREATED_WITH_VERSION_S = 300

# Field types that hold code. Written through the source tools (download, diff,
# update_remote_from_local) or the table's own tool, never as a plain value.
_CODE_TYPES = frozenset(
    {
        "script",
        "script_plain",
        "script_server",
        "script_client",
        "html_script",
        "email_script",
        "css",
    }
)

# Tables another tool owns: it knows their dependents, sync or gate.
_OWNED_BY: Dict[str, str] = {
    "sys_script": "manage_business_rule",
    "sys_script_include": "manage_script_include",
    "sys_ui_policy": "manage_ui_policy",
    "sys_ui_policy_action": "manage_ui_policy",
    "sys_dictionary": "manage_dictionary",
    "sys_dictionary_override": "manage_dictionary",
    "sys_db_object": "manage_dictionary action='create_table'",
    "sys_choice": "manage_choice",
    "sys_ui_section": "manage_form_layout",
    "sys_ui_element": "manage_form_layout",
    "sys_ui_form": "manage_form_layout",
    "sys_ui_form_section": "manage_form_layout",
    "sys_ui_list": "manage_list_layout",
    "sys_ui_list_element": "manage_list_layout",
    "sysevent_email_action": "manage_notification",
    "sys_rest_message": "manage_rest_message",
    "sys_rest_message_fn": "manage_rest_message",
    "sysauto": "manage_scheduled_job",
    "sysauto_script": "manage_scheduled_job",
    "sys_ws_definition": "manage_scripted_rest",
    "sys_ws_operation": "manage_scripted_rest",
    "sys_update_set": "manage_changeset",
    "sys_security_acl": (
        "manage_acl (roles, condition, active, description; a script body goes through "
        "manage_portal_component action='update_code')"
    ),
    "sp_page": "manage_portal_layout",
    "sys_ux_list": "manage_ux_list",
    **{kind.table: f"manage_portal_action kind='{name}'" for name, kind in KINDS.items()},
}
# Tables whose CREATE belongs to another tool; get, update and delete stay here.
_CREATED_WITH: Dict[str, str] = {
    # Measured: inserting an sp_css makes the platform add its sp_css_include.
    "sp_css": "manage_portal_component action='create_stylesheet' (it also makes the CSS include)",
    # A widget's code goes through the source tools; its other columns (roles,
    # category, description) had no writer at all, and a session wrote them from
    # the debug browser with a hand-built REST call instead.
    "sp_widget": "manage_portal_component action='create_widget'",
    "sp_angular_provider": "manage_portal_component action='create_provider'",
}
_OWNED_BY_PREFIX: Tuple[Tuple[str, str], ...] = (
    ("sys_hub_", "manage_flow_designer"),
    ("wf_", "manage_workflow"),
    ("sys_sg_", "manage_mobile_config"),
)
# Who may do what, credentials, the platform itself: never through a generic writer.
_REFUSED_PREFIX = (
    "sys_security_",
    "sys_user",
    "sys_group",
    "sys_auth",
    "oauth_",
    "sys_certificate",
    "discovery_credential",
    "sys_alias",
    "sys_connection",
    "http_connection",
    "jdbc_connection",
    "ldap_",
    "saml",
    "sso_",
    "sys_scope",
    "sys_store_app",
    "sys_plugins",
    "sys_package",
    "sys_update_",
)


# System properties are written here, because setting one is what a property is
# for — but one that governs login, sessions, access or crypto changes who can do
# what, so it needs its name said back (confirm_property), and a password-type
# value is never echoed.
_PROPERTY_TABLE = "sys_properties"
_SENSITIVE_PROPERTY = re.compile(
    r"secur|authent|\bauth\b|basicauth|login|logout|password|passwd|session|sso|saml|oauth|"
    r"mfa|multifactor|ldap|cert|crypt|cors|csrf|ip_access|ip\.range|acl|impersonat|elevat|"
    r"sandbox|whitelist|allowlist|trusted|token|secret|credential",
    re.IGNORECASE,
)
_SECRET_PROPERTY_TYPES = frozenset({"password", "password2"})
# Setting a delivered property's value is the property's purpose, not a
# customization of the platform: the ownership refusal is for everything else.
_PROPERTY_VALUE_COLUMNS = frozenset({"value"})


def _property_gate(name: str, ptype: str, approval: Optional[str]) -> Optional[str]:
    """None when the property may be written now; else what to send back."""
    if not (_SENSITIVE_PROPERTY.search(name) or ptype in _SECRET_PROPERTY_TYPES):
        return None
    if (approval or "").strip() == name:
        return None
    return (
        f"'{name}' governs security or sign-in (name or type '{ptype or '?'}'); changing it "
        f"changes who can do what. Ask the user, then re-send with confirm_property='{name}'. "
        "Nothing was written."
    )


def _unmask_check(result: Dict[str, Any], ptype: str) -> Dict[str, Any]:
    """A password-type value is stored encrypted: its read-back cannot match, so say so."""
    if ptype not in _SECRET_PROPERTY_TYPES:
        return result
    missing = [m for m in result.get("missing", []) if not m.startswith("value is ")]
    result["missing"] = missing
    result["complete"] = not missing
    result["value_check"] = "not compared: a password-type value is stored encrypted"
    if not missing and result.get("success"):
        result["message"] = f"Updated {result.get('table')} {result.get('sys_id')}"
    return result


def _masked(changes: Dict[str, Any], ptype: str) -> Dict[str, Any]:
    if ptype not in _SECRET_PROPERTY_TYPES or "value" not in changes:
        return changes
    return {**changes, "value": {"from": "<hidden>", "to": "<hidden>"}}


class ManageConfigRecordParams(BaseModel):
    """Configuration records (sys_metadata tables)."""

    action: Literal["get", "create", "update", "preview_delete", "delete"] = Field(
        ..., description="get = read; create/update one record; delete only with a preview token"
    )
    table: str = Field(..., description="Config table name, e.g. ticket_tab_configuration")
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
    unique_on: List[str] = Field(
        default_factory=list,
        description="create: refuse if a row already has these fields' values (e.g. parent,type)",
    )
    scope: Optional[str] = Field(
        default=None,
        description="create: app scope the record belongs to — scope name, sys_id or 'global'",
    )
    update_set: Optional[str] = Field(
        default=None, description="Update set name or sys_id to capture the write into"
    )
    dry_run: bool = Field(default=False, description="create / update: show, write nothing")
    preview_token: Optional[str] = Field(
        default=None, description="delete: token from the preview the user approved"
    )
    confirm_count: Optional[int] = Field(
        default=None, description="delete: record count from that preview (1)"
    )
    confirm_property: Optional[str] = Field(
        default=None,
        description="sys_properties: the property's name, approving a security/sign-in property",
    )

    _FIELDS_BY_ACTION: ClassVar[Dict[str, frozenset]] = {
        "get": frozenset({"table", "record_id", "query", "columns", "limit"}),
        "create": frozenset(
            {"table", "fields", "unique_on", "scope", "update_set", "dry_run", "confirm_property"}
        ),
        "update": frozenset(
            {"table", "record_id", "fields", "update_set", "dry_run", "confirm_property"}
        ),
        "preview_delete": frozenset({"table", "record_id"}),
        "delete": frozenset({"table", "record_id", "update_set", "preview_token", "confirm_count"}),
    }

    @model_validator(mode="after")
    def _validate(self) -> "ManageConfigRecordParams":
        self.table = self.table.strip()
        if not _TABLE.match(self.table):
            raise ValueError("table must be a table name (lowercase letters, digits, _)")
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
        if self.action in ("preview_delete", "delete"):
            if not self.record_id:
                raise ValueError(f"{self.action} needs record_id")
            if self.action == "delete" and (not self.preview_token or self.confirm_count is None):
                raise ValueError(
                    "delete needs preview_token and confirm_count from preview_delete — "
                    "show the user the preview first"
                )
            return self
        if not self.fields:
            raise ValueError(f"{self.action} needs fields")
        platform_set = sorted(k for k in self.fields if k in _PLATFORM_SET_COLUMNS)
        if platform_set:
            raise ValueError(
                f"{platform_set} are set by the platform (scope goes in scope), not by fields"
            )
        if self.action == "update" and not self.record_id:
            raise ValueError("update needs record_id")
        if self.action == "create":
            if not (self.scope or "").strip():
                raise ValueError(
                    "create needs scope: the app the record belongs to (e.g. the scope of the "
                    "record it hangs under), or 'global'"
                )
            unknown = sorted(set(self.unique_on) - set(self.fields))
            if unknown:
                raise ValueError(f"unique_on names fields not in fields: {unknown}")
        return self


# ---------------------------------------------------------------------------
# what the table is, read from the instance
# ---------------------------------------------------------------------------


def _owner_of(table: str) -> Optional[str]:
    if table in _OWNED_BY:
        return _OWNED_BY[table]
    for prefix, tool in _OWNED_BY_PREFIX:
        if table.startswith(prefix):
            return tool
    return None


# Exact names: the app records themselves. A prefix would also take the
# navigator's menus and modules (sys_app_application, sys_app_module), which are
# ordinary configuration — a menu create was refused as "platform" that way.
_REFUSED_TABLES = frozenset({"sys_app"})


def _table_refusal(ancestry: List[str]) -> Optional[str]:
    """None when this tool may write the table; else why not."""
    table = ancestry[0]
    owner = _owner_of(table)
    if owner:
        return f"{table} is written with {owner}, not here."
    if "sys_metadata" not in ancestry:
        return (
            f"{table} is not a configuration table (it does not extend sys_metadata), so its "
            "rows are data, not config. Use the table's own tool or manage_data_update."
        )
    for name in ancestry[:-1] if ancestry[-1] == "sys_metadata" else ancestry:
        if name in _REFUSED_TABLES or name.startswith(_REFUSED_PREFIX):
            return f"{table} is a security or platform table; this tool does not write it."
        owner = _owner_of(name)
        if owner:
            return f"{table} is written with {owner}, not here."
    return None


def _dictionary(config, auth_manager, ancestry: List[str]) -> Dict[str, Dict[str, str]]:
    """column -> its dictionary row, the nearest table's definition winning. Raises."""
    rows = _read(
        config,
        auth_manager,
        "sys_dictionary",
        f"nameIN{','.join(ancestry)}^elementISNOTEMPTY",
        "name,element,internal_type,reference,reference_key,mandatory,default_value,choice,"
        "display,read_only",
        2000,
    )
    if not rows:
        raise ValueError(f"no dictionary rows read for {ancestry[0]}")
    depth = {name: i for i, name in enumerate(ancestry)}
    out: Dict[str, Dict[str, str]] = {}
    for row in sorted(rows, key=lambda r: -depth.get(_raw(r.get("name")), len(ancestry))):
        out[_raw(row.get("element"))] = {k: _raw(v) for k, v in row.items()}
    return out


def _describe(config, auth_manager, table: str) -> Dict[str, Any]:
    """{'ancestry', 'columns'} or {'error'}: what the instance says the table is."""
    try:
        ancestry = table_ancestry(config, auth_manager, table)
        if not ancestry:
            return {"error": f"Could not read the table hierarchy of {table}; nothing was done."}
        refusal = _table_refusal(ancestry)
        if refusal:
            return {"error": refusal}
        columns = _dictionary(config, auth_manager, ancestry)
    except Exception as e:
        return {"error": f"Could not read {table} from the dictionary ({e}); nothing was done."}
    if len(columns) <= 1 or not any(c not in _SYSTEM for c in columns):
        return {"error": f"{table} has no columns of its own in the dictionary; is it a table?"}
    return {"ancestry": ancestry, "columns": columns}


_SYSTEM = frozenset(
    {
        "sys_id",
        "sys_class_name",
        "sys_created_by",
        "sys_created_on",
        "sys_updated_by",
        "sys_updated_on",
        "sys_mod_count",
        "sys_name",
        "sys_package",
        "sys_policy",
        "sys_scope",
        "sys_update_name",
    }
)


def _choices(config, auth_manager, ancestry: List[str], column: str) -> List[str]:
    rows = _read(
        config,
        auth_manager,
        "sys_choice",
        f"nameIN{','.join(ancestry)}^element={column}^inactive=false",
        "value",
        500,
    )
    return sorted({_raw(r.get("value")) for r in rows})


def _keyed_reference(
    config, auth_manager, column: str, target: str, key: str, value: str
) -> Optional[str]:
    """None when *value* is the key of a *target* row; else why not.

    A reference whose dictionary row names a ``reference_key`` stores that
    column's value, not a sys_id: sys_number.category holds the table NAME.
    Demanding a sys_id there refused the right value and accepted a wrong one.
    The match is compared here, not trusted to the query: a key column the
    server does not know has its condition dropped and any row comes back.
    """
    rows = _read(config, auth_manager, target, f"{key}={value}", f"sys_id,{key}", 5)
    if any(_raw(r.get(key)) == value for r in rows):
        return None
    if _SYS_ID.match(value):
        by_id = _read(config, auth_manager, target, f"sys_id={value}", f"sys_id,{key}", 1)
        stored = _raw(by_id[0].get(key)) if by_id else ""
        if stored:
            return (
                f"{column} stores {target}.{key}, not a sys_id: pass '{stored}' "
                f"(the {key} of {target} {value})."
            )
    return f"{column}: no {target} record with {key}='{value}'."


def _check_fields(
    config, auth_manager, desc: Dict[str, Any], body: Dict[str, str], creating: bool
) -> Optional[str]:
    """None when every value can be written as given; else why not. Raises on a failed read."""
    columns: Dict[str, Dict[str, str]] = desc["columns"]
    ancestry: List[str] = desc["ancestry"]
    table = ancestry[0]
    unknown = sorted(set(body) - set(columns))
    if unknown:
        hints = {u: near_matches(u, list(columns)) for u in unknown}
        hints = {u: m for u, m in hints.items() if m}
        return f"{table} has no column(s) {unknown}" + (f" (did you mean {hints})" if hints else "")
    # Whatever the source tools download and push is theirs, whatever its type: a
    # widget's template is html_template and its option_schema a plain string, so
    # the code-type check below would let them through and around the sync anchor.
    from .portal_tools import portal_component_editable_fields  # lazy: large module

    source = sorted(set(body) & portal_component_editable_fields().get(table, set()))
    if source:
        return (
            f"{source} are {table} source; change them with the source tools (download, "
            "diff_local_component, update_remote_from_local) or manage_portal_component "
            "action='update_code'. Leave them out to write the other columns here."
        )
    code = sorted(c for c in body if columns[c].get("internal_type") in _CODE_TYPES)
    if code:
        return (
            f"{code} hold code; this tool writes configuration values only. Leave them out, "
            "or change the code with the source tools."
        )
    if creating:
        missing = sorted(
            c
            for c, d in columns.items()
            if d.get("mandatory") == "true"
            and c not in _SYSTEM
            and not d.get("default_value")
            and not body.get(c)
        )
        if missing:
            return f"{table} requires {missing}; the Table API would save the record without them."
    else:
        cleared = sorted(
            c for c, v in body.items() if not v and columns[c].get("mandatory") == "true"
        )
        if cleared:
            return f"{cleared} are mandatory on {table} and cannot be emptied."
    for column, value in body.items():
        d = columns[column]
        if not value:
            continue
        if d.get("internal_type") == "reference" and d.get("reference"):
            target = d["reference"]
            if d.get("reference_key"):
                problem = _keyed_reference(
                    config, auth_manager, column, target, d["reference_key"], value
                )
                if problem:
                    return problem
                continue
            if not _SYS_ID.match(value):
                return f"{column} references {target}: pass a sys_id, not '{value}'."
            if not _read(config, auth_manager, target, f"sys_id={value}", "sys_id", 1):
                return f"{column}: no {target} record {value}."
        if d.get("internal_type") == "table_name":
            # Its dropdown lists tables, not sys_choice rows (measured: choice=1
            # and no sys_choice row on ticket_configuration.table), so a choice
            # read always came back empty and refused every value.
            if not _read(config, auth_manager, "sys_db_object", f"name={value}", "sys_id", 1):
                return f"{column}: no table named '{value}'."
            continue
        # 1 = dropdown with -- None --, 3 = dropdown without: only listed values render.
        if d.get("choice") in ("1", "3"):
            offered = _choices(config, auth_manager, ancestry, column)
            if not offered:
                return f"Could not read the {column} choices of {table}, so '{value}' is unchecked."
            if value not in offered:
                return f"{column}='{value}' is not a choice on {table}; one of {offered}."
    return None


def _stamp_seconds(stamp: str) -> Optional[float]:
    from datetime import datetime

    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def _not_ours(config, auth_manager, table: str, row: Dict[str, Any]) -> Optional[str]:
    """None when the record is the customer's to change; else the refusal. Raises.

    The package alone is not enough: a record created inside a store app's scope
    (a tab added to Universal Request) carries that app's package exactly like the
    rows the app shipped with (measured). What tells them apart is how the record
    came to exist — the customer's was created through a local update set, so its
    FIRST version is a sys_update_set capture stamped when the record was created.
    A shipped row has no such version; a shipped row edited later has one, but
    years after the record's own creation.
    """
    refusal = _ownership(row)
    if refusal is None:
        return None
    if _raw(row.get("sys_package.sys_class_name")) not in ("sys_store_app", "sys_plugins"):
        return refusal
    created = _stamp_seconds(_raw(row.get("sys_created_on")))
    name = _raw(row.get("sys_update_name")) or f"{table}_{_raw(row.get('sys_id'))}"
    first = _read(
        config,
        auth_manager,
        "sys_update_version",
        f"name={safe_value(name)}^ORDERBYsys_recorded_at",
        "source_table,sys_created_on",
        1,
    )
    if first and created is not None:
        version_at = _stamp_seconds(_raw(first[0].get("sys_created_on")))
        if (
            _raw(first[0].get("source_table")) == "sys_update_set"
            and version_at is not None
            and abs(version_at - created) <= _CREATED_WITH_VERSION_S
        ):
            return None
    if not first:
        return refusal + " (no version history: an untouched delivered record has none)"
    if _raw(first[0].get("source_table")) != "sys_update_set":
        # First written by an install or upgrade: that IS a delivery record.
        return refusal + " (its first version came from an install, not a local update set)"
    # Versions, none at creation: delivered-then-edited, or made on another instance
    # and moved in. Nothing read says which, so neither is asserted.
    package = _raw(row.get("sys_package.name")) or "unknown package"
    return (
        f"This record sits in '{package}' and was created "
        f"{_raw(row.get('sys_created_on')) or '(unknown date)'} by "
        f"{_raw(row.get('sys_created_by')) or '(unknown user)'}, but no local update set "
        "recorded that creation — a delivered record edited later, or one moved here "
        "from another instance; which was not read. Ask the user whether they made it."
    )


def _display_column(desc: Dict[str, Any]) -> str:
    """The column a person recognises the record by, for the delete preview.

    Many config tables mark no display column (ticket_tab_configuration does
    not), which left the preview with a blank name. Then a usual name column,
    then the first mandatory text column.
    """
    columns: Dict[str, Dict[str, str]] = desc["columns"]
    for column, d in columns.items():
        if d.get("display") == "true":
            return column
    for column in ("name", "title", "label"):
        if column in columns:
            return column
    for column, d in sorted(columns.items()):
        if (
            column not in _SYSTEM
            and d.get("mandatory") == "true"
            and d.get("internal_type") in ("string", "translated_text")
        ):
            return column
    return ""


def _resolve_scope(config, auth_manager, scope: str) -> Tuple[str, str]:
    """(scope sys_id, scope name) for a name, sys_id or 'global'. Raises ValueError."""
    scope = scope.strip()
    if scope.lower() == "global":
        return "global", "global"
    query = f"sys_id={scope}" if _SYS_ID.match(scope) else f"scope={safe_value(scope)}"
    rows = _read(config, auth_manager, "sys_scope", query, "sys_id,scope", 2)
    if len(rows) != 1:
        raise ValueError(
            f"No application scope '{scope}'."
            if not rows
            else f"{len(rows)} scopes match '{scope}'; pass the sys_id."
        )
    return _raw(rows[0].get("sys_id")), _raw(rows[0].get("scope"))


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _get(config, auth_manager, params: ManageConfigRecordParams) -> Dict[str, Any]:
    query = f"sys_id={params.record_id}" if params.record_id else str(params.query)
    columns = params.columns or ""
    if columns:
        columns = ",".join(sorted({*columns.split(","), "sys_id", "sys_scope"}))
    try:
        rows = _read(config, auth_manager, params.table, query, columns, params.limit)
    except Exception as e:
        return _fail(f"Could not read {params.table}: {e}")
    return {"success": True, "table": params.table, "count": len(rows), "records": rows}


def _duplicates(config, auth_manager, table: str, body: Dict[str, str], keys: List[str]):
    """sys_ids of rows already holding body's values for *keys*. Raises."""
    for k in keys:
        if "^" in body[k] or "\n" in body[k]:
            raise ValueError(f"unique_on cannot match on {k}: its value holds '^' or a newline")
    query = "^".join(f"{k}={safe_value(body[k])}" if body[k] else f"{k}ISEMPTY" for k in keys)
    return [_raw(r.get("sys_id")) for r in _read(config, auth_manager, table, query, "sys_id", 5)]


def _create(config, auth_manager, params: ManageConfigRecordParams) -> Dict[str, Any]:
    table = params.table
    if table in _CREATED_WITH:
        return _fail(f"A new {table} is created with {_CREATED_WITH[table]}, not here.")
    desc = _describe(config, auth_manager, table)
    if desc.get("error"):
        return _fail(desc["error"])
    body = {k: _raw(v) for k, v in params.fields.items()}
    try:
        bad = _check_fields(config, auth_manager, desc, body, creating=True)
        scope_id, scope_name = _resolve_scope(config, auth_manager, str(params.scope))
        dupes = (
            _duplicates(config, auth_manager, table, body, params.unique_on)
            if params.unique_on
            else []
        )
    except Exception as e:
        return _fail(f"Nothing was created: {e}")
    if bad:
        return _fail(f"Nothing was created: {bad}")
    if table == _PROPERTY_TABLE:
        held = _property_gate(
            str(body.get("name") or ""), str(body.get("type") or ""), params.confirm_property
        )
        if held:
            return _fail(held, error="PROPERTY_APPROVAL_REQUIRED")
    if dupes:
        return _fail(
            f"Nothing was created: {table} already has a row with the same "
            f"{params.unique_on}: {dupes}. Update that one instead.",
            existing=dupes,
        )
    if params.dry_run:
        return {
            "success": True,
            "dry_run": True,
            "operation": "create",
            "table": table,
            "scope": scope_name,
            "fields": (
                {**body, "value": "<hidden>"}
                if table == _PROPERTY_TABLE
                and str(body.get("type") or "") in _SECRET_PROPERTY_TYPES
                and "value" in body
                else body
            ),
        }
    gate = _gate_update_set(config, auth_manager, params.update_set, scope_id)
    if gate.get("error"):
        return gate["error"]
    try:
        sys_id = _raw(_insert(config, auth_manager, table, body).get("sys_id"))
    except Exception as e:
        logger.error("Error creating %s: %s", table, e)
        return _fail(f"Error creating {table}: {e}", **gate)
    if not sys_id:
        return _fail(f"{table} insert returned no sys_id", **gate)
    result = _write_result(config, auth_manager, table, sys_id, body, "Created", gate)
    _check_landed_scope(config, auth_manager, table, sys_id, scope_id, scope_name, result)
    return result


def _check_landed_scope(config, auth_manager, table, sys_id, scope_id, scope_name, result) -> None:
    """The platform takes the scope from the session, not the body: read it back."""
    try:
        rows = _read(config, auth_manager, table, f"sys_id={sys_id}", "sys_scope", 1)
        landed = _raw(rows[0].get("sys_scope")) if rows else ""
    except Exception as e:  # noqa: BLE001
        landed, problem = "", f"could not read the record's scope back ({e})"
    else:
        problem = "" if landed == scope_id else f"landed in scope {landed or '?'}, not {scope_name}"
    if problem:
        result["complete"] = False
        result["missing"] = [*result.get("missing", []), problem]
        result["message"] = f"Created but NOT confirmed: {problem}"


def _update(config, auth_manager, params: ManageConfigRecordParams) -> Dict[str, Any]:
    table = params.table
    assert params.record_id
    desc = _describe(config, auth_manager, table)
    if desc.get("error"):
        return _fail(desc["error"])
    body = {k: _raw(v) for k, v in params.fields.items()}
    is_property = table == _PROPERTY_TABLE
    extra = {"name", "type"} if is_property else set()
    try:
        rows = _read(
            config,
            auth_manager,
            table,
            f"sys_id={params.record_id}",
            ",".join(sorted({*_META.split(","), *body, *extra})),
            1,
        )
        if not rows:
            return _fail(f"No {table} record {params.record_id}.")
        value_only = is_property and set(body) <= _PROPERTY_VALUE_COLUMNS
        bad = (
            None if value_only else _not_ours(config, auth_manager, table, rows[0])
        ) or _check_fields(config, auth_manager, desc, body, creating=False)
    except Exception as e:
        return _fail(f"Nothing was changed: {e}")
    if bad:
        return _fail(f"Nothing was changed: {bad}")
    row = rows[0]
    ptype = str(_raw(row.get("type")) or "") if is_property else ""
    if is_property:
        held = _property_gate(str(_raw(row.get("name")) or ""), ptype, params.confirm_property)
        if held:
            return _fail(held, error="PROPERTY_APPROVAL_REQUIRED")
    changes = {
        k: {"from": _raw(row.get(k)), "to": v}
        for k, v in body.items()
        if _norm(row.get(k)) != _norm(v)
    }
    if not changes:
        return {"success": True, "message": "Nothing to change; every field already matches."}
    if params.dry_run:
        return {
            "success": True,
            "dry_run": True,
            "operation": "update",
            "table": table,
            "sys_id": params.record_id,
            "changes": _masked(changes, ptype),
        }
    gate = _gate_update_set(
        config, auth_manager, params.update_set, _raw(row.get("sys_scope")) or "global"
    )
    if gate.get("error"):
        return gate["error"]
    try:
        _patch(config, auth_manager, table, params.record_id, body)
    except Exception as e:
        logger.error("Error updating %s %s: %s", table, params.record_id, e)
        return _fail(f"Error updating {table}: {e}", **gate)
    return _unmask_check(
        _write_result(config, auth_manager, table, params.record_id, body, "Updated", gate), ptype
    )


# More reference columns than this pointing at one table is not a config table
# this tool should be deleting from blind; refuse rather than check a sample.
_REFERRER_COLUMN_CAP = 40
_REFERRER_ROW_CAP = 20


def _referrers(config, auth_manager, ancestry: List[str], sys_id: str) -> List[Dict[str, str]]:
    """Every row that still points at the record. Raises when any source is unread."""
    # sys_metadata itself is left out: a reference typed to it is a generic link
    # (e.g. an update's target), not something this record is a part of.
    own = [t for t in ancestry if t != "sys_metadata"]
    cols = _read(
        config,
        auth_manager,
        "sys_dictionary",
        f"internal_type=reference^referenceIN{','.join(own)}",
        "name,element",
        _REFERRER_COLUMN_CAP + 1,
    )
    if len(cols) > _REFERRER_COLUMN_CAP:
        raise ValueError(
            f"more than {_REFERRER_COLUMN_CAP} columns reference {ancestry[0]}; too many to "
            "check, so the delete is not offered"
        )
    found: List[Dict[str, str]] = []
    for c in cols:
        table, column = _raw(c.get("name")), _raw(c.get("element"))
        if not table or not column:
            continue
        for r in _read(
            config, auth_manager, table, f"{column}={sys_id}", "sys_id", _REFERRER_ROW_CAP
        ):
            found.append({"table": table, "record_id": _raw(r.get("sys_id")), "via": column})
    for r in _read(
        config,
        auth_manager,
        "sys_translated_text",
        f"documentkey={sys_id}",
        "sys_id,fieldname,language",
        _REFERRER_ROW_CAP,
    ):
        found.append(
            {
                "table": "sys_translated_text",
                "record_id": _raw(r.get("sys_id")),
                "via": f"translation of {_raw(r.get('fieldname'))} ({_raw(r.get('language'))})",
            }
        )
    return [f for f in found if f["record_id"] != sys_id]


def _delete_plan(config, auth_manager, params: ManageConfigRecordParams) -> Dict[str, Any]:
    table, rid = params.table, str(params.record_id)
    desc = _describe(config, auth_manager, table)
    if desc.get("error"):
        return _fail(desc["error"])
    label = _display_column(desc)
    try:
        rows = _read(
            config,
            auth_manager,
            table,
            f"sys_id={rid}",
            ",".join(sorted({*_META.split(","), "sys_updated_on", "sys_updated_by", label} - {""})),
            1,
        )
        if not rows:
            return _fail(f"No {table} record {rid}; nothing was deleted.")
        refusal = _not_ours(config, auth_manager, table, rows[0])
        if refusal:
            return _fail(f"Nothing was deleted: {refusal}")
        referrers = _referrers(config, auth_manager, desc["ancestry"], rid)
    except Exception as e:
        return _fail(f"Could not check the record before delete: {e}")
    row = rows[0]
    item = {
        "table": table,
        "record_id": rid,
        "name": _raw(row.get(label)) if label else "",
        "last_updated": f"{_raw(row.get('sys_updated_on'))} by {_raw(row.get('sys_updated_by'))}",
    }
    return {
        "success": True,
        "item": item,
        "scope": _raw(row.get("sys_scope")) or "global",
        # Read before the delete: afterwards the row that names its entry is gone.
        "update_name": _raw(row.get("sys_update_name")) or f"{table}_{rid}",
        "referrers": referrers,
        "token": _token(
            config.instance_url, "delete", [[rid, table, _raw(row.get("sys_mod_count"))]]
        ),
    }


def _delete_captured(config, auth_manager, update_name: str, expected_set_id: str):
    """(set name, problem) for the DELETE entry this delete wrote."""
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_update_xml",
            f"name={update_name}^action=DELETE^ORDERBYDESCsys_updated_on",
            "update_set,update_set.name",
            5,
        )
    except Exception as e:  # noqa: BLE001
        return None, f"could not read the update set capture: {e}"
    for row in rows:
        if _raw(row.get("update_set")) == expected_set_id:
            return _raw(row.get("update_set.name")), None
    if not rows:
        return None, "no DELETE entry was written to an update set"
    return None, "the DELETE entry is not in the verified update set"


def _delete(config, auth_manager, params: ManageConfigRecordParams) -> Dict[str, Any]:
    p = _delete_plan(config, auth_manager, params)
    if not p.get("success"):
        return p
    item, table, rid = p["item"], params.table, str(params.record_id)
    if p["referrers"]:
        return _fail(
            f"{len(p['referrers'])} row(s) still point at this record; nothing was deleted. "
            "Remove or repoint them first.",
            plan=[item],
            dependents=p["referrers"],
        )
    if params.action == "preview_delete":
        return {
            "success": True,
            "preview": True,
            "operation": "delete",
            "count": 1,
            "plan": [item],
            "preview_token": p["token"],
            "next": (
                "Nothing was deleted. Show the user the record above. Only on their explicit "
                f"go-ahead: manage_config_record(action='delete', table='{table}', "
                f"record_id='{rid}', preview_token='{p['token']}', confirm_count=1, "
                "confirm='approve')."
            ),
        }
    if p["token"] != params.preview_token or params.confirm_count != 1:
        return _fail(
            "This is not the record that was previewed (it changed since, or the request "
            "differs). Nothing was deleted. Preview again and show the user.",
            error="PREVIEW_STALE",
        )
    gate = _gate_update_set(config, auth_manager, params.update_set, p["scope"])
    if gate.get("error"):
        return gate["error"]
    url = f"{config.instance_url}/api/now/table/{table}/{rid}"
    try:
        response = auth_manager.make_request(
            "DELETE", url, headers=auth_manager.get_headers(), timeout=30
        )
        response.raise_for_status()
    except Exception as e:
        logger.error("Error deleting %s %s: %s", table, rid, e)
        return _fail(f"Error deleting {table} {rid}: {e}", **gate)
    invalidate_query_cache(table=table)
    problems: List[str] = []
    try:
        if _read(config, auth_manager, table, f"sys_id={rid}", "sys_id", 1):
            problems.append("still exists after delete")
    except Exception as e:  # noqa: BLE001
        problems.append(f"could not read back ({e})")
    expected = str((gate.get("update_set_verified") or {}).get("sys_id") or "")
    captured, capture_problem = _delete_captured(config, auth_manager, p["update_name"], expected)
    if capture_problem:
        problems.append(capture_problem)
    return {
        "success": True,
        "complete": not problems,
        "message": (
            f"Deleted {table} {rid}"
            if not problems
            else "Deleted but NOT confirmed: " + "; ".join(problems)
        ),
        "deleted": {**item, **_recovery(config, auth_manager, rid)},
        "update_set": captured,
        "missing": problems,
        **gate,
    }


@register_tool(
    name="manage_config_record",
    params=ManageConfigRecordParams,
    description=(
        "Any config record (sys_metadata table) no other tool covers: get, create, update, "
        "delete. Checked against the live dictionary; OOTB read-only."
    ),
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_config_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageConfigRecordParams,
) -> Dict[str, Any]:
    if params.action == "get":
        return _get(config, auth_manager, params)
    if params.action == "create":
        return _create(config, auth_manager, params)
    if params.action == "update":
        return _update(config, auth_manager, params)
    return _delete(config, auth_manager, params)
