"""Where do callers miss? Mine local Claude Code and Codex transcripts for it.

Usage:
    python scripts/mine_tool_flails.py [--since 2026-11-15] [--top 12] [--tool NAME]

A FLAIL is a failed call whose very next call is the same tool and succeeds: the
caller fixed its own mistake, so the round trip was avoidable. Those are ranked
first, because they are what a better schema, alias or message removes. Failures
that a gate raised on purpose are counted separately and never as flails to fix.

Reads only this machine's transcripts and prints only aggregates and clipped
messages. Real names and sys_ids from them are normalized in the printout, but
treat it as live data all the same: nothing printed here goes into a file in
this repo (see CLAUDE.md, No Real Identities).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
from collections import Counter, defaultdict
from typing import Any, Dict, Iterator, List

_PREFIX = "mcp__servicenow__"

# Raised on purpose: an approval, a question, a refusal the caller must take to the
# user. Counted, never ranked as something to fix.
_GATES = (
    ("gate", r"\[G\d+\]|It has not been chosen|Same question|NON-active instance"),
    ("gate", r"confirm='approve'|'confirm' is a required|auto mode classifier"),
)
_CLASSES = (
    ("param_name", r"has no parameter named"),
    ("enum_value", r"is not one of|must be one of"),
    ("step_or_validation", r"validation error|Input validation|needs a (selector|value|key)"),
    ("selector_miss", r"No element matched|waiting for '|not on the page any more|covers it"),
    ("no_window", r"No debug window|no open tab|not signed in"),
    ("unknown_column", r"has no column"),
    ("routing", r"is written with|not here\.|own tool"),
    ("not_found", r"not found|does not exist|No current version"),
    ("auth", r"expired|Forbidden|HTTP Error 40[13]"),
    ("too_big", r"exceeds maximum allowed tokens"),
    ("bad_json", r"could not be parsed as JSON"),
)
_FAILED = re.compile(
    r'"success":\s*false|validation error|^Error|"error":\s*"[A-Z_]{4,}', re.M | re.I
)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return str(content)


def _claude_calls() -> Iterator[Dict[str, Any]]:
    for path in glob.glob(os.path.expanduser("~/.claude/projects/**/*.jsonl"), recursive=True):
        pending: Dict[str, Dict[str, Any]] = {}
        seq = 0
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for line in lines:
            if "tool_use" not in line and "tool_result" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use" and str(c.get("name", "")).startswith(_PREFIX):
                    seq += 1
                    pending[c["id"]] = {
                        "file": path,
                        "seq": seq,
                        "ts": row.get("timestamp") or "",
                        "tool": c["name"][len(_PREFIX) :],
                    }
                elif c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                    call = pending.pop(c["tool_use_id"])
                    call["error"] = bool(c.get("is_error"))
                    call["out"] = _text(c.get("content"))[:2000]
                    yield call


def _codex_calls() -> Iterator[Dict[str, Any]]:
    for path in glob.glob(os.path.expanduser("~/.codex/sessions/**/*.jsonl"), recursive=True):
        pending: Dict[str, Dict[str, Any]] = {}
        seq = 0
        try:
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if "function_call" not in line:
                    continue
                try:
                    payload = json.loads(line).get("payload") or {}
                except ValueError:
                    continue
                if payload.get("type") == "function_call" and "servicenow" in str(
                    payload.get("namespace", "")
                ):
                    seq += 1
                    pending[payload.get("call_id")] = {
                        "file": path,
                        "seq": seq,
                        "ts": json.loads(line).get("timestamp") or "",
                        "tool": payload.get("name"),
                    }
                elif payload.get("type") == "function_call_output" and (
                    payload.get("call_id") in pending
                ):
                    call = pending.pop(payload["call_id"])
                    call["error"] = False
                    call["out"] = _text(payload.get("output"))[:2000]
                    yield call


def _failed(call: Dict[str, Any]) -> bool:
    return call["error"] or bool(_FAILED.search(call["out"][:1500]))


def _kind(out: str) -> str:
    head = out[:600]
    for name, pattern in (*_GATES, *_CLASSES):
        if re.search(pattern, head, re.I):
            return name
    return "other"


def _shape(out: str) -> str:
    """The message with ids, numbers and quoted values folded, so repeats group."""
    m = re.search(r'"(?:message|error)":\s*"([^"]{0,200})', out) or re.search(
        r"(validation error[^\n]{0,160})", out, re.I
    )
    text = m.group(1) if m else out[:160]
    text = re.sub(r"[0-9a-f]{32}", "<id>", text)
    text = re.sub(r"'[^']{0,60}'", "'…'", text)
    return re.sub(r"\d+", "N", text).replace("\n", " ")[:150]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default="", help="ISO date; only calls at or after it")
    ap.add_argument("--top", type=int, default=12, help="shapes listed per class")
    ap.add_argument("--tool", default="", help="only this tool")
    args = ap.parse_args()

    by_file: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for call in (*_claude_calls(), *_codex_calls()):
        if call["ts"] >= args.since and (not args.tool or call["tool"] == args.tool):
            by_file[call["file"]].append(call)

    calls = failed = 0
    per_kind: Counter = Counter()
    flails: Counter = Counter()
    shapes: Dict[str, Counter] = defaultdict(Counter)
    per_tool: Counter = Counter()
    for rows in by_file.values():
        rows.sort(key=lambda r: r["seq"])
        for i, call in enumerate(rows):
            calls += 1
            if not _failed(call):
                continue
            failed += 1
            kind = _kind(call["out"])
            per_kind[kind] += 1
            nxt = rows[i + 1] if i + 1 < len(rows) else None
            if kind != "gate" and nxt and nxt["tool"] == call["tool"] and not _failed(nxt):
                flails[kind] += 1
                per_tool[call["tool"]] += 1
                shapes[kind][(call["tool"], _shape(call["out"]))] += 1

    print(
        f"calls {calls}, failed {failed}, avoidable (fixed by the next call) {sum(flails.values())}"
    )
    print(f"\n{'class':20} {'failed':>7} {'avoidable':>10}")
    for kind, n in per_kind.most_common():
        print(f"{kind:20} {n:7} {flails[kind]:10}")
    print("\navoidable by tool:", ", ".join(f"{t} {n}" for t, n in per_tool.most_common(10)))
    for kind, _n in flails.most_common():
        print(f"\n## {kind}")
        for (tool, shape), n in shapes[kind].most_common(args.top):
            print(f"  {n:4}  {tool} | {shape}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
