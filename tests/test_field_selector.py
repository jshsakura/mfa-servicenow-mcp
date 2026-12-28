"""field=<name>, classic dotted ids, and choosing an option on any ServiceNow form.

The Chromium half runs real actions code against DOM in the shapes measured on
a PDI: classic ids are ``<table>.<name>`` (reference input ``sys_display.*``),
portal and catalog fields are ``sp_formfield_<name>``, and a portal choice is a
select2 widget whose real <select> is off screen — setting that select left
g_form unchanged; only opening the widget and clicking the option worked.
"""

import types
from typing import Any, Iterator

import pytest

from servicenow_mcp.browser import actions
from servicenow_mcp.browser.actions import (
    _check_option,
    _resolve_locator,
    _select2_choose,
    dotted_id_selector,
    step_selector,
)


def test_field_prefix_becomes_a_selector_for_every_ui():
    css = step_selector("field=caller_id")
    for part in (
        'input[id$=".caller_id"]:not([type=hidden])',
        'select[id$=".caller_id"]',
        '[id="sp_formfield_caller_id"]',
        '[data-stream-text-input="caller_id"]',
    ):
        assert part in css


def test_field_prefix_refuses_what_is_not_a_field_name():
    with pytest.raises(ValueError, match="field=caller_id"):
        step_selector("field=caller id")


def test_refs_and_plain_selectors_are_unchanged():
    assert step_selector("e5") == "aria-ref=e5"
    assert step_selector("#sysverb_insert") == "#sysverb_insert"


def test_normalize_rewrites_field_selectors():
    (step,) = actions.normalize([{"action": "fill", "selector": "field=number", "value": "x"}])
    assert '[id="sp_formfield_number"]' in step["selector"]


@pytest.mark.parametrize(
    "selector,expected",
    [
        ("#incident.short_description", '[id="incident.short_description"]'),
        ("#sys_display.incident.caller_id", '[id="sys_display.incident.caller_id"]'),
        ("#sysverb_insert", None),
        ("#a .b", None),
    ],
)
def test_dotted_id_reading(selector, expected):
    assert dotted_id_selector(selector) == expected


# ---------------------------------------------------------------- real Chromium

FORM = """<!doctype html><html><body>
<input id="incident.short_description">
<input id="incident.caller_id" type="hidden">
<input id="sys_display.incident.caller_id">
<div id="label.incident.caller_id">Caller</div>
<select id="incident.state"><option value="1">New</option><option value="2">In Progress</option></select>
<input id="sp_formfield_number">
<select id="sp_formfield_urgency" class="select2-offscreen" aria-hidden="true" tabindex="-1"
  style="position:absolute;left:-10000px">
  <option value="1">1 - High</option><option value="3" selected>3 - Low</option></select>
<div id="s2id_sp_formfield_urgency"><a class="select2-choice">3 - Low</a></div>
<script>
window.chosen = null;
document.querySelector('#s2id_sp_formfield_urgency .select2-choice').addEventListener('click', () => {
  const drop = document.createElement('div');
  drop.className = 'select2-drop select2-drop-active';
  for (const [v, t] of [['1', '1 - High'], ['3', '3 - Low']]) {
    const d = document.createElement('div');
    d.className = 'select2-result-label'; d.textContent = t;
    d.addEventListener('click', () => { window.chosen = v; drop.remove(); });
    drop.appendChild(d);
  }
  document.body.appendChild(drop);
});
</script></body></html>"""


@pytest.fixture(scope="module")
def page() -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    if not isinstance(sync_api, types.ModuleType) or not getattr(sync_api, "__file__", None):
        pytest.skip("playwright.sync_api is a test stub, not the real package")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser installed (CI)
            pytest.skip(f"Chromium not available: {exc}")
        pg = browser.new_page()
        pg.set_content(FORM)
        yield pg
        browser.close()


