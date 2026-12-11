"""sn_screen: the ServiceNow screen as the platform holds it, never a guess.

The Python half (frame merge, unread, the per-record diff) runs on fakes. The
in-page half runs the real SCREEN_SCRIPT in a headless Chromium against DOM
built to the shapes measured on a PDI — including the traps that produced
wrong answers live: classic ``g_form.isReadOnly`` is ``(ge, control)`` and
answers TRUE for a bare field name; journal fields hide their own row; a field
on an unselected tab is still on the form. CI has no browser, so those skip.
"""

import types
from typing import Any, Iterator

import pytest

from servicenow_mcp.browser import sn_screen
from servicenow_mcp.browser.sn_screen import (
    SCREEN_SCRIPT,
    _field_name,
    read_screen,
    read_screen_delta,
)


class _Frame:
    def __init__(self, part=None, raises=False):
        self.part, self.raises = part, raises

    def evaluate(self, _js):
        if self.raises:
            raise RuntimeError("Execution context was destroyed")
        return self.part


class _Page:
    def __init__(self, *frames, url="https://test.service-now.com/incident.do"):
        self.frames = list(frames)
        self.url = url


def test_frames_merge_lists_and_keep_the_first_form():
    shell = _Frame({"buttons": ["Search"]})
    form = _Frame({"form": {"table": "incident", "fields": ["a = 1"]}, "buttons": ["Update"]})

    out = read_screen(_Page(shell, form))

    assert out["buttons"] == ["Search", "Update"]
    assert out["form"]["table"] == "incident"


def test_an_unreadable_page_says_so_instead_of_reading_as_empty():
    out = read_screen(_Page(_Frame(raises=True)))

    assert "unread" in out


def test_one_dead_frame_does_not_hide_the_others():
    out = read_screen(_Page(_Frame(raises=True), _Frame({"buttons": ["New #sysverb_new"]})))

    assert out == {"buttons": ["New #sysverb_new"]}


@pytest.mark.parametrize(
    "line,name",
    [
        ('State (state) = "New" <1>', "state"),
        ('Comments (Customer visible) (comments) = ""', "comments"),
        ('optional_label = "false"', "optional_label"),
    ],
)
def test_field_name_is_read_from_the_line(line, name):
    assert _field_name(line) == name


def _form(fields, sys_id="aaaa1111bbbb2222cccc3333dddd4444"):
    return {"form": {"table": "incident", "sys_id": sys_id, "fields": fields}}


def test_same_record_returns_only_changed_fields_and_names_the_ones_that_left():
    sn_screen._LAST_SCREEN.clear()
    first = _Frame(_form(['State (state) = "New" <1>', 'Caller (caller_id) = "alice"']))
    page = _Page(first)
    assert len(read_screen_delta(page)["form"]["fields"]) == 2

    first.part = _form(['State (state) = "In Progress" <2>'])
    out = read_screen_delta(page)["form"]

    assert out["fields"] == ['State (state) = "In Progress" <2>']
    assert out["fields_unchanged"] == 0
    # A field that disappeared changes no remaining line: it must still be said.
    assert out["fields_gone"] == ["caller_id"]


def test_a_different_record_at_the_same_url_is_sent_whole():
    sn_screen._LAST_SCREEN.clear()
    frame = _Frame(_form(['State (state) = "New" <1>']))
    page = _Page(frame)
    read_screen_delta(page)

    frame.part = _form(['State (state) = "New" <1>'], sys_id="eeee5555ffff6666aaaa7777bbbb8888")
    out = read_screen_delta(page)["form"]

    assert out["fields"] == ['State (state) = "New" <1>']
    assert "fields_unchanged" not in out


# ---------------------------------------------------------------- real Chromium

