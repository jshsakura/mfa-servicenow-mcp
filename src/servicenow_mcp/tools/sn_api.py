"""Core cross-domain ServiceNow tools merged from legacy MCP projects."""

import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple
from urllib.parse import parse_qs, parse_qsl, unquote, urlparse

import requests
from pydantic import BaseModel, Field

from servicenow_mcp.auth._login_call_scope import carry_call_scope
from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils import json_fast
from servicenow_mcp.utils.capabilities import (
    domain_for_table,
    feature_state,
    table_feature,
    tables_exist_without_feature,
)
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.query_fields import near_matches, table_columns, unknown_query_fields
from servicenow_mcp.utils.registry import register_tool
from servicenow_mcp.utils.sync_anchor import field_sha
from servicenow_mcp.version import __version__

logger = logging.getLogger(__name__)

# Fields that explode payloads when requested. Trigger limit clamp regardless
# of table — guards every table, not a hand-picked list.
HEAVY_FIELDS = {"script", "template", "css", "client_script", "link", "demo_data", "html"}

# Default field projection applied when caller passes no `fields`.
# ServiceNow Table API silently drops fields that don't exist on the target
# table, so this list works universally — common columns return when present,
# missing ones are no-ops. Callers who need more must opt-in via `fields=`.
UNIVERSAL_SAFE_FIELDS = (
    "sys_id,sys_class_name,sys_created_on,sys_updated_on,"
    "name,number,short_description,state,active,sys_scope"
)

# Response budget, in characters. It has to fit under the CLIENT's cap, not just
# under a context window: Claude Code refuses a tool result over 25,000 tokens and
# writes it to a file instead, which then has to be read back in pieces. The old
# 200,000 total and 50,000 per value overran that twelve times in the logs, down
# to a single clipped stylesheet (50,795 characters) — CSS and non-Latin text run
# near two characters a token. A clipped value still carries its whole-body hash.
MAX_TOTAL_RESPONSE_SIZE = 40_000
MAX_FIELD_CHARS = 20_000

# ---------------------------------------------------------------------------
# Cached field normalization — avoids repeated split/lower on identical strings.
# ---------------------------------------------------------------------------
_FIELD_NORM_CACHE: Dict[str, List[str]] = {}
_FIELD_NORM_CACHE_MAX = 128


def _normalize_fields(fields: str) -> List[str]:
    """Return lowercased, stripped field list from a comma-separated string.

    Results are cached so repeated queries with the same field string
    skip redundant split+lower work.
    """
    cached = _FIELD_NORM_CACHE.get(fields)
    if cached is not None:
        return cached
    normalized = [f.strip().lower() for f in fields.split(",")]
    if len(_FIELD_NORM_CACHE) < _FIELD_NORM_CACHE_MAX:
        _FIELD_NORM_CACHE[fields] = normalized
    return normalized


def strip_empty_fields(record: Dict[str, Any]) -> Dict[str, Any]:
    """Drop null/empty values to cut token cost.

    ServiceNow returns every requested field even when unset (commonly
    ``""`` or ``None``). For sparse records — most are sparse — those empty
    fields can be 30-50% of payload tokens. Field absence is interpreted
    as "not set" by callers.

    Drops: ``None``, ``""``, ``{}``, ``[]``.
    Keeps: ``0``, ``False``, ``"0"``, ``"false"`` — meaningful values.
    """
    return {k: v for k, v in record.items() if v is not None and v != "" and v != {} and v != []}


# Columnar encoding for multi-row results. On the real-usage corpus (12,936
# calls) ~28.7% of a multi-row sn_query payload's bytes are the field-name keys
# repeated once per row; emitting the keys ONCE as `columns` and each record as
# a positional array in `data` reclaims them (measured ~18% off multi-row
# bodies). This is the DEFAULT for >= _COLUMNAR_MIN_ROWS rows — the `format:
# "columnar"` marker + the `columns` header make the shape self-describing.
# Single/small results stay as dicts (columnar only pays on many rows, and the
# per-row dict reads more naturally for a one-off record).
_COLUMNAR_MIN_ROWS = 3


