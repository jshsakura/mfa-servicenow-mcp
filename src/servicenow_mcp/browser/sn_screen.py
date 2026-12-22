"""What a ServiceNow screen is made of, read from the platform's own structures.

Runners were reading the page by hand: in two days of test runs, 695 of 882
``act_in_debug_window`` calls carried a hand-written JS ``eval`` (1,084 of them)
— 590 listing the visible buttons, 306 reading ``g_form`` values — while the
accessibility snapshot was asked for 21 times and a journal screenshot was taken
588 times and looked at twice. Every one of those evals is the model rebuilding
a reader the platform already has, and a weaker model gets it wrong.

The platform has fixed structures, so this reads them directly:

- a form (classic or portal) through ``g_form``: every visible field with its
  label, value, mandatory / read-only flags, and the mandatory fields still
  empty. Portal forms expose the same API through ``sp-variable-layout``'s
  ``getGlideForm()`` (measured on PDI: form page and catalog item).
- a classic list through its table attributes (``glide_table``, ``query``,
  ``first_row`` / ``last_row`` / ``total_rows``) and row ``sys_id`` attributes.
- the buttons a user can press now: form UI actions with their action names,
  and the visible buttons of the content area (headers and navigation left out).
- platform messages: classic output messages and field messages, portal alerts.
- portal: the page id and the widgets on it (``sn-atf-area``).

Text only, bounded, never throws. What it could not read it leaves out; the
caller still has ``snapshot`` and ``screenshot`` for what a structure cannot say.
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

SCREEN_SCRIPT = r"""
() => {
  const MAX_FIELDS = 60, MAX_BUTTONS = 25, MAX_ROWS = 5, MAX_CHARS = 80;
  const clip = (s, n) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim().slice(0, n || MAX_CHARS);
  const visible = el => {
    if (!el || !el.getClientRects || !el.getClientRects().length) return false;
    if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
    return !(el.closest && el.closest('[aria-hidden="true"],[inert]'));
  };
  const text = el => clip(el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '');
  const out = {};
  const call = (fn, ...a) => { try { return fn(...a); } catch (e) { return undefined; } };

  // ---------- form (classic g_form, or a portal form's GlideForm) ----------
  let gf = null, where = '';
  if (typeof g_form !== 'undefined' && g_form && g_form.getTableName) { gf = g_form; where = 'classic'; }
  else if (window.angular) {
    for (const el of document.querySelectorAll('sp-variable-layout')) {
      if (!visible(el)) continue;
      const s = call(() => angular.element(el).scope());
      const g = s && s.getGlideForm && call(() => s.getGlideForm());
      if (g && g.getFieldNames) { gf = g; where = 'portal'; break; }
    }
  }
  if (gf) {
    const form = {ui: where};
    const table = call(() => gf.getTableName());
    if (table) form.table = table;
    if (where === 'classic') {
      form.sys_id = call(() => gf.getUniqueValue()) || '';
      form.new_record = !!call(() => gf.isNewRecord());
      const view = call(() => gf.getViewName());
      if (view) form.view = view;
      const num = call(() => gf.getValue('number'));
      if (num) form.number = num;
    }
    let names = [];
    if (gf.getFieldNames) names = call(() => gf.getFieldNames()) || [];
    else if (gf.elements) names = gf.elements.map(e => e.fieldName);
    const fields = [], hidden = [];
    for (const name of names) {
      if (!name) continue;
      // Hidden means hidden BY THE FORM (UI policy, setDisplay), not "on a tab
      // that is not selected": a field on another section is still on the form,
      // so it is listed and tagged, never dropped.
      let shown, offTab = false;
      const row = where === 'classic' ? document.getElementById('element.' + table + '.' + name) : null;
      if (row) {
        shown = getComputedStyle(row).display !== 'none' && row.style.display !== 'none';
        offTab = shown && !visible(row);
      } else {
        shown = call(() => gf.isFieldVisible ? gf.isFieldVisible(name) : gf.isVisible(name));
        if (shown === undefined) shown = true;  // unknown: list it rather than lose it
      }
      // Journal fields (comments, work_notes) hide their own row and take input
      // in the activity stream box on classic forms: on the form, not hidden.
      let journal = false;
      if (!shown && row && document.querySelector('[data-stream-text-input="' + name + '"], #activity-stream-' + name + '-textarea')) {
        shown = true; journal = true;
      }
      if (!shown) { hidden.push(name); continue; }
      if (fields.length >= MAX_FIELDS) { form.fields_truncated = true; continue; }
      const label = clip(call(() => gf.getLabelOf(name)) || '', 40);
      const raw = call(() => gf.getValue(name));
      let shownValue = raw;
      if (where === 'classic') {
        const box = call(() => gf.getDisplayBox(name));
        const ctrl = call(() => gf.getControl(name));
        if (box && box.value != null && box.value !== '') shownValue = box.value;
        else if (ctrl && ctrl.tagName === 'SELECT' && ctrl.selectedIndex >= 0) shownValue = ctrl.options[ctrl.selectedIndex].text;
      } else {
        const d = call(() => gf.getDisplayValue(name));
        if (d != null && d !== '') shownValue = d;
      }
      let line = (label && label !== name ? `${label} (${name})` : name) + ' = ';
      const sv = clip(shownValue), rv = clip(raw, 40);
      line += sv ? JSON.stringify(sv) : '""';
      // The stored value only when it says something the shown one does not:
      // compared whole, since a clipped copy of the same text never matched.
      if (rv && String(raw) !== String(shownValue) && rv.length <= 40) line += ` <${rv}>`;
      const flags = [];
      // Empty is judged on the stored value: a choice shows "-- None --" when empty.
      if (call(() => gf.isMandatory(name))) flags.push(raw === '' ? 'MANDATORY-EMPTY' : 'mandatory');
      // Classic isReadOnly is (glideElement, control) and returns TRUE when the
      // control is missing — called with a name it answers "read-only" for
      // every field (measured). So classic asks with the real pair, and a field
      // with no control is marked unknown, never read-only.
      if (where === 'classic') {
        const ctrl = call(() => gf.getControl(name));
        if (!ctrl) flags.push('read-only?');
        else if (call(() => gf.isReadOnly(gf.getGlideUIElement(name), ctrl))) flags.push('read-only');
      } else if (call(() => gf.isReadOnly(name))) flags.push('read-only');
      if (where === 'portal') {
        // Portal text fields commit to g_form on blur (measured: typed text read
        // back as "" until Tab). The box and g_form disagreeing is said, or a
        // fill that worked reads as one that did not.
        const box = document.getElementById('sp_formfield_' + name);
        const typed = box && box.tagName !== 'SELECT' && box.type !== 'checkbox' && typeof box.value === 'string' ? box.value : null;
        if (typed && typed !== String(raw == null ? '' : raw) && typed !== String(shownValue == null ? '' : shownValue)) {
          flags.push(`typed ${JSON.stringify(clip(typed, 40))} not committed, Tab commits`);
        }
      }
      if (offTab) flags.push('other tab');
      if (journal) flags.push('journal, activity stream');
      if (flags.length) line += ' [' + flags.join(', ') + ']';
      fields.push(line);
    }
    form.fields = fields;
    if (hidden.length) form.hidden_fields = hidden.slice(0, 40).concat(hidden.length > 40 ? [`+${hidden.length - 40} more`] : []);
    const missing = where === 'classic' ? call(() => gf.getMissingFields()) : null;
    if (missing && missing.length) form.missing_mandatory = missing.slice(0, 20);
    if (where === 'classic') {
      // Related lists on the form: caption + rows, from the embedded list tables.
      const rl = [];
      for (const div of document.querySelectorAll('[tab_caption]')) {
        const tbl = div.querySelector('table[data-list_id][total_rows]');
        if (!tbl) continue;
        const cap = clip(div.getAttribute('tab_caption'), 40);
        const item = `${cap}: ${tbl.getAttribute('total_rows')} rows`;
        if (!rl.includes(item)) rl.push(item);
        if (rl.length >= 15) break;
      }
      if (rl.length) form.related_lists = rl;
    }
    out.form = form;
  }

  // ---------- classic list ----------
  const lists = [];
  for (const tbl of document.querySelectorAll('table[glide_table][total_rows]')) {
    if (!visible(tbl) || (gf && where === 'classic' && tbl.closest('[tab_caption]'))) continue;
    const cols = [...tbl.querySelectorAll('thead th[name]')].map(h => h.getAttribute('name')).filter(n => n && n !== 'search');
    const rows = [];
    for (const tr of tbl.querySelectorAll('tr.list_row')) {
      if (rows.length >= MAX_ROWS) break;
      const cells = [...tr.cells].slice(2, 2 + Math.min(cols.length, 6)).map(c => clip(c.innerText, 30));
      rows.push(`${tr.getAttribute('sys_id') || ''}: ${cells.join(' | ')}`);
    }
    lists.push({
      table: tbl.getAttribute('glide_table'),
      query: clip(tbl.getAttribute('query'), 200),
      showing: `${tbl.getAttribute('first_row')}-${tbl.getAttribute('last_row')} of ${tbl.getAttribute('total_rows')}`,
      columns: cols.slice(0, 15),
      rows,
    });
    if (lists.length >= 3) break;
  }
  if (lists.length) out.lists = lists;

  // ---------- portal page ----------
  if (window.angular && document.querySelector('[sn-atf-area], .sp-page-root, section.page')) {
    const params = new URLSearchParams(location.search);
    const portal = {page: params.get('id') || ''};
    const widgets = [];
    for (const w of document.querySelectorAll('[sn-atf-area]')) {
      const n = clip(w.getAttribute('sn-atf-area'), 50);
      if (n && visible(w) && !widgets.includes(n)) widgets.push(n);
      if (widgets.length >= 20) break;
    }
    if (widgets.length) portal.widgets = widgets;
    out.portal = portal;
  }

  // ---------- buttons a user can press now ----------
  const buttons = [];
  let buttonsCut = false;
  const push = b => {
    if (!b || buttons.includes(b)) return;
    if (buttons.length >= MAX_BUTTONS) { buttonsCut = true; return; }
    buttons.push(b);
  };
  for (const b of document.querySelectorAll('button.form_action_button, #sysverb_new, .navbar_ui_actions button')) {
    if (!visible(b)) continue;
    const t = text(b);
    const id = (b.id || '').replace(/_bottom$/, '');
    if (t) push(id && id !== t ? `${t} #${id}` : t);
  }
  // Field helpers (lookup, unlock, preview) belong to the field already listed.
  const SKIP = '[id^="element."],header,nav,.navbar,[role=navigation],sp-header,footer,thead,.list_header,[role=dialog],[role=alertdialog],.column_head';
  const walk = root => {
    for (const el of root.querySelectorAll('button,a.btn,[role=button],input[type=submit],input[type=button]')) {
      if (buttonsCut) return;
      if (el.classList.contains('form_action_button') || el.closest(SKIP) || !visible(el)) continue;
      const t = text(el);
      if (!t || t.length < 2) continue;
      push(t);
    }
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot && !buttonsCut) walk(el.shadowRoot);
  };
  call(() => walk(document));
  if (buttons.length) out.buttons = buttons;
  if (buttonsCut) out.buttons_truncated = true;

  // ---------- platform messages ----------
  const msgs = [];
  for (const m of document.querySelectorAll('.outputmsg_container:not(.outputmsg_hide) .outputmsg')) {
    if (!visible(m)) continue;
    const kind = /outputmsg_error/.test(m.className) ? 'error' : /outputmsg_warning/.test(m.className) ? 'warning' : 'info';
    const t = clip(m.innerText, 160);
    if (t) msgs.push(`${kind}: ${t}`);
  }
  for (const m of document.querySelectorAll('.fieldmsg-container .fieldmsg, .fieldmsg')) {
    if (!visible(m)) continue;
    const row = m.closest('[id^="element."]');
    const field = row ? row.id.split('.').pop() : '';
    const t = clip(m.innerText, 120);
    if (t) msgs.push(`field ${field}: ${t}`.replace('field : ', 'field: '));
  }
  for (const m of document.querySelectorAll('.alert')) {
    if (!visible(m) || m.closest('header,nav')) continue;
    const t = clip(m.innerText, 160);
    if (t) msgs.push(t);
  }
  const uniq = [...new Set(msgs)].slice(0, 10);
  if (uniq.length) out.messages = uniq;
  return out;
}
"""


def _merge(into: Dict[str, Any], part: Dict[str, Any]) -> None:
    for key, value in part.items():
        if isinstance(value, list):
            have: List[Any] = into.setdefault(key, [])
            have += [v for v in value if v not in have]
        elif key not in into:
            into[key] = value


def read_screen(page: Any) -> Dict[str, Any]:
    """The screen's ServiceNow structure, over the page and its frames.

    Never raises. ``{}`` means every frame was read and none held a form, list,
    portal page, button or message; an unreadable page says ``unread``.
    """
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        frames = [page]
    merged: Dict[str, Any] = {}
    read_any = False
    last_error = ""
    # The classic form/list lives in gsft_main under the Next Experience shell;
    # the shell itself carries nothing this reads, so frame order does not matter.
    for frame in frames[:6]:
        try:
            part = frame.evaluate(SCREEN_SCRIPT)
        except Exception as exc:  # noqa: BLE001 - detached or navigating frame
            last_error = str(exc)[:120]
            continue
        if isinstance(part, dict):
            read_any = True
            _merge(merged, part)
    if not read_any:
        logger.debug("Could not read the screen structure: %s", last_error)
        return {"unread": last_error or "no readable frame"}
    return merged


def _field_name(line: str) -> str:
    """``Label (name) = ...`` or ``name = ...`` -> name."""
    head = line.split(" = ", 1)[0]
    if head.endswith(")") and " (" in head:
        return head.rsplit(" (", 1)[1][:-1]
    return head


# page url -> the screen last returned, so an unchanged form is not re-sent.
_LAST_SCREEN: Dict[str, Dict[str, Any]] = {}


def _url_key(page: Any) -> str:
    try:
        return str(page.url).split("#", 1)[0]
    except Exception:  # noqa: BLE001
        return ""


def read_screen_whole(page: Any) -> Dict[str, Any]:
    """read_screen, always whole, remembered so the next act can send a diff.

    For inspect: a read is a request to look, so it is never a diff — but what
    the caller has now seen is the baseline the following act compares to.
    """
    screen = read_screen(page)
    key = _url_key(page)
    if key and "unread" not in screen:
        _LAST_SCREEN[key] = screen
    return screen


def read_screen_delta(page: Any) -> Dict[str, Any]:
    """read_screen, but a form already reported at this URL comes back as a diff.

    The first read of a record is whole. After that, ``fields`` carries only the
    lines that changed (``fields_unchanged`` counts the rest), so a click that
    moves one value costs one line, not the whole form.
    """
    screen = read_screen(page)
    key = _url_key(page)
    if not key or "unread" in screen:
        return screen
    previous = _LAST_SCREEN.get(key)
    _LAST_SCREEN[key] = screen
    form, before = screen.get("form"), (previous or {}).get("form")
    if not form or not before:
        return screen
    if (form.get("table"), form.get("sys_id")) != (before.get("table"), before.get("sys_id")):
        return screen
    old = set(before.get("fields") or [])
    fields = form.get("fields") or []
    changed = [f for f in fields if f not in old]
    out = dict(screen)
    new_names = {_field_name(f) for f in fields}
    gone = sorted({_field_name(f) for f in old} - new_names)
    slim = {**form, "fields": changed, "fields_unchanged": len(fields) - len(changed)}
    if gone:
        # A field that left the form (hidden by a policy, say) changes nothing in
        # the lines that remain, so without this a diff would read as complete.
        slim["fields_gone"] = gone
    out["form"] = slim
    return out
