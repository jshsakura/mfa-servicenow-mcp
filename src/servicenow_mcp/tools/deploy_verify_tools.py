"""Verify a deployment XML against the live server — before and after import.

The gap this closes: ``update_remote_from_local`` enforces a live comparison
before it overwrites anything, but the XML deployment path had no equivalent.
An ``<unload>`` file could be hand-assembled from stale local copies, mailed on,
and recorded as deployed — with nothing anywhere able to answer either question
that matters:

  * *preflight* — is this file still what the live server holds? An XML captured
    before someone else's same-day edit will REVERT that edit on import. This is
    the check whose absence let a set of day-old XMLs get shipped as current.
  * *postflight* — did the import actually land? "Recorded as deployed, never
    imported" is invisible without asking the target directly.

Both are one question — "does the live record match this file?" — asked against
the instance that happens to be active. Run it while the SOURCE instance is
active to test the file's freshness; run it against the TARGET to see whether the
import landed. There is no cross-instance mode here on purpose: a registered tool
gets one instance's config, and reading the active one twice is clearer than
half-implementing ``compare_instances``.

Origin first: a file with no certificate from ``export_record_xml`` is not
provably a live export, and that is reported as ``unanchored`` before any network
call. ``allow_unanchored=True`` is a second approval, not an env switch — it
proceeds using the stamps embedded in the XML and brands the result
``origin_unverified``.
"""

import json
import logging
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.deploy_ledger import (
    INTACT,
    check_file_integrity,
    later_exports,
    read_origin,
    record_applied,
)
from servicenow_mcp.utils.registry import register_tool
from servicenow_mcp.utils.sync_anchor import normalize_for_hash

logger = logging.getLogger(__name__)

# Fields whose value legitimately differs between a captured export and a live
# record without meaning the CONTENT differs: audit stamps, update-set
# bookkeeping, and the per-instance packaging/domain columns. Comparing these
# would make every record read as changed.
VOLATILE_FIELDS = frozenset(
    {
        "sys_updated_on",
        "sys_updated_by",
        "sys_mod_count",
        "sys_created_on",
        "sys_created_by",
        "sys_update_name",
        "sys_customer_update",
        "sys_replace_on_upgrade",
        "sys_policy",
        "sys_scope",
        "sys_package",
        "sys_domain",
        "sys_domain_path",
    }
)

# Audit columns fetched alongside the compared fields, to date the live side.
_AUDIT_FIELDS = ("sys_updated_on", "sys_updated_by", "sys_mod_count")

# Work ceilings. Both are reported when they bite — a silent cap on a
# verification tool would read as "all clear" while covering only part of a file.
# 1000, not 50: a catalog move is a few hundred records, and a cap below that
# made every such file "not deployable" before a single record was compared.
_MAX_RECORDS = 1000
# Past this many records only the ones that need attention are listed; the
# matches are still counted (bulk never enters context).
_LIST_ALL_UP_TO = 50
# Live reads per request: one read was capped at 200 rows and past ~230 ids the
# URL itself is refused (414, measured), so ids are read in chunks.
_LIVE_CHUNK = 100
# sysparm_fields per request. Ids (100 x 33 chars) plus this stays far below the
# measured ~8 KB request-line limit; a wider record is read in several passes.
# Every field is compared — a cap here once left the tail (script, template, ...)
# unread and called the record a match.
_FIELDS_BUDGET = 1500
# Marks a live row assembled from passes that do not describe one version.
_TORN = "__read_torn__"

# Verdicts (one neutral vocabulary for both modes; the mode picks the wording).
MATCH = "match"  # live equals the file
LIVE_NEWER = "live_newer"  # differs AND live moved after the export -> import reverts
DIFFERS = "differs"  # differs, live not provably newer
MISSING = "missing"  # no such record on this instance
UNKNOWN = "unknown"  # could not be compared (unparseable block)
# postflight only: live differs from this file but equals a LATER certified
# export of the same record, so this file's change was replaced, not lost.
SUPERSEDED = "superseded"