CLASSIC_FORM = """<!doctype html><html><body>
<div class="tabs2_section">
  <div id="element.incident.short_description"><input id="incident.short_description" value=""></div>
  <div id="element.incident.state"><select id="incident.state">
    <option value="1" selected>New</option><option value="2">In Progress</option></select></div>
  <div id="element.incident.priority"><select id="incident.priority" readonly>
    <option value="4" selected>4 - Low</option></select></div>
  <div id="element.incident.caller_id">
    <input id="incident.caller_id" type="hidden" value="aaaa1111bbbb2222cccc3333dddd4444">
    <input id="sys_display.incident.caller_id" value="alice">
    <button id="lookup.incident.caller_id">Look up value for field: Caller</button></div>
  <div id="element.incident.hold_reason" style="display:none"><input id="incident.hold_reason"></div>
  <div id="element.incident.comments" style="display:none"><textarea id="incident.comments"></textarea></div>
  <textarea id="activity-stream-comments-textarea" data-stream-text-input="comments"></textarea>
</div>
<div class="tabs2_section" style="display:none">
  <div id="element.incident.close_code"><select id="incident.close_code">
    <option value="" selected>-- None --</option></select></div>
</div>
<div class="outputmsg_container"><div class="outputmsg outputmsg_error">Invalid update</div></div>
<button class="form_action_button" id="sysverb_update">Update</button>
<button class="form_action_button" id="sysverb_update_bottom">Update</button>
<div tab_caption="Task SLAs"><table data-list_id="incident.task_sla.task" total_rows="2"></table></div>
<script>
const names = ['short_description','state','priority','caller_id','hold_reason','comments','close_code'];
const ctrl = n => document.getElementById('incident.' + n);
window.g_form = {
  getTableName: () => 'incident',
  getUniqueValue: () => 'aaaa1111bbbb2222cccc3333dddd4444',
  isNewRecord: () => false,
  getViewName: () => 'default',
  elements: names.map(n => ({fieldName: n})),
  getLabelOf: n => ({short_description: 'Short description', state: 'State', caller_id: 'Caller',
                     comments: 'Comments', close_code: 'Resolution code', priority: 'Priority'})[n] || n,
  getValue: n => (ctrl(n) ? ctrl(n).value : ''),
  getDisplayBox: n => document.getElementById('sys_display.incident.' + n),
  getControl: ctrl,
  getGlideUIElement: n => ({fieldName: n}),
  isMandatory: n => n === 'short_description' || n === 'close_code',
  // The measured classic signature: no control => true.
  isReadOnly: (ge, control) => !control || control.disabled || control.hasAttribute('readonly'),
  isFieldVisible: () => true,
  getMissingFields: () => ['short_description'],
};
</script></body></html>"""

CLASSIC_LIST = """<!doctype html><html><body>
<button id="sysverb_new">New</button>
<table glide_table="incident" total_rows="82" first_row="1" last_row="20" query="active=true">
<thead><tr><th></th><th name="search"></th><th name="number">Number</th><th name="state">State</th></tr></thead>
<tbody>
<tr class="list_row" sys_id="aaaa1111bbbb2222cccc3333dddd4444"><td></td><td></td><td>INC0000001</td><td>New</td></tr>
</tbody></table></body></html>"""

