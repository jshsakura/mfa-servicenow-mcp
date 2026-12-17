"""compare_instances batch mode: whole tables, two instances, results to files.

One call compares every table a scope lists, row by row on sys_id, and writes a
JSON file per table. Only totals come back: a mechanical dev-vs-qa report reads
the files, so nothing per row passes through the chat, and the same scope file
gives the same coverage every run.

What a table's file can claim is what was read: ``complete`` is true only when
both sides returned as many rows as the server counted. A row the session's ACLs
hide is counted, never silently dropped into "only on the other side".
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .sn_api import _field_check, invalidate_query_cache, sn_query_all, sn_query_page

logger = logging.getLogger(__name__)

# Stamped by the platform on every save: different on two instances by nature.
PLATFORM_STAMPS = frozenset(
    {"sys_created_on", "sys_created_by", "sys_updated_on", "sys_updated_by", "sys_mod_count"}
)
MAX_ROWS_PER_TABLE = 50000
_LIST_CAP = 5000  # ids listed per bucket in a table file; counts are always whole

Ctx = Tuple[Any, Any]  # (config, auth_manager)


def load_scope(scope_file: str, base_dir: Optional[str] = None) -> Dict[str, Any]:
    path = Path(os.path.expanduser(scope_file))
    if not path.is_absolute() and base_dir:
        path = Path(base_dir) / path
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object with 'live' (list of tables)")
    return data


def _value(cell: Any) -> str:
    if isinstance(cell, dict):
        cell = cell.get("value")
    return "" if cell is None else str(cell)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _read_side(ctx: Ctx, table: str, query: str, fields: str) -> Dict[str, Any]:
    """Every row of one table on one instance, with what the read proved."""
    config, auth = ctx
    refusal, _clean = _field_check(config, auth, table, query)
    if refusal is not None:
        return {"skipped": refusal.get("error") or refusal.get("message") or "query refused"}
    try:
        _probe, total = sn_query_page(
            config,
            auth,
            table=table,
            query=query,
            fields="sys_id",
            limit=1,
            offset=0,
            fail_silently=False,
        )
    except Exception as exc:  # noqa: BLE001 - a table missing on a side is a skip
        return {"skipped": f"could not read {table}: {str(exc)[:200]}"}
    if total is not None and total > MAX_ROWS_PER_TABLE:
        return {"skipped": f"{total} rows (over {MAX_ROWS_PER_TABLE}); narrow it with a query"}
    rows = sn_query_all(
        config,
        auth,
        table=table,
        query=query,
        fields=fields,
        page_size=100,
        max_records=(total or 0) + 100 if total is not None else MAX_ROWS_PER_TABLE,
        display_value=False,
        fail_silently=False,
    )
    out: Dict[str, Any] = {"rows": rows, "total": total}
    if total is None:
        out["cut"] = "server total unknown"
    elif len(rows) < total:
        out["cut"] = f"{total - len(rows)} of {total} rows not readable by this session (ACL)"
    return out


def _scope_names(ctx: Ctx) -> Dict[str, str]:
    rows = sn_query_all(
        ctx[0],
        ctx[1],
        table="sys_scope",
        query="",
        fields="sys_id,scope",
        page_size=100,
        max_records=5000,
        fail_silently=False,
    )
    return {str(r.get("sys_id")): str(r.get("scope") or "") for r in rows}


def _content_key(row: Dict[str, Any], fields: List[str]) -> Optional[Tuple[str, ...]]:
    key = tuple(_norm(_value(row.get(f))) for f in fields)
    return key if any(key) else None


def _content_rows(
    ctx: Ctx,
    table: str,
    ids: List[str],
    fields: List[str],
    rows: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """The content fields of the unpaired rows. A dot-walk (group.name) is not
    in a bare read, so those rows are read again by sys_id with the walk."""
    if not any("." in f for f in fields):
        return {i: rows[i] for i in ids}
    out: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(ids), 100):
        chunk = ids[start : start + 100]
        for row in sn_query_all(
            ctx[0],
            ctx[1],
            table=table,
            query=f"sys_idIN{','.join(chunk)}",
            fields=",".join(["sys_id", *fields]),
            page_size=100,
            max_records=len(chunk),
            display_value=False,
            fail_silently=False,
        ):
            out[_value(row.get("sys_id"))] = row
    return out


def compare_table(
    spec: Dict[str, Any],
    *,
    source: str,
    target: str,
    contexts: Dict[str, Ctx],
    noise: set,
    scopes: Dict[str, Dict[str, str]],
) -> Dict[str, Any]:
    table = str(spec.get("table") or "").strip()
    query = str(spec.get("query") or "").strip()
    content_fields = [str(f) for f in spec.get("content_fields") or []]
    invalidate_query_cache(table=table)
    # Every column, plus the content dot-walks (not part of a bare read).
    fields = ""
    sides: Dict[str, Dict[str, Any]] = {}
    for alias in (source, target):
        sides[alias] = _read_side(contexts[alias], table, query, fields)
    skipped = {a: s["skipped"] for a, s in sides.items() if "skipped" in s}
    base = {
        "table": table,
        "tool": "compare_instances",
        "source": source,
        "target": target,
        "key_field": "sys_id",
        "queries": [query] if query else [],
    }
    if skipped:
        return {**base, "skipped": skipped}

    def index(alias: str) -> Dict[str, Dict[str, Any]]:
        return {_value(r.get("sys_id")): r for r in sides[alias]["rows"] if r.get("sys_id")}

    left, right = index(source), index(target)
    columns = sorted(
        ({k for r in left.values() for k in r} | {k for r in right.values() for k in r})
        - PLATFORM_STAMPS
        - {"sys_id"}
    )

    def label(alias: str, sys_id: str, row: Dict[str, Any]) -> str:
        scope = scopes.get(alias, {}).get(_value(row.get("sys_scope")), "")
        return f"{sys_id} [{scope}]" if scope else sys_id

    different, same, noise_only = [], 0, 0
    for sys_id in sorted(set(left) & set(right)):
        lrow, rrow = left[sys_id], right[sys_id]
        changed = [c for c in columns if _norm(_value(lrow.get(c))) != _norm(_value(rrow.get(c)))]
        if not changed:
            same += 1
        elif set(changed) <= noise:
            same += 1
            noise_only += 1
        else:
            different.append(
                {
                    "key": sys_id,
                    "fields_changed": [c for c in changed if c not in noise],
                    "scope": scopes.get(source, {}).get(_value(lrow.get("sys_scope")), ""),
                }
            )
    only_left = sorted(set(left) - set(right))
    only_right = sorted(set(right) - set(left))

    matched_by_content: List[List[str]] = []
    if content_fields and only_left and only_right:
        lvals = _content_rows(contexts[source], table, only_left, content_fields, left)
        rvals = _content_rows(contexts[target], table, only_right, content_fields, right)
        by_content: Dict[Tuple[str, ...], List[str]] = {}
        for sys_id in only_right:
            key = _content_key(rvals.get(sys_id, {}), content_fields)
            if key:
                by_content.setdefault(key, []).append(sys_id)
        left_keys: Dict[Tuple[str, ...], List[str]] = {}
        for sys_id in only_left:
            key = _content_key(lvals.get(sys_id, {}), content_fields)
            if key:
                left_keys.setdefault(key, []).append(sys_id)
        for key, lefts in left_keys.items():
            hits = by_content.get(key)
            # Only a one-to-one match is claimed; anything else stays unpaired.
            if hits and len(hits) == 1 and len(lefts) == 1:
                matched_by_content.append([lefts[0], hits[0]])
        paired_l = {p[0] for p in matched_by_content}
        paired_r = {p[1] for p in matched_by_content}
        only_left = [i for i in only_left if i not in paired_l]
        only_right = [i for i in only_right if i not in paired_r]

    cut = {a: s["cut"] for a, s in sides.items() if s.get("cut")}
    result: Dict[str, Any] = {
        **base,
        "compared_fields": columns,
        "complete": not cut,
        "incomplete_because": [f"{a}: {r}" for a, r in cut.items()],
        "totals": {
            f"{source}_total": sides[source]["total"],
            f"{target}_total": sides[target]["total"],
            "matched": len(set(left) & set(right)),
            "same": same,
            "noise_only": noise_only,
            "different": len(different),
            f"{source}_only": len(only_left),
            f"{target}_only": len(only_right),
        },
        f"{source}_only": [label(source, i, left[i]) for i in only_left[:_LIST_CAP]],
        f"{target}_only": [label(target, i, right[i]) for i in only_right[:_LIST_CAP]],
        "different": different[:_LIST_CAP],
    }
    if content_fields:
        result["content_fields"] = content_fields
        result["matched_by_content"] = matched_by_content
        result["totals"]["matched_by_content"] = len(matched_by_content)
    if cut:
        result["only_in_note"] = (
            "a side was not read completely; a record listed as only on one side may be "
            "among the rows that side could not read."
        )
    return result


def batch_compare(
    *,
    source: str,
    target: str,
    tables: List[Dict[str, Any]],
    noise_fields: List[str],
    save_dir: str,
    contexts: Dict[str, Ctx],
    write: Optional[Callable[[Path, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    out_dir = Path(os.path.expanduser(save_dir))
    out_dir.mkdir(parents=True, exist_ok=True)
    save = write if write is not None else _write_json
    noise = set(noise_fields)
    scopes = {alias: _scope_names(contexts[alias]) for alias in (source, target)}
    left_apps, right_apps = set(scopes[source].values()), set(scopes[target].values())
    apps = {
        f"{source}_only_apps": sorted(left_apps - right_apps - {""}),
        f"{target}_only_apps": sorted(right_apps - left_apps - {""}),
    }
    save(out_dir / "apps.json", apps)

    summary: List[Dict[str, Any]] = []
    for spec in tables:
        table = str(spec.get("table") or "").strip()
        if not table:
            continue
        try:
            result = compare_table(
                spec, source=source, target=target, contexts=contexts, noise=noise, scopes=scopes
            )
        except Exception as exc:  # noqa: BLE001 - one table never stops the batch
            result = {"table": table, "skipped": {"error": str(exc)[:300]}}
        path = out_dir / f"{table}.json"
        save(path, result)
        row: Dict[str, Any] = {"table": table, "file": str(path)}
        if "skipped" in result:
            row["skipped"] = result["skipped"]
        else:
            row["complete"] = result["complete"]
            row["totals"] = result["totals"]
        summary.append(row)
    return {
        "success": True,
        "source": source,
        "target": target,
        "save_dir": str(out_dir),
        "apps": {k: len(v) for k, v in apps.items()},
        "tables": summary,
        "incomplete_tables": [
            r["table"] for r in summary if r.get("skipped") or r.get("complete") is False
        ],
    }


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
