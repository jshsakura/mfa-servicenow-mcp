"""A run journal: one JSONL line per act_in_debug_window call, written as it runs.

Why this exists: a screen-test report needs, per step, who was signed in, which
screen, the URL, what was pressed, what was typed, what came back, the record
it landed on, and a capture. Without a journal those were re-queried with
sn_query after the test — the facts were all in hand at the moment the step ran
and thrown away. The journal keeps them; the report is the caller's to write
(manage_workbook turns the lines into a sheet). This module never owns that
document's format: it records facts, not columns.

Values typed into a password field are never written. When the field's type
could not be read, the value is masked too — an unread type is not a safe one.

Screen text is real people's data: a contact field read by eval, an
autocomplete row of name + e-mail. E-mail addresses and Korean phone numbers are
masked as the line is written (:func:`mask_pii`), so the raw value never reaches
the file. Screenshots are not touched.
"""

import json
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlparse

JOURNAL_SCREENSHOT_MODES = ("on_fail", "always", "none")
MASK = "••••"
MAX_VALUE_CHARS = 300

_SECRET_HINT = re.compile(r"pass(word|wd)?|pwd|secret", re.IGNORECASE)
_NAME_ONLY = re.compile(r"^[\w.\- ]+$")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
# 0xx-xxxx-xxxx with -, ., space or • between groups; an unseparated mobile
# number (01x + 7-8 digits) only when it stands alone, so ids and times survive.
_PHONE = re.compile(
    r"(?<![\w.])(?:0\d{1,2}[\-. •]+\d{3,4}[\-. •]+\d{4}|01[016789]\d{7,8})(?![\w.])"
)


def mask_pii(text: str) -> str:
    """E-mail addresses and phone numbers replaced, everything else kept."""
    return _PHONE.sub("•••-••••-••••", _EMAIL.sub("••••@••••", text))


# Steps whose value is what the user typed into a field.
_INPUT_ACTIONS = ("fill", "type")

# Read off the element a step is about to act on, before it acts: after a click
# that navigates, the element is gone. Text for buttons and links, label for
# fields — never a field's current value, which is not what the step typed.
TARGET_JS = """el => {
  const t = (s) => String(s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  const field = /^(input|textarea|select)$/i.test(el.tagName);
  let label = el.getAttribute('aria-label') || el.getAttribute('title') || '';
  if (!label && el.id) {
    try {
      const l = el.ownerDocument.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) label = l.innerText;
    } catch (e) {}
  }
  return {tag: el.tagName.toLowerCase(), id: el.id || '', name: el.getAttribute('name') || '',
          type: field ? String(el.type || '') : '', text: field ? '' : t(el.innerText),
          label: t(label)};
}"""

# The element keyboard input goes to when a type/press step names no selector,
# followed into same-origin frames (the classic form, a rich-text editor).
FOCUSED_JS = """() => {
  let a = document.activeElement;
  try { while (a && a.contentDocument && a.contentDocument.activeElement) a = a.contentDocument.activeElement; } catch (e) {}
  if (!a || a === document.body) return null;
  return {tag: a.tagName.toLowerCase(), id: a.id || '', name: a.getAttribute('name') || '',
          type: /^(input|textarea|select)$/i.test(a.tagName) ? String(a.type || '') : '',
          label: String(a.getAttribute('aria-label') || a.getAttribute('title') || '').slice(0, 80)};
}"""

# The record a classic form is showing, read from the form itself.
FORM_RECORD_EXPR = (
    "(typeof g_form !== 'undefined' && g_form && g_form.getTableName) ? "
    "{table: g_form.getTableName(), sys_id: g_form.getUniqueValue(), "
    "number: (g_form.getValue('number') || '')} : null"
)


def resolve_path(journal: str) -> str:
    """A path is used as given (relative to the server's working directory); a
    bare run name lands in ``debug_journals/<name>.jsonl`` there."""
    raw = os.path.expanduser(str(journal).strip())
    if not raw:
        raise ValueError("journal is empty.")
    if _NAME_ONLY.match(raw) and not raw.endswith(".jsonl"):
        raw = os.path.join("debug_journals", f"{raw.strip()}.jsonl")
    return os.path.abspath(raw)


def shot_path(journal_path: str) -> str:
    """Screenshots go beside the journal, never in the pruned artifacts dir."""
    folder = os.path.splitext(journal_path)[0] + "_shots"
    return os.path.join(folder, f"shot-{int(time.time() * 1000)}.png")


def screen_of(url: str) -> Dict[str, Any]:
    """Which UI a URL is, and the address a person would open it at."""
    try:
        parts = urlparse(url or "")
    except ValueError:
        return {"screen": "unknown"}
    path = parts.path or "/"
    out: Dict[str, Any] = {}
    if path.startswith("/now/nav/ui/classic/"):
        out["screen"] = "platform"
    elif path.startswith("/now/"):
        out["screen"] = "workspace"
    elif path.endswith(".do") or path == "/":
        out["screen"] = "platform"
        target = path.lstrip("/") + (f"?{parts.query}" if parts.query else "")
        if path != "/":
            out["framed_url"] = (
                f"{parts.scheme}://{parts.netloc}/now/nav/ui/classic/params/target/"
                + quote(target, safe="!*'()~")
            )
    else:
        out["screen"] = "portal"
    query = parse_qs(parts.query)
    table = (query.get("table") or query.get("sys_target") or [""])[0]
    sys_id = (query.get("sys_id") or [""])[0]
    if not table and path.endswith(".do") and sys_id:
        table = path.rsplit("/", 1)[-1][: -len(".do")]
    if table and sys_id and sys_id != "-1":
        out["record_from_url"] = {"table": table, "sys_id": sys_id}
    return out


