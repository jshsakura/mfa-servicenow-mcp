"""get_dashboard_filter_choices: the filter's own call, read-only, never a silent empty list.

What the server does with the payload was measured on a live PDI (module
docstring); these pin the request shape and how each answer is reported.
"""

import json
from unittest.mock import MagicMock

from servicenow_mcp.tools import dashboard_filter_tools as tool
from servicenow_mcp.tools.dashboard_filter_tools import GetDashboardFilterChoicesParams as Params
from servicenow_mcp.tools.dashboard_filter_tools import (
    get_dashboard_filter_choices,
)
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig


def _config(kind=AuthType.BROWSER):
    auth = (
        AuthConfig(type=kind, basic=BasicAuthConfig(username="u", password="p"))
        if kind == AuthType.BASIC
        else AuthConfig(type=kind)
    )
    return ServerConfig(instance_url="https://test.service-now.com", auth=auth)


def _answer(available=0, unavailable=0, nxt=-1, error=None):
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "data": {
            "AppUnifilter_Query": {
                "getTableElements": {
                    "errorCode": error,
                    "isImpacted": False,
                    "nextRecordIdx": nxt,
                    "availableElements": [
                        {"id": f"a{i}", "label": f"A{i}"} for i in range(available)
                    ],
                    "unavailableElements": [
                        {"id": f"u{i}", "label": f"U{i}"} for i in range(unavailable)
                    ],
                }
            }
        }
    }
    return response


def _auth(*answers):
    auth = MagicMock()
    auth.make_request.side_effect = list(answers)
    return auth


def _sent(auth, call=0):
    return json.loads(auth.make_request.call_args_list[call].kwargs["json"]["variables"]["payload"])


def test_basic_auth_is_refused_before_any_request():
    auth = _auth()
    out = get_dashboard_filter_choices(_config(AuthType.BASIC), auth, Params(table="t", field="f"))
    assert out["error"] == "browser_auth_required"
    auth.make_request.assert_not_called()


def test_the_m2m_cascade_is_sent_in_the_page_shape():
    auth = _auth(_answer(available=2, unavailable=79))
    link = {"m2m_table": "link_tbl", "from_field": "parent", "to_field": "child", "values": ["p1"]}
    out = get_dashboard_filter_choices(
        _config(), auth, Params(table="t", field="sys_id", query="active=true", m2m=[link])
    )
    sent = _sent(auth)
    assert sent["m2mCascadingConfigList"] == [
        {"m2mTable": "link_tbl", "fromField": "parent", "toField": "child", "values": ["p1"]}
    ]
    assert sent["encodedQuery"] == "active=true"
    assert "useStartWithInSearch" not in sent  # measured: INVALID_ARGUMENT with an empty search
    assert out["available_count"] == 2 and out["unavailable_count"] == 79


def test_a_cut_page_says_so_and_names_the_next_offset():
    auth = _auth(_answer(available=30, nxt=30))
    out = get_dashboard_filter_choices(_config(), auth, Params(table="t", field="f", limit=30))
    assert out["next_offset"] == 30 and "this page only" in out["note"]


def test_count_only_reads_every_page():
    auth = _auth(_answer(2, 498, nxt=500), _answer(0, 21))
    out = get_dashboard_filter_choices(
        _config(), auth, Params(table="t", field="f", count_only=True)
    )
    assert out == {
        "success": True,
        "complete": True,
        "available_count": 2,
        "unavailable_count": 519,
        "pages": 2,
    }
    assert _sent(auth, 1)["nextRecordIdx"] == 500


def test_count_only_stops_at_the_cap_and_calls_it_a_lower_bound(monkeypatch):
    monkeypatch.setattr(tool, "COUNT_CAP", 600)
    auth = _auth(_answer(500, nxt=500), _answer(500, nxt=1000))
    out = get_dashboard_filter_choices(
        _config(), auth, Params(table="t", field="f", count_only=True)
    )
    assert out["complete"] is False and out["next_offset"] == 1000


def test_an_error_code_is_a_failure_not_an_empty_list():
    auth = _auth(_answer(error="INVALID_ARGUMENT"))
    out = get_dashboard_filter_choices(_config(), auth, Params(table="t", field="f"))
    assert out["success"] is False and out["error_code"] == "INVALID_ARGUMENT"
    assert "available" not in out


def test_a_graphql_error_is_reported():
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"data": None, "errors": [{"message": "Validation error"}]}
    out = get_dashboard_filter_choices(_config(), _auth(response), Params(table="t", field="f"))
    assert out["error"] == "filter_read_failed" and "says nothing" in out["message"]


def test_count_only_a_stalled_cursor_is_not_complete():
    auth = _auth(_answer(500, nxt=500), _answer(500, nxt=500))
    out = get_dashboard_filter_choices(
        _config(), auth, Params(table="t", field="f", count_only=True)
    )
    assert out["complete"] is False and out["available_count"] == 1000
