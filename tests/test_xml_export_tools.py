"""Tests for the export_record_xml tool.

Covers the payload -> <unload> transform, the correctness-critical no-double-
unescape rule, missing-record reporting, name/sys_id validation, the
HTML-login guard, and output_path vs default-dir placement. The live network
path is mocked: make_request returns a hand-built sys_update_version XML dump.
"""

import xml.etree.ElementTree as ET
from unittest.mock import MagicMock
from xml.sax.saxutils import escape

import pytest

from servicenow_mcp.tools.xml_export_tools import (
    ExportRecordXmlParams,
    _payload_to_inner,
    export_record_xml,
)
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig


@pytest.fixture()
def config() -> ServerConfig:
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="admin", password="password"),
        ),
    )


class FakeResp:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


def _payload(table: str, action_body: str) -> str:
    """A realistic sys_update_version payload (an XML doc as a string)."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<record_update table="{table}">'
        f'<{table} action="INSERT_OR_UPDATE">{action_body}</{table}>'
        "</record_update>"
    )


def _version_dump(rows: list[tuple[str, str]]) -> bytes:
    """Build the <xml> response the .do?XML endpoint returns: each row's payload
    is XML-escaped once, exactly as ServiceNow serializes it."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<xml>"]
    for name, payload in rows:
        parts.append(
            "<sys_update_version>"
            f"<name>{name}</name>"
            "<state>current</state>"
            f"<payload>{escape(payload)}</payload>"
            "</sys_update_version>"
        )
    parts.append("</xml>")
    return "".join(parts).encode("utf-8")


EMPTY_UNLOAD = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<unload unload_date="2026-12-08 08:23:02"/>\n'
)


def _auth(dump: bytes, status=200, headers=None, unload: bytes = EMPTY_UNLOAD) -> MagicMock:
    """sys_update_version_list.do?XML answers *dump*; <table>_list.do?UNL answers *unload*."""
    auth = MagicMock()

    def request(method, url, **kw):
        if "?UNL" in url:
            return FakeResp(200, unload)
        return FakeResp(status, dump, headers)

    auth.make_request.side_effect = request
    return auth


def _unload(table: str, rows: list[tuple[str, str]]) -> bytes:
    """What <table>_list.do?UNL answers, measured: one block per record."""
    blocks = "".join(
        f'<{table} action="INSERT_OR_UPDATE"><sys_id>{sid}</sys_id>{body}'
        f"<sys_updated_on>2026-12-08 03:40:26</sys_updated_on></{table}>\n"
        for sid, body in rows
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<unload unload_date="2026-12-08 08:22:35">\n{blocks}</unload>\n'
    ).encode("utf-8")


SID = "dddd1111eeee2222ffff3333aaaa4444"


# --- happy path -----------------------------------------------------------


def test_single_record_writes_importable_unload(config, tmp_path):
    dump = _version_dump([(f"sp_widget_{SID}", _payload("sp_widget", "<id>w1</id>"))])
    out = tmp_path / "w.xml"
    res = export_record_xml(
        config,
        _auth(dump),
        ExportRecordXmlParams(table="sp_widget", sys_ids=[SID], output_path=str(out)),
    )
    assert res["success"] and res["record_count"] == 1
    assert res["saved_path"] == str(out)
    root = ET.parse(out).getroot()
    assert root.tag == "unload"
    assert [c.tag for c in root] == ["sp_widget"]
    assert root[0].get("action") == "INSERT_OR_UPDATE"


def test_multi_table_single_file_preserves_order(config, tmp_path):
    n1, n2 = f"sp_widget_{SID}", "sys_script_" + "a" * 32
    dump = _version_dump(
        [
            (n2, _payload("sys_script", "<name>BR</name>")),  # returned out of order
            (n1, _payload("sp_widget", "<id>w1</id>")),
        ]
    )
    res = export_record_xml(
        config,
        _auth(dump),
        ExportRecordXmlParams(names=[n1, n2], output_dir=str(tmp_path)),
    )
    assert res["success"] and res["record_count"] == 2
    root = ET.parse(res["saved_path"]).getroot()
    # Output follows requested order (n1 then n2), not response order.
    assert [c.tag for c in root] == ["sp_widget", "sys_script"]