def to_columnar(
    rows: List[Dict[str, Any]], preferred_order: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Re-encode a list of (possibly ragged) record dicts as {columns, data}.

    Columns are ordered by ``preferred_order`` (the queried field list) for the
    fields that actually appear, then any remaining keys in first-seen order —
    so the shape is deterministic and mirrors what the caller asked for. A field
    absent from a record (``strip_empty_fields`` dropped it) becomes ``None`` in
    that row's array, which the caller reads as "empty for this record" exactly
    like a missing dict key.
    """
    seen: "OrderedDict[str, None]" = OrderedDict()
    for name in preferred_order or []:
        key = name.strip()
        if key:
            seen.setdefault(key, None)
    for row in rows:
        for key in row:
            seen.setdefault(key, None)
    # Keep only columns present in at least one row (preferred_order may name
    # fields the table didn't return), preserving the established order.
    present = {k for row in rows for k in row}
    columns = [c for c in seen if c in present]
    data = [[row.get(c) for c in columns] for row in rows]
    return {"columns": columns, "data": data}


def rows_of(response: Any) -> List[Dict[str, Any]]:
    """The rows of an ``sn_query`` response as dicts, whichever shape it used.

    ``sn_query`` re-encodes results as ``{columns, data}`` at and above
    ``_COLUMNAR_MIN_ROWS``, and leaves them a list of dicts below it. Every
    consumer that iterated ``resp["results"]`` directly therefore worked on one
    and two rows and, from three, iterated the DICT — yielding its two keys as
    strings and dying on ``row.get(...)``. Two guards on the push path went down
    that way for eleven days: the shape flips on row COUNT, which no fixture
    varies, so the tests that fed a two-row list could never reach it.

    Decoding the wire shape is the caller's business exactly once, and this is
    the once. A padded-short row reads as "empty for this record", matching how
    a missing dict key already read.
    """
    if not isinstance(response, dict):
        return []
    res = response.get("results")
    if isinstance(res, list):
        return [row for row in res if isinstance(row, dict)]
    if isinstance(res, dict):
        columns = [str(c) for c in (res.get("columns") or [])]
        # strict=False on purpose: a short row is padded above and a row longer
        # than the header is truncated. Decoding is a rescue path, and raising
        # here would put a malformed payload back on the crashing branch.
        return [
            dict(zip(columns, list(row) + [None] * (len(columns) - len(row)), strict=False))
            for row in (res.get("data") or [])
            if isinstance(row, (list, tuple))
        ]
    return []


def truncate_results(
    results: List[Dict[str, Any]],
    max_len: int = MAX_FIELD_CHARS,
    max_total: int = MAX_TOTAL_RESPONSE_SIZE,
) -> tuple[List[Dict[str, Any]], Optional[str]]:
    """Truncates long string values in results to prevent context overflow.

    Returns (safe_results, truncation_notice). The notice is None when no
    total-budget trimming occurred.
    """
    total_chars = 0
    truncation_notice = None
    safe: List[Dict[str, Any]] = []

    for row in results:
        row_chars = 0
        for key, value in row.items():
            if isinstance(value, str):
                orig_len = len(value)
                if orig_len > max_len:
                    suffix = f"... (truncated, original length: {orig_len})"
                    row[key] = value[:max_len] + suffix
                    row_chars += max_len + len(suffix)
                else:
                    row_chars += orig_len
            else:
                row_chars += len(str(value))

        if total_chars + row_chars > max_total and safe:
            truncation_notice = (
                f"Response truncated at {len(safe)}/{len(results)} records "
                f"to stay within {max_total:,} character budget. "
                "Use offset/limit pagination to fetch remaining records."
            )
            break
        total_chars += row_chars
        safe.append(row)

    return safe, truncation_notice


def _clipped_field_fingerprints(
    rows: List[Dict[str, Any]], max_len: int = MAX_FIELD_CHARS
) -> List[Dict[str, Any]]:
    """Length and full-value hash of every string ``truncate_results`` will cut."""
    out: List[Dict[str, Any]] = []
    for index, row in enumerate(rows):
        for key, value in row.items():
            if isinstance(value, str) and len(value) > max_len:
                out.append(
                    {
                        "record": row.get("sys_id") or index,
                        "field": key,
                        "returned_chars": max_len,
                        "full_length": len(value),
                        "full_sha256": field_sha(value),
                    }
                )
    return out


def apply_payload_safety(
    table: str, limit: int, fields: Optional[str]
) -> tuple[int, Optional[str], Optional[str]]:
    """
    Enforces payload safety by restricting limit and default fields.
    Returns: (safe_limit, safe_fields, safety_notice_message)

    Defaults to UNIVERSAL_SAFE_FIELDS for ANY table when caller omits fields —
    a whitelist guards only known-bad tables, but custom app tables (x_*, u_*)
    can also explode payloads. Callers needing more pass fields= explicitly.
    """
    safe_limit = min(limit, 100)

    if not fields:
        return (
            safe_limit,
            UNIVERSAL_SAFE_FIELDS,
            "Fields defaulted to safe set. Pass fields= to opt-in to more.",
        )

    requested_fields = _normalize_fields(fields)
    has_heavy_fields = any(hf in requested_fields for hf in HEAVY_FIELDS)
    if has_heavy_fields and safe_limit > 5:
        return (
            5,
            fields,
            "Limit clamped to 5 because heavy fields were requested. Fetch remaining items individually.",
        )

    return safe_limit, fields, None


# ---------------------------------------------------------------------------
# Shared paginated query helpers (used by portal_tools, detection_tools, etc.)
# ---------------------------------------------------------------------------

_MAX_PARALLEL_PAGES = 4  # Concurrent page fetches (keep conservative for SN rate limits)
_page_executor: Optional[ThreadPoolExecutor] = None
_page_executor_lock = threading.Lock()


def _get_page_executor() -> ThreadPoolExecutor:
    """Lazily create the page executor to avoid idle thread overhead at import.

    Double-checked locking keeps two concurrent first-callers from each
    building an executor and leaking one (with its idle worker threads).
    """
    global _page_executor
    if _page_executor is None:
        with _page_executor_lock:
            if _page_executor is None:
                _page_executor = ThreadPoolExecutor(
                    max_workers=_MAX_PARALLEL_PAGES, thread_name_prefix="sn-page"
                )
    return _page_executor


# ---------------------------------------------------------------------------
# Retry configuration for transient API errors.
# ---------------------------------------------------------------------------
# Retried: network errors, timeouts, HTTP 429 (rate-limit), HTTP 5xx.
# Not retried: 4xx client errors (except 429) — these are permanent.
_RETRY_MAX_ATTEMPTS = 3  # retries after the first attempt (4 total)
_RETRY_BASE_DELAY_S = 1.0  # first retry waits ~1 s
_RETRY_MAX_DELAY_S = 16.0  # cap for exponential back-off


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status is not None and (status == 429 or status >= 500)
    return False


def _retry_delay(attempt: int) -> float:
    """Exponential back-off: 1 s, 2 s, 4 s, … capped at _RETRY_MAX_DELAY_S."""
    return min(_RETRY_BASE_DELAY_S * (2**attempt), _RETRY_MAX_DELAY_S)


# AuthManager signals auth failures as ValueError with these stable marker
# strings (pinned by its invariant tests). They must NEVER be silenced into an
# empty result set — "0 rows" and "not logged in" are different answers, and
# conflating them sends the LLM (and the user) hunting for records that were
# simply invisible (issue: flow list returned success/0 during a login storm).
_AUTH_ERROR_MARKERS = (
    "NOT authenticated",
    "LOGIN_CANCELLED_BY_USER",
    "LOGIN_COOLDOWN",
)


def _is_auth_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(marker in msg for marker in _AUTH_ERROR_MARKERS)


# ---------------------------------------------------------------------------
# Lightweight TTL cache for repeated identical queries within a session.
# Entries expire after _CACHE_TTL_SECONDS to prevent stale reads.
# ---------------------------------------------------------------------------

_CACHE_TTL_SECONDS = 30
_METADATA_CACHE_TTL_SECONDS = 600  # Schemas/scope/choice are stable per session
_CACHE_MAX_ENTRIES = 256

# Tables whose contents change rarely — schema/scope/choice/app metadata.
# Treated with a longer TTL since these are queried repeatedly during
# exploration but almost never mutate within a session.
METADATA_TABLES = frozenset(
    {
        "sys_dictionary",
        "sys_db_object",
        "sys_app",
        "sys_scope",
        "sys_choice",
        "sys_glide_list",
        "sys_documentation",
    }
)


def _ttl_for_table(table: str) -> float:
    return _METADATA_CACHE_TTL_SECONDS if table in METADATA_TABLES else _CACHE_TTL_SECONDS


# Cache key is a tuple — cheaper to hash than an equivalent f-string.
_CacheKey = (
    tuple  # (instance_url, table, query, fields, limit, offset, display_value, no_count, orderby)
)
# Entry: (timestamp, ttl_seconds, value) — per-entry TTL lets metadata stick
# around longer than transactional reads in the same cache.
_query_cache: "OrderedDict[_CacheKey, tuple[float, float, Any]]" = OrderedDict()
_cache_lock = threading.Lock()


def _cache_key(
    instance_url: str,
    table: str,
    query: str,
    fields: str,
    limit: int,
    offset: int,
    *,
    display_value: "bool | str",
    no_count: bool,
    orderby: Optional[str],
) -> _CacheKey:
    return (instance_url, table, query, fields, limit, offset, display_value, no_count, orderby)


def _cache_get(key: _CacheKey) -> Optional[Any]:
    with _cache_lock:
        entry = _query_cache.get(key)
        if entry is None:
            return None
        ts, ttl, value = entry
        if time.monotonic() - ts > ttl:
            del _query_cache[key]
            return None
        # Move to end so most-recently-used items stay at the tail
        _query_cache.move_to_end(key)
        return value


def _cache_put(key: _CacheKey, value: Any, *, ttl: float = _CACHE_TTL_SECONDS) -> None:
    with _cache_lock:
        if key in _query_cache:
            _query_cache[key] = (time.monotonic(), ttl, value)
            _query_cache.move_to_end(key)
            return
        if len(_query_cache) >= _CACHE_MAX_ENTRIES:
            _query_cache.popitem(last=False)
        _query_cache[key] = (time.monotonic(), ttl, value)


def invalidate_query_cache(*, table: Optional[str] = None) -> int:
    """Invalidate cached query pages.

    When ``table`` is provided, only entries for that table are removed —
    **across every instance**, because the key's instance is not compared. That
    is over-invalidation, which costs a re-fetch and can never serve a stale row,
    so it is the safe direction; it is written down because "only entries for
    that table" reads narrower than what happens.

    Otherwise the full in-memory query cache is cleared.
    Returns the number of removed entries.
    """
    with _cache_lock:
        if table is None:
            removed = len(_query_cache)
            _query_cache.clear()
            return removed

        # ``key[0] == table`` used to ride along here and could not ever be true:
        # _cache_key puts the instance URL at [0] and the table at [1]. A ghost
        # of some earlier key shape, and the kind of thing that later hides a
        # real cache/instance-separation bug by looking like it already handles
        # one.
        keys_to_delete = [
            key
            for key in _query_cache
            if isinstance(key, tuple) and len(key) > 1 and key[1] == table
        ]
        for key in keys_to_delete:
            del _query_cache[key]
        return len(keys_to_delete)


# ---------------------------------------------------------------------------
# General-purpose keyed TTL cache for EXPENSIVE read-tool results (e.g. a flow
# get_detail full-tree dump). Kept separate from _query_cache so read-tool
# entries never evict hot query pages and the two invalidate independently.
# Keys are namespaced — (namespace, *caller_key) — so a write can clear one
# tool's entries by namespace without touching another's. Only ever populate
# with SUCCESSFUL reads; a cached error would outlive the transient that caused
# it. Callers MUST invalidate the namespace whenever a write could change what
# the read returns — TTL alone bounds external drift, not the caller's OWN edit.
# ---------------------------------------------------------------------------

_READ_CACHE_MAX_ENTRIES = 128
_READ_CACHE_TTL_SECONDS = 60.0
_read_cache: "OrderedDict[tuple, tuple[float, float, Any]]" = OrderedDict()
_read_cache_lock = threading.Lock()


def read_cache_get(namespace: str, key: tuple) -> Optional[Any]:
    """Return the cached value for (namespace, *key), or None if absent/expired."""
    full = (namespace, *key)
    with _read_cache_lock:
        entry = _read_cache.get(full)
        if entry is None:
            return None
        ts, ttl, value = entry
        if time.monotonic() - ts > ttl:
            del _read_cache[full]
            return None
        _read_cache.move_to_end(full)
        return value


def read_cache_put(
    namespace: str, key: tuple, value: Any, *, ttl: float = _READ_CACHE_TTL_SECONDS
) -> None:
    full = (namespace, *key)
    with _read_cache_lock:
        if full in _read_cache:
            _read_cache[full] = (time.monotonic(), ttl, value)
            _read_cache.move_to_end(full)
            return
        if len(_read_cache) >= _READ_CACHE_MAX_ENTRIES:
            _read_cache.popitem(last=False)
        _read_cache[full] = (time.monotonic(), ttl, value)


def invalidate_read_cache(namespace: Optional[str] = None) -> int:
    """Drop cached read-tool results. One namespace, or all when None.

    Returns the number of removed entries.
    """
    with _read_cache_lock:
        if namespace is None:
            removed = len(_read_cache)
            _read_cache.clear()
            return removed
        keys = [k for k in _read_cache if k and k[0] == namespace]
        for k in keys:
            del _read_cache[k]
        return len(keys)


# Enough of a query to identify its SHAPE — which field, which operator, how
# many ids — without pasting a kilobyte of sys_ids into every log line.
# sys_ids per `IN` clause, for every chunked read in the package.
#
# Measured against a live instance, same session, two unrelated tables:
# 30 and 40 ids were answered, 50 / 60 / 100 came back HTTP 400 with no
# ServiceNow error body. Whether the limit is request-line length or element
# count was NOT determined (a ~1.7 KB OR-chain was accepted the same day), so
# the number is the measured pass with margin, not a derived one.
#
# It lives here because it used to be restated per call site — 30 in one
# module, 50 in two, a bare 100 in five — and the ones above the limit failed
# only on instances with enough rows to fill a chunk.
SYS_ID_IN_CHUNK = 30

# A bare `^OR` joins conditions; `^ORDERBY…` is an ordering clause that merely
# starts with the same two letters.
_OR_JOIN = re.compile(r"\^OR(?!DERBY)")
_IN_CLAUSE = re.compile(r"^([a-z0-9_.]+)IN(.*)$")


def split_oversized_in(query: str, chunk: int = SYS_ID_IN_CHUNK) -> Optional[List[str]]:
    """The query rewritten as several, each with an `IN` list the server accepts.

    A per-call-site chunk size kept being forgotten: seven days of real sessions
    carried a provider read of ~190 ids that 400'd, was silenced into an empty
    page, and wrote `total=0` to the provider map on three instances — and the
    LLM sent the same shape through sn_query, where it came back as a bare
    "Bad Request". Splitting here makes the limit a property of the query layer
    instead of something every caller has to remember.

    Only the one shape whose split is exact is handled: AND-joined clauses with a
    single oversized `<field>IN<values>`. The union of the parts is then the
    original result. `^OR` / `^NQ` change what a split would mean, and an escaped
    `^^` makes clause boundaries ambiguous — those return None and run as sent.
    """
    if not query or _OR_JOIN.search(query) or "^NQ" in query or "^^" in query:
        return None
    clauses = query.split("^")
    target: Optional[int] = None
    values: List[str] = []
    for index, clause in enumerate(clauses):
        match = _IN_CLAUSE.match(clause)
        if not match or match.group(2).startswith("javascript:"):
            continue
        items = [v for v in match.group(2).split(",") if v]
        if len(items) <= chunk:
            continue
        if target is not None:
            return None  # two oversized lists: a split of one still overflows
        target, values = index, items
    if target is None:
        return None
    field = _IN_CLAUSE.match(clauses[target]).group(1)  # type: ignore[union-attr]
    queries = []
    for start in range(0, len(values), chunk):
        parts = list(clauses)
        parts[target] = f"{field}IN{','.join(values[start:start + chunk])}"
        queries.append("^".join(parts))
    return queries


def _order_field(query: str, orderby: Optional[str]) -> Optional[Tuple[str, bool]]:
    """(field, descending) the caller asked the rows to be sorted by, if any."""
    if orderby:
        return (orderby[1:], True) if orderby.startswith("-") else (orderby, False)
    for clause in reversed(query.split("^")):
        if clause.startswith("ORDERBYDESC"):
            return clause[len("ORDERBYDESC") :], True
        if clause.startswith("ORDERBY"):
            return clause[len("ORDERBY") :], False
    return None


def _merge_split_rows(
    parts: List[List[Dict[str, Any]]], order: Optional[Tuple[str, bool]]
) -> List[Dict[str, Any]]:
    """Concatenate per-chunk rows, drop repeats, and restore the requested order.

    Each chunk is ordered by the server on its own, so a merged read is only in
    the asked order after a re-sort over all of them.
    """
    seen: set = set()
    merged: List[Dict[str, Any]] = []
    for rows in parts:
        for row in rows:
            key = row.get("sys_id")
            key = key.get("value") if isinstance(key, dict) else key
            if key:
                if key in seen:
                    continue
                seen.add(key)
            merged.append(row)
    if order:
        field, descending = order

        def _raw(row: Dict[str, Any]) -> str:
            value = row.get(field)
            if isinstance(value, dict):
                value = value.get("value")
            return "" if value is None else str(value)

        raws = [_raw(row) for row in merged]
        keys: List[Any]
        try:
            keys = [float(v) for v in raws]
        except ValueError:
            keys = list(raws)
        pairs = sorted(zip(keys, range(len(merged)), strict=True), reverse=descending)
        merged = [merged[i] for _, i in pairs]
    return merged


_LOG_QUERY_CHARS = 300


def _truncate_for_log(value: str) -> str:
    if len(value) <= _LOG_QUERY_CHARS:
        return value or "(none)"
    return f"{value[:_LOG_QUERY_CHARS]}…(+{len(value) - _LOG_QUERY_CHARS} chars)"


def sn_query_page(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    table: str,
    query: str,
    fields: str,
    limit: int,
    offset: int,
    display_value: "bool | str" = False,
    no_count: bool = False,
    orderby: Optional[str] = None,
    fail_silently: bool = True,
) -> tuple[List[Dict[str, Any]], Optional[int]]:
    """Fetch a single page from ServiceNow Table API.

    Returns ``(rows, total_count)``.  ``total_count`` is the server-reported
    X-Total-Count header (None when unavailable).  This bypasses
    ``apply_payload_safety`` — callers are responsible for limit clamping.

    Args:
        display_value: When False (default for internal use), skips expensive
            server-side reference joins.  Set True only when callers need
            human-readable display values.  Pass ``"all"`` to get both raw
            and display values (each reference field becomes a dict with
            ``value`` and ``display_value`` keys).
        no_count: When True, sends ``sysparm_no_count=true`` to skip
            server-side total count computation for faster responses.

    Results are cached for ``_CACHE_TTL_SECONDS`` to avoid duplicate round-trips
    for identical queries within the same session.
    """
    ck = _cache_key(
        config.instance_url,
        table,
        query,
        fields,
        limit,
        offset,
        display_value=display_value,
        no_count=no_count,
        orderby=orderby,
    )
    cached = _cache_get(ck)
    if cached is not None:
        return cached  # type: ignore[return-value]

    sub_queries = split_oversized_in(query)
    if sub_queries:
        # Every chunk is read from row 0 to offset+limit, so the slice taken
        # after the merge is the same window the single query would have been.
        parts: List[List[Dict[str, Any]]] = []
        split_total: Optional[int] = 0
        for sub_query in sub_queries:
            rows, sub_total = sn_query_page(
                config,
                auth_manager,
                table=table,
                query=sub_query,
                fields=fields,
                limit=offset + limit,
                offset=0,
                display_value=display_value,
                no_count=no_count,
                orderby=orderby,
                fail_silently=fail_silently,
            )
            parts.append(rows)
            # One unknown (or silenced) chunk makes the sum a guess — report none.
            split_total = (
                None if split_total is None or sub_total is None else split_total + sub_total
            )
        merged = _merge_split_rows(parts, _order_field(query, orderby))
        # Not cached as a whole: each chunk already is, and a chunk that was
        # silenced into [] must stay retryable rather than ride a merged entry.
        return merged[offset : offset + limit], split_total

    url = f"{config.instance_url}/api/now/table/{table}"
    params: Dict[str, Any] = {
        "sysparm_limit": limit,
        "sysparm_offset": offset,
        "sysparm_display_value": (
            "all" if display_value == "all" else ("true" if display_value else "false")
        ),
        "sysparm_exclude_reference_link": "true",
    }
    if no_count:
        params["sysparm_no_count"] = "true"
    else:
        params["sysparm_suppress_pagination_header"] = "false"
    if query:
        params["sysparm_query"] = query
    if fields:
        params["sysparm_fields"] = fields
    if orderby:
        # Ordering lives in the ENCODED QUERY. The Table API has no
        # `sysparm_orderby` / `sysparm_orderby_desc` parameter, and an unknown
        # parameter is accepted and ignored rather than rejected — so every
        # "newest first" read in this repo was in fact arbitrary order, silently,
        # for as long as the parameter has been there.
        #
        # Measured on a live instance: `-sys_created_on` over `syslog` returned
        # rows a month older than the newest, while `ORDERBYDESCsys_created_on`
        # in `sysparm_query` returned the current ones. The failure direction is
        # the dangerous one — the rows come back and look like an answer, so a
        # capped read that calls itself "newest-first" bounds nothing, and a
        # layout read ordered by `order` renders in whatever sequence it got.
        descending = orderby.startswith("-")
        clause = f"ORDERBY{'DESC' if descending else ''}{orderby[1:] if descending else orderby}"
        existing = str(params.get("sysparm_query") or "")
        params["sysparm_query"] = f"{existing.rstrip('^')}^{clause}" if existing else clause
    try:
        response = auth_manager.make_request(
            "GET",
            url,
            params=params,
            timeout=config.request_timeout,
        )
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as http_err:
            # Enrich with ServiceNow's error body (raise_for_status drops it),
            # keeping an HTTPError with .response set so _is_retryable still
            # classifies it.
            detail = _extract_sn_error(response)
            if detail and detail not in str(http_err):
                raise requests.exceptions.HTTPError(
                    f"{http_err} — {detail}", response=response
                ) from http_err
            raise
        total = response.headers.get("X-Total-Count")
        data = json_fast.loads(response.content) if response.content else response.json()
        rows = data.get("result", [])
        result = (rows, int(total) if total else None)
        _cache_put(ck, result, ttl=_ttl_for_table(table))
        return result
    except Exception as exc:
        if not fail_silently or _is_auth_error(exc):
            raise
        # Logged, never silent. An empty page is indistinguishable from
        # end-of-data to every caller above this, so a swallowed read that left
        # no trace anywhere was unreconstructable after the fact: the only
        # evidence a page had been dropped was rows that were never there.
        #
        # The QUERY is logged too, and that was the missing half. Seven days of
        # real sessions carried 70 silenced HTTP 400s on two portal m2m tables,
        # and not one of them could be diagnosed afterwards: the request line
        # records the URL without `sysparm_query`/`sysparm_fields`, and a 400
        # with no parseable ServiceNow error body leaves the exception saying
        # only "Bad Request". What was actually sent is the one thing that would
        # have answered it, and it was the one thing nobody wrote down. Once it
        # was, the answer took one read: every silenced 400 carried an IN list
        # of 100 sys_ids (see SYS_ID_IN_CHUNK). Truncated because an IN list of
        # ids is routinely kilobytes and the shape is what identifies it.
        logger.warning(
            "sn_query_page silenced a failure (table=%s offset=%s limit=%s "
            "query=%s fields=%s): %s — returning an EMPTY page, which callers "
            "cannot tell from end-of-data",
            table,
            offset,
            limit,
            _truncate_for_log(str(params.get("sysparm_query") or "")),
            _truncate_for_log(str(params.get("sysparm_fields") or "")),
            exc,
        )
        return [], None


def sn_query_all(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    table: str,
    query: str,
    fields: str,
    page_size: int = 50,
    max_records: int = 100,
    parallel: bool = True,
    display_value: "bool | str" = False,
    fail_silently: bool = True,
) -> List[Dict[str, Any]]:
    """Paginated fetch with optional parallel page retrieval.

    Strategy:
    1. Fetch the first page sequentially to get ``X-Total-Count``.
    2. If more pages are needed *and* ``parallel=True``, fetch remaining
       pages concurrently via ``ThreadPoolExecutor`` (up to ``_MAX_PARALLEL_PAGES``
       workers to stay within ServiceNow rate limits).
    3. Fall back to sequential if total count is unknown.

    Args:
        display_value: Passed through to ``sn_query_page``.  Default False
            for internal bulk fetches (faster); set True when callers need
            human-readable reference display values.
        fail_silently: When False, HTTP/network errors raise instead of
            returning an empty list.  Pass False for bulk download operations
            so callers can surface the error rather than reporting 0 records.
    """
    size = max(10, min(page_size, 100))
    cap = max(1, max_records)
    sub_queries = split_oversized_in(query)
    if sub_queries:
        parts: List[List[Dict[str, Any]]] = []
        fetched = 0
        for sub_query in sub_queries:
            if fetched >= cap:
                break
            part = sn_query_all(
                config,
                auth_manager,
                table=table,
                query=sub_query,
                fields=fields,
                page_size=page_size,
                max_records=cap - fetched,
                parallel=parallel,
                display_value=display_value,
                fail_silently=fail_silently,
            )
            parts.append(part)
            fetched += len(part)
        return _merge_split_rows(parts, _order_field(query, None))[:cap]
    # --- First page (sequential, needs total count) ---
    first_fetch = min(size, cap)
    first_rows, total_count = sn_query_page(
        config,
        auth_manager,
        table=table,
        query=query,
        fields=fields,
        limit=first_fetch,
        offset=0,
        display_value=display_value,
        fail_silently=fail_silently,
    )
    rows: List[Dict[str, Any]] = list(first_rows)
    if total_count is None:
        return _query_rest_unknown_total(
            config,
            auth_manager,
            rows,
            table=table,
            query=query,
            fields=fields,
            size=size,
            cap=cap,
            first_fetch=first_fetch,
            display_value=display_value,
            fail_silently=fail_silently,
        )

    # Pages are walked by OFFSET up to the server's total, never ended by a
    # short or empty page. Row ACLs are applied per page AFTER the limit, so a
    # page can come back short — or empty — with more readable rows behind it.
    # Stopping there read 19 of 618 records and reported the download complete.
    end = min(total_count, cap)
    # Whatever is left fits one request: ask for it in one (<=100 rows).
    if 0 < end - first_fetch <= 100:
        size = end - first_fetch
    offsets = list(range(first_fetch, end, size))
    if not offsets:
        return rows[:cap]

    def _fetch_page(page_offset: int) -> List[Dict[str, Any]]:
        page_rows, _ = sn_query_page(
            config,
            auth_manager,
            table=table,
            query=query,
            fields=fields,
            limit=min(size, end - page_offset),
            offset=page_offset,
            no_count=True,
            display_value=display_value,
            fail_silently=fail_silently,
        )
        return page_rows

    page_results: Dict[int, List[Dict[str, Any]]] = {}
    if parallel and len(offsets) > 1:
        # When fail_silently=False, sn_query_page raises on error; capture those
        # so they are re-raised after the loop instead of being swallowed into
        # an empty page.
        page_errors: Dict[int, BaseException] = {}
        executor = _get_page_executor()
        fetch_page = carry_call_scope(_fetch_page)
        future_map = {executor.submit(fetch_page, off): off for off in offsets}
        for future in as_completed(future_map):
            page_offset = future_map[future]
            try:
                page_results[page_offset] = future.result()
            except Exception as exc:  # only reachable when fail_silently=False
                page_errors[page_offset] = exc
        if page_errors:
            raise page_errors[min(page_errors)]
    else:
        for off in offsets:
            page_results[off] = _fetch_page(off)

    for off in offsets:
        chunk = page_results.get(off) or []
        if not chunk and fail_silently:
            # Under fail_silently an empty page may be a swallowed error rather
            # than a page of hidden rows: ask once more, then move ON — the
            # pages after it are still there.
            chunk = _fetch_page(off)
            if not chunk:
                logger.warning(
                    "sn_query_all: page at offset %s empty after retry (table=%s); "
                    "continuing with the next page",
                    off,
                    table,
                )
        rows.extend(chunk)
        if len(rows) >= cap:
            break
    return rows[:cap]


def _query_rest_unknown_total(
    config: ServerConfig,
    auth_manager: AuthManager,
    rows: List[Dict[str, Any]],
    *,
    table: str,
    query: str,
    fields: str,
    size: int,
    cap: int,
    first_fetch: int,
    display_value: "bool | str",
    fail_silently: bool,
) -> List[Dict[str, Any]]:
    """Sequential paging when the server sent no X-Total-Count.

    With no total, only an EMPTY page can end the walk: a short one may just
    have had rows hidden by ACLs. One extra request beats a silent miss.
    """
    offset = first_fetch
    while len(rows) < cap:
        fetch = min(size, cap - offset) if offset < cap else 0
        if fetch <= 0:
            break
        chunk, _ = sn_query_page(
            config,
            auth_manager,
            table=table,
            query=query,
            fields=fields,
            limit=fetch,
            offset=offset,
            no_count=True,
            display_value=display_value,
            fail_silently=fail_silently,
        )
        if not chunk:
            break
        rows.extend(chunk)
        offset += fetch
    return rows[:cap]


def resolve_scope_namespace(
    config: ServerConfig,
    auth_manager: AuthManager,
    scope: str,
) -> "tuple[str, Optional[Dict[str, Any]]]":
    """Resolve a user-supplied scope token to its canonical namespace.

    The token may be the namespace itself (``x_app``), the application display
    name (``"BPM"``), or a ``sys_scope`` sys_id. Returns
    ``(namespace, sys_scope_record)``. When nothing matches (or sys_scope read
    is denied), returns ``(token, None)`` so callers fall back to the raw input
    and proceed — this is a best-effort canonicalizer, never a hard gate.

    Why: download tools name the local folder and build ``sys_scope.scope=``
    queries from this value. If the LLM passes the display name, the old code
    created a label-named sibling folder (``BPM/``) and queried a non-existent
    scope. Canonicalizing here makes the folder and query deterministic.
    """
    token = (scope or "").strip()
    if not token:
        return token, None
    # Scope namespaces / names never contain encoded-query operators; strip any
    # to avoid breaking the OR query.
    safe = token.replace("^", "").replace("=", "")
    rows = sn_query_all(
        config,
        auth_manager,
        table="sys_scope",
        query=f"scope={safe}^ORname={safe}^ORsys_id={safe}",
        fields="sys_id,scope,name",
        page_size=20,
        max_records=20,
        display_value=False,
        fail_silently=True,
    )
    if not rows:
        return token, None

    def _norm(value: Any) -> str:
        return str(value or "").strip().lower()

    target = _norm(token)
    # Prefer an exact namespace match, then exact display name, then sys_id.
    by_scope = [r for r in rows if _norm(r.get("scope")) == target]
    by_name = [r for r in rows if _norm(r.get("name")) == target]
    by_sys_id = [r for r in rows if _norm(r.get("sys_id")) == target]
    best = (by_scope or by_name or by_sys_id or rows)[0]
    namespace = str(best.get("scope") or token).strip() or token
    return namespace, best


def apply_scope_namespace(config, auth_manager, params):
    """Rebind ``params.scope`` to its canonical namespace.

    Returns ``(new_params, scope_resolution)``. ``scope_resolution`` is a short
    human-readable string when the input was a display name/sys_id (or could not
    be found), else ``None``. Immutable: a model copy is returned, the original
    params are never mutated. Lets download tools accept the app display name yet
    always write to / query the namespace folder, deterministically.
    """
    namespace, record = resolve_scope_namespace(config, auth_manager, params.scope)
    scope_resolution: Optional[str] = None
    if namespace and namespace != params.scope:
        label = (record or {}).get("name") or ""
        suffix = f" ({label})" if label else ""
        scope_resolution = f"Resolved scope '{params.scope}' to namespace '{namespace}'{suffix}."
    elif record is None and params.scope:
        scope_resolution = (
            f"Scope '{params.scope}' was not found in sys_scope; using it as-is. "
            f"Pass the scope namespace (e.g. x_app) if the download lands in the wrong folder."
        )
    new_params = params.model_copy(update={"scope": namespace or params.scope})
    return new_params, scope_resolution


def sn_query_all_with_retry(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    table: str,
    query: str,
    fields: str,
    page_size: int = 50,
    max_records: int = 100,
    display_value: "bool | str" = False,
    max_attempts: int = _RETRY_MAX_ATTEMPTS + 1,
    parallel: bool = True,
    query_all_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """sn_query_all with explicit retry for bulk download operations.

    Unlike sn_query_page's fail_silently, this function retries visibly at
    the call-site level so callers see retry logs and control the attempt count.
    Raises the last exception when all attempts are exhausted.

    ``parallel`` passes through to sn_query_all — bulk downloaders that already
    fan out per-type MUST keep inner paging serial (deliberate backend-load
    restraint; don't stack parallelism).
    ``query_all_fn`` lets a caller inject its own module-local ``sn_query_all``
    reference so test patches on that module keep working; defaults to this
    module's sn_query_all.
    """
    fn = query_all_fn or sn_query_all
    last_exc: Exception = RuntimeError("no attempts made")
    for attempt in range(max_attempts):
        try:
            return fn(
                config,
                auth_manager,
                table=table,
                query=query,
                fields=fields,
                page_size=page_size,
                max_records=max_records,
                display_value=display_value,
                fail_silently=False,
                parallel=parallel,
            )
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts and _is_retryable(exc):
                delay = _retry_delay(attempt)
                logger.warning(
                    "Transient error on %s (attempt %d/%d), retrying in %.1fs: %s",
                    table,
                    attempt + 1,
                    max_attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)
            else:
                break
    raise last_exc


# ---------------------------------------------------------------------------
# Shared count-only helper (Aggregate API)
# ---------------------------------------------------------------------------


def sn_count(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    query: str = "",
) -> int:
    """Return record count via Aggregate API — single lightweight call, no bodies.

    **Raises on failure. It used to return 0.** A count is the one read whose
    failure mode is indistinguishable from its success mode: a transient 502, a
    field the instance does not have, a table this session cannot read — every
    one of them came back as ``0``, and ``0`` is a perfectly good count. So the
    tool answered ``{"success": true, "count": 0}`` and the model said "there
    are none". That is the failure this repo has now found twelve times: an
    absence scored as evidence of absence.

    Two callers had already written the correct handling and were getting the
    wrong value through it, which is how this was found:

    - ``_preview.py`` wraps this in try/except to record a dependency count as
      ``None`` with a warning. The except was dead, so "nothing depends on this
      record" was printed over an unread count — on the path that decides
      whether a delete is safe.
    - ``workflow_tools`` counts RUNNING contexts before deleting a workflow and
      comments "fail-open when the count can't run". It got 0, which is falsy,
      so the guard passed and the workflow was deleted out from under them.

    There is deliberately no ``fail_silently`` switch. Nobody wants a count that
    might mean "I could not look"; adding the option would only let the bug be
    re-introduced by whoever needed the call not to raise.
    """
    url = f"{config.instance_url}/api/now/stats/{table}"
    params: Dict[str, str] = {"sysparm_count": "true"}
    if query:
        params["sysparm_query"] = query
    resp = auth_manager.make_request("GET", url, params=params, timeout=config.timeout)
    data = resp.json() if hasattr(resp, "json") else {}
    result = data.get("result", {})
    stats = result.get("stats", result)
    return int(stats.get("count", 0))


def count_response(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    query: str = "",
    *,
    what: str = "records",
) -> Dict[str, Any]:
    """``count_only``'s answer, including when the count could not be taken.

    Every ``count_only`` branch in this repo was the same two lines —
    ``count = sn_count(...)`` then ``return {"success": True, "count": count}`` —
    written out eleven times, and all eleven turned a failed read into
    ``count: 0``. Hand-wrapping eleven copies would leave the twelfth to whoever
    adds the next tool. So the correct handling is the short path now.
    """
    try:
        return {"success": True, "count": sn_count(config, auth_manager, table, query)}
    except Exception as exc:  # noqa: BLE001 - reported, never rendered as zero
        logger.error("Failed to count %s: %s", what, exc)
        return {"success": False, "message": f"Failed to count {what}: {exc}"}


def sn_count_by_group(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    query: str,
    group_by: str,
) -> Optional[Dict[str, int]]:
    """Per-group record counts in ONE Aggregate API call (sysparm_group_by).

    Replaces N per-value ``sn_count`` round trips with one. Returns
    ``{group_value: count}`` — the total is ``sum(values())``. ``None`` on any
    failure so callers can fall back to per-value counting."""
    url = f"{config.instance_url}/api/now/stats/{table}"
    params: Dict[str, str] = {"sysparm_count": "true", "sysparm_group_by": group_by}
    if query:
        params["sysparm_query"] = query
    try:
        resp = auth_manager.make_request("GET", url, params=params, timeout=config.timeout)
        rows = (resp.json() if hasattr(resp, "json") else {}).get("result") or []
        counts: Dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            stats = row.get("stats") or {}
            group_fields = row.get("groupby_fields") or []
            value = ""
            for gf in group_fields:
                if isinstance(gf, dict) and gf.get("field") == group_by:
                    value = str(gf.get("value") or "")
                    break
            counts[value] = counts.get(value, 0) + int(stats.get("count", 0))
        return counts
    except Exception:  # noqa: BLE001 — caller falls back to per-value counts
        return None


class HealthCheckParams(BaseModel):
    timeout: int = Field(default=15, description="Request timeout in seconds")
    deep: bool = Field(
        default=False,
        description="Also probe undocumented APIs (flow/session tools) for upgrade breakage.",
    )


class GenericQueryParams(BaseModel):
    # Optional on purpose: a missing table reaches sn_query's guard, which answers
    # with an example rather than a bare schema rejection. "(REQUIRED)" keeps this
    # description through the compactor, which strips `table` elsewhere.
    table: Optional[str] = Field(
        default=None, description="Target table (REQUIRED), e.g. incident or alm_asset."
    )
    query: Optional[str] = Field(
        default=None,
        description="Encoded query, not SQL: active=true^priority=1^ORpriority=2. Names: ref.name=X.",
    )
    fields: Optional[str] = Field(
        default=None,
        description="Comma-separated columns, dot-walk allowed: number,company.name. Avoid 'script'.",
    )
    limit: int = Field(default=20, description="Max records (max 100). Default 20.")
    offset: int = Field(
        default=0, description="Pagination offset. Page with next_offset from the last reply."
    )
    orderby: Optional[str] = Field(
        default=None, description="Order by field, supports -field for desc"
    )
    display_value: bool = Field(
        default=False,
        description="Resolve reference fields to display labels. Slower; opt-in only.",
    )
    include_count: bool = Field(
        default=False,
        description="Server total_count + has_more. Without it total_count is null.",
    )


# A group is ~90 characters, and a group_by on a near-unique column measured
# 951,870 characters. 200 groups fit in a tool result and are more than anyone
# reads; asking for more is one explicit argument away.
DEFAULT_AGGREGATE_GROUPS = 200


class AggregateParams(BaseModel):
    table: str = Field(..., description="Target table name")
    aggregate: str = Field(default="COUNT", description="COUNT, SUM, AVG, MIN, MAX")
    field: Optional[str] = Field(default=None, description="Field for SUM/AVG/MIN/MAX")
    query: Optional[str] = Field(
        default=None, description="Encoded query, not SQL: active=true^priority=1."
    )
    group_by: Optional[str] = Field(default=None, description="Group by field")
    group_limit: int = Field(
        default=DEFAULT_AGGREGATE_GROUPS,
        description="Max groups listed, largest first. The rest are counted, not listed.",
    )
    timeout_s: Optional[int] = Field(
        default=None,
        description="Seconds to wait (max 300). Raise for a COUNT on a very large table.",
    )


_MAX_AGGREGATE_TIMEOUT = 300


def _aggregate_timeout(config: ServerConfig, timeout_s: Optional[int]) -> int:
    if timeout_s is None or timeout_s <= 0:
        return config.timeout
    return min(int(timeout_s), _MAX_AGGREGATE_TIMEOUT)


def _is_timeout(exc: Exception) -> bool:
    text = str(exc).lower()
    return isinstance(exc, requests.exceptions.Timeout) or "timed out" in text or "(28)" in text


class SchemaParams(BaseModel):
    table: str = Field(..., description="Table name for schema lookup")
    limit: int = Field(default=500, description="Maximum schema rows (max 1000)")
    fields: Optional[str] = Field(
        default=None, description="Comma-separated column names to return (omit for all)"
    )


class DiscoverParams(BaseModel):
    keyword: str = Field(..., description="Keyword to search table names and labels")
    limit: int = Field(default=50, description="Max matches (max 200)")


def _generate_query_hint(query: str, error_msg: str) -> Optional[str]:
    """Generate a diagnostic hint for common sn_query failure patterns."""
    hints: List[str] = []
    if "IN" in query and "&" in query:
        hints.append(
            "Query contains '&' inside an IN clause — ServiceNow may split "
            "the parameter. Use sys_idIN instead of nameIN, or encode '&' as '%26'."
        )
    if "nameIN" in query and ("'" in query or '"' in query):
        hints.append(
            "nameIN with quotes may cause parse errors. "
            "Remove surrounding quotes from name values."
        )
    if "LIKE" in query and len(query) > 500:
        hints.append("Very long LIKE query — consider breaking into multiple smaller queries.")
    error_lower = error_msg.lower()
    if "invalid field" in error_lower or "is not a valid field" in error_lower:
        hints.append(
            "ServiceNow rejected a field name — run sn_schema(table=...) to list valid "
            "fields, or drop the fields argument to return all columns."
        )
    if (
        "no such table" in error_lower
        or "invalid table" in error_lower
        or "does not exist" in error_lower
    ):
        hints.append("The table may not exist — verify the name with sn_discover or sn_schema.")
    # A login window that timed out is not a slow query: the error names its own fix.
    if ("timeout" in error_lower or "timed out" in error_lower) and "login" not in error_lower:
        hints.append(
            "Request timed out. Try reducing limit, adding more specific filters, "
            "or querying by sys_id instead of name."
        )
    if "401" in error_lower or "unauthorized" in error_lower:
        hints.append(
            "401 Unauthorized — if a browser login just opened, the session was already refreshed. "
            "A persistent 401 after re-auth means ACL blocks this table (not a session issue). "
            "Try a different table or use a Flow Designer tool instead."
        )
    if "414" in error_lower or "uri too l" in error_lower:
        hints.append(
            "414: the encoded query is too long for a URL. Split a long IN list into "
            "smaller batches, or filter on a parent or date column instead of listing values."
        )
    if "403" in error_lower or "forbidden" in error_lower or "security constraint" in error_lower:
        hints.append(
            # (1) is first because it is the cheapest to rule out and, measured on a
            # live instance, the one this hint used to omit entirely. It said "Two
            # distinct causes — check SCOPE before assuming permissions" and named
            # only scope and ACL. A scoped table queried with a column it does not
            # have answers 403, so the reader was handed a search space the answer
            # was not in: three days went into ACL scripts, admin_overrides, seven
            # sibling tables and a role that turned out to be irrelevant. An
            # enumeration that excludes the answer is worse than no hint.
            "403 / ACL Exception. Three causes, cheapest first: "
            "(1) A FIELD THE TABLE DOES NOT HAVE in the query — on a scoped table this "
            "answers 403 rather than being dropped. Check the query's field names against "
            "sn_schema BEFORE touching roles; sn_query now checks this itself and refuses "
            "up front, so a 403 here means the check could not run or the field is real. "
            "(2) SCOPE CONTEXT (common right after a fresh login / cross-instance write): writing a "
            "record whose sys_scope is a scoped app (x_*) while the session's current application is "
            "a different scope is blocked cross-scope. Set the session app to that scope via "
            "manage_session_context, then retry — no role change needed. "
            "(3) ACCOUNT ACL: the user genuinely lacks write access to the table/scope — grant the "
            "app role, or promote the change via an Update Set (admin import bypasses the per-table ACL)."
        )
    return " | ".join(hints) if hints else None


# When a response body is not JSON it is an error surface — an HTML login bounce,
# a WAF block page, a proxy 5xx — often several KB that lands whole in the LLM
# context every time it happens. Diagnosis needs the first few hundred chars, not
# the page; cap it and record the true length so nothing looks silently complete.
_ERROR_BODY_CAP = 500


def _cap_error_body(text: str) -> Dict[str, Any]:
    """Bounded {"raw": ...} for a non-JSON body, flagged when truncated."""
    text = text or ""
    out: Dict[str, Any] = {"raw": text[:_ERROR_BODY_CAP]}
    if len(text) > _ERROR_BODY_CAP:
        out["raw_truncated_from"] = len(text)
    return out


def _safe_json(response: requests.Response) -> Dict[str, Any]:
    try:
        if response.content:
            return json_fast.loads(response.content)
        return response.json()
    except Exception:
        return _cap_error_body(response.text)


def _extract_sn_error(response: requests.Response) -> Optional[str]:
    """Pull ServiceNow's error message/detail out of an API error body.

    ServiceNow returns ``{"error": {"message": ..., "detail": ...}}`` on 4xx —
    e.g. "Invalid field: category_xyz for table incident". ``raise_for_status``
    discards that, so we extract it to surface in the raised exception instead
    of an opaque "400 Client Error".
    """
    try:
        body = _safe_json(response)
    except Exception:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return None
    message = (err.get("message") or "").strip()
    detail = (err.get("detail") or "").strip()
    if message and detail and detail != message:
        return f"{message}: {detail}"
    return message or detail or None


def _table_exists(config: ServerConfig, auth_manager: AuthManager, table: str) -> Optional[bool]:
    """Whether ``table`` is registered in sys_db_object: True, False, or None.

    None is "could not find out" (network, auth, an error body) and is kept
    apart from False on purpose — a caller told "no such table" on a failed
    lookup goes hunting for a different name for a table that is fine.
    """
    try:
        url = f"{config.instance_url}/api/now/table/sys_db_object"
        resp = auth_manager.make_request(
            "GET",
            url,
            params={"sysparm_query": f"name={table}", "sysparm_fields": "name", "sysparm_limit": 1},
            timeout=config.timeout,
        )
        result = _safe_json(resp).get("result")
        if not isinstance(result, list):
            return None  # an error body carries no "result" list
        return bool(result)
    except Exception:
        return None


def _similar_tables(config: ServerConfig, auth_manager: AuthManager, table: str) -> List[str]:
    """Registered table names close to ``table``. Empty when nothing is close."""
    tokens = sorted({t for t in table.split("_") if len(t) >= 4}, key=len, reverse=True)[:3]
    if not tokens:
        return []
    try:
        resp = auth_manager.make_request(
            "GET",
            f"{config.instance_url}/api/now/table/sys_db_object",
            params={
                "sysparm_query": "^OR".join(f"nameLIKE{t}" for t in tokens),
                "sysparm_fields": "name",
                "sysparm_limit": 500,
            },
            timeout=config.timeout,
        )
        result = _safe_json(resp).get("result")
    except Exception:
        return []
    if not isinstance(result, list):
        return []
    names = sorted({str(r.get("name") or "") for r in result} - {""})
    # A scope prefix the caller left off is the commonest miss (rfq_entry for
    # x_app_rfq_entry), and difflib scores it too low to surface on its own.
    suffixed = [n for n in names if n.endswith(f"_{table}")]
    close = [n for n in near_matches(table, names, limit=5) if n not in suffixed]
    return (suffixed + close)[:5]


def _zero_rows_hint(query: Optional[str]) -> str:
    """Why a read that worked found nothing. Zero rows is not proof of none."""
    if not query:
        return (
            "0 rows with no filter — this table has no rows visible to this account "
            "(empty, or hidden by ACLs)."
        )
    hint = (
        "0 rows, and the table resolved — the name is not the problem. ACLs may hide rows "
        "from this account, so this is not proof of none. A reference field compares "
        "sys_id, so a display value matches nothing: filter as field.name=X."
    )
    if re.search(r"\s(AND|OR|WHERE)\s|&&|\|\||==|\s=\s", query):
        hint += " This query also looks like SQL. Encoded form: a=1^b=2^ORc=3, with no spaces."
    return hint


def _unknown_fields_response(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    query: str,
    *,
    also_check: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    """The refusal for a read naming a column the table does not have, or None.

    `None` covers both "every field exists" and "could not check": only a PROVEN
    absence stops the call. A caller that has to tell those apart (a later 403
    is only an ACL answer if the fields were proven real) uses `_field_check`.
    """
    return _field_check(config, auth_manager, table, query, also_check=also_check)[0]


def _field_check(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    query: str,
    *,
    also_check: Sequence[str] = (),
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """``(refusal or None, proven_clean)``.

    ``proven_clean`` is True only when every named field was checked against
    sys_dictionary and exists. A check that could not run is False — and so is
    a refusal — so the caller never mistakes "unchecked" for "clean".
    """
    probes = [f"{name}ISNOTEMPTY" for name in also_check]
    checked = "^".join(part for part in [query, *probes] if part)
    unknown_fields = unknown_query_fields(config, auth_manager, table, checked)
    if unknown_fields is None:
        return None, False
    if not unknown_fields:
        return None, True
    columns = table_columns(config, auth_manager, table) or set()
    suggestions = {name: near_matches(name, sorted(columns)) for name in unknown_fields}
    refusal: Dict[str, Any] = {
        "success": False,
        "error": "unknown_query_fields",
        "table": table,
        "unknown_fields": unknown_fields,
        "did_you_mean": {k: v for k, v in suggestions.items() if v},
        "query_echo": query,
        "message": _unknown_fields_message(table, unknown_fields),
        "hint": (
            "ServiceNow would not have refused this: it DROPS a condition it cannot "
            "parse, so the read returns the whole table and reads as an answer — or, "
            "on a scoped table, returns 403 that looks like a permissions problem. "
            "Checked against sys_dictionary for this table and everything it extends. "
            "Use sn_schema to list the real columns."
        ),
    }
    # With no near name to offer, the next call was another guess or an sn_schema
    # read (half of 144 refusals in the logs). The names are already in hand here.
    if columns and len(columns) <= _COLUMNS_IN_REFUSAL and not all(suggestions.values()):
        refusal["columns"] = sorted(columns)
        refusal["hint"] = str(refusal["hint"]).replace(
            "Use sn_schema to list the real columns.", "columns lists every real column."
        )
    return refusal, False


# Past this many, the list costs more than the sn_schema call it saves.
_COLUMNS_IN_REFUSAL = 150


# A read that failed is answered with what the TOOL established about it, so the
# model never has to interpret a 403 or a 4xx itself. Measured on a lab instance
# with an under-privileged session: a 403 could not be told apart from "plugin
# not installed", and a reader that guessed scored an unreadable table as an
# empty one. `absent` is only ever printed on a sys_db_object read that came
# back with no row; every other limit is named.
_BECAUSE_EXISTENCE_UNREAD = (
    "sys_db_object could not be read, so whether this table exists is unknown — "
    "not installed, not permitted and a typo all look the same from here"
)
_BECAUSE_FORBIDDEN = (
    "PERMISSION, not a missing feature: the table exists and every queried field "
    "is real, so this session's ACLs refuse the read. A role granted after this "
    "session logged in is not in effect until a fresh login"
)


def _not_installed_response(table: str, feature: Dict[str, Any]) -> Dict[str, Any]:
    """The refusal for a table whose feature was read back as off."""
    label = feature.get("label") or feature.get("domain")
    return {
        "success": False,
        "error": "feature_not_installed",
        "table": table,
        "availability": "not_installed",
        "feature": feature,
        "message": (
            f"'{table}' is not on this instance because {label} is not installed "
            f"({feature.get('evidence')}). Not a typo and not a permission problem."
        ),
        "hint": (
            f"No other table holds {label} data here — do not retry with a similar name. "
            "Report that the feature is not on this instance."
        ),
    }


def _qualify_feature_read(
    config: ServerConfig, auth_manager: AuthManager, table: str, answer: Dict[str, Any]
) -> None:
    """Qualify a SUCCESSFUL read of a table that exists even with its feature off.

    Measured on a lab instance: discovery_* and sa_* tables are there with the
    Discovery and Service Mapping plugins inactive, so "present, 0 rows" was
    printed for a feature that is not installed. Only those domains pay the
    lookup; for every other table this is a dict miss and nothing is added.
    """
    domain = domain_for_table(table)
    if domain is None or not tables_exist_without_feature(domain):
        return
    feature = feature_state(config, auth_manager, domain)
    if feature["state"] == "present":
        return
    answer["feature"] = feature
    if feature["state"] == "absent":
        label = feature.get("label") or domain
        answer["availability"] = "not_installed"
        # Row-level qualifiers describe a table whose rows mean nothing here.
        for key in ("empty", "hidden_rows", "rows_hidden_by_acl", "later_pages"):
            answer.pop(key, None)
        answer["hint"] = (
            f"{label} is NOT installed ({feature.get('evidence')}). This table exists "
            f"without it, so its rows — or their absence — say nothing about {label}."
        )


_BECAUSE_FIELDS_UNCHECKED = (
    "the table exists, but the query's field names could not be checked — on a "
    "scoped table a column it lacks also answers 403, so this is not proven to be ACL"
)


def _read_failure_verdict(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    exc: Exception,
    *,
    fields_clean: bool = True,
) -> Optional[Dict[str, Any]]:
    """What a rejected read means, or None when the failure is not a verdict.

    None for anything that is not a 4xx answer to the read itself (network,
    401, a login bounce) — those take the normal re-auth path. Otherwise one of:

    - the full ``unknown_table`` refusal with ``availability: absent`` — only on
      a PROVEN absence (sys_db_object read back, no row);
    - ``{availability: forbidden}`` — table proven to exist, fields proven real,
      and the read answered 403;
    - ``{availability: undetermined, because}`` — every other case, naming the
      limit that was hit.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None or not 400 <= status < 500 or status == 401 or _is_auth_error(exc):
        return None
    exists = _table_exists(config, auth_manager, table)
    if exists is False:
        # A table that is not there is either a feature that is not installed or
        # a wrong name, and the two need opposite next steps. Measured: em_alert
        # on an instance without Event Management came back with did_you_mean
        # sysevent_alert — a typo answer that sends the caller to unrelated data.
        feature = table_feature(config, auth_manager, table)
        if feature and feature["state"] == "absent":
            return _not_installed_response(table, feature)
        # ServiceNow answers a misspelled table with a 4xx whose body often does
        # not survive to the caller; real sessions then tried three more
        # invented names in a row. Name the absence and the nearest real names.
        refusal: Dict[str, Any] = {
            "success": False,
            "error": "unknown_table",
            "table": table,
            "availability": "absent",
            "did_you_mean": _similar_tables(config, auth_manager, table),
            "message": f"Table '{table}' does not exist on this instance (not in sys_db_object).",
            "hint": "Pick a name from did_you_mean, or search with sn_discover.",
        }
        if feature and feature["state"] == "undetermined":
            label = feature.get("label") or feature.get("domain")
            refusal["feature"] = feature
            refusal["hint"] = (
                f"This name belongs to {label}, whose install state could not be read "
                f"({feature.get('because')}) — the feature may simply not be installed. "
                "Treat did_you_mean as a guess, not a correction."
            )
        return refusal
    if exists is None:
        # The catalog is unreadable, but the feature may not be: a feature read
        # back as off answers the question whatever the table's state.
        feature = table_feature(config, auth_manager, table)
        if feature and feature["state"] == "absent":
            return _not_installed_response(table, feature)
        return {"availability": "undetermined", "because": _BECAUSE_EXISTENCE_UNREAD}
    if status == 403:
        if not fields_clean:
            return {"availability": "undetermined", "because": _BECAUSE_FIELDS_UNCHECKED}
        return {"availability": "forbidden", "because": _BECAUSE_FORBIDDEN}
    return {
        "availability": "undetermined",
        "because": f"the table exists; the read itself was rejected with HTTP {status}",
    }


def _unknown_table_response(
    config: ServerConfig, auth_manager: AuthManager, table: str, exc: Exception
) -> Optional[Dict[str, Any]]:
    """The refusal on a PROVEN absence (``unknown_table`` / ``feature_not_installed``), else None."""
    verdict = _read_failure_verdict(config, auth_manager, table, exc)
    return verdict if verdict and "error" in verdict else None


def _unknown_fields_message(table: str, unknown: Sequence[str]) -> str:
    plain = [name for name in unknown if "." not in name]
    walks = [name for name in unknown if "." in name]
    parts = []
    if plain:
        parts.append(f"{table} has no column named " + ", ".join(repr(n) for n in plain) + ".")
    if walks:
        parts.append(
            "Dot-walk "
            + ", ".join(repr(n) for n in walks)
            + " ends on a table without that column (a reference points at the parent "
            "table, so a child-only field is not reachable that way: query the child "
            "table instead)."
        )
    return " ".join(parts) + " The query was not sent."


def _row_visibility(
    total_count: Optional[int], offset: int, returned: int, limit: int
) -> Dict[str, Any]:
    """Fields saying whether rows were hidden from this session, or ``{}``.

    X-Total-Count counts rows the session's row ACLs then withhold — measured
    on a lab instance (6 counted / 5 returned; 1 counted / 0 returned). The ACL
    is applied PER PAGE: the server takes the page window, then drops what the
    session may not read (sys_security_acl, limit 30, total 1,623: pages of 29
    and 28). So the hidden count is what is missing from THIS window —
    ``min(limit, total - offset) - returned`` — and nothing is claimed about
    pages that were not read. An earlier version reported ``total - returned``
    and called 1,594 rows on later pages "hidden".

    Without a server count nothing can be said, and a 0-row read says so
    instead of letting ``count: 0`` stand as an answer.
    """
    if total_count is None:
        return {"hidden_rows": "not_checked"} if returned == 0 else {}
    offset = max(offset, 0)
    window = min(limit, total_count - offset)
    hidden_here = window - returned
    if hidden_here > 0:
        out: Dict[str, Any] = {"rows_hidden_by_acl": hidden_here}
        if total_count > offset + limit:
            # Further pages exist and were not read; their hiding is unknown.
            out["later_pages"] = "not_checked"
        return out
    if returned == 0 and total_count == 0:
        return {"availability": "present", "empty": True}
    return {}


def _is_login_redirect_response(response: requests.Response) -> bool:
    location = response.headers.get("Location", "")
    response_url = str(response.url)
    return (
        "login.do" in location.lower()
        or "sysparm_type=login" in location.lower()
        or "login.do" in response_url.lower()
    )


def _chromium_health_fields(config: ServerConfig) -> Dict[str, Any]:
    """Surface Chromium install status on browser auth so sn_health users
    discover a missing binary before they hit a real tool call."""
    if not (config.auth and config.auth.type.value == "browser"):
        return {}
    from servicenow_mcp.utils.chromium import chromium_status
    from servicenow_mcp.utils.login_browser import BUNDLED_CHROMIUM, selected_browser

    state, detail = chromium_status()
    if state == "ready":
        browser = selected_browser()
        if browser is not BUNDLED_CHROMIUM:
            return {"chromium": "ready", "browser": browser.label}
        return {"chromium": "ready"}
    if state == "missing":
        return {"chromium": "missing", "chromium_install_hint": detail}
    # Could not find out — never reported as ready.
    return {"chromium": "undetermined", "chromium_detail": detail}


def _auth_identity_fields(config: ServerConfig, auth_manager: AuthManager) -> Dict[str, Any]:
    """Stamp every sn_health response with the instance + browser profile it
    describes. With multiple instances configured (dev + test), an auth verdict
    that doesn't name its instance/profile is easy to attribute to the wrong one.
    Read-only; profile included only when it resolves to a real string."""
    fields: Dict[str, Any] = {"instance_url": config.instance_url}
    suffix = getattr(auth_manager, "_get_instance_user_suffix", None)
    if callable(suffix):
        try:
            value = suffix()
        except Exception:
            value = None
        if isinstance(value, str) and value:
            fields["profile"] = value
    return fields


# Live current-user, cached per instance with a TTL. TTL matters: without it a
# user switch (re-login as a different SSO user on the same instance) would
# serve the old name for the whole process lifetime. Single implementation —
# both sn_health identity and push attribution call this.
_LIVE_USER_CACHE: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_LIVE_USER_TTL_SECONDS = 300.0
_LIVE_USER_CACHE_MAX = 64


def resolve_live_username(config: ServerConfig, auth_manager: AuthManager) -> str:
    """Ask the live session who it is: GET /api/now/ui/user/current_user.

    A valid session always knows its user (it's how the UI greets you), so an
    SSO/browser login with no configured username is still identifiable. Cheap,
    TTL-cached per instance. '' on any failure — the caller hedges, never falsely
    accuses. Best-effort: never raises. Browser-session endpoint; callers gate
    non-browser auth themselves (basic/oauth already know their username).
    """
    base = config.instance_url.rstrip("/")
    now = time.monotonic()
    hit = _LIVE_USER_CACHE.get(base)
    if hit and (now - hit[1]) < _LIVE_USER_TTL_SECONDS:
        _LIVE_USER_CACHE.move_to_end(base)
        return hit[0]
    name = ""
    try:
        response = auth_manager.make_request(
            "GET", f"{base}/api/now/ui/user/current_user", timeout=config.timeout
        )
        payload = response.json() if hasattr(response, "json") else {}
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        if isinstance(result, dict):
            name = str(result.get("user_name") or result.get("name") or "").strip()
    except Exception as exc:  # noqa: BLE001 — identity is best-effort
        logger.debug("current_user lookup failed: %s", exc)
    if name:
        _LIVE_USER_CACHE[base] = (name, now)
        _LIVE_USER_CACHE.move_to_end(base)
        while len(_LIVE_USER_CACHE) > _LIVE_USER_CACHE_MAX:
            _LIVE_USER_CACHE.popitem(last=False)
    return name


def _authenticated_user(
    config: ServerConfig, auth_manager: AuthManager, *, allow_live: bool
) -> Optional[str]:
    """Who this session is actually logged in as.

    - basic / oauth: the configured username IS the identity (no network).
    - browser: the SSO user isn't in config, so ask the live session via the
      browser-only ``/api/now/ui/user/current_user`` — but ONLY when ``allow_live``
      (the health probe already confirmed a good session), so a health check never
      triggers a re-login / browser window on a dead session.
    - api_key: no user identity → None.
    Best-effort: any failure returns None rather than raising.
    """
    auth = config.auth
    auth_type = auth.type.value
    if auth_type == "basic" and auth.basic:
        return auth.basic.username or None
    if auth_type == "oauth" and auth.oauth:
        return auth.oauth.username or None
    if auth_type == "browser" and allow_live:
        return resolve_live_username(config, auth_manager) or None
    return None


@register_tool(
    name="sn_health",
    params=HealthCheckParams,
    description="Check ServiceNow API connectivity, auth status, Chromium install state (browser auth), and MCP server version.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_health(
    config: ServerConfig, auth_manager: AuthManager, params: HealthCheckParams
) -> Dict[str, Any]:
    result = _sn_health_impl(config, auth_manager, params)
    result.update(_chromium_health_fields(config))
    result.update(_auth_identity_fields(config, auth_manager))
    # WHO the session is logged in as. Live browser lookup only when the probe
    # already confirmed a good session — never re-login from a health check.
    session_ok = bool(result.get("ok") or result.get("browser_session_authenticated"))
    user = _authenticated_user(config, auth_manager, allow_live=session_ok)
    if user:
        result["authenticated_user"] = user
    # Declared-owner check: multi-user setups pin WHO each instance profile
    # belongs to via the browser auth username. A reconnect can adopt another
    # user's session — surface the mismatch here, and G10 blocks writes on it.
    declared = ""
    if config.auth.type.value == "browser" and config.auth.browser:
        declared = str(config.auth.browser.username or "").strip()
    if declared:
        result["declared_user"] = declared
        if user and str(user).strip().lower() != declared.lower():
            result["identity_mismatch"] = True
            result.setdefault("warnings", []).append(
                f"Session is logged in as '{user}', but this instance is declared "
                f"for user '{declared}'. Writes are blocked (G10) until you log in "
                f"again as '{declared}'."
            )
    workspace = _workspace_snapshot()
    if workspace:
        result["workspace"] = workspace
    deployments = _deployments_snapshot()
    if deployments:
        result["deployments"] = deployments
    if params.deep:
        if session_ok:
            result["deep_probes"] = _deep_api_probes(config, auth_manager)
        else:
            # Each deep probe is a request of its own: after a failed or
            # walked-away login, every one of them re-entered the login and
            # opened ANOTHER window (one sn_health call, three MFA windows).
            # Not run is said as not run — never as "probes passed".
            result["deep_probes"] = {
                "skipped": (
                    "Not run: the base check did not get an authenticated session. "
                    "Sign in first, then call sn_health(deep=True) again."
                )
            }
    return result


def _deep_api_probes(config: ServerConfig, auth_manager: AuthManager) -> Dict[str, Any]:
    """Upgrade-breakage early warning: exercise the UNDOCUMENTED APIs the flow
    and session tools depend on, exactly the way those tools call them.

    ServiceNow upgrades have silently changed these shapes before (dev-clone
    401 storm, Yokohama processflow wrapper) and the breakage only surfaced in
    live use. This read-only probe surfaces it in a health check instead.
    Browser-auth only (the APIs themselves are session-gated); never raises.
    """
    if config.auth.type.value != "browser":
        return {
            "skipped": (
                "Undocumented-API probes need browser auth; basic/oauth sessions never call "
                "these endpoints, so there is nothing to break."
            )
        }
    probes: Dict[str, Any] = {}

    # concoursepicker (manage_session_context): current-app shape must parse.
    try:
        from servicenow_mcp.tools.session_context_tools import _APP_ENDPOINT, _get_current_raw

        parsed, dbg = _get_current_raw(config, auth_manager, _APP_ENDPOINT)
        status = dbg.get("status")
        probes["concoursepicker"] = {
            "ok": status == 200 and bool(parsed.get("sys_id")),
            "status": status,
        }
        if status == 200 and not parsed.get("sys_id"):
            probes["concoursepicker"]["note"] = (
                "Endpoint answered but the 'current' shape did not parse — a ServiceNow "
                "upgrade may have changed it; manage_session_context is likely broken."
            )
    except Exception as exc:  # noqa: BLE001 — a probe can never fail the health check
        probes["concoursepicker"] = {"ok": False, "error": str(exc)[:200]}

    # processflow (flow read/edit): fetch one real flow through the same path
    # the tools use. No flows in the instance -> nothing to probe.
    try:
        rows, _total = sn_query_page(
            config,
            auth_manager,
            table="sys_hub_flow",
            query="ORDERBYDESCsys_updated_on",
            fields="sys_id",
            limit=1,
            offset=0,
            display_value=False,
            no_count=True,
        )
        if not rows:
            probes["processflow"] = {"ok": True, "note": "no flows to probe"}
        else:
            flow_id = str(rows[0].get("sys_id") or "")
            url = f"{config.instance_url}/api/now/processflow/flow/{flow_id}"
            response = auth_manager.make_request(
                "GET", url, headers={"x-transaction-source": "Interface=Web"}
            )
            body = response.json() if response.status_code == 200 else {}
            outer = body.get("result") if isinstance(body.get("result"), dict) else body
            has_flow_shape = isinstance(outer, dict) and (
                isinstance(outer.get("data"), dict) or "name" in outer or "actions" in outer
            )
            err = isinstance(outer, dict) and bool(outer.get("errorMessage"))
            probes["processflow"] = {
                "ok": response.status_code == 200 and has_flow_shape and not err,
                "status": response.status_code,
            }
            if response.status_code == 200 and (err or not has_flow_shape):
                probes["processflow"]["note"] = (
                    "Endpoint answered but the flow payload shape is unexpected — a "
                    "ServiceNow upgrade may have changed it; flow read/edit tools may break."
                )
    except Exception as exc:  # noqa: BLE001
        probes["processflow"] = {"ok": False, "error": str(exc)[:200]}

    return probes


# Hard work ceiling for the health snapshot: at most this many components are
# content-checked per call. Advisory surface only — the push gates re-verify
# live at upload time, so an early stop can never hide a real conflict there.
_WORKSPACE_SCAN_BUDGET = 500
# Trees discovered past this are reported as not checked, never silently dropped.
_WORKSPACE_TREE_CAP = 30
# Edit paths named per health call; the rest are counted.
_WORKSPACE_EDIT_PATHS = 20


def _workspace_snapshot() -> Dict[str, Any]:
    """Offline glance at the user's REAL download roots so unfinished local
    work surfaces NATURALLY on the session's usual first call (sn_health).

    Roots come from the auto-registry the download tools maintain (covers any
    output_dir), with ./temp as fallback for pre-registry trees. Disk reads
    only (no network), bounded by _WORKSPACE_SCAN_BUDGET, silent when there is
    nothing to say, and never allowed to break the health check itself.
    """
    try:
        # Lazy import: workspace_tools imports from this module.
        from servicenow_mcp.tools.workspace_tools import _discover_trees, _scan_tree_local
        from servicenow_mcp.utils.workspace_roots import known_download_roots

        roots = list(known_download_roots())
        default_root = Path.cwd() / "temp"
        if default_root.exists():
            roots.append(default_root)
        if not roots:
            return {}
        edits = 0
        edit_paths: List[str] = []
        conflicts = 0
        conflict_paths: List[str] = []
        trees = 0
        trees_skipped = 0
        unhashed = 0
        budget = _WORKSPACE_SCAN_BUDGET
        seen_trees: set = set()
        # The budget bounds file HASHING, not tree coverage. Breaking out of the
        # walk on it would stop looking for conflicts in every later tree — and a
        # conflict is a decision somebody still owes, so it must not go unlisted
        # because an earlier tree was large. Spotting one is an exists() call.
        # A tree past the cap is UNREAD, not clean: it is counted and said, never
        # dropped from the total the way a silent cap of 10 used to drop it.
        for root in roots:
            for tree in _discover_trees(root, 10_000):
                key = str(tree)
                if key in seen_trees:
                    continue
                seen_trees.add(key)
                if trees >= _WORKSPACE_TREE_CAP:
                    trees_skipped += 1
                    continue
                local = _scan_tree_local(tree, component_budget=max(0, budget))
                budget -= local["hashed"]
                unhashed += max(0, local["components"] - local["hashed"])
                trees += 1
                edits += len(local["your_edits"])
                edit_paths.extend(f"{tree}/{e}" for e in local["your_edits"])
                conflicts += len(local["unresolved_conflicts"])
                conflict_paths.extend(local.get("conflict_paths") or [])
        if not edits and not conflicts and not trees_skipped and not unhashed:
            return {}
        out: Dict[str, Any] = {"downloaded_trees": trees}
        if trees_skipped or unhashed:
            out["not_checked"] = (
                f"{trees_skipped} more tree(s) and {unhashed} component(s) were not read "
                "by this offline glance — unknown, not clean. diff_local_component("
                "path='<tree root>', verdict=True) checks them."
            )
        if edits:
            out["unpushed_local_edits"] = edits
            # Named, so the count can be acted on: a bare number sent the reader
            # hunting through every tree for files the scan already had in hand.
            out["unpushed_paths"] = edit_paths[:_WORKSPACE_EDIT_PATHS]
            if len(edit_paths) > _WORKSPACE_EDIT_PATHS:
                out["unpushed_paths_more"] = len(edit_paths) - _WORKSPACE_EDIT_PATHS
            out["unpushed_hint"] = (
                "Offline: the file differs from its sync anchor. If a verdict diff says "
                "the component is identical to the server, that diff updates the anchor "
                "and the count drops."
            )
        if conflicts:
            out["unresolved_conflicts"] = conflicts
            # A conflict is a QUESTION nobody has answered yet — you and the
            # server both changed the same body, and which one wins is not a call
            # this tool gets to make. Warning about it and moving on is how it got
            # forgotten until a push reverted somebody. So the choices are stated
            # here, as calls, and they keep coming back on every health read until
            # the sidecar is gone. Nothing is decided in the meantime: your file is
            # untouched and the server's is untouched.
            out["decision_required"] = {
                # Every one of them, not a sample. A conflict list that stops at N
                # reads as "these are all of them" and the rest go undecided —
                # and the drill-down call needed to find the others costs far more
                # than the paths would have.
                "question": (
                    f"{conflicts} component(s) changed on BOTH sides. Pick one per component "
                    "— nothing is overwritten until you do."
                ),
                "components": conflict_paths,
                "keep_both": (
                    "diff_local_component(path='<file>') to re-verify the '.remote' sidecar "
                    "against the live record, merge THEIR change into your working file, "
                    "then update_remote_from_local(path='<file>')."
                ),
                "take_theirs": (
                    "Copy the '.remote' sidecar over your working file (discarding your edit), "
                    "then update_remote_from_local — or re-download the component."
                ),
                "keep_mine": (
                    "Delete the '.remote' sidecar to discard the server's change, then "
                    "update_remote_from_local(path='<file>') — it will still gate on who "
                    "else has been in the record."
                ),
            }
        out["next"] = (
            "Details: diff_local_component(path='<tree root>', verdict=True) — "
            "per-component verdicts vs the live server, no bodies. The counts above are "
            "offline (sidecars on disk); that call is what re-verifies each one "
            "against the live record before you merge from it."
        )
        return out
    except Exception as exc:  # noqa: BLE001 — a broken temp tree must not fail health
        logger.warning("sn_health: workspace snapshot skipped: %s", exc)
        return {}


def _deployments_snapshot() -> Dict[str, Any]:
    """Offline glance at deploy XMLs nobody confirmed landing.

    Same reason the workspace snapshot exists: an export that was built, mailed
    on, and never verified against the target is unfinished work, and the state
    "recorded as deployed, never imported" is invisible unless something says so
    unprompted. Disk reads only, silent when there is nothing pending, and never
    allowed to break the health check.
    """
    try:
        from servicenow_mcp.utils.deploy_ledger import pending_exports

        return pending_exports()
    except Exception as exc:  # noqa: BLE001 — a broken ledger must not fail health
        logger.warning("sn_health: deployments snapshot skipped: %s", exc)
        return {}


def _sn_health_impl(
    config: ServerConfig, auth_manager: AuthManager, params: HealthCheckParams
) -> Dict[str, Any]:
    probe_path = "/api/now/table/sys_user_preference?sysparm_limit=1&sysparm_fields=sys_id"
    if config.auth.type.value == "browser" and config.auth.browser:
        probe_path = config.auth.browser.probe_path
    probe_path = probe_path.lstrip("/")
    if "?" in probe_path:
        path_only, query_string = probe_path.split("?", 1)
        probe_params = dict(parse_qsl(query_string, keep_blank_values=True))
    else:
        path_only = probe_path
        probe_params = {}
    url = f"{config.instance_url}/{path_only}"
    try:
        response = auth_manager.make_request(
            "GET",
            url,
            params=probe_params or None,
            timeout=params.timeout,
            max_retries=1,
        )
        if response.status_code >= 400:
            looks_like_login_redirect = _is_login_redirect_response(response)
            if config.auth.type.value == "browser" and not looks_like_login_redirect:
                return {
                    "ok": True,
                    "version": __version__,
                    "status_code": response.status_code,
                    "instance_url": config.instance_url,
                    "message": "Browser session is authenticated. Additional API credentials are not required; the configured probe path is unauthorized or blocked by ACLs.",
                    "auth_type": "browser",
                    "browser_session_authenticated": True,
                    "additional_api_credentials_required": False,
                    "warning": {
                        "probe_path": (
                            config.auth.browser.probe_path if config.auth.browser else probe_path
                        ),
                        "reason": "probe_path_unauthorized_or_acl_blocked",
                        "details": _safe_json(response),
                    },
                }
            location = response.headers.get("Location", "")
            response_url = str(response.url)
            return {
                "ok": False,
                "version": __version__,
                "status_code": response.status_code,
                "message": "ServiceNow API reachable but request failed",
                "auth_type": config.auth.type.value,
                "browser_session_authenticated": (
                    False if config.auth.type.value == "browser" else None
                ),
                "additional_api_credentials_required": (
                    False if config.auth.type.value == "browser" else None
                ),
                "diagnostics": {
                    "response_url": response_url,
                    # v1.12.21: inline computation — see auth_manager note for why
                    # response.is_redirect cannot be relied on under curl_cffi.
                    "is_redirect": (
                        300 <= response.status_code < 400 and bool(response.headers.get("Location"))
                    ),
                    "location": location,
                    "looks_like_login_redirect": looks_like_login_redirect,
                },
                "details": _safe_json(response),
            }
        return {
            "ok": True,
            "version": __version__,
            "status_code": response.status_code,
            "instance_url": config.instance_url,
            "message": "ServiceNow API health check passed",
        }
    except Exception as exc:
        return {
            "ok": False,
            "version": __version__,
            "message": "ServiceNow API health check failed",
            "error": str(exc),
        }


def _whole_body_hint(table: str) -> str:
    """The call that returns a clipped code body whole, when there is one."""
    from servicenow_mcp.tools.source_tools import SOURCE_CONFIG  # lazy: imports this module

    if any(cfg.get("table") == table for cfg in SOURCE_CONFIG.values()):
        # Not get_metadata_source: it clips each field at 12,000 characters too.
        return (
            " To read a whole body, download it (download_server_sources or "
            "download_portal_sources with its sys_id) and read the file."
        )
    return ""


@register_tool(
    name="sn_query",
    params=GenericQueryParams,
    description="Query any table by encoded query. Pass fields. Use sn_aggregate to count, and domain tools for code search when enabled.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_query(
    config: ServerConfig, auth_manager: AuthManager, params: GenericQueryParams
) -> Dict[str, Any]:
    if not params.table or not params.table.strip():
        return {
            "success": False,
            "error": "table_required",
            "message": "sn_query needs a target table. Pass table='<table>' (e.g. incident).",
            "example": {
                "table": "incident",
                "query": "active=true^priority=1",
                "fields": "number,short_description,priority",
            },
            "hint": (
                "Discover the table with sn_schema or sn_discover. For dictionary fields, "
                "prefer the local _schema/<table>.json from a prior download."
            ),
        }

    safe_limit, safe_fields, safety_notice = apply_payload_safety(
        params.table, params.limit, params.fields
    )

    # Before the request, not after it. A condition naming a column the table
    # does not have has two symptoms and neither one says so: on a normal table
    # the condition is DROPPED and the whole table comes back as `success: true`,
    # and on a scoped table with a role-gated ACL the same mistake comes back
    # 403 — which the hint below then explains as a permissions problem. That
    # combination cost three days on the wrong branch once. Checking first also
    # means a query that cannot do what was asked never runs.
    #
    # "Could not check" is deliberately not treated as clean; it simply does not
    # block. Only a PROVEN absence stops the call. `fields_clean` is kept so a
    # later 403 is only called an ACL answer when the fields were proven real.
    try:
        unknown, fields_clean = _field_check(config, auth_manager, params.table, params.query or "")
    except ValueError as exc:
        if not _is_auth_error(exc):
            raise
        return {
            "success": False,
            "table": params.table,
            "message": f"Query failed: {exc}",
            "query_echo": params.query or "",
        }
    if unknown:
        return unknown

    try:
        result, total_count = sn_query_page(
            config,
            auth_manager,
            table=params.table,
            query=params.query or "",
            fields=safe_fields or "",
            limit=safe_limit,
            offset=params.offset,
            display_value=params.display_value,
            no_count=not params.include_count,
            orderby=params.orderby,
            fail_silently=False,
        )

        # Strip empty fields per-record (token saver), then size-truncate. A key
        # missing from a record means "empty for that record"; the ambiguous case,
        # a requested field absent from EVERY row, is named below.
        compact = [strip_empty_fields(row) for row in result]
        # Fingerprint every value the clip below is about to cut, BEFORE it cuts.
        # A clipped body cannot be compared: a real session matched the first
        # 50,000 of 67,576 chars against another instance, could say nothing
        # about the rest, and went off to a browser to fetch it. The hash of the
        # WHOLE value answers "same or not" exactly, without the body in context.
        clipped = _clipped_field_fingerprints(compact)
        safe_result, budget_notice = truncate_results(compact)

        queried_fields = (safe_fields or "").split(",") if safe_fields else []
        response_data: Dict[str, Any] = {
            "success": True,
            "table": params.table,
            "count": len(safe_result),
        }
        # total_count is the SERVER's count of matching rows, or null. It used to
        # fall back to the rows in this page, so a clamped or offset page said
        # "5 of 5" while 19 matched, and a pager that stops at total_count ended
        # early looking complete. Without include_count the header is not a count
        # (it arrives as 1 under sysparm_no_count), so nothing is claimed.
        offset = max(params.offset or 0, 0)
        counted = total_count if params.include_count else None
        response_data["total_count"] = counted
        has_more: Optional[bool]
        if counted is not None:
            has_more = counted > offset + safe_limit
        else:
            # A full page says there may be more. A short one is not proof of the
            # end (row ACLs thin a page), so it claims nothing either way.
            has_more = True if len(result) >= safe_limit else None
        if has_more is not None:
            response_data["has_more"] = has_more
        if has_more:
            response_data["next_offset"] = offset + safe_limit
        if safe_limit != params.limit:
            response_data["limit"] = safe_limit
        # Echoing the whole request cost 6.6% of everything sn_query returned, to say
        # what the caller had just sent. Only the part it cannot see is reported: an
        # unknown name in sysparm_fields is silently absent from the payload, so
        # "all empty here" and "no such column" look the same from the rows alone.
        if safe_result and queried_fields:
            # From the rows before the size cut: a field on a row that got cut is not absent.
            returned = {key for row in compact for key in row}
            wanted = [name.strip() for name in queried_fields if name.strip()]
            absent = [name for name in wanted if name not in returned]
            if absent:
                response_data["empty_or_unknown_fields"] = absent
        # Columnar re-encode reclaims the repeated per-row field keys on multi-row
        # results (the default above _COLUMNAR_MIN_ROWS). Small results stay as
        # dicts — columnar only pays on many rows.
        if len(safe_result) >= _COLUMNAR_MIN_ROWS:
            response_data["format"] = "columnar"
            response_data["results"] = to_columnar(safe_result, queried_fields)
        else:
            response_data["results"] = safe_result
        notices: List[str] = []
        if safety_notice:
            notices.append(safety_notice)
        if budget_notice:
            notices.append(budget_notice)
        if notices:
            response_data["safety_notice"] = " | ".join(notices)
        if clipped:
            response_data["clipped_fields"] = clipped
            response_data["clipped_hint"] = (
                "These values were cut for context. Do NOT compare the visible text: "
                "full_sha256 is the hash of the WHOLE value (EOL-normalized, the same basis "
                "as _sync_meta field_shas) — equal hashes mean identical bodies. To compare "
                "a body across instances use compare_instances(source, target, "
                f"table='{params.table}', key_field='sys_id', fields='<field>'), which "
                "compares untruncated values." + _whole_body_hint(params.table)
            )

        # From the raw page, not the size-cut one: a row the budget clipped was
        # readable, and must not be reported as hidden. The total is only a
        # server count when one was ASKED for — measured on a lab instance, the
        # header still arrives under sysparm_no_count (alm_hardware: 1,271 rows,
        # header 1), so trusting it there would print `empty` on a guess.
        server_total = total_count if params.include_count else None
        visibility = _row_visibility(server_total, params.offset or 0, len(result), safe_limit)
        response_data.update(visibility)

        if not safe_result:
            # Only reachable after a 2xx (sn_query_page runs with
            # fail_silently=False, so a bad table name raises out to the except
            # branch below). The table therefore EXISTS — telling the caller to
            # go verify it with sn_schema/sn_discover was advice this path can
            # already rule out, and it led the hint with the one cause that
            # cannot be true. What remains are the causes that still can be.
            hidden = visibility.get("rows_hidden_by_acl")
            if hidden:
                response_data["hint"] = (
                    f"{hidden} row(s) in this page match, and this session's ACLs withhold "
                    "all of them — they EXIST. Not an empty result; reading them needs a role "
                    "this session lacks (one granted after login needs a fresh login)."
                )
            else:
                response_data["hint"] = _zero_rows_hint(params.query)

        _qualify_feature_read(config, auth_manager, params.table, response_data)
        return response_data
    except Exception as exc:
        verdict = _read_failure_verdict(
            config, auth_manager, params.table, exc, fields_clean=fields_clean
        )
        if verdict and "error" in verdict:
            verdict["query_echo"] = params.query or ""
            return verdict
        response: Dict[str, Any] = {
            "success": False,
            "table": params.table,
            "message": f"Query failed: {exc}",
            "query_echo": params.query or "",
        }
        if verdict:
            response.update(verdict)
        hint = _generate_query_hint(params.query or "", str(exc))
        if hint:
            response["hint"] = hint
        return response


def _group_metric(group: Any, agg: str) -> Optional[float]:
    """One group's number, or None when the row does not carry a readable one.

    COUNT is `stats.count`; the others nest by field: `stats.sum.<field>`.
    """
    stats = group.get("stats") if isinstance(group, dict) else None
    if not isinstance(stats, dict):
        return None
    raw = stats.get(agg.lower())
    if isinstance(raw, dict):
        # Several fields have no single number to rank or total by.
        raw = next(iter(raw.values())) if len(raw) == 1 else None
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _withhold_excess_groups(result: Any, agg: str, limit: int) -> Optional[Dict[str, Any]]:
    """Largest groups plus an account of the rest, when there are too many to list.

    A group_by on a near-unique column is a dump, not an aggregate. Dropping rows
    quietly would make the listed groups read as all of them, so what was held
    back is always stated, with the total that keeps the answer true.
    """
    limit = max(1, limit)
    if not isinstance(result, list) or len(result) <= limit:
        return None
    metrics = [_group_metric(group, agg) for group in result]
    order = sorted(range(len(result)), key=lambda i: -(metrics[i] or 0.0))
    summary: Dict[str, Any] = {
        "total": len(result),
        "listed": limit,
        "withheld": len(result) - limit,
        # MIN/MAX of a date has no number to rank by, and then the order is the server's.
        "order": "largest first" if any(m is not None for m in metrics) else "as returned",
    }
    # Only additive metrics have a total, and only a total of every row is one.
    if agg in ("COUNT", "SUM") and all(metric is not None for metric in metrics):
        total = float(sum(m for m in metrics if m is not None))
        summary["all_groups_total"] = int(total) if total.is_integer() else total
    return {
        "result": [result[i] for i in order[:limit]],
        "groups": summary,
        "ask_instead": (
            "Narrow query to the groups you need, or raise group_limit to list more "
            f"({len(result)} groups would be about {len(result) * 90:,} characters)."
        ),
    }


@register_tool(
    name="sn_aggregate",
    params=AggregateParams,
    description="Run COUNT/SUM/AVG/MIN/MAX on any table with optional group_by. Returns stats without fetching records.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_aggregate(
    config: ServerConfig, auth_manager: AuthManager, params: AggregateParams
) -> Dict[str, Any]:
    agg = params.aggregate.upper()
    url = f"{config.instance_url}/api/now/stats/{params.table}"
    query_params: Dict[str, Any] = {}
    if params.query:
        query_params["sysparm_query"] = params.query
    if params.group_by:
        query_params["sysparm_group_by"] = params.group_by

    if agg == "COUNT":
        query_params["sysparm_count"] = "true"
    else:
        if not params.field:
            return {
                "success": False,
                "message": f"field is required for aggregate={agg}",
            }
        query_params[f"sysparm_{agg.lower()}_fields"] = params.field

    # The same check sn_query has, and it matters more here: a dropped condition
    # hands back a whole-table number, and nothing about a number looks wrong.
    named = [part.strip() for part in (params.group_by or "").split(",") if part.strip()]
    named += [part.strip() for part in (params.field or "").split(",") if part.strip()]
    try:
        unknown, fields_clean = _field_check(
            config, auth_manager, params.table, params.query or "", also_check=named
        )
    except ValueError as exc:
        if not _is_auth_error(exc):
            raise
        return {
            "success": False,
            "table": params.table,
            "aggregate": agg,
            "message": f"Aggregate failed: {exc}",
        }
    if unknown:
        unknown["aggregate"] = agg
        return unknown

    try:
        response = auth_manager.make_request(
            "GET",
            url,
            params=query_params,
            timeout=_aggregate_timeout(config, params.timeout_s),
        )
        response.raise_for_status()
        result = _safe_json(response).get("result")
        answer: Dict[str, Any] = {
            "success": True,
            "table": params.table,
            "aggregate": agg,
            "result": result,
        }
        answer.update(_withhold_excess_groups(result, agg, params.group_limit) or {})
        empty = result == [] or (
            isinstance(result, dict) and str((result.get("stats") or {}).get("count")) == "0"
        )
        if empty:
            # The table answered, so it is present. Whether the stats API counts
            # rows the session's ACLs withhold has not been measured, so a zero
            # here is not called empty.
            answer["availability"] = "present"
            answer["hidden_rows"] = "not_checked"
            answer["hint"] = _zero_rows_hint(params.query)
        _qualify_feature_read(config, auth_manager, params.table, answer)
        return answer
    except Exception as exc:
        verdict = _read_failure_verdict(
            config, auth_manager, params.table, exc, fields_clean=fields_clean
        )
        if verdict and "error" in verdict:
            verdict["aggregate"] = agg
            return verdict
        failed: Dict[str, Any] = {
            "success": False,
            "table": params.table,
            "aggregate": agg,
            "message": f"Aggregate failed: {exc}",
        }
        if _is_timeout(exc):
            # Slow, not empty: the count exists, the wait was too short.
            failed["hint"] = (
                "The server did not answer in time; this says nothing about the count. "
                "Retry with timeout_s=120 (max 300), or narrow the query."
            )
        if verdict:
            failed.update(verdict)
        hint = _generate_query_hint(params.query or "", str(exc))
        if hint and "hint" not in failed:
            failed["hint"] = hint
        return failed


@register_tool(
    name="sn_schema",
    params=SchemaParams,
    description="Fetch field names, types, labels, and constraints from sys_dictionary for a given table.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_schema(
    config: ServerConfig, auth_manager: AuthManager, params: SchemaParams
) -> Dict[str, Any]:
    return _only_columns(_table_schema(config, auth_manager, params), params.fields)


def _only_columns(result: Dict[str, Any], wanted: Optional[str]) -> Dict[str, Any]:
    """Narrow a schema result to the named columns; the cached full result is not touched."""
    names = [n.strip().lower() for n in (wanted or "").split(",") if n.strip()]
    if not names or not result.get("success"):
        return result
    kept = [f for f in result.get("fields", []) if str(f.get("field", "")).lower() in names]
    narrowed = {**result, "count": len(kept), "fields": kept}
    have = {str(f.get("field", "")).lower() for f in kept}
    missing = [n for n in names if n not in have]
    if missing:
        # Absent from this table's own rows is not "does not exist": a column
        # defined on a parent table (incident.priority lives on task) is not listed here.
        narrowed["not_on_table"] = missing
        narrowed["note"] = (
            "not_on_table: not defined on this table itself. A column inherited from a "
            "parent table is listed under the parent (sn_discover shows the parent)."
        )
    return narrowed


def _table_schema(
    config: ServerConfig, auth_manager: AuthManager, params: SchemaParams
) -> Dict[str, Any]:
    url = f"{config.instance_url}/api/now/table/sys_dictionary"
    safe_limit = min(params.limit, 1000)
    # Schema is stable per session — share the unified cache w/ metadata TTL.
    ck = _cache_key(
        config.instance_url,
        "sys_dictionary",
        f"name={params.table}",
        "schema_shaped",
        safe_limit,
        0,
        display_value=False,
        no_count=True,
        orderby=None,
    )
    cached = _cache_get(ck)
    if cached is not None:
        return cached  # type: ignore[return-value]

    query_params = {
        "sysparm_query": f"name={params.table}^internal_type!=collection",
        "sysparm_fields": "element,column_label,internal_type,max_length,mandatory,reference",
        "sysparm_limit": safe_limit,
        # Raw values, deliberately: display_value=true wrapped internal_type and
        # reference in {display_value, link} objects — a ~110-char sys_glide_object
        # URL per field, and a table LABEL where callers need the table NAME.
        # Raw gives 'boolean' / 'sys_user_group' as plain strings (live-verified).
        "sysparm_display_value": "false",
    }
    try:
        response = auth_manager.make_request(
            "GET",
            url,
            params=query_params,
            timeout=config.timeout,
        )
        response.raise_for_status()
        fields = _safe_json(response).get("result", [])

        def _plain(v: Any) -> Any:
            # A reference-typed column can still come back as {link, value} /
            # {link, display_value}; keep the value, never the link URL.
            if isinstance(v, dict):
                return v.get("value") or v.get("display_value") or ""
            return v

        shaped = []
        for f in fields:
            if not f.get("element"):
                continue
            entry = {
                "field": f.get("element"),
                "label": _plain(f.get("column_label")),
                "type": _plain(f.get("internal_type")),
                "max_length": f.get("max_length"),
                "mandatory": f.get("mandatory"),
            }
            # An empty reference means exactly "not a reference field" — the
            # absent key says the same thing without shipping "" on every row.
            ref = _plain(f.get("reference"))
            if ref:
                entry["reference"] = ref
            shaped.append(entry)
        if not shaped and _table_exists(config, auth_manager, params.table) is False:
            # 0 fields can mean "no such table" OR "valid table, fields inherited".
            # Disambiguate so the LLM doesn't retry a typo'd name.
            return {
                "success": False,
                "table": params.table,
                "message": (
                    f"Table '{params.table}' not found in sys_db_object. "
                    "Check the name with sn_discover."
                ),
            }
        result: Dict[str, Any] = {
            "success": True,
            "table": params.table,
            "count": len(shaped),
            "fields": shaped,
        }
        if not shaped:
            result["note"] = (
                "No fields are defined directly on this table — it likely extends a base "
                "table and inherits its fields. Query the parent table or use display_value."
            )
        # Surface the MCP write path: if this table's code body is editable via
        # manage_portal_component (BY SYS_ID), say so — closes the read/write
        # discoverability gap (anything download_*_sources can pull, you can push
        # back). Lazy import avoids a module-load cycle with portal_tools.
        from servicenow_mcp.tools.portal_tools import portal_component_editable_fields

        editable = portal_component_editable_fields().get(params.table)
        if editable:
            result["editable_via"] = {
                "tool": "manage_portal_component",
                "action": "update_code",
                "fields": sorted(editable),
                "by": "sys_id",
                "note": (
                    f"Edit these fields by sys_id via manage_portal_component(action='update_code', "
                    f"table='{params.table}', sys_id=<id>, update_data={{<field>: <value>}}). "
                    "Names aren't globally unique — target by sys_id, not name."
                ),
            }
        _cache_put(ck, result, ttl=_METADATA_CACHE_TTL_SECONDS)
        return result
    except Exception as exc:
        failed: Dict[str, Any] = {
            "success": False,
            "table": params.table,
            "message": f"Schema fetch failed: {exc}",
        }
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 403:
            # The read refused is sys_dictionary's, not the table's: nothing here
            # says whether the table exists, so no table verdict is made.
            failed["availability"] = "undetermined"
            failed["because"] = (
                "sys_dictionary is not readable by this session, so the table's "
                "columns — and whether it exists — are unknown"
            )
        return failed


# Concept→table aliases. sn_discover does a LIKE on name/label, so UI-level
# phrases ("page dependency", "angular provider") that don't substring-match a
# table name return 0 rows and send the LLM fishing. Each alias surfaces the
# real table(s) for an overloaded portal concept. Keep small — add only terms
# that have actually caused round-trip waste.
_CONCEPT_TABLE_ALIASES: Dict[str, List[str]] = {
    "widget dependency": ["m2m_sp_widget_dependency", "sp_dependency"],
    "page dependency": ["m2m_sp_widget_dependency", "sp_dependency"],
    "portal dependency": ["m2m_sp_widget_dependency", "sp_dependency"],
    "dependency bundle": ["sp_dependency"],
    "angular provider": ["sp_angular_provider", "m2m_sp_widget_angular_provider"],
}


def _resolve_concept_tables(keyword: str) -> List[str]:
    """Map an overloaded UI concept to its real table(s). Bidirectional
    substring match so 'dependency' surfaces all dependency tables and
    'page dependency' resolves exactly. Order-preserving, de-duplicated."""
    kw = keyword.strip().lower()
    if not kw:
        return []
    tables: List[str] = []
    for phrase, targets in _CONCEPT_TABLE_ALIASES.items():
        if phrase in kw or kw in phrase:
            for t in targets:
                if t not in tables:
                    tables.append(t)
    return tables


@register_tool(
    name="sn_discover",
    params=DiscoverParams,
    description="Find tables by name or label keyword. Returns table name, label, scope, and parent class.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_discover(
    config: ServerConfig, auth_manager: AuthManager, params: DiscoverParams
) -> Dict[str, Any]:
    url = f"{config.instance_url}/api/now/table/sys_db_object"
    escaped = params.keyword.replace("^", "")
    query = f"nameLIKE{escaped}^ORlabelLIKE{escaped}"
    alias_tables = _resolve_concept_tables(escaped)
    if alias_tables:
        query += "^ORnameIN" + ",".join(alias_tables)
    safe_limit = min(params.limit, 200)
    # sys_db_object catalog rarely changes — cache w/ metadata TTL.
    ck = _cache_key(
        config.instance_url,
        "sys_db_object",
        query,
        "discover_shaped",
        safe_limit,
        0,
        display_value=True,
        no_count=True,
        orderby=None,
    )
    cached = _cache_get(ck)
    if cached is not None:
        return cached  # type: ignore[return-value]

    query_params = {
        "sysparm_query": query,
        "sysparm_limit": safe_limit,
        "sysparm_fields": "name,label,super_class,sys_scope",
        "sysparm_display_value": "true",
        "sysparm_exclude_reference_link": "true",
    }
    try:
        response = auth_manager.make_request(
            "GET",
            url,
            params=query_params,
            timeout=config.timeout,
        )
        response.raise_for_status()
        rows = _safe_json(response).get("result", [])
        result = {
            "success": True,
            "keyword": params.keyword,
            "count": len(rows),
            "tables": rows,
        }
        if alias_tables:
            result["matched_concept_tables"] = alias_tables
        _cache_put(ck, result, ttl=_METADATA_CACHE_TTL_SECONDS)
        return result
    except Exception as exc:
        failed: Dict[str, Any] = {
            "success": False,
            "keyword": params.keyword,
            "message": f"Discover failed: {exc}",
        }
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 403:
            # Seen on a lab instance with a user_admin-only session: the table
            # catalog itself is refused. No table is proven absent by that, and
            # "found nothing" must not be the reading.
            failed["availability"] = "undetermined"
            failed["because"] = (
                "sys_db_object (the table catalog) is not readable by this session, so "
                "no table can be shown present or absent. Query the table directly with "
                "sn_query; a role granted after login needs a fresh login"
            )
        return failed


# ---------------------------------------------------------------------------
# sn_write — generic Table-API CRUD with hard-coded denylist
# ---------------------------------------------------------------------------

# Tables an LLM should never write to via the generic primitive. ACL/scope/
# user/role tables and the sys_remote_update_set staging area can corrupt the
# instance if mishandled. Deletes against any sys_* table are also blocked.
# Update-set tables are denied here too: sys_update_set (the set itself) goes
# through manage_changeset, and sys_update_xml is the captured-change ledger —
# editing it directly forges/corrupts an update set's contents. Switching the
# current set is manage_session_context's job, never a raw write.
# Denylist is intentionally code-baked (not config) — a junior must use the
# matching specialized tool (e.g. update_user) to touch these.
SN_WRITE_DENY_TABLES = frozenset(
    {
        "sys_user",
        "sys_user_group",
        "sys_user_has_role",
        "sys_user_grmember",
        "sys_security_acl",
        "sys_app",
        "sys_scope",
        "sys_dictionary",
        "sys_db_object",
        "sys_remote_update_set",
        "sys_update_set",
        "sys_update_xml",
    }
)


class SnWriteParams(BaseModel):
    table: str = Field(..., description="Target table name")
    action: Literal["create", "update", "delete"] = Field(...)
    sys_id: Optional[str] = Field(default=None, description="Required for update/delete")
    fields: Optional[Dict[str, Any]] = Field(
        default=None, description="Field values for create/update"
    )
    dry_run: bool = Field(default=False, description="Preview without committing")


def _sn_write_denied(table: str, action: str) -> Optional[str]:
    """Return a denial reason if this table+action is blocked, else None."""
    if table in ("sys_update_set", "sys_update_xml"):
        return (
            f"Table '{table}' is blocked from sn_write. Use manage_changeset to "
            "create/update/commit/publish an update set, and manage_session_context "
            "to switch the current set — never raw-write the update-set tables."
        )
    if table in SN_WRITE_DENY_TABLES:
        return (
            f"Table '{table}' is blocked from sn_write. Use a domain-specific "
            f"tool (e.g. manage_user, manage_group) for ACL-protected tables."
        )
    if action == "delete" and table.startswith("sys_"):
        return (
            f"delete blocked on sys_* tables (got '{table}'). System metadata "
            "deletes must go through the platform UI or update sets."
        )
    return None


@register_tool(
    name="sn_write",
    params=SnWriteParams,
    description="LAST RESORT CRUD (no dedicated tool). Prefer manage_*/update_*. ACL/user/group/scope blocked. confirm='approve'.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_write(
    config: ServerConfig, auth_manager: AuthManager, params: SnWriteParams
) -> Dict[str, Any]:
    deny = _sn_write_denied(params.table, params.action)
    if deny:
        return {"success": False, "table": params.table, "action": params.action, "error": deny}

    if params.action in ("update", "delete") and not params.sys_id:
        return {
            "success": False,
            "table": params.table,
            "action": params.action,
            "error": f"sys_id is required for action='{params.action}'.",
        }
    if params.action in ("create", "update") and not params.fields:
        return {
            "success": False,
            "table": params.table,
            "action": params.action,
            "error": f"fields is required for action='{params.action}'.",
        }

    if params.dry_run:
        return {
            "success": True,
            "dry_run": True,
            "table": params.table,
            "action": params.action,
            "sys_id": params.sys_id,
            "fields": params.fields,
            "message": "Preview only — no changes committed.",
        }

    base = f"{config.instance_url}/api/now/table/{params.table}"
    try:
        if params.action == "create":
            response = auth_manager.make_request(
                "POST", base, json=params.fields, timeout=config.timeout
            )
        elif params.action == "update":
            response = auth_manager.make_request(
                "PATCH",
                f"{base}/{params.sys_id}",
                json=params.fields,
                timeout=config.timeout,
            )
        else:  # delete
            response = auth_manager.make_request(
                "DELETE", f"{base}/{params.sys_id}", timeout=config.timeout
            )
        response.raise_for_status()
    except Exception as exc:
        return {
            "success": False,
            "table": params.table,
            "action": params.action,
            "sys_id": params.sys_id,
            "error": f"sn_write {params.action} failed: {exc}",
        }

    body = _safe_json(response) if params.action != "delete" else {}
    return {
        "success": True,
        "table": params.table,
        "action": params.action,
        "sys_id": params.sys_id or (body.get("result") or {}).get("sys_id"),
        "result": body.get("result") if params.action != "delete" else None,
    }


# ---------------------------------------------------------------------------
# sn_resolve_url — parse a ServiceNow URL → table + sys_id + suggested next tool
# ---------------------------------------------------------------------------

# Maps ServiceNow form table names to the recommended next tool. Custom tables
# (x_*/u_*) and unknown OOTB tables fall through to sn_query/sn_write.
_TABLE_TO_TOOL: Dict[str, str] = {
    "incident": "manage_incident",
    "change_request": "manage_change",
    "kb_knowledge": "manage_kb_article",
    "sys_update_set": "manage_changeset",
    "sys_script_include": "manage_script_include",
    "wf_workflow": "manage_workflow",
    "sys_hub_flow": "get_flow_designer_detail",
    "sp_widget": "get_widget_bundle",
    "sp_page": "get_page",
    "sp_portal": "get_portal",
}


class SnResolveUrlParams(BaseModel):
    url: str = Field(..., description="A ServiceNow screen URL to inspect")


def _resolve_servicenow_url(url: str) -> Dict[str, Any]:
    """Pure URL parser — no network calls. Returns table/sys_id/scope hints."""
    parsed = urlparse(url.strip())
    path = parsed.path or ""
    fragment = parsed.fragment or ""
    query_str = parsed.query or ""
    qs = parse_qs(query_str, keep_blank_values=True)

    out: Dict[str, Any] = {"url": url, "table": None, "sys_id": None, "scope": None}

    # nav_to.do?uri=incident.do?sys_id=XXX  (uri is itself URL-encoded)
    if "nav_to.do" in path and "uri" in qs:
        inner = unquote(qs["uri"][0])
        m = re.match(r"^([a-z][a-z0-9_]*)\.do(?:\?(.*))?", inner)
        if m:
            out["table"] = m.group(1)
            inner_qs = parse_qs(m.group(2) or "")
            if "sys_id" in inner_qs:
                out["sys_id"] = inner_qs["sys_id"][0]
            return _enrich_resolution(out, "record_form")

    # /sp?id=widget_editor&sys_id=XXX  (Service Portal)
    if path.endswith("/sp") or path.endswith("/sp.do") or path == "/sp":
        page = (qs.get("id") or [""])[0]
        _sys_id_vals = qs.get("sys_id")
        out["sys_id"] = _sys_id_vals[0] if _sys_id_vals else None
        out["page"] = page
        out["table"] = "sp_page"
        return _enrich_resolution(out, "portal_page")

    # /esc?id=... (Employee Center)
    if path.endswith("/esc"):
        out["page"] = (qs.get("id") or [""])[0]
        _sys_id_vals = qs.get("sys_id")
        out["sys_id"] = _sys_id_vals[0] if _sys_id_vals else None
        out["table"] = "sp_page"
        return _enrich_resolution(out, "esc_page")

    # /kb_view.do?sysparm_article=KB0001234
    if "kb_view.do" in path:
        out["table"] = "kb_knowledge"
        _article_vals = qs.get("sysparm_article")
        out["article_number"] = _article_vals[0] if _article_vals else None
        return _enrich_resolution(out, "kb_article")

    # /sys_app_studio.do#/foo/bar/<scope>
    if "sys_app_studio" in path:
        scope_match = re.search(r"scope=([^&/]+)", fragment) or re.search(
            r"/([a-z]_[a-z0-9_]+)/", fragment
        )
        if scope_match:
            out["scope"] = scope_match.group(1)
        out["table"] = "sys_app"
        return _enrich_resolution(out, "studio")

    # /incident_list.do — check BEFORE the generic .do form pattern below,
    # otherwise "incident_list" gets captured as the table name.
    m = re.search(r"/?([a-z][a-z0-9_]*)_list\.do$", path)
    if m:
        out["table"] = m.group(1)
        return _enrich_resolution(out, "record_list")

    # Direct form: incident.do?sys_id=XXX  or  /incident.do?sys_id=XXX
    m = re.match(r"^/?([a-z][a-z0-9_]*)\.do$", path)
    if m:
        out["table"] = m.group(1)
        if "sys_id" in qs:
            out["sys_id"] = qs["sys_id"][0]
        return _enrich_resolution(out, "record_form")

    return _enrich_resolution(out, "unknown")


def _enrich_resolution(out: Dict[str, Any], context: str) -> Dict[str, Any]:
    out["context"] = context
    table = out.get("table")
    if table:
        out["suggested_tool"] = _TABLE_TO_TOOL.get(table) or (
            "sn_query" if context.endswith("_form") or context.endswith("_list") else None
        )
        # Suggest action: sys_id present → 'get' / record-form; list view → 'list'
        if out.get("sys_id") and table in _TABLE_TO_TOOL:
            out["suggested_action"] = "get"
        elif context == "record_list":
            out["suggested_action"] = "list"
    return out


@register_tool(
    name="sn_resolve_url",
    params=SnResolveUrlParams,
    description="Parse a ServiceNow URL → table, sys_id, scope, suggested next tool. Read-only.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def sn_resolve_url(
    config: ServerConfig, auth_manager: AuthManager, params: SnResolveUrlParams
) -> Dict[str, Any]:
    return _resolve_servicenow_url(params.url)
