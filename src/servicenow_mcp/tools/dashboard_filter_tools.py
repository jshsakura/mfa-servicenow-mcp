"""What a Platform Analytics dashboard filter offers, read the way the page reads it.

A filter's saved settings can look right and pass every record check while the
filter still does not narrow on screen (measured: a Project -> BizType cascade).
Re-running the saved condition with sn_query cannot see that; only the call the
filter itself makes can. This is that call, and only that call: one fixed
GraphQL query (``AppUnifilter_Query.getTableElements``, operation
``parFilterDataProvider``), never free GraphQL, so it stays a read.

Measured on a PDI: sys_user_group by sys_id offers 81; with an m2m cascade over
sys_user_grmember for one user it offers that user's 2 and greys out 79. A dict
for ``fieldValues`` fails with FAILED_TO_PARSE_ARGUMENT, so it is not offered
until its shape is measured; ``useStartWithInSearch: false`` with an empty search
answers INVALID_ARGUMENT, so it is not sent. A choice field returns all its
choices whatever the page size.

GraphQL is a session endpoint, so this needs browser auth (CLAUDE.md, Auth
Separation): basic/OAuth sessions are refused before any request.
"""

import json
import logging
from typing import Any, Dict, List

from pydantic import BaseModel, Field

from ..auth.auth_manager import AuthManager
from ..utils.config import AuthType, ServerConfig
from ..utils.registry import register_tool

logger = logging.getLogger(__name__)

_QUERY = (
    "query parFilterDataProvider($payload: String!) { AppUnifilter_Query { "
    "getTableElements(payload: $payload) { errorCode isImpacted nextRecordIdx "
    "availableElements { label id: value } unavailableElements { label id: value } } } }"
)
MAX_PAGE = 500
# count_only reads pages until the end or this many values, whichever is first.
COUNT_CAP = 5000


class M2mCascade(BaseModel):
    m2m_table: str = Field(..., description="Link table, e.g. sys_user_grmember")
    from_field: str = Field(..., description="Link column holding the parent value")
    to_field: str = Field(..., description="Link column pointing at this filter's table")
    values: List[str] = Field(..., description="Parent sys_ids selected in the parent filter")


class GetDashboardFilterChoicesParams(BaseModel):
    table: str = Field(..., description="Table the filter lists")
    field: str = Field(..., description="Field whose values the filter offers (sys_id for records)")
    query: str = Field(default="", description="Encoded query the filter applies")
    search: str = Field(default="", description="Typed search text")
    m2m: List[M2mCascade] = Field(
        default_factory=list, description="Cascade from a parent filter via a link table"
    )
    offset: int = Field(default=0, description="Start index; page with next_offset")
    limit: int = Field(default=100, description=f"Values per page (max {MAX_PAGE})")
    count_only: bool = Field(
        default=False, description=f"Counts only, reading every page (up to {COUNT_CAP})"
    )


def _payload(params: GetDashboardFilterChoicesParams, offset: int, limit: int) -> str:
    return json.dumps(
        {
            "table": params.table,
            "field": params.field,
            "encodedQuery": params.query or "",
            "search": params.search or "",
            "nextRecordIdx": offset,
            "maxNbRecords": limit,
            "excludedChoiceValues": [],
            "m2mCascadingConfigList": [
                {
                    "m2mTable": link.m2m_table,
                    "fromField": link.from_field,
                    "toField": link.to_field,
                    "values": list(link.values),
                }
                for link in params.m2m
            ],
            "choiceCascadingConfigList": [],
        }
    )


def _page(config: ServerConfig, auth_manager: AuthManager, payload: str) -> Dict[str, Any]:
    """One getTableElements answer, or raise with what the server said."""
    response = auth_manager.make_request(
        "POST",
        f"{config.instance_url}/api/now/graphql",
        json={
            "operationName": "parFilterDataProvider",
            "query": _QUERY,
            "variables": {"payload": payload},
        },
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=config.timeout,
    )
    response.raise_for_status()
    body = response.json() or {}
    if body.get("errors"):
        raise ValueError(str(body["errors"][0].get("message") or body["errors"])[:300])
    answer = ((body.get("data") or {}).get("AppUnifilter_Query") or {}).get("getTableElements")
    if not isinstance(answer, dict):
        raise ValueError("The server answered without getTableElements.")
    return answer


