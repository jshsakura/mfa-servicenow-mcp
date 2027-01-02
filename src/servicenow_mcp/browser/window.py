"""Lifecycle of the debug window (a detached Chromium + CDP port).

The window is launched as a plain OS process rather than a Playwright-managed
browser so it outlives the tool call that opened it. State (pid + port +
profile) lives in a small JSON file keyed by the ACCOUNT the window signs in as
plus the window number this process leased (:func:`_window_key`,
window_slot.py) — one window per terminal, with every instance it can reach
living in it as a tab. Cookie isolation between those instances is the
browser's job and it does it per domain, so a second Chromium bought nothing
and cost ~200MB.

Anything that describes one SESSION rather than one window — the auto-login
budget, the impersonation marker — keeps a host axis (:func:`_session_key`).

The window signs in on its own (see session.py); nothing about the API's
session is copied into it.
"""

import atexit
import glob
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from ..auth._browser_dom import _singleton_holder_pid, browser_channel
from ..auth._process import _is_pid_alive
from ..utils.state_dir import state_dir
from . import window_slot
from ._launch_lock import launch_claim
from ._offload import playwright_session, require_playwright, run_off_loop
from .launch_budget import check_launch_allowed, record_launch
from .tab_owner import live_others_anywhere, read_pin
from .window_slot import claim as _claim_slot
from .window_slot import held_number, window_suffix

logger = logging.getLogger(__name__)

# The debug window is ALWAYS visible, whatever SERVICENOW_BROWSER_HEADLESS says.
# That setting governs the *login* browser — a background mechanism nobody needs
# to watch. This window exists for the opposite reason: "let's look at it
# together". A headless shared screen is a contradiction, so the setting is
# deliberately not consulted here. Pinned by tests/test_debug_window.py.
DEBUG_WINDOW_ALWAYS_HEADED = True

# Chromium needs a moment to bind the debugging port. Polling beats a fixed
# sleep: a warm profile answers in ~300ms, a cold one can take several seconds.
_PORT_READY_TIMEOUT_S = 30.0
_PORT_POLL_INTERVAL_S = 0.25
_ORPHAN_EXIT_GRACE_S = 8.0
_PORT_PROBE_TIMEOUT_S = 1.0

# Graceful shutdown before escalating to a forced kill.
_STOP_GRACE_S = 5.0
_STOP_POLL_INTERVAL_S = 0.2

DEFAULT_VIEWPORT = (1440, 900)


@dataclass(frozen=True)
class WindowState:
    """Where the shared window is and how to reach it. Immutable by contract."""

    pid: int
    port: int
    profile_dir: str
    instance_url: str
    started_at: float
    executable_path: str = ""
    # When a tool last attached. Defaults to ``started_at`` on read, so a state
    # file written before this field existed reads as "untouched since launch"
    # rather than as "idle since 1970" — the difference decides whether the
    # reaper may close it.
    last_used_at: float = 0.0
    # The instance THIS call is about, set from the caller's config on every
    # read (see :func:`read_window_state`) and deliberately NOT persisted.
    #
    # One window now serves every instance one account can reach — instances get
    # tabs, not windows (see :func:`_window_key`). So "which host" stopped being
    # a property of the window the moment that landed: ``instance_url`` records
    # whichever instance the window happened to be launched for, and reading the
    # call's host out of it would answer a dev question with a test tab. That is
    # the shape this repo keeps finding — a stale copy of a fact used where the
    # live one was meant.
    caller_url: str = ""
    # This MCP session's tab on the caller's instance, and where that pin is
    # recorded. Stamped on every read alongside ``caller_url`` and, like it,
    # deliberately NOT persisted: both describe the CALL, not the window.
    #
    # Threading them through would have meant four more signatures (the same
    # four ``caller_url`` avoided), and every one of them ends at a function
    # that already receives this state. ``owner_tab_id`` is "" when this session
    # has no tab yet on this instance — which is a question, not an answer: see
    # capture.py for what each caller does about it.
    owner_tab_id: str = ""
    owners_path: str = ""

    @property
    def cdp_endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def instance_host(self) -> str:
        """The host of the instance this CALL is about — never the launch host.

        Every consumer (tab choice, arming, impersonation, the identity echo)
        means "the instance I was asked about", so that is what this answers.
        Falls back to the launch URL only for a state nobody attributed to a
        caller, which in practice means the reaper describing someone else's
        window.
        """
        return (urlparse(self.caller_url or self.instance_url).hostname or "").lower()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pid": self.pid,
            "port": self.port,
            "profile_dir": self.profile_dir,
            "instance_url": self.instance_url,
            "started_at": self.started_at,
            "executable_path": self.executable_path,
            "last_used_at": self.last_used_at,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Optional["WindowState"]:
        try:
            started_at = float(raw.get("started_at", 0.0))
            # Absent, not falsy: a state file written before this field existed
            # falls back to the launch time, while one that genuinely recorded
            # 0.0 round-trips unchanged.
            raw_last = raw.get("last_used_at")
            return cls(
                pid=int(raw["pid"]),
                port=int(raw["port"]),
                profile_dir=str(raw["profile_dir"]),
                instance_url=str(raw.get("instance_url", "")),
                started_at=started_at,
                executable_path=str(raw.get("executable_path", "")),
                last_used_at=(float(raw_last) if raw_last is not None else started_at),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.debug("Ignoring malformed debug-window state: %s", exc)
            return None


def replace_state(state: WindowState, **changes: Any) -> WindowState:
    """Immutable update helper — never mutate a WindowState in place."""
    return replace(state, **changes)


# ---------------------------------------------------------------------------
# Paths — mirror the auth layer's instance+user scoping, plus session mode
# ---------------------------------------------------------------------------


def _cache_root(auth_manager: Any) -> str:
    """Reuse the auth layer's cache root so debug state sits beside session state.

    Read-only use of a frozen class's helper: we call it, we never change it.
    Falls back to the documented default if the helper ever moves.
    """
    getter = getattr(auth_manager, "_get_cache_dir", None)
    if callable(getter):
        try:
            return str(getter())
        except Exception as exc:  # noqa: BLE001 - never fail on a path lookup
            logger.debug("Falling back to default cache dir: %s", exc)
    return str(state_dir())


def _instance_suffix(auth_manager: Any) -> str:
    """Instance+user key. The same helper the session/profile files use."""
    getter = getattr(auth_manager, "_get_instance_user_suffix", None)
    if callable(getter):
        try:
            return str(getter())
        except Exception as exc:  # noqa: BLE001
            logger.debug("Falling back to host-only debug-window key: %s", exc)
    host = urlparse(getattr(auth_manager, "instance_url", "") or "").hostname or "default"
    return host.replace(".", "_")


def _window_account(auth_manager: Any) -> str:
    """The account this window will sign itself in as, or "".

    Same source and same order as ``login.saved_credentials`` — the window's
    identity is whoever it logs in as, so the key must be read from where the
    login reads it. Two config shapes are accepted because the auth layer holds
    an ``AuthConfig`` while the tool layer holds a ``ServerConfig`` wrapping one.
    """
    config = getattr(auth_manager, "config", None)
    if config is None:
        return ""
    root = getattr(config, "auth", None) or config
    for holder in ("browser", "basic"):
        section = getattr(root, holder, None)
        username = getattr(section, "username", None)
        if username:
            return str(username)
    return ""


def _caller_url(auth_manager: Any) -> str:
    """The instance URL this call is pointed at, for ``WindowState.caller_url``."""
    return str(getattr(auth_manager, "instance_url", "") or "")


def _window_host(auth_manager: Any) -> str:
    """The instance host, sanitized for a filename. "" when unconfigured."""
    try:
        raw_url = str(getattr(auth_manager, "instance_url", "") or "")
        host = (urlparse(raw_url).hostname or "").lower()
    except (TypeError, ValueError) as exc:
        logger.debug("Could not read the instance host: %s", exc)
        return ""
    return host.replace(".", "_")


def _window_key(auth_manager: Any) -> str:
    """Identity of one window: the account's key plus the window number this
    process leased (window_slot.py). Window 1 is the bare account key."""
    base = _base_window_key(auth_manager)
    return base + window_suffix(held_number(base))


def _shareable(root: str, key: str) -> bool:
    """Can another terminal work in window ``key`` too? Only an open window whose
    session is nobody's impersonation: that is the one thing a shared window
    cannot give two terminals at once. Anything unread answers no, which costs a
    window of its own — the old behaviour — never a wrong identity."""
    prefix = os.path.join(root, f"debug_window_{key}")
    try:
        with open(f"{prefix}.json", "r", encoding="utf-8") as handle:
            state = WindowState.from_dict(json.load(handle))
    except (OSError, ValueError):
        return False
    if state is None or not _is_pid_alive(state.pid):
        return False
    for path in glob.glob(f"{prefix}.*.impersonation.json") + [f"{prefix}.impersonation.json"]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                marker = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        try:
            same_window = abs(float(marker.get("started_at", -1.0)) - state.started_at) < 0.001
        except (TypeError, ValueError, AttributeError):
            return False
        if same_window and marker.get("as"):
            return False
    return True


def claim_window_slot(auth_manager: Any) -> int:
    """Lease this process's window and return its number.

    Called on entry to every debug-window tool, before any path is computed, so
    every path for the rest of the call names the same window. A window another
    terminal already has open is shared unless it is impersonating (see
    window_slot.claim). Never raises.
    """
    try:
        root = _cache_root(auth_manager)
        return _claim_slot(
            root, _base_window_key(auth_manager), shareable=lambda key: _shareable(root, key)
        )
    except Exception as exc:  # noqa: BLE001 - a lease must never block the window
        logger.debug("Could not lease a debug window: %s", exc)
        return 1


def _cdp_tabs(
    port: int, timeout_s: float = _PORT_PROBE_TIMEOUT_S
) -> Optional[List[Dict[str, str]]]:
    """Title and URL of each real tab, or None when the window could not be asked."""
    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback URL
            f"http://127.0.0.1:{port}/json/list", timeout=timeout_s
        ) as response:
            if not 200 <= response.status < 300:
                return None
            targets = json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(targets, list):
        return None
    tabs = []
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        url = str(target.get("url") or "")
        if url.startswith("devtools://"):
            continue
        parsed = urlparse(url)
        tabs.append(
            {
                "title": str(target.get("title") or "")[:80],
                "url": f"{parsed.hostname or ''}{parsed.path}" if parsed.hostname else url[:80],
            }
        )
    return tabs


