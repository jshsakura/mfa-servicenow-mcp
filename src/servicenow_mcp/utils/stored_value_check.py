"""Stop a write the instance would store shorter than sent; say it when one slips by.

The Table API answers a write with the record as stored, and a string longer
than its column's max_length comes back cut to fit, with a 200 and no error.
Measured in a test run: a 42-character Business Rule name was saved as its
first 40 characters, every tool reported "Created business rule '<cut name>'",
and the caller re-sent the same name three times before shortening it by guess,
because nothing said WHY it kept coming back short.

Two checks on every Table API write a tool call makes — any tool, one place:

1. Before it is sent: each string value is measured against its column's
   max_length from sys_dictionary (the table and its ancestors, read once per
   table and kept). Over the limit, nothing is sent and the call fails with the
   field, the limit and the length. Only a limit that was READ refuses: an
   unreadable dictionary sends the write as before.
2. After: each string sent is compared with the record in the write's own
   response, so a cut the first check could not see is still reported.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_WRITES = frozenset({"POST", "PATCH", "PUT"})
_TABLE_API = "/api/now/table/"

_NOTES: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar(
    "stored_value_notes", default=None
)


def begin() -> contextvars.Token:
    """Start collecting for one tool call."""
    return _NOTES.set([])


def end(token: contextvars.Token) -> List[Dict[str, Any]]:
    """Stop collecting and return what was found (de-duplicated, in order)."""
    notes = _NOTES.get() or []
    _NOTES.reset(token)
    seen, out = set(), []
    for note in notes:
        key = (note["table"], note.get("sys_id"), note["field"])
        if key not in seen:
            seen.add(key)
            out.append(note)
    return out


def _stored(value: Any) -> Any:
    return value.get("value") if isinstance(value, dict) else value


def truncations(table: str, sent: Dict[str, Any], stored: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fields whose stored string is a strict, shorter prefix of the one sent.

    Only a prefix counts: a value the instance rewrote (a choice mapped, a
    reference resolved, whitespace trimmed) is not a cut, and calling it one
    would send the caller after a limit that does not exist.
    """
    out: List[Dict[str, Any]] = []
    for field, value in sent.items():
        if not isinstance(value, str) or field not in stored:
            continue
        kept = _stored(stored[field])
        if not isinstance(kept, str):
            continue
        if value.rstrip() == kept.rstrip() or len(kept) >= len(value.rstrip()):
            continue
        if not value.startswith(kept):
            continue
        out.append(
            {
                "table": table,
                "sys_id": str(_stored(stored.get("sys_id")) or ""),
                "field": field,
                "sent_length": len(value),
                "stored_length": len(kept),
                "stored": kept if len(kept) <= 120 else kept[:120] + "…",
                "lost": value[len(kept) :][:80],
            }
        )
    return out


class FieldTooLong(ValueError):
    """A write that would be cut to fit its column. Nothing was sent."""


# Strings this long are CLOBs on most instances and are not cut at max_length
# the way a varchar is; checking them would refuse writes that store fine.
_CLOB_FROM = 4000
_LIMITS: Dict[tuple, Dict[str, int]] = {}


def _get_rows(original: Any, base: str, table: str, query: str, fields: str) -> Optional[list]:
    url = f"{base}/api/now/table/{table}"
    params = {
        "sysparm_query": query,
        "sysparm_fields": fields,
        "sysparm_exclude_reference_link": "true",
        "sysparm_limit": "200",
    }
    try:
        response = original("GET", url, params=params, timeout=15)
        if not 200 <= int(response.status_code) < 300:
            return None
        rows = response.json().get("result")
    except Exception:  # noqa: BLE001 - unread: the caller sends the write unchecked
        return None
    return rows if isinstance(rows, list) else None


