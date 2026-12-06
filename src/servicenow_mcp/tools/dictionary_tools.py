"""manage_dictionary — create a table, add a column to it, label it, adjust it.

A field is a ``sys_dictionary`` row; inserting one makes the platform create the
physical column, the same as saving the Dictionary form. Its label lives apart,
in ``sys_documentation`` — one row per (table, element, language). Both are
captured in the session's current update set, which is why every write here
passes the shared confirm + update-set gates first.

A new column is hard to take back (it ships in the update set and every
instance it lands on grows it), so create_field never writes on the first call:
it runs every check and returns a preview, and only a re-send naming the exact
column — ``confirm_column='<table>.<element>'`` — creates it.

create_table follows the same two-step rule (``confirm_table='<table>'``) and
can take the table's columns in the same call; each column then goes through
create_field's own checks. A table is a ``sys_db_object`` row; inserting one
makes the platform build the table, its collection dictionary entry and its
label, all captured in the current update set.

Out of scope on purpose: changing a column's type, deleting a table. Each can
destroy data already stored and is a human decision.

Every write is re-read. The dictionary row alone does not prove a column — an
unknown field in a query is DROPPED, not rejected — so the column is proven by
the ISEMPTY/ISNOTEMPTY split (the two counts add up to the table only when the
condition was applied), and reported ``undetermined`` on an empty table.
"""

import logging
import re
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.encoded_query import safe_value
from servicenow_mcp.utils.query_fields import forget_columns, table_ancestry
from servicenow_mcp.utils.registry import register_tool

from .sn_api import invalidate_query_cache, sn_count, sn_query_page

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_LANG = re.compile(r"^[a-z]{2}(_[A-Z]{2})?$")
_DICT_FIELDS = (
    "sys_id,name,element,internal_type,column_label,max_length,default_value,mandatory,"
    "read_only,active,reference,choice,comments"
)
_DOC_FIELDS = "sys_id,name,element,language,label,plural,hint"
_SETTABLE = ("max_length", "default_value", "mandatory", "read_only", "comments")
_COLUMN_KEYS = frozenset(
    {
        "element",
        "internal_type",
        "column_label",
        "labels",
        "reference",
        "choice",
        "max_length",
        "default_value",
        "mandatory",
        "read_only",
        "comments",
    }
)