def unclaimed_open_windows(auth_manager: Any) -> List[Dict[str, Any]]:
    """Open windows of this account that no running terminal holds.

    After a restart these are the previous terminals' windows. Which one holds
    the work in progress is only visible from their tabs, so each comes with its
    tabs and how long it has been idle — for the caller to pick by, not to guess.
    """
    root = _cache_root(auth_manager)
    base = _base_window_key(auth_manager)
    found = []
    for number in window_slot.free_numbers(root, base):
        state = read_window_state(KeyedWindow(root, base + window_suffix(number)))
        if state is None or not _is_pid_alive(state.pid) or not _cdp_responds(state.port):
            continue
        tabs = _cdp_tabs(state.port)
        if not tabs:
            continue  # nothing open to continue in; not a choice worth offering
        idle = (
            max(0.0, time.time() - float(state.last_used_at or 0)) if state.last_used_at else None
        )
        found.append(
            {
                "window": number,
                "tabs": tabs[:5],
                "idle_min": round(idle / 60) if idle is not None else None,
            }
        )
    return found


def _live_window_tabs(root: str, key: str) -> Optional[List[Dict[str, str]]]:
    """Tabs of the window under ``key`` if its browser is running; None if not."""
    state = read_window_state(KeyedWindow(root, key))
    if state is None or not _is_pid_alive(state.pid) or not _cdp_responds(state.port):
        return None
    return _cdp_tabs(state.port) or []


def choose_window_slot(auth_manager: Any, number: Optional[int]) -> Optional[Dict[str, Any]]:
    """Settle which window this terminal drives before anything else runs.

    ``number`` given: lease exactly that window, or say why not. Not given and
    nothing leased yet (a fresh process, e.g. after an MCP restart): one open
    window nobody holds is taken — it is where the work was — and two or more
    are listed for the caller to pick, since taking the lowest number is how a
    restarted session ended up in an older window on another update set.
    Returns a reply to hand back instead of running the tool, or None to go on.
    Never raises.
    """
    # Per call: a call that names no window must not inherit the last one named.
    window_slot.set_call_window(None)
    try:
        root = _cache_root(auth_manager)
        base = _base_window_key(auth_manager)
        if number is not None:
            result = window_slot.claim_number(root, base, int(number))
            if result == "ok":
                window_slot.set_call_window(int(number))
                return None
            reasons = {
                "held": f"Window {number} belongs to another running terminal.",
                "invalid": f"There is no window {number}; window numbers start at 1.",
                "unavailable": f"Window {number} could not be leased just now.",
            }
            return {
                "success": False,
                "error": "WINDOW_NOT_AVAILABLE",
                "message": reasons.get(result, result),
                "windows": unclaimed_open_windows(auth_manager),
            }
        leased = window_slot.leased_numbers(base)
        if len(leased) > 1:
            # Several runners, several windows: which one this call means is the
            # caller's to say. Guessing would act as another runner's user.
            return {
                "success": False,
                "error": "WINDOW_REQUIRED",
                "message": (
                    f"This session drives windows {', '.join(map(str, leased))}. Pass "
                    "window=<n> — the runner's own — on every call."
                ),
                "windows": leased,
            }
        if window_slot.has_claimed(base):
            return None
        open_windows = unclaimed_open_windows(auth_manager)
        if len(open_windows) == 1:
            window_slot.claim_number(root, base, open_windows[0]["window"])
            return None
        if len(open_windows) > 1:
            return {
                "success": False,
                "error": "CHOOSE_WINDOW",
                "message": (
                    f"{len(open_windows)} debug windows are open and none is this terminal's "
                    "yet (new MCP process). Pick the one holding the work by its tabs and call "
                    "again with window=<n>. Ask the user if the tabs do not settle it."
                ),
                "windows": open_windows,
            }
        return None
    except Exception as exc:  # noqa: BLE001 - choosing must never block the window
        logger.debug("Could not settle the debug window choice: %s", exc)
        return None