_BOOL_TRUE = frozenset({"true", "1"})
_BOOL_FALSE = frozenset({"false", "0"})


# A listing past this many bytes is withheld: 582 "missing" rows of one postflight
# measured 77 KB, too big to return, and every row said the same thing.
_LIST_BYTES = 20_000


def _withhold_long_listing(
    out: Dict[str, Any], results: List[Dict[str, Any]], path: Path, params: Any
) -> None:
    """Replace an over-budget record list with per-table counts and calls that fit."""
    listed = out.get("records") or []
    size = len(json.dumps(listed, ensure_ascii=False))
    if size <= _LIST_BYTES:
        return
    by_table: Dict[str, Dict[str, int]] = {}
    table_bytes: Dict[str, int] = {}
    for r in listed:
        verdicts = by_table.setdefault(r["table"], {})
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
        table_bytes[r["table"]] = table_bytes.get(r["table"], 0) + len(
            json.dumps(r, ensure_ascii=False)
        )
    out.pop("records", None)
    out["records_withheld"] = {"count": len(listed), "bytes": size, "budget_bytes": _LIST_BYTES}
    out["listed_by_table"] = by_table
    fits = sorted(
        (t for t, b in table_bytes.items() if b <= _LIST_BYTES and t != params.table),
        key=lambda t: -sum(by_table[t].values()),
    )
    if fits:
        out["ask_instead"] = [
            f"verify_deployment_xml(xml_path='{path}', mode='{params.mode}', table='{t}')"
            for t in fits[:5]
        ]
    else:
        out["ask_instead_note"] = (
            "Each table's listing alone is over budget; counts and listed_by_table are "
            "the whole answer this call can give."
        )


class VerifyDeploymentXmlParams(BaseModel):
    xml_path: str = Field(..., description="Deploy .xml built by export_record_xml")
    mode: Literal["preflight", "postflight"] = Field(
        default="preflight", description="preflight: before import. postflight: after import."
    )
    allow_unanchored: bool = Field(
        default=False,
        description="Second approval: verify an XML with no origin cert, or one edited since export",
    )
    show_fields: bool = Field(
        default=True, description="List differing field NAMES per record (never bodies)"
    )
    table: Optional[str] = Field(
        default=None, description="List only this table's records; counts stay whole"
    )


def _values_equal(xml_value: str, live_value: Any) -> bool:
    """EOL-insensitive value equality, with boolean spellings treated as equal.

    Uses the same normalized basis as the sync anchor so a script stored CRLF on
    one instance and LF on another never reads as a difference. Booleans are
    folded because the unload XML and the Table API do not agree on spelling
    ('true' vs '1'), and a spelling mismatch is not a deployment problem.
    """
    left = normalize_for_hash(xml_value if isinstance(xml_value, str) else "")
    right = normalize_for_hash(live_value if isinstance(live_value, str) else "")
    if left == right:
        return True
    low_left, low_right = left.strip().lower(), right.strip().lower()
    if low_left in _BOOL_TRUE and low_right in _BOOL_TRUE:
        return True
    if low_left in _BOOL_FALSE and low_right in _BOOL_FALSE:
        return True
    return False


