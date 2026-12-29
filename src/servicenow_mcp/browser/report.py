"""Turn raw page events into something worth putting in a context window.

The raw drain from probe.py can be hundreds of events. Almost none of them are
interesting, and the interesting ones are interesting as a *pattern* — "this
POST went out twice, 23ms apart" — not as a list. So this module reports counts
and judgments, writes the full material to disk, and names the file.

Grouping rules, in order of how much they save:

1. Repeated console messages collapse to one line with a count. A digest loop
   emitting the same error 400 times is one line here.
2. Network calls are reported as totals plus anomalies (failures, duplicates).
   A page that made 40 clean XHRs is "40 XHRs, none failed".
3. Bodies never appear. A hash decides whether two calls carried the same
   payload; a 200-character head lets a human recognize it.
"""

import json
import logging
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

MAX_CONSOLE_GROUPS = 5

# A screenshot is free to TAKE and expensive to LOOK AT, and nothing in the
# response says so. The image is written to disk and only its path comes back,
# so the tool call itself costs nothing — but opening that path puts a
# full-size image in the context window, every time, for roughly two thousand
# tokens. The asymmetry is invisible at the call site, which is why the cheap
# question ("what does this field say?") keeps getting answered with the
# expensive instrument.
#
# So the reply that hands over the path also says what opening it costs and
# what answers the same question for free. Most questions asked of this window
# are text questions — a value, a label, a class, whether an element exists —
# and `evaluate` / `styles` answer those from the DOM for a few dozen tokens. A
# screenshot earns its cost only when the question is genuinely visual.
# The number is not fixed, so it is not stated as one. A viewport shot and a
# small element shot differ by more than an order of magnitude, and a note that
# says "~2k tokens" over a 300x120 crop is wrong in the direction that gets
# notes ignored. `screenshot_note.pixels` carries the size actually written;
# the cost follows from it.
SCREENSHOT_COST_NOTE = (
    "Saved to disk; not in this reply. Reading that file spends roughly one token "
    "per 750 pixels of screenshot_note.pixels, and answers VISUAL questions only — "
    "layout, overlap, rendering, 'does this look right'. For a value, label, class, "
    "attribute, or whether an element exists, use evaluate=<JS expression> or "
    "styles=[...] instead: the DOM has the same answer for a fraction of the cost."
)
MAX_ANOMALIES = 5

# The note is told once per window (artifacts_dir) per process, not on every
# reply. Measured: it rode on 115 of 126 replies in one Workflow Studio session
# (~50k chars) and 93 of those screenshots were read anyway — repetition did
# not steer, it only cost. Once is the lesson; the rest is noise.
# After the first, a one-line reminder rather than nothing: a weaker model does
# not carry a lesson from twenty replies ago, and the short form says the one
# thing it needs at the moment the path is in front of it.
SCREENSHOT_COST_SHORT = "Visual questions only; values/labels/existence: use evaluate or styles."
_COST_NOTE_TOLD: set = set()

# What the window CANNOT see. A Business Rule's gs.error, a Script Include
# throwing, an ACL refusing on save — all of it lands in syslog, and the page
# may show nothing worse than a 200 or a classic full-page POST (which is not
# an XHR at all). So a clean read is a clean BROWSER, and says so; the call
# that reads the other half is named once per window, and again whenever a
# request failed (a 4xx/5xx is where a server-side cause is most likely).
SERVER_LOG_NOTE = (
    "Browser events only. Server-side errors (Business Rules, Script Includes, "
    "ACLs on save) are in syslog, not here: get_logs(log_type='system', "
    "level='error', timeframe='last_hour')."
)
_SERVER_NOTE_TOLD: set = set()

# Console WARNING groups already listed in this window, by artifacts_dir.
# Measured over a week of real sessions: ServiceNow's own page chatter
# (getMessage "synchronous use not supported", missing userPref, a second
# sn-translate, ExperimentationSDK) rides on nearly every reply, and repeating
# a warning the caller has already seen was 19% of ALL debug-window output.
# So a warning group is listed once per window; after that only its count
# remains (``warnings_already_shown``) and the full text stays in the artifacts
# file. ERRORS are never folded: a persisting error is exactly what a caller
# verifying a fix needs to see again. No window key ("") folds nothing — there
# is no way to know what that caller was shown.
_WARNINGS_TOLD: Dict[str, set] = {}

# Two identical calls further apart than this are a user clicking twice on
# purpose, not a double-submit bug.
DUPLICATE_WINDOW_MS = 5_000