def free_window_number(auth_manager: Any) -> Optional[int]:
    """A window number no running terminal holds, other than the one in use — where
    a terminal goes to impersonate without re-pointing a shared window."""
    try:
        base = _base_window_key(auth_manager)
        current = held_number(base)
        free = [
            n for n in window_slot.free_numbers(_cache_root(auth_manager), base) if n != current
        ]
    except Exception:  # noqa: BLE001 - a hint only
        return None
    return free[0] if free else None


def window_shared_fallback(auth_manager: Any) -> bool:
    """True when every window was held and this process shares window 1."""
    from .window_slot import is_shared

    return is_shared(_base_window_key(auth_manager))


def _base_window_key(auth_manager: Any) -> str:
    """The ACCOUNT a window signs in as — the part of the key that is not the
    window number. Instances get tabs.

    Deliberately NOT ``_get_instance_user_suffix``. That helper keys SESSION and
    PROFILE files, and for those the profile label is rightly the identity unit
    (issue #64) — but it also means the key format flips shape depending on
    whether a label is declared: ``{profile}_{host}`` with one, ``{host}_{user}``
    without. Two configs pointed at the same instance as the same person then
    produce two different keys, so neither finds the other's window and a second
    one opens. That is a duplicate, not a second session.

    It is not keyed on the host either, and that is the v1.24.7 change. The host
    axis was there to keep sessions apart — but **cookie isolation is a property
    of the domain, and the browser gives it for free inside one profile**: one
    profile holds a dev jar and a test jar simultaneously and they cannot
    collide, because the server that set a cookie is the only server it is ever
    sent to. So keying on the host bought nothing and cost a whole Chromium
    (~200MB, its own profile dir, its own CDP port) per instance, for windows
    that were never in each other's way. Dev and test are two TABS.

    Impersonation is the one thing that genuinely needs a second window, and it
    is an ACCOUNT axis rather than a host one: it re-points a session at another
    user, so holding two identities at once needs two cookie jars ⇒ two profiles
    ⇒ two windows. Keying on the account is exactly what gives that, and keying
    on the host never did.

    What still carries a host axis is the per-SESSION sidecars — the auto-login
    budget and the impersonation marker (see the path helpers below). Those
    describe one cookie jar, and one window now holds several.

    Falls back to the host, then to the suffix helper, when there is no account
    to key on — an OAuth or API-key profile has no name to merge on, and merging
    two windows nobody can identify is not a saving worth guessing for.
    """
    account = _window_account(auth_manager)
    if account:
        # `@` before `.` so alice@corp.com and alice.corp.com stay distinct —
        # the same ordering the auth layer's suffix uses, for the same reason.
        return account.replace("@", "_at_").replace(".", "_")
    host = _window_host(auth_manager)
    return host or _instance_suffix(auth_manager)


def _session_key(auth_manager: Any) -> str:
    """Window key plus host — one ServiceNow SESSION, i.e. one cookie jar.

    The window is shared across instances now; a session is not. Anything that
    describes what the server thinks of this window on ONE host is keyed with
    this rather than with the window key, or a dev fact would be reported as a
    test one.
    """
    host = _window_host(auth_manager)
    key = _window_key(auth_manager)
    return f"{key}.{host}" if host else key


def window_state_path(auth_manager: Any) -> str:
    return os.path.join(_cache_root(auth_manager), f"debug_window_{_window_key(auth_manager)}.json")


def window_claim_path(auth_manager: Any) -> str:
    return os.path.join(
        _cache_root(auth_manager), f"debug_window_{_window_key(auth_manager)}.claim"
    )


def window_history_path(auth_manager: Any) -> str:
    """Launch timestamps, for the rate cap in launch_budget.py."""
    return os.path.join(
        _cache_root(auth_manager), f"debug_window_{_window_key(auth_manager)}.launches.json"
    )


def window_cursor_path(auth_manager: Any) -> str:
    """High-water mark of already-reported events (see cursor.py)."""
    return os.path.join(
        _cache_root(auth_manager), f"debug_window_{_window_key(auth_manager)}.cursor.json"
    )


def window_owners_path(auth_manager: Any) -> str:
    """Which tab each MCP session is working in (see tab_owner.py).

    Keyed by WINDOW, not by session: one window's tabs are one set, and each
    entry names its own instance host inside the file. A per-host file would
    split one session's pins across several files for no gain — unlike the login
    budget and the impersonation marker, a pin makes no claim about a server
    session, so there is nothing here that a dev fact could assert about test.
    """
    return os.path.join(
        _cache_root(auth_manager), f"debug_window_{_window_key(auth_manager)}.owners.json"
    )


def window_login_path(auth_manager: Any) -> str:
    """Records that this window already spent its one auto-login attempt.

    Keyed by window AND host (``_session_key``): the budget exists because a
    REFUSED credential must not be replayed at the same server (see login.py),
    and a dev login is not a test login. Merging the two would let one instance's
    rejection spend the other instance's only attempt — and, worse, let a
    successful dev login stand in for a test one that never happened.
    """
    return os.path.join(
        _cache_root(auth_manager), f"debug_window_{_session_key(auth_manager)}.login.json"
    )


def window_impersonation_path(auth_manager: Any) -> str:
    """Who this window is impersonating, and who it was before.

    On disk rather than in memory because one window is shared by every MCP
    session pointed at this instance: the session that ends an impersonation is
    routinely not the one that started it. Keyed to the window's ``started_at``
    inside the file (see impersonate.py), so a closed window leaves nothing that
    could describe the next one.

    Keyed by window AND host (``_session_key``), because impersonation is
    server-side SESSION state and the window now holds one session per host.
    Sharing this file across them would announce a dev impersonation on a test
    tab — a claim about a session nobody re-pointed.
    """
    return os.path.join(
        _cache_root(auth_manager),
        f"debug_window_{_session_key(auth_manager)}.impersonation.json",
    )