def _id_of(page, selector):
    loc = _resolve_locator(page, step_selector(selector), 1000, need_visible=True)
    return loc.evaluate("e => e.id")


def test_field_reaches_the_visible_input_never_the_hidden_value_or_the_label(page):
    assert _id_of(page, "field=caller_id") == "sys_display.incident.caller_id"
    assert _id_of(page, "field=short_description") == "incident.short_description"
    assert _id_of(page, "field=number") == "sp_formfield_number"


def test_a_classic_dotted_id_written_as_css_still_finds_its_element(page):
    notes = {}
    loc = _resolve_locator(
        page, "#incident.short_description", 1000, need_visible=True, notes=notes
    )
    assert loc.evaluate("e => e.id") == "incident.short_description"
    assert notes["matched_as_id"] == '[id="incident.short_description"]'


def test_a_portal_choice_is_chosen_through_the_widget_by_value_or_label(page):
    loc = page.locator("#sp_formfield_urgency")
    assert _select2_choose(loc, "1", 2000) == {"via": "select2", "chose": "1 - High"}
    assert page.evaluate("window.chosen") == "1"
    assert _select2_choose(loc, "3 - Low", 2000) == {"via": "select2", "chose": "3 - Low"}
    assert page.evaluate("window.chosen") == "3"


def test_an_unknown_option_is_refused_at_once_with_the_options(page):
    with pytest.raises(ValueError, match="1=1 - High"):
        _select2_choose(page.locator("#sp_formfield_urgency"), "bogus", 2000)
    with pytest.raises(ValueError, match="2=In Progress"):
        _check_option(page.locator('[id="incident.state"]'), "Closed")
    _check_option(page.locator('[id="incident.state"]'), "In Progress")  # label is fine


def test_a_plain_select_is_not_treated_as_a_widget(page):
    assert _select2_choose(page.locator('[id="incident.state"]'), "2", 1000) is None


# Shapes measured on a PDI incident form: the row sits in a display:none
# span.tabs2_section[tab_caption] until the head with that caption is clicked.
TABBED = """<!doctype html><html><body><form>
<span class="tabs2_tab tabs2_active"><span class="tab_caption_text">Notes</span></span>
<span class="tabs2_tab"><span class="tab_caption_text">Resolution Information</span></span>
<span class="tabs2_tab"><span class="tab_caption_text">Twin</span></span>
<span class="tabs2_tab"><span class="tab_caption_text">Twin</span></span>
<span class="tabs2_section" tab_caption="Notes" style="display:block">
  <div id="element.incident.work_notes"><textarea id="incident.work_notes"></textarea></div></span>
<span class="tabs2_section" tab_caption="Resolution Information" style="display:none">
  <div id="element.incident.close_notes"><textarea id="incident.close_notes"></textarea></div></span>
<span class="tabs2_section" tab_caption="Twin" style="display:none">
  <div id="element.incident.twin_field"><input id="incident.twin_field"></div></span>
<script>
for (const head of document.querySelectorAll('.tabs2_tab')) head.addEventListener('click', () => {
  const cap = head.innerText.trim();
  for (const s of document.querySelectorAll('.tabs2_section'))
    s.style.display = s.getAttribute('tab_caption') === cap ? 'block' : 'none';
});
</script></form></body></html>"""


@pytest.fixture()
def tabbed(page) -> Any:
    page.set_content(TABBED)
    yield page
    page.set_content(FORM)


def test_a_field_on_an_unselected_tab_opens_that_tab_then_fills(tabbed):
    (step,) = actions.normalize(
        [{"action": "fill", "selector": "field=close_notes", "value": "ok"}]
    )
    out = actions._run_step(tabbed, step, 1)
    assert out["opened_tab"] == "Resolution Information"
    assert tabbed.input_value('[id="incident.close_notes"]') == "ok"
    assert tabbed.locator("[data-mcp-reveal]").count() == 0


