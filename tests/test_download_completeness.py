"""<table>/_download.json: what a download proves it covered.

A record missing locally is "absent on the server" only when the table was read
completely under the same query. capped=false never said that: a pager that
stopped on a short page read 19 of 618 records and still reported capped=false.
"""

import json
from unittest.mock import MagicMock, patch

from servicenow_mcp.tools.source_tools import _download_source_types
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig


def _config() -> ServerConfig:
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="test_user", password="test_password"),
        ),
    )


def _rows(n):
    return [
        {
            "sys_id": f"{i:04d}aaaa1111bbbb2222cccc3333dddd"[:32],
            "name": f"Job{i}",
            "script": "gs.info(1);",
            "sys_updated_on": "2026-01-01 00:00:00",
        }
        for i in range(n)
    ]


_SUBSET_QUERY = {"scheduled_job": "sys_idINaaaa1111bbbb2222cccc3333dddd4444"}


def _run(tmp_path, rows, count, subset=False):
    with (
        patch("servicenow_mcp.tools.source_tools.sn_query_all", return_value=rows),
        patch("servicenow_mcp.tools.source_tools.sn_count", side_effect=count) as counted,
    ):
        result = _download_source_types(
            _config(),
            MagicMock(),
            scope="global",
            source_types=["scheduled_job"],
            scope_root=tmp_path,
            root=tmp_path,
            subset=subset,
            extra_query=_SUBSET_QUERY if subset else None,
        )
    saved = json.loads((tmp_path / "sysauto_script" / "_download.json").read_text())
    return result, saved["last_subset" if subset else "full"], counted


def test_full_read_is_recorded_complete_with_its_query(tmp_path):
    result, record, counted = _run(tmp_path, _rows(3), lambda *a, **k: 3)

    assert record["query"] == "sys_scope.scope=global"
    assert counted.call_args.args[2:] == ("sysauto_script", "sys_scope.scope=global")
    assert (record["server_total"], record["records_read"], record["complete"]) == (3, 3, True)
    tr = result["type_results"]["scheduled_job"]
    assert (tr["server_total"], tr["complete"]) == (3, True)


def test_fewer_read_than_the_server_counts_is_incomplete_and_said(tmp_path):
    result, record, _ = _run(tmp_path, _rows(19), lambda *a, **k: 618)

    assert record["complete"] is False
    assert record["capped"] is False
    assert (record["server_total"], record["records_read"]) == (618, 19)
    assert result["type_results"]["scheduled_job"]["complete"] is False
    assert any("INCOMPLETE" in w and "618" in w for w in result["warnings"])


def test_an_unread_count_is_never_complete(tmp_path):
    def boom(*_a, **_k):
        raise RuntimeError("502")

    result, record, _ = _run(tmp_path, _rows(3), boom)

    assert record["server_total"] is None
    assert record["complete"] is False
    assert "502" in record["server_total_error"]
    assert any("UNVERIFIED" in w for w in result["warnings"])


def test_an_empty_result_is_complete_only_when_the_server_counts_zero(tmp_path):
    _, record, _ = _run(tmp_path, [], lambda *a, **k: 0)
    assert record["complete"] is True

    _, record, _ = _run(tmp_path, [], lambda *a, **k: 5)
    assert record["complete"] is False


def test_a_subset_run_never_overwrites_the_full_record(tmp_path):
    _run(tmp_path, _rows(3), lambda *a, **k: 3)
    with patch("servicenow_mcp.tools.source_tools._scope_name_clashes", return_value={}):
        _run(tmp_path, _rows(1), lambda *a, **k: 1, subset=True)

    saved = json.loads((tmp_path / "sysauto_script" / "_download.json").read_text())
    assert saved["full"]["query"] == "sys_scope.scope=global"
    assert (saved["full"]["records_read"], saved["full"]["complete"]) == (3, True)
    assert saved["last_subset"]["query"].endswith("sys_idINaaaa1111bbbb2222cccc3333dddd4444")