def window_artifacts_dir(auth_manager: Any) -> str:
    """Where full event dumps and screenshots land — on disk, never in context."""
    return os.path.join(_cache_root(auth_manager), f"debug_artifacts_{_window_key(auth_manager)}")


def window_profile_dir(auth_manager: Any) -> str:
    """Profile dir for the debug window — deliberately NOT the login profile.

    Chromium allows one process per profile directory (SingletonLock). If the
    shared window used the login profile it would hold that lock for as long as
    it stayed open, and every later login or probe would wait 8s and then fail.
    See auth/_browser_dom.py::_wait_for_profile_singleton.
    """
    return os.path.join(_cache_root(auth_manager), f"debug_profile_{_window_key(auth_manager)}")


def _legacy_profile_dir(auth_manager: Any) -> str:
    """The pre-v1.24.7 profile for THIS instance (``{host}_{account}``), or "".

    Only the one for the instance being opened. There may be several — one per
    instance the account uses — and picking among them would be a guess; picking
    the one this call is about is not.
    """
    host = _window_host(auth_manager)
    account = _window_account(auth_manager)
    if not host or not account:
        return ""
    legacy_key = f"{host}_{account.replace('@', '_at_').replace('.', '_')}"
    # Only window 1 inherits a pre-merge jar: it is the window that existed then.
    # Handing it to window 2 would sign two terminals into one session.
    if legacy_key == _window_key(auth_manager) or window_suffix(
        held_number(_base_window_key(auth_manager))
    ):
        return ""
    return os.path.join(_cache_root(auth_manager), f"debug_profile_{legacy_key}")


def adopt_legacy_profile(auth_manager: Any) -> str:
    """Carry a pre-merge cookie jar into the merged window. "" when nothing moved.

    The profile directory is keyed by the window key, so v1.24.7 renaming that
    key silently renamed the SESSION with it: the merged window came up on a
    brand-new profile, an empty cookie jar, and a login page — while the jar it
    had been using sat right beside it under the old name. That cost was never
    in the change; it arrived with it. Measured on the maintainer's machine the
    day it shipped, which is the only reason this exists.

    Moved rather than copied: two directories holding the same session is a
    second window waiting to happen, and Chromium profiles are hundreds of MB.

    Three conditions, all of them provable:

    - the merged profile must be **absent or empty**. A directory with anything
      in it is a session somebody may already be signed into, and overwriting it
      is exactly the failure this is repairing.
    - nothing may hold either directory's ``SingletonLock``. Renaming a profile
      out from under a running Chromium is how one of the two dies mid-write.
    - the legacy directory must exist. Nothing to adopt is the normal case, and
      it is silent.
    """
    legacy = _legacy_profile_dir(auth_manager)
    if not legacy or not os.path.isdir(legacy):
        return ""
    target = window_profile_dir(auth_manager)
    try:
        if os.path.exists(target) and os.listdir(target):
            return ""
    except OSError as exc:
        logger.debug("Could not read the merged profile dir, leaving it alone: %s", exc)
        return ""
    for held in (legacy, target):
        if _singleton_holder_pid(held) is not None:
            logger.info("Not adopting %s: a browser is holding a profile", legacy)
            return ""
    try:
        if os.path.exists(target):
            os.rmdir(target)  # empty, checked above
        os.rename(legacy, target)
    except OSError as exc:
        # A window with a fresh profile is a login, not a failure. Never fatal.
        logger.info("Could not adopt the pre-merge debug profile %s: %s", legacy, exc)
        return ""
    logger.info("Adopted the pre-merge debug profile %s into %s", legacy, target)
    return legacy


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


def read_window_state(auth_manager: Any) -> Optional[WindowState]:
    path = window_state_path(auth_manager)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = WindowState.from_dict(json.load(handle))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Unreadable debug-window state at %s: %s", path, exc)
        return None
    if state is None:
        return None
    # Stamped here, at the one place every caller goes through, rather than
    # threaded through four signatures: the window is shared across instances,
    # so the host every consumer wants is the CALLER's, and the file only knows
    # which instance the window was launched for.
    stamped = replace_state(state, caller_url=_caller_url(auth_manager))
    owners_path = window_owners_path(auth_manager)
    return replace_state(
        stamped,
        owners_path=owners_path,
        owner_tab_id=read_pin(owners_path, stamped.instance_host),
    )


def write_window_state(auth_manager: Any, state: WindowState) -> None:
    path = window_state_path(auth_manager)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state.to_dict(), handle)
    os.replace(tmp_path, path)


def touch_window(auth_manager: Any, state: WindowState) -> WindowState:
    """Record that a tool just attached, and return the updated state.

    This is the model's half of "is anyone using this window?" — the human's
    half is recorded in the page by the probe. Best-effort: failing to write a
    timestamp must never fail the operation that was being performed. The cost
    of a lost stamp is bounded and one-directional — the window looks idler than
    it is, and the reaper's other conditions still have to agree before anything
    closes.
    """
    stamped = replace_state(state, last_used_at=time.time())
    try:
        write_window_state(auth_manager, stamped)
    except OSError as exc:  # pragma: no cover - best effort
        logger.debug("Could not stamp the debug-window last-used time: %s", exc)
        return state
    return stamped


# Playwright's way of saying the window went away underneath us. Matched on the
# message rather than the class because `playwright` is an optional dependency
# here — importing its error types to catch them would make the handler need the
# very thing whose absence is already handled elsewhere. The auth layer matches
# the same family the same way (auth_manager, the login poll).
_GONE_MARKERS = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "connection closed",
)


def window_is_gone(exc: BaseException) -> bool:
    """Did this call fail because the window was closed while it was running?

    The window is on somebody's screen and closing it is an ordinary thing to
    do. ``ensure_window`` checks liveness before it hands the state back, so the
    race it cannot cover is the one just after: alive when we looked, gone by the
    time we asked its context for a tab. Observed in a real session as a raw
    ``BrowserContext.new_page: Target page, context or browser has been closed``
    reaching the caller — a Playwright internal naming a method, where the useful
    answer was "the window was closed, open another one".

    Deliberately narrow. A page that merely navigated mid-call, a timeout, a
    detached element — none of those mean the WINDOW is gone, and treating them
    as such would drop live window state and put a second Chromium on the screen.
    """
    text = str(exc).lower()
    return any(marker in text for marker in _GONE_MARKERS)


