"""Origin ledger for deployment XML: proof that a file came from a live export.

An importable ``<unload>`` file is just text on disk. Anyone can hand-assemble
one in an editor, and a hand-built file is indistinguishable from a live export
by inspection. That is the failure this module exists to make impossible to
miss: an XML set was assembled from stale local copies, nobody could tell it
apart from a real export, and importing it would have reverted two developers'
same-day work on the target.

``export_record_xml`` is remote-only by construction — it reads the live
``sys_update_version`` payload and has no local-file path at all. What it cannot
do is make itself mandatory: the server does not sit between a user and their
text editor, so there is no chokepoint to gate. Instead it ISSUES a certificate
next to every file it writes — the source instance, the export time, and the
live version stamp of every record captured. A file with no certificate is not a
live export, and ``verify_deployment_xml`` refuses it.

Deliberately sidecar-only: the XML bytes are never touched. The importable
format is verified against a real instance (see ``xml_export_tools``) and is not
worth risking for an embedded provenance comment. A lost sidecar therefore fails
SAFE — the file reads as unanchored and gets re-exported, which is the cheap
outcome.

The ``applied`` list is the other half. An export that nobody confirmed landing
is unfinished work, and it surfaces on ``sn_health`` exactly the way unpushed
local edits do (see ``workspace_tools``: automation the LLM must remember to
invoke is not automation). "Recorded as deployed, never imported" is precisely
the state that went unnoticed for a day.

Everything here is disk-only and best-effort: reading or writing the ledger must
never fail an export or a health check.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from servicenow_mcp.utils.atomic_io import atomic_write_text
from servicenow_mcp.utils.state_dir import state_dir
from servicenow_mcp.utils.sync_anchor import normalize_for_hash

logger = logging.getLogger(__name__)

SIDECAR_SUFFIX = ".meta.json"
SCHEMA_VERSION = 1
ORIGIN_LIVE_EXPORT = "export_record_xml"

# Work ceilings for the offline health scan. Advisory surface only — the verify
# tool re-checks live, so stopping early can never hide a real problem there.
_MAX_DIRS = 10
_MAX_FILES = 200
_MAX_TRACKED_DIRS = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sidecar_path_for(xml_path: Path) -> Path:
    """``deploy.xml`` -> ``deploy.xml.meta.json``, sitting next to the file.

    Appended (not ``with_suffix``) so the certificate names the exact file it
    certifies: ``a.xml`` and ``a.txt`` can coexist without sharing a sidecar.
    """
    return Path(f"{xml_path}{SIDECAR_SUFFIX}")


def is_sidecar(path: Path) -> bool:
    return path.name.endswith(SIDECAR_SUFFIX)


def write_origin(
    xml_path: Path,
    *,
    source_instance: str,
    source_instance_url: str,
    records: List[Dict[str, Any]],
) -> Optional[Path]:
    """Issue the origin certificate for a freshly exported XML. Never raises."""
    doc = {
        "schema": SCHEMA_VERSION,
        "origin": ORIGIN_LIVE_EXPORT,
        "xml_file": Path(xml_path).name,
        "source_instance": source_instance,
        "source_instance_url": source_instance_url,
        "exported_at": _now(),
        "records": records,
        "applied": [],
    }
    try:
        path = sidecar_path_for(Path(xml_path))
        atomic_write_text(path, json.dumps(doc, indent=1, ensure_ascii=False))
        return path
    except Exception as exc:  # noqa: BLE001 — a ledger write must not fail the export
        logger.warning("deploy_ledger: failed to write origin for %s: %s", xml_path, exc)
        return None


def read_origin(xml_path: Path) -> Optional[Dict[str, Any]]:
    """The certificate for *xml_path*, or None when there is none / it is junk.

    None is the ``unanchored`` verdict's input: absent, unreadable and malformed
    all mean the same thing — this file is not provably a live export.
    """
    path = sidecar_path_for(Path(xml_path))
    try:
        if not path.exists():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("deploy_ledger: unreadable sidecar %s (%s)", path, exc)
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("records"), list):
        return None
    if doc.get("origin") != ORIGIN_LIVE_EXPORT:
        return None
    return doc


INTACT = "intact"
ALTERED = "altered"
UNCHECKED = "unchecked"

# The envelope export_record_xml writes, after normalize_for_hash (which drops
# the trailing newline): prolog, <unload>, the blocks joined by "\n", </unload>.
_ENVELOPE_RE = re.compile(
    r'<\?xml version="1\.0" encoding="UTF-8"\?>\n<unload unload_date="[^"\n]*">\n(.*)\n</unload>',
    re.DOTALL,
)


def check_file_integrity(xml_path: Path, origin: Dict[str, Any]) -> Dict[str, Any]:
    """Is the file still byte-for-byte what its certificate says was exported?

    A certificate proves a file CAME from a live export; it said nothing about
    what happened to the file afterwards. An export edited in place kept its
    certificate and passed as live work — the hand-edited deploy XML this ledger
    exists to stop, one step later. Every record's ``payload_sha`` was recorded
    and never read.

    The export joins its blocks with "\\n", and every block is stripped, so the
    normalized body splits exactly at a "\\n<" boundary. Each record's hash is
    matched by walking those boundaries with one incremental sha — linear in the
    file, and it works for every certificate already issued.

    Returns ``{"state": intact|altered|unchecked, "reason": str}``. Only
    ``intact`` is proof; ``unchecked`` is "could not find out", never "fine".
    """
    stamps = origin.get("records") if isinstance(origin, dict) else None
    shas = [s.get("payload_sha") for s in stamps or [] if isinstance(s, dict)]
    if not stamps or len(shas) != len(stamps) or not all(isinstance(h, str) and h for h in shas):
        return {"state": UNCHECKED, "reason": "the certificate carries no content hash per record"}
    try:
        raw = Path(xml_path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return {"state": UNCHECKED, "reason": f"the file could not be read: {exc}"}
    match = _ENVELOPE_RE.fullmatch(normalize_for_hash(raw))
    if not match:
        return {
            "state": ALTERED,
            "reason": "the <unload> envelope is not the one export_record_xml writes",
        }
    body = match.group(1)
    start = 0
    for index, (stamp, want) in enumerate(zip(stamps, shas, strict=True)):
        digest = hashlib.sha256()
        fed = start
        end = None
        cursor = start
        while True:
            boundary = body.find("\n<", cursor)
            candidate = len(body) if boundary < 0 else boundary
            digest.update(body[fed:candidate].encode("utf-8"))
            fed = candidate
            if digest.copy().hexdigest() == want:
                end = candidate
                break
            if boundary < 0:
                break
            cursor = boundary + 1
        if end is None:
            name = stamp.get("name") or f"#{index + 1}"
            return {
                "state": ALTERED,
                "reason": f"record {name} is not the block that was exported",
            }
        start = end + 1
    if start <= len(body):
        return {"state": ALTERED, "reason": "the file holds content the export did not write"}
    return {"state": INTACT, "reason": f"all {len(stamps)} record(s) match the certificate"}


def record_applied(
    xml_path: Path,
    *,
    instance: str,
    records_applied: int,
    records_total: int,
    records_superseded: int = 0,
) -> bool:
    """Append a landing entry to the certificate. Never raises.

    Only a COMPLETE landing clears the file from the sn_health pending list — a
    partial import is still unfinished work and must keep nagging. A record
    superseded by a later export that is itself live counts as settled.
    """
    doc = read_origin(Path(xml_path))
    if doc is None:
        return False
    entry = {
        "instance": instance,
        "at": _now(),
        "records_applied": records_applied,
        "records_total": records_total,
        "complete": records_total > 0 and records_applied + records_superseded == records_total,
    }
    if records_superseded:
        entry["records_superseded"] = records_superseded
    applied = doc.get("applied")
    if not isinstance(applied, list):
        applied = []
    applied.append(entry)
    doc["applied"] = applied[-10:]
    try:
        atomic_write_text(
            sidecar_path_for(Path(xml_path)), json.dumps(doc, indent=1, ensure_ascii=False)
        )
        return True
    except Exception as exc:  # noqa: BLE001 — must not fail the verify call
        logger.warning("deploy_ledger: failed to record landing for %s: %s", xml_path, exc)
        return False


def is_confirmed_applied(doc: Dict[str, Any]) -> bool:
    """True when some instance confirmed a COMPLETE landing of this export."""
    applied = doc.get("applied")
    if not isinstance(applied, list):
        return False
    return any(isinstance(e, dict) and e.get("complete") for e in applied)


# ---------------------------------------------------------------------------
# Where exports live — an auto-registry, so the health scan looks where the
# user really exports instead of only at an assumed ./temp.
# ---------------------------------------------------------------------------


def _state_file() -> Path:
    # Same state dir the auth manager and workspace_roots use.
    return state_dir() / "xml_dirs.json"


def _read_state() -> Dict[str, str]:
    path = _state_file()
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning("deploy_ledger: unreadable %s (%s) — treating as empty", path, exc)
        return {}


def record_xml_dir(directory: Path) -> None:
    """Remember a directory an export wrote to. Never raises."""
    try:
        key = str(Path(directory).expanduser().resolve())
        state = _read_state()
        state[key] = _now()
        if len(state) > _MAX_TRACKED_DIRS:
            oldest = sorted(state, key=lambda k: state[k])[: len(state) - _MAX_TRACKED_DIRS]
            state = {k: v for k, v in state.items() if k not in oldest}
        path = _state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state, indent=0))
    except Exception as exc:  # noqa: BLE001 — recording must never fail an export
        logger.warning("deploy_ledger: failed to record dir %s: %s", directory, exc)


def known_xml_dirs() -> List[Path]:
    """Recorded export dirs that still exist, newest first, plus ./temp/*/xml."""
    dirs: List[Path] = []
    seen: set = set()

    def add(path: Path) -> None:
        key = str(path)
        if key not in seen and path.is_dir():
            seen.add(key)
            dirs.append(path)

    try:
        state = _read_state()
        for key in sorted(state, key=lambda k: state[k], reverse=True):
            add(Path(key))
    except Exception as exc:  # noqa: BLE001
        logger.warning("deploy_ledger: failed to list dirs: %s", exc)
    # Fallback for pre-registry exports: the default layout under ./temp.
    try:
        temp = Path.cwd() / "temp"
        if temp.is_dir():
            for child in sorted(temp.iterdir()):
                if child.is_dir():
                    add(child / "xml")
    except OSError:
        pass
    return dirs[:_MAX_DIRS]


def pending_exports() -> Dict[str, Any]:
    """Offline summary of exports nobody confirmed landing. Never raises.

    Empty dict when there is nothing to say — the caller (sn_health) stays
    silent rather than adding noise to every health check.
    """
    try:
        unconfirmed: List[tuple] = []
        scanned = 0
        for directory in known_xml_dirs():
            if scanned >= _MAX_FILES:
                break
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if scanned >= _MAX_FILES:
                    break
                if not entry.is_file() or not is_sidecar(entry):
                    continue
                scanned += 1
                xml_file = Path(str(entry)[: -len(SIDECAR_SUFFIX)])
                if not xml_file.exists():
                    continue
                doc = read_origin(xml_file)
                if doc is None or is_confirmed_applied(doc):
                    continue
                unconfirmed.append((str(doc.get("exported_at") or ""), xml_file))
        if not unconfirmed:
            return {}
        unconfirmed.sort(key=lambda item: item[0])
        oldest_at, oldest_path = unconfirmed[0]
        out: Dict[str, Any] = {"unconfirmed_exports": len(unconfirmed)}
        out["oldest"] = f"{oldest_path.name} (exported {oldest_at or 'unknown'})"
        out["next"] = (
            f"Nobody confirmed these landed. verify_deployment_xml(xml_path="
            f"'{oldest_path}', mode='postflight') while the TARGET instance is "
            "active — it reports applied vs not_applied per record."
        )
        return out
    except Exception as exc:  # noqa: BLE001 — must never break a health check
        logger.warning("deploy_ledger: pending scan skipped: %s", exc)
        return {}


def later_exports(xml_path: Path, exported_at: str) -> List[Path]:
    """Certified XMLs exported strictly after *exported_at*, newest first. Never raises.

    The candidates a postflight checks before calling a record superseded: only a
    LATER export can replace this one; live matching an older one means this
    file never landed or was reverted.
    """
    if not exported_at:
        return []
    found: List[tuple] = []
    try:
        own = Path(xml_path).resolve()
        for directory in known_xml_dirs():
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if len(found) >= _MAX_FILES:
                    break
                if not entry.is_file() or not is_sidecar(entry):
                    continue
                xml_file = Path(str(entry)[: -len(SIDECAR_SUFFIX)])
                if not xml_file.exists() or xml_file.resolve() == own:
                    continue
                doc = read_origin(xml_file)
                at = str((doc or {}).get("exported_at") or "")
                if doc is not None and at > exported_at:
                    found.append((at, xml_file))
    except Exception as exc:  # noqa: BLE001
        logger.warning("deploy_ledger: later-export scan skipped: %s", exc)
    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found]