def _elements(items: Any) -> List[Dict[str, str]]:
    return [
        {"id": str(item.get("id") or ""), "label": str(item.get("label") or "")}
        for item in items or []
        if isinstance(item, dict)
    ]


@register_tool(
    name="get_dashboard_filter_choices",
    params=GetDashboardFilterChoicesParams,
    description="Values a Platform Analytics dashboard filter offers (available/greyed), incl. m2m cascade. Read-only.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def get_dashboard_filter_choices(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: GetDashboardFilterChoicesParams,
) -> Dict[str, Any]:
    if config.auth.type != AuthType.BROWSER:
        return {
            "success": False,
            "error": "browser_auth_required",
            "message": "Dashboard filters are read through the UI's GraphQL endpoint, which "
            "needs a browser session. Nothing was sent.",
        }
    limit = max(1, min(int(params.limit or 100), MAX_PAGE))
    offset = max(0, int(params.offset or 0))
    try:
        if not params.count_only:
            answer = _page(config, auth_manager, _payload(params, offset, limit))
            if answer.get("errorCode"):
                return {
                    "success": False,
                    "error_code": answer["errorCode"],
                    "message": "The filter service refused the request; nothing was listed.",
                }
            available = _elements(answer.get("availableElements"))
            unavailable = _elements(answer.get("unavailableElements"))
            nxt = answer.get("nextRecordIdx")
            out: Dict[str, Any] = {
                "success": True,
                "available_count": len(available),
                "unavailable_count": len(unavailable),
                "available": available,
                "unavailable": unavailable,
            }
            if isinstance(nxt, int) and nxt >= 0:
                out["next_offset"] = nxt
                out["note"] = "More values exist; counts are for this page only."
            if limit != params.limit:
                out["limit"] = limit
            return out

        # count_only: every page, so the totals cover the whole list or say not.
        available_total = unavailable_total = 0
        position, pages = offset, 0
        while True:
            answer = _page(config, auth_manager, _payload(params, position, MAX_PAGE))
            pages += 1
            if answer.get("errorCode"):
                return {
                    "success": False,
                    "error_code": answer["errorCode"],
                    "message": f"The filter service refused page {pages}; no total is claimed.",
                }
            available_total += len(answer.get("availableElements") or [])
            unavailable_total += len(answer.get("unavailableElements") or [])
            nxt = answer.get("nextRecordIdx")
            if not isinstance(nxt, int) or nxt < 0:
                break
            if nxt <= position:
                # A cursor that does not advance is not an end: no total is claimed.
                return {
                    "success": True,
                    "complete": False,
                    "available_count": available_total,
                    "unavailable_count": unavailable_total,
                    "note": f"Paging stalled at {nxt}; these are lower bounds.",
                }
            if available_total + unavailable_total >= COUNT_CAP:
                return {
                    "success": True,
                    "complete": False,
                    "available_count": available_total,
                    "unavailable_count": unavailable_total,
                    "next_offset": nxt,
                    "note": f"Stopped at {COUNT_CAP} values; these are lower bounds.",
                }
            position = nxt
        return {
            "success": True,
            "complete": True,
            "available_count": available_total,
            "unavailable_count": unavailable_total,
            "pages": pages,
        }
    except Exception as exc:  # noqa: BLE001 - reported, never a silent empty list
        logger.debug("Dashboard filter read failed: %s", exc)
        return {
            "success": False,
            "error": "filter_read_failed",
            "message": f"Could not read the filter's values: {str(exc)[:300]}. "
            "This says nothing about what the filter offers.",
        }