def clear_window_state(auth_manager: Any) -> None:
    try:
        os.remove(window_state_path(auth_manager))
    except FileNotFoundError:
        pass
    except OSError as exc:  # pragma: no cover - best effort
        logger.debug("Could not clear debug-window state: %s", exc)


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------


def _cdp_responds(port: int, timeout_s: float = _PORT_PROBE_TIMEOUT_S) -> bool:
    """True when the CDP HTTP endpoint answers — the real readiness signal.

    A live pid is not enough: Chromium runs for a while before it binds the
    debugging port, and attaching too early fails with a bare connection error.
    Requiring both also defends against pid reuse — an unrelated process that
    inherits the recorded pid will not be serving DevTools on that exact port.
    """
    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback URL
            f"http://127.0.0.1:{port}/json/version", timeout=timeout_s
        ) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _cdp_page_count(port: int, timeout_s: float = _PORT_PROBE_TIMEOUT_S) -> Optional[int]:
    """How many real tabs the window has, or None when it could not be asked.

    ``None`` and ``0`` are deliberately different answers. An unreadable target
    list means the question did not get through; an empty one means the browser
    answered and has nothing open. Collapsing them would put "we could not find
    out" and "there is nothing" in the same bucket, which is the mistake this
    whole check exists to correct.

    ``devtools://`` targets are not tabs, matching ``capture._instance_page`` —
    the inspector counting as a page is how a window with only its own DevTools
    open would look occupied.
    """
    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback URL
            f"http://127.0.0.1:{port}/json/list", timeout=timeout_s
        ) as response:
            if not 200 <= response.status < 300:
                return None
            targets = json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(targets, list):
        return None
    return sum(
        1
        for target in targets
        if isinstance(target, dict)
        and target.get("type") == "page"
        and not str(target.get("url") or "").startswith("devtools://")
    )


@dataclass(frozen=True)
class Liveness:
    """What was actually checked about a window, rather than a verdict alone.

    ``pid alive AND port answers`` used to be reported as "this window can be
    reused". It cannot: on macOS, closing the last browser window does not quit
    Chromium. The process stays up, the CDP port keeps answering, and the caller
    is handed a window with nowhere to look — so *closing* the window is what
    creates the broken state, which is why "close it and reopen" does not
    recover. Two signals were read and a third thing was claimed.

    Each field is one signal, and ``pages`` distinguishes "no tabs" from "could
    not ask". A window that cannot answer is not reusable: launching a spare
    window is recoverable, attaching to a dead one is not.
    """

    process: bool  # the recorded pid is alive
    port: bool  # CDP /json/version answered
    pages: Optional[int]  # real tabs; None when the list could not be read

    @property
    def reusable(self) -> bool:
        """True only when every signal came back and covered the question."""
        return self.process and self.port and bool(self.pages)

    @property
    def reason(self) -> str:
        """Why the window is not reusable, in the caller's words."""
        if not self.process:
            return "the recorded process is gone"
        if not self.port:
            return "the debugging port does not answer"
        if self.pages is None:
            return "the window did not report its tabs"
        if self.pages == 0:
            return "the window has no tabs left (it was closed)"
        return f"reusable ({self.pages} tab(s))"


def window_liveness(state: Optional[WindowState]) -> Liveness:
    """Read each liveness signal in cheapest-first order, stopping at the first no."""
    if state is None:
        return Liveness(process=False, port=False, pages=None)
    if not _is_pid_alive(state.pid):
        return Liveness(process=False, port=False, pages=None)
    if not _cdp_responds(state.port):
        return Liveness(process=True, port=False, pages=None)
    return Liveness(process=True, port=True, pages=_cdp_page_count(state.port))


def is_window_alive(state: Optional[WindowState]) -> bool:
    """Can this window be attached to and used? See :class:`Liveness`."""
    return window_liveness(state).reusable


