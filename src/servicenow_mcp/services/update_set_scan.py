"""Run the platform's Update Set Scan before a set is completed, and read its verdict.

Why it lives in the tool: the check was a step the caller had to remember, and
it was missed — sets were completed that had never been scanned. A rule the
model must recall is not a rule. So commit runs the scan itself and completes
only on a clean result.

What runs is the form's own "Scan Update Set" button: a GlideAjax call to
``ScanAjaxProcessor.executeUpdateSetScan`` (read live from sys_ui_action /
sys_script_include), which starts ``sn_instance_scan.ScanInstance()
.triggerUpdateSetScan(set)`` and answers ``{status, progressId}``. The progress
id is a ``sys_execution_tracker``; the result is the ``scan_result`` whose
``progress_id`` is that id, and its ``scan_finding`` rows are the findings.

Clean is PROVED, not assumed: ``clean`` is True only when the tracker finished,
the result row was read and its state is complete, and the unmuted finding
count came back zero. Anything else — no browser session, the processor
refused, the scan still running at the deadline, a result that could not be
read — is ``clean: False`` with ``why``, never a pass.
"""

from __future__ import annotations

import json
import logging
import re
import time
from html import unescape
from typing import Any, Callable, Dict, List, Optional

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.sn_api import invalidate_query_cache, sn_query_page
from servicenow_mcp.utils.config import AuthType, ServerConfig

logger = logging.getLogger(__name__)

PROCESSOR = "ScanAjaxProcessor"
METHOD = "executeUpdateSetScan"
DEADLINE_S = 180.0
POLL_S = 3.0
MAX_FINDINGS_SHOWN = 15
# sys_execution_tracker.state
_TRACKER_DONE = {"2": "successful", "3": "failed", "4": "cancelled"}
_ANSWER = re.compile(r'\banswer="([^"]*)"', re.DOTALL)


def _answer_of(body: str) -> Optional[Dict[str, Any]]:
    """The processor's JSON from a GlideAjax ``<xml answer="..."/>`` reply."""
    match = _ANSWER.search(body or "")
    if not match:
        return None
    try:
        parsed = json.loads(unescape(match.group(1)))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _trigger(config: ServerConfig, auth_manager: AuthManager, set_id: str) -> Dict[str, Any]:
    """Start the scan the way the button's GlideAjax call does.

    GET, measured: the same call as a form POST answered 200 with an empty body
    and started nothing (the same as procurement.py found for its processor).
    """
    response = auth_manager.make_request(
        "GET",
        f"{config.instance_url}/xmlhttp.do",
        params={"sysparm_processor": PROCESSOR, "sysparm_name": METHOD, "sysparm_sys_id": set_id},
        headers=auth_manager.get_headers(),
        timeout=config.timeout,
    )
    response.raise_for_status()
    answer = _answer_of(response.text)
    if answer is None:
        head = re.sub(r"\s+", " ", response.text or "")[:160] or "(empty body)"
        return {"why": f"the scan processor gave no answer (HTTP {response.status_code}): {head}"}
    if str(answer.get("status")) != "0" or not answer.get("progressId"):
        return {"why": f"the scan did not start: {answer.get('message') or answer}"}
    return {"progress_id": str(answer["progressId"])}


def _read(
    config: ServerConfig, auth_manager: AuthManager, table: str, query: str, fields: str, limit: int
) -> tuple:
    invalidate_query_cache(table=table)
    return sn_query_page(
        config,
        auth_manager,
        table=table,
        query=query,
        fields=fields,
        limit=limit,
        offset=0,
        display_value=False,
        fail_silently=False,
    )


def _value(cell: Any) -> str:
    if isinstance(cell, dict):
        return str(cell.get("display_value") or cell.get("value") or "")
    return str(cell or "")


def _wait(
    config: ServerConfig,
    auth_manager: AuthManager,
    progress_id: str,
    deadline_s: float,
    sleep: Callable[[float], None],
) -> Dict[str, Any]:
    end = time.monotonic() + deadline_s
    last: Dict[str, Any] = {}
    while True:
        rows, _ = _read(
            config,
            auth_manager,
            "sys_execution_tracker",
            f"sys_id={progress_id}",
            "state,percent_complete,message",
            1,
        )
        if rows:
            last = rows[0]
            state = _value(last.get("state"))
            if state in _TRACKER_DONE:
                return {"tracker": _TRACKER_DONE[state], "message": _value(last.get("message"))}
        if time.monotonic() >= end:
            return {
                "tracker": "still running" if rows else "unread",
                "percent": _value(last.get("percent_complete")),
            }
        sleep(POLL_S)


