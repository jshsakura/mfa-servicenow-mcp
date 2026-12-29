"""The three tools behind the shared debug window.

The split is by side effect rather than by verb:

``open_debug_window``   the only tool that can put a window on the user's screen
``inspect_debug_window`` reads whatever window is already there, or reports none
``act_in_debug_window``  drives that window — clicks, types, waits

That asymmetry is the design. A read tool that opens windows on demand means a
window appears every time the model wants to check something, so inspecting and
acting both use ``find_window`` (never launches) while opening uses
``ensure_window`` (idempotent, rate-capped). Everything else — session
isolation, the launch claim, the unsaved-input guard, the single auto-login
attempt — lives in servicenow_mcp.browser as deterministic code rather than as
instructions the model is asked to follow.

Acting is classified as a WRITE (write_guards.MUTATING_TOOL_NAMES), because a
click on Save in an authenticated session creates a record just as surely as
the Table API would. The window's session is its own, so that write is
attributed to whoever the window is signed in as — which is exactly why
inspect reports that user back.

Running JavaScript is graded in two, because "read a value off the page" and
"run a script in someone's session" are not the same request:

``inspect_debug_window(evaluate=...)``  one EXPRESSION, value returned. A
    statement body is a parse error, not a silent success. It cannot be
    promised side-effect-free (``fetch(...)`` is an expression), so the
    argument itself flips the call to a write for the allow_writes gate —
    see write_guards.ARG_TRIGGERED_WRITE_ARGS.
``act_in_debug_window`` action ``eval``  arbitrary source, and therefore
    confirm='approve' AND confirm_eval='approve'.

Running SERVER-side code is not graded above both — it is off, and it is the one
capability in this repo that is refused rather than priced. ``open_debug_window``
will not point the window at Background Scripts, a Fix Script, a scheduled job or
an ATF run at all, and there is no approval argument that changes it
(_script_surface_refusal). The platform keeps those pages for a person who
genuinely needs one; whether a tool may steer there is a different question.

The older gates stay behind that block, for the window a person navigated by
hand: confirm_script_exec='approve' on the verb a step names, checked here before
the browser is touched, and in actions.py against the window's live URL — the
only place a click that lands on a runner mid-batch can be caught.

Impersonation is a step, not a tool, for the same reason: testing "what does
this user see" is never one call. It changes the whole window's session — which
every MCP session and the person watching the screen share — so both tools
report who the window is afterwards, and open_debug_window says so on the way in
when it reuses a window someone left impersonating. See browser/impersonate.py.

One window per TERMINAL (window_slot.py: each MCP process leases its own, up to
four, each with its own profile and so its own session), and every instance the
account can reach lives in it as a tab (window.py::_window_key). Two terminals
can therefore be two different users at once. So three things this module does are about
whose tab is whose rather than about the window: a tab on another configured
instance is never read, driven or navigated away from; a reused window with no
tab on this instance gets one opened beside the others; and ``reset`` clears one
instance's session out of the shared jar, never the window's.

Closing is not a tool: the user closes the window with the mouse, and a closed
window is simply reopened on the next explicit request.
"""

import logging
import os
import time
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator

from ..auth.auth_manager import AuthManager
from ..browser import impersonate as impersonate_gate
from ..browser import journal as run_journal
from ..browser import server_scripts, tab_owner
from ..browser._launch_lock import LaunchBusy
from ..browser._offload import PlaywrightUnavailable
from ..browser.actions import EVAL_ACTION, act, normalize
from ..browser.artifacts import prune as prune_artifacts
from ..browser.badge import profile_label
from ..browser.capture import MAX_WATCH_SECONDS, NoPageFound, arm, capture, navigate, pin_tab
from ..browser.cursor import resolve_marks, write_mark
from ..browser.health import PROBE_ATTEMPTS, PROBE_TIMEOUT_S, window_answers
from ..browser.impersonate import END_IMPERSONATION_ACTION, IMPERSONATE_ACTION, clear_marker
from ..browser.impersonate import describe_detected as describe_impersonation
from ..browser.impersonate import read_marker
from ..browser.launch_budget import LaunchBudgetExceeded, budget_status
from ..browser.login import auto_login, configured_username
from ..browser.login import describe as describe_login
from ..browser.login import saved_credentials, show_sign_in, sso_login
from ..browser.reaper import reap_idle_windows
from ..browser.report import compact, summarize_console, summarize_network
from ..browser.reset import reset_session
from ..browser.server_scripts import ServerScriptBlocked, navigation_rejection, surface_for_url
from ..browser.session import api_username, describe_window_user
from ..browser.session import instance_host as _host_of
from ..browser.window import (
    choose_window_slot,
    claim_window_slot,
    clear_window_state,
    ensure_window,
    find_window,
    free_window_number,
    stop_window,
    window_artifacts_dir,
    window_cursor_path,
    window_history_path,
    window_impersonation_path,
    window_is_gone,
    window_login_path,
    window_owners_path,
    window_shared_fallback,
)
from ..browser.window_slot import number_of
from ..utils.config import ServerConfig
from ..utils.registry import register_tool

logger = logging.getLogger(__name__)

SCREENSHOT_MODES = ("none", "viewport", "full", "element")
# How much of the screen read an act reply carries. A run makes dozens of act
# calls and the whole form/list/buttons read was most of each reply.
SCREEN_MODES = ("full", "brief", "none")
# brief: what tells the caller the outcome and the next move, nothing per field.
_BRIEF_SCREEN_KEYS = ("messages", "buttons", "buttons_truncated", "unread")
_BRIEF_FORM_KEYS = ("ui", "table", "sys_id", "number", "new_record")


def _screenshot_mode(value: str) -> str:
    """'true'/'false' read as viewport/none: callers sent screenshot='true' in real use."""
    low = str(value or "none").strip().lower()
    return {"true": "viewport", "yes": "viewport", "false": "none", "no": "none", "": "none"}.get(
        low, low
    )


# The second approval for the eval action. Same shape as the publish-class
# double confirm in write_guards: one flag for "this is a write", a separate
# one for "this specific write is the dangerous kind".
CONFIRM_EVAL_VALUE = "approve"

# Enough selectors to compare a broken element against its parent and a sibling
# without turning the response into a stylesheet.
MAX_STYLE_SELECTORS = 5