# ---------------------------------------------------------------------------
# Launch / stop
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """Ask the OS for an unused loopback port.

    There is a small window between closing this socket and Chromium binding
    it. Losing that race surfaces as a failed readiness poll with a clear
    message rather than a silent half-start, which is good enough here.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


_CHANNEL_EXECUTABLES: Dict[str, Dict[str, list[str]]] = {
    "msedge": {
        "darwin": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
        "win32": [
            r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
            r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
            r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
        ],
        "linux": ["/opt/microsoft/msedge/msedge", "/usr/bin/microsoft-edge"],
    },
    "chrome": {
        "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
        "win32": [
            r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
            r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ],
        "linux": ["/opt/google/chrome/chrome", "/usr/bin/google-chrome"],
    },
}


def _channel_executable(channel: str) -> str:
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    candidates = _CHANNEL_EXECUTABLES.get(channel, {}).get(platform, [])
    for candidate in candidates:
        path = os.path.expandvars(candidate)
        if os.path.isfile(path):
            return path
    raise RuntimeError(
        f"Browser for SERVICENOW_BROWSER_CHANNEL={channel!r} not found (looked in: "
        f"{', '.join(candidates) or 'no known locations'})."
    )


def _chromium_executable() -> str:
    """Path to the Chromium binary Playwright manages, without launching it."""
    channel = browser_channel()
    if channel:
        return _channel_executable(channel)
    require_playwright()

    def _resolve() -> str:
        # Through playwright_session, NEVER a bare sync_playwright(): on the
        # persistent worker thread a second sync driver refuses to start
        # ("inside the asyncio loop"), which broke every window launch that
        # happened after a warm connection existed. Found live.
        with playwright_session() as pw:
            return str(pw.chromium.executable_path)

    return run_off_loop(_resolve, timeout_s=60.0)


def _launch_args(*, port: int, profile_dir: str, viewport: Tuple[int, int], url: str) -> list[str]:
    width, height = viewport
    args = [
        # Chromium binds this to loopback only. Still: anything running as this
        # user on this machine can drive the window while it is open, so it is
        # closed as soon as the user closes the window.
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        # Chromium 111+ rejects CDP websockets carrying a non-null Origin.
        # Playwright sends none, but hosts that proxy through a local page do.
        "--remote-allow-origins=http://127.0.0.1",
        # Belt to mark_profile_clean's braces: even if a crash mark survives,
        # the "restore pages?" bubble must not sit on top of the page the user
        # and the model are looking at together.
        "--hide-crash-restore-bubble",
    ]
    if url:
        args.append(url)
    return args


# What Chromium restores FROM. Modern builds keep numbered files under
# Sessions/; older ones keep these four in Default/. Both are cleared, because a
# profile can carry either after an upgrade.
_LEGACY_SESSION_FILES = ("Current Session", "Current Tabs", "Last Session", "Last Tabs")


def clear_restore_state(profile_dir: str) -> bool:
    """Leave Chromium nothing to restore, so the window opens with ONE tab.

    Measured, twice, on the real profile: close the window with a signal and the
    next launch comes back with the previous tab restored AND the url we passed
    on the command line — two tabs on the same page, then three, growing by one
    per cycle as each restored session is itself saved.

    Marking the previous exit clean is not enough and the reason is visible in
    the profile: ``exit_type`` reads "Crashed" for as long as the browser is
    RUNNING (Chromium writes "Normal" only on a clean exit), so a pre-launch fix
    of that flag is undone a second later. What actually drives the restore is
    ``Default/Sessions/Session_*`` and ``Tabs_*``, so those are what goes.

    This is safe precisely because of what it does NOT touch: cookies live in
    ``Default/Cookies``, so the signed-in session — the thing that makes the
    second open silent — survives untouched. A tool surface should open on the
    page it was asked for and nothing else; a browsing session it is not.

    Returns True when something was actually cleared, for the tests.
    """
    cleared = False
    sessions_dir = os.path.join(profile_dir, "Default", "Sessions")
    try:
        for name in os.listdir(sessions_dir):
            if name.startswith(("Session_", "Tabs_")):
                try:
                    os.remove(os.path.join(sessions_dir, name))
                    cleared = True
                except OSError as exc:  # pragma: no cover - best effort
                    logger.debug("Could not remove session file %s: %s", name, exc)
    except FileNotFoundError:
        pass
    except OSError as exc:  # pragma: no cover - best effort
        logger.debug("Could not list %s: %s", sessions_dir, exc)

    for name in _LEGACY_SESSION_FILES:
        try:
            os.remove(os.path.join(profile_dir, "Default", name))
            cleared = True
        except FileNotFoundError:
            pass
        except OSError as exc:  # pragma: no cover - best effort
            logger.debug("Could not remove %s: %s", name, exc)

    if _mark_profile_clean(profile_dir):
        cleared = True
    if cleared:
        logger.info("Cleared the debug profile's restore state; the window opens with one tab.")
    return cleared


def _mark_profile_clean(profile_dir: str) -> bool:
    """Clear a stale crash mark, so no "restore pages?" bubble greets the user.

    Secondary to :func:`clear_restore_state` — with no session files left there
    is nothing to restore either way, but a profile that still reads as crashed
    can show the bubble over the page being debugged.
    """
    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
    try:
        with open(prefs_path, "r", encoding="utf-8") as handle:
            prefs = json.load(handle)
    except FileNotFoundError:
        return False  # A profile that has never run has nothing to restore.
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.debug("Could not read Chromium preferences at %s: %s", prefs_path, exc)
        return False

    profile_prefs = prefs.get("profile")
    if not isinstance(profile_prefs, dict):
        return False
    if profile_prefs.get("exit_type") == "Normal" and profile_prefs.get("exited_cleanly", True):
        return False

    profile_prefs["exit_type"] = "Normal"
    profile_prefs["exited_cleanly"] = True
    tmp_path = f"{prefs_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(prefs, handle)
        os.replace(tmp_path, prefs_path)
    except OSError as exc:  # pragma: no cover - best effort
        logger.debug("Could not clear the Chromium crash mark: %s", exc)
        return False
    return True


def _orphan_window_pid(profile_dir: str) -> Optional[int]:
    """A live Chromium holding our profile that we have no port for.

    Happens when the state file is lost (cache cleared, upgrade) while the
    window is still open. Relaunching into that profile would not create a
    second window — Chromium hands off to the running process and exits — so
    the readiness poll would fail with a confusing timeout. Detecting it lets
    us say what actually happened.
    """
    return _singleton_holder_pid(profile_dir)


def _debugging_port_of(pid: int) -> Optional[int]:
    """The CDP port a running Chromium was started with, from its command line.

    ``None`` means not found out: on Windows, or a process ``ps`` cannot describe.
    """
    if sys.platform == "win32":
        return None
    try:
        command = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not read the command line of pid %s: %s", pid, exc)
        return None
    found = re.search(r"--remote-debugging-port=(\d+)", command)
    return int(found.group(1)) if found else None


def _process_started_at(pid: int) -> Optional[float]:
    """When a process started, from ``ps``. ``None`` means not found out.

    The same answer every time, unlike "now": the auto-login attempt is keyed on
    ``started_at``, so a value that moved on each adoption would hand a refused
    credential another try every time.
    """
    try:
        started = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout.strip()
        return time.mktime(time.strptime(started, "%a %b %d %H:%M:%S %Y"))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("Could not read the start time of pid %s: %s", pid, exc)
        return None


def _window_markers(auth_manager: Any, kind: str) -> List[str]:
    """Every host's ``<kind>`` marker for this window, e.g. kind="impersonation".

    Matched on the file NAME: the cache root itself is a dot-directory, so
    anything cut from the full path would glob somewhere else entirely.
    """
    folder = _cache_root(auth_manager)
    name = f"debug_window_{_window_key(auth_manager)}"
    return glob.glob(os.path.join(glob.escape(folder), glob.escape(name) + f".*{kind}.json"))


def _markers_of_this_process(
    auth_manager: Any, kind: str, process_started_at: float
) -> Optional[List[Dict[str, Any]]]:
    """The markers written during this process's lifetime. ``None``: one was unreadable."""
    found: List[Dict[str, Any]] = []
    for path in _window_markers(auth_manager, kind):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                recorded = json.load(handle)
            if float(recorded.get("started_at", 0)) >= process_started_at:
                found.append(recorded)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logger.debug("Unreadable %s marker %s: %s", kind, path, exc)
            return None
    return found


def _impersonation_on_record(auth_manager: Any, process_started_at: float) -> bool:
    """Whether a marker from this process's lifetime names an impersonated user.

    Every host the window holds has its own marker, so all of them are read. Older
    markers belong to a closed window and describe nothing. Unreadable counts as yes.
    """
    markers = _markers_of_this_process(auth_manager, "impersonation", process_started_at)
    return markers is None or any(recorded.get("as") for recorded in markers)


def _original_started_at(auth_manager: Any, process_started_at: float) -> Optional[float]:
    """The ``started_at`` the launch recorded, as the window's markers still carry it.

    Launch stamps the moment the port answered, a few seconds after the process
    began, and the one-attempt auto-login claim is keyed on that exact value. An
    adopted window keeps it, or a refused password would get another try. With
    no marker there is no claim to keep and the process start is used. ``None``
    means a marker could not be read, so the claim is not known.
    """
    stamps: List[float] = []
    for kind in ("login", "impersonation"):
        markers = _markers_of_this_process(auth_manager, kind, process_started_at)
        if markers is None:
            return None
        stamps.extend(float(recorded["started_at"]) for recorded in markers)
    return min(stamps) if stamps else process_started_at