# Digits and hex runs are the noise that stops otherwise-identical messages
# from grouping (sys_ids, row indexes, timestamps).
_SYS_ID_RE = re.compile(r"\b[0-9a-f]{32}\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d+\b")


def _normalize_message(message: str) -> str:
    normalized = _SYS_ID_RE.sub("<sys_id>", message or "")
    return _NUMBER_RE.sub("<n>", normalized).strip()


def _path_of(url: str) -> str:
    """Path without origin or query — the identity a duplicate call shares."""
    without_query = (url or "").split("?", 1)[0].split("#", 1)[0]
    if "://" in without_query:
        without_query = "/" + without_query.split("://", 1)[1].split("/", 1)[-1]
    return without_query or "/"


# ---------------------------------------------------------------------------
# Console
# ---------------------------------------------------------------------------


def summarize_console(
    events: Sequence[Dict[str, Any]], *, limit: Optional[int] = MAX_CONSOLE_GROUPS
) -> Dict[str, Any]:
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    errors = warnings = 0

    for event in events:
        if event.get("kind") not in ("console", "error"):
            continue
        level = str(event.get("level") or "error")
        if level == "error":
            errors += 1
        elif level == "warn":
            warnings += 1

        message = str(event.get("msg") or "")
        key = (level, _normalize_message(message))
        group = groups.setdefault(
            key,
            {
                "level": level,
                "msg": message[:300],
                "count": 0,
                "source": str(event.get("source") or "") or None,
                "line": event.get("line") or None,
                # Which child frame raised it (gsft_main, a builder iframe).
                # Absent for the top document.
                "frame": str(event.get("frame") or "") or None,
            },
        )
        group["count"] += 1

    ranked = sorted(groups.values(), key=lambda item: item["count"], reverse=True)
    # Errors first: a warning that repeats more must not push the one error
    # out of the groups shown — or out of the verdict's detail.
    ranked.sort(key=lambda item: item["level"] != "error")
    shown = ranked if limit is None else ranked[:limit]
    return {
        "errors": errors,
        "warnings": warnings,
        "top": shown,
        "groups_omitted": len(ranked) - len(shown),
    }


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


# Reads the platform itself repeats, sent as POST: a reference field's display
# value, a translated message, a GraphQL query. Measured over a week of replies,
# these were 90% of the duplicate groups reported, at 2-3 repeats each, and none
# was a double-submit. Shown only when they loop (the 142x angular.do loop of a
# CMDB card is the case this must still catch).
CHATTER_LOOP_COUNT = 10
_READ_CHATTER = (
    ("xmlhttp.do", "sysparm_name=getDisplay"),
    ("xmlhttp.do", "sysparm_type=getDisplayVa"),
    ("angular.do", '{"messages":'),
)


def _is_read_chatter(path: str, head: Any) -> bool:
    text = str(head or "")
    if path.endswith("/api/now/graphql"):
        # Only on positive evidence: the head is 200 chars, so a mutation named
        # past it would read as a query if absence of "mutation" were the test.
        compact = text.replace(" ", "")
        return '"query":"query' in compact and "mutation" not in text.lower()
    return any(path.endswith(end) and mark in text for end, mark in _READ_CHATTER)