def test_a_field_already_shown_clicks_no_tab(tabbed):
    (step,) = actions.normalize([{"action": "fill", "selector": "field=work_notes", "value": "x"}])
    out = actions._run_step(tabbed, step, 1)
    assert "opened_tab" not in out


def test_two_heads_with_the_same_caption_are_not_guessed(tabbed):
    assert actions._reveal_field_tab(tabbed, "twin_field") is None
    assert tabbed.locator('[tab_caption="Twin"]').first.evaluate("e => e.style.display") == "none"


def test_a_css_selector_never_opens_a_tab(tabbed):
    (step,) = actions.normalize(
        [{"action": "fill", "selector": "#incident.close_notes", "value": "x", "timeout_ms": 300}]
    )
    assert "field" not in step
    with pytest.raises(actions.ActionError):
        actions._run_step(tabbed, step, 1)


# The shape of the logged miss: a label span the row takes clicks for
# (pointer-events:none), and an unrelated overlay that must never be clicked.
COVERED = """<!doctype html><html><body>
<ul><li id="row" onclick="window.picked='row'" style="padding:8px">
  <span id="label" style="pointer-events:none">M.App</span></li></ul>
<button id="under" onclick="window.picked='under'" style="position:absolute;top:200px;left:10px">Go</button>
<div id="veil" onclick="window.veiled=true"
  style="position:absolute;top:180px;left:0;width:400px;height:80px"></div>
</body></html>"""


@pytest.fixture()
def covered(page) -> Any:
    page.set_content(COVERED)
    page.evaluate("() => { window.picked = null; window.veiled = null; }")
    yield page
    page.set_content(FORM)


def test_a_click_its_container_takes_lands_on_the_container(covered):
    (step,) = actions.normalize([{"action": "click", "selector": "#label", "timeout_ms": 500}])
    out = actions._run_step(covered, step, 1)
    assert "<li" in out["clicked_container"]
    assert covered.evaluate("window.picked") == "row"


def test_an_unrelated_overlay_is_never_clicked_through(covered):
    (step,) = actions.normalize([{"action": "click", "selector": "#under", "timeout_ms": 500}])
    with pytest.raises(actions.ActionError, match="covers it"):
        actions._run_step(covered, step, 1)
    assert covered.evaluate("window.veiled") is None
    assert covered.evaluate("window.picked") is None  # nor the button under it


# A classic checkbox as measured on PDI: the input sits under its own label.
CHECKBOX = """<!doctype html><html><body>
<div style="position:relative;width:200px;height:30px">
<input id="ni.incident.knowledge" type="checkbox" style="position:absolute;left:0;top:0">
<label id="label.ni.incident.knowledge" for="ni.incident.knowledge"
  style="position:absolute;left:0;top:0;width:200px;height:30px">Knowledge</label>
</div></body></html>"""


@pytest.fixture()
def boxed(page) -> Any:
    page.set_content(CHECKBOX)
    yield page
    page.set_content(FORM)


def test_a_checkbox_under_its_own_label_is_checked_through_the_label(boxed):
    (step,) = actions.normalize(
        [{"action": "check", "selector": "field=knowledge", "timeout_ms": 500}]
    )
    out = actions._run_step(boxed, step, 1)
    assert "clicked_label" in out
    assert boxed.is_checked('[id="ni.incident.knowledge"]')
    (again,) = actions.normalize(
        [{"action": "check", "selector": "field=knowledge", "timeout_ms": 500}]
    )
    actions._run_step(boxed, again, 1)  # already checked: Playwright clicks nothing
    assert boxed.is_checked('[id="ni.incident.knowledge"]')
    (off,) = actions.normalize(
        [{"action": "uncheck", "selector": "field=knowledge", "timeout_ms": 500}]
    )
    actions._run_step(boxed, off, 1)
    assert not boxed.is_checked('[id="ni.incident.knowledge"]')


