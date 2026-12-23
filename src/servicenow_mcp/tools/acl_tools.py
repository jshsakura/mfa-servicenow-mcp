"""manage_acl — table and field access controls (sys_security_acl) without a script.

An ACL is a ``sys_security_acl`` row named ``<table>``, ``<table>.*`` or
``<table>.<field>``, for one operation (read/write/create/delete), plus one
``sys_security_acl_role`` row per required role. Measured on a live instance:
the operation and type references hold their own names as sys_ids
(``operation=read``, ``type=record``).

Writes need the ``security_admin`` role ELEVATED in the session when
``glide.security.strict_elevate_privilege`` is on (measured: an unelevated
session gets 403 "ACL Exception Update Failed due to security constraints" even
for a no-op update). This tool does not elevate. It reads the property in the
preview and turns the 403 into ``ELEVATION_REQUIRED`` instead of a bare failure.

Out of scope on purpose: script ACLs (``advanced=true``) — a script is code and
is written by a person. Condition ACLs are in scope; every field the condition
names is checked against the table first, because the platform DROPS a
condition on an unknown column, and an ACL whose condition was dropped grants
access to every row.
"""

import logging
import re
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.encoded_query import safe_value
from servicenow_mcp.utils.query_fields import table_columns, unknown_query_fields
from servicenow_mcp.utils.registry import register_tool

from .sn_api import invalidate_query_cache, sn_query_page

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_SYS_ID = re.compile(r"^[0-9a-f]{32}$")
_OPERATIONS = ("read", "write", "create", "delete")
_ACL_FIELDS = (
    "sys_id,name,operation,type,decision_type,advanced,admin_overrides,active,condition,"
    "description,sys_scope"
)
_UPDATABLE = ("active", "condition", "admin_overrides", "description", "decision_type")
_STRICT_PROPERTY = "glide.security.strict_elevate_privilege"