def _adopt_orphan_window(auth_manager: Any) -> Optional[WindowState]:
    """Pick a live window back up after its state file went away.

    The state is dropped whenever a call decides the window closed, and that
    decision can be wrong: the window stays up, holding the profile, and every open
    then refused with "lost track of its debugging port" although the port was
    readable all along. Six refusals in one week of logs, each ending with a person
    closing a window that was fine.

    Adopted only when the process holding OUR profile answers CDP on the port it
    was started with. Anything less leaves the refusal in place.

    A recorded impersonation also leaves it in place. The marker is keyed on the
    original ``started_at``, which adoption cannot recover, so an adopted window would
    report its own account while acting as someone else.
    """
    profile_dir = window_profile_dir(auth_manager)
    pid = _orphan_window_pid(profile_dir)
    if pid is None:
        return None
    port = _debugging_port_of(pid)
    if port is None or not _cdp_responds(port):
        return None
    process_started_at = _process_started_at(pid)
    if process_started_at is None or _impersonation_on_record(auth_manager, process_started_at):
        return None
    started_at = _original_started_at(auth_manager, process_started_at)
    if started_at is None:
        return None
    caller = _caller_url(auth_manager)
    state = WindowState(
        pid=pid,
        port=port,
        profile_dir=profile_dir,
        instance_url=caller,
        started_at=started_at,
        executable_path=_chromium_executable(),
        last_used_at=time.time(),
        caller_url=caller,
    )
    write_window_state(auth_manager, state)
    logger.info("Re-adopted the debug window pid %s on CDP port %s", pid, port)
    # Through the reader, which stamps what a call needs and the file does not hold:
    # this session's tab pin. Without it the adopting call would see no claims.
    return read_window_state(auth_manager) or state


