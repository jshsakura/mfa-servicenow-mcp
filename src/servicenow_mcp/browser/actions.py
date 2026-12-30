"""Drive the shared window: click, type, wait — a batch per attach.

Why a batch rather than one action per call
-------------------------------------------
"Fill the description, save, wait for the toast" is one intention. Sending it
as three tool calls costs three CDP attaches, three round-trips through the
model, and — worse — leaves the page half-driven if the model gets distracted
between steps. A list of steps executes in one attach, stops at the first
failure, and reports what got done.

The batch is also what makes the answer worth reading: the events the actions
caused are drained in the same attach, so a call returns "clicked Save; that
POST went out twice, 23ms apart" rather than a bare ok. Acting and observing
were always the same question.

Fail-fast, not best-effort
--------------------------
A step that fails stops the batch. Continuing would run "click Save" against a
page that never got the value it was supposed to save, and the report would
show a successful save of the wrong thing — the failure mode this feature
exists to catch, manufactured by the tool itself.

Frames
------
ServiceNow puts real forms inside ``gsft_main``, and login pages inside IdP
iframes. Every selector is resolved against the page AND its frames, in order,
so a caller never has to know which document an element lives in. Resolution is
polled rather than instant: after a click that navigates, the next element does
not exist yet, and waiting is what a person does.

Session steps
-------------
``impersonate`` and ``end_impersonation`` are steps rather than a separate tool
because becoming a user is never the point on its own — "be that user, open
this page, click Save, see whether the ACL bites" is one intention, and running
it as several tool calls is how the wrong user ends up being tested. They change
the whole window's session, which every MCP session shares; impersonate.py has
the details and holds the marker that lets any session end what another started.

Running server-side code
------------------------
A handful of pages in ServiceNow turn a click into arbitrary server-side
execution, and ``fill`` + ``click`` reaches them. Doing that is allowed — it is
just not something to arrive at sideways, so an unapproved batch stops rather
than runs: before the first step when the window is already sitting on such a
page, and again before each activating step, because a click can navigate onto
one mid-batch. Both checks read the LIVE ``page.url``, which is why they live
here and not in the tool layer: a pre-flight can only see where the window was.
``allow_server_script`` is the caller's approval arriving from there. See
server_scripts.py.

Dialogs
-------
A native ``confirm()`` blocks the page and would hang the batch. Playwright's
default is to dismiss it, which would silently cancel the very action that was
just requested — so dialogs are ACCEPTED and reported. The window is on the
user's screen and the click was explicit; pretending it did not happen is the
one option that helps nobody.

They are answered INSIDE the page (alert/confirm/prompt and the "leave site?" of
a beforeunload handler, wrapped in every frame
for the length of the batch, then given back), so the browser never draws its
own dialog: a native one pulls the window in front of the user's work, and any
other session's connection could cancel it before this one accepted. The CDP
accept remains only for a document a step opened after the wrap went in.
"""

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

from ..utils.deploy_ledger import ALTERED, INTACT, check_file_integrity, read_origin
from ._offload import cdp_browser, require_playwright, run_off_loop
from .capture import (
    NoPageFound,
    _active_instance_page,
    _arm_tabs,
    _dirty_fields,
    _drain,
    _effective_user,
    _install_probe,
    _on_instance,
    _page_title,
    _screenshot,
    _set_activity,
    no_page_message,
)
from .evaluate import _frame_label, run_in_frames, run_in_page
from .impersonate import END_IMPERSONATION_ACTION, IMPERSONATE_ACTION, become, restore
from .journal import FOCUSED_JS, FORM_RECORD_EXPR, TARGET_JS
from .keep_awake import AFTER_LAST_BATCH_S, hold
from .login import _live_url, sign_in_state
from .page_state import read_page_state, read_page_state_raw
from .painting import not_drawing
from .probe import busy_script
from .server_scripts import ACTIVATING_ACTIONS, ServerScriptBlocked
from .server_scripts import rejection as script_rejection
from .server_scripts import surface_for_url
from .sn_screen import read_screen, read_screen_delta
from .snapshot import REF_PREFIX, as_selector
from .snapshot import take as take_snapshot
from .window import WindowState

logger = logging.getLogger(__name__)


# Per-step budget: how long to wait for the element, and for the action itself.
# 5s, not 10: in one live Workflow Studio session ten misses each burned the full
# 10s (100s of 375s). An element that is coming shows up well inside 5s; one
# that is not gets the near matches below sooner. timeout_ms raises it per step.
DEFAULT_STEP_TIMEOUT_MS = 5_000
MAX_STEP_TIMEOUT_MS = 60_000

# An explicit pause between steps ("give the form a second to react"). Capped
# because sleeping is the one thing a step can do that nothing can interrupt.
MAX_WAIT_MS = 30_000

# Actions that need an element, mapped to the argument they additionally need.
ACTIONS_NEEDING_SELECTOR = frozenset(
    {
        "focus",
        "click",
        "double_click",
        "fill",
        "select",
        "check",
        "uncheck",
        "hover",
        "scroll_to",
        "wait_for",
        "drag",
        "upload",
    }
)
ACTIONS_NEEDING_VALUE = frozenset(
    {"fill", "select", "type", "goto", "eval", "expect", "upload", IMPERSONATE_ACTION}
)

# Puts a file from this machine into a page's <input type=file>, the way the
# OS file picker would. Before it, imports were done by serving the file on a
# local port and fetching it from the page with eval — which Chrome's local
# network access permission blocks (denied, live 2026-12-16), and which ran
# arbitrary JS to do what a person does with a dialog.
UPLOAD_ACTION = "upload"

# Input steps, after which the page is given time to react before the next step.
# Measured in one live Workflow Studio session: 110 act calls held 203 fixed
# `wait`s (275s in all) guessed at 300-2500ms after keypresses — too short and
# the next step missed its element, too long and the time was simply gone. The
# page says when it is done: what it shows stops changing and the requests the
# step started come back. Capped, because a page that never stops is not a
# reason to stall the batch.
#
# goto/reload too: they return at DOMContentLoaded, before a portal page has
# drawn its widgets. One day of test runs (askme, 2026-12-10) put a fixed wait
# between goto and the next read 172 times — 3.5s median, guessed.
SETTLING_ACTIONS = frozenset(
    {
        "goto",
        "reload",
        "click",
        "double_click",
        "fill",
        "select",
        "check",
        "uncheck",
        "hover",
        "press",
        "type",
        "drag",
        UPLOAD_ACTION,
    }
)
SETTLE_CAP_MS = 3_000
SETTLE_QUIET_MS = 300
# Only requests opened this recently hold a step: a long poll opened minutes
# ago is not something this keypress is waiting on.
SETTLE_RECENT_MS = 2_500
_SETTLE_POLL_S = 0.1

# `expect` checks the page mid-batch and stops it when it is not where the plan
# assumed. Without it a caller could not verify between keypresses, so it sent
# two or three per call and looked — the same session split every "add a step"
# into four or five round trips. Short default: the state is either there once
# the previous step settled or the plan is wrong, and 30s of waiting fixes
# neither.
EXPECT_DEFAULT_TIMEOUT_MS = 2_000
EXPECT_SCOPES = ("any", "focused", "listed", "gone")

# Page-level moves. A document load outlasts the element budget, and doing it with
# eval (`location.href=...`, 215 times in one week of logs) tears down the context
# the eval is running in, which then reports a navigation that worked as a failure.
NAVIGATION_ACTIONS = frozenset({"goto", "reload"})
MIN_NAVIGATION_TIMEOUT_MS = 30_000

# Runs arbitrary JavaScript in the signed-in window. Gated by a second explicit
# approval at the tool layer (see browser_debug_tools.py) — the tool-level
# confirm covers "you are driving the page", this covers "you are running code".
EVAL_ACTION = "eval"

# The two steps that change WHO the window is rather than what the page shows.
# They are ordinary steps on purpose: "become this user, open that page, click
# Save, see the ACL error" is one intention, and splitting it across tool calls
# is how the model ends up testing the wrong user. See impersonate.py.
SESSION_ACTIONS = frozenset({IMPERSONATE_ACTION, END_IMPERSONATION_ACTION})

SUPPORTED_ACTIONS: Tuple[str, ...] = (
    "click",
    "double_click",
    "fill",
    "select",
    "check",
    "uncheck",
    "hover",
    "focus",
    "press",
    "type",
    "scroll_to",
    "drag",
    "wait_for",
    "wait",
    "expect",
    "goto",
    "reload",
    UPLOAD_ACTION,
    EVAL_ACTION,
    IMPERSONATE_ACTION,
    END_IMPERSONATION_ACTION,
)

_RESOLVE_POLL_S = 0.15

# Child frames a wait_for condition is also asked in (gsft_main and its kin).
MAX_CONDITION_FRAMES = 8


class _OnlyHidden(LookupError):
    """The selector matched, but no match is visible. Carries how many it matched."""

    def __init__(self, matched: int) -> None:
        super().__init__(str(matched))
        self.matched = matched


class _StaleRef(LookupError):
    """An ``aria-ref=`` the page no longer has: the snapshot it came from is older than the page."""


def _resolve_ref(page: Any, selector: str) -> Any:
    """The one element a ref names, looked up once.

    A ref is a pointer into a snapshot, not a description that a later page could
    come to match, so waiting for it only delays the answer. Asked of the page,
    never per frame: the `f1` in `f1e2` already says which frame.
    """
    try:
        matches = page.locator(selector)
        if matches.count():
            return matches.first
    except Exception as exc:  # noqa: BLE001 - "Invalid frame in aria-ref" and kin
        raise _StaleRef(selector) from exc
    raise _StaleRef(selector)


