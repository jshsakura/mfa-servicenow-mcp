"""Export records as importable ``<unload>`` XML to local disk.

Verified against a live instance (do NOT "simplify" back to a record-table
export — that path was tested and rejected):

  * ``<table>.do?XML`` / ``<table>_list.do?XML`` return an ``<xml>`` *field dump*
    (root ``<xml>``, no ``action="INSERT_OR_UPDATE"``). NOT importable. Dead end.
  * ``sys_update_xml`` (update-set snapshot) is *stale* — empty/old the moment a
    record is edited outside an active update set.
  * ``sys_update_version`` with ``state=current`` holds the CURRENT importable
    payload for every tracked record, rewritten on every save. Its ``<payload>``
    field is exactly ``<?xml…?><record_update table="…"><TABLE action=…>…`` —
    the importable unload fragment.

So we fetch ``sys_update_version_list.do?XML`` (state=current, filtered by
``nameIN <table>_<sys_id>,…``), pull each ``<payload>``, strip its prolog +
``<record_update>`` wrapper, and assemble one ``<unload>`` document written
straight to disk. This sidesteps three failure modes at once: stale snapshots,
context-budget truncation of large fields, and per-record round-trips.

Escaping note (correctness-critical): the HTTP response escapes the payload
once; ElementTree decodes it once on parse, so ``payload.text`` is already the
exact original payload string. Do NOT ``html.unescape`` it again — a real
``&lt;`` living inside a field value would be corrupted into ``<`` (verified: a
second unescape changes real payloads).

A record with NO current version (a data table such as m2m_connected_content,
which update sets do not track, or a record never customized) is taken from its
own table instead: ``<table>_list.do?UNL&sysparm_query=sys_idIN…``. Measured
live: ``?UNL`` (unlike ``?XML``) answers an importable ``<unload>`` with
``action="INSERT_OR_UPDATE"``, honours ``sys_idIN`` exactly, and returns an empty
``<unload/>`` for no match. It also DROPS a condition it cannot parse and returns
the whole table (174 rows for a bad field), so only ``sys_idIN`` of validated ids
is ever sent, and the rows that come back must be exactly the ones asked for.

Origin certificate: because this path is remote-only by construction, an XML it
writes is provably a live export — so it issues a sidecar recording the source
instance and every record's live version stamp (``utils/deploy_ledger``). That
certificate is what lets ``verify_deployment_xml`` refuse a hand-assembled file
later. The XML bytes themselves are never touched: the importable format above
is live-verified and not worth risking for an embedded comment, and a lost
sidecar fails safe (reads as unanchored -> re-export).
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

from pydantic import BaseModel, Field

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.atomic_io import atomic_write_bytes
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.deploy_ledger import record_xml_dir, write_origin
from servicenow_mcp.utils.registry import register_tool
from servicenow_mcp.utils.sync_anchor import field_sha

logger = logging.getLogger(__name__)

_TABLE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SYS_ID_RE = re.compile(r"^[0-9a-zA-Z_]{16,40}$")
# sys_update_version.name = "<table>_<sys_id>" for tracked records.
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*_[0-9a-zA-Z_.]{8,}$")
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RECORD_UPDATE_RE = re.compile(r"<record_update\b[^>]*>(.*)</record_update>\s*$", re.S)
_PROLOG_RE = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.S)


class ExportRecordXmlParams(BaseModel):
    table: Optional[str] = Field(
        default=None, description="Record table (e.g. sys_script, sp_widget). With sys_ids."
    )
    sys_ids: Optional[List[str]] = Field(
        default=None, description="sys_ids to export. Combined with table into update names."
    )
    names: Optional[List[str]] = Field(
        default=None, description="Advanced: raw <table>_<sys_id> names, for a cross-table file."
    )
    output_path: Optional[str] = Field(
        default=None, description="Exact .xml file to write. Overrides output_dir."
    )
    output_dir: Optional[str] = Field(
        default=None, description="Save dir (auto filename). Default: ./temp/<instance>/xml/"
    )


def _instance_name(config: ServerConfig) -> str:
    return (urlparse(config.instance_url).hostname or "instance").split(".")[0]


def _xml_dir(config: ServerConfig, output_dir: Optional[str]) -> Path:
    if output_dir:
        return Path(output_dir).expanduser().resolve()
    return Path.cwd() / "temp" / _instance_name(config) / "xml"


def _safe_name(name: str, fallback: str) -> str:
    base = Path((name or "").strip()).name
    cleaned = _INVALID_FILENAME_CHARS.sub("_", base).strip().strip(".")
    return cleaned or fallback


def _resolve_names(params: ExportRecordXmlParams) -> tuple[List[str], Optional[str]]:
    """Build the ordered, de-duplicated list of sys_update_version names to fetch."""
    names: List[str] = []
    if params.names:
        names.extend(n.strip() for n in params.names if n and n.strip())
    if params.sys_ids:
        table = (params.table or "").strip().lower()
        if not _TABLE_RE.match(table):
            return (
                [],
                f"table is required (and must be a valid table name) with sys_ids: '{params.table}'.",
            )
        for sid in params.sys_ids:
            sid = (sid or "").strip()
            if not sid:
                continue
            if not _SYS_ID_RE.match(sid):
                return [], f"Invalid sys_id '{sid}'."
            names.append(f"{table}_{sid}")
    # De-dup, preserve order.
    seen: set[str] = set()
    ordered: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            ordered.append(n)
    if not ordered:
        return [], "Provide table+sys_ids or names — nothing to export."
    bad = [n for n in ordered if not _NAME_RE.match(n)]
    if bad:
        return [], f"Invalid update name(s): {bad}. Expected '<table>_<sys_id>'."
    return ordered, None


def _payload_to_inner(payload_text: str) -> Optional[str]:
    """<?xml?><record_update ...><TABLE ...>…</record_update>  ->  the inner <TABLE …>…."""
    p = _PROLOG_RE.sub("", (payload_text or "").strip())
    m = _RECORD_UPDATE_RE.search(p)
    inner = (m.group(1) if m else p).strip()
    return inner or None


def _record_stamp(name: str, inner: str) -> Dict[str, Any]:
    """The live version stamp of one exported block, for the origin certificate.

    Table and sys_id come from the parsed block itself, never from splitting the
    ``<table>_<sys_id>`` name — table names contain underscores, so that split is
    ambiguous, while the block's own tag and ``<sys_id>`` are authoritative.

    Reading here is safe with respect to the no-double-unescape rule above: we
    parse *inner* to read field VALUES and never write them back into the export.
    """
    stamp: Dict[str, Any] = {"name": name, "payload_sha": field_sha(inner)}
    try:
        # Wrap: inner may hold sibling record elements (e.g. a field + its docs).
        frag = ET.fromstring(f"<_frag>{inner}</_frag>")
    except ET.ParseError:
        return stamp
    primary = next(iter(frag), None)
    if primary is None:
        return stamp
    stamp["table"] = primary.tag
    for field in ("sys_id", "sys_updated_on", "sys_updated_by", "sys_mod_count"):
        value = primary.findtext(field)
        if value is not None and value.strip():
            stamp[field] = value.strip()
    return stamp


_RECORD_NAME_RE = re.compile(r"^(?P<table>[a-z][a-z0-9_]*)_(?P<sys_id>[0-9a-f]{32})$")


def _record_export_url(instance_url: str, table: str, sys_ids: List[str]) -> str:
    query = "sys_idIN" + ",".join(sys_ids)
    return f"{instance_url}/{table}_list.do?UNL&sysparm_query={quote(query, safe='')}"


def _fetch_records(
    config: ServerConfig, auth_manager: AuthManager, table: str, sys_ids: List[str]
) -> Dict[str, Any]:
    """``{"found": {name: inner}}`` read from the records themselves, or ``{"failure": ...}``.

    Each block is cut from the response text as sent (the no-double-unescape rule
    above holds here too: nothing is re-serialized), and parsed only to read its
    sys_id.
    """
    url = _record_export_url(config.instance_url, table, sys_ids)
    try:
        resp = auth_manager.make_request("GET", url, timeout=180)
    except Exception as exc:  # noqa: BLE001 — surfaced in the result
        return {"failure": {"success": False, "message": f"Record export of {table} failed: {exc}"}}
    if resp.status_code >= 400:
        return {
            "failure": {
                "success": False,
                "status_code": resp.status_code,
                "message": f"Record export of {table} failed ({resp.status_code}).",
            }
        }
    text = (resp.content or b"").decode("utf-8", errors="replace")
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return {
            "failure": {
                "success": False,
                "message": f"Record export of {table} was not parseable XML.",
                "preview": text[:240],
            }
        }
    if root.tag != "unload":
        return {
            "failure": {
                "success": False,
                "message": f"Record export of {table}: unexpected root <{root.tag}>.",
                "preview": text[:240],
            }
        }
    opener = re.compile(rf"<{re.escape(table)}\s+action=")
    starts = [m.start() for m in opener.finditer(text)]
    end = text.rfind("</unload>")
    found: Dict[str, str] = {}
    returned: List[str] = []
    for i, start in enumerate(starts):
        block = text[start : starts[i + 1] if i + 1 < len(starts) else end].strip()
        try:
            frag = ET.fromstring(f"<_frag>{block}</_frag>")
        except ET.ParseError:
            return {"failure": {"success": False, "message": f"A {table} block did not parse."}}
        primary = next(iter(frag), None)
        sys_id = (primary.findtext("sys_id") if primary is not None else "") or ""
        returned.append(sys_id.strip())
        found[f"{table}_{sys_id.strip()}"] = block
    unexpected = sorted(set(returned) - set(sys_ids))
    if unexpected or len(returned) != len(set(returned)):
        # The filter was not applied as sent: never write a file of rows nobody named.
        return {
            "failure": {
                "success": False,
                "message": (
                    f"Record export of {table} returned rows that were not asked for "
                    f"({len(unexpected)} unexpected of {len(returned)}); the filter was not "
                    "applied as sent. Nothing was written."
                ),
            }
        }
    return {"found": found}


# Below the measured ~8 KB request-line limit, with room for the host part.
_URL_BUDGET = 6000
# sys_idIN of 33 chars an id stays under the budget at this size.
_RECORD_BATCH = 150


def _export_url(instance_url: str, names: List[str]) -> str:
    query = "state=current^nameIN" + ",".join(names)
    return (
        f"{instance_url}/sys_update_version_list.do?XML" f"&sysparm_query={quote(query, safe='')}"
    )


def _batches(instance_url: str, names: List[str]) -> List[List[str]]:
    """Split names so every export URL stays under ``_URL_BUDGET``."""
    out: List[List[str]] = []
    cur: List[str] = []
    for n in names:
        if cur and len(_export_url(instance_url, cur + [n])) > _URL_BUDGET:
            out.append(cur)
            cur = []
        cur.append(n)
    if cur:
        out.append(cur)
    return out


def _fetch_current(
    config: ServerConfig, auth_manager: AuthManager, names: List[str]
) -> Dict[str, Any]:
    """``{"found": {name: inner}}`` for one batch, or ``{"failure": result}``."""
    url = _export_url(config.instance_url, names)
    try:
        resp = auth_manager.make_request("GET", url, timeout=180)
    except Exception as exc:  # noqa: BLE001 — surfaced in the result
        return {"failure": {"success": False, "message": f"XML export request failed: {exc}"}}

    if resp.status_code >= 400:
        return {
            "failure": {
                "success": False,
                "status_code": resp.status_code,
                "message": f"XML export failed ({resp.status_code}).",
            }
        }

    content = resp.content or b""
    head = content[:240].decode("utf-8", errors="replace")
    looks_html = "<html" in head.lower() or "<!doctype html" in head.lower()
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        hint = " (looks like an HTML/login page — re-auth and retry.)" if looks_html else ""
        return {
            "failure": {
                "success": False,
                "message": f"Response was not parseable XML{hint}.",
                "preview": head,
            }
        }
    # Parsed, but the export dump must be rooted at <xml>. An <html> root (or any
    # other) means an auth/login redirect or an error page slipped through.
    if root.tag.lower() != "xml":
        hint = (
            " — looks like an HTML/login page; re-auth and retry."
            if looks_html or root.tag.lower() == "html"
            else ""
        )
        return {
            "failure": {
                "success": False,
                "message": f"Unexpected response root <{root.tag}>{hint}",
                "preview": head,
            }
        }

    # Collect current payloads, keyed by name (state=current is unique per name).
    found: Dict[str, str] = {}
    for row in root.iter("sys_update_version"):
        nm = (row.findtext("name") or "").strip()
        payload = row.findtext("payload")  # already entity-decoded once by ET
        if not nm or nm in found or payload is None:
            continue
        inner = _payload_to_inner(payload)
        if inner:
            found[nm] = inner
    return {"found": found}


@register_tool(
    "export_record_xml",
    params=ExportRecordXmlParams,
    description=(
        "Build deploy XML from the LIVE server — the only legal source. Issues an origin cert. "
        "Data-table rows too. Read saved_path. A catalog: names from manage_catalog "
        "collect_structure."
    ),
    serialization="raw_dict",
    return_type=dict,
)
def export_record_xml(
    config: ServerConfig, auth_manager: AuthManager, params: ExportRecordXmlParams
) -> Dict[str, Any]:
    names, err = _resolve_names(params)
    if err:
        return {"success": False, "message": err}

    # One GET per batch: the instance answers 414 URI Too Long past ~8 KB of
    # URL (measured: 7746 chars OK, 8256 refused), i.e. ~150 names. A catalog
    # move is hundreds, so the names are split and the payloads merged into ONE
    # <unload>; a batch that fails fails the whole export, never a partial file.
    found: Dict[str, str] = {}
    for batch in _batches(config.instance_url, names):
        got = _fetch_current(config, auth_manager, batch)
        if "failure" in got:
            failure = got["failure"]
            if len(names) > len(batch):
                failure["message"] += f" (batch of {len(batch)} of {len(names)} names)"
            return failure
        for nm, inner in got["found"].items():
            found.setdefault(nm, inner)

    # No current version: take those from their own tables (data tables are never
    # versioned). Only names that end in a real sys_id can be read this way.
    from_records: List[str] = []
    by_table: Dict[str, List[str]] = {}
    for n in names:
        m = _RECORD_NAME_RE.match(n) if n not in found else None
        if m:
            by_table.setdefault(m.group("table"), []).append(m.group("sys_id"))
    for table, ids in by_table.items():
        for start in range(0, len(ids), _RECORD_BATCH):
            got = _fetch_records(config, auth_manager, table, ids[start : start + _RECORD_BATCH])
            if "failure" in got:
                return got["failure"]
            for nm, inner in got["found"].items():
                if nm not in found:
                    found[nm] = inner
                    from_records.append(nm)

    missing = [n for n in names if n not in found]
    if not found:
        return {
            "success": False,
            "requested": names,
            "missing": missing,
            "message": (
                "No requested record was found: no current version, and no live record "
                "with that sys_id (absent, or hidden from this account by ACL)."
            ),
        }

    # Assemble one <unload> in the requested order (found ones only).
    unload_date = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    blocks = [found[n] for n in names if n in found]
    unload = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<unload unload_date="{unload_date}">\n' + "\n".join(blocks) + "\n</unload>\n"
    ).encode("utf-8")

    if params.output_path:
        out_path = Path(params.output_path).expanduser().resolve()
    else:
        out_dir = _xml_dir(config, params.output_dir)
        stem = names[0] if len(found) == 1 else f"export_{len(found)}records"
        out_path = out_dir / _safe_name(f"{stem}.xml", fallback="export.xml")

    try:
        atomic_write_bytes(out_path, unload)
    except Exception as exc:  # noqa: BLE001 — surfaced in the result
        return {"success": False, "message": f"Failed to write to disk: {exc}"}

    # Issue the origin certificate: this file provably came from a live export,
    # and verify_deployment_xml refuses any deploy XML that lacks one.
    stamps = [_record_stamp(n, found[n]) for n in names if n in found]
    sidecar = write_origin(
        out_path,
        source_instance=_instance_name(config),
        source_instance_url=config.instance_url,
        records=stamps,
    )
    record_xml_dir(out_path.parent)

    result: Dict[str, Any] = {
        "success": True,
        "saved_path": str(out_path),
        "record_count": len(found),
        "size_bytes": len(unload),
        "message": (
            f"Exported {len(found)} record(s) → {out_path} ({len(unload)} bytes), "
            "importable <unload>. Read the file to use for import."
        ),
    }
    if sidecar:
        result["origin_certificate"] = str(sidecar)
        result["next"] = (
            "Before importing: verify_deployment_xml(xml_path=saved_path, "
            "mode='preflight'). After importing, mode='postflight' against the "
            "target — an unverified import stays flagged on sn_health."
        )
    else:
        result["warning_origin"] = (
            "Could not write the origin certificate — this file will read as "
            "unanchored. Re-export to a writable directory before deploying."
        )
    if from_records:
        result["from_live_records"] = {
            "count": len(from_records),
            "names": from_records,
            "note": (
                "No update-set version exists for these (a data table update sets do not "
                "track, or a record never customized), so each was exported from the live "
                "record itself. verify_deployment_xml checks them the same way."
            ),
        }
    if missing:
        result["missing"] = missing
        result["warning"] = (
            f"{len(missing)} requested record(s) were not found, neither as a current "
            f"version nor as a live record (absent, or hidden by ACL): {missing}"
        )
    return result