class ManageDictionaryParams(BaseModel):
    """Table columns (sys_dictionary) and their labels (sys_documentation)."""

    action: Literal[
        "get", "create_field", "set_label", "update_field", "delete_field", "create_table"
    ] = Field(...)
    table: str = Field(..., description="Table, e.g. sc_req_item")
    element: str = Field(
        default="", description="Column name; a new one on a non-x_ table starts u_"
    )

    internal_type: Optional[str] = Field(
        default=None, description="create_field: type, e.g. string, integer, reference, choice"
    )
    column_label: Optional[str] = Field(default=None, description="create_field: label (en)")
    labels: Optional[Dict[str, str]] = Field(
        default=None,
        description="create_field/create_table: other languages, e.g. {'ko': '요청 사유'}",
    )
    reference: Optional[str] = Field(default=None, description="create_field: referenced table")
    choice: Optional[int] = Field(
        default=None, description="create_field: 1 dropdown, 2 dropdown with -- None --, 3 suggest"
    )
    max_length: Optional[int] = Field(default=None, description="Column length (never shrunk)")
    default_value: Optional[str] = Field(default=None, description="Default value")
    mandatory: Optional[bool] = Field(default=None)
    read_only: Optional[bool] = Field(default=None)
    comments: Optional[str] = Field(default=None, description="Field description (Comments)")
    add_to_form: bool = Field(
        default=False,
        description="create_field: keep the form placement the platform adds (default: undo it)",
    )

    language: str = Field(default="en", description="set_label: language code")
    label: Optional[str] = Field(
        default=None, description="set_label: label text; create_table: the table's en label"
    )
    plural: Optional[str] = Field(default=None, description="set_label/create_table: plural")
    hint: Optional[str] = Field(default=None, description="set_label: hover hint")
    confirm_delete: Optional[str] = Field(
        default=None,
        description="delete_field: '<table>.<element>' after reading the preview; approves it",
    )
    confirm_data_loss: Optional[int] = Field(
        default=None,
        description="delete_field: the number of rows holding a value, as the preview counted",
    )
    confirm_column: Optional[str] = Field(
        default=None,
        description="create_field: '<table>.<element>' after reading the preview; approves it",
    )
    confirm_inherited: Optional[str] = Field(
        default=None,
        description="update_field: table the column is defined on when not `table`; approves it",
    )

    extends: Optional[str] = Field(
        default=None, description="create_table: parent table name (e.g. task); omit for none"
    )
    extensible: Optional[bool] = Field(
        default=None, description="create_table: other tables may extend this one"
    )
    create_access_controls: Optional[bool] = Field(
        default=None,
        description="create_table: required. true = platform adds a u_<table>_user role + ACLs",
    )
    columns: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="create_table: columns to add, each a create_field set (element, "
        "internal_type, column_label, labels, reference, ...)",
    )
    confirm_table: Optional[str] = Field(
        default=None, description="create_table: the table name after reading the preview"
    )

    dry_run: bool = Field(default=False)

    _FIELDS_BY_ACTION: ClassVar[Dict[str, frozenset]] = {
        "get": frozenset({"table", "element"}),
        "create_field": frozenset(
            {
                "table",
                "element",
                "internal_type",
                "column_label",
                "labels",
                "reference",
                "choice",
                "max_length",
                "default_value",
                "mandatory",
                "read_only",
                "comments",
                "add_to_form",
                "confirm_column",
                "dry_run",
            }
        ),
        "set_label": frozenset(
            {"table", "element", "language", "label", "plural", "hint", "dry_run"}
        ),
        "delete_field": frozenset({"table", "element", "confirm_delete", "confirm_data_loss"}),
        "create_table": frozenset(
            {
                "table",
                "label",
                "plural",
                "labels",
                "extends",
                "extensible",
                "create_access_controls",
                "columns",
                "confirm_table",
                "dry_run",
            }
        ),
        "update_field": frozenset(
            {
                "table",
                "element",
                "max_length",
                "default_value",
                "mandatory",
                "read_only",
                "comments",
                "confirm_inherited",
                "dry_run",
            }
        ),
    }

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManageDictionaryParams":
        a = self.action
        if not _NAME.match(self.table):
            raise ValueError("table must be a lowercase table name")
        if a != "create_table" and not self.element:
            raise ValueError(f"element is required for action='{a}'")
        if self.element and not _NAME.match(self.element):
            raise ValueError("element must be a lowercase column name")
        if self.max_length is not None and self.max_length < 1:
            raise ValueError("max_length must be positive")
        if a == "create_table":
            if not self.table.startswith(("u_", "x_")):
                raise ValueError(
                    "a new table starts with u_ (or x_<scope>_ in a scoped app), like the "
                    "Table form names it"
                )
            if not (self.label or "").strip():
                raise ValueError("create_table needs label (the table's English label)")
            if self.create_access_controls is None:
                raise ValueError(
                    "create_table needs create_access_controls: true makes the platform add a "
                    "u_<table>_user role and four ACLs, false adds none — ask which"
                )
            if self.extends is not None and not _NAME.match(self.extends):
                raise ValueError("extends must be a table name")
            for lang, text in (self.labels or {}).items():
                if not _LANG.match(lang) or not str(text).strip():
                    raise ValueError("labels maps a language code to a non-empty label")
            seen = set()
            for i, col in enumerate(self.columns or []):
                if not isinstance(col, dict) or not col.get("element"):
                    raise ValueError(f"columns[{i}] needs element")
                if col["element"] in seen:
                    raise ValueError(f"columns lists {col['element']} twice")
                seen.add(col["element"])
                bad = set(col) - _COLUMN_KEYS
                if bad:
                    raise ValueError(f"columns[{i}]: unknown key(s) {sorted(bad)}")
                # The same checks a create_field call gets, before anything is written.
                ManageDictionaryParams(action="create_field", table=self.table, **col)
        elif a == "create_field":
            if not self.table.startswith("x_") and not self.element.startswith(("u_", "x_")):
                raise ValueError(
                    "a new column on a table outside your own scoped app starts with u_ "
                    "(or x_<scope>_), like the Dictionary form names it"
                )
            if not self.internal_type or not _NAME.match(self.internal_type):
                raise ValueError("create_field needs internal_type, e.g. string")
            if not (self.column_label or "").strip():
                raise ValueError("create_field needs column_label")
            if (self.internal_type == "reference") != bool(self.reference):
                raise ValueError("reference is required for, and only for, internal_type=reference")
            if self.reference and not _NAME.match(self.reference):
                raise ValueError("reference must be a table name")
            if self.choice is not None and self.choice not in (0, 1, 2, 3):
                raise ValueError("choice must be 0-3")
            for lang, text in (self.labels or {}).items():
                if not _LANG.match(lang) or not str(text).strip():
                    raise ValueError("labels maps a language code to a non-empty label")
        elif a == "set_label":
            if not _LANG.match(self.language):
                raise ValueError("language must look like 'en' or 'pt_BR'")
            if all(x is None for x in (self.label, self.plural, self.hint)):
                raise ValueError("set_label needs label, plural or hint")
        elif a == "update_field":
            if all(getattr(self, f) is None for f in _SETTABLE):
                raise ValueError(f"update_field needs one of {', '.join(_SETTABLE)}")
        return self


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _raw(value: Any) -> Any:
    return value.get("value") if isinstance(value, dict) else value


def _s(value: Any) -> str:
    v = _raw(value)
    return "" if v is None else str(v)


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _read(config, auth_manager, table: str, query: str, fields: str, limit: int = 50):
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


# Tables the PLATFORM writes as a side effect of a dictionary insert. Our read
# cache never sees those writes, so any read of them after a write must be fresh —
# a cached pre-write page once made a new Form Layout record invisible to the undo.
_SIDE_EFFECT_TABLES = (
    "sys_documentation",
    "sys_ui_element",
    "sys_ui_section",
    "sys_update_xml",
    "sys_dictionary",
)


def _fresh() -> None:
    for t in _SIDE_EFFECT_TABLES:
        invalidate_query_cache(table=t)


def _write(config, auth_manager, method: str, table: str, sys_id: Optional[str], data) -> str:
    url = f"{config.api_url}/table/{table}" + (f"/{sys_id}" if sys_id else "")
    resp = auth_manager.make_request(
        method, url, json=data, headers=auth_manager.get_headers(), timeout=config.timeout
    )
    resp.raise_for_status()
    invalidate_query_cache(table=table)
    if sys_id:
        return sys_id
    return _s(resp.json().get("result", {}).get("sys_id"))


