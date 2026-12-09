"""Tests for the deploy-XML origin ledger and verify_deployment_xml.

The failure these pin: an ``<unload>`` assembled by hand from day-old local
copies was shipped as if it were a live export. Nothing could tell it apart from
a real one, importing it would have reverted two developers' same-day work, and
the import never happened yet was recorded as deployed.

So the invariants under test are: an export issues an origin certificate; a file
without one is refused before any network call; a live record that moved AFTER
the export reads as ``live_newer`` and blocks the import; and a postflight that
does not match says so instead of confirming.
"""

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock
from xml.sax.saxutils import escape

import pytest

from servicenow_mcp.tools.deploy_verify_tools import (
    DIFFERS,
    LIVE_NEWER,
    MATCH,
    MISSING,
    SUPERSEDED,
    UNKNOWN,
    VerifyDeploymentXmlParams,
    verify_deployment_xml,
)
from servicenow_mcp.tools.xml_export_tools import (
    ExportRecordXmlParams,
    _record_stamp,
    export_record_xml,
)
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig
from servicenow_mcp.utils.deploy_ledger import (
    ALTERED,
    INTACT,
    UNCHECKED,
    check_file_integrity,
    is_confirmed_applied,
    pending_exports,
    read_origin,
    record_xml_dir,
    sidecar_path_for,
    write_origin,
)

SID = "dddd1111eeee2222ffff3333aaaa4444"
SID2 = "a" * 32
XML_VERSION = "2026-07-28 12:35:13"
LIVE_VERSION = "2026-07-29 09:05:23"


