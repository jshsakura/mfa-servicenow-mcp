"""Say when the instance stored less than a write sent.

The Table API answers a write with the record as stored, and a string longer
than its column's max_length comes back cut to fit, with a 200 and no error.
Measured in a test run: a 42-character Business Rule name was saved as its
first 40 characters, every tool reported "Created business rule '<cut name>'",
and the caller re-sent the same name three times before shortening it by guess,
because nothing said WHY it kept coming back short.

This watches every Table API write a tool call makes — any tool, one place —
and compares each string field sent with the value in the write's own
response. No extra request. What it reports it read: a field the response did
not carry is not checked, and is not reported either way.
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