def _parse_unload(path: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Read an <unload> file into per-record {table, sys_id, fields}.

    Accepts a bare <record_update> root too — a hand-built file often is one, and
    this tool exists precisely to look at files it did not write.
    """
    try:
        root = ET.fromstring(path.read_bytes())
    except (OSError, ET.ParseError) as exc:
        return [], f"Could not parse {path}: {exc}"
    # A single-record file is a bare <record_update>; both roots hold the record
    # blocks as direct children, so they read the same way from here.
    if root.tag.lower() not in ("unload", "record_update"):
        return [], f"Not a deploy XML: root is <{root.tag}>, expected <unload>."
    blocks = list(root)

    records: List[Dict[str, Any]] = []
    for block in blocks:
        # A <record_update> wrapper can appear per record inside <unload>.
        if block.tag.lower() == "record_update":
            inner = next(iter(block), None)
            if inner is None:
                continue
            block = inner
        if (block.get("action") or "").lower() == "delete_multiple":
            # A real export carries these: "clear this record's child rows
            # (translations, prices) before the insert". An instruction, not a
            # record, so there is nothing on the server to compare it with.
            records.append({"directive": True, "table": block.tag})
            continue
        fields: Dict[str, str] = {}
        for child in block:
            if child.tag in VOLATILE_FIELDS:
                continue
            fields[child.tag] = child.text or ""
        record: Dict[str, Any] = {
            "table": block.tag,
            "sys_id": (block.findtext("sys_id") or "").strip(),
            "fields": fields,
            "xml_version": (block.findtext("sys_updated_on") or "").strip(),
            "xml_mod_count": (block.findtext("sys_mod_count") or "").strip(),
        }
        if (block.get("action") or "").lower() == "delete":
            # The export of a deleted record: importing it DELETES the record,
            # so "absent" is its landed state, not a record gone missing.
            record["delete"] = True
        records.append(record)
    if not records:
        return [], f"No record blocks found in {path}."
    return records, None


def _fetch_live(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    sys_ids: List[str],
    fields: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Live rows for *sys_ids*, keyed by sys_id. Deliberately cache-bypassing.

    sn_query_page caches for 30s. A verification that answered from cache is the
    exact failure this tool exists to prevent — "confirmed deployed" from a read
    taken before the import. So the table's cache entries are dropped first.
    """
    from servicenow_mcp.tools.sn_api import invalidate_query_cache, sn_query_page

    invalidate_query_cache(table=table)
    out: Dict[str, Dict[str, Any]] = {}
    groups = _field_groups(fields)
    seen: Dict[str, int] = {}
    for start in range(0, len(sys_ids), _LIVE_CHUNK):
        chunk = sys_ids[start : start + _LIVE_CHUNK]
        for group in groups:
            rows, _total = sn_query_page(
                config,
                auth_manager,
                table=table,
                query="sys_idIN" + ",".join(chunk),
                fields=",".join(group),
                limit=max(len(chunk), 1),
                offset=0,
                display_value=False,
                no_count=True,
                fail_silently=False,
            )
            for row in rows:
                key = str(row.get("sys_id") or "").strip()
                if not key:
                    continue
                seen[key] = seen.get(key, 0) + 1
                merged = out.setdefault(key, {})
                # Every pass carries the audit stamps. A save between passes
                # leaves old fields beside new ones under the NEW stamp — a row
                # nobody ever had, which would compare as current.
                if any(
                    stamp in merged and str(merged[stamp]) != str(row.get(stamp))
                    for stamp in _AUDIT_FIELDS
                ):
                    merged[_TORN] = "the record was saved between the passes of this read"
                merged.update({k: v for k, v in row.items() if k != _TORN})
    for key, count in seen.items():
        if count < len(groups):
            # A pass that did not return the row leaves its fields unread, and an
            # unread field would compare as "" — equal to any empty value.
            out[key][_TORN] = "not every pass of this read returned the record"
    return out


def _field_groups(fields: List[str]) -> List[List[str]]:
    """Split the compared fields into sysparm_fields lists under the budget.

    Each group carries sys_id (to merge rows) and the audit stamps (so every pass
    dates the same live row).
    """
    base = ["sys_id", *_AUDIT_FIELDS]
    rest = [f for f in dict.fromkeys(fields) if f not in base]
    groups: List[List[str]] = []
    current = list(base)
    for name in rest:
        if len(",".join([*current, name])) > _FIELDS_BUDGET and len(current) > len(base):
            groups.append(current)
            current = list(base)
        current.append(name)
    groups.append(current)
    return groups


def _differs_only_by_cr(xml_value: str, live_value: Any) -> bool:
    """The live body equals the file once its carriage returns are dropped.

    ServiceNow drops CR when it writes a record's update payload
    (sys_update_version — read live through the Table API and through .do?XML,
    both without it), so an export can never carry one: a body whose line breaks
    are bare CRs (the widget editor's default link/client_script skeleton) comes
    out with those breaks gone. Importing such a file changes nothing but CRs.
    Proven per field by exact comparison, not assumed.
    """
    if not isinstance(xml_value, str) or not isinstance(live_value, str):
        return False
    if "\r" not in live_value:
        return False
    return xml_value.replace("\r", "") == live_value.replace("\r", "")


def _compare(record: Dict[str, Any], live: Optional[Dict[str, Any]], show_fields: bool) -> Dict:
    """One record's verdict against its live row."""
    result: Dict[str, Any] = {
        "table": record["table"],
        "sys_id": record["sys_id"],
        "xml_version": record.get("xml_version") or None,
    }
    if not record["sys_id"]:
        result["verdict"] = UNKNOWN
        result["note"] = "Block has no <sys_id> — cannot be matched to a live record."
        return result
    if live is not None and live.get(_TORN):
        result["verdict"] = UNKNOWN
        result["note"] = f"Not compared: {live[_TORN]}. Verify again."
        return result
    if record.get("delete"):
        return _compare_delete(record, live, result)
    if live is None:
        result["verdict"] = MISSING
        result["note"] = "No such record on the active instance."
        return result

    live_version = str(live.get("sys_updated_on") or "").strip()
    result["live_version"] = live_version or None
    result["live_updated_by"] = str(live.get("sys_updated_by") or "").strip() or None

    differing: List[str] = []
    cr_only: List[str] = []
    for name, value in record["fields"].items():
        if name == "sys_id" or _values_equal(value, live.get(name)):
            continue
        (cr_only if _differs_only_by_cr(value, live.get(name)) else differing).append(name)
    if cr_only:
        # Said, not hidden: these fields are NOT byte-equal. The import would
        # strip their CRs, which is all that differs.
        result["cr_only_fields"] = sorted(cr_only)[:25]
        result["cr_only_note"] = (
            "Differ only by carriage returns: ServiceNow drops CR from a record's update "
            "payload, so no export can carry it. The import removes those CRs and nothing "
            "else in these fields."
        )
    if not differing:
        result["verdict"] = MATCH
        return result
    if not live_version:
        # The live stamp did not come back (ACL, unreadable column). "Differs, not
        # newer" would be a claim about a date nobody read; it may be newer work.
        result["verdict"] = UNKNOWN
        result["differing_field_count"] = len(differing)
        result["note"] = (
            "Differs, and the live sys_updated_on could not be read, so it cannot be "
            "ruled out that the live record is newer than this file."
        )
        return result

    # Both stamps are ServiceNow's "YYYY-MM-DD HH:MM:SS" UTC — lexicographic
    # comparison is chronological, so no parsing is needed (or wanted: a parse
    # failure here would silently downgrade the strongest signal we have).
    xml_version = record.get("xml_version") or ""
    result["verdict"] = LIVE_NEWER if live_version and live_version > xml_version else DIFFERS
    result["differing_field_count"] = len(differing)
    if show_fields:
        result["differing_fields"] = sorted(differing)[:25]
    return result


def _compare_delete(
    record: Dict[str, Any], live: Optional[Dict[str, Any]], result: Dict[str, Any]
) -> Dict[str, Any]:
    """A DELETE block: absent is the state it lands in; present is still to delete."""
    result["action"] = "delete"
    if live is None:
        result["verdict"] = MATCH
        # Said as read: absent to THIS session. A row ACL or before-query rule
        # hides a record the same way a delete removes it.
        result["note"] = (
            "Absent here (deleted, or not visible to this session), which is what "
            "this DELETE leaves behind."
        )
        return result
    live_version = str(live.get("sys_updated_on") or "").strip()
    result["live_version"] = live_version or None
    result["live_updated_by"] = str(live.get("sys_updated_by") or "").strip() or None
    xml_version = record.get("xml_version") or ""
    if not live_version:
        result["verdict"] = UNKNOWN
        result["note"] = "Present, and its live sys_updated_on could not be read."
    elif live_version > xml_version:
        result["verdict"] = LIVE_NEWER
        result["note"] = (
            "Present and edited after this delete was captured; importing deletes that work."
        )
    else:
        result["verdict"] = DIFFERS
        result["note"] = "Present here; importing this XML deletes it."
    return result


def _mark_superseded(
    path: Path,
    exported_at: str,
    source_instance: str,
    records: List[Dict[str, Any]],
    results: List[Dict[str, Any]],
    live_by_table: Dict[str, Dict[str, Dict[str, Any]]],
) -> None:
    """Re-verdict a non-matching record as SUPERSEDED when live equals a later export.

    Proven by content, not by stamps: the later file's block for the same record
    is compared field by field against the same live row. Only a strictly later
    export counts, and any doubt (unreadable file, field not fetched) leaves the
    record not_applied.
    """
    pending = [
        i
        for i, r in enumerate(results)
        if r["verdict"] in (LIVE_NEWER, DIFFERS) and records[i]["sys_id"]
    ]
    if not pending or not source_instance:
        return
    for later in later_exports(path, exported_at):
        # Only a later export from the SAME source replaces this one. A backup
        # taken from the target is a later file too, and live always equals it
        # — it would settle a file that never landed.
        later_origin = read_origin(later) or {}
        if str(later_origin.get("source_instance") or "") != source_instance:
            continue
        # A later file edited since its export is not a later export.
        if check_file_integrity(later, later_origin)["state"] != INTACT:
            continue
        later_records, err = _parse_unload(later)
        if err:
            continue
        by_key = {(r["table"], r["sys_id"]): r for r in later_records if not r.get("directive")}
        for i in list(pending):
            rec = records[i]
            block = by_key.get((rec["table"], rec["sys_id"]))
            live = live_by_table.get(rec["table"], {}).get(rec["sys_id"])
            if block is None or live is None:
                continue
            # A field this read did not fetch is unread, not equal: live.get()
            # would give None and score it the same as an empty value.
            if any(name not in live for name in block["fields"] if name != "sys_id"):
                continue
            if _compare(block, live, False)["verdict"] == MATCH:
                results[i]["verdict"] = SUPERSEDED
                results[i]["superseded_by"] = str(later)
                pending.remove(i)
        if not pending:
            return


@register_tool(
    "verify_deployment_xml",
    params=VerifyDeploymentXmlParams,
    description="Compare a deploy XML to the live server. preflight=would it revert work, postflight=did it land.",
    serialization="raw_dict",
    return_type=dict,
)
def verify_deployment_xml(
    config: ServerConfig, auth_manager: AuthManager, params: VerifyDeploymentXmlParams
) -> Dict[str, Any]:
    path = Path(params.xml_path).expanduser().resolve()
    if not path.is_file():
        return {"success": False, "message": f"No such file: {path}"}

    instance = (urlparse(config.instance_url).hostname or "instance").split(".")[0]
    origin = read_origin(path)
    if origin is None and not params.allow_unanchored:
        return {
            "success": False,
            "verdict": "unanchored",
            "xml_path": str(path),
            "message": (
                "This XML carries no origin certificate, so it is NOT provably a "
                "live export — a hand-assembled file looks identical to a real "
                "one. Rebuild it with export_record_xml (reads the live server), "
                "or pass allow_unanchored=true to verify it anyway using only the "
                "stamps inside the file."
            ),
        }

    # A certificate proves where the file came FROM, not that it is still what
    # came. An export edited in place kept its certificate and passed as live
    # work, so the content is checked against it before anything else is said.
    integrity: Optional[Dict[str, Any]] = None
    if origin is not None:
        integrity = check_file_integrity(path, origin)
        if integrity["state"] != INTACT:
            if not params.allow_unanchored:
                return {
                    "success": False,
                    "verdict": integrity["state"],
                    "xml_path": str(path),
                    "message": (
                        f"This XML does not match its origin certificate "
                        f"({integrity['reason']}), so it is NOT provably the live "
                        "export it claims to be. Re-export it with export_record_xml; "
                        "never edit a deploy XML. To verify it anyway using only the "
                        "stamps inside the file, pass allow_unanchored=true."
                    ),
                }
            # Second approval given: verify it as the unanchored file it now is.
            # Its certificate vouches for nothing here, and is not written to.
            origin = None

    records, err = _parse_unload(path)
    if err:
        return {"success": False, "xml_path": str(path), "message": err}
    directives: Dict[str, int] = {}
    for r in records:
        if r.get("directive"):
            directives[r["table"]] = directives.get(r["table"], 0) + 1
    records = [r for r in records if not r.get("directive")]
    if not records:
        return {
            "success": False,
            "xml_path": str(path),
            "message": f"No record blocks in {path}: only delete_multiple directives.",
        }

    dropped = max(0, len(records) - _MAX_RECORDS)
    records = records[:_MAX_RECORDS]

    by_table: Dict[str, List[str]] = {}
    for record in records:
        if record["sys_id"]:
            by_table.setdefault(record["table"], []).append(record["sys_id"])

    live_by_table: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for table, sys_ids in by_table.items():
        compared_fields = sorted(
            {name for r in records if r["table"] == table for name in r["fields"]}
        )
        try:
            live_by_table[table] = _fetch_live(
                config, auth_manager, table, sys_ids, compared_fields
            )
        except Exception as exc:  # noqa: BLE001 — surfaced in the result
            return {
                "success": False,
                "xml_path": str(path),
                "message": f"Live read of '{table}' failed: {exc}",
            }

    results = [
        _compare(
            record, live_by_table.get(record["table"], {}).get(record["sys_id"]), params.show_fields
        )
        for record in records
    ]

    if params.mode == "postflight" and origin:
        _mark_superseded(
            path,
            str(origin.get("exported_at") or ""),
            str(origin.get("source_instance") or ""),
            records,
            results,
            live_by_table,
        )

    counts: Dict[str, int] = {}
    for item in results:
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1

    matched = counts.get(MATCH, 0)
    out: Dict[str, Any] = {
        "success": True,
        "mode": params.mode,
        "xml_path": str(path),
        "instance": instance,
        "record_count": len(results),
        "counts": counts,
        "records": results,
    }
    if directives:
        out["directives"] = {
            "delete_multiple": directives,
            "note": "Child-row clean-up instructions the export carries; not records, not compared.",
        }
    if len(results) > _LIST_ALL_UP_TO:
        out["records"] = [r for r in results if r["verdict"] != MATCH]
        out["records_listed"] = "non-matching only; matches are in counts"
    if params.table:
        out["records"] = [r for r in out["records"] if r["table"] == params.table]
        if not any(r["table"] == params.table for r in results):
            out["table_note"] = (
                f"No '{params.table}' record in this file; tables here: "
                + ", ".join(sorted({r["table"] for r in results}))
            )
        out["records_listed"] = f"{params.table} only" + (
            "; non-matching only" if len(results) > _LIST_ALL_UP_TO else ""
        )
    _withhold_long_listing(out, results, path, params)
    if origin:
        out["origin"] = {
            "source_instance": origin.get("source_instance"),
            "exported_at": origin.get("exported_at"),
            "records": len(origin.get("records") or []),
        }
        if origin.get("source_instance") and origin["source_instance"] != instance:
            out["origin"]["note"] = (
                f"Exported from '{origin['source_instance']}', comparing against "
                f"'{instance}' — expected for a postflight, suspicious for a "
                "freshness preflight."
            )
        out["integrity"] = INTACT
    else:
        out["origin_unverified"] = True
        out["origin_warning"] = (
            "No origin certificate: this file is not provably a live export. "
            "Verdicts below rest on stamps inside the file itself."
        )
        if integrity is not None:
            out["integrity"] = integrity["state"]
            out["origin_warning"] = (
                f"Edited since export ({integrity['reason']}): its certificate no "
                "longer vouches for it. Verdicts below rest on stamps inside the file."
            )
    if dropped:
        out["records_not_checked"] = dropped
        out["truncation_warning"] = (
            f"Only the first {_MAX_RECORDS} of {len(results) + dropped} records "
            "were checked. Split the file to verify the rest."
        )

    if params.mode == "preflight":
        blocking = counts.get(LIVE_NEWER, 0)
        uncompared = counts.get(UNKNOWN, 0)
        # Against its own (certified, intact) source, MISSING is not a target that
        # lags: the record was deleted — or is hidden from this session — since
        # the export, and importing would bring it back.
        on_source = origin is not None and origin.get("source_instance") == instance
        gone_from_source = counts.get(MISSING, 0) if on_source else 0
        # An uncompared record cannot be cleared of reverting newer work, so it
        # blocks like one that does — never an "all match" over it.
        out["deployable"] = (
            blocking == 0 and uncompared == 0 and gone_from_source == 0 and not dropped
        )
        if blocking:
            out["message"] = (
                f"DO NOT IMPORT. {blocking} record(s) moved on '{instance}' after "
                "this XML was captured — importing reverts that work. Re-export "
                "with export_record_xml and rebuild the deployment."
            )
        elif gone_from_source:
            out["message"] = (
                f"DO NOT IMPORT. {gone_from_source} record(s) in this XML no longer "
                f"exist on its source '{instance}' (or this session cannot read them): "
                "deleted since the export, importing brings them back on the target. "
                "Re-export with export_record_xml and rebuild the deployment."
            )
        elif on_source and counts.get(DIFFERS, 0):
            # Not "a target that lags" — this IS the source. The file is intact
            # (certificate checked) and the live stamp has not moved, so nobody
            # edited either side; what differs is how a field reads back.
            out["message"] = (
                f"{matched} record(s) match their source '{instance}'; "
                f"{counts.get(DIFFERS, 0)} read back differently although the file is "
                "intact and the live stamp has not moved. Check differing_fields "
                "before importing."
            )
        elif counts.get(DIFFERS, 0) or counts.get(MISSING, 0):
            out["message"] = (
                f"{matched} record(s) already match; "
                f"{counts.get(DIFFERS, 0)} differ and {counts.get(MISSING, 0)} are "
                "absent here. Expected against a target that lags — verify against "
                "the SOURCE instance to test the file's freshness."
            )
        elif uncompared:
            out["message"] = (
                f"NOT VERIFIED: {uncompared} record block(s) could not be compared "
                f"(see records, verdict '{UNKNOWN}'); {matched} match. Fix or re-export "
                "before importing."
            )
        else:
            out["message"] = f"All {matched} record(s) match the live server on '{instance}'."
    else:
        superseded = counts.get(SUPERSEDED, 0)
        not_applied = len(results) - matched - superseded
        out["applied"] = matched
        out["not_applied"] = not_applied
        if superseded:
            out["superseded"] = superseded
        if not_applied:
            out["message"] = (
                f"NOT fully applied on '{instance}': {matched}/{len(results)} "
                "record(s) match this XML. The remainder never landed (or landed "
                "and was changed since). Do not record this deployment as done."
            )
        elif superseded:
            out["message"] = (
                f"Settled on '{instance}': {matched} record(s) match this XML and "
                f"{superseded} were replaced by a later export that is live "
                "(see superseded_by). Nothing from this file is missing."
            )
        else:
            out["message"] = f"Confirmed: all {matched} record(s) on '{instance}' match this XML."
        if origin:
            record_applied(
                path,
                instance=instance,
                records_applied=matched,
                records_total=len(results) + dropped,
                records_superseded=superseded,
            )
    return out
