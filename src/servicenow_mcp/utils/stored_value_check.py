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
        if not isinstance(kept, str) or not kept:
            # Empty is not a cut. Whether it is a loss depends on the column
            # (a journal field is empty after every write): differences() decides.
            continue
        if value.rstrip() == kept.rstrip() or len(kept) >= len(value.rstrip()):
            continue
        if not value.startswith(kept):
            continue
        out.append(
            {
                "kind": "truncated",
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


_CHAINS: Dict[tuple, List[str]] = {}
_TYPES: Dict[tuple, Dict[str, str]] = {}


def _chain(original: Any, base: str, table: str) -> Optional[List[str]]:
    """*table* and its ancestors, nearest first; None when unread (not cached)."""
    key = (base, table)
    if key in _CHAINS:
        return _CHAINS[key]
    chain: List[str] = [table]
    while len(chain) < 10:
        rows = _get_rows(original, base, "sys_db_object", f"name={chain[-1]}", "super_class.name")
        if rows is None:
            return None
        parent = str((rows[0] if rows else {}).get("super_class.name") or "")
        if not parent or parent in chain:
            break
        chain.append(parent)
    _CHAINS[key] = chain
    return chain


def _types(original: Any, base: str, table: str, fields: List[str]) -> Optional[Dict[str, str]]:
    """{field: internal_type} for *fields*; None when unread. Nearest definition wins."""
    known = _TYPES.setdefault((base, table), {})
    missing = [f for f in fields if f not in known]
    if missing:
        chain = _chain(original, base, table)
        if chain is None:
            return None
        rows = _get_rows(
            original,
            base,
            "sys_dictionary",
            f"nameIN{','.join(chain)}^elementIN{','.join(missing)}",
            "name,element,internal_type",
        )
        if rows is None:
            return None
        for table_name in reversed(chain):
            for row in rows:
                if row.get("name") == table_name and row.get("element"):
                    known[str(row["element"])] = str(row.get("internal_type") or "")
        for f in missing:
            known.setdefault(f, "")  # read, and not a column: never judged
    return {f: known.get(f, "") for f in fields}


def _limits(original: Any, base: str, table: str) -> Optional[Dict[str, int]]:
    """{field: max_length} of the varchar string columns a write to *table* can set.

    The table and every ancestor (a field may be defined on sys_metadata, task...);
    the nearest definition wins. None when any read failed — never cached then,
    and never read as "no limits".
    """
    key = (base, table)
    if key in _LIMITS:
        return _LIMITS[key]
    chain = _chain(original, base, table)
    if chain is None:
        return None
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


# Empty after a successful write by design: a journal entry leaves its field,
# a password is not returned.
_NEVER_COMPARED = frozenset(
    {"journal", "journal_input", "journal_list", "password", "password2", "user_password"}
)
# Stored in a canonical form the sent text rarely matches (timezone, padding,
# units): only an EMPTY result is a finding for these.
_EMPTY_ONLY = frozenset(
    {
        "glide_date",
        "glide_date_time",
        "glide_time",
        "due_date",
        "glide_duration",
        "timer",
        "currency",
        "price",
        "decimal",
        "float",
    }
)


def _norm(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).replace("\r\n", "\n").strip()


def _same(sent: str, value: str, display: str, kind: str) -> bool:
    if sent in (value, display) or sent.lower() == display.lower():
        return True
    if kind == "glide_list":
        return {p.strip() for p in sent.split(",")} in (
            {p.strip() for p in value.split(",")},
            {p.strip() for p in display.split(",")},
        )
    try:
        return float(sent) == float(value)
    except ValueError:
        return False


def _read_back(
    original: Any, base: str, table: str, sys_id: str, fields: List[str]
) -> Optional[dict]:
    url = f"{base}/api/now/table/{table}/{sys_id}"
    params = {"sysparm_display_value": "all", "sysparm_fields": ",".join(fields)}
    try:
        response = original("GET", url, params=params, timeout=15)
        if not 200 <= int(response.status_code) < 300:
            return None
        result = response.json().get("result")
    except Exception:  # noqa: BLE001 - unread: nothing is claimed
        return None
    return result if isinstance(result, dict) else None


def differences(
    original: Any, base: str, table: str, sent: Dict[str, Any], stored: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Fields stored as something other than what was sent, proven by a read-back.

    Candidates come free from the write's response; each is then judged on the
    record's value AND display value, by its column type, so a choice label, a
    reference by name or a reordered list is not reported. Nothing is claimed
    about a field whose type or read-back could not be read.
    """
    sys_id = str(_stored(stored.get("sys_id")) or "")
    candidates = [
        f
        for f, v in sent.items()
        if f != "sys_id"
        and isinstance(v, (str, int, float, bool))
        and f in stored
        and _norm(v) != _norm(_stored(stored[f]) if _stored(stored[f]) is not None else "")
    ]
    if not candidates or not sys_id:
        return []
    kinds = _types(original, base, table, candidates)
    if kinds is None:
        return []
    candidates = [f for f in candidates if kinds.get(f) and kinds[f] not in _NEVER_COMPARED]
    if not candidates:
        return []
    back = _read_back(original, base, table, sys_id, candidates)
    if back is None:
        return []
    out: List[Dict[str, Any]] = []
    for field in candidates:
        cell = back.get(field)
        if not isinstance(cell, dict):
            continue
        value, display = _norm(cell.get("value") or ""), _norm(cell.get("display_value") or "")
        wanted, kind = _norm(sent[field]), kinds[field]
        if not wanted or _same(wanted, value, display, kind):
            continue
        if value or display:
            if kind in _EMPTY_ONLY:
                continue
            if wanted.startswith(value) and len(value) < len(wanted):
                continue  # a cut: reported by truncations()
        out.append(
            {
                "kind": "dropped" if not (value or display) else "differs",
                "table": table,
                "sys_id": sys_id,
                "field": field,
                "sent": wanted[:80],
                "stored": value[:80],
                "stored_display": display[:80],
            }
        )
    return out


def observe(
    method: str, url: str, kwargs: Dict[str, Any], response: Any, original: Any = None
) -> None:
    """Record what one write did not store as sent. Never raises."""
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
        if original is not None:
            parts = urlparse(str(url))
            notes.extend(
                differences(original, f"{parts.scheme}://{parts.netloc}", table, sent, result)
            )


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
            observe(method, url, kwargs, response, original)
        except Exception:  # noqa: BLE001 - observation must never fail a write
            logger.debug("stored-value check failed", exc_info=True)
        return response

    auth_manager.make_request = make_request
    auth_manager._stored_value_watch = True


def describe(notes: List[Dict[str, Any]]) -> str:
    """One sentence per field, with what to do — so the caller does not retry blind."""
    parts = []
    for n in notes:
        where = f"{n['table']}.{n['field']}"
        if n.get("kind") == "truncated":
            parts.append(
                f"{where} was saved as its first {n['stored_length']} of {n['sent_length']} "
                f"characters (the column's max length; dropped: {n['lost']!r}) — resending cuts "
                "it the same way: shorten it, or ask the user before widening the column"
            )
        elif n.get("kind") == "dropped":
            parts.append(
                f"{where} was sent {n['sent']!r} but stored EMPTY — the instance ignored it "
                "(ACL, read-only, a business rule, or a value it rejects); resending will not "
                "change that: find out why before retrying"
            )
        else:
            shown = n["stored_display"] or n["stored"]
            parts.append(
                f"{where} was sent {n['sent']!r} but stored {shown!r}"
                + (f" ({n['stored']})" if n["stored"] and n["stored"] != shown else "")
                + " — not what was asked; check the value (choice/reference name) before retrying"
            )
    return "Written, but not as sent: " + "; ".join(parts) + "."