class ManageAclParams(BaseModel):
    """Access controls (sys_security_acl) and their roles."""

    action: Literal["list", "create", "update", "delete"] = Field(...)
    table: Optional[str] = Field(default=None, description="list/create: the table")
    field: Optional[str] = Field(
        default=None, description="create: '*' for all fields, a column name, or omit for rows"
    )
    operation: Optional[Literal["read", "write", "create", "delete"]] = Field(
        default=None, description="create: the operation"
    )
    roles: Optional[List[str]] = Field(
        default=None, description="create/update: role names required; update replaces the set"
    )
    condition: Optional[str] = Field(
        default=None, description="Encoded query rows must match; every field is checked"
    )
    decision_type: Optional[Literal["allow", "deny"]] = Field(default=None)
    admin_overrides: Optional[bool] = Field(default=None)
    active: Optional[bool] = Field(default=None)
    description: Optional[str] = Field(default=None)
    acl_id: Optional[str] = Field(default=None, description="update/delete: the ACL sys_id")
    confirm_acl: Optional[str] = Field(
        default=None,
        description="create/update/delete: '<name>:<operation>' after reading the preview",
    )
    dry_run: bool = Field(default=False)

    _FIELDS_BY_ACTION: ClassVar[Dict[str, frozenset]] = {
        "list": frozenset({"table"}),
        "create": frozenset(
            {
                "table",
                "field",
                "operation",
                "roles",
                "condition",
                "decision_type",
                "admin_overrides",
                "active",
                "description",
                "confirm_acl",
                "dry_run",
            }
        ),
        "update": frozenset(
            {
                "acl_id",
                "roles",
                "condition",
                "decision_type",
                "admin_overrides",
                "active",
                "description",
                "confirm_acl",
                "dry_run",
            }
        ),
        "delete": frozenset({"acl_id", "confirm_acl", "dry_run"}),
    }

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManageAclParams":
        a = self.action
        if a in ("list", "create"):
            if not self.table or not _NAME.match(self.table):
                raise ValueError(f"table is required for action='{a}' (a table name)")
        if a == "create":
            if not self.operation:
                raise ValueError("create needs operation: read, write, create or delete")
            if self.field is not None and self.field != "*" and not _NAME.match(self.field):
                raise ValueError("field is '*' or a column name")
            if not self.roles and not self.condition:
                raise ValueError(
                    "create needs roles or a condition: an ACL with neither lets every "
                    "signed-in user through"
                )
        if a in ("update", "delete"):
            if not self.acl_id or not _SYS_ID.match(self.acl_id):
                raise ValueError(f"acl_id (a sys_id) is required for action='{a}'")
        if (
            a == "update"
            and self.roles is None
            and all(getattr(self, f) is None for f in _UPDATABLE)
        ):
            raise ValueError(f"update needs roles or one of {', '.join(_UPDATABLE)}")
        for r in self.roles or []:
            if not r or not re.match(r"^[A-Za-z0-9_.\-]+$", r):
                raise ValueError(f"{r!r} is not a role name")
        return self


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _s(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("value")
    return "" if value is None else str(value)


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _read(config, auth_manager, table: str, query: str, fields: str, limit: int = 200):
    rows, _ = sn_query_page(
        config,
        auth_manager,
        table=table,
        query=query,
        fields=fields,
        limit=limit,
        offset=0,
        display_value=False,
        no_count=True,
        fail_silently=False,
    )
    return rows


def _request(config, auth_manager, method: str, path: str, data=None) -> Dict[str, Any]:
    resp = auth_manager.make_request(
        method,
        f"{config.api_url}/table/{path}",
        json=data,
        headers=auth_manager.get_headers(),
        timeout=config.timeout,
    )
    if resp.status_code == 403 and "ACL Exception" in (resp.text or ""):
        raise _NeedsElevation(resp.text[:200])
    resp.raise_for_status()
    invalidate_query_cache(table=path.split("/")[0])
    if method == "DELETE":
        return {}
    return (resp.json() or {}).get("result") or {}


class _NeedsElevation(RuntimeError):
    pass


def _strict(config, auth_manager) -> Optional[bool]:
    """Whether the instance demands an elevated security_admin. None = unread."""
    try:
        rows = _read(config, auth_manager, "sys_properties", f"name={_STRICT_PROPERTY}", "value", 1)
    except Exception:  # noqa: BLE001 - reported as unknown
        return None
    if not rows:
        return False
    return _s(rows[0].get("value")).lower() == "true"


def _elevation_refusal(detail: str, wrote: List[str]) -> Dict[str, Any]:
    return _fail(
        "The instance refused the ACL write: changing access controls here needs the "
        "security_admin role elevated in the session that writes ("
        f"{_STRICT_PROPERTY}). This tool writes with the server's API session; a debug "
        "window is a separate session, so elevating there does not reach this write. "
        + (
            f"Already written before the refusal: {', '.join(wrote)}. "
            if wrote
            else "Nothing was written. "
        )
        + "Tell the user; this tool does not elevate roles. In a debug window where the "
        "user has elevated, the same change can be made on the ACL form.",
        error="ELEVATION_REQUIRED",
        detail=detail,
    )


def _roles(config, auth_manager, names: List[str]) -> Tuple[Dict[str, str], Optional[str]]:
    """name → sys_id for every role, or a refusal naming the missing ones."""
    if not names:
        return {}, None
    rows = _read(
        config,
        auth_manager,
        "sys_user_role",
        "nameIN" + ",".join(names),
        "sys_id,name",
        len(names) + 5,
    )
    found = {_s(r.get("name")): _s(r.get("sys_id")) for r in rows}
    missing = [n for n in names if n not in found]
    if missing:
        return {}, f"No role named {', '.join(missing)}."
    return found, None


def _acl_roles(config, auth_manager, acl_ids: List[str]) -> Dict[str, List[Dict[str, str]]]:
    if not acl_ids:
        return {}
    rows = _read(
        config,
        auth_manager,
        "sys_security_acl_role",
        "sys_security_aclIN" + ",".join(acl_ids),
        "sys_id,sys_security_acl,sys_user_role,sys_user_role.name",
        1000,
    )
    out: Dict[str, List[Dict[str, str]]] = {}
    for r in rows:
        out.setdefault(_s(r.get("sys_security_acl")), []).append(
            {
                "link": _s(r.get("sys_id")),
                "role_id": _s(r.get("sys_user_role")),
                "role": _s(r.get("sys_user_role.name")),
            }
        )
    return out


def _shape(row: Dict[str, Any], roles: List[Dict[str, str]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {f: _s(row.get(f)) for f in _ACL_FIELDS.split(",")}
    out["roles"] = sorted(r["role"] for r in roles)
    return {k: v for k, v in out.items() if v not in ("", None)}


def _check_condition(config, auth_manager, table: str, condition: str) -> Optional[str]:
    bad = unknown_query_fields(config, auth_manager, table, condition)
    if bad is None:
        return f"Could not read the columns of {table} to check the condition; nothing written."
    if bad:
        return (
            f"{table} has no column {', '.join(bad)}. The platform would DROP that condition "
            "and the ACL would match every row. Nothing written."
        )
    return None


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def _list(config, auth_manager, p: ManageAclParams) -> Dict[str, Any]:
    t = p.table or ""
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_security_acl",
            f"name={t}^ORnameSTARTSWITH{t}.",
            _ACL_FIELDS,
            500,
        )
        roles = _acl_roles(config, auth_manager, [_s(r.get("sys_id")) for r in rows])
    except Exception as e:
        return _fail(f"Could not read the ACLs of {t}: {e}")
    acls = [_shape(r, roles.get(_s(r.get("sys_id")), [])) for r in rows]
    acls.sort(key=lambda a: (a.get("name", ""), a.get("operation", "")))
    out: Dict[str, Any] = {"success": True, "table": t, "count": len(acls), "acls": acls}
    if len(rows) >= 500:
        out["complete"] = False
        out["note"] = "500 ACLs read; there may be more."
    return out


def _create(config, auth_manager, p: ManageAclParams) -> Dict[str, Any]:
    table = p.table or ""
    try:
        tables = _read(config, auth_manager, "sys_db_object", f"name={table}", "sys_id", 1)
    except Exception as e:
        return _fail(f"Could not read sys_db_object for {table}: {e}. Nothing written.")
    if not tables:
        return _fail(f"Table {table} does not exist. Nothing written.")
    if p.field and p.field != "*":
        cols = table_columns(config, auth_manager, table)
        if cols is None:
            return _fail(f"Could not read the columns of {table}. Nothing written.")
        if p.field not in cols:
            return _fail(f"{table} has no column {p.field}. Nothing written.")
    if p.condition:
        refusal = _check_condition(config, auth_manager, table, p.condition)
        if refusal:
            return _fail(refusal)
    try:
        role_ids, refusal = _roles(config, auth_manager, list(p.roles or []))
    except Exception as e:
        return _fail(f"Could not read sys_user_role: {e}. Nothing written.")
    if refusal:
        return _fail(refusal + " Nothing written.")

    name = table if p.field is None else f"{table}.{p.field}"
    decision = p.decision_type or "allow"
    try:
        same = _read(
            config,
            auth_manager,
            "sys_security_acl",
            f"name={safe_value(name).value}^operation={p.operation}^decision_type={decision}"
            "^type=record",
            _ACL_FIELDS,
            20,
        )
    except Exception as e:
        return _fail(f"Could not read existing ACLs: {e}. Nothing written.")
    if same:
        roles = _acl_roles(config, auth_manager, [_s(r.get("sys_id")) for r in same])
        return _fail(
            f"An {decision} ACL for {name} / {p.operation} already exists; change it with "
            "action='update' and its acl_id. Nothing written.",
            existing=[_shape(r, roles.get(_s(r.get("sys_id")), [])) for r in same],
        )

    data: Dict[str, Any] = {
        "name": name,
        "operation": p.operation,
        "type": "record",
        "decision_type": decision,
        "advanced": "false",
        "admin_overrides": "false" if p.admin_overrides is False else "true",
        "active": "false" if p.active is False else "true",
    }
    if p.condition:
        data["condition"] = p.condition
    if p.description is not None:
        data["description"] = p.description
    approval = f"{name}:{p.operation}"
    if p.dry_run or p.confirm_acl != approval:
        strict = _strict(config, auth_manager)
        preview = {
            "would_create": {"sys_security_acl": data, "roles": sorted(role_ids)},
            "elevation": (
                "required: security_admin must be elevated in this session"
                if strict
                else "not required" if strict is False else f"unknown ({_STRICT_PROPERTY} unread)"
            ),
            "note": "Captured in your current update set. "
            + (
                "With no role the condition alone decides who passes."
                if not role_ids
                else "A user needs one of these roles"
                + (" and a row matching the condition." if p.condition else ".")
            ),
        }
        if p.dry_run:
            return {"success": True, "dry_run": True, **preview}
        wrong = f" ({p.confirm_acl!r} does not name it)" if p.confirm_acl else ""
        return {
            "success": False,
            "approval_required": True,
            "message": f"Nothing written{wrong}. Review the preview, then re-send the same call "
            f"with confirm_acl={approval!r}.",
            **preview,
        }

    wrote: List[str] = []
    try:
        row = _request(config, auth_manager, "POST", "sys_security_acl", data)
        acl_id = _s(row.get("sys_id"))
        wrote.append(f"ACL {acl_id}")
        for role, role_id in role_ids.items():
            _request(
                config,
                auth_manager,
                "POST",
                "sys_security_acl_role",
                {"sys_security_acl": acl_id, "sys_user_role": role_id},
            )
            wrote.append(f"role {role}")
    except _NeedsElevation as e:
        return _elevation_refusal(str(e), wrote)
    except Exception as e:
        return _fail(f"Write failed after: {', '.join(wrote) or 'nothing'}. Error: {e}")
    return _verify(config, auth_manager, acl_id, data, set(role_ids))


def _verify(config, auth_manager, acl_id: str, data: Dict[str, Any], roles: set) -> Dict[str, Any]:
    try:
        back = _read(config, auth_manager, "sys_security_acl", f"sys_id={acl_id}", _ACL_FIELDS, 1)
        links = _acl_roles(config, auth_manager, [acl_id]).get(acl_id, [])
    except Exception as e:
        return _fail(f"Written, but the re-read failed ({e}); UNVERIFIED.", sys_id=acl_id)
    if not back:
        return _fail("The ACL was not returned on re-read; UNVERIFIED.", sys_id=acl_id)
    bad = {k: {"sent": v, "stored": _s(back[0].get(k))} for k, v in data.items()}
    bad = {k: v for k, v in bad.items() if v["sent"] != v["stored"]}
    have = {link["role"] for link in links}
    out: Dict[str, Any] = {
        "success": not bad and have == roles,
        "sys_id": acl_id,
        "acl": _shape(back[0], links),
    }
    if bad:
        out["not_applied"] = bad
    if have != roles:
        out["roles_mismatch"] = {"wanted": sorted(roles), "stored": sorted(have)}
    return out


def _load(config, auth_manager, acl_id: str) -> Tuple[Optional[Dict], List, Optional[Dict]]:
    try:
        rows = _read(config, auth_manager, "sys_security_acl", f"sys_id={acl_id}", _ACL_FIELDS, 1)
        links = _acl_roles(config, auth_manager, [acl_id]).get(acl_id, [])
    except Exception as e:
        return None, [], _fail(f"Could not read ACL {acl_id}: {e}. Nothing written.")
    if not rows:
        return None, [], _fail(f"No ACL {acl_id}. Nothing written.")
    return rows[0], links, None


def _update(config, auth_manager, p: ManageAclParams) -> Dict[str, Any]:
    row, links, refusal = _load(config, auth_manager, p.acl_id or "")
    if refusal:
        return refusal
    assert row is not None
    name, op = _s(row.get("name")), _s(row.get("operation"))
    if _s(row.get("advanced")) == "true" and p.condition is not None:
        return _fail(f"{name} is a script ACL; it is changed by hand. Nothing written.")
    data: Dict[str, Any] = {}
    for f in _UPDATABLE:
        v = getattr(p, f)
        if v is not None:
            data[f] = ("true" if v else "false") if isinstance(v, bool) else v
    if p.condition:
        refusal_text = _check_condition(config, auth_manager, name.split(".")[0], p.condition)
        if refusal_text:
            return _fail(refusal_text)
    have = {link["role"]: link for link in links}
    add: Dict[str, str] = {}
    drop: List[Dict[str, str]] = []
    if p.roles is not None:
        try:
            wanted, refusal_text = _roles(config, auth_manager, list(p.roles))
        except Exception as e:
            return _fail(f"Could not read sys_user_role: {e}. Nothing written.")
        if refusal_text:
            return _fail(refusal_text + " Nothing written.")
        if not wanted and not (p.condition or _s(row.get("condition"))):
            return _fail(
                "Removing every role from an ACL with no condition lets every signed-in user "
                "through. Nothing written."
            )
        add = {r: i for r, i in wanted.items() if r not in have}
        drop = [link for r, link in have.items() if r not in wanted]
    approval = f"{name}:{op}"
    if p.dry_run or p.confirm_acl != approval:
        preview = {
            "acl": _shape(row, links),
            "would_set": data,
            "roles_added": sorted(add),
            "roles_removed": sorted(link["role"] for link in drop),
        }
        if p.dry_run:
            return {"success": True, "dry_run": True, **preview}
        return {
            "success": False,
            "approval_required": True,
            "message": "Nothing written. Review the preview, then re-send with "
            f"confirm_acl={approval!r}.",
            **preview,
        }
    wrote: List[str] = []
    acl_id = p.acl_id or ""
    try:
        if data:
            _request(config, auth_manager, "PATCH", f"sys_security_acl/{acl_id}", data)
            wrote.append("fields")
        for role, role_id in add.items():
            _request(
                config,
                auth_manager,
                "POST",
                "sys_security_acl_role",
                {"sys_security_acl": acl_id, "sys_user_role": role_id},
            )
            wrote.append(f"+{role}")
        for link in drop:
            _request(config, auth_manager, "DELETE", f"sys_security_acl_role/{link['link']}")
            wrote.append(f"-{link['role']}")
    except _NeedsElevation as e:
        return _elevation_refusal(str(e), wrote)
    except Exception as e:
        return _fail(f"Write failed after: {', '.join(wrote) or 'nothing'}. Error: {e}")
    final_roles = (set(have) | set(add)) - {link["role"] for link in drop}
    expected = {k: v for k, v in data.items()}
    return _verify(config, auth_manager, acl_id, expected, final_roles)


def _delete(config, auth_manager, p: ManageAclParams) -> Dict[str, Any]:
    row, links, refusal = _load(config, auth_manager, p.acl_id or "")
    if refusal:
        return refusal
    assert row is not None
    name, op = _s(row.get("name")), _s(row.get("operation"))
    approval = f"{name}:{op}"
    if p.dry_run or p.confirm_acl != approval:
        preview = {
            "would_delete": _shape(row, links),
            "note": "Deleting an allow ACL can lock users out; deleting a deny ACL opens access.",
        }
        if p.dry_run:
            return {"success": True, "dry_run": True, **preview}
        return {
            "success": False,
            "approval_required": True,
            "message": "Nothing deleted. Review the preview, then re-send with "
            f"confirm_acl={approval!r}.",
            **preview,
        }
    try:
        for link in links:
            _request(config, auth_manager, "DELETE", f"sys_security_acl_role/{link['link']}")
        _request(config, auth_manager, "DELETE", f"sys_security_acl/{p.acl_id}")
    except _NeedsElevation as e:
        return _elevation_refusal(str(e), [])
    except Exception as e:
        return _fail(f"Delete failed: {e}")
    try:
        gone = not _read(
            config, auth_manager, "sys_security_acl", f"sys_id={p.acl_id}", "sys_id", 1
        )
    except Exception as e:
        return _fail(f"Deleted, but the re-read failed ({e}); UNVERIFIED.")
    return {"success": gone, "deleted": approval, "verified_gone": gone}


@register_tool(
    "manage_acl",
    params=ManageAclParams,
    description="Table/field ACLs (sys_security_acl) + roles: list, create, update, delete. No script ACLs. Writes need elevated security_admin.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_acl(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageAclParams,
) -> Dict[str, Any]:
    action = {"list": _list, "create": _create, "update": _update, "delete": _delete}[params.action]
    return action(config, auth_manager, params)