class ActionError(RuntimeError):
    """A step could not be carried out. Carries the step index for the report."""

    def __init__(
        self, message: str, *, index: int, near: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        super().__init__(message)
        self.index = index
        self.near = near or []


def _targets(page: Any) -> Sequence[Any]:
    targets: List[Any] = [page]
    try:
        for frame in page.frames:
            if frame is not page.main_frame:
                targets.append(frame)
    except Exception as exc:  # noqa: BLE001 - a detached frame is not fatal
        logger.debug("Could not enumerate frames: %s", exc)
    return targets


def _has(target: Any, selector: str) -> bool:
    try:
        return target.locator(selector).count() > 0
    except Exception:  # noqa: BLE001 - invalid selector for this engine, or torn-down frame
        return False


def _first_visible(target: Any, selector: str) -> Any:
    """The first VISIBLE match in this document, ``None`` if every match is hidden.

    Raises when visibility could not be read, which is not the same as hidden:
    the caller falls back to the plain first match rather than claim anything.
    Asked of Playwright as one filter rather than element by element, so no number
    of hidden copies in front of the visible one can hide it.
    """
    visible = target.locator(f"{selector} >> visible=true")
    return visible.first if visible.count() else None


def _any_visible(page: Any, selector: str, *, unreadable: bool) -> bool:
    """Whether a match is visible now.

    ``unreadable`` is the answer when visibility could not be read. A wait for
    visible passes False, so it keeps waiting and times out rather than report
    something it never saw; a wait for hidden passes True, for the same reason.
    """
    for target in _targets(page):
        if not _has(target, selector):
            continue
        try:
            if _first_visible(target, selector) is not None:
                return True
        except Exception:  # noqa: BLE001 - torn-down frame, or a selector engine quirk
            if unreadable:
                return True
    return False


# `[aria-label="Add action, …"]` against a button labelled "Add Action, …" — the
# commonest miss in one live Workflow Studio hour (labels are typed from memory,
# and the builder capitalises them). Each one waited out its whole timeout while
# near_matches named the right element. Attribute values compare case-sensitively
# in CSS unless the selector carries ` i`.
_ATTR_EQUALS = re.compile(r"""\[\s*([\w-]+)\s*([*^$|~]?=)\s*(["'])(.*?)\3\s*\]""")
_NTH_SUFFIX = re.compile(r"\s*>>\s*nth=(-?\d+)\s*$")


FIELD_PREFIX = "field="
_FIELD_NAME = re.compile(r"^[\w.:-]+$")
_DOTTED_ID = re.compile(r"^#([\w-]+(?:\.[\w-]+)+)$")


def field_selector(name: str) -> str:
    """CSS for the input a user types into for field *name*, in any ServiceNow UI.

    Measured on PDI (incident form, portal form page, catalog item): classic
    controls are ``<table>.<name>`` and, for references, the visible
    ``sys_display.<table>.<name>``; portal and catalog variables are
    ``sp_formfield_<name>``, one each; a classic journal field takes input in the
    activity stream box. Hidden copies match too, and the resolver takes the
    visible one — the same rule as every other selector.
    """
    n = name.replace('"', "")
    return ", ".join(
        [
            f'input[id$=".{n}"]:not([type=hidden])',
            f'select[id$=".{n}"]',
            f'textarea[id$=".{n}"]',
            f'[id="sp_formfield_{n}"]',
            f'[data-stream-text-input="{n}"]',
        ]
    )


def step_selector(selector: str) -> str:
    """What a step's selector resolves as: a snapshot ref, a field name, or as given.

    ``field=caller_id`` is the field name ``screen`` reports, so a caller that
    read the screen never has to learn the DOM to type into it.
    """
    if selector.startswith(FIELD_PREFIX):
        name = selector[len(FIELD_PREFIX) :].strip()
        if not _FIELD_NAME.match(name):
            raise ValueError(
                f"field= takes a field name as screen lists it (e.g. field=caller_id), got {name!r}."
            )
        return field_selector(name)
    return as_selector(selector)


def dotted_id_selector(selector: str) -> Optional[str]:
    """``#incident.short_description`` read as the id it names, or None.

    Classic ServiceNow ids contain dots, so the CSS a caller writes for one
    parses as an id plus classes and matches nothing. Only a fallback: tried when
    the selector as written matched nothing, because ``#a.b`` is also valid CSS
    for id a with class b.
    """
    match = _DOTTED_ID.match(selector.strip())
    return f'[id="{match.group(1)}"]' if match else None


def caseless_selector(selector: str) -> Optional[str]:
    """The same selector with every quoted attribute value compared ignoring case.

    None when there is nothing to relax: a ref, or no quoted attribute value, or
    one that already carries the ` i` flag. An `nth` other than the first/last
    is not relaxed either — another element that only differs in case would
    shift the index, and the step would act on a neighbour.
    """
    if selector.startswith(REF_PREFIX):
        return None
    nth = _NTH_SUFFIX.search(selector)
    if nth and nth.group(1) not in ("0", "-1"):
        return None
    base = selector[: nth.start()] if nth else selector
    relaxed = _ATTR_EQUALS.sub(
        lambda m: f"[{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}{m.group(3)} i]", base
    )
    return relaxed if relaxed != base else None


def _only_caseless_match(page: Any, relaxed: str, *, need_visible: bool) -> Any:
    """The element ``relaxed`` names, when exactly one in the whole page does.

    Two or more is not a guess this makes: the caller named one element, and case
    is the only thing that told them apart.
    """
    found: List[Any] = []
    for target in _targets(page):
        if not _has(target, relaxed):
            continue
        try:
            matches = target.locator(f"{relaxed} >> visible=true" if need_visible else relaxed)
            count = matches.count()
        except Exception:  # noqa: BLE001 - unknown is not a match
            return None
        found.extend(matches.nth(i) for i in range(min(count, 2)))
        if len(found) > 1:
            return None
    return found[0] if len(found) == 1 else None


def _resolve_locator(
    page: Any,
    selector: str,
    timeout_ms: int,
    *,
    need_visible: bool,
    notes: Optional[Dict[str, Any]] = None,
) -> Any:
    """The element a step should act on, waiting for it across page and frames.

    Portal pages keep hidden copies of the same markup (modals, inactive tabs), so
    "the first match" is routinely an element nobody can click. Taking it meant the
    step waited out its whole timeout on a hidden node while a visible one sat right
    there: 187 calls in one week of logs carried ``>> visible=true`` to get round it.

    Polling instead of ``wait_for_selector`` because that call is per-document:
    running it on every frame would multiply the timeout by the frame count,
    and running it only on the main frame would miss ``gsft_main`` entirely.

    Raises ``LookupError`` when nothing matches and :class:`_OnlyHidden` when
    everything that matches is hidden, because those need different fixes.
    """
    if selector.startswith(REF_PREFIX):
        return _resolve_ref(page, selector)
    deadline = time.time() + max(0.0, timeout_ms / 1000.0)
    relaxed = caseless_selector(selector)
    as_id = dotted_id_selector(selector)
    hidden = 0
    while True:
        hidden = 0
        seen = False
        for target in _targets(page):
            if not _has(target, selector):
                continue
            seen = True
            matches = target.locator(selector)
            if not need_visible:
                return matches.first
            try:
                visible = _first_visible(target, selector)
            except Exception as exc:  # noqa: BLE001 - unknown is not hidden; do not guess
                logger.debug("Could not read visibility of %s: %s", selector, exc)
                return matches.first
            if visible is not None:
                return visible
            hidden += matches.count()
        if not seen and as_id:
            for target in _targets(page):
                if _has(target, as_id):
                    if notes is not None:
                        notes["matched_as_id"] = as_id
                    return _resolve_locator(
                        page,
                        as_id,
                        max(0, int((deadline - time.time()) * 1000)),
                        need_visible=need_visible,
                        notes=notes,
                    )
        if not seen and relaxed:
            # Same wait, same deadline: only what counts as a match is wider, and
            # only to one element. Said in the step, so the caller fixes its label.
            only = _only_caseless_match(page, relaxed, need_visible=need_visible)
            if only is not None:
                if notes is not None:
                    notes["matched_ignoring_case"] = relaxed
                return only
        if time.time() >= deadline:
            if hidden:
                raise _OnlyHidden(hidden)
            raise LookupError(selector)
        time.sleep(_RESOLVE_POLL_S)


# Where a classic form field sits on a tab that is not selected: the caption of
# that tab, when exactly one tab head carries it. Measured on PDI: the row
# ``element.<table>.<field>`` sits inside ``span.tabs2_section[tab_caption]``,
# display:none until its head (``.tabs2_tab`` > ``.tab_caption_text``) is
# clicked; only the selected head carries aria-controls, so the caption is the
# one link between them. A form without tabs, or a field already shown, is null.
_FIELD_TAB_JS = r"""
(name) => {
  const rows = [...document.querySelectorAll('[id^="element."]')]
    .filter(r => { const p = r.id.split('.'); return p.length === 3 && p[2] === name; });
  for (const row of rows) {
    const sec = row.closest('.tabs2_section');
    if (!sec || getComputedStyle(sec).display !== 'none') continue;
    const caption = (sec.getAttribute('tab_caption') || '').trim();
    if (!caption) return {unresolved: true};
    const heads = [...document.querySelectorAll('.tabs2_tab')].filter(h =>
      ((h.querySelector('.tab_caption_text') || h).innerText || '').trim() === caption);
    if (heads.length !== 1) return {caption, unresolved: true};
    for (const h of document.querySelectorAll('[data-mcp-reveal]')) h.removeAttribute('data-mcp-reveal');
    heads[0].setAttribute('data-mcp-reveal', '1');
    return {caption};
  }
  return null;
}
"""
_FIELD_TAB_SHOWN_JS = r"""
(name) => [...document.querySelectorAll('[id^="element."]')].some(r => {
  const p = r.id.split('.');
  const sec = r.closest('.tabs2_section');
  return p.length === 3 && p[2] === name && sec && getComputedStyle(sec).display !== 'none';
})
"""
_REVEAL_MARK = "[data-mcp-reveal]"


def _reveal_field_tab(page: Any, field: str) -> Optional[str]:
    """Click the form tab that holds ``field`` when it is not the selected one.

    What a user does before typing into a field on "Resolution Information": the
    same click, on the one head whose caption names that section. Anything less
    than one certain head (no caption, two heads alike, a read that failed) does
    nothing here, and the step goes on to report the field as hidden.
    """
    for target in _targets(page):
        try:
            found = target.evaluate(_FIELD_TAB_JS, field)
        except Exception as exc:  # noqa: BLE001 - a frame we cannot read decides nothing
            logger.debug("Could not read form tabs: %s", exc)
            continue
        if not found or found.get("unresolved"):
            continue
        caption = str(found.get("caption") or "")
        try:
            target.locator(_REVEAL_MARK).first.click(timeout=3000)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if target.evaluate(_FIELD_TAB_SHOWN_JS, field):
                    return caption
                time.sleep(_RESOLVE_POLL_S)
        except Exception as exc:  # noqa: BLE001 - the hidden-field error still follows
            logger.debug("Could not open form tab %r: %s", caption, exc)
        finally:
            try:
                target.evaluate(
                    "() => document.querySelectorAll('[data-mcp-reveal]')"
                    ".forEach(h => h.removeAttribute('data-mcp-reveal'))"
                )
            except Exception:  # noqa: BLE001 - a leftover mark changes nothing on the page
                pass
        return None
    return None


# Actions that need the element to accept input; a disabled one never will.
_NEEDS_ENABLED = frozenset({"click", "double_click", "fill", "select", "check", "uncheck"})
# How long a found-but-disabled element gets to enable itself (a button that
# enables a beat after the last field is filled) before the step says why.
_ENABLE_GRACE_S = 1.5
_TEXT_IN_SELECTOR = re.compile(
    r"""(?:text(?:-is)?\s*=\s*|has-text\(\s*|text-is\(\s*)['"]?/?\^?\\?s?\*?([^'")/$>]+)"""
)
# `[aria-label*="History" i]` — an icon button's only name is often an attribute.
_ATTR_IN_SELECTOR = re.compile(r"""\[[\w-]+\s*[*^$~|]?=\s*['"]([^'"]+)['"]""")
# Where an icon button keeps its name. Text probes cannot see these.
_LABEL_ATTRS = ("aria-label", "title", "data-tooltip", "data-tooltip-content")
# Playwright's own reason, from the call log a failed action raises with.
_ACTION_REASONS = (
    ("not enabled", "it is disabled"),
    ("intercepts pointer events", "another element covers it"),
    ("not stable", "it is still moving (animating)"),
    ("outside of the viewport", "it is outside the viewport"),
    ("not visible", "it is not visible"),
)


def _stale_ref_message(selector: str) -> str:
    return (
        f"'{selector}' is not on the page any more: refs belong to the last snapshot, "
        "and the page has changed (or another session snapshotted) since. Nothing was done. "
        "Take inspect_debug_window(snapshot=...) again and use the new ref."
    )


def _reason_of(message: str) -> str:
    low = message.lower()
    for needle, said in _ACTION_REASONS:
        if needle in low:
            return said
    return ""


# Playwright's call log names the element in the way, far past the 200 characters
# of it the message keeps: "<div class="modal-backdrop in"></div> intercepts
# pointer events". "another element covers it" without it cost a probe per miss.
_COVER = re.compile(r"(<[a-z][^>\n]{0,200}>)[^\n]*?intercepts pointer events")


def _cover_of(message: str) -> str:
    found = _COVER.findall(message or "")
    return found[-1][:160] if found else ""


# What is on top of the element's centre, related to it: "self", "child" (the
# element's own descendant: the event bubbles through the element, so it is the
# same click), "container" (an ancestor that takes the pointer for it — a text
# span inside a clickable <li>), or "other" (a backdrop, an unrelated overlay).
# Walks shadow roots, since `contains` stops at each one.
_COVER_RELATION_JS = r"""
(el) => {
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  const root = el.getRootNode();
  let hit = (root.elementFromPoint ? root : document).elementFromPoint(x, y);
  while (hit && hit.shadowRoot) {
    const deeper = hit.shadowRoot.elementFromPoint(x, y);
    if (!deeper || deeper === hit) break;
    hit = deeper;
  }
  if (!hit) return {relation: 'other'};
  const within = (outer, inner) => {
    for (let n = inner; n; n = n.parentNode || n.host) if (n === outer) return true;
    return false;
  };
  const tag = '<' + hit.tagName.toLowerCase() + (hit.id ? ' id="' + hit.id + '"' : '') + '>';
  if (hit === el) return {relation: 'self', tag};
  if (within(el, hit)) return {relation: 'child', tag};
  // A control's own <label>: clicking it activates the control (HTML), and a
  // classic checkbox is drawn by its label, which sits on top of the input.
  if ([...(el.labels || [])].some(l => within(l, hit))) return {relation: 'label', tag};
  if (within(hit, el)) return {relation: 'container', tag};
  return {relation: 'other', tag};
}
"""


def _click_through_own_cover(
    locator: Any, message: str, checked: Optional[bool] = None
) -> Optional[Dict[str, Any]]:
    """Click where a user would, when what covers the element is part of it.

    A user's click lands on whatever is on top. When that is the element's own
    child, the click reaches the element anyway; when it is its container (a
    label span with pointer-events:none inside a clickable row), the container
    is what any user's click there reaches. Either way the same point is
    clicked, through the real mouse, and the step says which element took it.
    The control's own <label> (a classic checkbox is drawn by it) activates
    the control by definition. With ``checked`` (check/uncheck) the state is
    read back, and a box left in the wrong state is None: the error stands.
    Anything else on top — a backdrop, an unrelated overlay — is not clicked
    through: None, and the original error stands.
    """
    if "intercepts pointer events" not in (message or "").lower():
        return None
    try:
        found = locator.evaluate(_COVER_RELATION_JS)
    except Exception as exc:  # noqa: BLE001 - unread relation decides nothing
        logger.debug("Could not read what covers the element: %s", exc)
        return None
    relation = (found or {}).get("relation")
    if relation not in ("child", "container", "label"):
        return None
    if checked is not None and relation == "container":
        # A container is not proven to toggle the box; only its label is.
        return None
    try:
        if checked is not None and bool(locator.is_checked()) == checked:
            return {"already": "checked" if checked else "unchecked"}
        locator.click(force=True, timeout=3000)
        if checked is not None and bool(locator.is_checked()) != checked:
            return None
    except Exception as exc:  # noqa: BLE001 - the original error stands
        logger.debug("Click through own cover failed: %s", exc)
        return None
    tag = str(found.get("tag") or "")
    if relation == "label":
        return {"clicked_label": f"{tag}, the control's own label, draws it; clicked it"}
    if relation == "child":
        return {"clicked_through": f"{tag}, the element's own child, was on top; same click"}
    return {
        "clicked_container": (
            f"{tag} contains the element and takes its clicks; clicked there, as a user "
            "would. Check the result if the element had a handler of its own."
        )
    }


def _tick_own_covered_box(locator: Any, want: bool, timeout_ms: int) -> Optional[Dict[str, Any]]:
    """check/uncheck a box that its own label or wrapper sits on top of.

    A classic form draws the checkbox with its label, and some layouts leave
    the field's own wrapper over the input instead. Playwright's check waits
    its whole timeout on either, then fails. The label takes a click (HTML);
    past a wrapper the box takes Space on focus, as it does for a keyboard
    user (measured: every miss was then ticked that way by hand). The state is
    read back: a box not in the wanted state is None, and the normal check
    runs and reports. Something unrelated on top is never worked around.
    """
    try:
        found = locator.evaluate(_COVER_RELATION_JS, timeout=timeout_ms)
        relation = (found or {}).get("relation")
        if relation not in ("label", "container"):
            return None
        if bool(locator.is_checked()) == want:
            return {"already": "checked" if want else "unchecked"}
        if relation == "label":
            locator.click(force=True, timeout=3000)
        else:
            locator.focus(timeout=3000)
            locator.press("Space", timeout=3000)
        if bool(locator.is_checked()) != want:
            return None
    except Exception as exc:  # noqa: BLE001 - the normal check decides
        logger.debug("Could not tick past the box's own cover: %s", exc)
        return None
    tag = str(found.get("tag") or "")
    if relation == "label":
        return {"clicked_label": f"{tag}, the control's own label, draws it; clicked it"}
    return {"pressed_space": f"{tag}, the box's own wrapper, covers it; focused it, Space"}


def _log_tail(message: str) -> str:
    """Playwright's last word on a failed action: the end of its call log.

    The head of the log repeats the selector; what it was still waiting for
    when the time ran out is at the end.
    """
    head, _, log = (message or "").partition("Call log:")
    lines: List[str] = []
    for raw in log.splitlines():
        line = raw.strip().lstrip("- ").strip()
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    first = head.strip().splitlines()[0][:120] if head.strip() else ""
    if not lines:
        return first
    return f"{first} Last: {' | '.join(lines[-3:])[:320]}".strip()


def _landed_before_timeout(message: str, action: str) -> Optional[Dict[str, Any]]:
    """A click that was delivered, then timed out waiting on its own navigation.

    Playwright logs "<action> action done" only after the mouse events went to
    the element and the hit-target check passed; what it does next is wait for
    the main-frame navigation the click started. A classic form submit starts
    one that is replaced before it commits, so that wait ran out every time
    (8 of 8, the record saved each time) and a submit that worked was reported
    as a click that failed. The click is ok; where the page went is read by
    the settle after the step.
    """
    text = message or ""
    if "Timeout" not in text or f"{action} action done" not in text:
        return None
    return {"navigating": "clicked; the page was still navigating when the step's wait ended"}


def _text_of_selector(selector: str) -> str:
    found = _TEXT_IN_SELECTOR.search(selector or "") or _ATTR_IN_SELECTOR.search(selector or "")
    if not found:
        return ""
    # A regex selector (/^\s*\[sc_request\]\s*$/) keeps only its literal text.
    text = re.sub(r"\\[sSdDwWb][*+?]?", " ", found.group(1)).replace("\\", "")
    return " ".join(text.split())


def near_matches(page: Any, selector: str, limit: int = 6) -> List[Dict[str, Any]]:
    """Visible elements whose text resembles the selector's — what to click instead.

    A miss used to come back as "no element matched", and the next call was a
    DOM-walking evaluate to find out what WAS there. The page already knows.
    Never raises; [] when the selector carries no text or nothing resembles it.
    """
    text = _text_of_selector(selector)
    if not text:
        return []
    words = [w for w in re.split(r"\s+", text) if len(w) >= 2]
    # A label that ends in the element's own name changes when it is renamed:
    # Workflow Studio's "…Subflow after 9 - If" became "…after 9 - <label>" once
    # the If was labelled, and single-word probes ("Subflow") hit every add
    # button but that one. The head of the label is what stays, so it is tried
    # first — dropping one word at a time, never below three.
    tokens = text.split()
    heads = [" ".join(tokens[:n]) for n in range(len(tokens) - 1, max(2, len(tokens) - 4), -1)]
    probes = [text] + heads + sorted(set(words) - {text}, key=len, reverse=True)[:2]
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for probe in probes:
        quoted = probe.replace('"', '\\"')
        by_attr = ", ".join(f'[{a}*="{quoted}" i]' for a in _LABEL_ATTRS)
        for target in _targets(page):
            for kind in ("text", "attr"):
                try:
                    found = target.get_by_text(probe) if kind == "text" else target.locator(by_attr)
                    count = min(found.count(), 20)
                except Exception:  # noqa: BLE001 - a detached frame is simply skipped
                    continue
                for i in range(count):
                    item = _near_item(found.nth(i))
                    if not item or item["text"] in seen:
                        continue
                    seen.add(item["text"])
                    out.append(item)
                    if len(out) >= limit:
                        return out
        if out:
            return out
    return out


def _near_item(el: Any) -> Optional[Dict[str, Any]]:
    """One visible candidate as {text, tag, enabled}, named the way a selector can reach it."""
    try:
        if not el.is_visible():
            return None
        text = " ".join(el.inner_text(timeout=300).split())[:60]
        attr = ""
        for name in _LABEL_ATTRS:
            value = el.get_attribute(name, timeout=300)
            if value:
                attr = f'[{name}="{" ".join(value.split())[:60]}"]'
                break
        if not text and not attr:
            return None
        item: Dict[str, Any] = {
            "text": text or attr,
            "tag": str(el.evaluate("e => e.tagName.toLowerCase()")),
            "enabled": bool(el.is_enabled()),
        }
        if text and attr:
            item["attr"] = attr
        return item
    except Exception:  # noqa: BLE001
        return None


# Keys that CHOOSE in a listbox or menu, and the rows they choose among.
_CHOOSING_KEYS = frozenset({"Enter", "Space", " "})
_LIST_ROW_ROLES = ("option", "menuitem", "menuitemradio", "menuitemcheckbox", "treeitem")


def _is_list_row(locator: Any) -> bool:
    try:
        role = locator.get_attribute("role", timeout=300)
    except Exception:  # noqa: BLE001 - unreadable: press as asked
        return False
    return str(role or "").lower() in _LIST_ROW_ROLES


def _wait_enabled(locator: Any) -> bool:
    deadline = time.time() + _ENABLE_GRACE_S
    while True:
        try:
            if locator.is_enabled():
                return True
        except Exception:  # noqa: BLE001 - unreadable is not "disabled"; let the action try
            return True
        if time.time() >= deadline:
            return False
        time.sleep(_RESOLVE_POLL_S)


# Where on the drop target the pointer is released, as a fraction of its height.
# Editors that insert by position (a step list) read above/below from the pointer.
_DROP_AT = {"top": 0.15, "center": 0.5, "bottom": 0.85}
# Moves between press and release. Drag libraries start a drag only after the
# pointer has travelled a few pixels, and some track pointermove rather than
# the end point, so one jump from source to target never registers.
_DRAG_MOVES = 12


def _drag(page: Any, source: Any, target: Any, at: str, timeout_ms: int) -> Dict[str, Any]:
    """Press on ``source``, move in steps, release on ``target``: a person's drag.

    Raw mouse events rather than ``drag_to``: they are what a person produces, so
    HTML5 drag-and-drop and pointer-driven editors both see a real drag.
    """
    source.scroll_into_view_if_needed(timeout=timeout_ms)
    src = source.bounding_box()
    dst = target.bounding_box()
    if not src or not dst:
        raise RuntimeError("element is not visible (no bounding box)")
    sx, sy = src["x"] + src["width"] / 2, src["y"] + src["height"] / 2
    tx, ty = dst["x"] + dst["width"] / 2, dst["y"] + dst["height"] * _DROP_AT[at]
    mouse = page.mouse
    mouse.move(sx, sy)
    mouse.down()
    mouse.move(sx + 6, sy + 6, steps=3)
    mouse.move(tx, ty, steps=_DRAG_MOVES)
    time.sleep(0.2)  # the drop zone highlights on hover; release onto it, not before
    mouse.move(tx, ty + 1)
    mouse.up()
    return {"dropped_at": at}


def _same_instance_url(page: Any, destination: str, instance_host: str) -> str:
    """Resolve a goto target. It stays on this instance; other hosts have their own tab."""
    # Python reads `https://evil.example\\@host/` as host; a browser reads `\\` as `/`,
    # which makes it evil.example. Refused rather than resolved one way.
    if "\\" in destination or any(ord(char) < 32 for char in destination):
        raise ValueError(f"goto cannot use {destination!r}: backslash or control character.")
    base = _page_url(page)
    if not urlparse(base).hostname and instance_host:
        base = f"https://{instance_host}/"
    resolved = urljoin(base, destination)
    parsed = urlparse(resolved)
    current = (instance_host or urlparse(base).hostname or "").lower()
    # With no host to compare against, "matches" would mean nothing: refused.
    if (
        not current
        or parsed.scheme not in ("http", "https")
        or (parsed.hostname or "").lower() != current
    ):
        raise ValueError(
            f"goto stays on {current or 'this instance'}, and '{destination}' does not. "
            "Use open_debug_window for a page on another instance."
        )
    return resolved


def normalize(raw_actions: Sequence[Any]) -> List[Dict[str, Any]]:
    """Validate the batch before touching the browser.

    Every rejection here is one the model can fix without having driven the
    page halfway first, which is why validation is a separate pass rather than
    a check inside the loop.
    """
    if not raw_actions:
        raise ValueError("No actions given. Pass at least one action.")

    normalized: List[Dict[str, Any]] = []
    for index, raw in enumerate(raw_actions, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Action {index} must be an object, got {type(raw).__name__}.")
        name = str(raw.get("action") or "").strip().lower()
        if name not in SUPPORTED_ACTIONS:
            raise ValueError(
                f"Action {index}: unknown action '{name or '(missing)'}'. "
                f"Supported: {', '.join(SUPPORTED_ACTIONS)}."
            )
        selector = raw.get("selector")
        condition = name == "wait_for" and raw.get("value") is not None
        if condition and selector:
            raise ValueError(
                f"Action {index} ('wait_for') waits for a selector OR a JS condition in "
                "value, not both. Split it into two wait_for steps."
            )
        if name in ACTIONS_NEEDING_SELECTOR and not selector and not condition:
            if name == "wait_for":
                raise ValueError(
                    f"Action {index} ('wait_for') needs a selector, or a JS condition in value "
                    '(e.g. "g_form.getMissingFields().length == 0").'
                )
            raise ValueError(f"Action {index} ('{name}') needs a selector.")
        if name == "expect" and raw.get("value") is None and selector:
            # Sent as expect(selector='text=Edit flow') with no value in real
            # use: "this element is there". expect reads interaction state
            # (focus, popups, dialogs), not the page, so it is run as wait_for.
            gone = str(raw.get("state") or "").strip().lower() == "gone"
            name = "wait_for"
            raw = {
                **raw,
                "action": name,
                "state": "hidden" if gone else "visible",
                "timeout_ms": raw.get("timeout_ms") or EXPECT_DEFAULT_TIMEOUT_MS,
            }
        if name in ACTIONS_NEEDING_VALUE and raw.get("value") is None:
            how = " To empty the field pass value=''." if name == "fill" else ""
            raise ValueError(f"Action {index} ('{name}') needs a value.{how}")
        file_check: Optional[Dict[str, Any]] = None
        if name == UPLOAD_ACTION:
            file_check = check_upload_file(str(raw.get("value")), index)
        if name == "press" and not raw.get("key") and raw.get("value"):
            # Callers send press(value='Enter') as often as key='Enter' (four
            # refusals in one day's logs); press has no other use for value.
            raw = {**raw, "key": raw["value"], "value": None}
        if name == "press" and not raw.get("key"):
            raise ValueError(f"Action {index} ('press') needs a key, e.g. 'Enter'.")
        if name == "drag" and not raw.get("to"):
            raise ValueError(f"Action {index} ('drag') needs `to`: the selector to drop on.")
        if name == "drag" and str(raw.get("value") or "center") not in _DROP_AT:
            raise ValueError(
                f"Action {index} ('drag'): value is where on `to` to drop — "
                f"{', '.join(_DROP_AT)}."
            )

        state = str(raw.get("state") or "visible")
        default_timeout = DEFAULT_STEP_TIMEOUT_MS
        if name == "expect":
            default_timeout = EXPECT_DEFAULT_TIMEOUT_MS
            state = str(raw.get("state") or "any").strip().lower()
            if state not in EXPECT_SCOPES:
                raise ValueError(
                    f"Action {index} ('expect'): state is where to look — "
                    f"{', '.join(EXPECT_SCOPES)}."
                )
        timeout_ms = int(raw.get("timeout_ms") or default_timeout)
        normalized.append(
            {
                "action": name,
                "selector": (step_selector(str(selector)) if selector else None),
                **(
                    {"field": str(selector)[len(FIELD_PREFIX) :].strip()}
                    if selector and str(selector).startswith(FIELD_PREFIX)
                    else {}
                ),
                "value": (None if raw.get("value") is None else str(raw.get("value"))),
                "key": (str(raw["key"]) if raw.get("key") else None),
                "ms": max(0, min(int(raw.get("ms") or 0), MAX_WAIT_MS)),
                "timeout_ms": max(100, min(timeout_ms, MAX_STEP_TIMEOUT_MS)),
                **({"timeout_asked": timeout_ms} if timeout_ms > MAX_STEP_TIMEOUT_MS else {}),
                "state": state,
                "to": (step_selector(str(raw["to"])) if raw.get("to") else None),
                **({"file_check": file_check} if file_check else {}),
            }
        )
    return normalized


def check_upload_file(value: str, index: int) -> Dict[str, Any]:
    """Refuse an upload the import would regret, before the page is touched.

    The path must be an absolute, existing file on this machine. An ``.xml`` is
    a deploy file, and a deploy file must be a live export (CLAUDE.md,
    Deployment XML): no certificate or an altered one is refused here, because
    the upload page is the import itself — verify_deployment_xml is not on this
    path. A certificate too old to carry hashes is allowed and SAID to be
    unchecked, never reported as intact.
    """
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(
            f"Action {index} ('upload'): value must be an absolute file path, got '{value}'."
        )
    if not path.is_file():
        raise ValueError(f"Action {index} ('upload'): no file at '{path}'. Nothing was uploaded.")
    check: Dict[str, Any] = {"file": str(path), "bytes": path.stat().st_size}
    if path.suffix.lower() != ".xml":
        return check
    origin = read_origin(path)
    if origin is None:
        raise ValueError(
            f"Action {index} ('upload'): '{path.name}' has no origin certificate "
            f"({path.name}.meta.json), so it is not provably a live export. Build it with "
            "export_record_xml; a hand-written or hand-edited deploy XML is never uploaded."
        )
    integrity = check_file_integrity(path, origin)
    if integrity["state"] == ALTERED:
        raise ValueError(
            f"Action {index} ('upload'): '{path.name}' changed after export "
            f"({integrity['reason']}). Re-export it with export_record_xml."
        )
    check["certificate"] = {
        "source_instance": origin.get("source_instance"),
        "exported_at": origin.get("exported_at"),
        "integrity": integrity["state"],
        **({"note": integrity["reason"]} if integrity["state"] != INTACT else {}),
    }
    return check


def _raise_advice(step: Dict[str, Any]) -> str:
    """How to wait longer, true to what this step was actually given."""
    asked = step.get("timeout_asked")
    if asked:
        return (
            f"timeout_ms {asked} was capped at {MAX_STEP_TIMEOUT_MS} per step: to wait "
            "longer, repeat the wait_for step in the same batch."
        )
    return "Raise timeout_ms if the page is slow."


def budget_seconds(actions: Sequence[Dict[str, Any]]) -> float:
    """Wall-clock the whole batch may take, for the offload timeout.

    A session step is counted twice: it reloads the page AND then waits for the
    globals to report the new user, so one timeout does not cover it.
    """
    total = sum(step["timeout_ms"] + step["ms"] for step in actions)
    total += sum(SETTLE_CAP_MS for step in actions if step["action"] in SETTLING_ACTIONS)
    total += sum(step["timeout_ms"] for step in actions if step["action"] in SESSION_ACTIONS)
    total += sum(
        MIN_NAVIGATION_TIMEOUT_MS for step in actions if step["action"] in NAVIGATION_ACTIONS
    )
    return total / 1000.0 + 60.0


def _page_url(page: Any) -> str:
    """The window's current address, or '' if it cannot be read.

    Never raises: an unreadable URL must not turn a legitimate click into an
    error. It only means this half of the script-runner check abstains — the
    verb half, checked at the tool layer, still applies.
    """
    try:
        return str(page.url)
    except Exception as exc:  # noqa: BLE001 - a torn-down page has no url
        logger.debug("Could not read the page URL: %s", exc)
        return ""


def settles_after(steps: Sequence[Dict[str, Any]], index: int) -> bool:
    """Whether step *index* (1-based) is followed by a settle.

    Input steps settle so the next step reads the page after it reacted. An
    explicit `wait` next is the caller's own pause and is not doubled.
    """
    step = steps[index - 1]
    following = steps[index]["action"] if index < len(steps) else None
    return step["action"] in SETTLING_ACTIONS and following != "wait"


# Steps that fetch a page from the server. A pause right before one is time for
# the SERVER (an async rule, a flow) to finish — nothing the open page can show —
# so it is kept whole.
_NAVIGATING = frozenset({"goto", "reload"})


# Answered in the page, so the browser never draws its own dialog: a native
# confirm() pulls the window in front of whatever the user is doing (it did,
# live, while a probe accepted them over CDP). The CDP accept stays as the
# fallback for a document this has not reached yet (one a step just opened).
_QUIET_DIALOGS = """(() => {
  if (window.__snQuietDialogs) return;
  const log = [], orig = {alert: window.alert, confirm: window.confirm, prompt: window.prompt};
  const note = (type, m) => log.push({type, message: String(m === undefined ? '' : m).slice(0, 200),
    accepted: true, answered: 'in page'});
  // "Leave site?" too: the page's own handlers still run, but what they ask is
  // noted instead of drawn. The document is on its way out by then, so the note
  // goes to sessionStorage for the next one to hand over.
  const undo = [];
  try {
    const proto = BeforeUnloadEvent.prototype;
    const value = Object.getOwnPropertyDescriptor(proto, 'returnValue');
    const handler = Object.getOwnPropertyDescriptor(window, 'onbeforeunload');
    const asked = new WeakSet();
    const ask = (e, m) => {
      if (asked.has(e) || !navigator.userActivation.hasBeenActive) return;
      asked.add(e);
      try {
        const had = JSON.parse(sessionStorage.getItem('__snLeaveAsked') || '[]');
        had.push({type: 'beforeunload', message: typeof m === 'string' ? m.slice(0, 200) : '',
          accepted: true, answered: 'in page'});
        sessionStorage.setItem('__snLeaveAsked', JSON.stringify(had));
      } catch (err) {}
    };
    let own = window.onbeforeunload;
    Object.defineProperty(proto, 'preventDefault', {configurable: true, writable: true,
      value: function () { ask(this); }});
    undo.push(() => { delete proto.preventDefault; });
    Object.defineProperty(proto, 'returnValue', {configurable: true, enumerable: true,
      get() { return ''; }, set(m) { if (m !== undefined && String(m) !== '') ask(this, m); }});
    undo.push(() => Object.defineProperty(proto, 'returnValue', value));
    if (handler && handler.configurable) {
      handler.set.call(window, function (e) {
        const m = typeof own === 'function' ? own.call(window, e) : undefined;
        if (m !== undefined && m !== null) ask(e, m);
      });
      Object.defineProperty(window, 'onbeforeunload', {configurable: true, enumerable: true,
        get: () => own, set: (f) => { own = typeof f === 'function' ? f : null; }});
      undo.push(() => {
        Object.defineProperty(window, 'onbeforeunload', handler);
        window.onbeforeunload = own;
      });
    }
  } catch (err) {}
  window.__snQuietDialogs = {log, orig, undo};
  window.alert = function (m) { note('alert', m); };
  window.confirm = function (m) { note('confirm', m); return true; };
  window.prompt = function (m, d) { note('prompt', m); return d === undefined ? '' : String(d); };
})()"""

_TAKE_DIALOGS = """(restore) => {
  let out = [];
  try {
    out = JSON.parse(sessionStorage.getItem('__snLeaveAsked') || '[]');
    sessionStorage.removeItem('__snLeaveAsked');
  } catch (err) {}
  const q = window.__snQuietDialogs;
  if (!q) return out;
  out.push(...q.log.splice(0));
  if (restore) {
    Object.assign(window, q.orig);
    q.undo.forEach((f) => { try { f(); } catch (err) {} });
    delete window.__snQuietDialogs;
  }
  return out;
}"""


def quiet_dialogs(page: Any) -> None:
    """Answer alert/confirm/prompt/beforeunload in every frame until :func:`take_dialogs` restores them."""
    for frame in list(page.frames):
        try:
            frame.evaluate(_QUIET_DIALOGS)
        except Exception as exc:  # noqa: BLE001 - a detached or cross-origin frame
            logger.debug("Could not quiet dialogs in a frame: %s", exc)


def take_dialogs(page: Any, *, restore: bool = False) -> List[Dict[str, Any]]:
    """The dialogs answered in the page since the last take; ``restore`` gives them back."""
    out: List[Dict[str, Any]] = []
    for frame in list(page.frames):
        try:
            got = frame.evaluate(_TAKE_DIALOGS, restore)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read quieted dialogs: %s", exc)
            continue
        if isinstance(got, list):
            out.extend(d for d in got if isinstance(d, dict))
    return out


def cancelled_dialog(dialogs: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Why a step's dialog was cancelled under it, or None if every one was accepted."""
    for dialog in dialogs:
        if not dialog.get("accepted"):
            return (
                f"The page asked {dialog.get('type')} {dialog.get('message')!r} and it was "
                "CANCELLED before this call could accept it, so the action did not happen. "
                "Another session connected to this window cancels dialogs it does not "
                "handle (one on an older server version): /mcp reconnect it, then run "
                "this step again."
            )
    return None


def wait_ends_on_settle(steps: Sequence[Dict[str, Any]], index: int) -> bool:
    """Whether the `wait` at step *index* (1-based) may end once the page settles.

    Measured on two days of test runs: 559 fixed waits, 27 minutes, nearly all
    "click, wait 3000, read the page". That pause is for the page to react, and
    the settle check (recent requests done, page state unchanged) says when it
    has. Kept whole: a wait that opens the batch (nothing this batch did to
    settle from — it may be waiting on a person) and one before a navigation.
    """
    if index <= 1:
        return False
    following = steps[index]["action"] if index < len(steps) else None
    return following not in _NAVIGATING


def _busy(page: Any) -> int:
    """Recent requests still open, or -1 when the page cannot say."""
    try:
        return int(page.evaluate(busy_script(SETTLE_RECENT_MS)))
    except Exception:  # noqa: BLE001 - navigating page, old probe, closed tab
        return -1


def _settle(page: Any, cap_ms: Optional[int] = None) -> Dict[str, Any]:
    """Wait until what the page shows stops changing and its recent requests are done.

    Returns ``{}`` when it settled, ``{"settle_capped": reason}`` when the cap was
    hit, and ``"settle_signal": "page state only"`` when the page had no request
    counter to read (a probe from before this build) — settled on what it shows,
    which is said rather than passed off as the full check.
    """
    if cap_ms is None:
        cap_ms = SETTLE_CAP_MS
    started = time.time()
    deadline = started + cap_ms / 1000.0
    last = None
    stable_since = started
    no_signal = False
    busy = 0
    while True:
        try:
            fingerprint = json.dumps(read_page_state_raw(page), sort_keys=True, default=str)
        except Exception:  # noqa: BLE001 - read_page_state_raw does not raise; belt only
            fingerprint = None
        busy = _busy(page)
        no_signal = no_signal or busy < 0
        now = time.time()
        if fingerprint != last:
            last, stable_since = fingerprint, now
        elif busy <= 0 and (now - stable_since) * 1000 >= SETTLE_QUIET_MS:
            return {"settle_signal": "page state only"} if no_signal else {}
        if now >= deadline:
            why = f"{busy} request(s) still open" if busy > 0 else "the page kept changing"
            return {"settle_capped": f"{cap_ms}ms, {why}"}
        time.sleep(_SETTLE_POLL_S)


def _settled_wait(page: Any, ms: int) -> Dict[str, Any]:
    """A `wait` that ends when the page has settled, never later than *ms*.

    Says which it was: ``ended`` names an early end, and a pause that ran its
    full length because the page never went quiet carries ``settle_capped``.
    """
    started = time.time()
    outcome = _settle(page, cap_ms=ms)
    waited = int((time.time() - started) * 1000)
    out: Dict[str, Any] = {"waited_ms": waited, "requested_ms": ms}
    if "settle_capped" not in outcome and waited < ms:
        out["ended"] = "page settled"
    out.update(outcome)
    return out


def _expect_where(state: Dict[str, Any], needle: str, scope: str) -> Optional[str]:
    """Where in the page state *needle* shows up (case-insensitive), or None."""
    focused = state.get("focused") or {}
    places: List[Tuple[str, List[str]]] = []
    if scope in ("any", "focused", "gone"):
        places.append(
            ("focused", [str(focused.get("label") or ""), str(focused.get("value") or "")])
        )
    if scope in ("any", "listed", "gone"):
        for key in ("open_popups", "menu", "options", "near_focus", "dialogs"):
            places.append((key, [str(v) for v in state.get(key) or []]))
    if scope in ("any", "gone"):
        for key in ("alerts", "selected_tabs", "outline"):
            places.append((key, [str(v) for v in state.get(key) or []]))
    for where, texts in places:
        if any(needle in t.lower() for t in texts):
            return where
    return None


def _where_now(state: Dict[str, Any]) -> str:
    if "unread" in state:
        return f"the page could not be read ({state['unread']})"
    focused = state.get("focused") or {}
    parts = [f"focused '{focused.get('label') or focused.get('tag') or 'nothing'}'"]
    if state.get("focus_outside_dialog"):
        parts.append("focus is OUTSIDE the open dialog")
    for key in ("open_popups", "menu", "options", "dialogs"):
        if state.get(key):
            parts.append(f"{key} {list(state[key])[:6]}")
    if state.get("outline"):
        parts.append(f"outline {len(state['outline'])} rows")
    return "; ".join(parts)


def _expect(page: Any, step: Dict[str, Any], index: int) -> Dict[str, Any]:
    """Poll the page state until the expectation holds, else stop the batch here."""
    want = str(step["value"] or "")
    needle = want.strip().lower()
    scope = step["state"]
    deadline = time.time() + step["timeout_ms"] / 1000.0
    while True:
        state = read_page_state_raw(page)
        # An unread page proves neither: it is not "there", and it is not "gone".
        if "unread" not in state:
            where = _expect_where(state, needle, scope)
            if scope == "gone" and where is None:
                return {"expected": f"'{want}' gone"}
            if scope != "gone" and where is not None:
                return {"expected": f"'{want}' in {where}"}
        if time.time() >= deadline:
            what = "still there" if scope == "gone" else f"not found ({scope})"
            raise ActionError(
                f"expect '{want}': {what} after {step['timeout_ms']}ms. Now: {_where_now(state)}. "
                "The rest of the batch was not run.",
                index=index,
            )
        time.sleep(_RESOLVE_POLL_S)


_SELECT2_INFO = """el => (el.tagName === 'SELECT' && el.classList.contains('select2-offscreen') && el.id)
  ? {id: el.id, options: [...el.options].map(o => [o.value, o.text.trim()])} : null"""


def _select2_choose(locator: Any, value: str, timeout_ms: int) -> Optional[Dict[str, Any]]:
    """Choose an option on a portal select2 field the way a person does, or None.

    A Service Portal choice field is a select2 widget: the real <select> sits
    off screen, and setting it — select_option, a change event, even jQuery —
    leaves g_form unchanged (measured on PDI: urgency stayed 3). Opening the
    widget and clicking the option updated g_form and re-ran the onChange
    scripts (priority recalculated). ``value`` may be the stored value or the
    label; anything else is refused with the options, nothing clicked.
    """
    try:
        info = locator.evaluate(_SELECT2_INFO)
    except Exception:  # noqa: BLE001 - not an element we can read: plain select path
        return None
    if not info:
        return None
    options = info["options"]
    label = next((t for v, t in options if v == value), None) or next(
        (t for _v, t in options if t == value), None
    )
    if label is None:
        shown = ", ".join(f"{v}={t}" for v, t in options[:20])
        raise ValueError(f"'{value}' is not an option here. Options (value=label): {shown}")
    # From the element's own frame: a chained locator searches INSIDE the select,
    # and the widget and its dropdown are elsewhere in the document.
    frame = locator.element_handle(timeout=timeout_ms).owner_frame()
    frame.locator(f'[id="s2id_{info["id"]}"] .select2-choice').first.click(timeout=timeout_ms)
    results = frame.locator(".select2-drop-active .select2-result-label")
    results.filter(has_text=re.compile("^" + re.escape(label) + "$")).first.click(
        timeout=timeout_ms
    )
    return {"via": "select2", "chose": label}


def _check_option(locator: Any, value: str) -> None:
    """Refuse at once, with the options, a value a <select> does not have.

    select_option otherwise waits out the whole step timeout for an option that
    will never appear. Only a refusal when the options were read and none has
    this value or label; anything unreadable is left to select_option.
    """
    try:
        options = locator.evaluate(
            "el => el.tagName === 'SELECT' ? [...el.options].map(o => [o.value, o.text.trim()]) : null"
        )
    except Exception:  # noqa: BLE001
        return
    if not options or any(value in (v, t) for v, t in options):
        return
    shown = ", ".join(f"{v}={t}" for v, t in options[:20])
    raise ValueError(f"'{value}' is not an option here. Options (value=label): {shown}")


def _target_of(locator: Any) -> Optional[Dict[str, Any]]:
    """What the step is about to touch, for the run journal. Never fatal."""
    try:
        found = locator.evaluate(TARGET_JS, timeout=1000)
    except Exception as exc:  # noqa: BLE001 - a journal read must not fail a step
        logger.debug("Could not read the step's target: %s", exc)
        return None
    return found if isinstance(found, dict) else None


def _focused_target(page: Any) -> Optional[Dict[str, Any]]:
    try:
        found = page.evaluate(FOCUSED_JS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read the focused element: %s", exc)
        return None
    return found if isinstance(found, dict) else None


def _form_record(page: Any) -> Optional[Dict[str, Any]]:
    """The record a classic form shows, from g_form in whichever frame has it."""
    try:
        found = run_in_frames(page, expression=FORM_RECORD_EXPR)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read the form record: %s", exc)
        return None
    value = found.get("value") if found.get("ok") else None
    return value if isinstance(value, dict) and value.get("sys_id") else None


def _condition_frames(page: Any) -> List[Any]:
    """The documents a condition is asked in: the page, then its child frames.

    A classic form lives in ``gsft_main``, so ``g_form`` is in a child frame on
    the Next Experience shell and in the top document on a direct form URL.
    """
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001 - no frames to enumerate is not an error
        frames = []
    main = getattr(page, "main_frame", None)
    rest = [f for f in frames if f is not main and f is not page]
    return [page] + rest[:MAX_CONDITION_FRAMES]


def _wait_until(page: Any, step: Dict[str, Any], index: int) -> Dict[str, Any]:
    """Poll a JS expression until it is truthy in the page or any of its frames.

    Truthiness is JavaScript's own (``!!``), decided in the page: a described
    value cannot tell ``NaN`` from the string "NaN". A throw (``g_form`` not
    there yet, the page mid-navigation) is "not yet", never "done". On timeout
    the last thing each read said is reported, so a condition that was wrong
    is told apart from one that was never going to become true in time.
    """
    expression = step["value"] or ""
    probe = f"!!({expression})"
    deadline = time.time() + step["timeout_ms"] / 1000.0
    started = time.time()
    last = "never read"
    while True:
        errors: List[str] = []
        targets = _condition_frames(page)
        for target in targets:
            outcome = run_in_page(target, expression=probe)
            if outcome.get("ok") and outcome.get("value") is True:
                done: Dict[str, Any] = {
                    "condition": "true",
                    "waited_ms": int((time.time() - started) * 1000),
                }
                if target is not page:
                    done["frame"] = _frame_label(target)
                return done
            error = str(outcome.get("error") or "")
            if error.startswith("Not a single expression"):
                raise ActionError(f"wait_for condition: {error}", index=index)
            if error:
                errors.append(error[:200])
        # False somewhere beats a throw elsewhere: the frame that holds g_form
        # answering false is the reading that matters.
        if len(errors) < len(targets):
            last = "false"
        elif errors:
            last = f"threw: {errors[0]}"
        if time.time() >= deadline:
            raise ActionError(
                f"Timed out after {step['timeout_ms']}ms waiting for `{expression}` to be "
                f"true (last read: {last}). {_raise_advice(step)} Or check "
                "the condition with inspect_debug_window(evaluate=...).",
                index=index,
            )
        time.sleep(_RESOLVE_POLL_S)


def _run_step(
    page: Any,
    step: Dict[str, Any],
    index: int,
    session: Optional[Dict[str, Any]] = None,
    allow_server_script: bool = False,
) -> Dict[str, Any]:
    """Execute one step. Raises :class:`ActionError` with a usable message.

    ``session`` carries what the impersonation steps need and nothing else: the
    marker path, the window's ``started_at`` that keys it, and the account the
    window signed in as. Absent (the default) those steps report that they were
    not wired up rather than guessing at a path.

    ``allow_server_script`` is the second approval, already checked at the tool
    layer. Without it, an activating step on a script-runner page fails HERE
    rather than in a pre-flight, because only here is the URL the real one.
    """
    name = step["action"]
    selector = step["selector"]
    timeout_ms = step["timeout_ms"]
    context = session or {}
    notes: Dict[str, Any] = {}

    if not allow_server_script and name in ACTIVATING_ACTIONS:
        surface = surface_for_url(_page_url(page))
        if surface:
            raise ActionError(script_rejection(surface, steps=index), index=index)

    if name == "wait":
        time.sleep(step["ms"] / 1000.0)
        return {"waited_ms": step["ms"]}

    if name in SESSION_ACTIONS:
        common = {
            "marker_path": str(context.get("marker_path") or ""),
            "started_at": float(context.get("started_at") or 0.0),
            "instance_host": str(context.get("instance_host") or ""),
            "allow_discard": bool(context.get("allow_discard")),
            "carrier_url": str(context.get("carrier_url") or ""),
            "timeout_ms": timeout_ms,
        }
        login_user = str(context.get("login_user") or "")
        if name == IMPERSONATE_ACTION:
            outcome = become(page, target=step["value"] or "", login_user=login_user, **common)
        else:
            outcome = restore(page, fallback_user=login_user, **common)
        if not outcome.get("ok"):
            raise ActionError(str(outcome.get("error")), index=index)
        if name == IMPERSONATE_ACTION:
            entry = {"impersonating": outcome.get("now"), "was": outcome.get("before")}
            # Only when the caller's word was not the account's — mapping the
            # display name the caller typed to the account it resolved to is the
            # answer to the next question.
            if outcome.get("resolved"):
                entry["resolved"] = outcome["resolved"]
            return entry
        return {"restored_to": outcome.get("now")}

    if name == EVAL_ACTION:
        # Runs on the main frame. A script that needs a frame reaches it the
        # way a script does — through `frames`/`contentWindow` — rather than
        # through a selector this layer would have to guess at.
        outcome = run_in_page(page, body=step["value"] or "")
        if not outcome.get("ok"):
            error = str(outcome.get("error"))
            if "context was destroyed" in error:
                error += (
                    " The page navigated while this ran, so the navigation itself probably "
                    "worked. Use the goto or reload action to navigate."
                )
            raise ActionError(f"eval failed: {error}", index=index)
        return {"result": outcome}

    if name == "expect":
        return _expect(page, step, index)

    if name == "press" and not selector:
        try:
            page.keyboard.press(step["key"])
        except Exception as exc:  # noqa: BLE001
            raise ActionError(f"Could not press '{step['key']}': {exc}", index=index) from exc
        return {"key": step["key"]}

    if name == "goto" and not allow_server_script:
        try:
            surface = surface_for_url(
                _same_instance_url(
                    page, step["value"] or "", str(context.get("instance_host") or "")
                )
            )
        except ValueError as exc:
            raise ActionError(str(exc), index=index) from exc
        if surface:
            raise ActionError(script_rejection(surface, steps=index), index=index)

    if name in NAVIGATION_ACTIONS:
        # The same refusal open_debug_window and impersonate give: this is the
        # most expensive thing a step can throw away.
        if not context.get("allow_discard"):
            dirty, _ = _dirty_fields(page)
            if dirty:
                raise ActionError(
                    f"{name} would discard unsaved input in {', '.join(dirty[:5])}. "
                    "Pass discard_unsaved_input=true to go ahead.",
                    index=index,
                )
        limit = max(timeout_ms, MIN_NAVIGATION_TIMEOUT_MS)
        destination = ""
        try:
            if name == "goto":
                host = str(context.get("instance_host") or "")
                destination = _same_instance_url(page, step["value"] or "", host)
                page.goto(destination, wait_until="domcontentloaded", timeout=limit)
            else:
                page.reload(wait_until="domcontentloaded", timeout=limit)
        except Exception as exc:  # noqa: BLE001 - Playwright raises a wide family here
            raise ActionError(f"{name} failed: {str(exc)[:300]}", index=index) from exc
        landed = _page_url(page)
        # An expired session answers a goto with its login page, and the load itself
        # still succeeds. The step is reported, but it must not read as "you are there".
        if destination and urlparse(landed).path != urlparse(destination).path:
            return {"url": landed, "redirected_from": destination}
        return {"url": landed}

    if name == "type" and not selector:
        focused = _focused_target(page) if context.get("journal") else None
        try:
            page.keyboard.type(step["value"] or "")
        except Exception as exc:  # noqa: BLE001
            raise ActionError(f"Could not type: {exc}", index=index) from exc
        return {"target": focused} if focused else {}

    if name == "wait_for" and not selector:
        return _wait_until(page, step, index)

    if name == "wait_for":
        deadline = time.time() + timeout_ms / 1000.0
        # hidden/visible ask about what the user can see, so a node that is in the
        # DOM but display:none is hidden. It used to count as visible, which made
        # "wait for the spinner to go" time out and "wait for the dialog" return
        # before anything was on screen. detached/attached ask about the DOM.
        by_dom = step["state"] in ("attached", "detached")
        want_hidden = step["state"] in ("hidden", "detached")
        while True:
            if by_dom:
                present = any(_has(target, selector) for target in _targets(page))
            else:
                # Unreadable never ends the wait: it counts as present for hidden and
                # as absent for visible, so neither reports what it did not see.
                present = _any_visible(page, selector, unreadable=want_hidden)
            if present != want_hidden:
                return {"state": step["state"]}
            if time.time() >= deadline:
                raise ActionError(
                    f"Timed out after {timeout_ms}ms waiting for '{selector}' "
                    f"to be {step['state']}.",
                    index=index,
                )
            time.sleep(_RESOLVE_POLL_S)

    if step.get("field") and name not in ("press", UPLOAD_ACTION):
        opened = _reveal_field_tab(page, step["field"])
        if opened:
            notes["opened_tab"] = opened

    try:
        # A key can go to a focused element nobody can see, and a file input is
        # usually hidden behind its styled button; the rest need one in view.
        locator = _resolve_locator(
            page,
            selector,
            timeout_ms,
            need_visible=name not in ("press", UPLOAD_ACTION),
            notes=notes,
        )
    except _StaleRef as exc:
        raise ActionError(_stale_ref_message(selector), index=index) from exc
    except _OnlyHidden as exc:
        raise ActionError(
            f"'{selector}' matched {exc.matched} element(s) but none became visible within "
            f"{timeout_ms}ms (searched the page and every frame). Open what reveals it first "
            "(tab, modal, section).",
            index=index,
        ) from exc
    except LookupError as exc:
        raise ActionError(
            f"No element matched '{selector}' within {timeout_ms}ms "
            "(searched the page and every frame). screen in this reply lists the form "
            "fields (target one with field=<name>) and buttons; snapshot='page' lists "
            "every element with refs.",
            index=index,
            near=near_matches(page, selector),
        ) from exc

    if name in _NEEDS_ENABLED and not _wait_enabled(locator):
        # Found and visible but disabled: waiting out the timeout cannot help,
        # and the bare Playwright log hid the reason (cut at "enabled and st...").
        raise ActionError(
            f"'{selector}' is on the page but disabled — it enables when the page is "
            "ready for it (e.g. required fields filled). Nothing was clicked.",
            index=index,
        )

    if context.get("journal"):
        # Read before acting: a click that navigates leaves nothing to read after.
        target = _target_of(locator)
        if target:
            notes["target"] = target

    if name == "drag":
        try:
            target = _resolve_locator(page, step["to"], timeout_ms, need_visible=True)
        except _StaleRef as exc:
            raise ActionError(_stale_ref_message(step["to"]), index=index) from exc
        except LookupError as exc:
            raise ActionError(
                f"drag: no drop target matched '{step['to']}' within {timeout_ms}ms. "
                "Nothing was moved.",
                index=index,
                near=near_matches(page, step["to"]),
            ) from exc
        try:
            return _drag(page, locator, target, step["value"] or "center", timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise ActionError(
                f"drag '{selector}' -> '{step['to']}' failed: {str(exc)[:200]}", index=index
            ) from exc

    try:
        if name == "click":
            try:
                locator.click(timeout=timeout_ms)
            except (
                Exception
            ) as exc:  # noqa: BLE001 - re-raised below unless it is a cover of its own
                took = _landed_before_timeout(str(exc), "click") or (
                    _click_through_own_cover(locator, str(exc))
                )
                if took is None:
                    raise
                notes.update(took)
        elif name == "double_click":
            try:
                locator.dblclick(timeout=timeout_ms)
            except Exception as exc:  # noqa: BLE001 - re-raised unless it was delivered
                took = _landed_before_timeout(str(exc), "dblclick")
                if took is None:
                    raise
                notes.update(took)
        elif name == "fill":
            locator.fill(step["value"], timeout=timeout_ms)
        elif name == "select":
            via = _select2_choose(locator, step["value"] or "", timeout_ms)
            if via:
                notes.update(via)
            else:
                _check_option(locator, step["value"] or "")
                locator.select_option(step["value"], timeout=timeout_ms)
        elif name == UPLOAD_ACTION:
            check = step.get("file_check") or check_upload_file(step["value"] or "", index)
            locator.set_input_files(check["file"], timeout=timeout_ms)
            notes["uploaded"] = check
        elif name in ("check", "uncheck"):
            want = name == "check"
            ticked = _tick_own_covered_box(locator, want, timeout_ms)
            if ticked is not None:
                notes.update(ticked)
            else:
                try:
                    (locator.check if want else locator.uncheck)(timeout=timeout_ms)
                except Exception as exc:  # noqa: BLE001 - re-raised unless its label covers it
                    through = _click_through_own_cover(locator, str(exc), checked=want)
                    if through is None:
                        raise
                    notes.update(through)
        elif name == "hover":
            locator.hover(timeout=timeout_ms)
        elif name == "focus":
            locator.focus(timeout=timeout_ms)
        elif name == "press":
            if step["key"] in _CHOOSING_KEYS and _is_list_row(locator):
                # A listbox/menu takes Enter on its HIGHLIGHTED row, wherever
                # focus was sent: Enter at the "Requested Item" option picked
                # the highlighted "Metric" (live, Workflow Studio). The row was
                # named, so choosing it is a click on it.
                locator.click(timeout=timeout_ms)
                return {
                    **notes,
                    "clicked_row": f"'{step['key']}' on a list row chooses the highlighted one",
                }
            locator.press(step["key"], timeout=timeout_ms)
        elif name == "type":
            locator.press_sequentially(step["value"], timeout=timeout_ms)
        elif name == "scroll_to":
            locator.scroll_into_view_if_needed(timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001 - Playwright raises a wide family here
        reason = _reason_of(str(exc))
        cover = _cover_of(str(exc))
        raise ActionError(
            f"{name} on '{selector}' failed"
            + (f": {reason}" if reason else "")
            + (f" — {cover} is on top of it; close or wait it out first" if cover else "")
            + f". {str(exc)[:200] if reason else _log_tail(str(exc))}",
            index=index,
            near=near_matches(page, selector) if reason else None,
        ) from exc

    return notes


def act(
    state: WindowState,
    *,
    profile: str,
    account: str = "",
    actions: Sequence[Dict[str, Any]] = (),
    marks: Any = 0,
    settle_ms: int = 0,
    screenshot: str = "none",
    selector: Optional[str] = None,
    screenshot_path: str = "",
    session: Optional[Dict[str, Any]] = None,
    allow_server_script: bool = False,
    snapshot: Optional[str] = None,
    journal: bool = False,
    shot_on_fail: bool = False,
    screen_baseline: bool = True,
) -> Dict[str, Any]:
    """Run the batch, then drain what it caused. Same raw shape as capture().

    ``journal`` adds what a run journal needs and the response does not: the
    page before the steps, what each step touched, and the form's record.
    ``shot_on_fail`` takes a viewport capture when a step failed and none was
    asked for.

    ``screen_baseline`` False reads the screen whole without making it the
    baseline the next diff is cut against — the caller is not shown all of it.

    ``allow_server_script`` carries the caller's second approval for running
    server-side code; without it a batch that would do so is refused with
    :class:`ServerScriptBlocked` before any step runs.
    """
    require_playwright()
    steps = list(actions)
    settle_s = max(0, min(int(settle_ms), MAX_WAIT_MS)) / 1000.0

    def _work() -> Dict[str, Any]:
        with cdp_browser(state.cdp_endpoint) as browser:
            page = None
            try:
                contexts = browser.contexts
                if not contexts:
                    raise NoPageFound("The debug window has no browser context.")
                context = contexts[0]
                _arm_tabs(context.pages, state, profile, account)
                pick = _active_instance_page(context.pages, state)
                if pick is None:
                    raise NoPageFound(no_page_message(context.pages, state.instance_host))
                page = pick.page

                # open_debug_window opens a new tab in these two cases rather than take
                # the tab over. A batch has no second tab to go to, so it asks for one.
                if any(step["action"] in NAVIGATION_ACTIONS for step in steps) and (
                    pick.claimed_by_other or not _on_instance(page, state.instance_host)
                ):
                    raise NoPageFound(
                        "goto and reload would take over a tab that is not this session's. "
                        "Call open_debug_window with new_tab=true and a url, then retry."
                    )

                # The window may already be sitting on Background Scripts, in
                # which case the whole batch is refused rather than half-run:
                # nothing typed, nothing clicked, page left as the user had it.
                if not allow_server_script:
                    surface = surface_for_url(_page_url(page))
                    if surface and any(step["action"] in ACTIVATING_ACTIONS for step in steps):
                        raise ServerScriptBlocked(script_rejection(surface), surface=surface)

                # Re-arm first: a click that navigates must land on an
                # instrumented document, and add_init_script only affects
                # documents created after it is registered.
                _install_probe(context, page, state, profile, account)
                # Lit for the whole batch: this is the case where "was that me
                # or the model?" is asked most, because the page is moving.
                _set_activity(page, True)
                before: Dict[str, Any] = {}
                if journal:
                    before = {"url_before": _page_url(page), "title_before": _page_title(page)}
                step_session = {**(session or {}), "journal": True} if journal else session

                dialogs: List[Dict[str, Any]] = []

                def _on_dialog(dialog: Any) -> None:
                    entry: Dict[str, Any] = {
                        "type": str(dialog.type),
                        "message": str(dialog.message)[:200],
                    }
                    try:
                        dialog.accept()
                        entry["accepted"] = True
                    except Exception as exc:  # noqa: BLE001
                        entry["accepted"] = False
                        logger.debug("Could not accept dialog: %s", exc)
                    dialogs.append(entry)

                page.on("dialog", _on_dialog)

                results: List[Dict[str, Any]] = []
                failure: Optional[Dict[str, Any]] = None
                for index, step in enumerate(steps, start=1):
                    started = time.time()
                    dialogs_before = len(dialogs)
                    entry: Dict[str, Any] = {
                        "step": index,
                        "action": step["action"],
                        "selector": step["selector"],
                    }
                    quiet_dialogs(page)
                    try:
                        if step["action"] == "wait" and wait_ends_on_settle(steps, index):
                            entry.update(_settled_wait(page, step["ms"]))
                        else:
                            entry.update(
                                _run_step(page, step, index, step_session, allow_server_script)
                            )
                        entry["ok"] = True
                        dialogs.extend(take_dialogs(page))
                        cancelled = cancelled_dialog(dialogs[dialogs_before:])
                        if cancelled:
                            # The step "worked" but what it asked for did not
                            # happen; waiting on its result would only time out.
                            raise ActionError(cancelled, index=index)
                        if settles_after(steps, index):
                            entry.update(_settle(page))
                    except ActionError as exc:
                        entry["ok"] = False
                        entry["error"] = str(exc)
                        stalled = not_drawing(page)
                        if stalled:
                            entry["not_drawing"] = stalled
                        if exc.near:
                            entry["near_matches"] = exc.near
                        failure = entry
                    entry["ms"] = int((time.time() - started) * 1000)
                    results.append(entry)
                    if failure is not None:
                        break

                if settle_s:
                    # Let the page finish reacting before we read it — a save
                    # that fires its XHR 300ms later is the common case.
                    time.sleep(settle_s)

                # Hand the page its own dialogs back: one the user raises by
                # hand later must ask them, not be answered for them.
                dialogs.extend(take_dialogs(page, restore=True))
                try:
                    page.remove_listener("dialog", _on_dialog)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Could not detach the dialog listener: %s", exc)

                sign_in = sign_in_state(page)
                drained = _drain(page, marks)
                page_state = read_page_state(page)
                # What the steps left on screen in the platform's terms, so the
                # next move needs no eval and no screenshot. A record already
                # reported at this URL comes back as the fields that changed.
                screen = read_screen_delta(page) if screen_baseline else read_screen(page)
                # The page as the steps left it, so the next batch can point at
                # what is there now without another round trip.
                outline = take_snapshot(page, snapshot) if snapshot else None
                mode = screenshot
                if shot_on_fail and failure is not None and mode == "none" and screenshot_path:
                    mode = "viewport"
                shot, shot_note = _screenshot(
                    page, mode=mode, selector=selector, destination=screenshot_path
                )
                if journal:
                    before["form_record"] = _form_record(page)
                return {
                    **before,
                    "sign_in": sign_in,
                    "url": _live_url(page) or str(page.url),
                    "title": str(drained.get("title") or _page_title(page)),
                    "seq": int(drained.get("seq") or 0),
                    "tab_id": str(drained.get("tabId") or ""),
                    # Deliberately NOT pinned here. Driving a tab does not make
                    # it this session's: pinning one we merely landed on would
                    # turn a single collision into a standing claim on a page
                    # somebody else is working in. A tab becomes ours by being
                    # opened for us (capture.navigate) — this only reports.
                    "tab_is_mine": pick.mine,
                    "tab_claimed_by_other": pick.claimed_by_other,
                    "dropped": int(drained.get("dropped") or 0),
                    "events": list(drained.get("events") or []),
                    "styles": {},
                    "screenshot": shot,
                    "screenshot_note": shot_note,
                    "effective_user": _effective_user(page),
                    "watched_seconds": settle_s,
                    "events_unread": bool(drained.get("events_unread")),
                    "frames": drained.get("frames"),
                    "events_note": drained.get("events_note"),
                    "steps": results,
                    "page_state": page_state,
                    "screen": screen,
                    "snapshot": outline,
                    "dialogs": dialogs,
                    "failed_step": (failure["step"] if failure else None),
                    "skipped": max(0, len(steps) - len(results)),
                }
            finally:
                if page is not None:
                    # Idempotent: the normal path has already restored them.
                    take_dialogs(page, restore=True)
                try:
                    if page is not None:
                        _set_activity(page, False)
                except Exception:  # noqa: BLE001 - page may be gone
                    pass

    budget_s = budget_seconds(steps) + settle_s
    hold(budget_s + AFTER_LAST_BATCH_S)
    try:
        return run_off_loop(_work, timeout_s=budget_s)
    finally:
        hold(AFTER_LAST_BATCH_S)


__all__ = [
    "ACTIONS_NEEDING_SELECTOR",
    "ACTIONS_NEEDING_VALUE",
    "ACTIVATING_ACTIONS",
    "END_IMPERSONATION_ACTION",
    "EVAL_ACTION",
    "IMPERSONATE_ACTION",
    "SESSION_ACTIONS",
    "ActionError",
    "DEFAULT_STEP_TIMEOUT_MS",
    "MAX_STEP_TIMEOUT_MS",
    "MAX_WAIT_MS",
    "SUPPORTED_ACTIONS",
    "ServerScriptBlocked",
    "act",
    "budget_seconds",
    "normalize",
]