@pytest.fixture(autouse=True)
def _hermetic_cwd(tmp_path, monkeypatch):
    """pending_exports() falls back to ./temp/*/xml for pre-registry exports, so
    without this the repo's own temp/ leaks into every scan assertion."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture()
def config() -> ServerConfig:
    return ServerConfig(
        instance_url="https://dev12345.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="admin", password="password"),
        ),
    )


@pytest.fixture()
def live(monkeypatch):
    """Rows the mocked live read returns, keyed by table. Mutate in the test."""
    rows_by_table: dict = {}

    def fake_query_page(config, auth_manager, *, table, **kwargs):
        return list(rows_by_table.get(table, [])), None

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)
    return rows_by_table


def _block(table, sys_id, *, updated_on=XML_VERSION, mod_count="5", **fields) -> str:
    body = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in fields.items())
    return (
        f'<{table} action="INSERT_OR_UPDATE">'
        f"<sys_id>{sys_id}</sys_id>"
        f"<sys_updated_on>{updated_on}</sys_updated_on>"
        f"<sys_updated_by>exporter</sys_updated_by>"
        f"<sys_mod_count>{mod_count}</sys_mod_count>"
        f"{body}"
        f"</{table}>"
    )


# Blocks each test wrote, so its certificate is built by the REAL stamp encoder
# over the real bytes — a hand-written certificate is a fixture that drifts from
# its producer (it carried no payload_sha, which nothing used to read).
_WRITTEN: dict = {}


def _write_unload(path, *blocks):
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<unload unload_date="2026-07-29 08:49:00">\n'
        + "\n".join(blocks)
        + "\n</unload>\n",
        encoding="utf-8",
    )
    _WRITTEN[str(path)] = list(blocks)
    return path


def _certify(path, records=None, source_instance="dev12345"):
    if records is None:
        records = [
            _record_stamp(f"block_{i}", block)
            for i, block in enumerate(_WRITTEN.get(str(path), []))
        ]
    write_origin(
        path,
        source_instance=source_instance,
        source_instance_url=f"https://{source_instance}.service-now.com",
        records=records,
    )
    return path


def _verify(config, path, **kw):
    return verify_deployment_xml(
        config, MagicMock(), VerifyDeploymentXmlParams(xml_path=str(path), **kw)
    )


# --- the export issues a certificate --------------------------------------


class FakeResp:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.content = content
        self.headers: dict[str, str] = {}


def _version_dump(name: str, inner: str) -> bytes:
    payload = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<record_update table="sys_script">{inner}</record_update>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><xml><sys_update_version>'
        f"<name>{name}</name><state>current</state>"
        f"<payload>{escape(payload)}</payload>"
        "</sys_update_version></xml>"
    ).encode("utf-8")


def test_export_issues_origin_certificate_with_live_stamps(config, tmp_path):
    inner = _block("sys_script", SID, updated_on=XML_VERSION, mod_count="97", script="gs.log(1)")
    auth = MagicMock()
    auth.make_request.return_value = FakeResp(_version_dump(f"sys_script_{SID}", inner))
    out = tmp_path / "01_br.xml"

    res = export_record_xml(
        config,
        auth,
        ExportRecordXmlParams(table="sys_script", sys_ids=[SID], output_path=str(out)),
    )

    assert res["success"]
    assert res["origin_certificate"] == str(sidecar_path_for(out))
    doc = read_origin(out)
    assert doc is not None
    assert doc["source_instance"] == "dev12345"
    stamp = doc["records"][0]
    # Table and sys_id come from the parsed block, not from splitting the name.
    assert stamp["table"] == "sys_script"
    assert stamp["sys_id"] == SID
    assert stamp["sys_updated_on"] == XML_VERSION
    assert stamp["sys_mod_count"] == "97"
    assert stamp["payload_sha"]


def test_export_records_its_dir_so_health_can_find_it(config, tmp_path):
    inner = _block("sys_script", SID, script="gs.log(1)")
    auth = MagicMock()
    auth.make_request.return_value = FakeResp(_version_dump(f"sys_script_{SID}", inner))

    export_record_xml(
        config,
        auth,
        ExportRecordXmlParams(table="sys_script", sys_ids=[SID], output_dir=str(tmp_path)),
    )

    pending = pending_exports()
    assert pending["unconfirmed_exports"] == 1
    assert "verify_deployment_xml" in pending["next"]


# --- origin is checked before the network ---------------------------------


def test_unanchored_xml_is_refused(config, tmp_path, live):
    path = _write_unload(tmp_path / "hand_built.xml", _block("sys_script", SID, script="x"))

    res = _verify(config, path)

    assert res["success"] is False
    assert res["verdict"] == "unanchored"
    assert "export_record_xml" in res["message"]
    # Refused BEFORE any live read — nothing was fetched.
    assert not live


def test_allow_unanchored_is_a_second_approval_not_a_wall(config, tmp_path, live):
    path = _write_unload(tmp_path / "hand_built.xml", _block("sys_script", SID, script="x"))
    live["sys_script"] = [
        {"sys_id": SID, "script": "x", "sys_updated_on": XML_VERSION, "sys_updated_by": "me"}
    ]

    res = _verify(config, path, allow_unanchored=True)

    assert res["success"] is True
    assert res["origin_unverified"] is True
    assert "not provably a live export" in res["origin_warning"]
    assert res["counts"] == {MATCH: 1}


def test_malformed_certificate_reads_as_unanchored(config, tmp_path, live):
    path = _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x"))
    sidecar_path_for(path).write_text("{not json", encoding="utf-8")

    res = _verify(config, path)

    assert res["verdict"] == "unanchored"


def test_foreign_certificate_reads_as_unanchored(config, tmp_path, live):
    """A sidecar this tool did not issue proves nothing."""
    path = _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x"))
    sidecar_path_for(path).write_text(json.dumps({"origin": "hand", "records": []}), "utf-8")

    res = _verify(config, path)

    assert res["verdict"] == "unanchored"


# --- preflight: the check that was missing --------------------------------


def test_preflight_blocks_when_live_moved_after_the_export(config, tmp_path, live):
    """The incident: XML captured 07-28, someone edited the record 07-29."""
    path = _certify(
        _write_unload(tmp_path / "01_oir.xml", _block("sys_script", SID, script="OLD BODY"))
    )
    live["sys_script"] = [
        {
            "sys_id": SID,
            "script": "NEW BODY from bob",
            "sys_updated_on": LIVE_VERSION,
            "sys_updated_by": "bob",
            "sys_mod_count": "97",
        }
    ]

    res = _verify(config, path)

    assert res["success"] is True
    assert res["deployable"] is False
    record = res["records"][0]
    assert record["verdict"] == LIVE_NEWER
    assert record["live_updated_by"] == "bob"
    assert record["xml_version"] == XML_VERSION
    assert record["live_version"] == LIVE_VERSION
    assert record["differing_fields"] == ["script"]
    assert "DO NOT IMPORT" in res["message"]


def test_preflight_match_is_deployable(config, tmp_path, live):
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="SAME BODY"))
    )
    live["sys_script"] = [{"sys_id": SID, "script": "SAME BODY", "sys_updated_on": XML_VERSION}]

    res = _verify(config, path)

    assert res["deployable"] is True
    assert res["counts"] == {MATCH: 1}


def test_older_live_record_differs_but_does_not_block(config, tmp_path, live):
    """A target that lags is normal — only a live record NEWER than the export
    means the import would revert work."""
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="NEW")))
    live["sys_script"] = [{"sys_id": SID, "script": "OLD", "sys_updated_on": "2026-07-01 00:00:00"}]

    res = _verify(config, path)

    assert res["records"][0]["verdict"] == DIFFERS
    assert res["deployable"] is True


def test_volatile_fields_alone_are_not_a_difference(config, tmp_path, live):
    """Audit stamps and update bookkeeping always differ; content is what counts."""
    path = _certify(
        _write_unload(
            tmp_path / "d.xml",
            _block("sys_script", SID, mod_count="5", script="BODY", sys_package="pkg_a"),
        )
    )
    live["sys_script"] = [
        {
            "sys_id": SID,
            "script": "BODY",
            "sys_package": "pkg_b",  # per-instance packaging, excluded
            "sys_updated_on": LIVE_VERSION,  # newer, but content matches
            "sys_mod_count": "412",
        }
    ]

    res = _verify(config, path)

    assert res["records"][0]["verdict"] == MATCH
    assert res["deployable"] is True


def test_line_endings_and_boolean_spellings_are_not_differences(config, tmp_path, live):
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="a\r\nb", active="true"))
    )
    live["sys_script"] = [
        {"sys_id": SID, "script": "a\nb", "active": "1", "sys_updated_on": XML_VERSION}
    ]

    res = _verify(config, path)

    assert res["records"][0]["verdict"] == MATCH


def test_a_field_that_differs_only_by_bare_crs_matches_and_says_so(config, tmp_path, live):
    # Measured live: ServiceNow drops CR from the update payload, so the widget
    # editor's default skeleton "{\\r  \\r}" exports as "{  }".
    path = _certify(
        _write_unload(
            tmp_path / "d.xml", _block("sp_widget", SID, link="function link() {  }", css="a")
        )
    )
    live["sp_widget"] = [
        {
            "sys_id": SID,
            "link": "function link() {\r  \r}",
            "css": "a",
            "sys_updated_on": XML_VERSION,
        }
    ]

    res = _verify(config, path)

    record = res["records"][0]
    assert record["verdict"] == MATCH
    assert record["cr_only_fields"] == ["link"]
    assert "carriage returns" in record["cr_only_note"]
    assert res["deployable"] is True


def test_a_cr_difference_does_not_hide_a_real_one(config, tmp_path, live):
    path = _certify(
        _write_unload(
            tmp_path / "d.xml", _block("sp_widget", SID, link="function link() {  }", css="a")
        )
    )
    live["sp_widget"] = [
        {
            "sys_id": SID,
            "link": "function link() {\r  x\r}",
            "css": "a",
            "sys_updated_on": XML_VERSION,
        }
    ]

    res = _verify(config, path)

    record = res["records"][0]
    assert record["verdict"] == DIFFERS
    assert record["differing_fields"] == ["link"]
    assert "cr_only_fields" not in record


def test_record_absent_on_this_instance(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))
    live["sys_script"] = []

    res = _verify(config, path)

    assert res["records"][0]["verdict"] == MISSING
    assert res["counts"] == {MISSING: 1}


# --- postflight: did it actually land? ------------------------------------


def test_postflight_refuses_to_confirm_an_import_that_did_not_happen(config, tmp_path, live):
    """The other half of the incident: recorded as deployed, never imported."""
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="FIXED")))
    live["sys_script"] = [
        {"sys_id": SID, "script": "UNFIXED", "sys_updated_on": "2026-07-01 00:00:00"}
    ]

    res = _verify(config, path, mode="postflight")

    assert res["applied"] == 0
    assert res["not_applied"] == 1
    assert "NOT fully applied" in res["message"]
    assert "do not record this deployment as done" in res["message"].lower()
    # A failed landing must NOT clear the pending flag.
    assert not is_confirmed_applied(read_origin(path))


def test_postflight_applied_records_the_landing_and_clears_health(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="FIXED")))
    record_xml_dir(tmp_path)
    live["sys_script"] = [{"sys_id": SID, "script": "FIXED", "sys_updated_on": LIVE_VERSION}]
    assert pending_exports()["unconfirmed_exports"] == 1

    res = _verify(config, path, mode="postflight")

    assert res["applied"] == 1 and res["not_applied"] == 0
    assert "Confirmed" in res["message"]
    doc = read_origin(path)
    assert is_confirmed_applied(doc)
    assert doc["applied"][-1]["instance"] == "dev12345"
    # Confirmed landing -> sn_health goes quiet about this file.
    assert pending_exports() == {}


def test_partial_landing_keeps_nagging(config, tmp_path, live):
    path = _certify(
        _write_unload(
            tmp_path / "d.xml",
            _block("sys_script", SID, script="FIXED"),
            _block("sys_script", SID2, script="ALSO FIXED"),
        )
    )
    record_xml_dir(tmp_path)
    live["sys_script"] = [
        {"sys_id": SID, "script": "FIXED", "sys_updated_on": LIVE_VERSION},
        {"sys_id": SID2, "script": "STILL OLD", "sys_updated_on": LIVE_VERSION},
    ]

    res = _verify(config, path, mode="postflight")

    assert (res["applied"], res["not_applied"]) == (1, 1)
    assert not is_confirmed_applied(read_origin(path))
    assert pending_exports()["unconfirmed_exports"] == 1


def _set_exported_at(path, at):
    side = Path(str(path) + ".meta.json")
    doc = json.loads(side.read_text())
    doc["exported_at"] = at
    side.write_text(json.dumps(doc))


def _old_and_new(tmp_path, old_body, new_body, *, new_at="2026-11-30T00:00:00+00:00"):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    old = _certify(
        _write_unload(tmp_path / "a" / "d.xml", _block("sys_script", SID, script=old_body))
    )
    new = _certify(
        _write_unload(
            tmp_path / "b" / "d.xml",
            _block("sys_script", SID, updated_on=LIVE_VERSION, script=new_body),
        )
    )
    _set_exported_at(old, "2026-11-20T00:00:00+00:00")
    _set_exported_at(new, new_at)
    record_xml_dir(tmp_path / "a")
    record_xml_dir(tmp_path / "b")
    return old, new


def test_postflight_settles_a_file_replaced_by_a_later_live_export(config, tmp_path, live):
    """The same record shipped twice: the older file must stop nagging once the newer is live."""
    old, new = _old_and_new(tmp_path, "V1", "V2")
    live["sys_script"] = [{"sys_id": SID, "script": "V2", "sys_updated_on": LIVE_VERSION}]

    res = _verify(config, old, mode="postflight")

    assert (res["applied"], res["not_applied"], res["superseded"]) == (0, 0, 1)
    assert res["records"][0]["verdict"] == SUPERSEDED
    assert res["records"][0]["superseded_by"] == str(new.resolve())
    assert is_confirmed_applied(read_origin(old))
    assert "Settled" in res["message"]


def test_postflight_never_supersedes_with_an_older_export(config, tmp_path, live):
    """Live equal to an EARLIER file means this one never landed (or was reverted)."""
    old, new = _old_and_new(tmp_path, "V1", "V2")
    live["sys_script"] = [{"sys_id": SID, "script": "V1", "sys_updated_on": XML_VERSION}]

    res = _verify(config, new, mode="postflight")

    assert res["not_applied"] == 1 and "superseded" not in res
    assert not is_confirmed_applied(read_origin(new))


def test_postflight_does_not_supersede_when_the_later_export_is_not_live(config, tmp_path, live):
    old, _ = _old_and_new(tmp_path, "V1", "V2")
    live["sys_script"] = [
        {"sys_id": SID, "script": "EDITED IN PLACE", "sys_updated_on": LIVE_VERSION}
    ]

    res = _verify(config, old, mode="postflight")

    assert res["not_applied"] == 1
    assert not is_confirmed_applied(read_origin(old))


# --- input handling -------------------------------------------------------


def test_missing_file(config, tmp_path):
    res = _verify(config, tmp_path / "nope.xml")
    assert res["success"] is False and "No such file" in res["message"]


def test_non_unload_root_is_rejected(config, tmp_path):
    path = tmp_path / "d.xml"
    path.write_text("<html><body>login</body></html>", encoding="utf-8")

    res = _verify(config, path, allow_unanchored=True)

    assert res["success"] is False and "expected <unload>" in res["message"]


def test_bare_record_update_root_is_accepted(config, tmp_path, live):
    """A single-record file is a legitimate shape and must still be checkable."""
    path = tmp_path / "d.xml"
    path.write_text(
        f'<record_update table="sys_script">{_block("sys_script", SID, script="x")}</record_update>',
        encoding="utf-8",
    )
    live["sys_script"] = [{"sys_id": SID, "script": "x", "sys_updated_on": XML_VERSION}]

    # Parsing is under test, not provenance: export_record_xml only writes <unload>.
    res = _verify(config, path, allow_unanchored=True)

    assert res["records"][0]["verdict"] == MATCH


def test_cross_instance_export_is_noted_not_blocked(config, tmp_path, live):
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")),
        source_instance="prod999",
    )
    live["sys_script"] = [{"sys_id": SID, "script": "x", "sys_updated_on": XML_VERSION}]

    res = _verify(config, path, mode="postflight")

    assert res["origin"]["source_instance"] == "prod999"
    assert "prod999" in res["origin"]["note"] and "dev12345" in res["origin"]["note"]


def test_live_read_failure_is_surfaced(config, tmp_path, monkeypatch):
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))

    def boom(*a, **kw):
        raise RuntimeError("403 forbidden")

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", boom)

    res = _verify(config, path)

    assert res["success"] is False and "403 forbidden" in res["message"]


def test_verification_never_answers_from_cache(config, tmp_path, monkeypatch):
    """A cached read is the exact failure this tool exists to prevent: a
    'confirmed deployed' verdict from a query taken before the import."""
    invalidated: list = []
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.invalidate_query_cache",
        lambda *, table=None: invalidated.append(table) or 0,
    )
    monkeypatch.setattr(
        "servicenow_mcp.tools.sn_api.sn_query_page",
        lambda *a, **kw: ([{"sys_id": SID, "script": "x", "sys_updated_on": XML_VERSION}], None),
    )
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))

    _verify(config, path, mode="postflight")

    assert invalidated == ["sys_script"]


def test_show_fields_false_reports_counts_without_names(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="NEW")))
    live["sys_script"] = [{"sys_id": SID, "script": "OLD", "sys_updated_on": "2026-07-01 00:00:00"}]

    res = _verify(config, path, show_fields=False)

    record = res["records"][0]
    assert record["differing_field_count"] == 1
    assert "differing_fields" not in record


def test_sn_health_surfaces_unconfirmed_exports(tmp_path):
    from servicenow_mcp.tools.sn_api import _deployments_snapshot

    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))
    record_xml_dir(tmp_path)

    snapshot = _deployments_snapshot()

    assert snapshot["unconfirmed_exports"] == 1
    assert path.name in snapshot["oldest"]


def test_sn_health_is_silent_with_nothing_pending():
    from servicenow_mcp.tools.sn_api import _deployments_snapshot

    assert _deployments_snapshot() == {}


def test_exported_xml_bytes_carry_no_provenance_comment(config, tmp_path):
    """The certificate is a sidecar on purpose: the importable format is
    live-verified and must not gain an embedded comment."""
    inner = _block("sys_script", SID, script="gs.log(1)")
    auth = MagicMock()
    auth.make_request.return_value = FakeResp(_version_dump(f"sys_script_{SID}", inner))
    out = tmp_path / "d.xml"

    export_record_xml(
        config,
        auth,
        ExportRecordXmlParams(table="sys_script", sys_ids=[SID], output_path=str(out)),
    )

    text = out.read_text(encoding="utf-8")
    assert "<!--" not in text
    root = ET.parse(out).getroot()
    assert root.tag == "unload" and [c.tag for c in root] == ["sys_script"]


def _query_honoring_live(monkeypatch, store):
    calls = []

    def fake_query_page(config, auth_manager, *, table, query, limit, **kwargs):
        wanted = query.split("sys_idIN", 1)[1].split(",")
        calls.append(len(wanted))
        return [store[s] for s in wanted if s in store][:limit], None

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)
    return calls


def test_a_catalog_sized_file_is_verified_whole(config, tmp_path, monkeypatch):
    """A catalog move is hundreds of records. The old 50-record cap made such a
    file 'not deployable' before anything was compared, and one live read per
    table was capped at 200 rows (past ~230 ids the URL is refused) — records
    past it would read as MISSING, 'not on this instance', while they are."""
    ids = [f"aaaa{i:028x}" for i in range(250)]
    store = {s: {"sys_id": s, "script": "x", "sys_updated_on": XML_VERSION} for s in ids}
    calls = _query_honoring_live(monkeypatch, store)
    path = _certify(
        _write_unload(tmp_path / "big.xml", *[_block("sys_script", s, script="x") for s in ids]),
    )

    res = _verify(config, path)

    assert res["counts"] == {MATCH: 250}
    assert res["deployable"] is True
    assert "records_not_checked" not in res
    assert max(calls) <= 100
    # Bulk stays out of context: matches are counted, not listed.
    assert res["records"] == []


def test_a_large_file_still_lists_every_record_that_needs_attention(config, tmp_path, monkeypatch):
    ids = [f"bbbb{i:028x}" for i in range(120)]
    store = {s: {"sys_id": s, "script": "x", "sys_updated_on": XML_VERSION} for s in ids}
    store[ids[7]] = {"sys_id": ids[7], "script": "EDITED", "sys_updated_on": "2026-12-01 00:00:00"}
    del store[ids[90]]
    _query_honoring_live(monkeypatch, store)
    path = _certify(
        _write_unload(tmp_path / "big.xml", *[_block("sys_script", s, script="x") for s in ids]),
    )

    res = _verify(config, path)

    assert res["deployable"] is False
    assert {(r["sys_id"], r["verdict"]) for r in res["records"]} == {
        (ids[7], LIVE_NEWER),
        (ids[90], MISSING),
    }


def _directive(table, query):
    return f'<{table} action="delete_multiple" query="{query}"/>'


def test_delete_multiple_directives_are_named_not_unknown(config, tmp_path, live):
    """A real export carries child-row clean-up instructions (measured: one
    sys_translated_text and one fx_price per catalog item and variable). They
    are not records; they used to land in 'unknown'."""
    path = _certify(
        _write_unload(
            tmp_path / "d.xml",
            _block("sys_script", SID, script="SAME"),
            _directive("sys_translated_text", f"documentkey={SID}"),
            _directive("fx_price", f"id={SID}"),
        )
    )
    live["sys_script"] = [{"sys_id": SID, "script": "SAME", "sys_updated_on": XML_VERSION}]

    res = _verify(config, path)

    assert res["counts"] == {MATCH: 1}
    assert res["directives"]["delete_multiple"] == {"sys_translated_text": 1, "fx_price": 1}
    assert res["deployable"] is True


def test_a_record_that_could_not_be_compared_blocks_the_preflight(config, tmp_path, live):
    """'All N match' over an uncompared block is a clearance nobody read."""
    no_id = '<sys_script action="INSERT_OR_UPDATE"><script>x</script></sys_script>'
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="SAME"), no_id)
    )
    live["sys_script"] = [{"sys_id": SID, "script": "SAME", "sys_updated_on": XML_VERSION}]

    res = _verify(config, path)

    assert res["counts"] == {MATCH: 1, UNKNOWN: 1}
    assert res["deployable"] is False
    assert res["message"].startswith("NOT VERIFIED")


def test_a_file_of_only_directives_is_not_an_all_clear(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _directive("fx_price", f"id={SID}")))

    res = _verify(config, path)

    assert res["success"] is False


def test_postflight_never_supersedes_with_a_backup_taken_from_the_target(config, tmp_path, live):
    """A later export of the TARGET always equals live — it proves nothing landed."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    old = _certify(_write_unload(tmp_path / "a" / "d.xml", _block("sys_script", SID, script="V1")))
    backup = _certify(
        _write_unload(
            tmp_path / "b" / "d.xml",
            _block("sys_script", SID, updated_on=LIVE_VERSION, script="TARGET"),
        ),
        source_instance="target",
    )
    _set_exported_at(old, "2026-11-20T00:00:00+00:00")
    _set_exported_at(backup, "2026-11-30T00:00:00+00:00")
    record_xml_dir(tmp_path / "a")
    record_xml_dir(tmp_path / "b")
    live["sys_script"] = [{"sys_id": SID, "script": "TARGET", "sys_updated_on": LIVE_VERSION}]

    res = _verify(config, old, mode="postflight")

    assert res["not_applied"] == 1 and "superseded" not in res
    assert not is_confirmed_applied(read_origin(old))


