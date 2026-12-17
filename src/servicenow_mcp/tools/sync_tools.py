"""
Local source synchronization tools for ServiceNow MCP.
Diff and push locally edited portal sources back to ServiceNow
with conflict detection.
"""

import difflib
import json
import logging
import os
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set, Tuple, Union
from urllib.parse import urlencode, urlparse

from pydantic import BaseModel, Field

from ..auth.auth_manager import AuthManager
from ..utils import json_fast
from ..utils.atomic_io import atomic_write_text
from ..utils.config import ServerConfig
from ..utils.http_result import json_result
from ..utils.instances import INSTANCE_CONFIG_ENV, load_instance_config_env, safe_instance_url
from ..utils.registry import register_tool
from ..utils.source_layout import is_json_field_file, json_bodies_equal, normalize_source_eol
from ..utils.sync_anchor import (
    BLANK_REMOTE_KEPT,
    CONFLICT_MIRRORED,
    DISCARDED,
    HELD_OUTCOMES,
    IN_SYNC_OUTCOMES,
    KEPT_LOCAL,
    LEGACY_KEPT,
    LOCAL_EDITS_KEEP,
    MIRROR_ABSENT,
    REFRESHED,
    STASHED,
    UNCHANGED,
    WRITTEN,
    SyncMeta,
    SyncMetaEntry,
    advance_sha_history,
    cleanup_mirror,
    field_sha,
    is_mirror_artifact,
    local_edits_decision,
    mirror_path_for,
    reconcile_field,
    refresh_mirror,
    rerun_call,
)
from ..utils.text_diff import paged_diff
from .portal_tools import (
    UpdatePortalComponentParams,
    _fetch_portal_component_record,
    _safe_name,
    update_portal_component,
)
from .push_safety import assess_push_risk, describe_attribution
from .sn_api import (
    GenericQueryParams,
    resolve_live_username,
    rows_of,
    sn_query,
    sn_query_all,
    sn_query_page,
)
from .sn_batch import batch_get

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# File-to-field mapping for widget directories
# ---------------------------------------------------------------------------
WIDGET_FILE_FIELD_MAP: Dict[str, str] = {
    "template.html": "template",
    "script.js": "script",
    "client_script.js": "client_script",
    "link.js": "link",
    "css.scss": "css",
}

# sp_widget only: the widget's option DEFINITIONS (Page Designer's instance-options
# form and each option's default_value) and its preview data. The downloader has
# always written these two files; without them here diff and push skipped them, so
# an edit to a default was dropped without a word. Per-placement option VALUES are
# NOT here — they live on sp_instance.widget_parameters (manage_portal_layout).
WIDGET_JSON_FILE_FIELD_MAP: Dict[str, str] = {
    "option_schema.json": "option_schema",
    "demo_data.json": "demo_data",
}

TABLE_FILE_FIELD_MAP: Dict[str, Dict[str, str]] = {
    "sp_widget": {**WIDGET_FILE_FIELD_MAP, **WIDGET_JSON_FILE_FIELD_MAP},
    "sp_angular_provider": {".script.js": "script"},
    "sys_script_include": {".script.js": "script"},
    # Business Rules are folder-based: behaviour lives across script + condition,
    # so a single-file model can't round-trip the condition the way SIs can.
    "sys_script": {"script.js": "script", "condition.js": "condition"},
    # Headers/footers ARE widgets schema-wise (same five code fields) — the old
    # template+css-only map forced server-script edits through raw field writes.
    "sp_header_footer": WIDGET_FILE_FIELD_MAP,
    "sp_css": {".css.scss": "css"},
    "sp_ng_template": {".template.html": "template"},
    "sys_ui_page": {
        "html.html": "html",
        "client_script.js": "client_script",
        "processing_script.js": "processing_script",
    },
}

FOLDER_TABLES: Set[str] = {"sp_widget", "sp_header_footer", "sys_ui_page", "sys_script"}
SINGLE_FILE_TABLES: Set[str] = {
    "sp_angular_provider",
    "sys_script_include",
    "sp_css",
    "sp_ng_template",
    "sys_ws_operation",
}

# The downloaders (download_app_sources / download_portal_sources) always write
# a folder per record — <table>/<name>/<field>.<ext> — even for the tables we
# historically pushed as a single flat "<name>.<suffix>" file. That divergence
# is why a freshly downloaded provider/SI tree could not be pushed by local
# path and forced a record-lookup + update_code fallback. Accept the folder
# layout these tables actually ship in; the flat layout stays supported for
# back-compat.
SINGLE_FILE_FOLDER_FIELD_MAP: Dict[str, Dict[str, str]] = {
    # `script` only: sp_angular_provider has no client_script column (probed
    # live), so a client_script file here pointed at a field that does not exist.
    "sp_angular_provider": {"script.js": "script"},
    "sys_script_include": {"script.js": "script"},
    "sp_css": {"css.scss": "css"},
    "sp_ng_template": {"template.html": "template"},
    # Scripted REST resource: only operation_script is a downloaded source file.
    # relative_path / operation_uri are metadata — edit those via the sys_id path
    # (manage_portal_component), not file-based sync.
    "sys_ws_operation": {"operation_script.js": "operation_script"},
}


# Tables that are downloadable as source but must NOT be diffed/pushed by path.
# sys_update_xml is an update-set payload snapshot, not editable source — its
# body is managed by the update-set machinery, never hand-edited on disk.
_DIFF_PUSH_EXCLUDE_TABLES: Set[str] = {"sys_update_xml"}


@lru_cache(maxsize=1)
def _derived_folder_field_maps() -> Dict[str, Dict[str, str]]:
    """``table -> {filename: field}`` DERIVED from source_tools.SOURCE_CONFIG.

    The generic downloader writes one folder per record as ``<field><ext>``
    files (contract pinned by test_source_layout_contract), so the uploader's
    folder map is fully determined by each table's source_fields — no second
    hand-list to drift. This makes every downloadable code table diffable and
    pushable by path (previously only 9 of ~22 were), instead of forcing a
    record-lookup + update_code fallback for the rest.

    Lazy + cached: SOURCE_CONFIG lives in the ~3800-line source_tools module,
    which must stay out of sync-only tool startups (see _target_qualifier_fields).
    """
    from ..utils.source_layout import field_filename
    from .source_tools import SOURCE_CONFIG

    maps: Dict[str, Dict[str, str]] = {}
    for cfg in SOURCE_CONFIG.values():
        table = cfg["table"]
        fields = cfg.get("source_fields") or []
        if table in _DIFF_PUSH_EXCLUDE_TABLES or not fields:
            continue
        # First entry per table wins; hand-authored maps below still override.
        maps.setdefault(table, {field_filename(f): f for f in fields})
    return maps


def _folder_layout_field_map(table_name: str) -> Optional[Dict[str, str]]:
    """Return the on-disk ``filename -> field`` map for a table's FOLDER layout.

    Every table starts from the SOURCE_CONFIG-derived map — whatever the
    downloader can write, the uploader can place — and the hand-authored entries
    are layered ON TOP for special filenames and back-compat (widget ``link.js``,
    the legacy ``client_script.client.js``). The hand map used to REPLACE the
    derived one for folder/single-file tables, which quietly meant a field added
    to a family downloaded fine and then had nowhere to go: ``filter_condition``
    landed on disk, the uploader's two-entry sys_script map had never heard of
    it, and an edit to a business rule's filter condition would have been
    dropped without a word. A downloadable field that is not pushable is a silent
    data loss, so the two maps are a union, never a choice.

    The suffix-style ".xxx" keys belong to the flat single-file layout and are
    skipped here. Returns None only for a table that isn't downloadable source
    at all.
    """
    derived = dict(_derived_folder_field_maps().get(table_name) or {})
    if table_name in FOLDER_TABLES:
        hand = {
            fn: field
            for fn, field in TABLE_FILE_FIELD_MAP.get(table_name, {}).items()
            if not fn.startswith(".")
        }
    elif table_name in SINGLE_FILE_TABLES:
        hand = dict(SINGLE_FILE_FOLDER_FIELD_MAP.get(table_name, {}))
    else:
        return _derived_folder_field_maps().get(table_name)
    derived.update(hand)
    return derived


# Hand-authored core (special filenames / back-compat). The full push/diff
# surface is this UNION the SOURCE_CONFIG-derived tables — use
# _all_supported_tables() for enumeration.
SUPPORTED_TABLES: Set[str] = {
    "sp_widget",
    "sp_angular_provider",
    "sys_script_include",
    "sys_script",
    "sp_header_footer",
    "sp_css",
    "sp_ng_template",
    "sys_ui_page",
    "sys_ws_operation",
}


@lru_cache(maxsize=1)
def _all_supported_tables() -> frozenset:
    """Every table diffable/pushable by path: hand-authored core + derived."""
    return frozenset(SUPPORTED_TABLES | set(_derived_folder_field_maps()))


MAX_DIFF_LINES = 120
# Context lines for the line diff embedded in a CONFLICT response (P1-1) — kept
# tight so a blocked push shows what changed without bloating the rejection.
_CONFLICT_DIFF_CONTEXT = 3
# Versions to read back when asking the server who changed a record since your
# anchor. Only needs enough to answer "was anyone but me in here", not a full log.
_EDITOR_HISTORY_LIMIT = 20
# How far a record's own sys_update_version row may trail its sys_updated_on.
# The version is written after the record save — measured 1s on a live instance —
# so the version your copy was taken FROM sits just past your anchor timestamp.
_ANCHOR_VERSION_SKEW_S = 5
# "Not asked" — never confused with "asked and came back clean".
_NO_EDITOR_HISTORY: Dict[str, Any] = {
    "checked": False,
    "complete": False,
    "attributable": False,
    "others": [],
    "versions": 0,
}


def _normalize_for_compare(text: str) -> str:
    """Line-ending–insensitive view of *text* for change detection.

    ServiceNow normalizes EOLs on store, so a CRLF<->LF-only delta is NOT a real
    change. A raw ``local == remote`` check is byte-sensitive and would flag such
    a delta as 'modified' — yet the rendered diff uses ``splitlines()`` (which
    collapses EOL differences), so it comes back EMPTY. That mismatch produced the
    phantom "status: modified, diff: '', local_lines == remote_lines" report.
    Comparing on the same ``splitlines()`` basis the diff uses keeps the two
    consistent and stops phantom pushes of pure line-ending noise.
    """
    return "\n".join(text.splitlines())


def _bodies_match(local: str, remote: str, *, as_json: bool = False) -> bool:
    """Is there NO change between two bodies of one field?

    Text basis for every field (EOL-insensitive, see _normalize_for_compare). A
    JSON field (``as_json``) also matches when both sides hold the same JSON value:
    the portal downloader used to re-serialize option_schema/demo_data instead of
    writing the server's text, so a copy nobody edited can differ from the server
    in whitespace alone — that must not push a reformat or read as an edit.
    """
    if _normalize_for_compare(local) == _normalize_for_compare(remote):
        return True
    return as_json and json_bodies_equal(local, remote)


# ---------------------------------------------------------------------------
# Pydantic Parameter Models
# ---------------------------------------------------------------------------
class DiffLocalComponentParams(BaseModel):
    """Parameters for diffing local source files against remote ServiceNow."""

    path: str = Field(
        default=...,
        description="Local file, widget dir, or download root (file→diff, root→summary).",
    )
    context_lines: int = Field(
        default=3,
        description="Number of context lines in unified diff output (default 3)",
    )
    compare_to: Optional[str] = Field(
        default=None,
        description="2nd download root to diff against instead of remote (dev-vs-test, no network).",
    )
    verdict: bool = Field(
        default=False,
        description="Status-only: verdict + changed-line counts, no diff bodies; dirs scan all.",
    )
    refresh: bool = Field(
        default=False,
        description="Fast-forward clean local files to the live server body; edits kept.",
    )
    on_local_edits: Literal["keep", "clean", "stash"] = Field(
        default="keep",
        description="With refresh, edited files: keep, clean (take server), stash (set aside first).",
    )
    hunk: Optional[int] = Field(
        default=None,
        description="Show only this diff hunk (1-based, from hunk_index), uncut.",
    )
    field: Optional[str] = Field(
        default=None,
        description="Limit the diff to one field (e.g. script, client_script).",
    )
    cross_instance: bool = Field(
        default=False,
        description="Diff a copy from another instance against the same-named record here.",
    )
    provenance: bool = Field(
        default=False,
        description="With compare_to roots: tag each difference with its update set and origin.",
    )
    tables: Optional[List[str]] = Field(
        default=None,
        description="With compare_to roots: only these tables (see summary.by_table).",
    )
    save_to: Optional[str] = Field(
        default=None,
        description="With compare_to roots: write every component to this JSON file; return summary.",
    )


class PushLocalComponentParams(BaseModel):
    """Parameters for pushing local file changes to ServiceNow."""

    path: str = Field(
        default=...,
        description="Local path from a download; <table>/<name>/<file> folder layout.",
    )
    force: bool = Field(
        default=False,
        description="Override a conflict (remote changed since download) and push anyway.",
    )
    confirm_overwrite_updated_on: Optional[str] = Field(
        default=None,
        description="With force: the remote sys_updated_on you reviewed; re-blocks if it moved.",
    )
    cross_instance_deploy: bool = Field(
        default=False,
        description="Deploy to a DIFFERENT instance than origin; target re-resolved by name.",
    )
    update_set: Optional[str] = Field(
        default=None,
        description="Capture this push into this set (name or sys_id); session restored after.",
    )
    confirm_update_set: Optional[str] = Field(
        default=None,
        description="Approves the update set a scoped record's push lands in (name or sys_id).",
    )
    confirm_servicenow_edit: Optional[Literal["approve"]] = Field(
        default=None,
        description="Edit a ServiceNow-delivered record in place (upgrade will skip it).",
    )


# ---------------------------------------------------------------------------
# Resolved component data structure
# ---------------------------------------------------------------------------
class _ResolvedComponent:
    __slots__ = (
        "table",
        "sys_id",
        "name",
        "fields",
        "scope_root",
        "instance_url",
        "remote_name",
        "qualifier",
    )

    def __init__(
        self,
        table: str,
        sys_id: str,
        name: str,
        fields: Dict[str, Path],
        scope_root: Path,
        instance_url: str,
        remote_name: Optional[str] = None,
        qualifier: Optional[tuple] = None,
    ):
        self.table = table
        self.sys_id = sys_id
        # `name` is the local folder key — used for _sync_meta.json / _map.json
        # lookups, so it MUST stay equal to the on-disk folder name.
        self.name = name
        self.fields = fields  # field_name -> local file path
        self.scope_root = scope_root
        self.instance_url = instance_url
        # ServiceNow identity for cross-instance target resolution. Differs from
        # `name` when the folder was qualified (e.g. sys_ws_operation folder
        # 'RequestAPI.Get_Request_Status' but the record's own name is 'Get
        # Request Status'). Defaults to name for the common unqualified case.
        self.remote_name = remote_name if remote_name is not None else name
        # (field, value) that disambiguates remote_name among same-named records
        # on the target — e.g. ('web_service_definition.name', 'RequestAPI'). None
        # when the name alone is a unique target identity.
        self.qualifier = qualifier


# ---------------------------------------------------------------------------
# Path resolution helpers
# ---------------------------------------------------------------------------
def _find_settings_json(start: Path) -> Dict[str, Any]:
    """Walk up from *start* looking for _settings.json. Return parsed content."""
    current = start if start.is_dir() else start.parent
    for _ in range(10):
        candidate = current / "_settings.json"
        if candidate.exists():
            return json_fast.loads(candidate.read_text(encoding="utf-8"))
        parent = current.parent
        if parent == current:
            break
        current = parent
    return {}


def _find_manifest_json(start: Path) -> Dict[str, Any]:
    """Walk up from *start* looking for _manifest.json. Return parsed content."""
    current = start if start.is_dir() else start.parent
    for _ in range(10):
        candidate = current / "_manifest.json"
        if candidate.exists():
            try:
                return json_fast.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        parent = current.parent
        if parent == current:
            break
        current = parent
    return {}


def _resolve_origin_url(scope_root: Path) -> str:
    """Best-effort origin instance URL for a downloaded source tree.

    Portal downloads record it in _settings.json ('url'); app-source downloads
    record it in _manifest.json ('instance'). Prefer settings, fall back to the
    manifest so app-only downloads are still provenance-checked against the push
    target. Empty when neither file records an origin (push proceeds with a
    warning rather than a hard block)."""
    settings = _find_settings_json(scope_root)
    url = str(settings.get("url") or "").strip()
    if url:
        return url
    manifest = _find_manifest_json(scope_root)
    return str(manifest.get("instance") or "").strip()


def _local_scope(scope_root: Path) -> str:
    """The application namespace this source tree was downloaded from, or "".

    Read from ``_manifest.json`` ("scope"), which ``download_app_sources`` writes
    at the scope root — never guessed from the directory name. A wrong scope here
    would refuse a legitimate push, so an unrecorded scope has to mean "do not
    use scope", not "use my best guess at it". Everything downstream treats ""
    as "unknowable" and falls back to the name-only behaviour.
    """
    return str(_find_manifest_json(scope_root).get("scope") or "").strip()


def _redownload_call(resolved: "_ResolvedComponent") -> str:
    """The narrowest download that anchors this component, as a call to run.

    "Re-download this component" alone left the caller to pick the scope of the
    download, and it picked the widest one — then reported the anchor as too
    slow to get and reached for force. The table already says which family.
    """
    from servicenow_mcp.tools.source_tools import _SOURCE_FAMILIES, SOURCE_CONFIG

    scope = _local_scope(resolved.scope_root) or "<app scope>"
    if resolved.table.startswith("sp_"):
        return f"download_portal_sources(scope='{scope}')"
    for family, types in _SOURCE_FAMILIES.items():
        if any(SOURCE_CONFIG.get(t, {}).get("table") == resolved.table for t in types):
            return f"download_server_sources(scope='{scope}', families=['{family}'])"
    return f"download_app_sources(scope='{scope}')"


def _alias_for_instance_url(url: str) -> str:
    """Reverse-resolve a recorded origin URL to its configured instance alias.

    A wrong-instance message that ends in "run list_instances to find it" costs
    the caller a whole extra round trip to learn something this process already
    knows — and the observed failure was the caller re-issuing the same broken
    call instead of taking the detour. The registry is env-sourced, so the answer
    is available right here without reaching into the server object.

    Empty string when the answer isn't knowable — single-instance mode, an origin
    that predates the registry, or a malformed config. Diagnostics must never be
    the thing that raises, so a bad SERVICENOW_INSTANCE_CONFIG degrades to the
    generic guidance instead of replacing a useful error with a parse failure.
    """
    if not url:
        return ""
    try:
        entries = load_instance_config_env(os.getenv(INSTANCE_CONFIG_ENV))
    except (ValueError, TypeError):
        return ""
    # Match on host: the recorded origin and the configured URL routinely differ
    # by a trailing slash or scheme, and the host is what actually identifies the
    # instance.
    target = safe_instance_url(url.rstrip("/")).lower()
    for alias, entry in entries.items():
        entry_url = str(entry.get("url") or entry.get("instance_url") or "").strip()
        if entry_url and safe_instance_url(entry_url.rstrip("/")).lower() == target:
            return alias
    return ""


def _risk_without_duplicate_message(
    risk: Dict[str, Any], containing: "str | None" = None
) -> Dict[str, Any]:
    """Drop risk['message'] ONLY when the identical prose already ships elsewhere
    in the same response (containment-checked when `containing` is given).

    This is dedup, never deletion: a path whose outer message does not embed the
    risk narrative keeps it. Measured on real responses the duplicated block was
    ~350 tokens per gate rejection.
    """
    msg = risk.get("message")
    if not msg:
        return risk
    if containing is not None and msg not in containing:
        return risk
    return {k: v for k, v in risk.items() if k != "message"}


def _promotion_verdict(
    field_diffs: List[Dict[str, Any]], target_last_editor: str
) -> Dict[str, Any]:
    """Is this push bringing the target up to date, or taking something off it?

    A cross-instance push has no shared baseline, so the usual conflict machinery
    cannot run and the gate could only say "go and look". But the unified diff is
    already computed by then, and it answers the question that actually matters:

      only additions            -> the target is simply behind. A catch-up.
      additions AND removals    -> the target holds lines this copy does not.
                                   Someone put them there. Removing them may be
                                   the intent, or may be the accident.

    Counting is all this does — it does not know WHOSE lines those are, and it
    says so rather than implying the last editor wrote them. `sys_updated_by`
    names only the last person to touch the record, which is exactly the claim
    that has misled this codebase before.
    """
    added = removed = 0
    fields_removing: List[str] = []
    for entry in field_diffs:
        if "lines_removed" in entry:
            # Totals of the WHOLE diff — the rendered text may show only some hunks.
            added += int(entry.get("lines_added") or 0)
            removed += int(entry["lines_removed"] or 0)
            if entry["lines_removed"]:
                fields_removing.append(str(entry.get("field") or ""))
            continue
        body = entry.get("diff") or ""
        field_removed = 0
        for line in body.split("\n"):
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1
                field_removed += 1
        if field_removed:
            fields_removing.append(str(entry.get("field") or ""))

    if removed == 0:
        return {
            "verdict": "target_is_behind",
            "lines_added": added,
            "lines_removed": 0,
            "intent": (
                "BRINGING THE TARGET UP TO DATE: this push only adds lines; nothing the "
                "target currently holds is removed."
            ),
        }
    return {
        "verdict": "replaces_target_content",
        "lines_added": added,
        "lines_removed": removed,
        "fields_losing_lines": fields_removing,
        "target_last_editor": target_last_editor,
        "intent": (
            f"THIS REMOVES {removed} LINE(S) THE TARGET HAS: not a pure catch-up. Someone "
            f"wrote them on the target — the last editor there is "
            f"'{target_last_editor or 'unknown'}', which names only the LAST writer, not "
            f"necessarily the author of these lines. Read the diff below and confirm the "
            f"removal is intended before forcing."
        ),
    }


def _target_lineage(
    remote_record: Dict[str, Any], meta: SyncMeta, fields: List[str]
) -> Dict[str, Any]:
    """Does the TARGET hold, in every field about to be replaced, a body the
    origin has held? Carries what it proved.

    A cross-instance push has no anchor on the target, so the gate used to treat
    any removed line as possibly someone's work and stop — and every ordinary
    "edit, push to dev, promote to test" landed there, because changing a line
    is removing the old one. The model then compared the bodies by hand, got cut
    off at 50 KB, and ended on an MFA prompt. The question has an exact answer:
    if the target's body hashes to a version this copy's origin held, there is
    nothing on the target that did not come from the origin, and replacing it
    loses no one's work. ``proven`` is True only when that holds for every field;
    a field with no recorded history is ``unanchored``, never a match.
    """
    current = meta.get("field_shas") or {}
    history = meta.get("field_sha_history") or {}
    matched: Dict[str, str] = {}
    unproven: List[str] = []
    unanchored: List[str] = []
    for field_name in fields:
        known = [current.get(field_name)] + list(history.get(field_name) or [])
        known = [h for h in known if isinstance(h, str) and h]
        if not known:
            unanchored.append(field_name)
            continue
        target_sha = field_sha(str(remote_record.get(field_name) or ""))
        if target_sha == known[0]:
            matched[field_name] = "your current copy's origin version"
        elif target_sha in known:
            matched[field_name] = f"an earlier origin version ({known.index(target_sha)} back)"
        else:
            # Not a version this copy ever recorded. That is either work done on
            # the target, or an origin revision this machine never downloaded —
            # the hash cannot say which, so it says neither.
            unproven.append(field_name)
    return {
        "checked": not unanchored,
        "proven": bool(fields) and not unproven and not unanchored,
        "fields_matched": matched,
        "fields_unproven": unproven,
        "fields_unanchored": unanchored,
    }


def _routing_hint(url: str) -> str:
    """The literal ``instance=`` pair that routes a call to *url*, alias filled in.

    A hint that says "pass the alias of that instance" is one the caller has to
    resolve before it is usable, and the measured failure mode for that is not
    resolving it — it is retrying the same call. So the alias goes in the string.
    """
    alias = _alias_for_instance_url(url)
    if not alias:
        return "instance=<alias of that instance> and confirm_instance=<the same alias>"
    return f"instance='{alias}' and confirm_instance='{alias}'"


def _instance_retry_hint(url: str) -> str:
    """The routing fix as one clause: the exact alias when we can name it, the
    lookup instruction only when we genuinely cannot."""
    alias = _alias_for_instance_url(url)
    if alias:
        return f"instance='{alias}'"
    return "instance=<alias> (run list_instances to find it)"


# Set by the server at startup in multi-instance mode: alias -> (config, auth).
# The push path only ever holds ONE instance — the write target — so a promotion
# could not ask its ORIGIN anything, and the origin drift check was switched off
# wholesale (`drifted = not cross_instance_deploy and ...`). That is the hole a
# real promotion fell into today: the local tree was three days behind the origin
# and carried a crash the origin had already fixed, and nothing on the push path
# could see it. The guard stays here with the other guards; this only hands it
# the means to read the other side. Absent (single-instance, offline, tests) the
# check reports that it could not run — never that the copy is current.
_INSTANCE_RESOLVER: Optional[Any] = None


def set_instance_resolver(resolver: Optional[Any]) -> None:
    """Install the alias -> (config, auth_manager) lookup used by origin checks."""
    global _INSTANCE_RESOLVER
    _INSTANCE_RESOLVER = resolver