def _definition(
    config, auth_manager, table: str, element: str
) -> Tuple[List[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(ancestry, nearest dictionary row or None, refusal). Raises nothing."""
    try:
        ancestry = table_ancestry(config, auth_manager, table)
    except Exception as e:
        return [], None, _fail(f"Could not read the hierarchy of {table}: {e}. Nothing written.")
    if not ancestry:
        return (
            [],
            None,
            _fail(
                f"Table {table!r} was not resolved (sys_db_object): absent, hidden from this "
                "account, or the read failed. Nothing written.",
                determined=False,
            ),
        )
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_dictionary",
            "nameIN" + ",".join(ancestry) + f"^element={element}",
            _DICT_FIELDS,
        )
    except Exception as e:
        return ancestry, None, _fail(f"Could not read sys_dictionary: {e}. Nothing written.")
    for name in ancestry:
        for r in rows:
            if _s(r.get("name")) == name:
                return ancestry, r, None
    return ancestry, None, None


def _child_clash(
    config, auth_manager, table: str, element: str, ancestry: List[str]
) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    """Tables extending *table* that already hold *element*. ([], refusal) when unprovable."""
    try:
        rows = _read(config, auth_manager, "sys_dictionary", f"element={element}", "name", 200)
        others = sorted({_s(r.get("name")) for r in rows} - set(ancestry) - {""})
        if len(rows) >= 200:
            raise RuntimeError("the read hit its 200-row cap")
        clash = [t for t in others if table in (table_ancestry(config, auth_manager, t) or [])]
    except Exception as e:
        return [], _fail(
            f"Could not prove no table extending {table} already holds {element} ({e}). "
            "Nothing written.",
            determined=False,
        )
    return clash, None


def _labels(config, auth_manager, tables: List[str], element: str) -> List[Dict[str, Any]]:
    return _read(
        config,
        auth_manager,
        "sys_documentation",
        "nameIN" + ",".join(tables) + f"^element={element}",
        _DOC_FIELDS,
        200,
    )


def _shape_def(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {f: _s(row.get(f)) for f in _DICT_FIELDS.split(",") if f != "sys_id"}
    out["defined_on"] = out.pop("name")
    return {k: v for k, v in out.items() if v != ""}


def _shape_label(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {f: _s(row.get(f)) for f in ("name", "language", "label", "plural", "hint")}
    return {k: v for k, v in out.items() if v != ""}


def _column_proof(config, auth_manager, table: str, element: str) -> Dict[str, Any]:
    """Whether a query condition on the column is APPLIED — i.e. the column exists."""
    try:
        total = sn_count(config, auth_manager, table, "")
        empty = sn_count(config, auth_manager, table, f"{element}ISEMPTY")
        filled = sn_count(config, auth_manager, table, f"{element}ISNOTEMPTY")
    except Exception as e:
        return {"proven": None, "reason": f"count read failed: {e}"}
    if total == 0:
        return {"proven": None, "reason": "table has no rows; a dropped condition looks the same"}
    return {"proven": empty + filled == total, "rows": total, "filled": filled}


def _capture(config, auth_manager, table: str, element: str) -> Dict[str, Any]:
    """Newest update-set record of this column's dictionary entry."""
    try:
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table="sys_update_xml",
            query=f"name=sys_dictionary_{table}_{element}",
            fields="update_set.name,update_set.state,sys_updated_on",
            limit=1,
            offset=0,
            orderby="-sys_updated_on",
            display_value=False,
            fail_silently=False,
        )
    except Exception as e:
        return {"checked": False, "error": str(e)}
    if not rows:
        return {"checked": True, "found": False}
    r = rows[0]
    return {
        "checked": True,
        "found": True,
        "update_set": _s(r.get("update_set.name")),
        "update_set_state": _s(r.get("update_set.state")),
        "captured_on": _s(r.get("sys_updated_on")),
    }


def _form_side_effect(config, auth_manager, table: str, element: str) -> Dict[str, Any]:
    """Form sections the platform appended the new column to, and their update-set entry.

    Measured on live instances: inserting a sys_dictionary row (script or REST)
    appends the column to a section of the table's Default view and captures that
    WHOLE section as a Form Layout record — importing it replaces the target's
    section with this instance's. Never silent.
    """
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_ui_element",
            f"element={element}^sys_ui_section.name={table}",
            "sys_id,position,sys_ui_section,sys_ui_section.view",
            20,
        )
        sections = []
        for r in rows:
            sid = _s(r.get("sys_ui_section"))
            cap = _read(
                config,
                auth_manager,
                "sys_update_xml",
                f"name=sys_ui_section_{sid}",
                "update_set.name",
                5,
            )
            sections.append(
                {
                    "section": sid,
                    "view": _s(r.get("sys_ui_section.view")),
                    "position": _s(r.get("position")),
                    "form_layout_in_sets": sorted({_s(c.get("update_set.name")) for c in cap}),
                }
            )
    except Exception as e:
        return {"checked": False, "error": str(e)}
    return {"checked": True, "added_to_form": bool(sections), "sections": sections}


_SECTION_CAP = 500


def _form_entries(config, auth_manager, table: str) -> Tuple[List[str], set]:
    """(this table's form section ids, sys_ids of their Form Layout update records). Raises."""
    _fresh()
    sections = _read(
        config, auth_manager, "sys_ui_section", f"name={table}", "sys_id", _SECTION_CAP
    )
    if len(sections) >= _SECTION_CAP:
        raise RuntimeError(f"{table} has {_SECTION_CAP}+ form sections; snapshot would be partial")
    ids = [_s(r.get("sys_id")) for r in sections if _s(r.get("sys_id"))]
    if not ids:
        return [], set()
    names = ",".join(f"sys_ui_section_{i}" for i in ids)
    entries = _read(config, auth_manager, "sys_update_xml", f"nameIN{names}", "sys_id", 1000)
    return ids, {_s(e.get("sys_id")) for e in entries}