def test_postflight_never_supersedes_on_a_field_live_was_not_read_for(config, tmp_path, live):
    """The later block has a field this file does not: unread is not equal-to-empty."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    old = _certify(_write_unload(tmp_path / "a" / "d.xml", _block("sys_script", SID, script="V1")))
    new = _certify(
        _write_unload(
            tmp_path / "b" / "d.xml",
            _block("sys_script", SID, updated_on=LIVE_VERSION, script="V2", condition=""),
        )
    )
    _set_exported_at(old, "2026-11-20T00:00:00+00:00")
    _set_exported_at(new, "2026-11-30T00:00:00+00:00")
    record_xml_dir(tmp_path / "a")
    record_xml_dir(tmp_path / "b")
    live["sys_script"] = [{"sys_id": SID, "script": "V2", "sys_updated_on": LIVE_VERSION}]

    res = _verify(config, old, mode="postflight")

    assert res["not_applied"] == 1 and "superseded" not in res


def test_every_field_of_a_wide_record_is_compared(config, tmp_path, monkeypatch):
    """A cap once left the tail of a wide record unread and called it a match — and
    then, as UNKNOWN, left a catalog-sized item undeployable with no way forward.
    Every field is compared; the live read is split so no request outgrows its URL."""
    many = {f"u_field_number_{i:03d}": "same" for i in range(150)}
    seen_fields = []

    def fake_query_page(config, auth_manager, *, table, query, fields, limit, **kw):
        seen_fields.append(fields)
        row = {"sys_id": SID, "sys_updated_on": XML_VERSION, **many, "u_field_number_149": "LIVE"}
        return [{k: v for k, v in row.items() if k in fields.split(",")}], None

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, **many)))

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == DIFFERS
    assert res["records"][0]["differing_fields"] == ["u_field_number_149"]
    assert len(seen_fields) > 1
    assert all(len(f) <= 1500 for f in seen_fields)


def test_a_difference_with_an_unread_live_stamp_blocks(config, tmp_path, live):
    """'Differs, not newer' needs the live date; an unread one may be newer work."""
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))
    live["sys_script"] = [{"sys_id": SID, "script": "y", "sys_updated_on": ""}]

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == UNKNOWN
    assert res["deployable"] is False


def _delete_block(sys_id):
    return _block("sys_script", sys_id, script="x").replace(
        'action="INSERT_OR_UPDATE"', 'action="DELETE"', 1
    )


def test_a_shipped_delete_is_deployable_against_its_source(config, tmp_path, live):
    """Deleted on the source and exported: absent there is the expected state,
    not 'deleted since export' — that would block every shipped deletion."""
    path = _certify(_write_unload(tmp_path / "d.xml", _delete_block(SID)))
    live["sys_script"] = []

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == MATCH
    assert res["deployable"] is True


def test_a_delete_lands_when_the_record_is_gone(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _delete_block(SID)), source_instance="other1")
    live["sys_script"] = [{"sys_id": SID, "script": "x", "sys_updated_on": XML_VERSION}]
    assert _verify(config, path, mode="postflight")["not_applied"] == 1

    live["sys_script"] = []
    res = _verify(config, path, mode="postflight")
    assert res["applied"] == 1 and res["not_applied"] == 0


def test_deleting_a_record_edited_after_the_delete_was_captured_blocks(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _delete_block(SID)), source_instance="other1")
    live["sys_script"] = [{"sys_id": SID, "script": "x", "sys_updated_on": LIVE_VERSION}]

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == LIVE_NEWER and res["deployable"] is False


# --- the certificate vouches for the CONTENT, not only the origin ------------


def _real_export(config, tmp_path, *inners, name="d.xml"):
    """Write a deploy XML through export_record_xml itself — the only producer."""
    dump = (
        '<?xml version="1.0" encoding="UTF-8"?><xml>'
        + "".join(
            "<sys_update_version>"
            f"<name>sys_script_{sid}</name><state>current</state>"
            "<payload>"
            + escape(
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<record_update table="sys_script">{inner}</record_update>'
            )
            + "</payload></sys_update_version>"
            for sid, inner in inners
        )
        + "</xml>"
    ).encode("utf-8")
    auth = MagicMock()
    auth.make_request.return_value = FakeResp(dump)
    out = tmp_path / name
    res = export_record_xml(
        config,
        auth,
        ExportRecordXmlParams(
            table="sys_script", sys_ids=[sid for sid, _ in inners], output_path=str(out)
        ),
    )
    assert res["success"], res
    return out


def test_a_real_export_is_intact_against_its_own_certificate(config, tmp_path):
    out = _real_export(
        config,
        tmp_path,
        (SID, _block("sys_script", SID, script="line1\nline2\n<b>x</b>")),
        (SID2, _block("sys_script", SID2, script="y")),
    )

    assert check_file_integrity(out, read_origin(out))["state"] == INTACT


def test_an_export_edited_after_the_fact_is_refused_before_any_read(config, tmp_path, live):
    """The hand-edited deploy XML, one step later: certificate kept, content changed."""
    out = _real_export(config, tmp_path, (SID, _block("sys_script", SID, script="EXPORTED")))
    out.write_text(out.read_text().replace("EXPORTED", "EDITED BY HAND"), encoding="utf-8")
    live["sys_script"] = [{"sys_id": SID, "script": "EXPORTED", "sys_updated_on": XML_VERSION}]

    res = _verify(config, out, mode="preflight")

    assert res["success"] is False and res["verdict"] == ALTERED
    assert "re-export" in res["message"].lower() and "records" not in res


def test_an_appended_block_is_an_alteration(config, tmp_path):
    out = _real_export(config, tmp_path, (SID, _block("sys_script", SID, script="x")))
    text = out.read_text()
    out.write_text(
        text.replace("</unload>", _block("sys_script", SID2, script="smuggled") + "\n</unload>"),
        encoding="utf-8",
    )

    assert check_file_integrity(out, read_origin(out))["state"] == ALTERED


def test_line_endings_alone_are_not_an_alteration(config, tmp_path):
    """A file re-saved with CRLF holds the same content — the sha basis is EOL-blind."""
    out = _real_export(config, tmp_path, (SID, _block("sys_script", SID, script="a\nb")))
    out.write_bytes(out.read_bytes().replace(b"\n", b"\r\n"))

    assert check_file_integrity(out, read_origin(out))["state"] == INTACT


def test_a_certificate_without_content_hashes_is_unchecked_not_intact(config, tmp_path, live):
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")),
        records=[{"name": f"sys_script_{SID}"}],
    )

    res = _verify(config, path)

    assert res["success"] is False and res["verdict"] == UNCHECKED


def test_second_approval_verifies_an_altered_file_without_vouching_for_it(config, tmp_path, live):
    out = _real_export(config, tmp_path, (SID, _block("sys_script", SID, script="EXPORTED")))
    out.write_text(out.read_text().replace("EXPORTED", "EDITED"), encoding="utf-8")
    live["sys_script"] = [{"sys_id": SID, "script": "EDITED", "sys_updated_on": XML_VERSION}]

    res = _verify(config, out, mode="postflight", allow_unanchored=True)

    assert res["success"] and res["integrity"] == ALTERED and res["origin_unverified"]
    # The certificate vouches for nothing here, so a landing is not written to it.
    assert not is_confirmed_applied(read_origin(out))


def test_postflight_never_supersedes_with_a_later_file_edited_by_hand(config, tmp_path, live):
    old, new = _old_and_new(tmp_path, "V1", "V2")
    new.write_text(new.read_text().replace("V2", "HAND"), encoding="utf-8")
    live["sys_script"] = [{"sys_id": SID, "script": "HAND", "sys_updated_on": LIVE_VERSION}]

    res = _verify(config, old, mode="postflight")

    assert res["not_applied"] == 1 and "superseded" not in res


def test_preflight_on_the_source_blocks_a_record_deleted_since_export(config, tmp_path, live):
    """On its own source MISSING is not a lagging target: importing resurrects it."""
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))
    live["sys_script"] = []

    res = _verify(config, path, mode="preflight")

    assert res["deployable"] is False
    assert "no longer exist on its source" in res["message"]


def test_missing_on_a_target_still_does_not_block(config, tmp_path, live):
    path = _certify(
        _write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")),
        source_instance="other1",
    )
    live["sys_script"] = []

    res = _verify(config, path, mode="preflight")

    assert res["deployable"] is True


def test_a_difference_on_the_source_is_not_called_a_lagging_target(config, tmp_path, live):
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, script="x")))
    live["sys_script"] = [{"sys_id": SID, "script": "y", "sys_updated_on": XML_VERSION}]

    res = _verify(config, path, mode="preflight")

    assert "lags" not in res["message"]
    assert "match their source" in res["message"]


def _two_pass_server(monkeypatch, second_pass):
    """A wide record read in several passes; *second_pass* edits the later ones."""
    many = {f"u_field_number_{i:03d}": "same" for i in range(150)}
    calls = []

    def fake_query_page(config, auth_manager, *, table, query, fields, limit, **kw):
        calls.append(fields)
        row = {"sys_id": SID, "sys_updated_on": XML_VERSION, "sys_mod_count": "5", **many}
        if len(calls) > 1:
            row = second_pass(row)
            if row is None:
                return [], None
        return [{k: v for k, v in row.items() if k in fields.split(",")}], None

    monkeypatch.setattr("servicenow_mcp.tools.sn_api.sn_query_page", fake_query_page)
    return many


def test_a_record_saved_between_passes_is_not_compared(config, tmp_path, monkeypatch):
    """Old fields from pass 1 beside new ones under the new stamp: a row nobody had."""
    many = _two_pass_server(
        monkeypatch, lambda row: {**row, "sys_updated_on": LIVE_VERSION, "sys_mod_count": "6"}
    )
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, **many)))

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == UNKNOWN
    assert "saved between the passes" in res["records"][0]["note"]
    assert res["deployable"] is False


def test_a_pass_that_did_not_return_the_record_is_not_compared(config, tmp_path, monkeypatch):
    many = _two_pass_server(monkeypatch, lambda row: None)
    path = _certify(_write_unload(tmp_path / "d.xml", _block("sys_script", SID, **many)))

    res = _verify(config, path, mode="preflight")

    assert res["records"][0]["verdict"] == UNKNOWN
    assert "not every pass" in res["records"][0]["note"]


# --- a long listing is withheld, not returned ---------------------------------


def _many_missing(tmp_path, n_flow, n_rule):
    blocks = [_block("sys_hub_flow", f"aaaa1111bbbb2222cccc3333{i:08x}") for i in range(n_flow)]
    blocks += [_block("sys_script", f"bbbb2222cccc3333dddd4444{i:08x}") for i in range(n_rule)]
    return _certify(_write_unload(tmp_path / "many.xml", *blocks))


def test_an_over_budget_listing_is_withheld_with_counts_and_calls(config, tmp_path, live):
    # Measured: 582 missing rows of one postflight were 77 KB, too big to return.
    path = _many_missing(tmp_path, 400, 60)
    r = _verify(config, path, mode="postflight")
    assert "records" not in r
    assert r["records_withheld"]["count"] == 460
    assert r["listed_by_table"] == {"sys_hub_flow": {"missing": 400}, "sys_script": {"missing": 60}}
    assert r["counts"] == {"missing": 460} and r["not_applied"] == 460
    # Only a table whose own listing fits is offered, and the call exists.
    assert r["ask_instead"] == [
        f"verify_deployment_xml(xml_path='{path}', mode='postflight', table='sys_script')"
    ]
    narrowed = _verify(config, path, mode="postflight", table="sys_script")
    assert len(narrowed["records"]) == 60
    assert {x["table"] for x in narrowed["records"]} == {"sys_script"}
    assert narrowed["counts"] == {"missing": 460}


def test_a_small_listing_is_still_returned_whole(config, tmp_path, live):
    path = _many_missing(tmp_path, 3, 0)
    r = _verify(config, path, mode="postflight")
    assert len(r["records"]) == 3 and "records_withheld" not in r


def test_a_table_not_in_the_file_is_named(config, tmp_path, live):
    path = _many_missing(tmp_path, 3, 0)
    r = _verify(config, path, mode="postflight", table="sys_scriptt")
    assert r["records"] == [] and "sys_hub_flow" in r["table_note"]