def scan_update_set(
    config: ServerConfig,
    auth_manager: AuthManager,
    set_id: str,
    *,
    deadline_s: float = DEADLINE_S,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Run the Update Set Scan on *set_id*; return what was proved."""
    if config.auth.type != AuthType.BROWSER:
        return {
            "ran": False,
            "clean": False,
            "why": "the scan is started through the UI's session endpoint, which needs "
            "browser auth; this profile signs in another way",
        }
    try:
        started = _trigger(config, auth_manager, set_id)
    except Exception as exc:  # noqa: BLE001 - reported, never read as clean
        return {"ran": False, "clean": False, "why": f"the scan could not be started: {exc}"}
    if "why" in started:
        return {"ran": False, "clean": False, **started}
    progress_id = started["progress_id"]
    out: Dict[str, Any] = {"ran": True, "clean": False, "progress_id": progress_id}

    try:
        waited = _wait(config, auth_manager, progress_id, deadline_s, sleep)
        out["tracker"] = waited["tracker"]
        if waited["tracker"] != "successful":
            out["why"] = (
                f"the scan is {waited['tracker']}"
                + (f" ({waited['percent']}%)" if waited.get("percent") else "")
                + (f": {waited['message']}" if waited.get("message") else "")
            )
            return out
        rows, _ = _read(
            config,
            auth_manager,
            "scan_result",
            f"progress_id={progress_id}",
            "sys_id,number,state,finding_count,message",
            1,
        )
        if not rows:
            out["why"] = "the scan finished but its scan_result was not returned"
            return out
        result = rows[0]
        out["result"] = {
            "sys_id": _value(result.get("sys_id")),
            "number": _value(result.get("number")),
            "state": _value(result.get("state")),
        }
        if out["result"]["state"] != "complete":
            out["why"] = f"the scan result is '{out['result']['state']}', not complete" + (
                f": {_value(result.get('message'))}" if result.get("message") else ""
            )
            return out
        findings, total = _read(
            config,
            auth_manager,
            "scan_finding",
            f"result={out['result']['sys_id']}^muted=false",
            "check.name,check.priority,check.category,source_table,source,finding_details",
            MAX_FINDINGS_SHOWN,
        )
    except Exception as exc:  # noqa: BLE001
        out["why"] = f"the scan's outcome could not be read: {exc}"
        return out

    if total is None and len(findings) >= MAX_FINDINGS_SHOWN:
        out["why"] = "the finding count was not returned, so the findings are not all known"
        out["findings"] = [_finding(row) for row in findings]
        return out
    count = total if total is not None else len(findings)
    out["unmuted_findings"] = count
    if count:
        out["findings"] = [_finding(row) for row in findings]
        if count > len(findings):
            out["findings_omitted"] = count - len(findings)
        return out
    out["clean"] = True
    return out


def _finding(row: Dict[str, Any]) -> Dict[str, Any]:
    entry = {
        "check": _value(row.get("check.name")),
        "priority": _value(row.get("check.priority")),
        "category": _value(row.get("check.category")),
        "source": f"{_value(row.get('source_table'))}:{_value(row.get('source'))}",
    }
    details = _value(row.get("finding_details"))
    if details:
        entry["details"] = details[:200]
    return entry


def describe(scan: Dict[str, Any]) -> str:
    """One sentence a caller can repeat to the user."""
    if scan.get("clean"):
        number = (scan.get("result") or {}).get("number")
        return f"Update Set Scan {number or ''} passed: no unmuted findings.".replace("  ", " ")
    if scan.get("unmuted_findings"):
        return (
            f"Update Set Scan found {scan['unmuted_findings']} unmuted finding(s). Fix them "
            "(or mute the ones the user accepts) and commit again."
        )
    return f"Update Set Scan did not prove the set clean: {scan.get('why') or 'unknown'}."


__all__: List[str] = ["describe", "scan_update_set"]