def _origin_freshness(
    origin_url: str,
    table: str,
    sys_id: str,
    meta: SyncMeta,
    field_names: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Has the ORIGIN's BODY moved since this copy was taken? Carries what it proved.

    ``sys_mod_count`` is not the question. It rises for an unrelated field, for a
    workflow stamp, for your own last push — so a bumped counter says something
    changed, never that the SOURCE changed, and reporting "stale" off it alone is
    an inference dressed as a reading. The anchor stores a per-field sha, so when
    it has one this compares the origin's actual bodies and reports
    ``verified_by: "content"`` plus the fields that really moved.

    The counter is the fallback for a legacy tree with no shas, and it is labelled
    ``verified_by: "stamp"`` and phrased as "something changed" — never as proof
    the body did.

    Every failure — no resolver, unknown alias, unreadable record, missing anchor
    — comes back ``checked: False`` with a reason, because "we could not ask" and
    "the origin has not moved" must not collapse into the same answer. Rule 2 of
    "A Guard May Only Claim What It Actually Read".
    """
    out: Dict[str, Any] = {"checked": False, "origin_instance": origin_url}
    alias = _alias_for_instance_url(origin_url)
    out["origin_alias"] = alias
    if not alias:
        out["reason"] = "the origin instance is not a configured alias"
        return out
    if _INSTANCE_RESOLVER is None:
        out["reason"] = "no instance registry available in this process"
        return out
    anchor_mod = str(meta.get("sys_mod_count") or "")
    anchor_on = str(meta.get("sys_updated_on") or "")
    if not (anchor_mod or anchor_on):
        out["reason"] = "the local copy has no anchor to compare the origin against"
        return out
    try:
        resolved = _INSTANCE_RESOLVER(alias)
        if not resolved:
            out["reason"] = f"instance '{alias}' is configured but unusable"
            return out
        origin_config, origin_auth = resolved
        anchor_shas = {
            k: v for k, v in (meta.get("field_shas") or {}).items() if isinstance(v, str) and v
        }
        # Ask for the bodies only when there is a sha to check them against.
        body_fields = [f for f in (field_names or []) if f in anchor_shas]
        wanted = "sys_id,sys_updated_on,sys_updated_by,sys_mod_count" + (
            "," + ",".join(body_fields) if body_fields else ""
        )
        rows, _total = sn_query_page(
            origin_config,
            origin_auth,
            table=table,
            query=f"sys_id={sys_id}",
            fields=wanted,
            limit=1,
            offset=0,
            fail_silently=False,
        )
    except Exception as exc:  # noqa: BLE001 — a failed read is "unknown", not "fine"
        out["reason"] = f"could not read the record on '{alias}': {exc}"
        return out
    if not rows:
        out["reason"] = f"the record is not on '{alias}' under this sys_id"
        return out

    row = rows[0]
    live_mod = _display_str(row.get("sys_mod_count"))
    live_on = _display_str(row.get("sys_updated_on"))

    if body_fields:
        moved = [f for f in body_fields if field_sha(_display_str(row.get(f))) != anchor_shas[f]]
        stale, verified_by = bool(moved), "content"
    else:
        # No sha to check against. The counter can only say SOMETHING changed.
        moved, verified_by = [], "stamp"
        if anchor_mod and live_mod:
            stale = live_mod != anchor_mod
        else:
            stale = bool(anchor_on and live_on and live_on > anchor_on)

    out.update(
        {
            "checked": True,
            "stale": stale,
            "verified_by": verified_by,
            "fields_changed_on_origin": moved,
            "your_copy_from": anchor_on or f"mod_count {anchor_mod}",
            "origin_now": live_on or f"mod_count {live_mod}",
            "origin_last_editor": _display_str(row.get("sys_updated_by")),
        }
    )
    return out


# Surfaced (not raised) when a local source has no recorded origin instance.
# Provenance-less trees can't be cross-checked, so the push is allowed but the
# response flags that the target couldn't be verified.
_ORIGIN_UNVERIFIED_MSG = (
    "Origin instance not recorded for this local source (no _settings.json or "
    "_manifest.json found). Could not confirm it was downloaded from the instance "
    "being written to. Re-download to record provenance if unsure."
)


def _read_sync_meta(table_dir: Path) -> SyncMeta:
    """Read _sync_meta.json from a table directory. Returns empty dict if missing."""
    path = table_dir / "_sync_meta.json"
    if not path.exists():
        return {}
    try:
        data = json_fast.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        # ValueError covers both stdlib json.JSONDecodeError and orjson.JSONDecodeError.
        return {}


def _read_metadata_sys_id(record_dir: Path) -> str:
    """Exact sys_id from a record folder's metadata file.

    Collision-proof: operation/script names are NOT globally unique (two web
    services can each have a 'get' operation), so a name -> _map.json lookup can
    resolve the WRONG record. The per-folder metadata carries this record's own
    sys_id, written at download time. '' when absent (fall back to _map.json).

    Reads BOTH formats: source downloads write _metadata.json; the PORTAL
    download (download_portal_sources / download_app_sources) writes _widget.json
    with a top-level "sys_id". Reading only the first made push silently fall
    back to the name-keyed _map.json for every portal/bulk-downloaded widget,
    bypassing the collision-proof sys_id that was sitting right there. So the
    resolution path differed by which downloader wrote the folder; both now count.
    """
    for fname in ("_metadata.json", "_widget.json"):
        meta = record_dir / fname
        if not meta.is_file():
            continue
        try:
            data = json_fast.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            sys_id = str(data.get("sys_id") or "").strip()
            if sys_id:
                return sys_id
    return ""


@lru_cache(maxsize=1)
def _target_qualifier_fields() -> Dict[str, str]:
    """Tables whose folder was qualified by a parent → the qualifying field.

    DERIVED from source_tools.SOURCE_CONFIG (folder_qualifier_field), never
    hand-mirrored — adding a qualifier to a new type automatically routes its
    cross-instance push. The dot-walk field both names the parent and
    disambiguates the record among same-named siblings on a target instance.
    Import is lazy + cached: the 3800-line source_tools module must not become
    a startup cost for packages that enable only sync tools.
    """
    from .source_tools import SOURCE_CONFIG

    return {
        cfg["table"]: cfg["folder_qualifier_field"]
        for cfg in SOURCE_CONFIG.values()
        if cfg.get("folder_qualifier_field")
    }


def _read_metadata_field(record_dir: Path, field: str) -> str:
    """Read one field from a record folder's _metadata.json/_widget.json.

    Used for the record's own ServiceNow `name` and parent qualifier — both stored
    at download time (they are summary_fields). '' when absent."""
    for fname in ("_metadata.json", "_widget.json"):
        meta = record_dir / fname
        if not meta.is_file():
            continue
        try:
            data = json_fast.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            val = str(data.get(field) or "").strip()
            if val:
                return val
    return ""


def _safe_rel_path(name: str) -> str:
    """Sanitize a record's folder path SEGMENT BY SEGMENT.

    A qualified record's folder is a relative path ('<qualifier>/<name>'), so
    running _safe_name over the whole string would fold its separator into an
    underscore and point at a directory that does not exist. Plain names are
    unaffected, so this is a safe drop-in for the historical single-segment call.
    """
    return "/".join(_safe_name(seg) for seg in name.split("/") if seg)


def _resolve_table_dir(record_dir: Path) -> Optional[Tuple[str, Path]]:
    """(table, table_dir) for a record folder, read from its own _metadata.json.

    Deriving the table from ``record_dir.parent.name`` assumed a fixed depth
    (<table>/<name>/), which broke the moment a qualified type nested its records
    (<table>/<qualifier>/<name>/): the parent is then the QUALIFIER, and a push
    either rejected the record or — when a qualifier happened to share a real
    table's name (a business rule on 'sys_script_include') — resolved the WRONG
    table. The record's metadata carries its own table, so depth stops mattering.

    Reads 'source_table', NOT 'table': client_script and ui_action carry a summary
    field named 'table' (the table they TARGET), which overwrites 'table' in the
    metadata. Trusting it would resolve a client script into its target table's
    directory. Legacy trees predate 'source_table', so 'table' remains the
    fallback — harmless there, because a shadowed value never matches an ancestor.

    Walks up to the nearest ancestor named for that table. Returns None when the
    metadata is absent (legacy trees) or the ancestor is missing, so callers can
    fall back to the historical parent-name heuristic.
    """
    table = _read_metadata_field(record_dir, "source_table") or _read_metadata_field(
        record_dir, "table"
    )
    if not table:
        return None
    for ancestor in record_dir.parents:
        if ancestor.name == table:
            return table, ancestor
    return None


def _resolve_remote_identity(
    record_dir: Path, table: str, folder_name: str
) -> Tuple[str, Optional[tuple]]:
    """The record's ServiceNow name + optional (field, value) qualifier for
    cross-instance target lookup. Falls back to the folder name when metadata is
    absent (legacy/unqualified folders keep working)."""
    remote_name = _read_metadata_field(record_dir, "name") or folder_name
    qualifier: Optional[tuple] = None
    qfield = _target_qualifier_fields().get(table)
    if qfield:
        qvalue = _read_metadata_field(record_dir, qfield)
        if qvalue:
            qualifier = (qfield, qvalue)
    return remote_name, qualifier


def _read_map_json(table_dir: Path) -> Dict[str, str]:
    """Read _map.json from a table directory. Returns empty dict if missing."""
    path = table_dir / "_map.json"
    if not path.exists():
        return {}
    try:
        data = json_fast.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_sync_meta(table_dir: Path, meta: SyncMeta) -> None:
    """Write _sync_meta.json to a table directory."""
    path = table_dir / "_sync_meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json_fast.dumps(meta), encoding="utf-8")


def _local_field_shas(resolved: "_ResolvedComponent") -> Dict[str, str]:
    """Normalized content sha per field file that exists — the offline edit anchor.

    Recorded in _sync_meta only when the local copy provably equals the server, so
    a later ``local sha != stored sha`` means YOUR unpushed edit (see sync_anchor).
    """
    shas: Dict[str, str] = {}
    for field_name, fpath in resolved.fields.items():
        try:
            shas[field_name] = field_sha(fpath.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
    return shas


def _meta_key(meta: SyncMeta, name: str, sys_id: str) -> str:
    """The key this record's anchor lives under. Found by sys_id, not by name.

    Download keys an entry by the record's NAME ("approval widget hh"); the push
    and diff paths know the FOLDER ("approval_widget_hh", _safe_name of it). A
    lookup by folder name missed the anchor of every record whose name is not
    already folder-safe, and the gate answered CONFLICT_NO_ANCHOR — a re-download
    rewrote the name key and never fixed it. The sys_id is the same on both sides.
    """
    if sys_id:
        if (meta.get(name) or {}).get("sys_id") == sys_id:
            return name
        for key, entry in meta.items():
            if isinstance(entry, dict) and entry.get("sys_id") == sys_id:
                return key
    return name


def _meta_for(meta: SyncMeta, name: str, sys_id: str) -> Dict[str, Any]:
    """This record's anchor entry, by sys_id (see _meta_key); {} when there is none."""
    return meta.get(_meta_key(meta, name, sys_id)) or {}


def _record_sync_meta(
    table_dir: Path,
    name: str,
    sys_id: str,
    updated_on: str,
    updated_by: str,
    mod_count: str = "",
    field_shas: Optional[Dict[str, str]] = None,
) -> None:
    """Record one component's in-sync anchor: WHEN the server was last known good,
    WHO last touched it, its ``sys_mod_count``, and a normalized content sha per
    field at that moment.

    ``sys_mod_count`` is the LIVE-authority drift anchor: the next diff/push asks
    "is the live counter higher than this?" — a truncation-proof server fact,
    unlike a local body snapshot that can silently go stale. ``field_shas`` is the
    offline edit anchor: ``local sha != stored sha`` means an unpushed local edit,
    with no network and no frozen body copy. Both auto-advance to the last-reflected
    revision on every successful download/push. Only call this when the local copy
    provably equals the remote body.
    """
    meta = _read_sync_meta(table_dir)
    key = _meta_key(meta, name, sys_id)
    previous = meta.get(key) or {}
    # One entry per record: a duplicate left under the other spelling of its name
    # (an older push keyed it by folder) is folded into this one.
    others = {
        k: v
        for k, v in meta.items()
        if k == key or not (isinstance(v, dict) and sys_id and v.get("sys_id") == sys_id)
    }
    # Immutable update: build a new mapping rather than mutating the loaded one.
    _write_sync_meta(
        table_dir,
        {
            **others,
            key: {
                "sys_id": sys_id,
                "sys_updated_on": updated_on,
                "sys_updated_by": updated_by,
                "sys_mod_count": mod_count,
                "field_shas": field_shas or {},
                "field_sha_history": advance_sha_history(previous, field_shas or {}, sys_id),
                "downloaded_at": datetime.now(UTC).isoformat(),
            },
        },
    )


def _settle_matching_anchor(
    table_dir: Path,
    name: str,
    sys_id: str,
    fields: Dict[str, Path],
    remote_record: Dict[str, Any],
    stored_shas: Dict[str, str],
) -> bool:
    """Bring a stale anchor up to date when every field was just PROVEN equal to
    the live record. Returns True when it wrote.

    The offline edit count (``sn_health``) says "unpushed edit" whenever a file's
    sha differs from its anchor. A body that reached the server by another road
    (a push from another tool, the same change made in the UI, a deploy) leaves
    the file equal to the server and the anchor old, so the count stayed up
    forever while every live diff said identical. Only the caller's live,
    whole-record comparison may clear it, and only when no field differs: the
    same rule as refresh, which records shas only for fields in sync.
    """
    local = {}
    for field_name, fpath in fields.items():
        try:
            local[field_name] = field_sha(fpath.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return False
    if not local or all(stored_shas.get(f) == sha for f, sha in local.items()):
        return False
    try:
        _record_sync_meta(
            table_dir,
            name,
            sys_id,
            str(remote_record.get("sys_updated_on") or ""),
            _display_str(remote_record.get("sys_updated_by")),
            str(remote_record.get("sys_mod_count") or ""),
            {**stored_shas, **local},
        )
    except OSError as exc:
        logger.warning("verdict: could not settle the anchor of %s: %s", name, exc)
        return False
    return True


def _is_download_root(path: Path) -> bool:
    """Check if path looks like a download root (has _settings.json or scope subdirs with tables)."""
    if (path / "_settings.json").exists():
        return True
    tables = _all_supported_tables() | _config_record_tables()
    # A scope root (temp/<instance>/<scope>) holds the table folders itself.
    if any((path / table / "_map.json").exists() for table in tables):
        return True
    for child in path.iterdir():
        if child.is_dir():
            for table in tables:
                if (child / table / "_map.json").exists():
                    return True
    return False


class _UnmappedComponent(ValueError):
    """A record folder on disk whose sys_id no local file names.

    Carries everything else that was resolved, so the push can look the record up
    on the server by name instead of stopping at "not found in _map.json".
    """

    def __init__(self, message: str, partial: "_ResolvedComponent") -> None:
        super().__init__(message)
        self.partial = partial


def _resolve_local_path(path: Path) -> _ResolvedComponent:
    """Resolve a local file or directory to its ServiceNow component identity.

    Folder layout (what the downloaders write for EVERY table — <table>/<name>/<file>):
      .../sp_widget/<folder>/script.js            -> (sp_widget, script)
      .../sp_angular_provider/<name>/script.js    -> (sp_angular_provider, script)
      .../sys_script_include/<name>/script.js     -> (sys_script_include, script)

    Qualified types nest one level deeper (<table>/<qualifier>/<name>/<file>), so
    the table is read from the record's _metadata.json — never from the parent
    directory's name. See _resolve_table_dir.
      .../sys_script/<collection>/<name>/script.js          -> (sys_script, script)
      .../sys_ws_operation/<web_service>/<name>/...         -> (sys_ws_operation, ...)

    Flat layout (legacy single-file, still accepted for back-compat):
      .../sp_angular_provider/<name>.script.js    -> (sp_angular_provider, script)
      .../sp_css/<name>.css.scss                  -> (sp_css, css)
      .../sp_ng_template/<name>.template.html     -> (sp_ng_template, template)
    """
    path = path.expanduser().resolve()

    # Hard stop for internal artifacts: pushing a .remote server-mirror sidecar
    # would upload the WRONG body (the SERVER's copy) under the component's
    # identity — exactly the "stale source pushed" accident this layer prevents.
    if is_mirror_artifact(path):
        raise ValueError(
            f"'{path.name}' is a .remote server-mirror sidecar — the server's current version "
            f"kept next to your working file for manual merge, NOT the component. Edit and push "
            f"the main field file instead; the mirror clears itself once you reconcile."
        )

    # Case 1: Directory -> a record folder (<table>/<name>/) in either a
    # folder-based table or a single-file table downloaded in folder layout.
    if path.is_dir():
        resolved_dir = _resolve_table_dir(path)
        if resolved_dir is not None:
            table_name, table_dir = resolved_dir
        else:
            table_dir = path.parent
            table_name = table_dir.name
        file_field_map = _folder_layout_field_map(table_name)
        if file_field_map is None:
            raise ValueError(
                f"File-based push doesn't cover '{table_name}' (file-path tables: "
                f"{', '.join(sorted(_all_supported_tables()))}). This is a "
                f"file-path limit, NOT 'uneditable' — edit it by sys_id instead: "
                f"manage_portal_component(action='update_code', table='{table_name}', "
                f"sys_id=..., update_data={{...}})."
            )
        folder_name = path.relative_to(table_dir).as_posix()
        map_data = _read_map_json(table_dir)
        # Prefer this record's own sys_id from _metadata.json (collision-proof);
        # _map.json keys are original names; folder names are _safe_name(original),
        # so fall back to direct then reverse lookup.
        sys_id = (
            _read_metadata_sys_id(path)
            or map_data.get(folder_name)
            or _reverse_lookup_map(map_data, folder_name)
        )
        fields: Dict[str, Path] = {}
        for filename, field_name in file_field_map.items():
            fpath = path / filename
            if fpath.exists():
                fields[field_name] = fpath
        if not fields:
            raise ValueError(f"No editable source files found in {path}")
        scope_root = table_dir.parent
        remote_name, qualifier = _resolve_remote_identity(path, table_name, folder_name)
        if not sys_id:
            raise _UnmappedComponent(
                f"Component '{folder_name}' not found in {table_dir / '_map.json'}. "
                f"Re-download sources first.",
                _ResolvedComponent(
                    table=table_name,
                    sys_id="",
                    name=folder_name,
                    fields=fields,
                    scope_root=scope_root,
                    instance_url=_resolve_origin_url(scope_root),
                    remote_name=remote_name,
                    qualifier=qualifier,
                ),
            )
        return _ResolvedComponent(
            table=table_name,
            sys_id=sys_id,
            name=folder_name,
            fields=fields,
            scope_root=scope_root,
            instance_url=_resolve_origin_url(scope_root),
            remote_name=remote_name,
            qualifier=qualifier,
        )

    # Case 2: File
    if not path.is_file():
        raise ValueError(f"Path does not exist: {path}")

    parent = path.parent
    grandparent = parent.parent

    # Case 2a: File inside a record folder (<table>/<name>/<file>) — folder-based
    # tables AND single-file tables downloaded in folder layout.
    #   e.g. .../sp_widget/<folder>/script.js
    #   e.g. .../sp_angular_provider/<name>/script.js   (folder layout)
    resolved_dir = _resolve_table_dir(parent)
    if resolved_dir is not None and _folder_layout_field_map(resolved_dir[0]) is None:
        resolved_dir = None  # metadata names a table we cannot push by path
    if resolved_dir is None and _folder_layout_field_map(grandparent.name) is not None:
        resolved_dir = (grandparent.name, grandparent)
    if resolved_dir is not None:
        table_name, table_dir = resolved_dir
        folder_name = parent.relative_to(table_dir).as_posix()
        filename = path.name
        file_field_map = _folder_layout_field_map(table_name) or {}
        _field_name_opt = file_field_map.get(filename)
        if not _field_name_opt:
            supported = ", ".join(sorted(file_field_map))
            raise ValueError(
                f"File-based push doesn't recognize '{filename}' for {table_name} "
                f"(known files: {supported}). If it's a metadata field (not a downloaded "
                f"file), edit it by sys_id: manage_portal_component(action='update_code', "
                f"table='{table_name}', sys_id=..., update_data={{...}})."
            )
        field_name = _field_name_opt
        map_data = _read_map_json(table_dir)
        # Prefer the record's own _metadata.json sys_id (collision-proof) over the
        # name-keyed _map.json — see _read_metadata_sys_id.
        sys_id = (
            _read_metadata_sys_id(parent)
            or map_data.get(folder_name)
            or _reverse_lookup_map(map_data, folder_name)
        )
        scope_root = table_dir.parent
        remote_name, qualifier = _resolve_remote_identity(parent, table_name, folder_name)
        if not sys_id:
            raise _UnmappedComponent(
                f"Component '{folder_name}' not found in {table_dir / '_map.json'}",
                _ResolvedComponent(
                    table=table_name,
                    sys_id="",
                    name=folder_name,
                    fields={field_name: path},
                    scope_root=scope_root,
                    instance_url=_resolve_origin_url(scope_root),
                    remote_name=remote_name,
                    qualifier=qualifier,
                ),
            )
        return _ResolvedComponent(
            table=table_name,
            sys_id=sys_id,
            name=folder_name,
            fields={field_name: path},
            scope_root=scope_root,
            instance_url=_resolve_origin_url(scope_root),
            remote_name=remote_name,
            qualifier=qualifier,
        )

    # Case 2b: Single file in a single-file table directory
    #   e.g. .../sp_angular_provider/<name>.script.js
    #   e.g. .../sp_css/<name>.css.scss
    if parent.name in SINGLE_FILE_TABLES:
        table_name = parent.name
        table_dir = parent
        stem = path.name

        file_field_map = TABLE_FILE_FIELD_MAP.get(table_name, {})
        matched_field = None
        component_name = None
        for suffix_pattern, field_name in file_field_map.items():
            if suffix_pattern.startswith(".") and stem.endswith(suffix_pattern):
                matched_field = field_name
                component_name = stem[: -len(suffix_pattern)]
                break

        if not matched_field or not component_name:
            raise ValueError(
                f"Cannot parse filename '{stem}' for table {table_name}. "
                f"Expected suffix: {', '.join(file_field_map.keys())}"
            )

        map_data = _read_map_json(table_dir)
        sys_id = _reverse_lookup_map(map_data, component_name)
        if not sys_id:
            raise ValueError(f"Component '{component_name}' not found in {table_dir / '_map.json'}")
        original_name = _reverse_lookup_name(map_data, component_name)
        scope_root = table_dir.parent
        return _ResolvedComponent(
            table=table_name,
            sys_id=sys_id,
            name=original_name or component_name,
            fields={matched_field: path},
            scope_root=scope_root,
            instance_url=_resolve_origin_url(scope_root),
        )

    raise ValueError(
        f"Cannot resolve '{path}' to a ServiceNow component.\n"
        f"Expected layout:\n"
        f"  - Folder layout (as downloaded, all tables): <table>/<name>/<file>\n"
        f"    e.g. sp_widget/<name>/script.js, sp_angular_provider/<name>/script.js\n"
        f"  - Flat layout (legacy single-file): <table>/<name>.<suffix> for "
        f"{', '.join(sorted(SINGLE_FILE_TABLES))}\n"
        f"    e.g. sp_angular_provider/<name>.script.js\n"
        f"Tip: run diff_local_component on the parent scope dir to list "
        f"actual file paths that exist locally."
    )


def _reverse_lookup_map(map_data: Dict[str, str], safe_name: str) -> str | None:
    """Find sys_id by matching _safe_rel_path(key) == safe_name."""
    for key, sys_id in map_data.items():
        if _safe_rel_path(key) == safe_name or key == safe_name:
            return sys_id
    return None


def _reverse_lookup_name(map_data: Dict[str, str], safe_name: str) -> str | None:
    """Find original name key by matching _safe_rel_path(key) == safe_name."""
    for key in map_data:
        if _safe_rel_path(key) == safe_name or key == safe_name:
            return key
    return None


def _resolve_target_by_name(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    name: str,
    qualifier: Optional[tuple] = None,
) -> List[Dict[str, str]]:
    """Look up a record on the TARGET instance by its name — used for
    cross-instance deploy so we push to the target's OWN sys_id instead of the
    origin's (which may not exist / may be a different record on the target). The
    name is the stable identity across instances; returns all matches so the
    caller can require exactly one (0 = not there, >1 = ambiguous).

    `qualifier` is an optional (field, value) pair that disambiguates a name which
    is unique only within a parent (e.g. a sys_ws_operation 'end' is unique only
    within its web service). Without it, same-named children read as ambiguous.

    ``sys_scope.scope`` rides along in the field list because a name is not
    unique across APPLICATIONS either, and this is where that was invisible.
    Selected rather than filtered on: an encoded-query condition ServiceNow does
    not understand is DROPPED (not refused), so narrowing server-side could
    silently widen instead. The scope comes back with each row and the caller
    decides — a comparison in Python cannot be dropped.

    Dot-walked, and the form is proven rather than assumed. Measured live on
    ``sp_widget``: 1159 rows total, ``sys_scope.scopeISNOTEMPTY`` -> 1159,
    ``ISEMPTY`` -> 0 (complementary, so the field resolves rather than being
    ignored), and ``sys_scope.scope=global`` -> 179. The download path already
    filters with the same expression (portal_tools, widget_base_query)."""
    safe_name = name.replace("^", "").replace("=", "")
    query = f"name={safe_name}"
    if qualifier:
        qfield, qvalue = qualifier
        query += f"^{qfield}={str(qvalue).replace('^', '').replace('=', '')}"
    try:
        resp = sn_query(
            config,
            auth_manager,
            GenericQueryParams(
                table=table,
                query=query,
                fields="sys_id,name,sys_scope,sys_scope.scope",
                limit=5,
                offset=0,
                display_value=False,
            ),
        )
        rows = rows_of(resp)
    except Exception:
        logger.debug("Target name lookup failed for %s name=%s", table, name, exc_info=True)
        return []
    return rows


def _push_actor_username(config: ServerConfig, auth_manager: AuthManager) -> str:
    """Best-effort current user_name, in the same string form ServiceNow stores
    in ``sys_updated_by`` — so a push can tell 'my own later edit' from 'someone
    else changed it'.

    The configured username lives on the ACTIVE sub-config (basic/oauth/browser),
    not on AuthConfig itself. Empty when unknown (e.g. api_key, or SSO browser
    auth with no configured username) — and that's deliberately safe: an unknown
    'me' makes any identified remote editor compare as 'not me', so the stronger
    cross-user gate applies rather than letting force silently overwrite."""
    auth = getattr(config, "auth", None)
    for sub in ("basic", "oauth", "browser"):
        name = getattr(getattr(auth, sub, None), "username", None)
        if name:
            return str(name).strip()
    # Fallbacks: a top-level username (test doubles) or the auth manager.
    return str(
        getattr(auth, "username", None) or getattr(auth_manager, "username", None) or ""
    ).strip()


def _resolve_current_user(config: ServerConfig, auth_manager: AuthManager) -> str:
    """Live current-user for push attribution. Thin wrapper over the shared,
    TTL-cached ``resolve_live_username`` (see sn_api) so push attribution and
    sn_health identity can't drift in parse/cache/error semantics."""
    return resolve_live_username(config, auth_manager)


def _resolve_push_actor(config: ServerConfig, auth_manager: AuthManager) -> tuple:
    """Return (username, confirmed). The configured username or a live session
    lookup are both trusted identities. Only when BOTH fail do we return
    ('', False) so the push gate HEDGES instead of blaming a coworker."""
    name = _push_actor_username(config, auth_manager)
    if name:
        return name, True
    live = _resolve_current_user(config, auth_manager)
    if live:
        return live, True
    return "", False


def _validate_instance_url(resolved: _ResolvedComponent, config: ServerConfig) -> None:
    """Ensure local files belong to the instance this write will hit.

    On a mismatch, the local file records WHERE it came from, so the fix is not
    "re-download" — it's "push it back to that origin". Guide the caller to the
    single safe target: the cross-instance write gate (instance + confirm_instance).
    """
    if resolved.instance_url and resolved.instance_url.rstrip("/") != config.instance_url.rstrip(
        "/"
    ):
        origin = resolved.instance_url.rstrip("/")
        active = config.instance_url.rstrip("/")
        # Lead with the fix: the observed failure mode is the LLM re-issuing the
        # same call ~12× because the actionable hint was buried mid-message. The
        # FIRST sentence must be the exact retry.
        alias = _alias_for_instance_url(origin)
        confirm = f"confirm_instance='{alias}'" if alias else "confirm_instance=<alias>"
        raise ValueError(
            f"Retry this call with {_instance_retry_hint(origin)}. For a push, add "
            f"{confirm} confirm='approve'. Reason: this local component is from '{origin}' "
            f"but the active instance is '{active}', so the active one is the WRONG target "
            f"and is blocked. Do NOT edit config or re-download to change the target."
        )


def _display_str(value: Any) -> str:
    """Readable string from a field that may be a {'value','display_value'} dict
    (display_value preferred) or a plain string."""
    if isinstance(value, dict):
        return str(value.get("display_value") or value.get("value") or "")
    return str(value or "")


def _active_update_sets(
    config: ServerConfig, auth_manager: AuthManager, scope_value: str
) -> List[Dict[str, str]]:
    """Best-effort: in-progress update sets in a scope, with their owners.

    Surfaces who may be holding the update set when a push is rejected. Returns
    [] on any error (read ACL, bad scope, etc.) so it never masks the original
    failure. scope_value is the component's sys_scope sys_id.
    """
    if not scope_value:
        return []
    try:
        resp = sn_query(
            config,
            auth_manager,
            GenericQueryParams(
                table="sys_update_set",
                query=f"state=in progress^application={scope_value}",
                fields="name,sys_created_by,sys_updated_by,sys_updated_on",
                limit=10,
                offset=0,
                display_value=True,
            ),
        )
    except Exception as exc:
        logger.warning("Could not fetch active update sets: %s", exc)
        return []
    return [
        {
            "name": _display_str(row.get("name")),
            "created_by": _display_str(row.get("sys_created_by")),
            "updated_by": _display_str(row.get("sys_updated_by")),
            "updated_on": _display_str(row.get("sys_updated_on")),
        }
        for row in rows_of(resp)
    ]


def _editors_since(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    sys_id: str,
    since: str,
    me: str,
    me_confirmed: bool,
    since_by: str = "",
) -> Dict[str, Any]:
    """WHO changed this record on the server after ``since`` — asked of the server.

    ``sys_updated_by`` names only the LAST editor, and "last editor is me" was
    being read as "nobody else's work is at stake". It isn't: download v1 ->
    someone else edits v2 -> you push anything at all -> sys_updated_by is you
    again, and their v2 has vanished from that one field while still sitting on
    the server. Pushing your v1-derived copy then reverts them, scored as a safe
    self-edit. The record's own version history answers the actual question over
    the whole range, so nothing has to be inferred from a single field — or from
    a name cached locally at download time, which is a stale copy of a server
    fact and goes wrong exactly when it matters.

    Returns ``{"checked", "complete", "attributable", "others", "versions"}``.
    Every one of those is a limit on what the answer proves, and callers must
    treat them as such — this function exists to REMOVE a false safety claim, so
    it must not manufacture a new one:

    - ``checked``: the query came back at all. An unread history is not a
      clearance.
    - ``complete``: the whole range since ``since`` was covered. The read is
      capped at ``_EDITOR_HISTORY_LIMIT`` rows newest-first, so a record with
      more versions than that since your anchor can hide a coworker's edit behind
      a wall of your own later ones. When the page fills without reaching past
      the anchor, the range is NOT covered and "nobody else edited it" is not
      available to say. Zero versions in range is likewise NOT covered: this is
      only ever called for a record the server has already told us moved, so a
      history with no record of that change is not tracking it (``sys_update_version``
      exists for records captured in update sets, not for every table) — and a
      silent, empty history would otherwise read as the cleanest possible result.
    - ``attributable``: identity is confirmed. With an unresolved SSO/browser
      session ``me`` is "", every author trivially "is not me", and the whole
      history would read as other people — the exact false accusation the push
      gate hedges against everywhere else. Unconfirmed identity yields NO named
      others; the caller reports uncertainty instead of blame.

    The range is cut client-side on ``sys_created_on``, a plain datetime present
    on every table, rather than filtered server-side. An encoded-query date form
    that is wrong (or unsupported on some instance) fails by returning nothing —
    which would read as "no other editor", turning a broken query into a safety
    claim. Cutting locally cannot fail that direction.

    The cut has one known skew: a version row is written AFTER the record save,
    so the version your copy was taken from can carry ``sys_created_on`` a second
    past ``since`` (the record's ``sys_updated_on``). Cut strictly, that row reads
    as an edit made after your copy, and its author — the person whose version you
    downloaded — is named as having changed the record since. ``since_by`` (the
    anchor's recorded editor) identifies it: the OLDEST row in range, by that
    editor, within ``_ANCHOR_VERSION_SKEW_S`` of ``since`` is the anchor's own
    version and is not counted. Only the oldest, so a later real edit by the
    same person still counts; with no ``since_by`` nothing is dropped and the
    answer stays the over-reporting one.
    """
    out: Dict[str, Any] = {
        "checked": False,
        "complete": False,
        "attributable": bool(me_confirmed and me),
        "others": [],
        "versions": 0,
    }
    if not (table and sys_id):
        return out
    try:
        resp = sn_query(
            config,
            auth_manager,
            GenericQueryParams(
                table="sys_update_version",
                query=f"name={table}_{sys_id}",
                fields="sys_created_by,sys_created_on,state",
                orderby="-sys_created_on",
                limit=_EDITOR_HISTORY_LIMIT,
                offset=0,
                display_value=False,
            ),
        )
    except Exception as exc:  # best-effort: never mask the real failure
        logger.warning("Could not read version history for %s/%s: %s", table, sys_id, exc)
        return out

    rows = rows_of(resp)
    # Fewer rows than the cap => the server had no more to give => fully covered.
    complete = len(rows) < _EDITOR_HISTORY_LIMIT
    in_range: List[Tuple[str, str]] = []
    for row in rows:
        when = _display_str(row.get("sys_created_on")).strip()
        if since and when and when <= since:
            # Reached a version at/older than your anchor: everything after it has
            # been seen, so the range IS covered however many rows follow.
            complete = True
            break
        in_range.append((when, _display_str(row.get("sys_created_by")).strip()))
    if in_range and _is_anchor_version(in_range[-1], since, since_by):
        # The version your copy came from, written a beat after the record save.
        # Reaching it means the range back to the anchor is covered.
        in_range.pop()
        complete = True
    others: List[str] = []
    if out["attributable"]:
        for _, who in in_range:
            if who and who != me and who not in others:
                others.append(who)
    counted = len(in_range)
    return {
        "checked": True,
        # The change we know happened has to be IN there for the answer to mean
        # anything. Nothing in range => the history is not recording this record.
        "complete": complete and counted > 0,
        "attributable": out["attributable"],
        "others": others,
        "versions": counted,
    }


def _is_anchor_version(row: Tuple[str, str], since: str, since_by: str) -> bool:
    """Is this history row the version your anchor was taken from? See _editors_since."""
    when, who = row
    if not (since and since_by and who == since_by):
        return False
    try:
        fmt = "%Y-%m-%d %H:%M:%S"
        lag = (datetime.strptime(when, fmt) - datetime.strptime(since, fmt)).total_seconds()
    except ValueError:
        # An unparseable stamp proves nothing either way; keep the row counted.
        return False
    return 0 < lag <= _ANCHOR_VERSION_SKEW_S


def _record_update_set_hold(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    sys_id: str,
    me: str,
) -> Tuple[Optional[Dict[str, str]], bool]:
    """The newest update set that CURRENTLY holds a change to this record, if it
    is still open and owned by a DIFFERENT user.

    Record-level *membership* check (sys_update_xml) decided against the LIVE
    remote — not the local download baseline and not the time-window concurrent
    guard. So it catches a record locked in someone else's open update set even
    when that edit is old, and reports it as released once that set is committed.
    That is the whole point: a hold that was true at download but committed by
    push time must NOT keep reading as a conflict.

    Returns ``(hold, determined)``. ``determined`` is False when the question was
    not actually answered — no table/sys_id to ask about, the query failed (ACL on
    sys_update_xml is common on a locked-down instance), or the row came back
    without a readable set name.

    That split exists because this used to return a bare None for SIX different
    reasons, three of which are "we could not find out", and the caller printed
    all of them as "no one is holding this record now" — right before offering a
    forced overwrite as safe. A denied read became a clearance.
    """
    if not (table and sys_id):
        return None, False
    try:
        resp = sn_query(
            config,
            auth_manager,
            GenericQueryParams(
                table="sys_update_xml",
                query=f"name={table}_{sys_id}",
                fields="update_set.name,update_set.state,sys_updated_by",
                orderby="-sys_updated_on",
                limit=1,
                offset=0,
                display_value=True,
            ),
        )
    except Exception as exc:  # best-effort diagnostic; never mask the real failure
        logger.warning("Could not resolve update-set hold for %s/%s: %s", table, sys_id, exc)
        return None, False
    rows = rows_of(resp)
    if not rows:
        return None, True  # asked, and this record has never been captured
    row = rows[0]
    state = _display_str(row.get("update_set.state")).strip().lower()
    set_name = _display_str(row.get("update_set.name")).strip()
    holder = _display_str(row.get("sys_updated_by")).strip()
    # A committed/closed set no longer holds the record — the change is released,
    # so this is NOT a live hold (the "A committed, nobody holds it now" case).
    if state in ("complete", "committed", "closed", "ignore"):
        return None, True  # released — genuinely not a live hold
    if not set_name:
        return None, False  # a row we could not read is not an all-clear
    # Your own open update set is not a cross-user hold.
    if me and holder and holder == me.strip():
        return None, True
    return {
        "update_set": set_name,
        "held_by": holder or "unknown",
        "state": state or "in progress",
    }, True


def _batch_fetch_updated_on(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    sys_ids: List[str],
) -> Dict[str, Dict[str, str]]:
    """Batch-fetch sys_updated_on + sys_updated_by for many sys_ids.

    Returns {sys_id: {"on": <timestamp>, "by": <user_name>}}. The "by" surfaces
    who last changed the remote — directly useful when a diff reports drift.
    """
    return _batch_fetch_updated_on_multi(config, auth_manager, {table: sys_ids}).get(table, {})


def _batch_fetch_updated_on_multi(
    config: ServerConfig,
    auth_manager: AuthManager,
    ids_by_table: Dict[str, List[str]],
) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Timestamps/attribution for MANY tables' sys_ids in ONE round trip.

    Returns {table: {sys_id: {"on":…, "by":…}}}. Every table's sys_idIN chunks
    ride one batch POST (the _verdict_scan recipe — issue #68 item 1: the
    default directory scan used to pay one batch per table dir); a chunk the
    batch did not service falls back to a direct query, never a half state.
    """
    specs: List[Tuple[str, str]] = []
    chunk_index: Dict[str, Tuple[str, List[str]]] = {}
    for table, sys_ids in ids_by_table.items():
        chunks = [sys_ids[i : i + 100] for i in range(0, len(sys_ids), 100)]
        for i, chunk in enumerate(chunks):
            rid = f"{table}:{i}"
            chunk_index[rid] = (table, chunk)
            specs.append((rid, _table_chunk_url(table, chunk, [])))
    if not specs:
        return {}
    batch = batch_get(config, auth_manager, specs)
    result: Dict[str, Dict[str, Dict[str, str]]] = {}
    for rid, (table, chunk) in chunk_index.items():
        served = (batch or {}).get(rid)
        rows: Optional[List[Dict[str, Any]]] = None
        if served and served.get("status_code") == 200 and isinstance(served.get("body"), dict):
            rows = served["body"].get("result")
        if rows is None:
            params = GenericQueryParams(
                table=table,
                query=f"sys_idIN{','.join(chunk)}",
                fields="sys_id,sys_updated_on,sys_updated_by",
                limit=len(chunk),
                offset=0,
                display_value=False,
            )
            rows = rows_of(sn_query(config, auth_manager, params))
        per_table = result.setdefault(table, {})
        for row in rows:
            sid = str(row.get("sys_id") or "")
            if sid:
                per_table[sid] = {
                    "on": str(row.get("sys_updated_on") or ""),
                    "by": _display_str(row.get("sys_updated_by")),
                }
    return result


def _find_table_dirs(root: Path, table_name: str) -> List[Path]:
    """Find all directories containing _map.json for a given table under root."""
    found: List[Path] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        candidate = child / table_name
        if candidate.is_dir() and (candidate / "_map.json").exists():
            found.append(candidate)
    direct = root / table_name
    if direct.is_dir() and (direct / "_map.json").exists() and direct not in found:
        found.append(direct)
    return found


def _scan_download_root(
    config: ServerConfig,
    auth_manager: AuthManager,
    root: Path,
) -> Dict[str, Any]:
    """Scan a download root directory and return change summary for all components."""
    origin_url = _resolve_origin_url(root)
    if origin_url and origin_url.rstrip("/") != config.instance_url.rstrip("/"):
        # Lead with the fix (read-only diff): the LLM otherwise retries the same
        # call repeatedly. First sentence = the exact retry.
        return {
            "error": (
                f"Retry this diff with {_instance_retry_hint(origin_url)}. Reason: this "
                f"directory is from '{origin_url}' but the current connection is "
                f"'{config.instance_url}'."
            )
        }

    components: List[Dict[str, Any]] = []

    # Collect → fuse → judge (the _verdict_scan shape): gather every table
    # dir's ids first, fetch ALL tables' timestamps in one batch round trip,
    # then judge per component. Previously each (table, dir) paid its own
    # batch call — T round trips for a T-table scope (issue #68 item 1).
    dir_entries: List[Tuple[str, Path, Dict[str, str], SyncMeta]] = []
    ids_by_table: Dict[str, List[str]] = {}
    for table_name in sorted(_all_supported_tables()):
        for table_dir in _find_table_dirs(root, table_name):
            map_data = _read_map_json(table_dir)
            if not map_data:
                continue
            dir_entries.append((table_name, table_dir, map_data, _read_sync_meta(table_dir)))
            seen = ids_by_table.setdefault(table_name, [])
            seen.extend(sid for sid in map_data.values() if sid not in seen)

    remote_by_table = _batch_fetch_updated_on_multi(config, auth_manager, ids_by_table)

    for table_name, table_dir, map_data, sync_meta in dir_entries:
        remote_meta = remote_by_table.get(table_name, {})
        for name, sys_id in map_data.items():
            meta = _meta_for(sync_meta, name, str(sys_id or ""))
            local_updated_on = meta.get("sys_updated_on", "")
            downloaded_at = meta.get("downloaded_at", "")
            rmeta = remote_meta.get(sys_id, {})
            remote_updated_on = rmeta.get("on", "")
            remote_updated_by = rmeta.get("by", "")
            has_sync_meta = bool(local_updated_on)

            # Folder layout (<table>/<name>/<field>.<ext>, or
            # <table>/<qualifier>/<name>/<field>.<ext> for qualified types) is
            # what the downloaders write for every table; single-file tables also
            # accept the historical flat "<name>.<suffix>". Both shapes resolve here.
            fields = _component_field_files(table_dir, name, table_name)
            local_files = [str(p) for p in fields.values()]

            if not local_files:
                continue

            # "Did I edit this?" is answered by the per-field content sha — the same
            # anchor sn_health and the push gate use. This surface used to answer it
            # from file mtime vs downloaded_at, and disagreed with both: the
            # downloaders stamp downloaded_at once, before the loop that writes the
            # files, so every record written after that instant read as edited the
            # moment the download finished. mtime survives only where there is no
            # sha to compare (legacy trees) — it is evidence, not the authority.
            stored_shas = meta.get("field_shas") or {}
            local_modified = False
            if stored_shas:
                for field_name, fpath in fields.items():
                    stored = stored_shas.get(field_name)
                    if not stored:
                        continue
                    try:
                        if field_sha(fpath.read_text(encoding="utf-8")) != stored:
                            local_modified = True
                            break
                    except (OSError, UnicodeDecodeError):
                        continue
            elif downloaded_at:
                try:
                    dl_time = datetime.fromisoformat(downloaded_at.replace("Z", "+00:00"))
                    for fp in local_files:
                        mtime = datetime.fromtimestamp(Path(fp).stat().st_mtime, tz=UTC)
                        if mtime > dl_time:
                            local_modified = True
                            break
                except (ValueError, OSError):
                    pass

            remote_newer = (
                has_sync_meta and remote_updated_on and remote_updated_on > local_updated_on
            )

            if remote_newer and local_modified:
                status = "conflict"
            elif remote_newer:
                status = "remote_newer"
            elif local_modified:
                status = "local_modified"
            elif not has_sync_meta:
                status = "unknown"
            else:
                status = "unchanged"

            component = {
                "name": name,
                "table": table_name,
                "sys_id": sys_id,
                "status": status,
                "local_files": sorted(local_files),
                "remote_updated_on": remote_updated_on,
                "local_updated_on": local_updated_on,
            }
            # Surface who last changed the remote only on drift (token economy).
            if remote_updated_by and status in ("conflict", "remote_newer"):
                component["remote_updated_by"] = remote_updated_by
            components.append(component)

    status_counts: Dict[str, int] = {}
    for c in components:
        s = c["status"]
        status_counts[s] = status_counts.get(s, 0) + 1

    return {
        "mode": "scan",
        "directory": str(root),
        "instance": config.instance_url,
        "components": components,
        "summary": {"total": len(components), **status_counts},
    }


def _component_field_files(table_dir: Path, name: str, table_name: str) -> Dict[str, Path]:
    """field_name -> on-disk file for one downloaded component. Local-only, no network."""
    fields: Dict[str, Path] = {}
    safe = _safe_rel_path(name)
    # The _map key is normally the folder itself; _safe_name would rewrite
    # non-ASCII letters a configuration-type folder keeps.
    literal = name and ".." not in name.split("/") and (table_dir / name).is_dir()
    folder = table_dir / name if literal else table_dir / safe
    folder_map = _folder_layout_field_map(table_name) or {}
    for filename, field_name in folder_map.items():
        fpath = folder / filename
        if fpath.exists():
            fields[field_name] = fpath
    if not fields and table_name in SINGLE_FILE_TABLES:
        flat_map = TABLE_FILE_FIELD_MAP.get(table_name, {})
        for suffix_pattern, field_name in flat_map.items():
            if suffix_pattern.startswith("."):
                fpath = table_dir / f"{safe}{suffix_pattern}"
                if fpath.exists():
                    fields[field_name] = fpath
    return fields


def _enumerate_local_components(root: Path) -> Dict[Tuple[str, str], Dict[str, Path]]:
    """(table, name) -> {field: file path} for every downloaded component under root."""
    return {key: fields for key, (fields, _d, _s) in _enumerate_with_dirs(root).items()}


@lru_cache(maxsize=1)
def _config_record_tables() -> frozenset:
    """Tables downloaded as whole configuration records (source_tools)."""
    from .source_tools import SOURCE_CONFIG

    return frozenset(cfg["table"] for cfg in SOURCE_CONFIG.values() if cfg.get("config_record"))


# The pseudo-field a configuration record is compared by: its _metadata.json.
_METADATA_FIELD = "_metadata"


def _enumerate_with_dirs(
    root: Path, *, include_config: bool = False
) -> Dict[Tuple[str, str], Tuple[Dict[str, Path], Path, str]]:
    """(table, name) -> (field files, its table dir, its sys_id).

    include_config is the comparison view: configuration records join (their
    content is _metadata.json, field ``_metadata``), and every record carries
    its _metadata.json — a record with no body file (an ACL whose difference is
    its roles, a script include with an empty script) is still a record. Nothing
    pushes that file. A name two scopes share under one root is told apart by
    its scope folder.
    """
    out: Dict[Tuple[str, str], Tuple[Dict[str, Path], Path, str]] = {}
    config_tables = _config_record_tables() if include_config else frozenset()
    for table_name in sorted(_all_supported_tables() | config_tables):
        for table_dir in _find_table_dirs(root, table_name):
            for name, sys_id in _read_map_json(table_dir).items():
                fields = _component_field_files(table_dir, name, table_name)
                if include_config and ".." not in name.split("/"):
                    # The _map key IS the folder the downloader wrote, already
                    # sanitized — and kept in any script, which _safe_name is not.
                    meta = table_dir / name / "_metadata.json"
                    if not meta.is_file() and fields:
                        meta = next(iter(fields.values())).parent / "_metadata.json"
                    if meta.is_file():
                        fields[_METADATA_FIELD] = meta
                if fields:
                    key = (table_name, name)
                    if key in out:
                        key = (table_name, f"{table_dir.parent.name}/{name}")
                    out[key] = (fields, table_dir, str(sys_id or ""))
    return out


# Values that differ between instances without anyone changing the record.
_COMPARE_NOISE_KEYS = frozenset({"downloaded_at", "sys_package", "sys_domain_path"})
# A record re-created per instance (paired by its natural key, not its sys_id)
# carries its own id in these.
_PER_INSTANCE_IDENTITY_KEYS = frozenset({"sys_id", "sys_update_name", "sys_user"})


@lru_cache(maxsize=1)
def _table_noise_keys() -> Dict[str, frozenset]:
    from .source_tools import _CATALOG_CONFIG_TYPES, SOURCE_CONFIG

    noise: Dict[str, frozenset] = {"sys_dictionary": frozenset({"sizeclass"})}
    for source_type in _CATALOG_CONFIG_TYPES:
        noise[SOURCE_CONFIG[source_type]["table"]] = frozenset({"version"})
    return noise


def _load_metadata(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    try:
        data = json_fast.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# Dictionary attributes a plugin adds by itself (Edge Encryption sets this on
# every column it can encrypt): a fact about the instance's plugins, not a
# change to the field. Measured on a dev/qa pair: 29 of 30 attribute
# differences were this key alone.
_PLATFORM_ATTRIBUTE_KEYS = frozenset({"edge_encryption_enabled"})


def _text_equal(left: Any, right: Any) -> bool:
    """Equal once line endings and runs of whitespace are normalized.

    Text and HTML values pick up CRLF and re-spaced markup on the way through
    another instance's editor; measured, 8 of 9 "different" descriptions and
    instructions were only that.
    """
    if isinstance(left, str) and isinstance(right, str):
        return " ".join(left.replace("\r\n", "\n").split()) == " ".join(
            right.replace("\r\n", "\n").split()
        )
    return left == right


def _attribute_map(value: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in str(value or "").split(","):
        if part.strip():
            key, _, val = part.partition("=")
            out[key.strip()] = val.strip()
    return out


def _metadata_key_changes(
    left: Path, right: Path, *, table: str = "", same_record: bool = True
) -> Tuple[List[str], List[str]]:
    """(`_metadata.<key>` that differ, platform-only differences).

    Stamps that move on every save are not a change anyone made, nor are the
    per-instance values in _COMPARE_NOISE_KEYS, nor ``sys_name`` (a display
    value derived from the caption, the table or the session language). Text is
    compared with whitespace normalized. A reference whose dot-walked values
    (``view.name`` beside ``view``) all agree points at the same thing by a
    different sys_id; and a record paired by its natural key rather than its
    sys_id (same_record=False) differs in its own identity by design.
    ``attributes`` is compared key by key, and a key a plugin adds on its own
    is returned apart. A file that does not parse is reported whole.
    """
    from .source_tools import CONFIG_VOLATILE_FIELDS

    lm, rm = _load_metadata(left), _load_metadata(right)
    if lm is None or rm is None:
        return [_METADATA_FIELD], []
    skip = (
        set(CONFIG_VOLATILE_FIELDS)
        | _COMPARE_NOISE_KEYS
        | {"sys_name"}
        | _table_noise_keys().get(table, set())
    )
    if not same_record:
        skip |= _PER_INSTANCE_IDENTITY_KEYS
    keys = sorted((set(lm) | set(rm)) - skip)
    for key in [k for k in keys if "." not in k]:
        walks = [k for k in keys if k.startswith(key + ".")]
        if walks and all(_text_equal(lm.get(w), rm.get(w)) for w in walks):
            skip.add(key)
    changes: List[str] = []
    platform: List[str] = []
    for key in keys:
        if key in skip or _text_equal(lm.get(key), rm.get(key)):
            continue
        if key == "attributes":
            la, ra = _attribute_map(lm.get(key)), _attribute_map(rm.get(key))
            for attr in sorted(set(la) | set(ra)):
                if la.get(attr) != ra.get(attr):
                    name = f"{_METADATA_FIELD}.attributes.{attr}"
                    (platform if attr in _PLATFORM_ATTRIBUTE_KEYS else changes).append(name)
            continue
        changes.append(f"{_METADATA_FIELD}.{key}")
    return changes, platform


def _download_record(table_dir: Path, run: str = "full") -> Dict[str, Any]:
    """The *run* (``full`` / ``last_subset``) in ``<table>/_download.json``, or {}."""
    try:
        data = json_fast.loads((table_dir / "_download.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rec = data.get(run) if isinstance(data, dict) else None
    return rec if isinstance(rec, dict) else {}


def _subset_absence_proof(present_dir: Path, other_dir: Path, name: str) -> Tuple[bool, str]:
    """The same proof from two FILTERED downloads (tables= / sys_ids=).

    Sound only when both sides ran the same query, the other read all of it,
    and this record was written by that run on this side — a record left over
    from an earlier, wider download may sit outside the query, where the other
    side never looked.
    """
    other = _download_record(other_dir, "last_subset")
    mine = _download_record(present_dir, "last_subset")
    if not other or not mine:
        return False, "other side has no complete-download record for this table (re-download)"
    if not other.get("complete"):
        return False, (
            f"other side read {other.get('records_read')} of "
            f"{other.get('server_total')} records for this table"
        )
    if mine.get("query") != other.get("query"):
        return False, "the two sides were downloaded with different queries"
    try:
        meta = json_fast.loads((present_dir / "_sync_meta.json").read_text(encoding="utf-8"))
        written = str((meta.get(name) or {}).get("downloaded_at") or "")
    except (OSError, ValueError, AttributeError):
        written = ""
    if not written or written < str(mine.get("downloaded_at") or ""):
        return False, "this record predates this side's last download of the table"
    return True, ""


def _table_dir_instance_url(table_dir: Path) -> str:
    """Base URL of the instance a table dir was downloaded from, or "".

    Recorded in _download.json since it was added. An older tree is matched by
    the rule that named it — ``temp/<first host label>/<scope>/<table>`` —
    against the configured instances; anything that does not match exactly one
    is left without a link rather than given a guessed one.
    """
    data: Any = {}
    try:
        data = json_fast.loads((table_dir / "_download.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if isinstance(data, dict):
        for key in ("full", "last_subset"):
            url = str((data.get(key) or {}).get("instance_url") or "")
            if url:
                return url.rstrip("/")
    label = table_dir.parent.parent.name.lower()
    try:
        entries = load_instance_config_env(os.getenv(INSTANCE_CONFIG_ENV))
    except (ValueError, TypeError):
        return ""
    matches = {
        str(e.get("url") or "").rstrip("/")
        for e in entries.values()
        if (urlparse(str(e.get("url") or "")).hostname or "").split(".")[0].lower() == label
    }
    return matches.pop() if len(matches) == 1 else ""


def _record_link(table_dir: Path, table: str, sys_id: str) -> str:
    base = _table_dir_instance_url(table_dir)
    return f"{base}/{table}.do?sys_id={sys_id}" if base and sys_id else ""


NEVER_DOWNLOADED = "never downloaded"
# Records named per coverage gap; past this the count stands alone.
_GAP_NAMES = 20


def _absence_proof(
    present_dir: Path, present_root: Path, other_root: Path, name: str = ""
) -> Tuple[bool, str]:
    """Is a record missing under *other_root* proven absent on that instance?

    Only when the other side read the same table dir completely under the same
    query. Otherwise the record may simply not have been fetched — an unread
    table, a capped or ACL-short read, a subset download — and "only in" would
    be a claim nobody checked.
    """
    try:
        other_dir = other_root / present_dir.relative_to(present_root)
    except ValueError:
        return False, "table dir is not under its root"
    if not other_dir.is_dir():
        # Not "missing there": nobody ever downloaded this table (or this whole
        # scope) on that side, so nothing was looked for.
        what = "scope" if not other_dir.parent.is_dir() else "table"
        return False, f"{NEVER_DOWNLOADED}: this {what} was never downloaded on that side"
    other = _download_record(other_dir)
    if not other:
        return _subset_absence_proof(present_dir, other_dir, name)
    if not other.get("complete"):
        return False, (
            f"other side read {other.get('records_read')} of "
            f"{other.get('server_total')} records for this table"
        )
    mine = _download_record(present_dir)
    if mine and mine.get("query") != other.get("query"):
        return False, "the two sides were downloaded with different queries"
    return True, ""


def _only_in_entry(
    table: str,
    name: str,
    side: str,
    hit: Tuple[Dict[str, Path], Path, str],
    present_root: Path,
    other_root: Path,
) -> Dict[str, Any]:
    _fields, table_dir, sys_id = hit
    proven, why = _absence_proof(table_dir, present_root, other_root, name)
    entry: Dict[str, Any] = {
        "table": table,
        "name": name,
        "sys_id": sys_id,
        "status": f"only_in_{side}" if proven else f"only_in_{side}_unconfirmed",
    }
    link = _record_link(table_dir, table, sys_id)
    if link:
        entry[f"{side}_url"] = link
    if not proven:
        entry["because"] = why
    return entry


def _diff_field_files(
    left_fields: Dict[str, Path],
    right_fields: Dict[str, Path],
    context_lines: int,
    *,
    with_bodies: bool,
) -> List[Dict[str, Any]]:
    """Diff two field->Path maps on disk. with_bodies=False returns status only."""
    diffs: List[Dict[str, Any]] = []
    for field_name in sorted(set(left_fields) | set(right_fields)):
        lp = left_fields.get(field_name)
        rp = right_fields.get(field_name)
        left = lp.read_text(encoding="utf-8") if lp and lp.exists() else None
        right = rp.read_text(encoding="utf-8") if rp and rp.exists() else None
        if left is None:
            diffs.append({"field": field_name, "status": "only_in_right"})
            continue
        if right is None:
            diffs.append({"field": field_name, "status": "only_in_left"})
            continue
        as_json = is_json_field_file(lp or rp)  # type: ignore[arg-type]
        if _bodies_match(left, right, as_json=as_json):
            diffs.append({"field": field_name, "status": "unchanged"})
            continue
        entry: Dict[str, Any] = {"field": field_name, "status": "modified"}
        if with_bodies:
            entry.update(
                paged_diff(
                    right,
                    left,
                    old_label=f"right/{field_name}",
                    new_label=f"left/{field_name}",
                    context_lines=context_lines,
                    max_lines=MAX_DIFF_LINES,
                )
            )
            entry["left_lines"] = len(left.splitlines())
            entry["right_lines"] = len(right.splitlines())
        diffs.append(entry)
    return diffs


_Hit = Tuple[Dict[str, Path], Path, str]


def _natural_name(name: str, sys_id: str) -> str:
    """The key a record is matched across instances by.

    A configuration row is re-created on each instance, so its sys_id differs
    and the folder name (its natural key) is what pairs it — less the
    ``.<sys_id[:8]>`` a duplicate key got, and folded the way a disk folds
    names (case, NFC), the same rule the downloader names folders by.
    """
    from ..utils.download_map import folder_key

    tail = "." + sys_id[:8]
    if sys_id and name.endswith(tail):
        name = name[: -len(tail)]
    return folder_key(name)


def _personal_layouts(comps: Dict[Tuple[str, str], _Hit]) -> Set[Tuple[str, str]]:
    """List layouts a user saved for themselves (sys_user set), with their columns.

    A personal list is one person's preference, not the instance's
    configuration, so it is counted apart rather than compared.
    """
    personal: Set[Tuple[str, str]] = set()
    list_ids: Set[str] = set()
    for key, (fields, _d, sys_id) in comps.items():
        if key[0] == "sys_ui_list":
            meta = _load_metadata(fields.get(_METADATA_FIELD)) or {}
            if str(meta.get("sys_user") or ""):
                personal.add(key)
                list_ids.add(sys_id)
    if list_ids:
        for key, (fields, _d, _s) in comps.items():
            if key[0] == "sys_ui_list_element":
                meta = _load_metadata(fields.get(_METADATA_FIELD)) or {}
                if str(meta.get("list_id") or "") in list_ids:
                    personal.add(key)
    return personal


def _pair_by_natural_key(
    left_comps: Dict[Tuple[str, str], _Hit], right_comps: Dict[Tuple[str, str], _Hit]
) -> List[Tuple[str, str, Optional[_Hit], Optional[_Hit], str]]:
    """(table, name, left, right, right_name): sys_id, then exact name, then natural key.

    The natural-key match is taken only when it is unique on both sides —
    two candidates for one key are left unpaired rather than guessed.
    """
    pairs: List[Tuple[str, str, Optional[_Hit], Optional[_Hit], str]] = []
    lone_l = dict(left_comps)
    lone_r = dict(right_comps)

    # The same sys_id is the same record whatever its folder is called now: a
    # rename, a changed caption, a collision suffix on one side only.
    def by_id(comps: Dict[Tuple[str, str], _Hit]) -> Dict[Tuple[str, str], List[Tuple[str, str]]]:
        out: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        for key, hit in comps.items():
            if hit[2]:
                out.setdefault((key[0], hit[2]), []).append(key)
        return out

    ids_r = by_id(lone_r)
    for ident, lkeys in by_id(lone_l).items():
        rkeys = ids_r.get(ident, [])
        if len(lkeys) == 1 and len(rkeys) == 1:
            lk, rk = lkeys[0], rkeys[0]
            pairs.append((lk[0], lk[1], lone_l.pop(lk), lone_r.pop(rk), rk[1]))
    for key in sorted(set(lone_l) & set(lone_r)):
        pairs.append((key[0], key[1], lone_l.pop(key), lone_r.pop(key), key[1]))

    def index(lone: Dict[Tuple[str, str], _Hit]) -> Dict[Tuple[str, str], List[Tuple[str, str]]]:
        out: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        for key, hit in lone.items():
            out.setdefault((key[0], _natural_name(key[1], hit[2])), []).append(key)
        return out

    idx_l, idx_r = index(lone_l), index(lone_r)
    for nat, lkeys in idx_l.items():
        rkeys = idx_r.get(nat, [])
        if len(lkeys) == 1 and len(rkeys) == 1:
            lk, rk = lkeys[0], rkeys[0]
            pairs.append((lk[0], lk[1], lone_l.pop(lk), lone_r.pop(rk), rk[1]))
    pairs += [(k[0], k[1], v, None, "") for k, v in lone_l.items()]
    pairs += [(k[0], k[1], None, v, k[1]) for k, v in lone_r.items()]
    return sorted(pairs, key=lambda p: (p[0], p[1]))


def _update_name(table: str, hit: _Hit) -> str:
    """The sys_update_xml name a change to this record is recorded under, or "".

    The record's own sys_update_name is the authority: configuration rows use
    names like ``sys_dictionary_<table>_<element>`` or
    ``sys_ui_list_<table>_<view>``, not ``<table>_<sys_id>`` (measured). Rows
    with none (choices, form and list elements) are recorded under a parent's
    update, so no name is claimed for them. Code records follow
    ``<sys_class_name>_<sys_id>``.
    """
    meta = _load_metadata(hit[0].get(_METADATA_FIELD)) or {}
    own = str(meta.get("sys_update_name") or "")
    if own:
        return own
    if table in _config_record_tables() or not hit[2]:
        return ""
    # A parent-table download holds subclass rows too (a catalog UI policy in
    # sys_ui_policy); the update is recorded under the record's own class.
    return f"{meta.get('sys_class_name') or table}_{hit[2]}"


# A child row with no update of its own is recorded under its parent's.
_PARENT_REF = {
    "sys_ui_list_element": ("list_id", "sys_ui_list"),
    "sys_ui_element": ("sys_ui_section", "sys_ui_section"),
    "sys_ui_related_list_entry": ("list_id", "sys_ui_related_list"),
}


def _parent_ref(table: str, hit: _Hit) -> Dict[str, str]:
    """Where a child row's change is recorded: the parent's update name when it
    follows from the row (a choice's ``sys_choice_<table>_<field>``), else the
    parent record to read it from. {} when neither is on the row."""
    meta = _load_metadata(hit[0].get(_METADATA_FIELD)) or {}
    if table == "sys_choice" and meta.get("name") and meta.get("element"):
        return {"update_name": f"sys_choice_{meta['name']}_{meta['element']}"}
    ref = _PARENT_REF.get(table)
    if ref and meta.get(ref[0]):
        return {"table": ref[1], "sys_id": str(meta[ref[0]])}
    return {}


def _anchor_entry(hit: _Hit, cache: Dict[Path, Dict[str, Dict[str, Any]]]) -> Dict[str, Any]:
    """The record's _sync_meta entry, by sys_id, or {}."""
    table_dir = hit[1]
    if table_dir not in cache:
        meta = _load_metadata(table_dir / "_sync_meta.json") or {}
        cache[table_dir] = {
            str(e.get("sys_id") or ""): e for e in meta.values() if isinstance(e, dict)
        }
    return cache[table_dir].get(hit[2], {})


def _anchor_shas(hit: _Hit, cache: Dict[Path, Dict[str, Dict[str, Any]]]) -> Dict[str, str]:
    shas = _anchor_entry(hit, cache).get("field_shas") or {}
    return {str(k): str(v) for k, v in shas.items() if v} if isinstance(shas, dict) else {}


def _file_sha(path: Path) -> str:
    try:
        return field_sha(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""


def _fill_call(table: str, root: Path, scope: str, collections: Set[str]) -> str:
    """The download that would let *root* prove or disprove a record's absence."""
    from .source_tools import _SOURCE_FAMILIES, SOURCE_CONFIG

    family = next(
        (
            fam
            for fam, types in _SOURCE_FAMILIES.items()
            for t in types
            if SOURCE_CONFIG.get(t, {}).get("table") == table
        ),
        "",
    )
    if not family:
        call = f"download_portal_sources(scope='{scope}')"
    else:
        tables = f", tables={sorted(collections)[:20]}" if collections else ""
        call = f"download_server_sources(scope='{scope}', families=['{family}']{tables})"
    return f"{call} on the instance of {root}"


def _drop_duplicate_copies(
    comps: Dict[Tuple[str, str], Tuple[Dict[str, Path], Path, str]],
    other: Dict[Tuple[str, str], Tuple[Dict[str, Path], Path, str]],
) -> int:
    """One record held in two scope folders on one side is ONE record.

    Measured: a global portal download wrote three sn_std_tkt widgets under
    global/ as well, so the dev side held each twice. sys_id pairing needs a
    unique id, so the copies paired by name with the wrong folder and the
    other copy read as missing on the right. The copy kept is the one in the
    scope folder the other side holds it in; otherwise the first. Returns how
    many copies were set aside.
    """
    by_id: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for key, (_fields, _dir, sys_id) in comps.items():
        if sys_id:
            by_id.setdefault((key[0], sys_id), []).append(key)
    other_scopes: Dict[Tuple[str, str], Set[str]] = {}
    for key, (_fields, table_dir, sys_id) in other.items():
        if sys_id:
            other_scopes.setdefault((key[0], sys_id), set()).add(table_dir.parent.name)
    dropped = 0
    for id_key, keys in by_id.items():
        if len(keys) < 2:
            continue
        scopes = other_scopes.get(id_key, set())
        keep = next((k for k in keys if comps[k][1].parent.name in scopes), keys[0])
        for key in keys:
            if key != keep:
                comps.pop(key)
                dropped += 1
    return dropped


def _diff_local_roots(
    left: Path, right: Path, context_lines: int, tables: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Diff two download roots component-by-component, no network. Summary only.

    'left' is `path`, 'right' is `compare_to`. Bodies stay on disk — per-component
    status + which fields differ (names), not the diff text. Drill into one
    component with path=<that file/dir>, compare_to=<right root> for full bodies.

    Records pair by folder name, then by natural key (configuration rows are
    re-created per instance, so their sys_ids differ). Identical components are
    counted, not listed; every listed one links to the record on each instance.
    "only_in_<side>" is printed only when the other side read that table
    completely under the same query (its _download.json). What could not be
    proven is not listed per record: it is a coverage gap per table, with the
    download that would fill it. Personal list layouts are counted apart.
    """
    left_comps = _enumerate_with_dirs(left, include_config=True)
    right_comps = _enumerate_with_dirs(right, include_config=True)
    if tables:
        wanted = set(tables)
        left_comps = {k: v for k, v in left_comps.items() if k[0] in wanted}
        right_comps = {k: v for k, v in right_comps.items() if k[0] in wanted}
    duplicates = _drop_duplicate_copies(left_comps, right_comps)
    duplicates += _drop_duplicate_copies(right_comps, left_comps)
    personal = {
        "left": _personal_layouts(left_comps),
        "right": _personal_layouts(right_comps),
    }
    for key in personal["left"]:
        left_comps.pop(key, None)
    for key in personal["right"]:
        right_comps.pop(key, None)
    components: List[Dict[str, Any]] = []
    status_counts: Dict[str, int] = {}
    gaps: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    anchors: Dict[Path, Dict[str, Dict[str, Any]]] = {}
    local_edits: List[Dict[str, Any]] = []
    stale: List[Dict[str, Any]] = []
    platform_diffs: List[Dict[str, Any]] = []
    for table, name, lhit, rhit, right_name in _pair_by_natural_key(left_comps, right_comps):
        if lhit is None or rhit is None:
            side, hit, present, other = (
                ("right", rhit, right, left) if lhit is None else ("left", lhit, left, right)
            )
            assert hit is not None
            entry = _anchor_entry(hit, anchors)
            if entry.get("outside_query_at"):
                # Its own side's last complete read did not return it: a copy
                # left from an older download, not proof of anything now.
                stale.append(
                    {
                        "side": side,
                        "table": table,
                        "name": right_name or name,
                        "outside_query_at": entry["outside_query_at"],
                    }
                )
                continue
            comp = _only_in_entry(table, right_name or name, side, hit, present, other)
            comp["update_name"] = _update_name(table, hit)
            if not comp["update_name"]:
                parent = _parent_ref(table, hit)
                if parent:
                    comp["parent_ref"] = parent
            if comp["status"].endswith("_unconfirmed"):
                missing_in = "left" if side == "right" else "right"
                # The scope folder the record sits in on the side that has it.
                scope = hit[1].parent.name
                gap = gaps.setdefault(
                    (missing_in, scope, table),
                    {
                        "missing_in": missing_in,
                        "scope": scope,
                        "table": table,
                        "records": 0,
                        "because": comp.get("because", ""),
                        "_collections": set(),
                    },
                )
                gap["records"] += 1
                if len(gap.setdefault("names", [])) < _GAP_NAMES:
                    gap["names"].append(right_name or name)
                meta = _load_metadata(hit[0].get(_METADATA_FIELD)) or {}
                if meta.get("collection"):
                    gap["_collections"].add(str(meta["collection"]))
                continue
            status_counts[comp["status"]] = status_counts.get(comp["status"], 0) + 1
            components.append(comp)
            continue
        field_diffs = _diff_field_files(lhit[0], rhit[0], context_lines, with_bodies=False)
        # An instance comparison is between what each SERVER holds. A body
        # either side edited locally is not the server's: where both anchors
        # recorded the field, their shas decide, and the edit is listed apart.
        lanchor = _anchor_shas(lhit, anchors)
        ranchor = _anchor_shas(rhit, anchors)
        edited: Dict[str, List[str]] = {}
        for d in field_diffs:
            f = d["field"]
            if f == _METADATA_FIELD or f not in lanchor or f not in ranchor:
                continue
            for side, hit, anchor in (("left", lhit, lanchor), ("right", rhit, ranchor)):
                path_ = hit[0].get(f)
                if path_ is not None and _file_sha(path_) != anchor[f]:
                    edited.setdefault(side, []).append(f)
            d["status"] = "unchanged" if lanchor[f] == ranchor[f] else "modified"
        edited_fields = {f for fields in edited.values() for f in fields}
        for d in field_diffs:
            f = d["field"]
            if d["status"] != "modified" or f == _METADATA_FIELD or f in edited_fields:
                continue
            # Another instance's editor re-spaces code: an empty `link` body is
            # "{\n  \n}" on one side and "{  }" on the other (measured, 14 of
            # 15 widgets). A comparison of what the servers hold, not a push.
            try:
                same = _text_equal(
                    lhit[0][f].read_text(encoding="utf-8"), rhit[0][f].read_text(encoding="utf-8")
                )
            except (OSError, KeyError):
                same = False
            if same:
                d["status"] = "unchanged"
        if edited:
            local_edits.append({"table": table, "name": name, **edited})
        changed = []
        for d in field_diffs:
            if d["status"] == "unchanged":
                continue
            if d["field"] == _METADATA_FIELD and d["status"] == "modified":
                # Name the values that differ, not the file — and a file
                # that differs only in its stamps is not a difference.
                meta_changes, platform = _metadata_key_changes(
                    lhit[0][_METADATA_FIELD],
                    rhit[0][_METADATA_FIELD],
                    table=table,
                    same_record=lhit[2] == rhit[2],
                )
                changed += meta_changes
                if platform:
                    platform_diffs.append({"table": table, "name": name, "fields": platform})
            else:
                changed.append(d["field"])
        status = "different" if changed else "identical"
        status_counts[status] = status_counts.get(status, 0) + 1
        if not changed:
            continue
        comp = {
            "table": table,
            "name": name,
            "sys_id": lhit[2],
            "status": status,
            "changed_fields": changed,
        }
        if right_name != name:
            comp["right_name"] = right_name
        if rhit[2] != lhit[2]:
            comp["right_sys_id"] = rhit[2]
        comp["update_name"] = _update_name(table, lhit)
        if not comp["update_name"]:
            parent = _parent_ref(table, lhit)
            if parent:
                comp["parent_ref"] = parent
        for side, (_f, table_dir, sys_id) in (("left", lhit), ("right", rhit)):
            link = _record_link(table_dir, table, sys_id)
            if link:
                comp[f"{side}_url"] = link
        components.append(comp)
    total = sum(status_counts.values())
    by_table: Dict[str, Dict[str, int]] = {}
    for comp in components:
        row = by_table.setdefault(comp["table"], {})
        row[comp["status"]] = row.get(comp["status"], 0) + 1
    result: Dict[str, Any] = {
        "mode": "compare_local_roots",
        "left": str(left),
        "right": str(right),
        "components": components,
        # Listed records per table: a list cut by the response budget is
        # re-asked one table at a time with tables=[...].
        "summary": {"total": total, **status_counts},
    }
    if by_table:
        result["summary"]["by_table"] = by_table
    if gaps:
        coverage = []
        for (missing_in, scope, table), gap in sorted(gaps.items()):
            root = left if missing_in == "left" else right
            gap["fill"] = _fill_call(table, root, scope, gap.pop("_collections"))
            coverage.append(gap)
        result["coverage_gaps"] = coverage
        result["summary"]["unproven"] = sum(g["records"] for g in coverage)
        never = sum(g["records"] for g in coverage if NEVER_DOWNLOADED in g["because"])
        if never:
            result["summary"]["never_downloaded_on_other_side"] = never
        result["coverage_note"] = (
            "coverage_gaps: records present on one side whose absence on the other is NOT "
            "proven (that side did not read the table completely under the same query). "
            "They may exist there; run each 'fill' call, then compare again."
        )
    if platform_diffs:
        result["platform_differences"] = platform_diffs
        result["summary"]["platform_differences"] = len(platform_diffs)
    if local_edits:
        result["local_edits"] = local_edits
        result["local_edits_note"] = (
            "local_edits: fields edited on disk and not pushed. The comparison used each "
            "side's server body (its download anchor), not these files."
        )
    if stale:
        result["stale_local"] = stale
        result["summary"]["stale_local"] = len(stale)
        result["stale_note"] = (
            "stale_local: copies their own side's last complete download did not return "
            "(deleted elsewhere, moved to another scope, or out of its filter) — not compared."
        )
    if duplicates:
        result["summary"]["duplicate_copies_skipped"] = duplicates
    if personal["left"] or personal["right"]:
        result["summary"]["personal_layouts_excluded"] = {
            "left": len(personal["left"]),
            "right": len(personal["right"]),
        }
    return result


def _diff_local_component_vs_root(
    path: Path, right_root: Path, context_lines: int
) -> Dict[str, Any]:
    """Diff one local component (path) against its counterpart in another root. No network."""
    try:
        resolved = _resolve_local_path(path)
    except ValueError as e:
        return {"error": str(e)}
    right_dirs = _find_table_dirs(right_root, resolved.table)
    right_fields: Dict[str, Path] = {}
    for table_dir in right_dirs:
        right_fields = _component_field_files(table_dir, resolved.name, resolved.table)
        if right_fields:
            break
    if not right_fields:
        return {
            "error": (
                f"'{resolved.name}' ({resolved.table}) not found under compare_to root "
                f"{right_root}. Download the same scope there first."
            )
        }
    # Mirror the field scope of `path`: a single-file path resolves to one field,
    # a whole record dir to all — don't surface the other side's extra fields.
    right_fields = {f: p for f, p in right_fields.items() if f in resolved.fields}
    diffs = _diff_field_files(resolved.fields, right_fields, context_lines, with_bodies=True)
    return {
        "mode": "compare_local_component",
        "left": str(path),
        "right": str(right_root),
        "component": {"table": resolved.table, "name": resolved.name},
        "diffs": diffs,
    }


def _diff_against_compare_to(
    path: Path, compare_to: Path, context_lines: int, tables: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Route a compare_to diff: root-vs-root (summary) or component-vs-root (bodies)."""
    if not compare_to.exists():
        return {"error": f"compare_to path does not exist: {compare_to}"}
    if not compare_to.is_dir():
        return {"error": f"compare_to must be a download root directory, not a file: {compare_to}"}
    if path.is_dir() and _is_download_root(path):
        if not _is_download_root(compare_to):
            return {"error": f"compare_to must be a download root when path is one: {compare_to}"}
        return _diff_local_roots(path, compare_to, context_lines, tables=tables)
    return _diff_local_component_vs_root(path, compare_to, context_lines)


def _server_moved_fields(
    resolved: "_ResolvedComponent",
    remote_record: Dict[str, Any],
    stored_field_shas: Dict[str, str],
) -> Tuple[List[str], bool]:
    """CONTENT fallback for the conflict gate: which fields the SERVER changed
    since your last sync. Returns (moved_fields, verifiable). The live
    ``sys_mod_count`` is the primary authority (see ``_assess_server_drift``); this
    content check only runs when no mod_count anchor is available.

    The comparison is against the recorded per-field content sha (normalized, so
    pure EOL noise is never a change) — a fact about your last known-good sync, not
    a frozen body snapshot that can go stale. ``verifiable`` is False when no field
    has a recorded sha (legacy tree); the caller MUST then fall back to the
    timestamp — never to a silent "no conflict".
    """
    moved: List[str] = []
    verifiable = False
    for field_name, _fpath in sorted(resolved.fields.items()):
        stored = stored_field_shas.get(field_name)
        if not stored:
            continue
        verifiable = True
        if field_sha(str(remote_record.get(field_name) or "")) != stored:
            moved.append(field_name)
    return moved, verifiable


def _mod_count_moved(local_mod_count: str, remote_mod_count: str) -> Tuple[bool, bool]:
    """(moved, known) from ``sys_mod_count``.

    ``sys_mod_count`` is the server's own monotonic revision counter: it bumps on
    every real change and never goes backward, immune to truncation / EOL / display
    quirks that can make a body hash lie. ``known`` is True only when BOTH the
    recorded anchor and the live value are numeric — otherwise the caller falls
    back to body/timestamp. This is the LIVE authority a stale local copy can't override.
    """
    try:
        local = int(str(local_mod_count).strip())
        remote = int(str(remote_mod_count).strip())
    except (TypeError, ValueError):
        return False, False
    return remote > local, True


def _assess_server_drift(
    resolved: "_ResolvedComponent",
    remote_record: Dict[str, Any],
    local_updated_on: str,
    remote_updated_on: str,
    *,
    local_mod_count: str = "",
    remote_mod_count: str = "",
    field_shas: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Did the server move? The live ``sys_mod_count`` decides; content and the
    timestamp are only fallbacks for records with no recorded mod_count anchor.

    Authority order — LIVE beats a possibly-stale local copy:
      1. ``sys_mod_count`` (server-side monotonic counter) when both sides carry it,
      2. else content vs the recorded snapshot (legacy trees),
      3. else the bare timestamp,
      4. else NO anchor of any kind -> drifted, always.
    A local snapshot body-match NEVER suppresses a live mod_count advance — that
    over-trust of a stale anchor was the whole defect. ``timestamp_only`` (the
    stamp bumped but neither mod_count nor body moved) stays the benign case.

    Step 4 is not a formality. With no _sync_meta entry at all, every signal above
    is empty: no counter, no sha, and ``timestamp_moved`` is False because there is
    no local stamp to be older than. The gate then read "nothing moved" and let an
    arbitrarily old local body overwrite another developer's current work at
    ``risk_level: none``. Absence of evidence was being scored as evidence of
    absence. An unanchored copy cannot be proven to descend from anything the
    server ever held, so it takes the same deliberate force+confirm approval as any
    other conflict.
    """
    timestamp_moved = bool(
        local_updated_on and remote_updated_on and remote_updated_on > local_updated_on
    )
    mod_count_moved, mod_count_known = _mod_count_moved(local_mod_count, remote_mod_count)
    moved_fields, verifiable = _server_moved_fields(resolved, remote_record, field_shas or {})
    # Any recorded evidence of a past sync, even a bare stamp from a legacy tree.
    anchored = bool(local_updated_on or str(local_mod_count).strip() or (field_shas or {}))
    unanchored = not anchored
    if mod_count_known:
        drifted = mod_count_moved
    elif verifiable:
        drifted = bool(moved_fields)
    elif unanchored:
        drifted = True
    else:
        drifted = timestamp_moved
    return {
        "drifted": drifted,
        "moved_fields": moved_fields,
        "verifiable": verifiable,
        "unanchored": unanchored,
        "timestamp_moved": timestamp_moved,
        "mod_count_moved": mod_count_moved,
        "mod_count_known": mod_count_known,
        "timestamp_only": timestamp_moved and not drifted and (mod_count_known or verifiable),
    }


def _three_way_by_anchor(
    resolved: "_ResolvedComponent",
    remote_record: Dict[str, Any],
    stored_field_shas: Dict[str, str],
) -> Dict[str, Any]:
    """Separate YOUR local edits from the SERVER's changes using the recorded
    per-field content sha (normalized) as the last-known-good anchor. Empty dict
    when no anchor exists (legacy tree) or nothing diverged. Field names only.

    CALLER INVARIANT: ``remote_record`` must come from an untruncated read
    (``full=True``). This refreshes the ``.remote`` sidecar from those bodies, and
    the bulk/Batch path clips large fields — writing a clipped body over a correct
    mirror trades a stale server copy for a corrupt one. The single-component diff
    is the only caller, and it fetches with full=True."""
    yours: List[str] = []
    theirs: List[str] = []
    both_applied: List[str] = []
    diverged: List[str] = []
    sidecars: List[str] = []
    for field_name, fpath in sorted(resolved.fields.items()):
        anchor = stored_field_shas.get(field_name)
        if not anchor or not fpath.exists():
            continue
        try:
            local = fpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        local_sha = field_sha(local)
        remote_sha = field_sha(str(remote_record.get(field_name) or ""))
        if local_sha == anchor and remote_sha == anchor:
            continue
        if local_sha != anchor and remote_sha == anchor:
            yours.append(field_name)
        elif local_sha == anchor:
            theirs.append(field_name)
        elif local_sha == remote_sha:
            both_applied.append(field_name)
        else:
            diverged.append(field_name)
        # The live body is in hand here, so the sidecar this response is about to
        # point at is made current instead of merely reported to exist.
        if refresh_mirror(fpath, str(remote_record.get(field_name) or "")) != MIRROR_ABSENT:
            sidecars.append(mirror_path_for(fpath).name)
    out: Dict[str, Any] = {}
    if yours:
        out["your_local_edits"] = yours
    if theirs:
        out["server_changed_local_untouched"] = theirs
    if both_applied:
        out["local_already_matches_new_server"] = both_applied
    if diverged:
        out["diverged_both_changed"] = diverged
    if sidecars:
        out["conflict_sidecars_on_disk"] = sidecars
    return out


def _rebase_guidance(three_way: Dict[str, Any]) -> Optional[str]:
    """Next step for the ONE case in the 3-way split that needs a human decision:
    fields both you AND the server changed. The other buckets are self-explanatory
    (your edit / their edit / already-equal), so staying silent there keeps the
    response token-lean instead of narrating what the field names already say.

    The instruction differs by whether the server's copy is already on disk: a
    ``.remote`` mirror exists only after a download/refresh materialized it, and
    "merge the sidecar" is a dead end when the sidecar isn't there.
    """
    diverged = three_way.get("diverged_both_changed")
    if not diverged:
        return None
    fields = ", ".join(diverged)
    if three_way.get("conflict_sidecars_on_disk"):
        return (
            f"Diverged (you AND the server changed): {fields}. The matching *.remote.* sidecar "
            f"beside your file holds the server's body as of THIS call — it was re-verified "
            f"against the live record just now, not left at whatever the download saw. Merge "
            f"THEIR change into your working file — never edit or push the sidecar — then "
            f"update_remote_from_local; the sidecar clears itself once the two reconcile."
        )
    return (
        f"Diverged (you AND the server changed): {fields}. The server's body is not on disk "
        f"yet — run diff_local_component(path=..., refresh=True) to write a *.remote.* sidecar "
        f"of the CURRENT server body beside your file (your edits are never overwritten), "
        f"merge THEIR change into your working file, then update_remote_from_local."
    )


# reconcile_field outcome -> response bucket. Buckets describe what happened to
# YOUR file, which is what the caller has to act on; the outcome constants are an
# internal vocabulary and leaking them would make the response a lookup exercise.
_REFRESH_BUCKETS: Dict[str, str] = {
    WRITTEN: "refreshed",
    REFRESHED: "refreshed",
    UNCHANGED: "already_current",
    KEPT_LOCAL: "kept_local_edits",
    CONFLICT_MIRRORED: "conflicts_mirrored",
    LEGACY_KEPT: "kept_no_anchor",
    BLANK_REMOTE_KEPT: "kept_no_anchor",
    DISCARDED: "took_server_dropped_edits",
    STASHED: "took_server_stashed_edits",
}


def _refresh_local_from_remote(
    resolved: "_ResolvedComponent",
    remote_record: Dict[str, Any],
    table_dir: Path,
    meta: SyncMetaEntry,
    *,
    on_local_edits: str = LOCAL_EDITS_KEEP,
    only_field: Optional[str] = None,
    rerun: str = "",
) -> Dict[str, Any]:
    """Fast-forward the local working copy to the live server body. Never clobbers
    unless asked: ``on_local_edits`` (clean/stash) is the user's answer for edited
    files, limited to ``only_field`` when one is named.

    The write side of diff, and the reason it is a flag rather than a bulk
    re-download: ``reconcile_field`` decides per FIELD, so a component with one
    edited and one clean file fast-forwards the clean one and leaves the edit
    alone. A whole-tree ``download_*`` runs the same reconcile but cannot be aimed
    at a single component.

    The anchor advances in two steps, deliberately. Per-field shas are ALWAYS
    recorded: a field just refreshed provably equals the server, and leaving its
    old sha behind would make the very next diff report the SERVER's content as
    "your local edit". The record-level watermark (sys_updated_on / _by /
    sys_mod_count) advances ONLY when every field ended in sync — advancing it
    while a field still diverges would tell the next drift gate "the server never
    moved" and hide the conflict for good.
    """
    stored = dict(meta.get("field_shas") or {})
    history = meta.get("field_sha_history") or {}
    new_shas = dict(stored)
    buckets: Dict[str, List[str]] = {}
    held: List[str] = []
    all_in_sync = bool(resolved.fields)

    for field_name, fpath in sorted(resolved.fields.items()):
        # blank_remote_is_unknown=False: this is a single-record full=True read, so
        # an empty body is a real empty field, not the spurious blank a bulk query
        # can return.
        outcome, sha = reconcile_field(
            fpath,
            str(remote_record.get(field_name) or ""),
            stored.get(field_name, ""),
            known_shas=history.get(field_name) or (),
            on_local_edits=(
                on_local_edits
                if only_field is None or only_field == field_name
                else LOCAL_EDITS_KEEP
            ),
        )
        if outcome in HELD_OUTCOMES:
            held.append(str(fpath))
        if sha:
            new_shas[field_name] = sha
        if outcome not in IN_SYNC_OUTCOMES:
            all_in_sync = False
        buckets.setdefault(_REFRESH_BUCKETS.get(outcome, outcome), []).append(field_name)

    meta_updated = False
    if all_in_sync or new_shas != stored:
        try:
            _record_sync_meta(
                table_dir,
                resolved.name,
                resolved.sys_id,
                (
                    str(remote_record.get("sys_updated_on") or "")
                    if all_in_sync
                    else meta.get("sys_updated_on", "")
                ),
                (
                    _display_str(remote_record.get("sys_updated_by"))
                    if all_in_sync
                    else meta.get("sys_updated_by", "")
                ),
                (
                    str(remote_record.get("sys_mod_count") or "")
                    if all_in_sync
                    else meta.get("sys_mod_count", "")
                ),
                new_shas,
            )
            meta_updated = True
        except OSError as e:
            logger.warning("Refresh could not update _sync_meta.json: %s", e)

    out: Dict[str, Any] = {k: v for k, v in sorted(buckets.items())}
    out["sync_meta_updated"] = meta_updated
    if held:
        component = str(resolved.fields[sorted(resolved.fields)[0]].parent)
        out["local_edits_decision"] = local_edits_decision(
            held,
            rerun
            or f"diff_local_component(path='{component}', refresh=True, on_local_edits='{{mode}}')",
        )
    return out


# ---------------------------------------------------------------------------
# Verdict mode: token-lean live verification. The remote BODY is fetched and
# compared inside the MCP (network only) — the LLM context receives verdicts
# and line counts, never source text. Verdicts (anchor-attributed):
#   identical | local_ahead (your edits) | remote_ahead (server moved) |
#   diverged (both) | changed_no_anchor (differs, legacy tree — can't
#   attribute) | missing_remote
# ---------------------------------------------------------------------------
_VERDICT_ATTENTION_CAP = 200


def _count_changed_lines(left: str, right: str) -> int:
    """Lines added+removed between two bodies (n=0 unified diff)."""
    changed = 0
    for line in difflib.unified_diff(left.splitlines(), right.splitlines(), lineterm="", n=0):
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            changed += 1
    return changed


def _field_state(
    local: str, anchor_sha: Optional[str], remote: str, *, as_json: bool = False
) -> str:
    if _bodies_match(local, remote, as_json=as_json):
        return "in_sync"
    if not anchor_sha:
        return "changed_no_anchor"  # legacy tree: no anchor to attribute yours/theirs
    local_sha = field_sha(local)
    remote_sha = field_sha(remote)
    if anchor_sha == local_sha:
        return "remote_ahead"
    if anchor_sha == remote_sha:
        return "local_ahead"
    return "diverged"


def _aggregate_verdict(states: Set[str]) -> str:
    """Component verdict from its non-in_sync field states."""
    if not states:
        return "identical"
    if "diverged" in states or {"local_ahead", "remote_ahead"} <= states:
        return "diverged"
    if "changed_no_anchor" in states:
        return "changed_no_anchor"
    return next(iter(states))


def _remote_record_state(record: Dict[str, Any]) -> Dict[str, str]:
    """Server-side edit evidence — echoed on EVERY result so 'unchanged' can
    never be mistaken for 'nothing happened on the server'."""
    return {
        "updated_on": str(record.get("sys_updated_on") or ""),
        "updated_by": _display_str(record.get("sys_updated_by")),
        "mod_count": str(record.get("sys_mod_count") or ""),
    }


def _component_field_verdicts(
    fields: Dict[str, Path],
    remote_record: Dict[str, Any],
    stored_field_shas: Dict[str, str],
    *,
    remote_is_complete: bool = False,
) -> Tuple[Dict[str, Any], Set[str], List[str]]:
    """(non-in_sync field rows, their states, conflict mirror sidecars on disk).

    ``remote_is_complete`` says whether ``remote_record`` came from an untruncated
    read. ONLY then may a ``.remote`` sidecar be refreshed from it: the bulk/Batch
    path clips large field bodies (the same asymmetry that produced false
    WRITE_NOT_LANDED before ``full=True`` was forced on the push gate), and writing
    a clipped body over a correct mirror would replace a merely stale server copy
    with a corrupt one — strictly worse. Default False: a caller that has not
    thought about it does not get the write.
    """
    field_rows: Dict[str, Any] = {}
    states: Set[str] = set()
    sidecars: List[str] = []
    for field_name, fpath in sorted(fields.items()):
        if not fpath.exists():
            continue
        try:
            local = fpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        remote_text = str(remote_record.get(field_name) or "")
        state = _field_state(
            local,
            stored_field_shas.get(field_name),
            remote_text,
            as_json=is_json_field_file(fpath),
        )
        if remote_is_complete:
            if refresh_mirror(fpath, remote_text) != MIRROR_ABSENT:
                sidecars.append(mirror_path_for(fpath).name)
        elif mirror_path_for(fpath).exists():
            sidecars.append(mirror_path_for(fpath).name)
        if state == "in_sync":
            continue
        states.add(state)
        field_rows[field_name] = {
            "state": state,
            "changed_lines": _count_changed_lines(local, remote_text),
        }
    return field_rows, states, sidecars


def _table_source_fields(table_name: str) -> List[str]:
    """Union of field names this table stores on disk (folder + flat layouts)."""
    fields: Set[str] = set((_folder_layout_field_map(table_name) or {}).values())
    fields.update(TABLE_FILE_FIELD_MAP.get(table_name, {}).values())
    return sorted(fields)


def _table_chunk_url(table: str, chunk: List[str], fields: List[str]) -> str:
    """Relative Table-API GET url for one sys_idIN chunk (Batch API sub-request)."""
    field_list = ",".join(
        dict.fromkeys(["sys_id", *fields, "sys_updated_on", "sys_updated_by", "sys_mod_count"])
    )
    query = urlencode(
        {
            "sysparm_query": f"sys_idIN{','.join(chunk)}",
            "sysparm_fields": field_list,
            "sysparm_limit": str(len(chunk)),
            "sysparm_display_value": "false",
            "sysparm_exclude_reference_link": "true",
        }
    )
    return f"/api/now/table/{table}?{query}"


def _fetch_records_chunk(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    chunk: List[str],
    fields: List[str],
) -> List[Dict[str, Any]]:
    """Single-chunk direct fetch (fallback path when the Batch API is out).

    Raw GET, NOT sn_query: the verdict scan compares source BODIES, so a field
    >50k chars must not be clipped by sn_query's truncate_results (a context-
    budget safeguard). The primary Batch API path already reads raw/untruncated;
    this fallback must match it or a >50KB body would falsely verdict as drifted.
    """
    url = f"{config.instance_url.rstrip('/')}{_table_chunk_url(table, chunk, fields)}"
    headers = auth_manager.get_headers()
    resp = auth_manager.make_request("GET", url, headers=headers)
    if resp.status_code >= 400:
        raise ValueError(
            f"Failed to fetch {table} chunk: HTTP {resp.status_code} — {resp.text[:200]}"
        )
    return json_result(resp, "batch record fetch") or []


def _verdict_scan(config: ServerConfig, auth_manager: AuthManager, root: Path) -> Dict[str, Any]:
    """Batch verdict for every component under *root* (download root, scope
    root, or table dir). Bodies are compared in the MCP; only verdicts return.

    Remote fetches for ALL tables are fused into ONE HTTP round trip via the
    Batch API when the instance supports it; otherwise each chunk falls back
    to a direct query — same results, old latency.
    """
    started = time.perf_counter()
    attention: List[Dict[str, Any]] = []
    checked = 0
    in_sync = 0
    skipped_origin: List[Dict[str, str]] = []

    # Pass 1: collect scannable (table, dir, map) work items — no network.
    work: List[Tuple[str, Path, Dict[str, str]]] = []
    for table_name in sorted(_all_supported_tables()):
        table_dirs = _find_table_dirs(root, table_name)
        # The path may BE a table dir (.../sys_script_include) — scan it directly.
        if root.name == table_name and (root / "_map.json").exists() and root not in table_dirs:
            table_dirs.append(root)
        for table_dir in table_dirs:
            map_data = _read_map_json(table_dir)
            if not map_data:
                continue
            origin = _resolve_origin_url(table_dir)
            if origin and origin.rstrip("/") != config.instance_url.rstrip("/"):
                skipped_origin.append(
                    {"table": table_name, "path": str(table_dir), "origin": origin}
                )
                continue
            work.append((table_name, table_dir, map_data))

    # Pass 2: fetch every table's records — Batch API first (1 round trip for
    # the WHOLE scan), per-chunk direct queries only for what it didn't serve.
    http_requests = 0
    chunk_specs: List[Tuple[str, int, List[str]]] = []  # (rid, work_idx, chunk)
    for idx, (_table_name, _table_dir, map_data) in enumerate(work):
        ids = sorted({str(sid) for sid in map_data.values() if sid})
        for j in range(0, len(ids), 50):
            chunk_specs.append((str(len(chunk_specs)), idx, ids[j : j + 50]))
    batch_result = None
    if chunk_specs:
        batch_result = batch_get(
            config,
            auth_manager,
            [
                (rid, _table_chunk_url(work[idx][0], chunk, _table_source_fields(work[idx][0])))
                for rid, idx, chunk in chunk_specs
            ],
        )
        if batch_result is not None:
            http_requests += 1
    remote_by_work: Dict[int, Dict[str, Dict[str, Any]]] = {i: {} for i in range(len(work))}
    for rid, idx, chunk in chunk_specs:
        served = (batch_result or {}).get(rid)
        rows: Optional[List[Dict[str, Any]]] = None
        if served and served.get("status_code") == 200 and isinstance(served.get("body"), dict):
            rows = served["body"].get("result")
        if rows is None:
            table_name = work[idx][0]
            try:
                rows = _fetch_records_chunk(
                    config, auth_manager, table_name, chunk, _table_source_fields(table_name)
                )
            except (ValueError, OSError) as exc:
                # A failed fallback chunk must not abort the whole scan — its
                # records simply go unresolved and surface as 'missing_remote'.
                logger.warning("verdict scan: chunk fetch failed for %s: %s", table_name, exc)
                rows = []
            http_requests += 1
        for rec in rows or []:
            sid = str(rec.get("sys_id") or "")
            if sid:
                remote_by_work[idx][sid] = rec

    # Pass 3: verdicts (pure local content comparison).
    anchors_settled: List[str] = []
    for idx, (table_name, table_dir, map_data) in enumerate(work):
        remote_by_id = remote_by_work[idx]
        table_sync_meta = _read_sync_meta(table_dir)
        for name in sorted(map_data):
            sys_id = str(map_data.get(name) or "")
            fields = _component_field_files(table_dir, name, table_name)
            if not fields:
                continue
            checked += 1
            remote_record = remote_by_id.get(sys_id)
            if remote_record is None:
                attention.append({"table": table_name, "name": name, "verdict": "missing_remote"})
                continue
            stored_shas = _meta_for(table_sync_meta, name, sys_id).get("field_shas", {})
            field_rows, states, sidecars = _component_field_verdicts(
                fields, remote_record, stored_shas
            )
            if not field_rows:
                in_sync += 1
                if _settle_matching_anchor(
                    table_dir, name, sys_id, fields, remote_record, stored_shas
                ):
                    anchors_settled.append(f"{table_name}/{name}")
                continue
            row: Dict[str, Any] = {
                "table": table_name,
                "name": name,
                "verdict": _aggregate_verdict(states),
                "fields": field_rows,
                "remote": _remote_record_state(remote_record),
            }
            if sidecars:
                row["conflict_sidecars"] = sidecars
            attention.append(row)
    result: Dict[str, Any] = {
        "mode": "verdict",
        "root": str(root),
        "components_checked": checked,
        "in_sync": in_sync,
        "needs_attention": attention[:_VERDICT_ATTENTION_CAP],
        # Speed evidence: how long the scan took and how many HTTP round trips
        # it cost (1 = the whole scan rode a single Batch API call).
        "took_ms": int((time.perf_counter() - started) * 1000),
        "http_requests": http_requests,
    }
    if anchors_settled:
        result["anchors_settled"] = anchors_settled
        result["anchors_settled_note"] = (
            "These matched the live record but their sync anchor was older, so the "
            "offline count in sn_health listed them as unpushed edits. Anchor updated."
        )
    if len(attention) > _VERDICT_ATTENTION_CAP:
        result["truncated"] = (
            f"{len(attention) - _VERDICT_ATTENTION_CAP} more component(s) need attention — "
            f"narrow the path (scope or table dir) to see the rest."
        )
    if skipped_origin:
        result["skipped_other_instance"] = skipped_origin
        # Name the alias per distinct origin rather than sending the caller to
        # list_instances — the scan already holds every origin it skipped.
        aliases = sorted(
            {a for a in (_alias_for_instance_url(s["origin"]) for s in skipped_origin) if a}
        )
        if aliases:
            routing = "instance='" + "' or instance='".join(aliases) + "'"
        else:
            routing = "instance=<alias> (see list_instances)"
        result["skipped_hint"] = (
            "These trees were downloaded from a DIFFERENT instance than the active one — "
            f"verdicts against the wrong server would be misleading. Route the call with "
            f"{routing}, or compare across instances with compare_instances."
        )
    return result


# ---------------------------------------------------------------------------
# Tool 1: diff_local_component
# ---------------------------------------------------------------------------
@register_tool(
    "diff_local_component",
    params=DiffLocalComponentParams,
    description="Diff local edits vs remote (or compare_to root); verdict=True status-only, refresh=True fast-forwards.",
    serialization="raw_dict",
    return_type=dict,
)
def diff_local_component(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DiffLocalComponentParams,
) -> Dict[str, Any]:
    path = Path(params.path).expanduser().resolve()

    if not path.exists():
        return {"error": f"Path does not exist: {path}"}

    # compare_to mode: diff against a 2nd local download root (dev-vs-test),
    # not the live remote. Pure local — no network, no auth needed.
    if params.compare_to:
        if params.refresh:
            return {
                "error": (
                    "refresh compares against the LIVE server; it has no meaning with "
                    "compare_to (local-vs-local). Drop one of the two."
                )
            }
        compare_to = Path(params.compare_to).expanduser().resolve()
        compared = _diff_against_compare_to(
            path, compare_to, params.context_lines, tables=params.tables
        )
        if params.provenance and compared.get("mode") != "compare_local_roots":
            # The server attaches origins to a root-vs-root summary only.
            compared["provenance_error"] = "provenance needs two download roots."
        if params.save_to and compared.get("mode") != "compare_local_roots":
            # The server writes the file for a root-vs-root comparison only.
            compared["save_error"] = "save_to needs two download roots."
        return compared
    if params.provenance or params.save_to:
        return {"error": "provenance and save_to apply to compare_to (two download roots)."}

    if params.on_local_edits != LOCAL_EDITS_KEEP:
        if not params.refresh:
            return {"error": "on_local_edits applies to refresh; pass refresh=True with it."}
        if params.cross_instance:
            return {
                "error": (
                    "on_local_edits writes the server body into this copy; with cross_instance "
                    "that would be ANOTHER instance's body. Refresh from the copy's own origin."
                )
            }

    # Refresh writes to disk per COMPONENT, so a root/scope/table dir has no single
    # component to fast-forward — say which tool does that instead of half-doing it.
    if params.refresh and path.is_dir():
        try:
            _resolve_local_path(path)
        except ValueError:
            return {
                "error": (
                    "refresh applies to ONE component (a record folder or a field file). For a "
                    "whole tree use download_app_sources / download_server_sources — they run "
                    "the same non-clobbering reconcile over every component."
                )
            }

    # Verdict mode on a directory: batch-verify every component under it
    # (download root, scope root, or table dir). A record folder falls through
    # to the single-component verdict below.
    if params.verdict and path.is_dir():
        try:
            _resolve_local_path(path)
        except ValueError:
            return _verdict_scan(config, auth_manager, path)

    # Directory mode: if this is a download root, scan all components
    if path.is_dir() and _is_download_root(path):
        return _scan_download_root(config, auth_manager, path)

    # Component mode: detailed diff for a specific file or widget dir
    resolved_by_name = False
    try:
        resolved = _resolve_local_path(path)
    except _UnmappedComponent as e:
        # Same as the push: no local file names its sys_id, so ask the server
        # by name (0 or several matches refuse). Measured: a folder written by
        # hand stopped here with "not found in _map.json" and no next step.
        # With no anchor the diff below says so; it never reads as "in sync".
        found = _resolve_cross_instance_target(
            config, auth_manager, e.partial, config.instance_url.rstrip("/")
        )
        if isinstance(found, dict):
            found["message"] = (
                "Not in the local map, so it was looked up by name on the server: "
                + str(found.get("message") or "")
            )
            return found
        resolved = found
        resolved_by_name = True
    except ValueError as e:
        return {"error": str(e)}

    origin = (resolved.instance_url or "").rstrip("/")
    active = config.instance_url.rstrip("/")
    if resolved_by_name and (params.cross_instance or not origin or origin == active):
        pass  # already resolved on the active instance, under its own sys_id
    elif params.cross_instance and origin and origin != active:
        # The same comparison the promotion gate makes: this copy against the
        # same-named record on the active instance, under that record's own sys_id.
        target = _resolve_cross_instance_target(config, auth_manager, resolved, active)
        if isinstance(target, dict):
            return target
        resolved = target
    else:
        try:
            _validate_instance_url(resolved, config)
        except ValueError as e:
            return {"error": str(e)}

    remote_fields = list(resolved.fields.keys()) + [
        "sys_updated_on",
        "sys_updated_by",
        "sys_created_by",
        "sys_mod_count",
    ]
    try:
        remote_record = _fetch_portal_component_record(
            config, auth_manager, resolved.table, resolved.sys_id, remote_fields, full=True
        )
    except ValueError as e:
        return {"error": str(e)}

    table_dir = resolved.scope_root / resolved.table
    sync_meta = _read_sync_meta(table_dir)
    meta = _meta_for(sync_meta, resolved.name, resolved.sys_id)

    # Refresh runs BEFORE anything is measured, and the anchor is re-read after it,
    # so drift, the 3-way split and the diffs all describe what is LEFT once the
    # fast-forward has happened — never a picture of the state we just replaced.
    refresh_report: Optional[Dict[str, Any]] = None
    if params.refresh:
        refresh_report = _refresh_local_from_remote(
            resolved,
            remote_record,
            table_dir,
            meta,
            on_local_edits=params.on_local_edits,
            only_field=params.field,
            rerun=rerun_call(
                "diff_local_component",
                params.model_dump(exclude_defaults=True),
                _alias_for_instance_url(config.instance_url),
            ),
        )
        meta = _meta_for(_read_sync_meta(table_dir), resolved.name, resolved.sys_id)

    local_updated_on = meta.get("sys_updated_on", "")
    remote_updated_on = str(remote_record.get("sys_updated_on") or "")
    # sys_updated_by is a string (user_name) field — readable as-is.
    remote_updated_by = _display_str(remote_record.get("sys_updated_by"))
    me, me_confirmed = _resolve_push_actor(config, auth_manager)
    # The live sys_mod_count decides whether the server moved; content/timestamp
    # are fallbacks. A stale local snapshot can never mask a live mod_count advance.
    drift = _assess_server_drift(
        resolved,
        remote_record,
        local_updated_on,
        remote_updated_on,
        local_mod_count=meta.get("sys_mod_count", ""),
        remote_mod_count=str(remote_record.get("sys_mod_count") or ""),
        field_shas=meta.get("field_shas", {}),
    )
    # Attribution corroboration so a handoff / spoofed editor is visible at REVIEW
    # time, before any push. WHO else has been in the record comes from the
    # server's own version history, not from the editor name cached in _sync_meta
    # at download time — that is a server fact held locally and never refreshed,
    # and it can only ever name one editor. Asked only when the server already
    # said the record moved. 'me' is passed so YOUR OWN edit is never reported as
    # a handoff.
    editors = (
        _editors_since(
            config,
            auth_manager,
            resolved.table,
            resolved.sys_id,
            local_updated_on,
            me,
            me_confirmed,
            since_by=meta.get("sys_updated_by", ""),
        )
        if drift["drifted"]
        else _NO_EDITOR_HISTORY
    )
    attribution = describe_attribution(
        other_editors=editors["others"],
        current_by=remote_updated_by,
        created_by=_display_str(remote_record.get("sys_created_by")),
        me=me,
        me_confirmed=me_confirmed,
    )
    conflict_warning = None
    if drift["unanchored"]:
        # Don't dress "no evidence" up as "the server changed": with no anchor
        # there is nothing to have changed FROM. Say which one it is.
        conflict_warning = (
            f"No sync anchor recorded for this local copy (no _sync_meta entry), so there is "
            f"no evidence of which server version it came from — the diff below cannot tell "
            f"your edits from the server's (live: {remote_updated_on}"
            f"{f' by {remote_updated_by}' if remote_updated_by else ''}). Anchor it with "
            f"{_redownload_call(resolved)} — your local edits are preserved (a real divergence "
            f"lands as a '.remote' sidecar to merge). A push is blocked until then unless forced."
        )
    elif drift["drifted"]:
        if attribution["self_edit"]:
            who = "You changed this on the server"
        elif remote_updated_by:
            who = f"{remote_updated_by} changed this on the server"
        else:
            who = "This changed on the server"
        fields = ", ".join(drift["moved_fields"]) if drift["moved_fields"] else "unverified"
        conflict_warning = (
            f"{who} at {remote_updated_on}, after your download (your local copy is from "
            f"{local_updated_on}; changed on the server: {fields}). Nothing has been "
            f"overwritten — review the diff before pushing."
        )

    # The stamp moved but every body still matches your anchor — say so plainly
    # instead of leaving a bare timestamp gap the reader has to interpret as a
    # conflict. (Typical cause: your own push, or an edit to a non-source field.)
    stale_watermark = None
    if drift["timestamp_only"]:
        stale_watermark = (
            f"The record's sys_updated_on moved to {remote_updated_on}, but every source body "
            f"still matches your sync anchor — no server-side source change. Not a conflict."
        )

    # 3-way separation (anchor-aware): tells YOUR edits apart from the SERVER's
    # changes via the recorded per-field shas, so a mixed diff never has to be
    # untangled by eye.
    _stored_shas = meta.get("field_shas", {})
    three_way = _three_way_by_anchor(resolved, remote_record, _stored_shas)
    rebase = _rebase_guidance(three_way)

    # Verdict mode: status + line counts only, never diff bodies.
    if params.verdict:
        field_rows, states, sidecars = _component_field_verdicts(
            # This path fetched the record with full=True, so the bodies are
            # untruncated and a sidecar may be brought up to date from them.
            resolved.fields,
            remote_record,
            _stored_shas,
            remote_is_complete=True,
        )
        vres: Dict[str, Any] = {
            "mode": "verdict",
            "component": {
                "table": resolved.table,
                "sys_id": resolved.sys_id,
                "name": resolved.name,
            },
            "verdict": _aggregate_verdict(states),
            "remote": _remote_record_state(remote_record),
        }
        if field_rows:
            vres["fields"] = field_rows
        elif _settle_matching_anchor(
            table_dir, resolved.name, resolved.sys_id, resolved.fields, remote_record, _stored_shas
        ):
            vres["anchor_settled"] = True
        if sidecars:
            vres["conflict_sidecars"] = sidecars
        if three_way:
            vres["three_way"] = three_way
        if rebase:
            vres["rebase_guidance"] = rebase
        if refresh_report:
            vres["refresh"] = refresh_report
        if conflict_warning:
            vres["conflict_warning"] = conflict_warning
        if stale_watermark:
            vres["stale_watermark"] = stale_watermark
        if attribution["attribution"] != "consistent":
            vres["attribution"] = attribution
        if not resolved.instance_url:
            vres["origin_unverified"] = _ORIGIN_UNVERIFIED_MSG
        return vres

    diffs = _compute_field_diffs(
        resolved, remote_record, params.context_lines, hunk=params.hunk, only_field=params.field
    )

    result: Dict[str, Any] = {
        "mode": "diff",
        "component": {
            "table": resolved.table,
            "sys_id": resolved.sys_id,
            "name": resolved.name,
        },
        "conflict_warning": conflict_warning,
        "diffs": diffs,
        # Server-side edit evidence on EVERY diff — an all-'unchanged' result
        # must never read as "the server never moved" (it may mean a deploy
        # updated both sides; three_way/attribution carry the rest).
        "remote": _remote_record_state(remote_record),
    }
    if three_way:
        result["three_way"] = three_way
    if rebase:
        result["rebase_guidance"] = rebase
    if refresh_report:
        result["refresh"] = refresh_report
    if stale_watermark:
        result["stale_watermark"] = stale_watermark
    # Surface attribution only when it's NOT plain-consistent — token-lean: a
    # clean record adds nothing, a handoff/shared one shows the evidence.
    if attribution["attribution"] != "consistent":
        result["attribution"] = attribution
    if conflict_warning and remote_updated_by:
        result["remote_updated_by"] = remote_updated_by
    if not resolved.instance_url:
        result["origin_unverified"] = _ORIGIN_UNVERIFIED_MSG
    return result


def _compute_field_diffs(
    resolved,
    remote_record: Dict[str, Any],
    context_lines: int,
    hunk: Optional[int] = None,
    only_field: Optional[str] = None,
    more_hint: str = "",
) -> List[Dict[str, Any]]:
    """Per-field unified line diff (remote -> local), line-ending normalized.

    Read-only and network-free: callers pass an already-fetched remote_record.
    A pure CRLF<->LF delta reads as 'unchanged'. A diff over MAX_DIFF_LINES shows
    whole hunks plus an index of every hunk; ``hunk=n`` returns one uncut, and the
    added/removed totals always cover the WHOLE diff. Shared by
    diff_local_component (review) and the push gate, so a blocked push shows WHAT
    would change without a second round-trip — never a dead-end.
    """
    diffs: List[Dict[str, Any]] = []
    for field_name, file_path in resolved.fields.items():
        if only_field and field_name != only_field:
            continue
        if not file_path.exists():
            continue
        local_content = file_path.read_text(encoding="utf-8")
        remote_content = str(remote_record.get(field_name) or "")

        # Compare on a line-ending–normalized basis (same as the diff render) so a
        # pure CRLF<->LF delta is not reported as a phantom "modified".
        if _bodies_match(local_content, remote_content, as_json=is_json_field_file(file_path)):
            diffs.append({"field": field_name, "status": "unchanged"})
            continue

        entry: Dict[str, Any] = {"field": field_name, "status": "modified"}
        entry.update(
            paged_diff(
                remote_content,
                local_content,
                old_label=f"remote/{field_name}",
                new_label=f"local/{field_name}",
                context_lines=context_lines,
                max_lines=MAX_DIFF_LINES,
                hunk=hunk,
                more_hint=more_hint or f" on diff_local_component(path, field='{field_name}')",
            )
        )
        entry["local_lines"] = len(local_content.splitlines())
        entry["remote_lines"] = len(remote_content.splitlines())
        diffs.append(entry)
    return diffs


def _build_update_data_and_magnitude(resolved, remote_record):
    """Local-only: changed fields + (changed_lines, total_lines) for risk scoring.

    No network. Line-ending normalized so a pure CRLF<->LF delta is neither
    pushed nor counted as a change. changed_lines approximates the edit size via
    difflib opcodes (added/removed lines per modified field).
    """
    update_data: Dict[str, str] = {}
    changed_lines = 0
    total_lines = 0
    for field_name, file_path in resolved.fields.items():
        remote_content = str(remote_record.get(field_name) or "")
        total_lines += len(remote_content.splitlines())
        if not file_path.exists():
            continue
        local_content = file_path.read_text(encoding="utf-8")
        if not _bodies_match(local_content, remote_content, as_json=is_json_field_file(file_path)):
            update_data[field_name] = local_content
            matcher = difflib.SequenceMatcher(
                None, remote_content.splitlines(), local_content.splitlines()
            )
            changed_lines += sum(
                max(i2 - i1, j2 - j1)
                for tag, i1, i2, j1, j2 in matcher.get_opcodes()
                if tag != "equal"
            )
    return update_data, changed_lines, total_lines


# ---------------------------------------------------------------------------
# Tool 2: update_remote_from_local
# ---------------------------------------------------------------------------
def _resolve_cross_instance_target(
    config: ServerConfig, auth_manager: AuthManager, resolved: "_ResolvedComponent", active: str
) -> Union["_ResolvedComponent", Dict[str, Any]]:
    """Re-resolve a component BY NAME on the active instance: its own sys_id, or
    the refusal (not found / wrong scope / ambiguous) as a dict.

    Shared by the push gate and diff_local_component(cross_instance=True), so the
    diff a caller pages through is the same comparison the gate decided on.
    """
    matches = _resolve_target_by_name(
        config, auth_manager, resolved.table, resolved.remote_name, resolved.qualifier
    )
    # A qualifier that scopes the record to its parent (e.g. web service) —
    # shown in messages so the operator sees WHICH 'end' this is.
    qual_hint = f" ({resolved.qualifier[0]}={resolved.qualifier[1]})" if resolved.qualifier else ""
    if not matches:
        return {
            "error": "TARGET_NOT_FOUND",
            "message": (
                f"No '{resolved.remote_name}'{qual_hint} record found on '{active}' "
                f"({resolved.table}). Cross-instance deploy updates an existing record only "
                f"— it never creates."
            ),
            "component": {"table": resolved.table, "name": resolved.remote_name},
        }
    # A name is not unique across APPLICATIONS, and that was invisible here:
    # the lookup selected only sys_id and name, so two records of the same
    # name in different scopes came back as an unresolvable pair of 32-char
    # ids. Worse, ONE match in the WRONG scope was pushed to without a word.
    #
    # Compared in Python rather than filtered server-side on purpose: an
    # encoded-query condition ServiceNow does not understand is dropped, not
    # refused, so a server-side narrow can silently widen. See
    # _resolve_target_by_name.
    local_scope = _local_scope(resolved.scope_root)
    scoped = [m for m in matches if str(m.get("sys_scope.scope") or "").strip()]

    def _candidates(rows):
        return [
            {
                "sys_id": m.get("sys_id"),
                "name": m.get("name"),
                # Always shown, even when scope decided nothing. The refusal
                # this replaces listed two ids and one name and left the
                # operator to look the records up by hand to learn what this
                # process already had.
                "scope": str(m.get("sys_scope.scope") or "") or None,
            }
            for m in rows
        ]

    # Only when the scope is known on BOTH sides. An unrecorded local scope
    # (no _manifest.json) or a table whose rows report no scope at all is a
    # question nobody answered — and an unanswered question must not turn a
    # push that used to work into a refusal.
    if local_scope and scoped:
        in_scope = [m for m in matches if m.get("sys_scope.scope") == local_scope]
        if not in_scope:
            # Every match lives in a different application. Refusing is the
            # point: the single-match case used to push here silently, which
            # is a write into somebody else's app.
            found_scopes = sorted({str(m.get("sys_scope.scope") or "?") for m in matches})
            return {
                "error": "TARGET_WRONG_SCOPE",
                "message": (
                    f"'{resolved.remote_name}'{qual_hint} exists on '{active}' "
                    f"({resolved.table}) only in {', '.join(found_scopes)}, but this source "
                    f"was downloaded from '{local_scope}'. Deploying would write into an "
                    f"application this source did not come from. Re-download from "
                    f"'{active}' if the record really moved."
                ),
                "local_scope": local_scope,
                "candidates": _candidates(matches),
            }
        matches = in_scope

    if len(matches) > 1:
        return {
            "error": "TARGET_AMBIGUOUS",
            "message": (
                f"{len(matches)} records named '{resolved.remote_name}'{qual_hint} on "
                f"'{active}' ({resolved.table}) — can't pick the deploy target unambiguously."
                + (
                    f" All of them are in '{local_scope}', so the application does not "
                    "separate them either."
                    if local_scope and scoped
                    else " Their scopes are listed below; this source records no scope of "
                    "its own to narrow by (no _manifest.json)."
                )
            ),
            "local_scope": local_scope or None,
            "candidates": _candidates(matches),
        }
    # Rebind to the TARGET's own sys_id (new object — never mutate resolved).
    return _ResolvedComponent(
        resolved.table,
        str(matches[0].get("sys_id") or ""),
        resolved.name,
        resolved.fields,
        resolved.scope_root,
        active,
        remote_name=resolved.remote_name,
        qualifier=resolved.qualifier,
    )


def _invalid_json_fields(resolved: "_ResolvedComponent") -> Dict[str, str]:
    """field -> parse error, for every existing ``*.json`` body file that does not parse."""
    bad: Dict[str, str] = {}
    for field_name, file_path in resolved.fields.items():
        if file_path.suffix != ".json" or not file_path.exists():
            continue
        text = file_path.read_text(encoding="utf-8")
        if not text.strip():
            continue  # an empty body is a legal (cleared) value, not a syntax error
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            bad[field_name] = f"line {exc.lineno} col {exc.colno}: {exc.msg}"
            continue
        if field_name == "option_schema" and not isinstance(parsed, list):
            # Page Designer reads it as a list of option definitions.
            bad[field_name] = "must be a JSON array of option definitions"
    return bad


def _session_app_id(config: ServerConfig, auth_manager: AuthManager) -> Optional[str]:
    """The session's current app sys_id, or None when it cannot be read."""
    from servicenow_mcp.tools.session_context_tools import _APP_ENDPOINT, _get_current

    try:
        return str(_get_current(config, auth_manager, _APP_ENDPOINT).get("sys_id") or "") or None
    except Exception:  # noqa: BLE001 - unread: the question is still asked
        return None


def _restore_session_app(
    config: ServerConfig, auth_manager: AuthManager, app_id: Optional[str]
) -> Dict[str, Any]:
    """Put the session back in *app_id* after a push that wrote nothing."""
    from servicenow_mcp.tools.session_context_tools import ensure_current_app

    if not app_id:
        return {
            "restored": False,
            "message": "The session's app before the push could not be read, so it was "
            "left in the record's app. Check with manage_session_context(action='get').",
        }
    back = ensure_current_app(config, auth_manager, app_id)
    if back.get("switched") or back.get("already_current"):
        return {"restored": True, "app": app_id}
    return {
        "restored": False,
        "message": f"Could not switch the session back to app {app_id}; it is in the "
        "record's app now.",
        "next": [f"manage_session_context(action='set_app', app_id='{app_id}', confirm='approve')"],
    }


def _named_set_for_push(
    config: ServerConfig, auth_manager: AuthManager, named: str, scope_id: str
) -> Dict[str, Any]:
    """The in-progress set *named* (name or sys_id) in the record's app, or {'error': ...}.

    Names repeat across apps (every app has a 'Default', and teams reuse a task
    name per app), so a name is resolved inside the record's app: that is the
    only app whose set can capture this write.
    """
    from servicenow_mcp.tools.session_context_tools import is_default_update_set

    is_sys_id = len(named) == 32 and all(c in "0123456789abcdef" for c in named.lower())
    query = f"sys_id={named}" if is_sys_id else f"name={named}^state=in progress"
    try:
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table="sys_update_set",
            query=query,
            fields="sys_id,name,state,application,application.name",
            limit=20,
            offset=0,
            fail_silently=False,
        )
    except Exception as e:  # noqa: BLE001 - unread is a refusal, never a guess
        return {"error": f"Could not read update set '{named}': {e}. Nothing was pushed."}

    def app_of(row: Dict[str, Any]) -> str:
        return _display_str(row.get("application")).strip()

    in_app = [r for r in rows if not scope_id or app_of(r) == scope_id]
    if not in_app:
        if rows:
            where = ", ".join(
                f"'{_display_str(r.get('name'))}' in "
                f"{_display_str(r.get('application.name')) or app_of(r)}"
                for r in rows[:5]
            )
            return {
                "error": f"Update set '{named}' is not in this record's app ({scope_id}): "
                f"found {where}. A record is captured only into a set of its own app. "
                "Nothing was pushed.",
                "next": [
                    f"manage_changeset(action='list', application='{scope_id}', "
                    "state='in progress')",
                    "manage_changeset(action='create', name=..., " f"application='{scope_id}')",
                ],
            }
        return {
            "error": f"No update set '{named}'"
            + ("" if is_sys_id else " in progress")
            + " on this instance. Nothing was pushed.",
            "next": ["manage_changeset(action='list', state='in progress')"],
        }
    if len(in_app) > 1:
        ids = ", ".join(_display_str(r.get("sys_id")) for r in in_app)
        return {
            "error": f"{len(in_app)} in-progress sets named '{named}' in this app ({ids}). "
            "Pass the sys_id. Nothing was pushed."
        }
    row = in_app[0]
    name = _display_str(row.get("name")).strip()
    state = _display_str(row.get("state")).strip().lower()
    if state != "in progress":
        return {
            "error": f"Update set '{name}' is {state or 'in an unread state'}, not in "
            "progress; it cannot capture. Nothing was pushed."
        }
    if is_default_update_set({"name": name}):
        return {
            "error": "Default never promotes, so it cannot be named for a push. Name "
            "a set of your own, or push without update_set. Nothing was pushed."
        }
    return {"sys_id": _display_str(row.get("sys_id")).strip(), "name": name}


def _pin_update_set(
    config: ServerConfig,
    auth_manager: AuthManager,
    named: str,
    scope_id: str,
    pin: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Switch to the record's app and the named set for one push. A refusal, or None.

    The current app and set are one per USER, shared by every session and the
    UI, so they are recorded in *pin* first and put back afterwards
    (``_unpin_update_set``): a push that names its set leaves no trace for the
    next session to land in.
    """
    from servicenow_mcp.tools.session_context_tools import (
        ensure_current_app,
        ensure_current_update_set,
        get_current_update_set,
    )

    target = _named_set_for_push(config, auth_manager, named, scope_id)
    if target.get("error"):
        return {
            "success": False,
            "written": False,
            "error": "UPDATE_SET_REFUSED",
            "message": target["error"],
            **({"next": target["next"]} if "next" in target else {}),
        }

    before_set = (get_current_update_set(config, auth_manager) or {}).get("sys_id") or ""
    pin.update(before_app=_session_app_id(config, auth_manager), before_set=before_set)
    if scope_id:
        moved = ensure_current_app(config, auth_manager, scope_id)
        if not (moved.get("switched") or moved.get("already_current")):
            return {
                "success": False,
                "written": False,
                "error": "APP_SWITCH_FAILED",
                "message": f"Could not put the session in the record's app ({scope_id}) "
                f"to capture into '{target['name']}': {moved.get('message') or moved}. "
                "Nothing was pushed.",
            }
        pin["app_switched"] = bool(moved.get("switched"))
    pin["app_set"] = (get_current_update_set(config, auth_manager) or {}).get("sys_id") or ""
    switched = ensure_current_update_set(config, auth_manager, target["sys_id"])
    now = (get_current_update_set(config, auth_manager) or {}).get("sys_id") or ""
    if now != target["sys_id"]:
        return {
            "success": False,
            "written": False,
            "error": "UPDATE_SET_SWITCH_FAILED",
            "message": f"Could not make '{target['name']}' the current set "
            f"({switched.get('message') or 'the session reads ' + (now or 'nothing')}). "
            "Nothing was pushed.",
        }
    pin["target"] = target
    return None


def _unpin_update_set(
    config: ServerConfig, auth_manager: AuthManager, pin: Dict[str, Any]
) -> Dict[str, Any]:
    """Put back the set the record's app had, then the app and set the session had."""
    from servicenow_mcp.tools.session_context_tools import restore_session_state

    return restore_session_state(config, auth_manager, pin)


@register_tool(
    "update_remote_from_local",
    params=PushLocalComponentParams,
    description="Push one local edit back to ServiceNow (diff_local_component first). Targeted refresh, not bulk dev→test promotion.",
    serialization="raw_dict",
    return_type=dict,
)
def update_remote_from_local(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: PushLocalComponentParams,
) -> Dict[str, Any]:
    pin: Dict[str, Any] = {}
    try:
        result = _update_remote_from_local(config, auth_manager, params, pin)
    finally:
        restored = _unpin_update_set(config, auth_manager, pin) if pin else None
    target = pin.get("target")
    if target and isinstance(result, dict) and result.get("success"):
        from servicenow_mcp.tools.mobile_config_tools import _captured_in

        captured, problem = _captured_in(
            config, auth_manager, pin["table"], pin["sys_id"], target["sys_id"]
        )
        result["update_set_capture"] = {
            "requested": target["name"],
            "captured_in": captured,
            "verified": problem is None,
            **({"problem": problem} if problem else {}),
        }
    if restored is not None and isinstance(result, dict):
        result["session_restored"] = restored
    return result


def _update_remote_from_local(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: PushLocalComponentParams,
    pin: Dict[str, Any],
) -> Dict[str, Any]:
    path = Path(params.path).expanduser().resolve()

    resolved_by_name = False
    try:
        resolved = _resolve_local_path(path)
    except _UnmappedComponent as e:
        # No local file names this record's sys_id. Ask the server for it by
        # name rather than stop: 0 or several matches still refuse, and a record
        # found this way has no anchor, so the gate below asks before it writes.
        found = _resolve_cross_instance_target(
            config, auth_manager, e.partial, config.instance_url.rstrip("/")
        )
        if isinstance(found, dict):
            found["message"] = (
                "Not in the local map, so it was looked up by name on the server: "
                + str(found.get("message") or "")
            )
            return found
        resolved = found
        resolved_by_name = True
    except ValueError as e:
        return {"error": str(e)}

    # A JSON body (Next Experience theme/style) that does not parse is refused
    # before any network call: the platform stores it as text, and every
    # workspace using the theme then renders unstyled.
    invalid_json = _invalid_json_fields(resolved)
    if invalid_json:
        return {
            "error": "INVALID_JSON",
            "message": "Not pushed: these files are not valid JSON — fix them first. "
            + "; ".join(f"{f}: {why}" for f, why in invalid_json.items()),
            "component": {"table": resolved.table, "name": resolved.name},
        }

    # Cross-instance deploy gate. Local source records its origin instance; when
    # the push target differs, we do NOT blindly trust the origin's sys_id (it may
    # be absent or a DIFFERENT record on the target). Instead, with explicit
    # opt-in, re-resolve the target record BY NAME on the target instance and push
    # to its own sys_id — works whether or not the two instances share sys_ids,
    # and never touches the wrong record (0/many matches stop it). Without opt-in,
    # inform rather than hard-wall (don't force a re-download).
    origin = (resolved.instance_url or "").rstrip("/")
    active = config.instance_url.rstrip("/")
    is_cross_instance = bool(origin and origin != active)
    cross_instance_deploy = False

    if is_cross_instance:
        if not params.cross_instance_deploy:
            return {
                "error": "CROSS_INSTANCE",
                # Two different intentions land here and they need different
                # calls, so both are spelled out with the alias filled in. Naming
                # only the promote-to-active option is what sent a caller into a
                # hand-built deploy XML: the thing they actually wanted — push
                # this back to where it came from — was never mentioned.
                "message": (
                    f"Local source is from '{origin}', but the active target is '{active}'.\n"
                    f"- To push it back to '{origin}' (usually what you want after editing a "
                    f"copy downloaded from there): pass {_routing_hint(origin)}.\n"
                    f"- To promote it INTO '{active}': pass cross_instance_deploy=true — the "
                    f"target record is re-resolved BY NAME on '{active}' (its own sys_id), so it "
                    f"works whether or not the instances share sys_ids and never hits the wrong "
                    f"record.\n"
                    f"(Or re-download from '{active}' to edit it there directly.)"
                ),
                "origin_instance": origin,
                "origin_alias": _alias_for_instance_url(origin),
                "target_instance": active,
                "component": {"table": resolved.table, "name": resolved.name},
            }
        target = _resolve_cross_instance_target(config, auth_manager, resolved, active)
        if isinstance(target, dict):
            return target
        resolved = target
        cross_instance_deploy = True
    else:
        try:
            _validate_instance_url(resolved, config)
        except ValueError as e:
            return {"error": str(e)}

    # 1. Fetch remote content + sys_updated_on (+ sys_scope so we can align the
    #    session scope before writing — see the pre-write scope alignment below).
    all_fields = list(resolved.fields.keys()) + [
        "sys_updated_on",
        "sys_updated_by",
        "sys_created_by",
        "sys_scope",
        "sys_mod_count",
    ]
    try:
        # full=True: raw untruncated GET. The default sn_query path clips any
        # field >50k chars (truncate_results), so a long body (e.g. a >50KB
        # widget client_script) would come back capped and compare against the
        # FULL local copy as a bogus "~100% replacement" conflict — the exact
        # asymmetry that made diff (full=True) and push disagree on the same
        # record. The comparison read MUST be untruncated, like diff_local_component.
        remote_record = _fetch_portal_component_record(
            config, auth_manager, resolved.table, resolved.sys_id, all_fields, full=True
        )
    except ValueError as e:
        return {"error": str(e)}

    # NOTE: no pre-flight protection BLOCK here. A Protected record
    # (sys_policy='read') limits the API but not necessarily this caller/scope (the
    # same record is UI-editable), so we never pre-refuse on our own guess — the
    # actual write goes through update_portal_component, which warns and lets the
    # SERVER decide. A genuine rejection surfaces there as a 403 with guidance.

    # 2. Server-drift verification gate — LIVE-ANCHORED and TIME-INDEPENDENT.
    #    "Did the SERVER move since my sync?" is answered by the live sys_mod_count
    #    (authority) and, as a fallback, the remote body hashed against the recorded
    #    per-field sha anchor: sys_updated_on also bumps for my own push, a re-save,
    #    or an edit to an unrelated field, and gating on the stamp alone turned a
    #    normal edit->push->edit-again round-trip into a fake "someone changed this"
    #    every time. The stamp is only the last-resort fallback when neither a
    #    mod_count nor a sha anchor exists (legacy tree) — never a silent pass. Being
    #    the last editor yourself does NOT skip the check; it only changes the wording.
    #    The point is VERIFICATION, not a hard block: it stops a blind push by
    #    showing WHAT moved, WHO moved it and WHEN, so force=true is a deliberate
    #    "yes, overwrite that" — never silent. (Pushing to the wrong INSTANCE is the
    #    separate, hard _validate_instance_url block above.)
    table_dir = resolved.scope_root / resolved.table
    sync_meta = _read_sync_meta(table_dir)
    meta = _meta_for(sync_meta, resolved.name, resolved.sys_id)
    local_updated_on = meta.get("sys_updated_on", "")
    remote_updated_on = str(remote_record.get("sys_updated_on") or "")
    remote_updated_by = str(remote_record.get("sys_updated_by") or "").strip()
    # Resolve WHO we are with confidence. A live session knows its user, so when
    # the configured username is absent (SSO/browser) we ASK the server rather
    # than guess — only a genuine resolution failure leaves identity unconfirmed.
    me, me_confirmed = _resolve_push_actor(config, auth_manager)

    # The anchor lives in _sync_meta from the ORIGIN download, so it is only
    # meaningful for a same-instance round-trip. For a cross-instance deploy the
    # target was re-resolved by name (already verified), so skip the drift gate.
    drift = _assess_server_drift(
        resolved,
        remote_record,
        local_updated_on,
        remote_updated_on,
        local_mod_count=meta.get("sys_mod_count", ""),
        remote_mod_count=str(remote_record.get("sys_mod_count") or ""),
        field_shas=meta.get("field_shas", {}),
    )
    drifted = not cross_instance_deploy and drift["drifted"]

    # Local-only magnitude + deterministic risk score. Built BEFORE the gate so a
    # blocked push and a forced push both surface the same "what you're about to
    # overwrite" picture. No network here — keeps the gate's no-network invariant.
    update_data, _changed_lines, _total_lines = _build_update_data_and_magnitude(
        resolved, remote_record
    )
    # An unanchored copy that is byte-identical to the server has nothing to
    # overwrite, so there is no decision to gate — blocking it would only be noise.
    if drift["unanchored"] and not update_data:
        drifted = False
    # WHO else has been in this record since your copy — asked of the server's own
    # version history, and only when the server already told us it moved. The
    # name cached in _sync_meta at download time cannot answer this: it is a
    # server fact held locally and never refreshed, and it can only ever see one
    # editor. Reading it costs one query on the path where a human is about to
    # make a decision, and nothing at all on a clean push.
    editors = (
        _editors_since(
            config,
            auth_manager,
            resolved.table,
            resolved.sys_id,
            local_updated_on,
            me,
            me_confirmed,
            since_by=meta.get("sys_updated_by", ""),
        )
        if drifted
        else _NO_EDITOR_HISTORY
    )
    risk = assess_push_risk(
        me=me,
        remote_updated_by=remote_updated_by,
        drifted=drifted,
        changed_lines=_changed_lines,
        total_lines=_total_lines,
        me_confirmed=me_confirmed,
        # Server-sourced corroboration: who created it (same fetch), and who the
        # record's own history names as having changed it since your copy.
        other_editors=editors["others"],
        created_by=str(remote_record.get("sys_created_by") or "").strip(),
        # Cross-instance: the anchor describes the ORIGIN, so drift against the
        # TARGET was never determined. Passing drifted=False for that stood in for
        # "unknown" — and False is the reassuring branch, which is how a promotion
        # that overwrote another developer's later work on the target reported
        # "nothing unseen gets overwritten" at risk_level none.
        drift_known=not cross_instance_deploy,
    )
    # CONFLICT_OTHER_USER is asserted ONLY when identity is confirmed AND differs
    # — never on an unconfirmed guess (that was the false "someone else committed
    # your update set" bug). Unconfirmed-but-drifted still blocks as CONFLICT.
    # ``ownership_changed`` counts too: the server's history naming another editor
    # since your copy IS someone else's work at stake, even when you happen to
    # hold the last stamp — which is precisely the case the last-editor field
    # cannot see.
    confirmed_other = risk["other_user"] or risk["ownership_changed"]

    # Force-CAS: force approves overwriting exactly the version the caller
    # REVIEWED. If the server moved again between review and push, the approval
    # is stale — re-block with fresh info instead of overwriting an unseen edit.
    # ServiceNow's own sys_update_version history covers recovery of the
    # overwritten body, so no local backup is taken.
    if params.force and params.confirm_overwrite_updated_on:
        if params.confirm_overwrite_updated_on != remote_updated_on:
            by = f" by {remote_updated_by}" if remote_updated_by else ""
            return {
                "error": "FORCE_CONFIRM_STALE",
                "message": (
                    f"You approved overwriting the version of {params.confirm_overwrite_updated_on}, "
                    f"but the server is now at {remote_updated_on}{by} — it changed again after "
                    f"your review. Look at the fresh diff below, then re-push with "
                    f"confirm_overwrite_updated_on='{remote_updated_on}' if you still mean it."
                ),
                "risk": risk,
                "remote_updated_by": remote_updated_by,
                "remote_updated_on": remote_updated_on,
                "component": {
                    "table": resolved.table,
                    "sys_id": resolved.sys_id,
                    "name": resolved.name,
                },
                "diffs": _compute_field_diffs(resolved, remote_record, _CONFLICT_DIFF_CONTEXT),
            }

    # A cross-instance promotion never reached the gate below: `drifted` is False
    # there by construction, so it took no force, no confirmation of content, and
    # no review — and the warning describing what it overwrote was attached to the
    # SUCCESS ack, i.e. delivered after the write had already landed. That is the
    # shape that carried three of another developer's revisions to a target and
    # reported it afterwards.
    #
    # There is no anchor to gate on, so gate on the only evidence there is: the
    # target's own body differs from what is about to replace it. Same second
    # approval as any other overwrite — force=true — so this is a gate, not a wall.
    promotion_proof: Optional[Dict[str, Any]] = None
    if cross_instance_deploy and update_data and not params.force:
        # Is the body being promoted still the origin's current one? The drift
        # check is off on this path by construction (no shared baseline with the
        # target), which left "my copy is stale" undetectable in EITHER direction.
        origin_state = _origin_freshness(
            origin, resolved.table, resolved.sys_id, meta, list(resolved.fields)
        )
        lineage = _target_lineage(remote_record, meta, list(update_data.keys()))
        # The target holds only bodies the origin has held, and the origin has not
        # moved past this copy: nothing on the target is anyone's unseen work, and
        # nothing newer on the origin is being left behind. That is a clean
        # promotion, proven by content — the same standing a same-instance clean
        # fast-forward has, so it passes the same way. Anything short of both
        # stays at the gate below.
        if lineage["proven"] and origin_state.get("checked") and not origin_state.get("stale"):
            promotion_proof = {
                "verdict": "target_is_behind_origin",
                "proven_by": "content",
                "fields_matched": lineage["fields_matched"],
            }
    if cross_instance_deploy and update_data and not params.force and promotion_proof is None:
        field_diffs = _compute_field_diffs(
            resolved,
            remote_record,
            _CONFLICT_DIFF_CONTEXT,
            more_hint=(
                f" on diff_local_component(path, cross_instance=true, "
                f"{_instance_retry_hint(active)}, field=<this field>)"
            ),
        )
        verdict = _promotion_verdict(field_diffs, remote_updated_by)
        if lineage["proven"]:
            verdict["target_lineage"] = (
                "PROVEN: every field the target holds is a version its origin held — the "
                "removed lines are earlier versions of your own lines, not work done on the "
                "target. The push stops only because of the origin check above."
            )
        elif lineage["fields_unproven"]:
            verdict["target_lineage"] = (
                f"NOT PROVEN for {', '.join(lineage['fields_unproven'])}: the target's body "
                "is not any version this copy recorded from its origin. Either someone "
                "changed it on the target, or the origin had a revision this copy never "
                "downloaded. Read the diff below before forcing."
            )
        else:
            verdict["target_lineage"] = (
                f"NOT CHECKED for {', '.join(lineage['fields_unanchored'])}: this copy has "
                "no recorded origin version to compare against. Re-download it from its "
                "origin to anchor it, then push again."
            )
        verdict["lineage"] = lineage
        if origin_state.get("checked") and origin_state.get("stale"):
            if origin_state.get("verified_by") == "content":
                what = f"its source changed there ({', '.join(origin_state['fields_changed_on_origin'])})"
            else:
                # Counter only: it proves a change, not a change to the BODY.
                what = (
                    "its record changed there (no per-field anchor, so this may not be the source)"
                )
            stale_note = (
                f"YOUR COPY IS BEHIND ITS ORIGIN: on '{origin_state['origin_alias']}' {what} "
                f"since you downloaded it (yours: {origin_state['your_copy_from']}, origin now: "
                f"{origin_state['origin_now']}, last changed there by "
                f"'{origin_state['origin_last_editor'] or 'unknown'}'). Promoting this would "
                f"ship an old body and silently leave the newer origin work behind. "
                f"Re-download from '{origin_state['origin_alias']}' first. "
            )
        elif not origin_state.get("checked"):
            stale_note = (
                f"ORIGIN NOT CHECKED ({origin_state.get('reason', 'unknown')}) — whether your "
                f"copy is still current on '{origin}' was not established. "
            )
        else:
            stale_note = ""
        return {
            "error": "CROSS_INSTANCE_UNREVIEWED",
            "origin_freshness": origin_state,
            "message": (
                f"{stale_note}"
                f"{verdict['intent']} {risk['message']} Nothing was written. Re-run with "
                f"force=true once you have seen the target's version — optionally with "
                f"confirm_overwrite_updated_on='{remote_updated_on}', which re-blocks if the "
                f"target moves between your review and the push."
            ),
            # The question a promotion actually asks — am I bringing the target up
            # to date, or removing something only it has — answered from the diff
            # already computed here, instead of being named as a tool to go run.
            "promotion": verdict,
            # risk['message'] is embedded verbatim in 'message' above — attach the
            # structured signals without repeating the prose a second time.
            "risk": _risk_without_duplicate_message(risk),
            "target_instance": active,
            "remote_updated_by": remote_updated_by,
            "remote_updated_on": remote_updated_on,
            "fields_to_overwrite": list(update_data.keys()),
            "component": {
                "table": resolved.table,
                "sys_id": resolved.sys_id,
                "name": resolved.name,
            },
            # The line-level view of what the target loses, from the record already
            # fetched (computed once, above, for the promotion verdict) — so the
            # decision does not need another round trip.
            "diffs": field_diffs,
        }

    if drifted:
        if not params.force:
            component_info = {
                "table": resolved.table,
                "sys_id": resolved.sys_id,
                "name": resolved.name,
            }
            conflict_diffs = _compute_field_diffs(resolved, remote_record, _CONFLICT_DIFF_CONTEXT)
            if drift["unanchored"]:
                error_code = "CONFLICT_NO_ANCHOR"
            elif confirmed_other:
                error_code = "CONFLICT_OTHER_USER"
            else:
                error_code = "CONFLICT"
            # LIVE re-check: the drift gate compares against the local download
            # baseline, which can be stale. Frame the decision on the CURRENT
            # remote hold, not on who held it at download time — a hold that was
            # true at download but has since been committed must read as released.
            live_hold, hold_known = _record_update_set_hold(
                config, auth_manager, resolved.table, resolved.sys_id, me
            )
            if live_hold:
                live_note = (
                    f" LIVE: still held by '{live_hold['held_by']}' in the uncommitted update "
                    f"set '{live_hold['update_set']}' — force=true would overwrite their "
                    "in-progress work."
                )
            elif editors["others"]:
                # Nobody is HOLDING it, but the server's history says someone else
                # has been in it since your anchor. Their work is committed, not
                # in-progress — which makes it easier to revert, not safer to.
                who = "', '".join(editors["others"])
                live_note = (
                    f" LIVE: no open update set holds this record, but the server's version "
                    f"history shows '{who}' changed it after your copy was taken "
                    f"({editors['versions']} version(s) since). Their change is committed — "
                    f"pushing this copy would revert it."
                )
            elif not hold_known:
                # The hold question was not answered — no read, or an unreadable
                # row. Saying "no one is holding it" here is how a denied query
                # became a clearance right before offering a forced overwrite.
                live_note = (
                    " LIVE: could not determine whether an open update set holds this record "
                    "(the read did not come back). That is NOT the same as nobody holding it — "
                    "check it before forcing."
                )
            elif editors["checked"] and editors["complete"] and editors["attributable"]:
                # The ONLY branch allowed to call a force safe: nobody holds the
                # record, the history was read, it covered the whole range since
                # your anchor, and we know who you are. Anything less is evidence
                # that ran out, not evidence of safety.
                live_note = (
                    " LIVE: no one is holding this record now, and the server's version history "
                    "covers every change since your copy was taken — no other editor in it. If "
                    "your local copy is the intended final, this is a clean fast-forward."
                )
            else:
                # Say WHICH limit was hit. "Could not confirm" with no reason is
                # indistinguishable from "fine", and gets read as fine.
                if not editors["checked"]:
                    why = "it could not be read"
                elif not editors["versions"]:
                    why = (
                        "the server says this record changed, but no version of that change "
                        "is recorded — this table is not tracked in update sets, so the "
                        "history cannot say who made it"
                    )
                elif not editors["attributable"]:
                    why = (
                        "I could not confirm which user you are logged in as, so its authors "
                        "cannot be told apart from you"
                    )
                else:
                    why = (
                        f"only the {_EDITOR_HISTORY_LIMIT} most recent versions were read and "
                        f"they do not reach back to your copy — an older change by someone else "
                        f"can sit behind them"
                    )
                live_note = (
                    f" LIVE: no one is holding this record now, but the server's version history "
                    f"is inconclusive: {why}. That is NOT confirmation that only you have been in "
                    f"this record. Review the diff before forcing."
                )
            no_anchor_decision: Dict[str, Any] = {}
            if drift["unanchored"]:
                # Nothing was recorded about where this copy came from, so "is it
                # ahead of or behind the server" cannot be answered — and a
                # re-download cannot answer it either: reconcile keeps an
                # unanchored file that differs (LEGACY_KEPT) and records no anchor,
                # so sending the caller there was a loop. The read in hand is the
                # untruncated live record, so write it next to the copy as the
                # .remote mirror and hand back the decision as calls.
                sidecars: List[str] = []
                for field_name in update_data:
                    fpath = resolved.fields.get(field_name)
                    if fpath is None:
                        continue
                    mirror = mirror_path_for(fpath)
                    atomic_write_text(
                        mirror, normalize_source_eol(str(remote_record.get(field_name) or ""))
                    )
                    sidecars.append(mirror.name)
                where = f"path='{path}'"
                no_anchor_decision = {
                    "sidecars": sidecars,
                    "options": {
                        "keep_mine": (
                            f"update_remote_from_local({where}, force=true, "
                            f"confirm_overwrite_updated_on='{remote_updated_on}')"
                        ),
                        "take_server": (
                            f"diff_local_component({where}, refresh=true, on_local_edits='stash')"
                            " — your copy is set aside under _stash/, not deleted"
                        ),
                        "merge": (
                            "edit the main file using the .remote copy, then keep_mine; the "
                            ".remote clears itself after the push"
                        ),
                    },
                }
                # The scorer phrases drift against a download time; with no anchor
                # there is none, so "X changed this after your download" asserts an
                # ordering nobody read (live: a 2017 OOTB stamp reported as a change
                # made after a copy taken minutes ago). Say what is actually known.
                last_edit = (
                    f"'{remote_updated_by}' at {remote_updated_on}"
                    if remote_updated_by
                    else str(remote_updated_on)
                )
                risk = {
                    **risk,
                    "message": (
                        f"Unknown whether your copy includes the server's last change "
                        f"({last_edit}): there is no anchor to order them. Your push would "
                        f"replace the differing lines of the live version; ask before forcing."
                    ),
                    "factors": ["no sync anchor: copy's origin version unknown"],
                }
                head = (
                    f"No sync anchor recorded for this local copy, so there is NO evidence of "
                    f"which server version it was taken from — it could be older than what is "
                    f"live (server: {remote_updated_on}"
                    f"{f' by {remote_updated_by}' if remote_updated_by else ''}). The server's "
                    f"current body is now next to it as {', '.join(sidecars) or '.remote'}. "
                    f"Ask the user which one to keep: keep_mine, take_server, or merge "
                    f"(see decision_required)."
                )
            else:
                head = (
                    f"{risk['message']} (server: {remote_updated_on}, your copy: "
                    f"{local_updated_on})."
                )
            # Unanchored: a re-download keeps the differing copy (LEGACY_KEPT), so
            # pointing there is the old loop — take_server in decision_required is
            # the call that actually takes the latest.
            take_latest = (
                "Or take the server's copy: decision_required.options.take_server."
                if drift["unanchored"]
                else "Or re-download to take the latest instead."
            )
            message = (
                f"{head}{live_note} To overwrite exactly this reviewed version, push again with "
                f"force=true confirm_overwrite_updated_on='{remote_updated_on}' (re-blocks if "
                f"the server moves again; for a record tracked in an update set the overwritten "
                f"body is normally recoverable from the server's version history, which is not "
                f"guaranteed for every table). {take_latest}"
            )
            return {
                "error": error_code,
                "message": message,
                **({"decision_required": no_anchor_decision} if no_anchor_decision else {}),
                **({"resolved_by_name": True} if resolved_by_name else {}),
                # The non-unanchored head embeds risk['message'] verbatim; dedup
                # is containment-checked so the unanchored branch keeps its prose.
                "risk": _risk_without_duplicate_message(risk, containing=message),
                "remote_updated_by": remote_updated_by,
                "remote_updated_on": remote_updated_on,
                "local_downloaded_on": local_updated_on,
                "record_hold": live_hold,
                # Straight from the record's own version history — WHO has been in
                # it since your anchor, not who happens to hold the last stamp.
                "other_editors_since_your_copy": editors["others"],
                # What the history read actually proves, so the caller never has
                # to guess whether an empty list means "clean" or "ran out".
                "editor_history": {
                    "read": editors["checked"],
                    "covers_full_range": editors["complete"],
                    "attributable": editors["attributable"],
                    "versions_seen": editors["versions"],
                },
                "component": component_info,
                # WHICH bodies the server actually moved (content-verified), so the
                # block is never a bare timestamp assertion the caller must trust.
                "server_changed_fields": drift["moved_fields"],
                "drift_verified_by": "content" if drift["verifiable"] else "timestamp",
                # P1-1: the line-level diff of what THIS push would overwrite, from
                # the already-fetched remote_record (no extra round-trip). Lets the
                # caller decide force=true vs re-download without re-diffing.
                "diffs": conflict_diffs,
                # Same question a promotion asks, and just as relevant here: does
                # this push only add, or does it take lines off what the server
                # holds. Computed from the diff already in hand.
                "promotion": _promotion_verdict(conflict_diffs, remote_updated_by),
            }
        if confirmed_other:
            # Name who the history actually implicates. The last-stamp holder can
            # be you while the work at stake is someone else's — logging
            # sys_updated_by would record the overwrite against the wrong person.
            # The last stamp is logged with ITS OWN editor: pairing the history's
            # names with the last stamp's time attributed one person's save to
            # another (your own UI save logged as a coworker's edit).
            logger.warning(
                "force=true overwriting work by %s on %s/%s (%s; last stamp %s by %s)",
                ", ".join(editors["others"]) or remote_updated_by,
                resolved.table,
                resolved.name,
                resolved.sys_id,
                remote_updated_on,
                remote_updated_by or "unknown",
            )

    # 3. update_data was built above (with the magnitude used for risk scoring).
    if not update_data:
        result_nc: Dict[str, Any] = {
            "message": "No changes to push — local files match remote.",
            "component": {
                "table": resolved.table,
                "sys_id": resolved.sys_id,
                "name": resolved.name,
            },
        }
        if cross_instance_deploy:
            # "No changes" is the most reassuring sentence this tool can print,
            # and on a cross-instance deploy it is the one most likely to be
            # about the wrong server. The target is the ACTIVE instance unless
            # the call was routed with instance=<alias>, which write tools did
            # not advertise until v1.23.5 — so a deploy meant for the origin ran
            # against the active instance, found the change already there, and
            # reported this. Observed exactly once, on a real promotion that
            # never landed and was recorded as done.
            result_nc["nothing_was_deployed"] = True
            result_nc["compared_against"] = active
            result_nc["local_came_from"] = origin
            # Name the alias rather than telling the caller to go find it. The
            # observed failure mode for "look it up and retry" is not looking it
            # up — it is re-issuing the same broken call. Same reasoning as
            # _alias_for_instance_url's own docstring.
            result_nc["origin_alias"] = _alias_for_instance_url(origin)
            route = _routing_hint(origin)
            result_nc["message"] = (
                f"No changes to push — but this was compared against '{active}', NOT "
                f"'{origin}' where the local copy came from. Nothing was deployed "
                f"anywhere. To push to '{origin}', route the call to it: pass {route}."
            )
        # The watermark lagged while the bodies never diverged (a stamp bump from
        # your own push / an unrelated field). Local provably equals remote here —
        # update_data is empty — so advancing it is safe and stops the phantom
        # "changed on the server" from resurfacing on every later diff.
        if drift["timestamp_only"] and not cross_instance_deploy:
            _record_sync_meta(
                table_dir,
                resolved.name,
                resolved.sys_id,
                remote_updated_on,
                remote_updated_by,
                str(remote_record.get("sys_mod_count") or ""),
                _local_field_shas(resolved),
            )
            result_nc["stale_watermark_refreshed"] = remote_updated_on
        return result_nc

    # 3a. ServiceNow-delivered record? Read LIVE from the record's package — the
    # verdict at download time is a local copy of a server fact, and the target
    # of a cross-instance deploy is not even the record that was downloaded.
    # Gate, not wall: editing baseline is sometimes the call; it should be made
    # knowing the upgrade will skip this record from now on. Only a PROVEN
    # ServiceNow origin asks. Undetermined does not ask (an unreadable package
    # would otherwise nag on every push until the approval is filled in by
    # reflex) — but it is said, never dropped.
    from servicenow_mcp.utils.record_origin import SERVICENOW as _SN_OWNED
    from servicenow_mcp.utils.record_origin import UNDETERMINED as _ORIGIN_UNKNOWN
    from servicenow_mcp.utils.record_origin import clone_call, record_origin

    record_owner = record_origin(config, auth_manager, resolved.table, resolved.sys_id)
    if record_owner.get("verdict") == _SN_OWNED and params.confirm_servicenow_edit != "approve":
        return _servicenow_owned_decision(resolved, path, record_owner, clone_call)

    # 3b. Align the session scope to the component's scope BEFORE writing. A REST
    # write to a scoped record is rejected (403 cross-scope) when the session's
    # current app is a different scope — even though the same user can save it in
    # the in-scope UI. The component's scope is known from the record we just
    # read, so set it proactively (browser auth only; best-effort — if it can't
    # switch, the write still attempts and the 403 path below explains why).
    from servicenow_mcp.tools.session_context_tools import (
        _is_browser_auth,
        check_update_set_for_push,
        set_application_scope,
    )

    update_set_warning: Optional[Dict[str, str]] = None
    if _is_browser_auth(config):
        sc = remote_record.get("sys_scope")
        scope_sys_id = str(sc.get("value") or "") if isinstance(sc, dict) else str(sc or "")
        if params.update_set:
            # Named in the call: this write goes there and the session is put
            # back afterwards, whatever another session made current meanwhile.
            pin.update(table=resolved.table, sys_id=resolved.sys_id)
            refused = _pin_update_set(
                config, auth_manager, params.update_set.strip(), scope_sys_id, pin
            )
            if refused:
                return refused
        elif scope_sys_id:
            before_app = _session_app_id(config, auth_manager)
            switched = set_application_scope(config, auth_manager, scope_sys_id)
            if not switched.get("success"):
                logger.info(
                    "Pre-write scope align to %s did not confirm: %s",
                    scope_sys_id,
                    switched.get("error"),
                )
            elif before_app != scope_sys_id:
                # The app switch moved the session into that app's set, which the
                # server's G11 (run before this tool) never saw. Ask about it here,
                # and put the session back if the answer is still owed.
                from servicenow_mcp.policies.write_guards import (
                    update_set_question_after_switch,
                )

                question = update_set_question_after_switch(
                    config, auth_manager, "update_remote_from_local", params.confirm_update_set
                )
                if question:
                    restored = _restore_session_app(config, auth_manager, before_app)
                    return {
                        "success": False,
                        "written": False,
                        "error": "UPDATE_SET_QUESTION",
                        "decision_required": True,
                        "message": (
                            f"{question} (This record is in another app, so the push switched "
                            "the session into it to write; that app's current set is the one "
                            "asked about.)"
                        ),
                        "session_application": restored,
                    }
        # 3c. Which update set is about to CAPTURE this write, and is it the one
        # this record was last worked in? Read only, and only after the scope
        # align — switching the current application switches the update set with
        # it, so asking earlier answers about a session state that no longer
        # exists. Warn-/confirm-only by design: a push that silently lands in
        # 'Default' never ships, and a set switched since the last edit may split
        # one change across two sets — but auto-creating or auto-switching a set is
        # a write side effect of its own. Surfacing it costs nothing and leaves the
        # call to a human. table+sys_id let it compare against this record's last
        # capture (per-instance sys_update_xml), correct across prod/dev/test.
        update_set_warning = check_update_set_for_push(
            config, auth_manager, resolved.table, resolved.sys_id
        )

    # 4. Delegate to existing update_portal_component
    try:
        result = update_portal_component(
            config,
            auth_manager,
            UpdatePortalComponentParams(
                table=resolved.table,
                sys_id=resolved.sys_id,
                update_data=update_data,
            ),
        )
    except Exception as e:
        return {
            "success": False,
            "error": f"Push failed: {e}",
        }

    # 4b. ServiceNow-side rejection: update_portal_component returns an error
    # dict on HTTP >= 400 (it does NOT raise). Treat that as a failure — do NOT
    # update _sync_meta (a poisoned meta makes the next diff falsely report "no
    # drift", hiding that the remote never changed), and return actionable
    # guidance instead of a bare ACL string the caller has to guess at.
    status = result.get("status")
    if result.get("error") or (isinstance(status, int) and status >= 400):
        detail = str(result.get("error", "")).lower()
        is_acl = status == 403 or "acl" in detail or "security constraint" in detail

        # For ACL/403, internally resolve who holds the scope's in-progress update
        # set(s) so the caller sees the likely culprit without a manual lookup.
        active_sets: List[Dict[str, str]] = []
        if is_acl:
            scope_value = ""
            try:
                rec = _fetch_portal_component_record(
                    config, auth_manager, resolved.table, resolved.sys_id, ["sys_scope"]
                )
                sc = rec.get("sys_scope")
                scope_value = str(sc.get("value") or "") if isinstance(sc, dict) else str(sc or "")
            except Exception as exc:
                logger.warning("Could not resolve component scope for 403 diagnosis: %s", exc)
            active_sets = _active_update_sets(config, auth_manager, scope_value)

        # Record-level LIVE hold: is THIS record currently held in someone else's
        # uncommitted update set? (Membership — not the scope-wide list above, and
        # not the local download baseline.) This is the signal a human sees in the
        # UI banner "modified in update set X by <user>, not committed" — the one
        # the time-window concurrent guard misses when the edit is old.
        record_hold: Optional[Dict[str, str]] = None
        if is_acl:
            record_hold, _ = _record_update_set_hold(
                config, auth_manager, resolved.table, resolved.sys_id, me
            )

        if is_acl:
            # Report the FACTS, not a guessed cause. A Table-API 403 does not tell
            # us WHY, so we lead with what is certain and name candidates, never a
            # verdict — in EITHER direction. Asserting the update-set hold as the
            # cause sent users chasing it on sp_* tables where it was not; asserting
            # it was NOT the cause ("don't wait on any update set", "verify roles")
            # was just as unread, and was measured wrong: in one session and scope,
            # exactly the records held in another user's open set 403'd while their
            # siblings saved, and a save in the caller's own set cleared it.
            is_sp = resolved.table.startswith("sp_")
            parts = [
                f"HTTP 403: ServiceNow received the Table-API write to "
                f"{resolved.table}/{resolved.sys_id} on '{active}' and rejected it. Local files "
                "and _sync_meta are UNCHANGED. A Table-API 403 does not report its own cause."
            ]
            if record_hold:
                parts.append(
                    f"Candidate cause (not confirmed): this record is held by "
                    f"'{record_hold['held_by']}' in the still-open update set "
                    f"'{record_hold['update_set']}', which is not yours. Records held this way "
                    "have been seen to 403 while other records in the same session, scope and "
                    "update set saved — so roles are not the first suspect. It is a leftover "
                    "uncommitted change, not a sign anyone is editing now."
                )
            if is_sp:
                parts.append(
                    f"{'Other candidate' if record_hold else 'Most likely cause'}: "
                    f"'{resolved.table}' is a Service Portal table whose write "
                    "is gated by protections beyond role/ACL — a script-field source-context "
                    "(Referer) check, sys_policy record protection, or a condition-scripted field "
                    "ACL — that the generic Table API cannot satisfy. This routinely passes on one "
                    "instance and 403s on another with identical roles (works on dev, blocked on "
                    "test)."
                )
            elif not record_hold:
                parts.append(
                    "Likely cause: the account lacks write ACL on this table/scope on the target "
                    "instance — verify roles. The session scope was already aligned, so do NOT "
                    "blindly retry."
                )
            remedy = (
                "Reliable paths (independent of the exact cause): "
                + (
                    "edit this record in the SP Designer UI on that instance (the UI carries the "
                    "source-context the Table API lacks), or "
                    if is_sp
                    else "edit this record in the ServiceNow UI on that instance, or "
                )
                + "promote via an Update Set — commit the change on the source (manage_changeset), "
                "then retrieve + commit it on the target in the UI."
            )
            parts.append(remedy)
            hint = " ".join(parts)
        else:
            hint = (
                "Remote rejected the write. Local files and _sync_meta are UNCHANGED; "
                "resolve the error and retry."
            )
        # Single, unambiguous next step so the CALLER never has to infer one from
        # prose (and never loops on a retry/close-the-update-set dead end). This is
        # the deterministic signal; `hint` carries the human-readable detail.
        if is_acl:
            ui_name = "SP Designer" if resolved.table.startswith("sp_") else "record form (Studio)"
            blocked_reason = "target_write_acl_denied"
            if record_hold:
                recommended_action = (
                    f"Open '{resolved.name}' in the {active} UI ({ui_name}) with the record's "
                    f"application selected, choose to continue in YOUR current update set when "
                    f"warned about '{record_hold['update_set']}', and make the edit there. That "
                    f"save puts the record in your update set; then re-run diff_local_component — "
                    f"anything still pending can be pushed again. Do NOT blind-retry this push "
                    f"before that save, and do not wait on the other user: nobody has to be editing "
                    f"for an open set to hold a record."
                )
            else:
                recommended_action = (
                    f"Edit '{resolved.name}' directly in the {active} UI ({ui_name}), then re-run "
                    f"diff_local_component to verify. Do NOT retry this Table-API push unchanged — "
                    f"a role/ACL fix on '{active}' or the UI edit is what lands it."
                )
        else:
            blocked_reason = "target_rejected_write"
            recommended_action = (
                "Resolve the server error above, then re-push. Local files are UNCHANGED. Do NOT "
                "blind-retry the same payload."
            )
        response: Dict[str, Any] = {
            "success": False,
            "error": result.get("error", "Push rejected by ServiceNow."),
            "status": status,
            "target_instance": active,
            "component": {
                "table": resolved.table,
                "sys_id": resolved.sys_id,
                "name": resolved.name,
            },
            "fields_attempted": list(update_data.keys()),
            "sync_meta_updated": False,
            "blocked_reason": blocked_reason,
            "recommended_action": recommended_action,
            "hint": hint,
        }
        if active_sets:
            response["active_update_sets"] = active_sets
        if record_hold:
            response["record_hold"] = record_hold
        return response

    # 5. Post-write LANDING VERIFICATION. A non-error return from the Table API
    #    does NOT prove the field content persisted: sp_* Service Portal tables can
    #    accept the write, return success, yet silently drop a script field
    #    (source-context / protection-policy checks that differ per instance —
    #    "works on dev, silently no-ops on test"). sys_mod_count bumping is NOT
    #    proof the content landed. So we re-read the ACTUAL pushed fields and
    #    recompute the same diff that decided the push: if any field we just pushed
    #    still differs from local, the write did not land — report success:false
    #    LOUDLY and do NOT poison _sync_meta (a poisoned anchor makes the
    #    next diff falsely say "no drift", hiding the non-landing forever).
    #    sys_updated_by rides this same re-read at no extra cost — it becomes the
    #    anchor OWNER recorded in step 5b.
    verify_fields = list(update_data.keys()) + ["sys_updated_on", "sys_updated_by", "sys_mod_count"]
    fresh_remote: Optional[Dict[str, Any]] = None
    try:
        # full=True: same untruncated read as the pre-push gate — a >50k field
        # clipped by sn_query would still differ from the full local copy after a
        # perfect push and raise a false WRITE_NOT_LANDED.
        fresh_remote = _fetch_portal_component_record(
            config, auth_manager, resolved.table, resolved.sys_id, verify_fields, full=True
        )
    except ValueError as e:
        logger.warning("Post-write landing verification could not re-read record: %s", e)

    if fresh_remote is not None:
        still_diff, _, _ = _build_update_data_and_magnitude(resolved, fresh_remote)
        not_landed = [f for f in update_data if f in still_diff]
        if not_landed:
            return {
                "success": False,
                "landed": False,
                "error": "WRITE_NOT_LANDED",
                "message": (
                    f"ServiceNow accepted the write (no HTTP error) but {len(not_landed)} "
                    f"field(s) did NOT persist on '{active}': {', '.join(not_landed)}. This is the "
                    f"silent non-landing sp_* Service Portal tables exhibit when a write is "
                    f"accepted but a protection / source-context check drops the field content — "
                    f"sys_mod_count may have bumped anyway, which is NOT proof of landing. Local "
                    f"files and _sync_meta are UNCHANGED. Edit this record in the SP Designer UI on "
                    f"'{active}', or promote via an Update Set instead of a per-record Table-API write."
                ),
                "target_instance": active,
                "fields_not_landed": not_landed,
                "component": {
                    "table": resolved.table,
                    "sys_id": resolved.sys_id,
                    "name": resolved.name,
                },
                "sync_meta_updated": False,
            }

    # 5b. Landing confirmed (or unverifiable) → record the new sync anchor:
    #     the timestamp AND the editor. Dropping sys_updated_by here is what made a
    #     settled push re-litigate itself: next diff compared the current editor
    #     (you) against an anchor owner still holding the ORIGINAL author name,
    #     and reported an "ownership change" for the edit you had just made.
    #     NOT after a cross-instance promotion: this tree's anchor describes its
    #     ORIGIN. Writing the target's sys_id and sys_mod_count into it made the
    #     next push to the origin compare the origin's live counter against the
    #     TARGET's — a target counter at or above the origin's hid every edit
    #     made on the origin since, which is the one thing the anchor exists to see.
    if not cross_instance_deploy:
        try:
            _record_sync_meta(
                table_dir,
                resolved.name,
                resolved.sys_id,
                str((fresh_remote or {}).get("sys_updated_on") or ""),
                _display_str((fresh_remote or {}).get("sys_updated_by")) or me,
                str((fresh_remote or {}).get("sys_mod_count") or ""),
                _local_field_shas(resolved),
            )
        except Exception as e:
            logger.warning("Failed to update _sync_meta.json after push: %s", e)

    # The push reconciled local and server, so a leftover .remote server-mirror
    # sidecar (from an earlier conflict) is now stale — clear it.
    try:
        for field_name, fpath in resolved.fields.items():
            if field_name in update_data and fpath.exists():
                cleanup_mirror(fpath)
    except OSError as e:
        logger.warning("Failed to clear stale mirror sidecars after push: %s", e)

    # 6. Compact success ack (reached only on a confirmed successful push). This
    #    tool returns no bodies — they live on disk — so everything past the
    #    contract below was packaging, not information: prose that paraphrased its
    #    own fields, an echo of the caller's own input, and the absolute path the
    #    caller just passed in. Measured at ~278 tokens per success across the real
    #    call corpus, for a result that says "it worked".
    #
    #    What stays is every SAFETY signal, in full:
    #      landed          — verified landing (True) vs one we could not re-read
    #                        ("unverified"); never a bare optimistic success.
    #      target_instance — WHICH instance took the write. The multi-instance
    #                        story rests on this never being implicit.
    #      risk / warnings  — forwarded below whenever they carry something. They
    #                        are rare by construction, so they cost nothing here.
    ack: Dict[str, Any] = {
        "success": True,
        "landed": True if fresh_remote is not None else "unverified",
        "target_instance": active,
        "sys_id": resolved.sys_id,
        "fields_pushed": list(update_data.keys()),
        "risk_level": risk["level"],
        "change_ratio": risk["change_ratio"],
    }
    # A level above "none" on a SUCCESS means the caller forced this push over
    # server-side drift (an unforced drift returned CONFLICT long before here).
    # That is the one success where the detail — who moved it, what changed, how
    # much — must stay readable instead of collapsing to a grade.
    if risk["level"] != "none":
        ack["risk"] = risk
    # Our own landing verification could not run (the re-read failed), so the
    # delegate's post-write check is the only evidence there is — forward what it
    # found. When our re-read DID run it is the stricter, normalization-aware one,
    # and any mismatch there already returned WRITE_NOT_LANDED above.
    if fresh_remote is None:
        validation = result.get("validation")
        mismatched = validation.get("mismatched_fields") if isinstance(validation, dict) else None
        if mismatched:
            ack["fields_mismatched"] = [m.get("field") for m in mismatched]
    # The write succeeded but was captured somewhere it cannot ship from. Reported
    # on the SUCCESS path on purpose: it is not a push failure, it is a delivery
    # failure that would otherwise stay invisible until the release is missing it.
    # Routed through `result` so it rides the same forwarding path as the delegate's
    # own warnings below — one place decides what a warning looks like in the ack.
    if update_set_warning:
        result["update_set_warning"] = update_set_warning
    # Genuine warnings from the delegate ride along untouched — an oversized
    # payload or a pre-flight caveat is exactly what a compact ack must not eat.
    for warning_key in ("size_warnings", "pre_flight_warnings", "update_set_warning"):
        if result.get(warning_key):
            ack[warning_key] = result[warning_key]
    if not resolved.instance_url:
        ack["origin_unverified"] = _ORIGIN_UNVERIFIED_MSG
    if promotion_proof:
        ack["promotion"] = promotion_proof
    if record_owner.get("verdict") == _SN_OWNED:
        ack["servicenow_owned_edited"] = (
            f"Edited a ServiceNow-delivered record ({record_owner.get('package')}) in place: "
            "the next upgrade will skip it."
        )
    elif record_owner.get("created_in_vendor_scope"):
        # Said, so a push into a ServiceNow app's scope never passes silently:
        # the reader sees which proof let it through.
        ack["origin_note"] = (
            f"In a ServiceNow app's scope ({record_owner.get('package')}) but not delivered: "
            f"{record_owner['created_in_vendor_scope']}. No upgrade carries it, so no approval."
        )
    elif record_owner.get("verdict") == _ORIGIN_UNKNOWN:
        ack["origin_undetermined"] = (
            "Could not tell whether ServiceNow delivered this record "
            f"({record_owner.get('reason', 'unknown')}); it was pushed without that check."
        )
    return ack


def _owned_message(resolved: "_ResolvedComponent", origin: Dict[str, Any]) -> str:
    """Say only what was read: the package always, delivery only when nothing argues against it."""
    what = f"{resolved.table}/{resolved.name}"
    package = origin.get("package")
    if origin.get("history") != "no_local_birth":
        return (
            f"{what} is delivered by ServiceNow ({package}). Nothing was pushed. "
            "Ask the user which option."
        )
    # Edited here, but not created here: delivered-then-edited and made-elsewhere-
    # then-moved-in look the same from this instance. Calling it "delivered" sent
    # the user into an upgrade warning about a widget they wrote themselves.
    return (
        f"{what} sits in ServiceNow's '{package}' scope. It was created "
        f"{origin.get('created_on') or '(unknown date)'} by "
        f"{origin.get('created_by') or '(unknown user)'}, and no local update set on this "
        "instance recorded that creation — so it is either a delivered record edited "
        "later, or one made on another instance and moved here. Which, was not read. "
        "Nothing was pushed. Ask the user whether they made it: if so, edit in place "
        "(no upgrade carries it); if not, clone."
    )


def _servicenow_owned_decision(
    resolved: "_ResolvedComponent",
    path: Path,
    origin: Dict[str, Any],
    clone_call: Any,
) -> Dict[str, Any]:
    """A question, with each answer as a ready call — not a refusal."""
    options: List[Dict[str, Any]] = [
        {
            "choice": "edit in place",
            "effect": "the next upgrade skips this record; ServiceNow fixes stop reaching it",
            "call": f"update_remote_from_local(path='{path}', confirm_servicenow_edit='approve')",
        }
    ]
    record_class = str(origin.get("record_class") or resolved.table)
    clone = clone_call(record_class, resolved.sys_id, resolved.name)
    if clone:
        options.append(
            {
                "choice": "clone and edit the copy",
                "effect": "the original stays upgradeable; pages must be pointed at the copy",
                "calls": [
                    clone,
                    (
                        "manage_portal_layout(action='replace_widget', instance_id=<each "
                        "instance of the original ON THE PAGES THE USER MEANS — pages are shared "
                        "between portals>, sp_widget=<new_id>)"
                        if record_class == "sp_widget"
                        else "manage_portal_component(action='update_code', table='sp_theme', "
                        "sys_id=<theme>, update_data={'header' or 'footer': <clone sys_id>}) — a "
                        "ServiceNow-delivered theme becomes a customization too; ask first"
                    ),
                    "download_portal_sources(widget_ids=['<new_id>']) — then edit and push it",
                ],
            }
        )
    return {
        "success": False,
        "error": "SERVICENOW_OWNED",
        "message": _owned_message(resolved, origin),
        "component": {"table": resolved.table, "sys_id": resolved.sys_id, "name": resolved.name},
        "origin": origin,
        "decision_required": {"options": options},
    }


# --- where a difference came from (diff_local_component compare_to, provenance) --

_PROVENANCE_CHUNK = 100


def _sn_time(value: Any) -> Optional[datetime]:
    """A Table API stamp ('2026-12-15 07:03:00', UTC) or an ISO one, as aware UTC."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _latest_rows(
    config: ServerConfig, auth: AuthManager, names: List[str], extra: str, fields: str
) -> Dict[str, Dict[str, Any]]:
    """Newest sys_update_xml row per update name. Raises when a read fails."""
    out: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(names), _PROVENANCE_CHUNK):
        chunk = names[start : start + _PROVENANCE_CHUNK]
        rows = sn_query_all(
            config,
            auth,
            table="sys_update_xml",
            query=f"nameIN{','.join(chunk)}{extra}^ORDERBYDESCsys_updated_on",
            fields=fields,
            page_size=100,
            max_records=len(chunk) * 20,
            display_value=False,
            fail_silently=False,
            parallel=False,
        )
        for row in rows:
            out.setdefault(str(row.get("name") or ""), row)
    return out


def _root_instance_url(root: Path) -> str:
    """The instance a download root was read from, by its own _download.json files.

    Each table's record names the instance it was read from. The tree-level
    origin lookup walks UP past the root and can land on a settings file of a
    different tree — measured: a qa cache resolved to another instance, and
    every lookup on the right asked the wrong server.
    """
    counts: Dict[str, int] = {}
    for record in root.glob("**/_download.json"):
        try:
            data = json_fast.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for run in data.values() if isinstance(data, dict) else []:
            url = str((run or {}).get("instance_url") or "").rstrip("/")
            if url:
                counts[url] = counts.get(url, 0) + 1
    if counts:
        return max(counts, key=lambda u: counts[u])
    return _resolve_origin_url(root)


def _committed_sets(
    config: ServerConfig, auth: AuthManager, set_names: List[str]
) -> Dict[str, Dict[str, Any]]:
    """Set name -> its committed sys_remote_update_set row on this instance.

    By name, the way a set travels: the retrieved copy keeps the source set's
    name. Raises when a read fails.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(set_names), _PROVENANCE_CHUNK):
        chunk = set_names[start : start + _PROVENANCE_CHUNK]
        rows = sn_query_all(
            config,
            auth,
            table="sys_remote_update_set",
            query=f"nameIN{','.join(chunk)}^state=committed^ORDERBYDESCsys_updated_on",
            fields="name,state,sys_updated_on",
            page_size=100,
            max_records=len(chunk) * 5,
            display_value=False,
            fail_silently=False,
            parallel=False,
        )
        for row in rows:
            out.setdefault(str(row.get("name") or ""), row)
    return out


def _classify_origin(left: Optional[Dict[str, Any]], committed: Set[str]) -> str:
    if left is None:
        return "no_update_record"
    set_name = str(left.get("update_set.name") or "")
    state = str(left.get("update_set.state") or "").lower()
    if set_name.lower() == "default":
        return "default_set"
    if state == "ignore":
        return "ignored_set"
    if state != "complete":
        return "in_progress_set"
    return "committed_but_differs" if set_name in committed else "complete_not_on_right"


def _lookup_name(comp: Dict[str, Any]) -> str:
    return str(comp.get("update_name") or comp.get("via_parent") or "")


def _resolve_parents(
    left_ctx: Tuple[ServerConfig, AuthManager], comps: List[Dict[str, Any]]
) -> None:
    """Set ``via_parent`` on child rows: the parent's update name, derived from
    the row or read off the parent record on the left instance."""
    wanted: Dict[str, Set[str]] = {}
    for comp in comps:
        parent = comp.get("parent_ref") or {}
        if comp.get("update_name") or not parent:
            continue
        if parent.get("update_name"):
            comp["via_parent"] = parent["update_name"]
        elif parent.get("table") and parent.get("sys_id"):
            wanted.setdefault(parent["table"], set()).add(parent["sys_id"])
    for table, ids in wanted.items():
        found: Dict[str, str] = {}
        ordered = sorted(ids)
        for start in range(0, len(ordered), _PROVENANCE_CHUNK):
            rows = sn_query_all(
                left_ctx[0],
                left_ctx[1],
                table=table,
                query=f"sys_idIN{','.join(ordered[start : start + _PROVENANCE_CHUNK])}",
                fields="sys_id,sys_update_name",
                page_size=100,
                max_records=_PROVENANCE_CHUNK,
                display_value=False,
                fail_silently=False,
                parallel=False,
            )
            for row in rows:
                if row.get("sys_update_name"):
                    found[str(row.get("sys_id"))] = str(row["sys_update_name"])
        for comp in comps:
            parent = comp.get("parent_ref") or {}
            if parent.get("table") == table and parent.get("sys_id") in found:
                comp["via_parent"] = found[parent["sys_id"]]


def save_compare_result(result: Dict[str, Any], save_to: str) -> Dict[str, Any]:
    """Write the whole root comparison to a file; answer with the summary.

    For a program that builds a report from it (a sheet of every difference):
    the response budget cuts ``components`` for the model's sake, and that cut
    is wrong for a file nobody reads in context. A relative path is under the
    left root. A failed write says so and keeps the inline answer.
    """
    target = Path(os.path.expanduser(save_to))
    if not target.is_absolute():
        target = Path(str(result.get("left") or ".")) / target
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        return {**result, "save_error": f"Could not write {target}: {exc}"}
    out = {k: v for k, v in result.items() if k != "components"}
    out["saved_to"] = str(target)
    out["components_saved"] = len(result.get("components") or [])
    return out


def attach_provenance(
    result: Dict[str, Any],
    left_ctx: Optional[Tuple[ServerConfig, AuthManager]],
    right_ctx: Optional[Tuple[ServerConfig, AuthManager]],
) -> Dict[str, Any]:
    """Tag each difference with the update set it came from, dev -> test.

    Left (``path``) is where the change was made: its newest sys_update_xml row
    names the set and that set's state. Right (``compare_to``) is where it
    should have landed: a committed remote set of the same name there. Only
    differing and left-only records are looked up. A read that fails leaves
    ``origin: undetermined`` — never "no update record", which would read as
    "nobody made this change".
    """
    if not left_ctx or not right_ctx:
        result["provenance_error"] = (
            "provenance needs both roots' instances configured (their _download.json "
            "instance_url must match an alias in SERVICENOW_INSTANCE_CONFIG)."
        )
        return result
    considered = [
        c for c in result.get("components", []) if c["status"] in ("different", "only_in_left")
    ]
    try:
        _resolve_parents(left_ctx, considered)
    except Exception as exc:  # noqa: BLE001 - children stay undetermined
        result["provenance_parent_error"] = f"parent records could not be read: {str(exc)[:200]}"
    for comp in considered:
        if not _lookup_name(comp):
            # Recorded under a parent's update that could not be named: nothing
            # is claimed about its history.
            comp["origin"] = "undetermined"
    targets = [c for c in considered if _lookup_name(c)]
    if not targets:
        return result
    names = sorted({_lookup_name(c) for c in targets})
    try:
        left_rows = _latest_rows(
            *left_ctx, names, "", "name,sys_updated_on,update_set.name,update_set.state"
        )
        set_names = sorted({str(r.get("update_set.name") or "") for r in left_rows.values()} - {""})
        committed_sets = _committed_sets(*right_ctx, set_names)
    except Exception as exc:  # noqa: BLE001 - any failed read leaves it undetermined
        for comp in targets:
            comp["origin"] = "undetermined"
        result["provenance_error"] = f"update history could not be read: {str(exc)[:200]}"
        return result
    counts: Dict[str, int] = {}
    for comp in targets:
        update_name = _lookup_name(comp)
        left = left_rows.get(update_name)
        set_name = str((left or {}).get("update_set.name") or "")
        right = committed_sets.get(set_name)
        comp["origin"] = _classify_origin(left, set(committed_sets))
        if comp.get("via_parent") and left is None:
            # The parent's name is derived or read, not the row's own: finding
            # nothing under it does not prove nobody changed the row.
            comp["origin"] = "undetermined"
        if left:
            comp["update_set"] = {
                "name": left.get("update_set.name"),
                "state": left.get("update_set.state"),
                "updated": left.get("sys_updated_on"),
            }
        if right:
            comp["committed_on_right"] = {"set": set_name, "updated": right.get("sys_updated_on")}
    by_table: Dict[str, Dict[str, int]] = {}
    for comp in considered:
        counts[comp["origin"]] = counts.get(comp["origin"], 0) + 1
        row = by_table.setdefault(comp["table"], {})
        row[comp["origin"]] = row.get(comp["origin"], 0) + 1
    result["summary"]["origins"] = counts
    # Kept in the summary, which a response budget never cuts: the rollup
    # survives even when the component list does not.
    result["summary"]["origins_by_table"] = by_table
    _note_stale_right_cache(result, right_ctx, {c["table"] for c in targets})
    return result


def _note_stale_right_cache(
    result: Dict[str, Any], right_ctx: Tuple[ServerConfig, AuthManager], tables: Set[str]
) -> None:
    """Warn when the right cache predates the right instance's last commit."""
    try:
        rows = sn_query_page(
            right_ctx[0],
            right_ctx[1],
            table="sys_remote_update_set",
            query="state=committed^ORDERBYDESCsys_updated_on",
            fields="name,sys_updated_on",
            limit=1,
            offset=0,
            display_value=False,
        )[0]
    except Exception as exc:  # noqa: BLE001
        result["cache_freshness"] = f"undetermined: last commit could not be read ({exc})"
        return
    last = _sn_time(rows[0].get("sys_updated_on")) if rows else None
    if last is None:
        result["cache_freshness"] = (
            "undetermined: no committed update set was found on the right instance"
        )
        return
    right_root = Path(result["right"])
    older, unrecorded = [], []
    for table in sorted(tables):
        stamps = []
        for table_dir in _find_table_dirs(right_root, table):
            for run in ("full", "last_subset"):
                stamp = _sn_time(_download_record(table_dir, run).get("downloaded_at"))
                if stamp:
                    stamps.append(stamp)
        if not stamps:
            # No download record (portal downloads write none): its age was
            # never read, which is not the same as old.
            unrecorded.append(table)
        elif max(stamps) < last:
            older.append(table)
    notes = []
    if older:
        notes.append(
            f"right cache is older than the last commit on right ({rows[0].get('name')} at "
            f"{rows[0].get('sys_updated_on')} UTC) for {', '.join(older)} — re-download "
            "those on the right before trusting their differences."
        )
    if unrecorded:
        notes.append(
            f"undetermined for {', '.join(unrecorded)}: no download record on the right, so "
            "its age could not be read."
        )
    if notes:
        result["cache_freshness"] = " ".join(notes)