def _clip(value: Any) -> str:
    text = str(value if value is not None else "")
    return text if len(text) <= MAX_VALUE_CHARS else text[:MAX_VALUE_CHARS] + "…"


def _is_secret(target: Optional[Dict[str, Any]], selector: str) -> Optional[bool]:
    """True/False when the field was read; None when it was not."""
    if _SECRET_HINT.search(selector or ""):
        return True
    if not isinstance(target, dict):
        return None
    if str(target.get("type") or "").lower() == "password":
        return True
    return bool(_SECRET_HINT.search(f"{target.get('id', '')} {target.get('name', '')}"))


def journal_steps(
    requested: List[Dict[str, Any]], ran: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Each step as run: what it was asked to do, what it touched, how it ended."""
    out: List[Dict[str, Any]] = []
    # A batch stops at its first failure, so fewer steps ran than were asked.
    for asked, done in zip(requested, ran, strict=False):
        action = asked.get("action")
        target = done.get("target")
        entry: Dict[str, Any] = {"n": done.get("step"), "action": action, "ok": done.get("ok")}
        if asked.get("selector"):
            entry["selector"] = asked["selector"]
        if isinstance(target, dict):
            entry["target"] = {k: v for k, v in target.items() if v}
        value = asked.get("value")
        if value not in (None, ""):
            if action in _INPUT_ACTIONS:
                secret = _is_secret(target, asked.get("selector") or "")
                if secret is None:
                    entry["value"] = MASK
                    entry["value_note"] = "field type unread, so the value was not recorded"
                else:
                    entry["value"] = MASK if secret else _clip(value)
            else:
                entry["value"] = _clip(value)
        if asked.get("key"):
            entry["key"] = asked["key"]
        for key in ("url", "redirected_from", "impersonating", "was", "restored_to"):
            if done.get(key):
                entry[key] = done[key]
        if action == "eval" and isinstance(done.get("result"), dict):
            entry["result"] = _clip(json.dumps(done["result"].get("value"), ensure_ascii=False))
        if done.get("error"):
            entry["error"] = _clip(done["error"])
        out.append(entry)
    return out


def build_line(
    *,
    label: Optional[str],
    instance: Dict[str, Any],
    account: str,
    raw: Dict[str, Any],
    requested: List[Dict[str, Any]],
    verdict: Any,
    console: Dict[str, Any],
    network: Dict[str, Any],
    screenshot: Optional[str],
) -> Dict[str, Any]:
    """The journal line for one call: before, steps, after, outcome."""
    user = (raw.get("effective_user") or {}).get("user") or ""
    before_url = str(raw.get("url_before") or "")
    after_url = str(raw.get("url") or "")
    line: Dict[str, Any] = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **({"step": label} if label else {}),
        **instance,
        "account": account,
        "window_user": user,
    }
    if user and account and user != account:
        line["impersonating"] = {"as": user, "original": account}
    line["before"] = {
        "url": before_url,
        "title": raw.get("title_before") or "",
        **screen_of(before_url),
    }
    line["after"] = {"url": after_url, "title": raw.get("title") or "", **screen_of(after_url)}
    if raw.get("form_record"):
        line["after"]["record"] = raw["form_record"]
    line["steps"] = journal_steps(requested, list(raw.get("steps") or []))

    page_state = raw.get("page_state") or {}
    outcome: Dict[str, Any] = {"ok": raw.get("failed_step") is None, "verdict": verdict}
    if raw.get("failed_step") is not None:
        outcome["failed_step"] = raw["failed_step"]
    if page_state.get("unread"):
        outcome["page_state_unread"] = page_state["unread"]
    for key in ("alerts", "dialogs"):
        if page_state.get(key):
            outcome[key] = page_state[key]
    if raw.get("dialogs"):
        outcome["browser_dialogs"] = raw["dialogs"]
    outcome["console_errors"] = int(console.get("errors") or 0)
    if console.get("errors"):
        outcome["console_top"] = [
            g.get("msg") for g in (console.get("top") or []) if g.get("level") == "error"
        ][:3]
    outcome["failed_requests"] = network.get("failures") or []
    if raw.get("events_unread"):
        outcome["events_unread"] = True
    line["outcome"] = outcome
    if screenshot:
        line["screenshot"] = screenshot
    return line


def append(path: str, line: Dict[str, Any]) -> int:
    """Append one line; return how many lines the journal now holds."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(mask_pii(json.dumps(line, ensure_ascii=False, default=str)) + "\n")
    with open(path, encoding="utf-8") as handle:
        return sum(1 for _ in handle)
