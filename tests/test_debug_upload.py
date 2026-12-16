"""act_in_debug_window `upload`: a local file into a page's <input type=file>.

Imports used to serve the XML on a local port and fetch it from the page with
eval; Chrome's local network access permission (denied) ended that. A deploy
XML is the import itself on this path, so it must still be a live export.
"""

import pytest
from test_debug_window import FakeLocator, FakePage

from servicenow_mcp.browser import actions
from servicenow_mcp.tools.xml_export_tools import _record_stamp
from servicenow_mcp.utils.deploy_ledger import write_origin

_BLOCK = (
    '<sys_remote_update_set action="INSERT_OR_UPDATE">'
    "<sys_id>aaaa1111bbbb2222cccc3333dddd4444</sys_id><name>Sprint 12 fixes</name>"
    "</sys_remote_update_set>"
)


def _export(path, certify=True):
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<unload unload_date="2026-07-29 08:49:00">\n'
        + _BLOCK
        + "\n</unload>\n",
        encoding="utf-8",
    )
    if certify:
        write_origin(
            path,
            source_instance="dev12345",
            source_instance_url="https://dev12345.service-now.com",
            records=[_record_stamp("set", _BLOCK)],
        )
    return path


def _upload(value):
    return actions.normalize([{"action": "upload", "selector": "#attachFile", "value": value}])


def test_a_certified_export_is_accepted_and_reports_its_origin(tmp_path):
    xml = _export(tmp_path / "01_set.xml")

    step = _upload(str(xml))[0]

    cert = step["file_check"]["certificate"]
    assert cert["integrity"] == "intact" and cert["source_instance"] == "dev12345"


def test_an_uncertified_xml_is_refused_before_the_page(tmp_path):
    xml = _export(tmp_path / "hand.xml", certify=False)

    with pytest.raises(ValueError, match="no origin certificate.*export_record_xml"):
        _upload(str(xml))


def test_an_export_edited_after_the_fact_is_refused(tmp_path):
    xml = _export(tmp_path / "02_set.xml")
    xml.write_text(xml.read_text().replace("Sprint 12 fixes", "Sprint 13"), encoding="utf-8")

    with pytest.raises(ValueError, match="changed after export"):
        _upload(str(xml))


def test_a_relative_or_missing_path_is_refused(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        _upload("xml/01_set.xml")
    with pytest.raises(ValueError, match="no file"):
        _upload(str(tmp_path / "absent.png"))


def test_a_non_xml_file_needs_no_certificate(tmp_path):
    shot = tmp_path / "logo.png"
    shot.write_bytes(b"\x89PNG")

    assert _upload(str(shot))[0]["file_check"] == {"file": str(shot), "bytes": 4}


def test_upload_sets_the_files_on_a_hidden_input(tmp_path, monkeypatch):
    xml = _export(tmp_path / "03_set.xml")
    step = _upload(str(xml))[0]
    page = FakePage(known=["#attachFile"])
    seen = {}

    def set_input_files(self, files, timeout=None):
        self._record("set_input_files", files)

    monkeypatch.setattr(FakeLocator, "set_input_files", set_input_files, raising=False)
    monkeypatch.setattr(
        actions,
        "_resolve_locator",
        lambda page, sel, t, need_visible, notes=None: seen.setdefault("v", need_visible)
        is not None
        and FakeLocator(page, sel),
    )

    out = actions._run_step(page, step, 1)

    assert seen["v"] is False  # a file input sits hidden behind its styled button
    assert ("set_input_files", "#attachFile", str(xml)) in page.calls
    assert out["uploaded"]["certificate"]["integrity"] == "intact"