# The other classic layout: the field's own wrapper is what sits over the input.
WRAPPED = """<!doctype html><html><body>
<div class="form-field" style="position:relative;width:200px;height:30px">
<input id="ni.incident.u_done" type="checkbox" {attrs}
  style="position:absolute;left:0;top:0;pointer-events:none">
</div>
<input id="ni.incident.u_veiled" type="checkbox" style="position:absolute;left:0;top:100px">
<div style="position:absolute;left:0;top:90px;width:300px;height:60px"></div>
</body></html>"""


def _tick(page, action, field):
    (step,) = actions.normalize(
        [{"action": action, "selector": f"field={field}", "timeout_ms": 500}]
    )
    return actions._run_step(page, step, 1)


def test_a_checkbox_under_its_own_wrapper_is_ticked_with_space(page):
    page.set_content(WRAPPED.format(attrs=""))
    try:
        assert "pressed_space" in _tick(page, "check", "u_done")
        assert page.is_checked('[id="ni.incident.u_done"]')
        assert _tick(page, "check", "u_done")["already"] == "checked"
        assert "pressed_space" in _tick(page, "uncheck", "u_done")
        assert not page.is_checked('[id="ni.incident.u_done"]')
        # Something unrelated on top is not worked around by the keyboard.
        with pytest.raises(actions.ActionError, match="covers it"):
            _tick(page, "check", "u_veiled")
        assert not page.is_checked('[id="ni.incident.u_veiled"]')
    finally:
        page.set_content(FORM)


def test_a_disabled_box_under_its_wrapper_is_reported_not_called_ticked(page):
    page.set_content(WRAPPED.format(attrs="disabled"))
    try:
        with pytest.raises(actions.ActionError, match="disabled"):
            _tick(page, "check", "u_done")
        assert not page.is_checked('[id="ni.incident.u_done"]')
    finally:
        page.set_content(FORM)


def test_a_failure_with_no_known_reason_ends_on_what_it_was_waiting_for():
    said = actions._log_tail(
        "Locator.click: Timeout 5000ms exceeded.\nCall log:\n"
        '  - waiting for locator("#go").first\n'
        "    - locator resolved to <button id=go>\n"
        "  - attempting click action\n"
        "    - waiting for element to be visible, enabled and stable\n"
        "    - waiting for element to be visible, enabled and stable\n"
    )
    assert said.startswith("Locator.click: Timeout 5000ms exceeded. Last: ")
    assert said.endswith("waiting for element to be visible, enabled and stable")
    assert said.count("visible, enabled and stable") == 1
    assert actions._log_tail("boom") == "boom"


def test_a_click_delivered_before_its_navigation_wait_ran_out_is_ok(page):
    import socket

    # A server that accepts and never answers: the navigation the click starts
    # is requested and never commits, which is what the step's wait runs out on.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    port = silent.getsockname()[1]
    tab = page.context.browser.new_page()
    try:
        tab.set_content(
            f"<button id='go' onclick=\"location.href = 'http://127.0.0.1:{port}/'\">"
            "Submit</button><button id='off' disabled>Off</button>"
        )
        # Never delivered is still a failure: nothing was clicked.
        (off,) = actions.normalize([{"action": "click", "selector": "#off", "timeout_ms": 500}])
        with pytest.raises(actions.ActionError):
            actions._run_step(tab, off, 1)
        (step,) = actions.normalize([{"action": "click", "selector": "#go", "timeout_ms": 1500}])
        out = actions._run_step(tab, step, 2)
        assert "navigating" in out
    finally:
        silent.close()  # the held navigation fails, so the tab can close
        tab.close()


def test_only_a_logged_delivery_counts_as_landed():
    landed = actions._landed_before_timeout
    log = "Locator.click: Timeout 5000ms exceeded.\nCall log:\n  - performing click action\n"
    assert landed(log, "click") is None
    assert landed(log + "  - click action done\n", "click")
    assert landed("Locator.click: Error\n  - click action done", "click") is None
    assert landed(log + "  - click action done\n", "dblclick") is None