PORTAL_FORM = """<!doctype html><html><body>
<section class="page"><div sn-atf-area="Form" widget="widget">
<sp-variable-layout id="layout"></sp-variable-layout>
<button>Save</button></div></section>
<header><button>Profile menu</button></header>
<div class="alert alert-danger">Required information Caller</div>
<script>
const gf = {
  getTableName: () => 'incident',
  getFieldNames: () => ['caller_id', 'state', 'route_reason'],
  getLabelOf: n => ({caller_id: 'Caller', state: 'State'})[n] || n,
  getValue: n => ({state: '1'})[n] || '',
  getDisplayValue: n => ({state: 'New'})[n] || '',
  isMandatory: n => n === 'caller_id',
  isReadOnly: n => false,
  isFieldVisible: n => n !== 'route_reason',
};
window.angular = {element: () => ({scope: () => ({getGlideForm: () => gf})})};
</script></body></html>"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    if not isinstance(sync_api, types.ModuleType) or not getattr(sync_api, "__file__", None):
        pytest.skip("playwright.sync_api is a test stub, not the real package")
    with sync_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser installed (CI)
            pytest.skip(f"Chromium not available: {exc}")
        yield launched
        launched.close()


def _run(browser: Any, html: str) -> dict:
    page = browser.new_page()
    try:
        page.set_content(html)
        return page.evaluate(SCREEN_SCRIPT)
    finally:
        page.close()


def _field(form: dict, name: str) -> str:
    return next(f for f in form["fields"] if _field_name(f) == name)


def test_classic_read_only_is_asked_with_the_control_not_the_name(browser):
    form = _run(browser, CLASSIC_FORM)["form"]

    assert "read-only" not in _field(form, "state")
    assert "read-only" in _field(form, "priority")


def test_classic_reference_shows_the_display_value_and_the_sys_id(browser):
    line = _field(_run(browser, CLASSIC_FORM)["form"], "caller_id")

    assert '"alice"' in line and "<aaaa1111bbbb2222cccc3333dddd4444>" in line


def test_mandatory_empty_is_judged_on_the_stored_value_not_the_none_label(browser):
    form = _run(browser, CLASSIC_FORM)["form"]

    assert "MANDATORY-EMPTY" in _field(form, "short_description")
    # Shown as "-- None --", stored as "": still empty.
    assert "MANDATORY-EMPTY" in _field(form, "close_code")
    assert form["missing_mandatory"] == ["short_description"]


def test_a_field_on_another_tab_is_listed_not_hidden(browser):
    form = _run(browser, CLASSIC_FORM)["form"]

    assert "other tab" in _field(form, "close_code")
    assert "close_code" not in form.get("hidden_fields", [])


def test_journal_field_is_on_the_activity_stream_and_a_policy_hidden_one_is_hidden(browser):
    form = _run(browser, CLASSIC_FORM)["form"]

    assert "activity stream" in _field(form, "comments")
    assert form["hidden_fields"] == ["hold_reason"]


def test_classic_buttons_carry_action_names_once_and_field_helpers_are_left_out(browser):
    out = _run(browser, CLASSIC_FORM)

    assert out["buttons"].count("Update #sysverb_update") == 1
    assert not any("Look up" in b for b in out["buttons"])
    assert out["messages"] == ["error: Invalid update"]
    assert out["form"]["related_lists"] == ["Task SLAs: 2 rows"]


def test_classic_list_reports_table_query_range_columns_and_row_sys_ids(browser):
    lst = _run(browser, CLASSIC_LIST)["lists"][0]

    assert lst["table"] == "incident"
    assert lst["query"] == "active=true"
    assert lst["showing"] == "1-20 of 82"
    assert lst["columns"] == ["number", "state"]
    assert lst["rows"] == ["aaaa1111bbbb2222cccc3333dddd4444: INC0000001 | New"]


def test_portal_form_reads_through_getglideform_and_names_the_widgets(browser):
    out = _run(browser, PORTAL_FORM)

    form = out["form"]
    assert form["ui"] == "portal"
    assert "MANDATORY-EMPTY" in _field(form, "caller_id")
    assert '"New" <1>' in _field(form, "state")
    assert form["hidden_fields"] == ["route_reason"]
    assert out["portal"]["widgets"] == ["Form"]
    assert "Save" in out["buttons"] and "Profile menu" not in out["buttons"]
    assert out["messages"] == ["Required information Caller"]


def test_an_inspect_read_is_whole_and_becomes_the_baseline_for_the_next_act():
    sn_screen._LAST_SCREEN.clear()
    frame = _Frame(_form(['State (state) = "New" <1>', 'Caller (caller_id) = "alice"']))
    page = _Page(frame)
    assert len(sn_screen.read_screen_whole(page)["form"]["fields"]) == 2

    frame.part = _form(['State (state) = "In Progress" <2>', 'Caller (caller_id) = "alice"'])
    out = read_screen_delta(page)["form"]

    assert out["fields"] == ['State (state) = "In Progress" <2>']
    assert out["fields_unchanged"] == 1


def test_an_unread_screen_never_becomes_the_baseline():
    sn_screen._LAST_SCREEN.clear()
    page = _Page(_Frame(raises=True))
    sn_screen.read_screen_whole(page)
    assert sn_screen._LAST_SCREEN == {}


PORTAL_TYPED = PORTAL_FORM.replace(
    "<button>Save</button>",
    '<input id="sp_formfield_caller_id" value="ali"><button>Save</button>',
)


def test_portal_text_typed_but_not_yet_committed_is_said(browser):
    # Measured: portal fields commit to g_form on blur; until then g_form reads "".
    form = _run(browser, PORTAL_TYPED)["form"]

    assert 'typed "ali" not committed, Tab commits' in _field(form, "caller_id")