def _undo_form_placement(
    config, auth_manager, table: str, element: str, before: set
) -> Dict[str, Any]:
    """Remove what the platform added to the form for the new column, and only that.

    Order matters: deleting the element re-captures its section, so the element
    goes first and the Form Layout record second. Only a record that did not exist
    before this call is removed — one already in a set holds someone's form work,
    and it falls back to the pre-create layout by the re-capture alone.
    """
    out: Dict[str, Any] = {"elements_removed": 0, "entries_removed": 0}
    try:
        elements = _read(
            config,
            auth_manager,
            "sys_ui_element",
            f"element={element}^sys_ui_section.name={table}",
            "sys_id",
            20,
        )
        for e in elements:
            url = f"{config.api_url}/table/sys_ui_element/{_s(e.get('sys_id'))}"
            auth_manager.make_request(
                "DELETE", url, headers=auth_manager.get_headers(), timeout=config.timeout
            ).raise_for_status()
            out["elements_removed"] += 1
        _, after = _form_entries(config, auth_manager, table)
        for sys_id in sorted(after - before):
            url = f"{config.api_url}/table/sys_update_xml/{sys_id}"
            auth_manager.make_request(
                "DELETE", url, headers=auth_manager.get_headers(), timeout=config.timeout
            ).raise_for_status()
            out["entries_removed"] += 1
        _, final = _form_entries(config, auth_manager, table)
        left = sorted(final - before)
    except Exception as e:
        return {**out, "undone": False, "error": str(e)}
    out["undone"] = not left
    if left:
        out["entries_left"] = left
    return out


def _mismatch(row: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: {"requested": v, "actual": _s(row.get(k))}
        for k, v in data.items()
        if str(v).lower() != _s(row.get(k)).lower()
    }


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def _dependents(config, auth_manager, table: str, element: str) -> Dict[str, Any]:
    """What else names this column: form placements, list columns, choices, labels."""
    out: Dict[str, Any] = {}
    reads = {
        "form_placements": ("sys_ui_element", f"element={element}^sys_ui_section.name={table}"),
        "list_columns": ("sys_ui_list_element", f"element={element}^list_id.name={table}"),
        "choices": ("sys_choice", f"name={table}^element={element}"),
        "labels": ("sys_documentation", f"name={table}^element={element}"),
    }
    for key, (tbl, query) in reads.items():
        try:
            out[key] = sn_count(config, auth_manager, tbl, query)
        except Exception as e:
            out[key] = f"unread: {e}"
    return out