def _limits(original: Any, base: str, table: str) -> Optional[Dict[str, int]]:
    """{field: max_length} of the varchar string columns a write to *table* can set.

    The table and every ancestor (a field may be defined on sys_metadata, task...);
    the nearest definition wins. None when any read failed — never cached then,
    and never read as "no limits".
    """
    key = (base, table)
    if key in _LIMITS:
        return _LIMITS[key]
    chain: List[str] = [table]
    while len(chain) < 10:
        rows = _get_rows(original, base, "sys_db_object", f"name={chain[-1]}", "super_class.name")
        if rows is None:
            return None
        parent = str((rows[0] if rows else {}).get("super_class.name") or "")
        if not parent or parent in chain:
            break
        chain.append(parent)
    rows = _get_rows(
        original,
        base,
        "sys_dictionary",
        f"nameIN{','.join(chain)}^internal_type=string^max_length<{_CLOB_FROM}",
        "name,element,max_length",
    )
    if rows is None:
        return None
    limits: Dict[str, int] = {}
    for table_name in reversed(chain):  # ancestors first, so the nearest wins
        for row in rows:
            if row.get("name") == table_name and row.get("element"):
                try:
                    limits[str(row["element"])] = int(row.get("max_length") or 0)
                except (TypeError, ValueError):
                    continue
    _LIMITS[key] = limits
    return limits


def too_long(sent: Dict[str, Any], limits: Dict[str, int]) -> List[Dict[str, Any]]:
    """Fields whose string value is longer than a known positive max_length."""
    out = []
    for field, value in sent.items():
        limit = limits.get(field) or 0
        if isinstance(value, str) and limit > 0 and len(value) > limit:
            out.append({"field": field, "length": len(value), "max_length": limit})
    return out


def _precheck(original: Any, method: str, url: str, kwargs: Dict[str, Any]) -> None:
    if _NOTES.get() is None or str(method).upper() not in _WRITES:
        return
    sent = kwargs.get("json")
    table = _table_of(str(url))
    if (
        not table
        or not isinstance(sent, dict)
        or not any(isinstance(v, str) for v in sent.values())
    ):
        return
    parts = urlparse(str(url))
    limits = _limits(original, f"{parts.scheme}://{parts.netloc}", table)
    if not limits:
        return
    over = too_long(sent, limits)
    if over:
        detail = "; ".join(
            f"{table}.{o['field']} is {o['length']} characters, its column holds {o['max_length']}"
            for o in over
        )
        raise FieldTooLong(
            f"Not written: {detail}. The instance would save only the first "
            f"{over[0]['max_length']} characters, with no error. Shorten the value to fit "
            "(or ask the user before widening the column), then send it again."
        )


def _table_of(url: str) -> str:
    path = urlparse(url).path
    if _TABLE_API not in path:
        return ""
    return path.split(_TABLE_API, 1)[1].split("/", 1)[0]


def observe(method: str, url: str, kwargs: Dict[str, Any], response: Any) -> None:
    """Record any cut in one write's response. Never raises, never reads twice."""
    notes = _NOTES.get()
    if notes is None or str(method).upper() not in _WRITES:
        return
    sent = kwargs.get("json")
    table = _table_of(str(url))
    if not table or not isinstance(sent, dict):
        return
    try:
        if not 200 <= int(getattr(response, "status_code", 0)) < 300:
            return
        result = response.json().get("result")
    except Exception:  # noqa: BLE001 - not JSON, streamed, or already consumed
        return
    if isinstance(result, dict):
        notes.extend(truncations(table, sent, result))


def watch(auth_manager: Any) -> None:
    """Route this auth manager's requests past :func:`observe`. Idempotent.

    Wraps the instance's bound method rather than the class: AuthManager is
    frozen, and what it does with a request is unchanged — this only looks at
    the response it already returns.
    """
    if getattr(auth_manager, "_stored_value_watch", False):
        return
    original = auth_manager.make_request

    def make_request(method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        try:
            _precheck(original, method, url, kwargs)
        except FieldTooLong:
            raise
        except Exception:  # noqa: BLE001 - a broken check never blocks a write
            logger.debug("max_length pre-check failed", exc_info=True)
        response = original(method, url, *args, **kwargs)
        try:
            observe(method, url, kwargs, response)
        except Exception:  # noqa: BLE001 - observation must never fail a write
            logger.debug("stored-value check failed", exc_info=True)
        return response

    auth_manager.make_request = make_request
    auth_manager._stored_value_watch = True


def describe(notes: List[Dict[str, Any]]) -> str:
    """One sentence per cut, with the fix — what the caller needs to not retry blind."""
    parts = [
        f"{n['table']}.{n['field']} was saved as its first {n['stored_length']} of "
        f"{n['sent_length']} characters (the column's max length; dropped: {n['lost']!r})"
        for n in notes
    ]
    return (
        "; ".join(parts)
        + ". Sending the same value again will be cut the same way: shorten it to fit, "
        "or ask the user before widening the column."
    )