def _numbered(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Steps with their 1-based position, so a rejection can name which one."""
    return [{**step, "step": index} for index, step in enumerate(steps, start=1)]


def _script_surface_refusal(target_url: str) -> Optional[Dict[str, Any]]:
    """Refuse to point the window at a server-script runner. No approval argument.

    A wall, not a door, and that is deliberate here — the one place in this
    repo where the usual "gate it, never block it" rule does not apply, on the
    maintainer's instruction. The rule buys something specific: the person
    watching the screen sees the thing before it happens, in cases where they
    might reasonably say yes. Here they would not. Background Scripts via MCP is
    off, not expensive; the platform keeps the page for a human who really needs
    it, which is a different question from whether a tool may drive there.

    So there is no approval field to fill in. A gate whose answer is always no
    is just a prompt the model learns to answer for itself, and meanwhile the
    window has already moved onto the runner.

    Checked before anything opens or moves. This does not touch the window a
    person is driving by hand: they can navigate wherever they like.
    """
    if not target_url:
        return None
    surface = surface_for_url(target_url)
    if not surface:
        return None
    return {
        "success": False,
        "error": navigation_rejection(surface, url=target_url),
        "script_exec_surface": surface,
    }


class OpenDebugWindowParams(BaseModel):
    window: Optional[int] = Field(
        default=None,
        description="Debug window to drive (own session each). Parallel runners: each passes its own n.",
    )
    url: Optional[str] = Field(
        default=None, description="Page to open. Relative paths resolve against the instance."
    )
    width: int = Field(default=1440, description="Window width in pixels.")
    height: int = Field(default=900, description="Window height in pixels.")
    discard_unsaved_input: bool = Field(
        default=False,
        description="Allow navigating away from a form with unsaved input.",
    )
    new_tab: bool = Field(
        default=False,
        description="Open in a new tab, leaving the current page untouched.",
    )
    reset: bool = Field(
        default=False,
        description="Sign this instance out first: cookies, storage, tabs. Needs confirm_reset.",
    )
    confirm_reset: Optional[str] = Field(
        default=None, description="Required ('approve') when reset=true."
    )
    shared_window_ack: bool = Field(
        default=False,
        description="True only after the user OKs disrupting a busy session here.",
    )


class DebugAction(BaseModel):
    """One step. The enum below is the whole vocabulary.

    ``eval`` is in it, and it is the only member that is not a thing a person
    could do with a mouse — which is why it costs a second approval
    (``confirm_eval``) on top of the tool's own confirm.

    ``impersonate`` / ``end_impersonation`` are things a person does with the
    mouse (the avatar menu), and they are steps for the same reason the rest
    are: "be that user, open the page, click Save" is one intention. They reload
    the current page in place — see browser/impersonate.py.
    """

    action: Literal[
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
        "upload",
        "eval",
        "impersonate",
        "end_impersonation",
    ]
    selector: Optional[str] = Field(
        default=None,
        description="field=<name> from screen (opens its form tab, ticks via its label), a snapshot ref (e5), CSS, text=..., or xpath=... Frames searched too.",
    )
    value: Optional[str] = Field(
        default=None,
        description="fill/type text, select option, goto path, eval JS, wait_for JS condition, expect text, who to impersonate, drag top|center|bottom, upload: absolute local file path.",
    )
    to: Optional[str] = Field(
        default=None, description="drag: selector to drop on (selector is what is dragged)."
    )
    key: Optional[str] = Field(default=None, description="Key for press, e.g. Enter.")
    ms: Optional[int] = Field(
        default=None,
        description="Max pause for action='wait'; ends once the page settles (full before goto/reload). Prefer wait_for.",
    )
    timeout_ms: Optional[int] = Field(default=None, description="Per-step timeout. Default 5000.")
    state: Optional[str] = Field(
        default=None,
        description="wait_for: visible|hidden|attached|detached. expect: any|focused|listed|gone.",
    )

    @model_validator(mode="before")
    @classmethod
    def _step_keys(cls, data: Any) -> Any:
        """Map the step keys callers reach for; refuse the ones nothing reads.

        An unknown key was dropped without a word: wait_for's `timeout` ran on the
        5-second default, a click's `position` clicked the centre, and a step's
        `discard_unsaved_input` (a tool-level parameter) never reached its check."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for alias, real in _STEP_KEY_ALIASES.items():
            if alias in data and real not in data:
                data[real] = data.pop(alias)
        unknown = sorted(set(data) - set(cls.model_fields))
        if unknown:
            raise ValueError(
                f"step key(s) {unknown} are not read, so the step would run without them. "
                f"A step takes: {', '.join(cls.model_fields)}. Tool-level parameters "
                "(discard_unsaved_input, confirm_*) go beside actions, not in a step."
            )
        return data


# Step keys callers send for the real ones (counted in the call logs).
_STEP_KEY_ALIASES = {"url": "value", "script": "value", "timeout": "timeout_ms"}


class ActInDebugWindowParams(BaseModel):
    window: Optional[int] = Field(
        default=None,
        description="Debug window to drive (own session each). Parallel runners: each passes its own n.",
    )
    actions: List[DebugAction] = Field(
        # No cap: a batch stops at its first failed step in a visible window, and
        # every split costs a model turn (runners hit 25 and their turn limit).
        description=(
            "Steps in order. Stops at the first failure and reports it. Batch a whole screen "
            "(fill, save, expect) in one call rather than one call per step."
        ),
    )
    settle_ms: int = Field(
        default=500, description="Pause after the last step so the page can react."
    )
    screenshot: str = Field(
        default="none",
        description=(
            "none | viewport | full | element. Visual questions only: screen and page_state "
            "already give fields, buttons, dialogs, messages as text. full may be one screen."
        ),
    )
    selector: Optional[str] = Field(
        default=None, description="CSS selector for screenshot='element'."
    )
    snapshot: Optional[str] = Field(
        default=None,
        description="'page' or a ref/selector: the element outline after the steps, refs fresh.",
    )
    screen: str = Field(
        default="full",
        description=(
            "full | brief (messages, buttons, form id) | none. A failed step gets brief. "
            "To check a saved value, sn_query it rather than re-reading the screen."
        ),
    )
    since_last: bool = Field(default=True, description="Only events newer than the last read.")
    confirm_eval: Optional[str] = Field(
        default=None, description="Required ('approve') when any step is action='eval'."
    )
    confirm_script_exec: Optional[str] = Field(
        default=None,
        description="Required ('approve') to run a server-side script (Background/Fix/ATF).",
    )
    confirm_impersonate: Optional[str] = Field(
        default=None,
        description="Required for impersonate: the user(s) the user approved becoming, by name: 'a, b'.",
    )
    discard_unsaved_input: bool = Field(
        default=False,
        description="Allow goto, reload or impersonation to leave a form holding unsaved input.",
    )
    shared_window_ack: bool = Field(
        default=False,
        description="True only after the user OKs disrupting a busy session here.",
    )
    journal: Optional[str] = Field(
        default=None,
        description="Run journal (.jsonl path or run name): appends who/where/what/result per call.",
    )
    journal_step: Optional[str] = Field(
        default=None, description="Label for this call's journal line, e.g. '3 Approve change'."
    )
    journal_screenshot: str = Field(
        default="on_fail", description="Journal capture: on_fail | always | none."
    )


class InspectDebugWindowParams(BaseModel):
    window: Optional[int] = Field(
        default=None,
        description="Debug window to drive (own session each). Parallel runners: each passes its own n.",
    )
    watch_seconds: float = Field(
        default=0,
        description="Record while the user clicks. 0 reads what already happened.",
    )
    screenshot: str = Field(
        default="none",
        # Over the 80-char target on purpose. `full` is the one value here that
        # can quietly not do what its name says: the page's scroller is often a
        # component in a shadow root, which cannot be driven, so the capture
        # falls back to one screen. The reply carries the reason (`only_viewport`
        # / `truncated`) — this is the line that stops it being a surprise.
        description=(
            "none | viewport | full | element (needs selector). Visual questions "
            "only — read values with evaluate/styles, which are far cheaper. "
            "full can come back as one screen — the reply says why."
        ),
    )
    selector: Optional[str] = Field(
        default=None, description="CSS selector for screenshot='element'."
    )
    styles: List[str] = Field(
        default_factory=list,
        description="Selectors to report computed layout styles and box for.",
    )
    since_last: bool = Field(default=True, description="Only events newer than the last inspect.")
    after_seq: Optional[int] = Field(
        default=None, description="Read from this event sequence instead of the cursor."
    )
    snapshot: Optional[str] = Field(
        default=None,
        description="'page' or a ref/selector: elements with refs (e5) to act on. Cheaper than a screenshot.",
    )
    evaluate: Optional[str] = Field(
        default=None,
        description="A JS expression to read from the page. Statements need act's eval.",
    )
    confirm_script_exec: Optional[str] = Field(
        default=None,
        description="Required ('approve') when evaluate posts to a server-script endpoint.",
    )


def _resolve_url(config: ServerConfig, url: Optional[str]) -> str:
    if not url:
        return ""
    if url.startswith(("http://", "https://")):
        return url
    base = str(config.instance_url or "").rstrip("/")
    return f"{base}/{url.lstrip('/')}" if base else url


def _window_account(config: ServerConfig, auth_manager: AuthManager, state: Any) -> str:
    """The user this window SIGNED IN as — not necessarily who it is right now.

    The badge draws anyone else as an impersonation, so this has to be the real
    account: while impersonating, the page itself no longer knows it. The marker
    holds the answer it read before the switch; the configured browser login is
    the answer for a window nobody has impersonated in. An OAuth or API-key
    profile has neither, and the badge simply names whoever is signed in.
    """
    marker = read_marker(window_impersonation_path(auth_manager), state.started_at)
    if marker and marker.get("original"):
        return str(marker["original"])
    return configured_username(config)


def _window_identity(state: Any, config: ServerConfig, auth_manager: Any = None) -> Dict[str, Any]:
    """Always echo which window this is: its instance, and which terminal's.

    Acting on the wrong window is the failure this repo guards against
    everywhere else. The on-screen badge answers it for the user (`MCP DEBUG 2`);
    this answers it for the model.
    """
    out: Dict[str, Any] = {
        "instance_target": state.instance_host or str(config.instance_url or ""),
        "window": number_of(state.profile_dir),
    }
    if auth_manager is not None and window_shared_fallback(auth_manager):
        own = free_window_number(auth_manager)
        out["window_shared"] = (
            "Shared with another running terminal (a window costs ~550MB). Impersonating "
            "here changes it for them too"
            + (
                f"; to impersonate, take your own: open_debug_window(window={own}, url=...)."
                if own
                else "."
            )
        )
    return out


def _window_gone_result(
    auth_manager: AuthManager, exc: BaseException, **extra: Any
) -> Dict[str, Any]:
    """The window was closed while this call ran. Say that, not Playwright.

    Two things have to happen and neither is optional. The state file still
    describes a window that is not there, so it is dropped — otherwise the next
    ``ensure_window`` reuses a dead pid and the failure comes back wearing a
    different message. And the caller gets a sentence naming the next call,
    because the raw error names a ``BrowserContext`` method, which tells the
    reader nothing about what to do.

    Reported as ``window_open: False`` rather than as a tool failure with a stack
    string: nothing was read and nothing was done, which is a state, not a fault.
    """
    logger.info("The debug window was closed mid-call: %s", exc)
    try:
        clear_window_state(auth_manager)
    except OSError as clear_exc:  # pragma: no cover - best effort
        logger.debug("Could not clear the stale debug-window state: %s", clear_exc)
    return {
        "success": False,
        "window_open": False,
        "window_closed_mid_call": True,
        "error": (
            "The debug window was closed while this call was running, so nothing was "
            "read or changed. Its stale state has been cleared — call open_debug_window "
            "to get a window again."
        ),
        **extra,
    }


@register_tool(
    name="open_debug_window",
    params=OpenDebugWindowParams,
    description="Open a visible browser window on the user's screen for shared debugging. Reuses an open one.",
    serialization="raw_dict",
    return_type=dict,
)
def open_debug_window(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: OpenDebugWindowParams,
) -> Dict[str, Any]:
    # First, before any window path is computed: which window is this terminal's.
    choice = choose_window_slot(auth_manager, params.window)
    if choice is not None:
        return choice
    claim_window_slot(auth_manager)
    target_url = _resolve_url(config, params.url)

    # Checked before the window is opened or moved. See _script_surface_refusal:
    # this one is a block rather than a gate, and it is the only one.
    landing = _script_surface_refusal(target_url)
    if landing:
        return landing

    # A gate, not a wall: resetting is a thing people legitimately want before a
    # test, and it is also the one option here that destroys somebody else's
    # signed-in session in a window they are looking at. So it costs a second
    # approval and nothing more. Checked before the window is touched.
    if params.reset and str(params.confirm_reset or "").strip().lower() != CONFIRM_EVAL_VALUE:
        return {
            "success": False,
            "error": (
                "reset=true signs this instance out of the shared window — its cookies, "
                "web storage and tabs — and the person watching loses their session with "
                f"it. That needs confirm_reset='{CONFIRM_EVAL_VALUE}'. Other instances' "
                "tabs in the same window are not touched."
            ),
        }
    if params.reset and not str(config.instance_url or "").strip():
        return {
            "success": False,
            "error": (
                "reset=true needs a configured instance_url: with no host to scope by, "
                "the only reset available would clear every session in the window."
            ),
        }
    idle_taken: List[Dict[str, Any]] = []
    if params.reset:
        shared = tab_owner.shared_window_refusal(
            window_owners_path(auth_manager),
            _host_of(str(config.instance_url)),
            "reset=true signs the instance out and closes its tabs, which",
            acknowledged=params.shared_window_ack,
        )
        if shared:
            return shared
        idle_taken = tab_owner.idle_others(
            window_owners_path(auth_manager), _host_of(str(config.instance_url))
        )

    # Before the population grows, retire whatever is provably unused. Never
    # fatal: an unusable reaper must not stand between the user and a window.
    try:
        retired = reap_idle_windows(auth_manager)
    except Exception as exc:  # noqa: BLE001 - housekeeping, not the job
        logger.debug("Could not reap idle debug windows: %s", exc)
        retired = []

    # Reported on EVERY path, including the failures: a window that vanished
    # from the user's screen has to be accounted for even when the call that
    # retired it then went on to fail.
    housekeeping: Dict[str, Any] = {"closed_idle_windows": retired} if retired else {}

    try:
        state, opened = ensure_window(
            auth_manager,
            url=target_url,
            viewport=(max(320, params.width), max(240, params.height)),
        )
    except (LaunchBudgetExceeded, LaunchBusy) as exc:
        return {"success": False, "error": str(exc), **housekeeping}
    except PlaywrightUnavailable as exc:
        return {"success": False, "error": str(exc), **housekeeping}
    except (RuntimeError, TimeoutError, OSError) as exc:
        logger.warning("Could not open the debug window: %s", exc)
        return {"success": False, "error": str(exc), **housekeeping}

    # Alive by process/port/tabs is not the same as answering. A frozen tab used
    # to be reused forever, each call waiting out a long timeout. See health.py.
    restarted: Optional[Dict[str, Any]] = None
    if not opened and window_answers(state) is False:
        busy = [] if params.shared_window_ack else tab_owner.busy_others_anywhere(state.owners_path)
        if busy:
            return {
                "success": False,
                "window_frozen": True,
                "other_sessions": busy,
                "error": (
                    f"The debug window does not answer ({PROBE_ATTEMPTS} checks, "
                    f"{PROBE_TIMEOUT_S:.0f}s each, no reply). Restarting it closes every tab, "
                    "and another MCP session used it in the last few minutes. Ask the user, "
                    "then retry with shared_window_ack=true to restart it."
                ),
                **housekeeping,
            }
        old_pid = state.pid
        stop_window(auth_manager, state=state)
        try:
            state, opened = ensure_window(
                auth_manager,
                url=target_url,
                viewport=(max(320, params.width), max(240, params.height)),
            )
        except (LaunchBudgetExceeded, LaunchBusy, PlaywrightUnavailable) as exc:
            return {"success": False, "window_frozen": True, "error": str(exc), **housekeeping}
        except (RuntimeError, TimeoutError, OSError) as exc:
            logger.warning("Could not restart the frozen debug window: %s", exc)
            return {"success": False, "window_frozen": True, "error": str(exc), **housekeeping}
        restarted = {
            "reason": (
                f"the window did not answer {PROBE_ATTEMPTS} checks of "
                f"{PROBE_TIMEOUT_S:.0f}s; it was closed and reopened on the same profile "
                "(sign-in kept unless the session itself expired)"
            ),
            "old_pid": old_pid,
        }

    tab_owner.touch(state.owners_path, state.instance_host)
    result: Dict[str, Any] = {
        "success": True,
        "opened": opened,
        "reused": not opened,
        **_window_identity(state, config, auth_manager),
        **housekeeping,
    }
    if restarted:
        result["restarted"] = restarted

    # The badge shows the PROFILE and the account, not the address — the
    # address bar is directly above it. See browser/badge.py.
    profile = profile_label(config)
    account = _window_account(config, auth_manager, state)

    # Before anything is navigated or armed: the point of a reset is that what
    # comes after it starts from nothing.
    if params.reset and not opened:
        try:
            wiped = reset_session(
                state,
                landing_url=str(config.instance_url or "").rstrip("/") + "/",
                allow_discard=params.discard_unsaved_input,
            )
        except (PlaywrightUnavailable, RuntimeError, TimeoutError, OSError) as exc:
            # A reset that did not happen must never be reported as one — the
            # caller is about to run a test on the state it claims to have made.
            return {
                **result,
                "success": False,
                "reset": False,
                "error": f"The reset failed: {exc}",
            }
        if not wiped.get("reset"):
            return {**result, "success": False, **wiped}
        if idle_taken:
            result["idle_sessions_overridden"] = _idle_note(idle_taken)
        # The marker describes a session that no longer exists. Cleared here
        # rather than inside reset_session, which knows about pages and cookies
        # and deliberately not about where this window keeps its files.
        clear_marker(window_impersonation_path(auth_manager))
        # The badge compares against the account this window signed in as, and
        # the marker it was reading a moment ago is now describing a session
        # that was just cleared.
        account = configured_username(config)
        result["reset"] = {
            key: wiped[key]
            for key in (
                "closed_tabs",
                "cookies_cleared",
                "cookies_kept",
                "cookies_note",
                "storage_cleared",
                "cache_cleared",
            )
            if key in wiped
        }
        result["url"] = wiped.get("url")
        result["reset_note"] = (
            "This instance is signed out; other instances' tabs in this window kept "
            "their sessions. The HTTP cache is per-browser and was emptied for all of "
            "them. The one auto-login attempt is NOT given back — it is only ever spent "
            "by a password the server refused, and a reset does not make one correct."
        )
    elif params.reset:
        # A window that did not exist a moment ago has nothing to reset, and
        # saying "reset" about a fresh profile would be a claim nobody verified.
        result["reset"] = {"skipped": "the window was just opened, so it was already blank"}

    # A brand new window navigates via the command line; an existing one has to
    # be told, and that is where unsaved input can be destroyed.
    if target_url and not opened:
        try:
            moved = navigate(
                state,
                url=target_url,
                profile=profile,
                account=account,
                allow_discard=params.discard_unsaved_input,
                new_tab=params.new_tab,
            )
        except Exception as exc:  # noqa: BLE001 - narrowed immediately below
            if window_is_gone(exc):
                return _window_gone_result(auth_manager, exc, **housekeeping)
            if not isinstance(exc, (NoPageFound, RuntimeError, TimeoutError)):
                raise
            return {**result, "success": False, "error": str(exc)}
        if not moved.get("navigated"):
            # Only reachable now when a real keystroke was observed — a guess
            # opens a new tab instead of refusing (see capture.navigate).
            return {
                **result,
                "navigated": False,
                "url": moved.get("url"),
                "blocked_by_unsaved_input": moved.get("blocked_by_unsaved_input"),
                "input_basis": moved.get("input_basis"),
                "hint": (
                    "Someone typed in these fields. Use new_tab=true to open this "
                    "alongside without touching them, or discard_unsaved_input=true "
                    "to navigate anyway."
                ),
            }
        result["url"] = moved.get("url")
        if moved.get("new_tab"):
            result["new_tab"] = True
            result["tabs"] = moved.get("tabs")
        if moved.get("claimed_by_other_url"):
            # Another MCP session is working in that tab and said so. Never
            # silent: a tab appeared that this caller did not ask for, and the
            # reason is somebody else's work, not a setting.
            result["opened_beside"] = (
                f"Opened in a new tab: another MCP session is working in the tab at "
                f"{moved['claimed_by_other_url']}, and navigating it would have taken "
                "the page out from under them."
            )
        if moved.get("opened_beside_url"):
            # One window holds every instance this account can reach, so the tab
            # that was active is routinely another instance's — or the person's
            # own page. Never navigated away from; said, not silent.
            result["opened_beside"] = (
                f"Opened in a new tab: the active one was on {moved['opened_beside_url']}, "
                "not on this instance, and taking it over would end a session nobody "
                "asked to end."
            )
        # Said, never silent: a tab disappearing from the user's screen is
        # their tab, and a cap that gave up must not look like one that worked.
        for key in ("closed_tabs_note", "tabs_note", "opened_behind"):
            if moved.get(key):
                result[key] = moved[key]
        if moved.get("kept_input"):
            # Said, not silent: a tab appeared that the caller did not ask for,
            # and the reason is fields that merely look edited.
            result["opened_beside"] = (
                f"Opened in a new tab rather than disturbing {len(moved['kept_input'])} "
                "field(s) that look filled in. No keystroke was observed in them, so "
                "this is probably a widget's own defaults — pass discard_unsaved_input="
                "true to reuse the tab instead."
            )
    elif target_url:
        result["url"] = target_url

    # Arm the collector NOW, not on the first inspect. Otherwise the submit
    # that caused the bug happens before anything is watching it.
    landed_user = None
    try:
        armed = arm(state, profile=profile, account=account)
        if not armed.get("armed") and not target_url and not opened and config.instance_url:
            # A reused window is shared across instances now, so "open the debug
            # window" for one of them can land on a window that has no tab HERE —
            # the person would be looking at another instance and nothing would
            # have happened. Give this instance a tab of its own, beside the
            # others rather than instead of them. Only when no url was asked for:
            # with one, the navigation above has already put a tab here.
            home = str(config.instance_url or "").rstrip("/") + "/"
            try:
                moved = navigate(state, url=home, profile=profile, account=account, new_tab=True)
                result["url"] = moved.get("url")
                result["opened_tab"] = (
                    "This window had no tab on this instance, so one was opened beside "
                    "the tabs already in it."
                )
                armed = arm(state, profile=profile, account=account)
            except (NoPageFound, RuntimeError, TimeoutError) as exc:
                logger.info("Could not give this instance a tab in the shared window: %s", exc)
        result["recording"] = bool(armed.get("armed"))
        if opened and armed.get("tab_id"):
            # A window this call just launched holds one tab and it was opened
            # for this session, so it is this session's from here on. Every
            # OTHER path into a tab leaves the pin alone: reading or driving a
            # page somebody else is working in must not turn into a claim on it
            # (see browser/tab_owner.py).
            pin_tab(state, str(armed["tab_id"]))
        if armed.get("armed"):
            # The landed truth, read from the page while attached — so the
            # caller does not spend a follow-up inspect confirming the open.
            if armed.get("url"):
                result["url"] = armed["url"]
            landed_user = armed.get("user")
        else:
            result["recording_note"] = (
                f"Not recording yet ({armed.get('reason')}). Open a page in the window; "
                "inspect_debug_window will arm it on the next call."
            )
    except Exception as exc:  # noqa: BLE001 - narrowed immediately below
        if window_is_gone(exc):
            return _window_gone_result(auth_manager, exc, **housekeeping)
        if not isinstance(exc, (PlaywrightUnavailable, RuntimeError, TimeoutError, OSError)):
            raise
        logger.info("Could not arm the debug collector yet: %s", exc)
        result["recording"] = False

    # Sign the window in with what the server already knows, once per window.
    # Runs after arming so the login round-trip is itself recorded, and after
    # navigation so the form it looks at is the one on the target page.
    #
    # ``driven_url`` is which tab that was. The window is shared with the person
    # using it, and their tabs are not places to type an instance password —
    # login.py fills the tab we pointed at the instance, or none at all.
    login = auto_login(
        state,
        credentials=saved_credentials(config),
        marker_path=window_login_path(auth_manager),
        driven_url=str(result.get("url") or ""),
        sso=sso_login(config),
    )
    # Only "no credentials configured" stays out of the response. The other two
    # quiet statuses — no form, no tab — used to be suppressed as "nothing
    # happened and nothing is wrong", which is what made a window that came up
    # signed out with no auto_login field at all impossible to diagnose: the
    # absence of the key read as "it did not need to run".
    if login.get("status") not in (None, "no_credentials"):
        result["auto_login"] = login.get("status")
    login_note = describe_login(login)
    # Tabs open behind so work never takes the keyboard, but a login or an MFA
    # code only the person can finish must be in front of them, or they never
    # see it (measured: "enter the code in tab 2" for a tab nobody had seen).
    if login.get("dialog"):
        shown = login["dialog"]
        result["page_dialog"] = (
            f"Closed the page's {shown.get('type')} {shown.get('message')!r} with OK: "
            "it was holding the page before sign-in."
        )
    # A page held by a dialog answers no script, and finding the sign-in tab
    # reads every tab: it would wait out its whole timeout on this one.
    if login.get("status") not in ("dialog_open", "page_blocked"):
        waiting = show_sign_in(state, driven_url=str(result.get("url") or ""))
        if waiting:
            result["sign_in_in_front"] = waiting

    # Who the window was signed in as, read at arm time. Only attached when
    # auto_login did not run a submit afterwards — a user read BEFORE a login
    # that then landed would be a stale claim about the session it changed.
    if landed_user and login.get("status") in (None, "no_credentials", "already_attempted"):
        identity = describe_window_user(landed_user, api_username(config))
        if identity.get("window_user"):
            result["window_user"] = identity["window_user"]
            if identity.get("note"):
                result["session_note"] = identity["note"]

    used, allowance = budget_status(window_history_path(auth_manager))
    if used >= allowance - 1:
        result["launch_budget"] = f"{used}/{allowance} recent launches"

    # Reusing a window that someone left impersonating is the surprise this
    # feature could most easily cause — the page looks normal and every ACL is
    # somebody else's. Say it on the way in, not after the confusing result.
    marker = read_marker(window_impersonation_path(auth_manager), state.started_at)
    if marker:
        result["impersonating"] = {
            "as": marker.get("as"),
            "original": marker.get("original") or None,
        }
        result["impersonation_note"] = (
            f"This window is impersonating '{marker.get('as')}'. Use "
            "act_in_debug_window action='end_impersonation' to go back to "
            f"'{marker.get('original') or 'the signed-in account'}'."
        )

    if login_note:
        result["hint"] = login_note
    elif opened:
        result["hint"] = (
            "This window has its own ServiceNow session, so it may ask for login once. "
            "Sign in there; impersonating or logging out here cannot affect MCP API calls."
        )
    return result


def _forget_cached_reads() -> None:
    """Drop every cached query page after the window may have written.

    A click on Save or an eval'd XHR changes records the MCP never sees, and
    sn_query answers from a 30 s cache: a read right after the change returned
    the value from before it (measured — same call, answered in 1 ms with the
    pre-PATCH body). Which table changed is unknowable from here, so all of it
    goes; the cost is a re-fetch, never a stale row.
    """
    from servicenow_mcp.tools.sn_api import invalidate_query_cache

    invalidate_query_cache()


@register_tool(
    name="inspect_debug_window",
    params=InspectDebugWindowParams,
    description="Read the shared debug window: screen (form fields, buttons, list), outline with refs, console errors, XHR, screenshot, JS. Never opens one. act already returns the screen: no read right after it.",
    serialization="raw_dict",
    return_type=dict,
)
def inspect_debug_window(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: InspectDebugWindowParams,
) -> Dict[str, Any]:
    try:
        return _inspect_debug_window(config, auth_manager, params)
    finally:
        if params.evaluate:
            _forget_cached_reads()


def _inspect_debug_window(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: InspectDebugWindowParams,
) -> Dict[str, Any]:
    choice = choose_window_slot(auth_manager, params.window)
    if choice is not None:
        return choice
    claim_window_slot(auth_manager)
    params.screenshot = _screenshot_mode(params.screenshot)
    if params.screenshot not in SCREENSHOT_MODES:
        return {
            "success": False,
            "error": f"screenshot must be one of: {', '.join(SCREENSHOT_MODES)}.",
        }
    if params.screenshot == "element" and not params.selector:
        return {"success": False, "error": "screenshot='element' requires a selector."}

    # `fetch('/sys.scripts.do', {method:'POST'})` is an expression, so the read
    # tool can run a background script without ever loading its page. Same
    # approval as the act path — one gate, whichever door it comes through.
    if params.evaluate and not server_scripts.approved(params.confirm_script_exec):
        surface = server_scripts.surface_in_source(params.evaluate)
        if surface:
            return {
                "success": False,
                "error": server_scripts.rejection(surface),
                "script_exec_surface": surface,
            }

    # A read tool has no approval to give, so a switch from here is sent to the
    # door that has one rather than refused outright.
    if params.evaluate and impersonate_gate.calls_endpoint(params.evaluate):
        return {
            "success": False,
            "error": (
                "This expression switches the window's user. Use act_in_debug_window "
                f"with an impersonate step and {impersonate_gate.CONFIRM_FIELD}='<user>' — "
                "after asking the user."
            ),
        }

    state = find_window(auth_manager)
    if state is None:
        # Deliberately does NOT open one. See the module docstring.
        return {
            "success": False,
            "window_open": False,
            "error": "No debug window is open. Call open_debug_window first.",
        }
    tab_owner.touch(state.owners_path, state.instance_host)

    cursor_path = window_cursor_path(auth_manager)
    marks = resolve_marks(cursor_path, since_last=params.since_last, explicit=params.after_seq)
    artifacts_dir = window_artifacts_dir(auth_manager)
    shot_path = (
        os.path.join(artifacts_dir, f"shot-{int(time.time() * 1000)}.png")
        if params.screenshot != "none"
        else ""
    )

    try:
        raw = capture(
            state,
            profile=profile_label(config),
            account=_window_account(config, auth_manager, state),
            marks=marks,
            watch_seconds=min(float(params.watch_seconds), MAX_WATCH_SECONDS),
            screenshot=params.screenshot,
            selector=params.selector,
            style_selectors=params.styles[:MAX_STYLE_SELECTORS],
            screenshot_path=shot_path,
            evaluate_expression=params.evaluate,
            snapshot=(params.snapshot or "").strip() or None,
        )
    except (NoPageFound, PlaywrightUnavailable) as exc:
        return {"success": False, "window_open": True, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - narrowed immediately below
        if window_is_gone(exc):
            return _window_gone_result(auth_manager, exc)
        if not isinstance(exc, (RuntimeError, TimeoutError, ValueError, OSError)):
            raise
        logger.warning("Debug window inspection failed: %s", exc)
        return {"success": False, "window_open": True, "error": str(exc)}

    report = compact(raw, artifacts_dir=artifacts_dir)
    # After the write, so this call's own artifact is the newest and can never
    # be the one removed. Housekeeping — never fatal, and silent unless it did
    # something (see browser/artifacts.py).
    report.update(prune_artifacts(artifacts_dir))
    write_mark(cursor_path, report.get("tab_id", ""), report.get("next_seq", 0))

    identity = describe_window_user(raw.get("effective_user"), api_username(config))
    result: Dict[str, Any] = {
        "success": True,
        "window_open": True,
        **_window_identity(state, config, auth_manager),
        **report,
    }
    if identity.get("window_user"):
        result["window_user"] = identity["window_user"]

    # Someone else's impersonation is still this window's session: the batch
    # that started it may have run in another MCP session entirely, so a read
    # has to say so rather than let "why is this user denied?" be investigated
    # against the wrong account.
    impersonation = describe_impersonation(
        raw.get("effective_user"),
        read_marker(window_impersonation_path(auth_manager), state.started_at),
    )
    if impersonation:
        result["impersonating"] = impersonation

    if raw.get("tab_claimed_by_other"):
        # A read of another session's tab is still a valid read — but of THEIR
        # page. Said, never silent: the failure this replaces was two terminals
        # describing one tab as if each had it to itself. Only raised when
        # another LIVE session actually claims the tab; "not opened by me" is
        # the ordinary case and saying it every call would be noise.
        result["tab_note"] = (
            "This tab is one another MCP session is working in. Reading it is fine; "
            "call open_debug_window with a url to get a tab of your own before driving it."
        )
    if identity.get("note"):
        result["session_note"] = identity["note"]
    elif not identity.get("window_user") and not result.get("sign_in"):
        # With a sign_in verdict on the result, that is the answer; this guess
        # would only contradict it.
        result["session_note"] = (
            "Could not read a signed-in user from the page — the window may still "
            "need a login, or the page is not a ServiceNow UI."
        )

    if raw.get("evaluation"):
        result["evaluation"] = raw["evaluation"]
    if raw.get("screen"):
        result["screen"] = raw["screen"]

    if len(params.styles) > MAX_STYLE_SELECTORS:
        result["styles_omitted"] = len(params.styles) - MAX_STYLE_SELECTORS
    return result


def _idle_note(idle: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What a session-wide change went ahead over without asking.

    Idle sessions no longer stop the change (tab_owner.BUSY_WITHIN_S), but the
    window they were last in has changed under them, so it is named, not silent.
    """
    return {
        "sessions": idle,
        "note": (
            f"{len(idle)} other MCP session(s) had used this instance in the window but "
            f"not in the last {int(tab_owner.BUSY_WITHIN_S // 60)} minutes, so this went "
            "ahead without asking. Their tabs on it now see the change too."
        ),
    }


def _identity_change_refusal(
    auth_manager: AuthManager, state: Any, steps: List[Dict[str, Any]], acknowledged: bool
) -> Optional[Dict[str, Any]]:
    what = ""
    if any(step["action"] == IMPERSONATE_ACTION for step in steps):
        what = "Impersonating switches the user of the whole window session, which"
    elif any(step["action"] == END_IMPERSONATION_ACTION for step in steps):
        marker = read_marker(window_impersonation_path(auth_manager), state.started_at) or {}
        if marker.get("owner") == tab_owner.OWNER_ID:
            return None
        what = "Ending an impersonation this session did not start switches the user back, which"
    if not what:
        return None
    refusal = tab_owner.shared_window_refusal(
        state.owners_path, state.instance_host, what, acknowledged=acknowledged
    )
    own = free_window_number(auth_manager) if refusal else None
    if refusal and own:
        # The other way out, and usually the right one: a window of this
        # terminal's own is a second cookie jar, so nobody is disrupted.
        refusal["own_window"] = (
            f"Or open your own window and impersonate there without touching theirs: "
            f"open_debug_window(window={own}, url=<page>), then retry."
        )
    return refusal


def _inherited_impersonation_refusal(
    auth_manager: AuthManager, state: Any, steps: List[Dict[str, Any]], confirm: Any
) -> Optional[Dict[str, Any]]:
    """Refuse to drive a window another session left impersonating, unless named.

    A terminal that takes over an idle window (window_slot.IDLE_RELEASE_S) gets
    its session as it was left: still someone else, with that user's roles,
    and every save recorded in their name. The page looks normal, so the batch
    would just run. A switch or an end in the same batch is its own decision,
    gated where it is made; anything else needs the user named.
    """
    if any(step["action"] in (IMPERSONATE_ACTION, END_IMPERSONATION_ACTION) for step in steps):
        return None
    marker = read_marker(window_impersonation_path(auth_manager), state.started_at)
    if not marker:
        return None
    if marker.get("owner") and marker.get("owner") == tab_owner.OWNER_ID:
        return None
    who = str(marker.get("as"))
    if str(confirm or "").strip().lower() == who.lower():
        return None
    original = marker.get("original") or "the signed-in account"
    return {
        "success": False,
        "error": (
            f"This window is still impersonating '{who}': another MCP session, or this "
            "terminal before a restart, switched it and left it that way. Every step here "
            f"would run as '{who}' — their roles, and every save recorded in their name. "
            f"To work as yourself: action='end_impersonation' first (back to '{original}'). "
            f"Only if acting as '{who}' is what the user asked for: retry with "
            f"{impersonate_gate.CONFIRM_FIELD}='{who}'."
        ),
        "impersonating": {"as": who, "original": marker.get("original") or None},
        "needs": impersonate_gate.CONFIRM_FIELD,
    }


# Fields a successful step only echoes back from the request: the selector and
# key the caller sent, and a wait's own duration (already in "ms"). A failed step
# keeps all of them — that is where "which selector missed" is the answer.
_STEP_ECHO_FIELDS = ("selector", "key", "waited_ms")


# A successful step that carries nothing but these says only "it ran": its
# number goes in ok_steps instead of a whole entry (10% of every reply was
# `{"step":n,"action":..,"ok":true,"ms":..}` the caller had just sent).
_PLAIN_STEP_KEYS = frozenset({"step", "action", "ok", "ms"})


def _lean_steps(steps: Any) -> List[Any]:
    """Drop request echoes from steps that succeeded; keep every output field."""
    return _split_steps(steps)[0]


def _split_steps(steps: Any) -> Tuple[List[Any], List[int]]:
    """(steps that say something, numbers of plain successful steps)."""
    lean: List[Any] = []
    plain: List[int] = []
    for step in steps or []:
        if isinstance(step, dict) and step.get("ok"):
            step = {k: v for k, v in step.items() if k not in _STEP_ECHO_FIELDS}
            if set(step) <= _PLAIN_STEP_KEYS and isinstance(step.get("step"), int):
                plain.append(step["step"])
                continue
        lean.append(step)
    return lean, plain


def _steps_block(steps: Any) -> Dict[str, Any]:
    lean, plain = _split_steps(steps)
    out: Dict[str, Any] = {"steps": lean}
    if plain:
        out["ok_steps"] = _ranges(plain)
    return out


def _ranges(numbers: List[int]) -> str:
    """[1, 2, 3, 5] -> "1-3,5"."""
    out: List[str] = []
    for n in sorted(numbers):
        if out and "-" in out[-1] and int(out[-1].split("-")[1]) == n - 1:
            out[-1] = f"{out[-1].split('-')[0]}-{n}"
        elif out and "-" not in out[-1] and int(out[-1]) == n - 1:
            out[-1] = f"{out[-1]}-{n}"
        else:
            out.append(str(n))
    return ",".join(out)


def _write_journal(
    path: str,
    params: ActInDebugWindowParams,
    config: ServerConfig,
    auth_manager: AuthManager,
    state: Any,
    raw: Dict[str, Any],
    steps: List[Dict[str, Any]],
    report: Dict[str, Any],
    shot: Optional[str],
) -> Dict[str, Any]:
    """Append this call's line. A write that fails is reported, never skipped quietly."""
    events = [event for event in raw.get("events") or [] if isinstance(event, dict)]
    line = run_journal.build_line(
        label=params.journal_step,
        instance={
            "instance": profile_label(config),
            "host": state.instance_host or str(config.instance_url or ""),
            "window": number_of(state.profile_dir),
        },
        account=_window_account(config, auth_manager, state),
        raw=raw,
        requested=steps,
        verdict=report.get("verdict"),
        console=summarize_console(events),
        network=summarize_network(events),
        screenshot=shot,
    )
    try:
        count = run_journal.append(path, line)
    except OSError as exc:
        return {"written": False, "path": path, "error": str(exc)[:200]}
    return {"written": True, "path": path, "lines": count}


@register_tool(
    name="act_in_debug_window",
    params=ActInDebugWindowParams,
    description="Drive the debug window: click, fill, press, upload a local file, eval, impersonate; expect checks mid-batch, so one call covers a screen. Returns screen (fields, buttons, list, messages): no eval needed to read the page.",
    serialization="raw_dict",
    return_type=dict,
)
def act_in_debug_window(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ActInDebugWindowParams,
) -> Dict[str, Any]:
    try:
        result = _act_in_debug_window(config, auth_manager, params)
        if (
            getattr(params, "journal", None)
            and isinstance(result, dict)
            and "journal" not in result
        ):
            # A test report missing a step must say so, not just be shorter.
            result["journal"] = {
                "written": False,
                "why": "This call stopped before its steps ran, so no line was added.",
            }
        return result
    finally:
        if True:
            _forget_cached_reads()


def _shape_screen(screen: Dict[str, Any], mode: str) -> Optional[Dict[str, Any]]:
    """The screen read cut to ``mode``; None means leave it out of the reply."""
    if mode == "none":
        return None
    if mode != "brief":
        return screen
    out = {key: screen[key] for key in _BRIEF_SCREEN_KEYS if key in screen}
    form = screen.get("form")
    if isinstance(form, dict):
        out["form"] = {key: form[key] for key in _BRIEF_FORM_KEYS if key in form}
    return out


def _runs_source(step: Dict[str, Any]) -> bool:
    """Steps whose value is JavaScript run in the page: eval, and a wait_for condition.

    A condition is a single expression, the same thing inspect_debug_window's
    evaluate reads without a second approval — so it is not gated as eval is,
    but it meets the server-script and impersonation checks every source does.
    """
    if step["action"] == EVAL_ACTION:
        return True
    return step["action"] == "wait_for" and not step.get("selector") and bool(step.get("value"))


def _act_in_debug_window(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ActInDebugWindowParams,
) -> Dict[str, Any]:
    choice = choose_window_slot(auth_manager, params.window)
    if choice is not None:
        return choice
    claim_window_slot(auth_manager)
    params.screenshot = _screenshot_mode(params.screenshot)
    if params.screenshot not in SCREENSHOT_MODES:
        return {
            "success": False,
            "error": f"screenshot must be one of: {', '.join(SCREENSHOT_MODES)}.",
        }
    if params.screenshot == "element" and not params.selector:
        return {"success": False, "error": "screenshot='element' requires a selector."}
    if params.screen not in SCREEN_MODES:
        return {
            "success": False,
            "error": f"screen must be one of: {', '.join(SCREEN_MODES)}.",
        }
    journal_path = ""
    if params.journal:
        if params.journal_screenshot not in run_journal.JOURNAL_SCREENSHOT_MODES:
            return {
                "success": False,
                "error": "journal_screenshot must be one of: "
                + ", ".join(run_journal.JOURNAL_SCREENSHOT_MODES),
            }
        try:
            journal_path = run_journal.resolve_path(params.journal)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}

    try:
        steps = normalize([action.model_dump() for action in params.actions])
    except ValueError as exc:
        # Rejected before the browser is touched: a batch that would fail
        # halfway leaves the page in a state nobody planned.
        return {"success": False, "error": str(exc)}

    # Running code is a bigger ask than clicking, so it takes its own approval
    # on top of the tool's. The tool-level confirm means "drive the page"; this
    # one means "run this source, which can do anything the signed-in user can".
    eval_steps = [step["step"] for step in _numbered(steps) if step["action"] == EVAL_ACTION]
    if eval_steps and str(params.confirm_eval or "").strip().lower() != CONFIRM_EVAL_VALUE:
        return {
            "success": False,
            "error": (
                f"Step(s) {eval_steps} run arbitrary JavaScript in the signed-in window. "
                f"That needs confirm_eval='{CONFIRM_EVAL_VALUE}' in addition to confirm. "
                "Show the user the source first — it can do anything they can."
            ),
            "eval_steps": eval_steps,
        }

    # Becoming someone else is done in THEIR name, so it takes an approval that
    # names them — see browser/impersonate.py. A hand-written POST in an eval is
    # the same act and meets the same gate.
    blocked = impersonate_gate.approval_problem(
        [step["value"] for step in steps if step["action"] == IMPERSONATE_ACTION],
        [step["value"] for step in steps if _runs_source(step)],
        params.confirm_impersonate,
    )
    if blocked:
        return {"success": False, "error": blocked, "needs": impersonate_gate.CONFIRM_FIELD}

    # A click on Run in Background Scripts is not the same request as a click on
    # Save, and until now it cost the same. Caught here by the verb the step
    # names — which is the half that works when the run is invoked from a list
    # view and no script-runner page is ever loaded. The other half, the live
    # URL, is checked in actions.py where the URL is real.
    allow_server_script = server_scripts.approved(params.confirm_script_exec)
    if not allow_server_script:
        script_steps: List[int] = []
        surface = ""
        for step in _numbered(steps):
            hit = server_scripts.surface_for_step(step)
            if not hit and _runs_source(step):
                # An eval never loads the page: it posts to it. A wait_for
                # condition is an expression, so it can post too.
                hit = server_scripts.surface_in_source(step["value"])
            if hit:
                script_steps.append(step["step"])
                surface = surface or hit
        if script_steps:
            return {
                "success": False,
                "error": server_scripts.rejection(surface, steps=script_steps),
                "script_exec_steps": script_steps,
            }

    state = find_window(auth_manager)
    if state is None:
        return {
            "success": False,
            "window_open": False,
            "error": "No debug window is open. Call open_debug_window first.",
        }

    # Who the window IS on this instance is shared by every session on it, so a
    # switch reaches their tabs too. Ending an impersonation THIS session started
    # is cleaning up after itself and stays free.
    shared = _identity_change_refusal(auth_manager, state, steps, params.shared_window_ack)
    if shared:
        return shared
    inherited = _inherited_impersonation_refusal(
        auth_manager, state, steps, params.confirm_impersonate
    )
    if inherited:
        return inherited
    identity_change = any(
        step["action"] in (IMPERSONATE_ACTION, END_IMPERSONATION_ACTION) for step in steps
    )
    idle_taken = (
        tab_owner.idle_others(state.owners_path, state.instance_host) if identity_change else []
    )
    tab_owner.touch(state.owners_path, state.instance_host)

    cursor_path = window_cursor_path(auth_manager)
    marks = resolve_marks(cursor_path, since_last=params.since_last)
    artifacts_dir = window_artifacts_dir(auth_manager)
    shot_path = (
        os.path.join(artifacts_dir, f"shot-{int(time.time() * 1000)}.png")
        if params.screenshot != "none"
        else ""
    )
    shot_mode = params.screenshot
    journal_shots = journal_path and params.journal_screenshot != "none"
    if journal_path and (params.screenshot != "none" or journal_shots):
        # Beside the journal: the artifacts dir is pruned, a test record is not.
        shot_path = run_journal.shot_path(journal_path)
        if shot_mode == "none" and params.journal_screenshot == "always":
            shot_mode = "viewport"

    try:
        raw = act(
            state,
            profile=profile_label(config),
            account=_window_account(config, auth_manager, state),
            actions=steps,
            marks=marks,
            settle_ms=params.settle_ms,
            screenshot=shot_mode,
            selector=params.selector,
            screenshot_path=shot_path,
            snapshot=(params.snapshot or "").strip() or None,
            # Only a reply that shows the whole screen may become the baseline the
            # next diff is cut against: otherwise a later full read would report
            # "fields_unchanged" for fields the caller never saw.
            screen_baseline=params.screen == "full",
            session={
                # Everything the impersonation steps need, resolved here where
                # the config and the auth manager are — actions.py stays a page
                # driver that knows nothing about profiles.
                "marker_path": window_impersonation_path(auth_manager),
                "started_at": state.started_at,
                "instance_host": state.instance_host,
                "login_user": configured_username(config),
                "allow_discard": params.discard_unsaved_input,
                # Where to make the switch from when the tab is off the instance
                # and a relative POST would go to somebody else's site. The
                # instance root, because it is the one URL every instance has —
                # a deeper page would be a guess about this customer's menu.
                "carrier_url": str(config.instance_url or "").rstrip("/") + "/",
            },
            allow_server_script=allow_server_script,
            journal=bool(journal_path),
            shot_on_fail=bool(journal_shots) and params.journal_screenshot == "on_fail",
        )
    except ServerScriptBlocked as exc:
        # The window was already sitting on a script runner, so nothing ran —
        # not even the fill that would have typed the script in.
        return {
            "success": False,
            "window_open": True,
            "error": str(exc),
            "script_exec_surface": exc.surface,
        }
    except (NoPageFound, PlaywrightUnavailable) as exc:
        return {"success": False, "window_open": True, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - narrowed immediately below
        if window_is_gone(exc):
            # Steps may have run before the window went away, so the default
            # "nothing was read or changed" would be a claim nobody checked.
            # Overridden rather than softened everywhere: on the read paths
            # nothing DID happen, and saying so is worth keeping.
            return _window_gone_result(
                auth_manager,
                exc,
                steps_outcome="unknown",
                error=(
                    "The debug window was closed while these steps were running, so how "
                    "many of them ran is unknown — check the record before re-running "
                    "them. Its stale state has been cleared; call open_debug_window to "
                    "get a window again."
                ),
            )
        if not isinstance(exc, (RuntimeError, TimeoutError, ValueError, OSError)):
            raise
        logger.warning("Driving the debug window failed: %s", exc)
        failed: Dict[str, Any] = {"success": False, "window_open": True, "error": str(exc)}
        if isinstance(exc, TimeoutError):
            # Not "open another window": the next open checks this one and
            # restarts it in place if it really stopped answering.
            failed["next"] = (
                "Call open_debug_window (same window number). It checks whether this "
                "window still answers and restarts it in place if not."
            )
        return failed

    journal_shot = raw.get("screenshot")
    if params.screenshot == "none":
        # Taken for the journal only: the caller did not ask to look at it.
        raw.pop("screenshot", None)
        raw.pop("screenshot_note", None)
    report = compact(raw, artifacts_dir=artifacts_dir)
    # After the write, so this call's own artifact is the newest and can never
    # be the one removed. Housekeeping — never fatal, and silent unless it did
    # something (see browser/artifacts.py).
    report.update(prune_artifacts(artifacts_dir))
    write_mark(cursor_path, report.get("tab_id", ""), report.get("next_seq", 0))

    failed_step = raw.get("failed_step")
    result: Dict[str, Any] = {
        # A failed step is not a failed call: the report below is how the
        # caller finds out WHY the click missed.
        "success": failed_step is None,
        "window_open": True,
        **_window_identity(state, config, auth_manager),
        **_steps_block(raw.get("steps", [])),
        # Focused field, open list/menu, dialogs, alerts — as text. This is what
        # a screenshot was being taken for after nearly every step.
        "page_state": raw.get("page_state") or {},
        # Form fields / list / buttons / messages as the platform holds them.
        "screen": _shape_screen(
            raw.get("screen") or {},
            # A miss is explained by what is on screen: never less than brief.
            "brief" if failed_step is not None and params.screen == "none" else params.screen,
        ),
        **report,
    }
    if result["screen"] is None:
        result.pop("screen")
    if failed_step is not None:
        result["failed_step"] = failed_step
        result["skipped_steps"] = raw.get("skipped", 0)
    if journal_path:
        result["journal"] = _write_journal(
            journal_path, params, config, auth_manager, state, raw, steps, report, journal_shot
        )
    for step in result["steps"]:
        if isinstance(step, dict):
            step.pop("target", None)
    if raw.get("tab_claimed_by_other"):
        # Driving somebody else's tab is worse than reading it, so the same note
        # is not optional here either.
        result["tab_note"] = (
            "These steps ran in a tab another MCP session is working in. Call "
            "open_debug_window with a url to get a tab of your own before driving this "
            "window again."
        )
    if raw.get("dialogs"):
        # Accepted, not dismissed — see browser/actions.py. Always reported,
        # because "a confirm box appeared and was answered" changes what the
        # click actually did.
        result["dialogs"] = raw["dialogs"]

    # A session step changed WHO the window is, and one window is shared by
    # every MCP session and by the person watching it. Never let that be a
    # silent side effect of a batch.
    if identity_change:
        result["window_user"] = (raw.get("effective_user") or {}).get("user")
        # Short on purpose: window_user above already names the user, so this
        # only has to carry what the name alone does not say.
        result["session_note"] = (
            "Whole window, every MCP session, until end_impersonation. API calls unaffected."
        )
        if idle_taken:
            result["idle_sessions_overridden"] = _idle_note(idle_taken)
    return result


__all__ = [
    "ActInDebugWindowParams",
    "DebugAction",
    "InspectDebugWindowParams",
    "MAX_STYLE_SELECTORS",
    "OpenDebugWindowParams",
    "SCREENSHOT_MODES",
    "act_in_debug_window",
    "inspect_debug_window",
    "open_debug_window",
]