def _delete_field(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    """Drop a custom column. The data in it goes with it, so every guard reads first."""
    _fresh()
    _, row, refusal = _definition(config, auth_manager, p.table, p.element)
    if refusal:
        return refusal
    if row is None:
        return _fail(
            f"{p.element!r} was not returned for {p.table} or its parents. Nothing deleted.",
            determined=False,
        )
    owner = _s(row.get("name"))
    if owner != p.table:
        return _fail(
            f"{p.element} is defined on {owner}, not {p.table}; deleting it there removes it from "
            "every table extending it. Do that in the UI. Nothing deleted.",
            defined_on=owner,
        )
    if not p.element.startswith(("u_", "x_")):
        return _fail(
            f"{p.element} is not a custom column (u_/x_); platform columns are never deleted "
            "here. Nothing deleted."
        )
    proof = _column_proof(config, auth_manager, p.table, p.element)
    if proof.get("proven") is False:
        return _fail(
            f"A query on {p.element} was not applied by the server, so its stored values could "
            "not be counted. Nothing deleted.",
            column=proof,
        )
    if str(proof.get("reason", "")).startswith("count read failed"):
        return _fail(
            f"Could not count the values in {p.element} ({proof.get('reason')}). Nothing deleted.",
            column=proof,
        )
    filled = int(proof.get("filled") or 0)
    deps = _dependents(config, auth_manager, p.table, p.element)
    approval = f"{p.table}.{p.element}"
    preview = {
        "field": _shape_def(row),
        "rows_with_a_value": filled,
        "table_rows": proof.get("rows", 0),
        "also_names_it": deps,
        "note": "Deleting drops the column and every value in it (child tables included). It is "
        "captured as a DELETE in your current update set and drops the column wherever it "
        "is imported.",
    }
    if (p.confirm_delete or "").strip() != approval:
        wrong = f" ({p.confirm_delete!r} does not name it)" if p.confirm_delete else ""
        need = f" and confirm_data_loss={filled}" if filled else ""
        return {
            "success": False,
            "approval_required": True,
            "message": f"Nothing deleted{wrong}. Review the preview, then re-send with "
            f"confirm_delete={approval!r}{need}.",
            **preview,
        }
    if filled and p.confirm_data_loss != filled:
        return {
            "success": False,
            "approval_required": True,
            "message": f"{filled} row(s) hold a value in {p.element} and would lose it. Nothing "
            f"deleted. If that is intended, re-send with confirm_data_loss={filled}.",
            **preview,
        }
    try:
        _write(config, auth_manager, "DELETE", "sys_dictionary", _s(row.get("sys_id")), None)
    except Exception as e:
        return _fail(f"Failed to delete the field: {e}")
    _fresh()
    out: Dict[str, Any] = {"success": True, "deleted": approval, "values_lost": filled}
    try:
        still = _read(
            config,
            auth_manager,
            "sys_dictionary",
            f"name={p.table}^element={p.element}",
            "sys_id",
            1,
        )
    except Exception as e:
        still, out["verified"] = [], False
        out["message"] = f"Delete sent but the re-read failed ({e}); UNVERIFIED."
    if still:
        out["success"] = False
        out["message"] = "The dictionary row is still there after the delete."
    after = _column_proof(config, auth_manager, p.table, p.element)
    # Gone means the server now DROPS a condition on it (both counts = the whole table).
    out["column_gone"] = None if after.get("proven") is None else not after.get("proven")
    if out["column_gone"] is False:
        out["success"] = False
    out["left_behind"] = _dependents(config, auth_manager, p.table, p.element)
    out["update_set_capture"] = _capture(config, auth_manager, p.table, p.element)
    return out


def _get(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    ancestry, row, refusal = _definition(config, auth_manager, p.table, p.element)
    if refusal:
        return refusal
    if row is None:
        return _fail(
            f"{p.element!r} was not returned for {p.table} or the tables it extends: absent, "
            "or hidden from this account.",
            determined=False,
        )
    try:
        labels = [_shape_label(r) for r in _labels(config, auth_manager, ancestry, p.element)]
    except Exception as e:
        labels, label_error = [], str(e)
    else:
        label_error = ""
    out: Dict[str, Any] = {"success": True, "table": p.table, "field": _shape_def(row)}
    out["labels"] = labels if not label_error else f"unread: {label_error}"
    return out


def _create_field(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    ancestry, existing, refusal = _definition(config, auth_manager, p.table, p.element)
    if refusal:
        return refusal
    if existing is not None:
        owner = _s(existing.get("name"))
        where = owner if owner == p.table else f"{owner} (which {p.table} inherits)"
        return _fail(
            f"{p.element} already exists on {where}. Nothing written.",
            field=_shape_def(existing),
        )
    try:
        known = _read(
            config,
            auth_manager,
            "sys_glide_object",
            f"name={safe_value(p.internal_type or '').value}",
            "name",
            1,
        )
        if p.reference and not table_ancestry(config, auth_manager, p.reference):
            return _fail(f"Reference table {p.reference!r} was not resolved. Nothing written.")
    except Exception as e:
        return _fail(f"Could not check the type/reference: {e}. Nothing written.")
    if not known:
        return _fail(
            f"internal_type {p.internal_type!r} is not a field type on this instance "
            "(sys_glide_object). Nothing written.",
            determined=False,
        )
    clash, refusal = _child_clash(config, auth_manager, p.table, p.element, ancestry)
    if refusal:
        return refusal
    if clash:
        return _fail(
            f"{p.element} already exists on {', '.join(clash)}, which extend {p.table}; a "
            f"column on {p.table} would collide with it. Nothing written.",
            conflicts=clash,
        )

    data: Dict[str, Any] = {
        "name": p.table,
        "element": p.element,
        "internal_type": p.internal_type,
        "column_label": (p.column_label or "").strip(),
    }
    if p.reference:
        data["reference"] = p.reference
    if p.choice is not None:
        data["choice"] = str(p.choice)
    if p.max_length is not None:
        data["max_length"] = str(p.max_length)
    if p.default_value is not None:
        data["default_value"] = p.default_value
    if p.comments is not None:
        data["comments"] = p.comments
    for f in ("mandatory", "read_only"):
        if getattr(p, f) is not None:
            data[f] = "true" if getattr(p, f) else "false"
    wanted = {"en": data["column_label"], **{k: v.strip() for k, v in (p.labels or {}).items()}}
    approval = f"{p.table}.{p.element}"
    if p.dry_run or p.confirm_column != approval:
        try:
            rows: Any = sn_count(config, auth_manager, p.table, "")
        except Exception as e:
            rows = f"unread: {e}"
        preview: Dict[str, Any] = {
            "would_create": {"sys_dictionary": data, "labels": wanted},
            "table_rows": rows,
            "checks": [
                f"{p.element} is on neither {p.table}, the tables it extends, nor any table "
                "extending it",
                f"type {p.internal_type} exists"
                + (f"; {p.reference} exists" if p.reference else ""),
            ],
            "note": "Every table extending this one gets the column too. It is captured in "
            "your current update set and travels with it. The platform also appends it to "
            f"a section of {p.table}'s Default view form and captures that whole section "
            "(Form Layout) in the same set; "
            + (
                "add_to_form=true keeps that."
                if p.add_to_form
                else "this call undoes that placement right after the create."
            ),
        }
        if p.dry_run:
            return {"success": True, "dry_run": True, **preview}
        wrong = f" ({p.confirm_column!r} does not name it)" if p.confirm_column else ""
        return {
            "success": False,
            "approval_required": True,
            "message": f"Nothing written{wrong}. Review the preview, then re-send the same call "
            f"with confirm_column={approval!r} to create the column.",
            **preview,
        }

    form_before: Optional[set] = None
    form_snapshot_error = ""
    if not p.add_to_form:
        try:
            _, form_before = _form_entries(config, auth_manager, p.table)
        except Exception as e:
            form_snapshot_error = str(e)
    try:
        sys_id = _write(config, auth_manager, "POST", "sys_dictionary", None, data)
    except Exception as e:
        return _fail(f"Failed to create the field: {e}")
    out: Dict[str, Any] = {"success": True, "sys_id": sys_id}
    _fresh()
    forget_columns()
    if form_before is not None:
        out["form_placement_undo"] = _undo_form_placement(
            config, auth_manager, p.table, p.element, form_before
        )
    elif form_snapshot_error:
        out["form_placement_undo"] = {
            "undone": False,
            "error": f"not attempted — the pre-create snapshot failed ({form_snapshot_error})",
        }

    # Labels: the platform writes the en row from column_label; add what is missing.
    label_results: Dict[str, str] = {}
    try:
        have = {
            _s(r.get("language")): r
            for r in _labels(config, auth_manager, [p.table], p.element)
            if _s(r.get("name")) == p.table
        }
        for lang, text in wanted.items():
            row = have.get(lang)
            if row is None:
                _write(
                    config,
                    auth_manager,
                    "POST",
                    "sys_documentation",
                    None,
                    {"name": p.table, "element": p.element, "language": lang, "label": text},
                )
                label_results[lang] = "created"
            elif _s(row.get("label")) != text:
                _write(
                    config,
                    auth_manager,
                    "PATCH",
                    "sys_documentation",
                    _s(row.get("sys_id")),
                    {"label": text},
                )
                label_results[lang] = "updated"
            else:
                label_results[lang] = "present"
    except Exception as e:
        out["success"] = False
        out["label_error"] = f"{e} — the field exists; finish labels with set_label."
    out["labels_written"] = label_results
    return _finish(config, auth_manager, p, data, wanted, out)


def _finish(config, auth_manager, p, data, wanted, out) -> Dict[str, Any]:
    """Re-read everything a create claims, and say what each read proved."""
    _fresh()
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_dictionary",
            f"name={p.table}^element={p.element}",
            _DICT_FIELDS,
            2,
        )
    except Exception as e:
        rows, out["verified"] = [], False
        out["message"] = f"Write sent but the re-read failed ({e}); UNVERIFIED."
    if rows:
        bad = _mismatch(rows[0], data)
        out["field"] = _shape_def(rows[0])
        if bad:
            out["success"] = False
            out["not_applied"] = bad
    elif "message" not in out:
        out["success"] = False
        out["message"] = "The dictionary row was not returned on re-read; UNVERIFIED."
    try:
        labels = {
            _s(r.get("language")): _s(r.get("label"))
            for r in _labels(config, auth_manager, [p.table], p.element)
            if _s(r.get("name")) == p.table
        }
        missing = {k: v for k, v in wanted.items() if labels.get(k) != v}
        out["labels"] = labels
        if missing:
            out["success"] = False
            out["labels_not_applied"] = missing
    except Exception as e:
        out["labels"] = f"unread: {e}"
    form = _form_side_effect(config, auth_manager, p.table, p.element)
    out["form_layout"] = form
    undo = out.get("form_placement_undo")
    if undo is not None and not undo.get("undone"):
        out["success"] = False
        out["form_undo_note"] = (
            "Undoing the form placement did not finish"
            + (f" ({undo['error']})" if undo.get("error") else "")
            + (
                f"; Form Layout record(s) {', '.join(undo['entries_left'])} this call created "
                "are still in the update set — remove them (manage_changeset remove_file) "
                "unless the form layout is part of the task."
                if undo.get("entries_left")
                else "."
            )
        )
    if not form.get("checked"):
        out["form_layout_note"] = (
            "Could not check whether the platform added the field to a form; look at "
            f"{p.table}'s form layout and the update set for a Form Layout entry."
        )
    elif form["added_to_form"] and p.add_to_form:
        out["form_layout_note"] = (
            f"{p.element} is on {p.table}'s form as asked (add_to_form=true); that section's "
            "Form Layout is in the update set and replaces the target's section on import."
        )
    elif form["added_to_form"]:
        out["success"] = False
        out["form_layout_note"] = (
            f"The platform added {p.element} to {p.table}'s form and captured that whole "
            "section (Form Layout) in the update set, and undoing it did not finish — "
            "importing it replaces the target's section with this one. Remove the element "
            "and its new Form Layout entry, or keep them only if the layout is part of the task."
        )
    out["column"] = _column_proof(config, auth_manager, p.table, p.element)
    if out["column"]["proven"] is False:
        out["success"] = False
    cap = _capture(config, auth_manager, p.table, p.element)
    out["update_set_capture"] = cap
    if not cap.get("checked"):
        out["capture_note"] = "Update-set capture could not be read — do not count it as shipped."
    elif not cap.get("found") or not cap.get("update_set"):
        out["capture_note"] = (
            "No update set holds this field's dictionary entry — it will not travel."
        )
    return out


def _set_label(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    _, row, refusal = _definition(config, auth_manager, p.table, p.element)
    if refusal:
        return refusal
    if row is None:
        return _fail(
            f"{p.element!r} was not returned for {p.table} or its parents. Nothing written.",
            determined=False,
        )
    data = {f: getattr(p, f).strip() for f in ("label", "plural", "hint") if getattr(p, f)}
    lang = safe_value(p.language).value
    try:
        mine = _read(
            config,
            auth_manager,
            "sys_documentation",
            f"name={p.table}^element={p.element}^language={lang}",
            _DOC_FIELDS,
            5,
        )
    except Exception as e:
        return _fail(f"Could not read sys_documentation: {e}. Nothing written.")
    if len(mine) > 1:
        return _fail(
            f"{len(mine)} {p.language} label rows exist for {p.table}.{p.element}; resolve the "
            "duplicate by hand. Nothing written."
        )
    defined_on = _s(row.get("name"))
    note = (
        f"{p.element} is defined on {defined_on}; this label applies to {p.table} only "
        f"(an override), not to {defined_on} or its other children."
        if defined_on != p.table
        else ""
    )
    if p.dry_run:
        out = {
            "success": True,
            "dry_run": True,
            "operation": "update" if mine else "create",
            "would_write": data,
        }
        return {**out, "note": note} if note else out
    try:
        if mine:
            sys_id = _write(
                config,
                auth_manager,
                "PATCH",
                "sys_documentation",
                _s(mine[0].get("sys_id")),
                data,
            )
        else:
            sys_id = _write(
                config,
                auth_manager,
                "POST",
                "sys_documentation",
                None,
                {"name": p.table, "element": p.element, "language": p.language, **data},
            )
        back = _read(config, auth_manager, "sys_documentation", f"sys_id={sys_id}", _DOC_FIELDS, 1)
    except Exception as e:
        return _fail(f"Label write or re-read failed: {e}; UNVERIFIED.")
    if not back:
        return _fail("The label row was not returned on re-read; UNVERIFIED.")
    bad = _mismatch(back[0], data)
    out = {"success": not bad, "sys_id": sys_id, "label": _shape_label(back[0])}
    if bad:
        out["not_applied"] = bad
    if note:
        out["note"] = note
    return out


def _update_field(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    _, row, refusal = _definition(config, auth_manager, p.table, p.element)
    if refusal:
        return refusal
    if row is None:
        return _fail(
            f"{p.element!r} was not returned for {p.table} or its parents. Nothing written.",
            determined=False,
        )
    owner = _s(row.get("name"))
    if owner != p.table and p.confirm_inherited != owner:
        return _fail(
            f"{p.element} is defined on {owner}; a change there applies to every table that "
            f"extends it. Re-send with confirm_inherited={owner!r} to approve. Nothing written.",
            defined_on=owner,
        )
    current = _s(row.get("max_length"))
    if p.max_length is not None and current.isdigit() and p.max_length < int(current):
        return _fail(
            f"max_length {p.max_length} is below the current {current}; shrinking a column can "
            "truncate stored values and is a human decision. Nothing written."
        )
    data: Dict[str, Any] = {}
    if p.max_length is not None:
        data["max_length"] = str(p.max_length)
    if p.default_value is not None:
        data["default_value"] = p.default_value
    if p.comments is not None:
        data["comments"] = p.comments
    for f in ("mandatory", "read_only"):
        if getattr(p, f) is not None:
            data[f] = "true" if getattr(p, f) else "false"
    if p.dry_run:
        return {
            "success": True,
            "dry_run": True,
            "defined_on": owner,
            "current": _shape_def(row),
            "would_write": data,
        }
    sys_id = _s(row.get("sys_id"))
    previous = {k: _s(row.get(k)) for k in data}
    try:
        _write(config, auth_manager, "PATCH", "sys_dictionary", sys_id, data)
        back = _read(config, auth_manager, "sys_dictionary", f"sys_id={sys_id}", _DICT_FIELDS, 1)
    except Exception as e:
        return _fail(f"Field write or re-read failed: {e}; UNVERIFIED.")
    if not back:
        return _fail("The dictionary row was not returned on re-read; UNVERIFIED.")
    bad = _mismatch(back[0], data)
    out: Dict[str, Any] = {
        "success": not bad,
        "sys_id": sys_id,
        "previous": previous,
        "field": _shape_def(back[0]),
        "update_set_capture": _capture(config, auth_manager, owner, p.element),
    }
    if bad:
        out["not_applied"] = bad
    return out


# ---------------------------------------------------------------------------
# create_table
# ---------------------------------------------------------------------------

_TABLE_FIELDS = "sys_id,name,label,super_class,is_extendable,create_access_controls,user_role"


def _table_row(config, auth_manager, table: str) -> List[Dict[str, Any]]:
    return _read(config, auth_manager, "sys_db_object", f"name={table}", _TABLE_FIELDS, 2)


def _table_capture(config, auth_manager, sys_id: str) -> Dict[str, Any]:
    try:
        rows = _read(
            config,
            auth_manager,
            "sys_update_xml",
            f"name=sys_db_object_{sys_id}",
            "update_set.name,update_set.state",
            1,
        )
    except Exception as e:
        return {"checked": False, "error": str(e)}
    if not rows:
        return {"checked": True, "found": False}
    return {
        "checked": True,
        "found": True,
        "update_set": _s(rows[0].get("update_set.name")),
        "update_set_state": _s(rows[0].get("update_set.state")),
    }


def _create_table(config, auth_manager, p: ManageDictionaryParams) -> Dict[str, Any]:
    # table_ancestry answers [table] for a table nobody declared, so absence is
    # read off sys_db_object itself — a failed read refuses, never "free name".
    try:
        existing = _table_row(config, auth_manager, p.table)
    except Exception as e:
        return _fail(f"Could not read sys_db_object for {p.table}: {e}. Nothing written.")
    if existing:
        return _fail(
            f"Table {p.table} already exists. Nothing written. Add columns with create_field.",
            table=_shape_table(existing[0]),
        )
    parent_id = ""
    if p.extends:
        try:
            parents = _table_row(config, auth_manager, p.extends)
        except Exception as e:
            return _fail(f"Could not read {p.extends}: {e}. Nothing written.")
        if not parents:
            return _fail(f"Parent table {p.extends!r} does not exist. Nothing written.")
        if _s(parents[0].get("is_extendable")) != "true":
            # The Table form's "Extends table" picker offers only extensible tables.
            return _fail(f"{p.extends} is not extensible (is_extendable=false). Nothing written.")
        parent_id = _s(parents[0].get("sys_id"))

    data: Dict[str, Any] = {
        "name": p.table,
        "label": (p.label or "").strip(),
        "create_access_controls": "true" if p.create_access_controls else "false",
        "is_extendable": "true" if p.extensible else "false",
    }
    if parent_id:
        data["super_class"] = parent_id
    wanted = {"en": data["label"], **{k: v.strip() for k, v in (p.labels or {}).items()}}
    columns = list(p.columns or [])
    if p.dry_run or p.confirm_table != p.table:
        preview: Dict[str, Any] = {
            "would_create": {
                "sys_db_object": data,
                "labels": wanted,
                "columns": [c["element"] for c in columns],
            },
            "note": (
                "The table, its collection entry and labels are captured in your current "
                "update set. "
                + (
                    f"create_access_controls=true: the platform also adds a {p.table}_user "
                    "role and create/read/write/delete ACLs requiring it."
                    if p.create_access_controls
                    else "create_access_controls=false: no role and no ACLs — without ACLs "
                    "only admins can read the table; add them with manage_acl."
                )
                + " Each column then gets create_field's own checks; the first one that "
                "fails stops the rest and is reported."
            ),
        }
        if p.dry_run:
            return {"success": True, "dry_run": True, **preview}
        wrong = f" ({p.confirm_table!r} does not name it)" if p.confirm_table else ""
        return {
            "success": False,
            "approval_required": True,
            "message": f"Nothing written{wrong}. Review the preview, then re-send the same call "
            f"with confirm_table={p.table!r} to create the table.",
            **preview,
        }

    try:
        sys_id = _write(config, auth_manager, "POST", "sys_db_object", None, data)
    except Exception as e:
        return _fail(f"Failed to create the table: {e}")
    _fresh()
    invalidate_query_cache(table="sys_db_object")
    forget_columns()
    out: Dict[str, Any] = {"success": True, "sys_id": sys_id}

    # Re-read what the create claims: the row, the physical table, the labels.
    try:
        back = _table_row(config, auth_manager, p.table)
    except Exception as e:
        back = []
        out["message"] = f"Table write sent but the re-read failed ({e}); UNVERIFIED."
    if back:
        # sys_db_object.label is the platform's own copy (it title-cases it, e.g.
        # "MCP" -> "Mcp"); what users see is the sys_documentation label, read
        # back below. Showing the row's copy here read as a wrong label.
        out["table"] = {k: v for k, v in _shape_table(back[0]).items() if k != "label"}
        bad = _mismatch(back[0], {k: v for k, v in data.items() if k != "label"})
        if bad:
            out["success"] = False
            out["not_applied"] = bad
    elif "message" not in out:
        out["success"] = False
        out["message"] = "The sys_db_object row was not returned on re-read; UNVERIFIED."
    try:
        out["rows"] = sn_count(config, auth_manager, p.table, "")
        out["physical_table"] = "readable"
    except Exception as e:
        out["success"] = False
        out["physical_table"] = f"not readable: {e}"

    label_results: Dict[str, str] = {}
    try:
        have = {
            _s(r.get("language")): r
            for r in _read(
                config,
                auth_manager,
                "sys_documentation",
                f"name={p.table}^elementISEMPTY",
                _DOC_FIELDS,
                50,
            )
        }
        for lang, text in wanted.items():
            row = have.get(lang)
            patch = {"label": text, **({"plural": p.plural.strip()} if p.plural else {})}
            if lang != "en":
                patch.pop("plural", None)
            if row is None:
                _write(
                    config,
                    auth_manager,
                    "POST",
                    "sys_documentation",
                    None,
                    {"name": p.table, "element": "", "language": lang, **patch},
                )
                label_results[lang] = "created"
            elif any(_s(row.get(k)) != v for k, v in patch.items()):
                _write(
                    config, auth_manager, "PATCH", "sys_documentation", _s(row.get("sys_id")), patch
                )
                label_results[lang] = "updated"
            else:
                label_results[lang] = "present"
    except Exception as e:
        out["success"] = False
        out["label_error"] = f"{e} — the table exists; finish labels with set_label."
    out["labels_written"] = label_results
    if label_results:
        # A write is not a label: read them back and report what is stored.
        try:
            _fresh()
            stored = {
                _s(r.get("language")): _s(r.get("label"))
                for r in _read(
                    config,
                    auth_manager,
                    "sys_documentation",
                    f"name={p.table}^elementISEMPTY",
                    _DOC_FIELDS,
                    50,
                )
            }
            out["labels"] = {lang: stored.get(lang, "") for lang in wanted}
            off = {
                lang: {"requested": text, "actual": stored.get(lang, "")}
                for lang, text in wanted.items()
                if stored.get(lang) != text
            }
            if off:
                out["success"] = False
                out["labels_not_applied"] = off
        except Exception as e:
            out["labels"] = f"UNVERIFIED: re-read failed ({e})"
    out["update_set_capture"] = _table_capture(config, auth_manager, sys_id)

    if columns and out["success"]:
        done: List[Dict[str, Any]] = []
        for col in columns:
            cp = ManageDictionaryParams(
                action="create_field",
                table=p.table,
                confirm_column=f"{p.table}.{col['element']}",
                **col,
            )
            res = _create_field(config, auth_manager, cp)
            done.append(
                {
                    "element": col["element"],
                    "success": bool(res.get("success")),
                    **(
                        {}
                        if res.get("success")
                        else {
                            "message": res.get("message")
                            or res.get("form_layout_note")
                            or res.get("label_error")
                            or "see manage_dictionary(action='get') for this column"
                        }
                    ),
                }
            )
            if not res.get("success"):
                out["success"] = False
                out["columns_not_attempted"] = [
                    c["element"] for c in columns[len(done) :]  # noqa: E203
                ]
                break
        out["columns"] = done
    elif columns:
        out["columns_not_attempted"] = [c["element"] for c in columns]
    return out


def _shape_table(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {f: _s(row.get(f)) for f in _TABLE_FIELDS.split(",")}
    return {k: v for k, v in out.items() if v != ""}


@register_tool(
    "manage_dictionary",
    params=ManageDictionaryParams,
    description="Tables + columns (sys_db_object/sys_dictionary) + labels: create_table (with columns), get, create_field, set_label, update_field, delete_field. No type change.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_dictionary(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageDictionaryParams,
) -> Dict[str, Any]:
    action = {
        "get": _get,
        "create_field": _create_field,
        "set_label": _set_label,
        "update_field": _update_field,
        "delete_field": _delete_field,
        "create_table": _create_table,
    }[params.action]
    return action(config, auth_manager, params)