def launch_window(
    auth_manager: Any,
    *,
    url: str = "",
    viewport: Tuple[int, int] = DEFAULT_VIEWPORT,
) -> WindowState:
    """Start a visible Chromium with a CDP port and return its state.

    Always headed — see DEBUG_WINDOW_ALWAYS_HEADED.
    """
    executable = _chromium_executable()
    profile_dir = window_profile_dir(auth_manager)
    # Before the directory is created: adoption only fires on an absent or empty
    # profile, and makedirs would make it exist.
    adopt_legacy_profile(auth_manager)
    os.makedirs(profile_dir, mode=0o700, exist_ok=True)
    # Before the launch, not after: a restored tab exists the moment the window
    # opens, and then something has to guess which of two identical tabs is the
    # one that was asked for.
    clear_restore_state(profile_dir)

    # A window on its way out still holds the profile for a few seconds, and a
    # refusal then is wrong by the time anyone reads it.
    orphan = _orphan_window_pid(profile_dir)
    grace_ends = time.time() + _ORPHAN_EXIT_GRACE_S
    while orphan is not None and time.time() < grace_ends:
        time.sleep(_PORT_POLL_INTERVAL_S)
        orphan = _orphan_window_pid(profile_dir)
    if orphan is not None:
        raise RuntimeError(
            f"A debug window for this account is already open (pid {orphan}) and could not "
            "be picked back up: its debugging port did not answer, or it was impersonating "
            "someone. Close that window and try again."
        )

    port = _free_port()
    args = _launch_args(port=port, profile_dir=profile_dir, viewport=viewport, url=url)

    logger.info("Launching shared debug window on CDP port %s (profile=%s)", port, profile_dir)
    process = subprocess.Popen(  # noqa: S603 - executable path comes from Playwright
        [executable, *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(sys.platform != "win32"),
    )

    deadline = time.time() + _PORT_READY_TIMEOUT_S
    while time.time() < deadline:
        if _cdp_responds(port):
            now = time.time()
            launched_for = _caller_url(auth_manager)
            state = WindowState(
                pid=process.pid,
                port=port,
                profile_dir=profile_dir,
                instance_url=launched_for,
                started_at=now,
                executable_path=executable,
                last_used_at=now,
                caller_url=launched_for,
            )
            write_window_state(auth_manager, state)
            _reap_when_done(process)
            return state
        if process.poll() is not None:
            raise RuntimeError(
                f"The debug browser exited immediately (code {process.returncode}). "
                f"Check that the profile directory is writable: {profile_dir}"
            )
        time.sleep(_PORT_POLL_INTERVAL_S)

    _terminate(process.pid)
    raise TimeoutError(
        f"The debug browser did not open its debugging port within "
        f"{_PORT_READY_TIMEOUT_S:.0f}s (port {port})."
    )


def _reap_when_done(process: subprocess.Popen) -> None:
    """Collect the window's exit status the moment it exits, from any cause.

    The window outlives the call that launched it, and it is usually closed by
    someone else — the user, a peer server retiring an empty window, the
    reaper. Until its parent collects the exit status the dead process is a
    zombie, and a zombie answers ``kill(pid, 0)``: every liveness check in this
    package then reads it as a live window holding the profile, and
    launch_window refuses with "lost track of its debugging port" until the
    launching server itself exits.
    """
    threading.Thread(
        target=process.wait, name=f"debug-window-reaper-{process.pid}", daemon=True
    ).start()


def _terminate(pid: int) -> None:
    """Ask a pid to exit. Never uses os.kill on Windows.

    On Windows os.kill maps every signal other than CTRL_C/CTRL_BREAK to an
    unconditional TerminateProcess — the same trap auth/_process.py documents
    for liveness checks. taskkill without /F asks politely first.
    """
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["taskkill", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        logger.debug("Could not signal debug window pid %s: %s", pid, exc)


def _force_terminate(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603,S607
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        logger.debug("Could not force-kill debug window pid %s: %s", pid, exc)


def terminate_pid(pid: int) -> bool:
    """Ask a window to exit, then insist. False when it was already gone.

    Split out so the reaper closes windows exactly the way stop_window does —
    graceful first, forced only after the grace period. A second closer with
    its own kill policy is how one of them ends up SIGKILLing a browser that
    was still flushing its profile to disk.
    """
    if not _is_pid_alive(pid):
        return False

    _terminate(pid)
    deadline = time.time() + _STOP_GRACE_S
    while time.time() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(_STOP_POLL_INTERVAL_S)

    _force_terminate(pid)
    return True


def stop_window(auth_manager: Any, *, state: Optional[WindowState] = None) -> bool:
    """Close the shared window. Returns True if a live window was stopped."""
    target = state or read_window_state(auth_manager)
    if target is None:
        return False
    stopped = terminate_pid(target.pid)
    clear_window_state(auth_manager)
    return stopped


def find_window(auth_manager: Any) -> Optional[WindowState]:
    """The live window, or None. NEVER launches.

    This is what read-only callers use. Inspecting must not be able to put a
    window on the user's screen: a read tool that opens windows means one
    appears every time the model wants to check something. Only the tool whose
    stated purpose is opening a window may call :func:`ensure_window`.
    """
    state = read_window_state(auth_manager)
    if not is_window_alive(state):
        return None
    assert state is not None  # is_window_alive rejects None
    # Reading IS using: an inspect every few minutes is a window in active use,
    # and the reaper must see that as clearly as it sees an action.
    return touch_window(auth_manager, state)


class KeyedWindow:
    """A window addressed by its key rather than by an auth manager.

    The reaper and the exit hook act on windows no auth manager in hand can
    name. The path helpers only ask a manager for its cache dir and, lacking an
    account or host, its suffix — so answering both with the key yields exactly
    ``debug_window_{key}.json``.
    """

    def __init__(self, root: str, key: str):
        self._root = root
        self.key = key

    def _get_cache_dir(self) -> str:
        return self._root

    def _get_instance_user_suffix(self) -> str:
        return self.key


def close_windows_of_this_process() -> List[str]:
    """When a terminal ends: close its window, or hand it on. Never raises.

    The lease is always released, so the next terminal can take this number. The
    WINDOW is closed only when it is proven to hold nothing worth keeping — no
    signed-in session (session.window_signed_in returned False). A signed-in
    window may have cost an MFA challenge, and closing the browser ends that
    session; so it stays open for the next terminal to reuse, and the idle reaper
    collects it if nobody does. Could-not-tell keeps it, for the same reason.

    Only a window whose lease is still ours is considered (one shared as a
    fallback never is), and only a pid that provably holds that profile's
    SingletonLock is ever signalled. Returns the keys of the windows closed.
    """
    from .badge import instance_labels
    from .session import window_signed_in

    closed: List[str] = []
    for root, key in window_slot.owned_windows():
        try:
            if not window_slot.lease_is_mine(root, key):
                continue  # taken over after we were mistaken for dead: theirs now
            handle = KeyedWindow(root, key)
            state = read_window_state(handle)
            gone = state is None or not _is_pid_alive(state.pid)
            if state is not None and not gone:
                hosts = set(instance_labels()) | {state.instance_host}
                ours = _singleton_holder_pid(state.profile_dir) == state.pid
                sharing = live_others_anywhere(
                    f"{os.path.join(root, f'debug_window_{key}')}.owners.json"
                )
                if sharing:
                    # Another running terminal works in this window too (it shares
                    # rather than opening its own). Closing it would pull the page
                    # out from under that terminal, so it is left as it is.
                    logger.info("Leaving debug window %s open: shared with pid(s) %s", key, sharing)
                elif ours and window_signed_in(state.cdp_endpoint, hosts) is False:
                    terminate_pid(state.pid)
                    gone = True
                    closed.append(key)
                else:
                    logger.info("Leaving debug window %s open for the next terminal", key)
            if gone:
                prefix = os.path.join(root, f"debug_window_{key}")
                for path in [f"{prefix}.json", f"{prefix}.owners.json"] + glob.glob(
                    f"{prefix}.*.impersonation.json"
                ):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            window_slot.release(root, key)
        except Exception as exc:  # noqa: BLE001 - an exit hook must not raise
            logger.debug("Could not close debug window %s at exit: %s", key, exc)
    return closed


atexit.register(close_windows_of_this_process)


def ensure_window(
    auth_manager: Any,
    *,
    url: str = "",
    viewport: Tuple[int, int] = DEFAULT_VIEWPORT,
) -> Tuple[WindowState, bool]:
    """Return a live window, reusing the existing one when possible.

    The second element is True when a new window was opened, so callers can
    tell the user whether a window just appeared on their screen. Reuse is the
    common path — calling this repeatedly is idempotent and does not multiply
    windows.

    The launch runs under a cross-process claim (several MCP hosts commonly run
    against one instance) and against a launch-rate cap (see launch_budget.py).
    """
    existing = read_window_state(auth_manager)
    if window_liveness(existing).reusable:
        return touch_window(auth_manager, existing), False  # type: ignore[arg-type]

    with launch_claim(window_claim_path(auth_manager)) as claimed:
        # Re-read inside the claim: a peer may have opened one while we waited,
        # and reusing theirs is the whole point of the claim.
        current = read_window_state(auth_manager)
        liveness = window_liveness(current)
        if liveness.reusable:
            return touch_window(auth_manager, current), False  # type: ignore[arg-type]
        if not claimed:
            raise RuntimeError(
                "Another process finished opening the shared debug window but no live "
                "window was found. Try again."
            )
        if current is not None:
            # Stale state from a window the user closed (or a crash). Drop it so
            # a dead pid is never reported as a live session.
            if liveness.process and liveness.pages == 0:
                # A window whose last tab was closed keeps its process and its
                # port alive, so dropping the state file alone would strand it:
                # unreachable, un-reapable, and resident until reboot. Retire it
                # here — but only on a CONFIRMED empty tab list. `pages is None`
                # means the question never got through, and an unread signal is
                # not permission to kill somebody's browser.
                logger.info("Retiring a debug window with no tabs left (pid %s)", current.pid)
                terminate_pid(current.pid)
            clear_window_state(auth_manager)

        # Not a window we just retired: that one is on its way out, not lost.
        retiring = current is not None and liveness.process and liveness.pages == 0
        adopted = None if retiring else _adopt_orphan_window(auth_manager)
        if adopted is not None:
            return adopted, False

        history_path = window_history_path(auth_manager)
        check_launch_allowed(history_path)
        state = launch_window(auth_manager, url=url, viewport=viewport)
        # Recorded only after a launch actually succeeded, so a failure for an
        # unrelated reason (missing Chromium) does not burn the budget.
        record_launch(history_path)
        return state, True


__all__ = [
    "DEBUG_WINDOW_ALWAYS_HEADED",
    "DEFAULT_VIEWPORT",
    "KeyedWindow",
    "Liveness",
    "WindowState",
    "choose_window_slot",
    "claim_window_slot",
    "unclaimed_open_windows",
    "clear_window_state",
    "close_windows_of_this_process",
    "ensure_window",
    "find_window",
    "is_window_alive",
    "launch_window",
    "clear_restore_state",
    "read_window_state",
    "replace_state",
    "stop_window",
    "terminate_pid",
    "touch_window",
    "window_artifacts_dir",
    "window_claim_path",
    "window_cursor_path",
    "window_history_path",
    "window_impersonation_path",
    "window_login_path",
    "window_owners_path",
    "window_is_gone",
    "window_liveness",
    "window_profile_dir",
    "window_shared_fallback",
    "window_state_path",
    "write_window_state",
]