def test_default_path_uses_temp_dir(config, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dump = _version_dump([(f"sp_widget_{SID}", _payload("sp_widget", "<id>w1</id>"))])
    res = export_record_xml(
        config, _auth(dump), ExportRecordXmlParams(table="sp_widget", sys_ids=[SID])
    )
    assert res["success"]
    assert "/temp/test/xml/" in res["saved_path"].replace("\\", "/")


# --- correctness: no double unescape --------------------------------------


def test_payload_with_literal_entity_is_not_double_unescaped(config, tmp_path):
    # A field value that legitimately contains the text "&lt;b&gt;" — after the
    # response is decoded once, payload.text holds "&lt;b&gt;". A second unescape
    # would corrupt it into "<b>". The written file must preserve "&lt;b&gt;".
    body = "<title>&lt;b&gt;</title>"
    dump = _version_dump([(f"sp_widget_{SID}", _payload("sp_widget", body))])
    out = tmp_path / "e.xml"
    res = export_record_xml(
        config,
        _auth(dump),
        ExportRecordXmlParams(table="sp_widget", sys_ids=[SID], output_path=str(out)),
    )
    assert res["success"]
    title = ET.parse(out).getroot()[0].find("title").text
    assert title == "<b>"  # the ORIGINAL field text, intact (not "b")


# --- missing / empty ------------------------------------------------------


def test_missing_record_reported_not_silently_dropped(config, tmp_path):
    dump = _version_dump([(f"sp_widget_{SID}", _payload("sp_widget", "<id>w1</id>"))])
    other = "sp_widget_" + "b" * 32
    res = export_record_xml(
        config,
        _auth(dump),
        ExportRecordXmlParams(
            table="sp_widget", sys_ids=[SID, "b" * 32], output_path=str(tmp_path / "m.xml")
        ),
    )
    assert res["success"] and res["record_count"] == 1
    assert other in res["missing"]
    assert "warning" in res


def test_no_current_version_fails_clearly(config, tmp_path):
    res = export_record_xml(
        config,
        _auth(_version_dump([])),
        ExportRecordXmlParams(table="sp_widget", sys_ids=[SID]),
    )
    assert res["success"] is False
    assert res["missing"] == [f"sp_widget_{SID}"]


# --- validation -----------------------------------------------------------


def test_requires_something_to_export(config):
    res = export_record_xml(config, MagicMock(), ExportRecordXmlParams())
    assert res["success"] is False


def test_bad_sys_id_rejected(config):
    res = export_record_xml(
        config,
        MagicMock(),
        ExportRecordXmlParams(table="sp_widget", sys_ids=["../etc"]),
    )
    assert res["success"] is False


def test_bad_table_rejected(config):
    res = export_record_xml(
        config,
        MagicMock(),
        ExportRecordXmlParams(table="Bad Table!", sys_ids=[SID]),
    )
    assert res["success"] is False


# --- transport guards -----------------------------------------------------


def test_html_login_response_is_flagged(config):
    dump = b"<!DOCTYPE html><html><body>login</body></html>"
    res = export_record_xml(
        config,
        _auth(dump, headers={"Content-Type": "text/html"}),
        ExportRecordXmlParams(table="sp_widget", sys_ids=[SID]),
    )
    assert res["success"] is False
    assert "login" in res["message"].lower() or "html" in res["message"].lower()


def test_http_error_status_surfaced(config):
    res = export_record_xml(
        config,
        _auth(b"", status=500),
        ExportRecordXmlParams(table="sp_widget", sys_ids=[SID]),
    )
    assert res["success"] is False
    assert res["status_code"] == 500


# --- unit: transform ------------------------------------------------------


def test_payload_to_inner_strips_wrapper():
    inner = _payload_to_inner(_payload("sp_widget", "<id>x</id>"))
    assert inner == '<sp_widget action="INSERT_OR_UPDATE"><id>x</id></sp_widget>'


# --- batching: the instance refuses an export URL past ~8 KB (414) -----------


def _routing_auth(store: dict, fail_on_call: int = -1) -> MagicMock:
    """Answers each export GET with only the names that URL asked for."""
    from urllib.parse import parse_qs, urlparse

    auth = MagicMock()
    calls: list = []

    def make_request(method, url, timeout=None):
        calls.append(url)
        if len(calls) - 1 == fail_on_call:
            return FakeResp(500, b"")
        query = parse_qs(urlparse(url).query)["sysparm_query"][0]
        asked = query.split("nameIN", 1)[1].split(",")
        return FakeResp(200, _version_dump([(n, store[n]) for n in asked if n in store]))

    auth.make_request.side_effect = make_request
    auth.calls = calls
    return auth


def _many(n: int) -> dict:
    return {
        f"item_option_new_aaaa{i:028x}": _payload("item_option_new", f"<name>v{i}</name>")
        for i in range(n)
    }


def test_hundreds_of_names_are_split_under_the_url_limit_into_one_file(config, tmp_path):
    from servicenow_mcp.tools.xml_export_tools import _URL_BUDGET

    store = _many(400)
    auth = _routing_auth(store)
    out = tmp_path / "big.xml"

    res = export_record_xml(
        config, auth, ExportRecordXmlParams(names=list(store), output_path=str(out))
    )

    assert res["success"] and res["record_count"] == 400
    assert len(auth.calls) > 1
    assert all(len(u) <= _URL_BUDGET for u in auth.calls)
    root = ET.parse(out).getroot()
    assert root.tag == "unload" and len(root) == 400
    # Requested order survives the split.
    assert [el.findtext("name") for el in root][:3] == ["v0", "v1", "v2"]


def test_a_failed_batch_fails_the_export_never_a_partial_file(config, tmp_path):
    store = _many(400)
    out = tmp_path / "big.xml"

    res = export_record_xml(
        config,
        _routing_auth(store, fail_on_call=1),
        ExportRecordXmlParams(names=list(store), output_path=str(out)),
    )

    assert res["success"] is False
    assert "batch" in res["message"]
    assert not out.exists()


# --- records update sets do not track ---------------------------------------
# Measured: m2m_connected_content (a topic's item links) has no sys_update_version,
# so the export reported all 28 links missing and the user was sent to the UI.

M2M = "m2m_connected_content"
LINK_A = "aaaa1111bbbb2222cccc3333dddd0061"
LINK_B = "aaaa1111bbbb2222cccc3333dddd0062"


def test_a_record_with_no_version_is_taken_from_its_own_table(config, tmp_path):
    dump = _version_dump([(f"sp_widget_{SID}", _payload("sp_widget", "<id>w1</id>"))])
    # A field named like the table must not cut a block short.
    unload = _unload(
        M2M, [(LINK_A, f"<{M2M}>inner</{M2M}><topic>t1</topic>"), (LINK_B, "<topic>t2</topic>")]
    )
    out = tmp_path / "mixed.xml"
    res = export_record_xml(
        config,
        _auth(dump, unload=unload),
        ExportRecordXmlParams(
            names=[f"sp_widget_{SID}", f"{M2M}_{LINK_A}", f"{M2M}_{LINK_B}"],
            output_path=str(out),
        ),
    )
    assert res["success"] and res["record_count"] == 3 and "missing" not in res
    assert res["from_live_records"]["names"] == [f"{M2M}_{LINK_A}", f"{M2M}_{LINK_B}"]
    root = ET.fromstring(out.read_bytes())
    assert [child.tag for child in root] == ["sp_widget", M2M, M2M]
    assert [c.findtext("sys_id") for c in root if c.tag == M2M] == [LINK_A, LINK_B]
    assert all(c.get("action") == "INSERT_OR_UPDATE" for c in root)


def test_the_record_read_sends_only_an_id_filter(config, tmp_path):
    auth = _auth(_version_dump([]), unload=_unload(M2M, [(LINK_A, "")]))
    export_record_xml(
        config,
        auth,
        ExportRecordXmlParams(names=[f"{M2M}_{LINK_A}"], output_path=str(tmp_path / "x.xml")),
    )
    urls = [c.args[1] for c in auth.make_request.call_args_list if "?UNL" in c.args[1]]
    assert urls == [
        f"https://test.service-now.com/{M2M}_list.do?UNL&sysparm_query=sys_idIN{LINK_A}"
    ]


def test_rows_nobody_asked_for_refuse_the_whole_export(config, tmp_path):
    # Measured: a condition the server cannot parse is dropped and the whole table
    # comes back. A file of rows nobody named must never be written.
    unload = _unload(M2M, [(LINK_A, ""), (LINK_B, "")])
    out = tmp_path / "x.xml"
    res = export_record_xml(
        config,
        _auth(_version_dump([]), unload=unload),
        ExportRecordXmlParams(names=[f"{M2M}_{LINK_A}"], output_path=str(out)),
    )
    assert res["success"] is False and "not asked for" in res["message"]
    assert not out.exists()


def test_a_record_found_nowhere_is_still_missing(config, tmp_path):
    res = export_record_xml(
        config,
        _auth(_version_dump([]), unload=_unload(M2M, [(LINK_A, "")])),
        ExportRecordXmlParams(
            names=[f"{M2M}_{LINK_A}", f"{M2M}_{LINK_B}"], output_path=str(tmp_path / "x.xml")
        ),
    )
    assert res["success"] and res["record_count"] == 1
    assert res["missing"] == [f"{M2M}_{LINK_B}"]
    assert "neither as a current version nor as a live record" in res["warning"]