def _duplicate_groups(calls: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Same method, same path, same payload, close together.

    GETs are excluded: re-fetching is normal and rarely the bug. The question
    this answers is whether the CLIENT sent a write twice — which, paired with
    how many records the server actually created, is what separates a
    double-submit from a server-side duplicate insert.
    """
    buckets: Dict[Tuple[str, str, Optional[str]], List[Dict[str, Any]]] = {}
    for call in calls:
        method = str(call.get("method") or "GET").upper()
        if method == "GET":
            continue
        request = call.get("req") or {}
        key = (method, _path_of(str(call.get("url") or "")), request.get("hash"))
        buckets.setdefault(key, []).append(call)

    duplicates: List[Dict[str, Any]] = []
    for (method, path, payload_hash), group in buckets.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: item.get("t") or 0)
        gaps = [
            int((ordered[i].get("t") or 0) - (ordered[i - 1].get("t") or 0))
            for i in range(1, len(ordered))
        ]
        close = [gap for gap in gaps if gap <= DUPLICATE_WINDOW_MS]
        if not close:
            continue
        head = (group[0].get("req") or {}).get("head")
        if len(ordered) < CHATTER_LOOP_COUNT and _is_read_chatter(path, head):
            continue
        duplicates.append(
            {
                "method": method,
                "path": path,
                "count": len(ordered),
                "min_gap_ms": min(close),
                "same_payload": payload_hash is not None,
                "statuses": sorted({int(call.get("status") or 0) for call in ordered}),
                "payload_head": (str(head)[:120] if head else None),
            }
        )

    return sorted(duplicates, key=lambda item: item["count"], reverse=True)[:MAX_ANOMALIES]


def summarize_network(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    calls = [event for event in events if event.get("kind") == "xhr"]
    failed = [call for call in calls if not (200 <= int(call.get("status") or 0) < 400)]

    return {
        "xhr": len(calls),
        "failed": len(failed),
        "failures": [
            {
                "method": str(call.get("method") or "GET").upper(),
                "path": _path_of(str(call.get("url") or "")),
                "status": int(call.get("status") or 0),
                "ms": int(call.get("ms") or 0),
                "error": (str(call["error"])[:160] if call.get("error") else None),
                "frame": str(call.get("frame") or "") or None,
            }
            for call in failed[:MAX_ANOMALIES]
        ],
        "duplicates": _duplicate_groups(calls),
    }


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def summarize_page_messages(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Error banners and toasts the page itself showed (probe kind ``ui_message``).

    A refused save or a mandatory-field stop is neither a console error nor a
    failed request, so without this a red banner sat under "No errors".
    """
    groups: Dict[str, Dict[str, Any]] = {}
    for event in events:
        if event.get("kind") != "ui_message":
            continue
        message = str(event.get("msg") or "")
        group = groups.setdefault(
            message,
            {
                "msg": message[:300],
                "count": 0,
                "frame": str(event.get("frame") or "") or None,
                # Already on screen when the probe arrived, so not necessarily
                # caused by these steps.
                "preexisting": bool(event.get("preexisting")),
            },
        )
        group["count"] += 1
    ranked = list(groups.values())
    return {"errors": sum(g["count"] for g in ranked), "top": ranked[:MAX_CONSOLE_GROUPS]}


def unobserved_frames(raw_frames: Any) -> List[Dict[str, Any]]:
    """Child frames whose events are NOT in this read, from the probe's census.

    A frame with no probe, a probe of its own, or a cross-origin document
    raises its errors where no drain reaches. Not malformed-tolerant in the
    reassuring direction: a census that is not the expected shape reports
    nothing here, and the caller has no census to claim coverage from either.
    """
    if not isinstance(raw_frames, dict):
        return []
    listed = raw_frames.get("unobserved")
    if not isinstance(listed, list):
        return []
    return [
        {"url": str(item.get("url") or "") or None, "reason": str(item.get("reason") or "unknown")}
        for item in listed
        if isinstance(item, dict)
    ]


def build_verdict(
    console: Dict[str, Any],
    network: Dict[str, Any],
    *,
    watched: float,
    unobserved: Sequence[Dict[str, Any]] = (),
    frames_observed: int = 0,
    page_messages: Optional[Dict[str, Any]] = None,
    census_missing: bool = False,
) -> str:
    """One line, stated as a finding rather than a data dump.

    Mirrors the repo's existing `verdict=True` idiom: the judgment comes first
    and the evidence is available if it is questioned.
    """
    parts: List[str] = []

    duplicates = network.get("duplicates") or []
    if duplicates:
        first = duplicates[0]
        payload = "identical payload" if first["same_payload"] else "different payloads"
        parts.append(
            f"{first['method']} {first['path']} sent {first['count']}x "
            f"{first['min_gap_ms']}ms apart ({payload}) - the client fired it more than once"
        )

    shown = (page_messages or {}).get("errors") or 0
    if shown:
        first_msg = ((page_messages or {}).get("top") or [{}])[0]
        parts.append(f"{shown} on-page error message(s): {str(first_msg.get('msg', ''))[:80]}")

    if console.get("errors"):
        # The detail names an ERROR: `top` is ranked by count across levels, so
        # its head is often a warning that repeats more.
        errors_only = [g for g in (console.get("top") or []) if g.get("level") == "error"]
        top = (errors_only or [{}])[0]
        detail = f": {top.get('msg', '')[:80]}" if top.get("msg") else ""
        parts.append(f"{console['errors']} console error(s){detail}")

    if network.get("failed"):
        parts.append(f"{network['failed']} failed request(s)")

    if unobserved:
        # Never folded into "No browser errors": these frames' events are not in the
        # read at all, which is a different thing from being clean.
        reasons = sorted({str(item.get("reason")) for item in unobserved})
        parts.append(
            f"{len(unobserved)} frame(s) NOT observed ({', '.join(reasons)}) - "
            "errors raised there are not in this read"
        )

    if census_missing:
        # No census is no coverage: a probe older than frame coverage cannot say
        # which child frames it read, so their errors may simply be absent.
        parts.append(
            "child frames NOT checked (this tab's probe predates frame coverage - "
            "reload the tab)"
        )

    if not parts:
        window = f" over {watched:.0f}s" if watched else ""
        frames = f", {frames_observed} child frame(s) included" if frames_observed else ""
        return (
            f"No browser errors, no failed requests, no duplicate calls{window} "
            f"({network.get('xhr', 0)} XHRs{frames}). Server log not read."
        )
    return "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


def write_artifacts(directory: str, events: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Persist the full event list and return its path. Never returned inline."""
    if not events:
        return None
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"events-{int(time.time() * 1000)}.json")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(list(events), handle, ensure_ascii=False, indent=1)
    except OSError as exc:  # pragma: no cover - artifacts are best effort
        logger.debug("Could not write debug artifacts: %s", exc)
        return None
    return path


def _fold_known_warnings(console: Dict[str, Any], artifacts_dir: str) -> Dict[str, Any]:
    """Drop warning groups this window already listed; keep their count.

    Folding happens on the ranked groups, so a NEW warning that the cap would
    have pushed out behind a familiar one now gets its slot.
    """
    ranked = list(console.get("top") or [])
    out = dict(console)
    if not artifacts_dir:
        out["top"] = ranked[:MAX_CONSOLE_GROUPS]
        out["groups_omitted"] = len(ranked) - len(out["top"])
        return out
    told = _WARNINGS_TOLD.setdefault(artifacts_dir, set())
    kept: List[Dict[str, Any]] = []
    folded_events = folded_groups = 0
    for group in ranked:
        if group.get("level") != "warn":
            kept.append(group)
            continue
        key = (group.get("level"), _normalize_message(str(group.get("msg") or "")))
        if key in told:
            folded_events += _whole(group.get("count"))
            folded_groups += 1
            continue
        kept.append(group)
    out["top"] = kept[:MAX_CONSOLE_GROUPS]
    out["groups_omitted"] = len(kept) - len(out["top"])
    # Only what was actually listed counts as told: a group the cap left out
    # was never seen, so it stays eligible for a later reply.
    for group in out["top"]:
        if group.get("level") == "warn":
            told.add((group.get("level"), _normalize_message(str(group.get("msg") or ""))))
    if folded_groups:
        out["warnings_already_shown"] = folded_events
    return out


def _without_empty(value: Any) -> Any:
    """Drop None / [] / {} members from a reply block; keep every 0 and False.

    An absent key and a null one say the same thing to the reader, and
    ``"source": null, "line": null, "frame": null`` rode on almost every console
    group: 4% of all debug output, measured. Counts stay even when zero — a 0
    is a finding, a null is not. Applied to the reply only; the verdict and the
    run journal read the full summaries.
    """
    if isinstance(value, dict):
        return {
            key: _without_empty(item)
            for key, item in value.items()
            if item is not None and item != [] and item != {}
        }
    if isinstance(value, list):
        return [_without_empty(item) for item in value]
    return value


def _whole(value: Any) -> int:
    """A count from the page, or 0 — never an exception.

    The page is JavaScript, where arithmetic on the wrong type yields NaN
    instead of raising, and ``int(float('nan'))`` raises here. That is how a
    single mismatched argument to the probe took down every ``inspect`` on a
    live window (see probe.drain_script). A malformed count is worth 0 and a
    debug line; it is not worth the whole report.
    """
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        logger.debug("Unusable count from the page: %r", value)
        return 0
    return max(0, number)


def compact(raw: Dict[str, Any], *, artifacts_dir: str) -> Dict[str, Any]:
    """Full compaction pass: raw drain in, context-sized report out."""
    events: Iterable[Dict[str, Any]] = raw.get("events") or []
    events = [event for event in events if isinstance(event, dict)]

    console = _fold_known_warnings(summarize_console(events, limit=None), artifacts_dir)
    network = summarize_network(events)
    page_messages = summarize_page_messages(events)
    watched = float(raw.get("watched_seconds") or 0.0)
    unobserved = unobserved_frames(raw.get("frames"))
    raw_census = raw.get("frames")
    census: Dict[str, Any] = raw_census if isinstance(raw_census, dict) else {}
    census_missing = not isinstance(raw_census, dict) and not raw.get("events_unread")
    frames_observed = _whole(census.get("observed"))

    report: Dict[str, Any] = {
        "url": raw.get("url"),
        "title": raw.get("title"),
        "verdict": build_verdict(
            console,
            network,
            watched=watched,
            unobserved=unobserved,
            frames_observed=frames_observed,
            page_messages=page_messages,
            census_missing=census_missing,
        ),
        "next_seq": _whole(raw.get("seq")),
        # Which tab those numbers belong to. The caller keys its high-water mark
        # by this: seq counts from 1 in every tab, so a mark without a tab is a
        # number waiting to be applied to the wrong one. See browser/cursor.py.
        "tab_id": str(raw.get("tab_id") or ""),
        "new_events": len(events),
    }

    # A clean pass is fully said by the verdict line (which carries the XHR
    # count); the all-zero blocks only restated it. Anything non-zero — or an
    # unread buffer, where zero would be a claim nobody checked — keeps both.
    # Warnings this window has already listed do not make a pass unclean: their
    # count still rides in a one-line console block below, the text does not.
    new_warnings = _whole(console.get("warnings")) - _whole(console.get("warnings_already_shown"))
    clean = (
        not console.get("errors")
        and not new_warnings
        and not network.get("failed")
        and not network.get("duplicates")
        and not page_messages.get("errors")
    )
    if not clean or raw.get("events_unread") or unobserved or census_missing:
        report["console"] = _without_empty(console)
        report["network"] = _without_empty(network)
    elif console.get("warnings_already_shown"):
        report["console"] = {
            "errors": 0,
            "warnings": console.get("warnings"),
            "warnings_already_shown": console.get("warnings_already_shown"),
        }
    if unobserved:
        report["frames_unobserved"] = unobserved[:MAX_ANOMALIES]
    if page_messages.get("errors"):
        report["page_messages"] = page_messages

    if network.get("failed") or artifacts_dir not in _SERVER_NOTE_TOLD:
        _SERVER_NOTE_TOLD.add(artifacts_dir)
        report["server_log"] = SERVER_LOG_NOTE

    if raw.get("events_unread"):
        # An unread buffer has no errors in it for the same reason it has no
        # anything: the clean verdict above would be a claim about events
        # nobody saw.
        report["verdict"] = "Events UNREAD — the page was navigating; nothing is known yet."
    if raw.get("events_note"):
        report["events_note"] = raw["events_note"]

    dropped = _whole(raw.get("dropped"))
    if dropped:
        # Never let truncation pass for completeness.
        report["dropped_events"] = dropped

    if raw.get("screenshot"):
        report["screenshot"] = raw["screenshot"]
        # Only the summary — how many screens, how tall, what was left out. The
        # image itself stays on disk and never enters the response.
        if raw.get("screenshot_note"):
            report["screenshot_note"] = raw["screenshot_note"]
        if artifacts_dir not in _COST_NOTE_TOLD:
            _COST_NOTE_TOLD.add(artifacts_dir)
            report["screenshot_cost"] = SCREENSHOT_COST_NOTE
        else:
            report["screenshot_cost"] = SCREENSHOT_COST_SHORT
    elif raw.get("screenshot_note"):
        # Asked for and not taken: silence would read as "no picture requested".
        report["screenshot_note"] = raw["screenshot_note"]
    if raw.get("sign_in"):
        # Decided in the tool (login.sign_in_state), never left to a reading of
        # the url and title: a leftover MFA page in a signed-in window stopped
        # a whole run.
        report["sign_in"] = raw["sign_in"]
    if raw.get("styles"):
        report["styles"] = raw["styles"]
    if raw.get("snapshot"):
        report["snapshot"] = raw["snapshot"]

    artifacts = write_artifacts(artifacts_dir, events)
    if artifacts and _worth_opening(report):
        # The full events are for digging into something the summary flagged.
        # A clean read has nothing to dig into, and the path was 3% of every
        # reply; the file is still written either way.
        report["artifacts"] = artifacts
    return report


def _worth_opening(report: Dict[str, Any]) -> bool:
    console = report.get("console") or {}
    network = report.get("network") or {}
    messages = report.get("page_messages") or {}
    return bool(
        console.get("errors")
        or network.get("failed")
        or network.get("duplicates")
        or messages.get("errors")
        or report.get("dropped_events")
        or "UNREAD" in str(report.get("verdict") or "")
        or "NOT" in str(report.get("verdict") or "")
    )


__all__ = [
    "DUPLICATE_WINDOW_MS",
    "MAX_ANOMALIES",
    "MAX_CONSOLE_GROUPS",
    "SCREENSHOT_COST_NOTE",
    "SCREENSHOT_COST_SHORT",
    "build_verdict",
    "compact",
    "summarize_console",
    "summarize_network",
    "write_artifacts",
]
