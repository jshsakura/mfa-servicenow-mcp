"""Which debug window this MCP process drives: one window per terminal.

One account used to mean one window, shared by every MCP host on the machine.
That is the right unit for LOOKING at something together, and the wrong one for
testing several users at once: impersonation re-points the window's whole
session, so a requester in one terminal and an approver in another kept taking
the same window away from each other. Two identities at once need two cookie
jars, i.e. two Chromium profiles, i.e. two windows.

So a process leases a window NUMBER the first time it uses the debug window and
keeps it for its lifetime. Window 1 is the pre-existing window (same key, same
profile, so its remembered MFA device survives); window N>1 is ``<key>__wN``
with a profile of its own, signed in once and remembered from then on.

The lease is a file naming the holder's pid and start time. Held means that
process is still running AND has used the window within :data:`IDLE_RELEASE_S`;
a dead holder, a pid that now belongs to a different process (start time
moved), or a terminal left open for hours without touching the window frees it.
Days-old terminals nobody was using held windows 1-3 and left a fourth
terminal one window for all its work. An idle holder that comes back finds its
lease gone and claims another number, as after being mistaken for dead. Claiming runs under the same
O_EXCL claim the launch uses, so two terminals starting together cannot both
take window 2.

No cap on the number of windows: each one is its own Chromium profile, so its
own cookie jar and session, and that separation is the point — runs that need
different users at once each take a window. One process may drive several:
``window=<n>`` on a call routes THAT call to window n (a per-call context, so
sub-agents of one session can each drive their own), and every window it
leased stays leased until the process exits or goes idle.

The window lives as long as its terminal: when the process exits, the window it
leased is closed and the lease released (window.close_windows_of_this_process).
The profile stays, so the next terminal on that number is still signed in.
"""

import json
import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..auth._process import _is_pid_alive
from ._launch_lock import LaunchBusy, launch_claim

logger = logging.getLogger(__name__)


# A holder that has not used its window for this long no longer holds it.
IDLE_RELEASE_S = 30 * 60
_LEASE_PREFIX = "debug_slot_"
_SUFFIX = re.compile(r"__w(\d+)$")
# ps reports start time to the second; a lease written with the same reading
# may differ by rounding only.
_START_TOLERANCE_S = 2.0

_held: Dict[str, int] = {}  # base key -> this process's default window
_owned: Dict[str, Tuple[str, str]] = {}  # base key -> (root, window key) of the default
# Every window this process leased, the default included: base key -> number -> (root, key).
_also: Dict[str, Dict[int, Tuple[str, str]]] = {}
# The window named on the call in flight (window=<n>), if any. Per call, not per
# process, so concurrent runners in one session each reach their own window.
_call_window: ContextVar[Optional[int]] = ContextVar("debug_call_window", default=None)
_shared: Set[str] = set()
_leases: Set[str] = set()
_guard = threading.Lock()
_my_start: Optional[float] = None


def window_suffix(number: int) -> str:
    """Key suffix for window ``number``. Window 1 keeps the bare key."""
    return "" if number <= 1 else f"__w{number}"


def number_of(key_or_path: str) -> int:
    """The window number a window key (or a path ending in one) carries."""
    found = _SUFFIX.search(os.path.basename(str(key_or_path or "")))
    return int(found.group(1)) if found else 1


def set_call_window(number: Optional[int]) -> None:
    """Route the rest of this call to window ``number`` (None: the default)."""
    _call_window.set(int(number) if number else None)


def held_number(base_key: str) -> int:
    """The window this call works in: the one it named, else this process's
    default for ``base_key``; 1 if it never claimed."""
    named = _call_window.get()
    if named and named in _also.get(base_key, {}):
        return named
    return _held.get(base_key, 1)


def owned_number(base_key: str) -> Optional[int]:
    """The window this process leased for ``base_key`` itself; None if none (or shared)."""
    if base_key in _owned and base_key not in _shared:
        return _held.get(base_key)
    return None


def leased_numbers(base_key: str) -> List[int]:
    """Every window number this process leased for ``base_key``."""
    return sorted(_also.get(base_key, {}))


def _top_number(root: str, base_key: str) -> int:
    """Highest window number with a lease, profile or state file on disk for ``base_key``."""
    top = 1
    try:
        names = os.listdir(root)
    except OSError:
        return top
    # A lease, a profile dir or a window state file: any of them means the number was used.
    pattern = re.compile(
        rf"^(?:{re.escape(_LEASE_PREFIX)}|debug_profile_(?:\w+\.)?|debug_window_)"
        rf"{re.escape(base_key)}__w(\d+)(?:\.lease|\.json)?$"
    )
    for name in names:
        found = pattern.match(name)
        if found:
            top = max(top, int(found.group(1)))
    return top


def _numbers(root: str, base_key: str) -> List[int]:
    """Every number worth looking at: all known on disk, plus one fresh."""
    return list(range(1, _top_number(root, base_key) + 2))


def is_shared(base_key: str) -> bool:
    """True when this process works in a window another terminal holds."""
    return base_key in _shared


def lease_path(root: str, window_key: str) -> str:
    return os.path.join(root, f"{_LEASE_PREFIX}{window_key}.lease")


def _started_at(pid: int) -> Optional[float]:
    from .window import _process_started_at  # window imports this module

    return _process_started_at(pid)


def _own_start() -> Optional[float]:
    global _my_start
    if _my_start is None:
        _my_start = _started_at(os.getpid())
    return _my_start


def _read(path: str) -> Optional[Dict[str, object]]:
    """The lease's contents; {} when present but unreadable; None when absent."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.debug("Unreadable window lease %s: %s", path, exc)
        return {}


def _holder_is_live(holder: Dict[str, object]) -> bool:
    """Whether the process named in a lease is the one still running.

    Unreadable counts as live: a lease nobody can read is not evidence the
    window is free, and taking it could put two terminals on one window.
    """
    try:
        pid = int(holder.get("pid") or 0)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if not _is_pid_alive(pid):
        return False
    recorded = holder.get("started_at")
    if recorded is None:
        return True
    now = _started_at(pid)
    if now is None:
        return True  # could not tell a reused pid from the holder
    try:
        return abs(float(recorded) - now) <= _START_TOLERANCE_S  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True


def _last_active(path: str, holder: Dict[str, object]) -> Optional[float]:
    """When the lease holder last used its window: the lease's own write, or a
    later tool call it recorded in that window's owners file (tab_owner.touch,
    written on every call). None when the owners file could not be read —
    unread is not idle."""
    try:
        last = os.path.getmtime(path)
    except OSError:
        return None
    name = os.path.basename(path)
    key = name[len(_LEASE_PREFIX) : -len(".lease")]
    owners = os.path.join(os.path.dirname(path), f"debug_window_{key}.owners.json")
    try:
        with open(owners, "r", encoding="utf-8") as handle:
            pins = json.load(handle).get("pins") or {}
    except FileNotFoundError:
        pins = {}
    except (OSError, ValueError, AttributeError):
        return None
    for entry in pins.values() if isinstance(pins, dict) else ():
        if isinstance(entry, dict) and entry.get("pid") == holder.get("pid"):
            for field in ("used_at", "at"):
                try:
                    last = max(last, float(entry.get(field) or 0))
                except (TypeError, ValueError):
                    pass
    return last


def _holder_holds(path: str, holder: Dict[str, object]) -> bool:
    """Running and recently active: the only holder that keeps a window."""
    if not _holder_is_live(holder):
        return False
    last = _last_active(path, holder)
    return last is None or time.time() - last <= IDLE_RELEASE_S


def _is_mine(holder: Optional[Dict[str, object]]) -> bool:
    return bool(holder) and holder.get("pid") == os.getpid()  # type: ignore[union-attr]


def lease_is_mine(root: str, window_key: str) -> bool:
    return _is_mine(_read(lease_path(root, window_key)))


def owned_windows() -> List[Tuple[str, str]]:
    """(root, window key) for every window this process leased and still holds.

    Read without the claim lock: this runs at exit, possibly from a signal
    handler that interrupted a claim on the same thread.
    """
    seen: Dict[str, Tuple[str, str]] = {}
    for entry in _owned.values():
        seen[entry[1]] = entry
    for windows in _also.values():
        for entry in windows.values():
            seen[entry[1]] = entry
    return list(seen.values())


def release(root: str, window_key: str) -> None:
    """Drop this process's lease on a window, if it is still ours."""
    path = lease_path(root, window_key)
    if _is_mine(_read(path)):
        try:
            os.remove(path)
        except OSError as exc:
            logger.debug("Could not release window lease %s: %s", path, exc)
    _leases.discard(path)


def lease_held_elsewhere(root: str, window_key: str) -> bool:
    """True when another running process holds this window. For the reaper."""
    holder = _read(lease_path(root, window_key))
    if holder is None or _is_mine(holder):
        return False
    return _holder_is_live(holder)


def _take(path: str) -> bool:
    holder = _read(path)
    if _is_mine(holder):
        return True
    if holder is not None:
        if _holder_holds(path, holder):
            return False
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.debug("Could not clear a stale window lease %s: %s", path, exc)
            return False
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError as exc:
        logger.debug("Could not write window lease %s: %s", path, exc)
        return False
    with os.fdopen(fd, "w") as handle:
        json.dump({"pid": os.getpid(), "started_at": _own_start()}, handle)
    _leases.add(path)
    return True


def _scan(root: str, base_key: str, prefer: int = 0) -> int:
    order = [prefer] if prefer else []
    order += [n for n in _numbers(root, base_key) if n != prefer]
    for number in order:
        if _take(lease_path(root, base_key + window_suffix(number))):
            return number
    return 0


def _held_by_other(root: str, window_key: str) -> bool:
    path = lease_path(root, window_key)
    holder = _read(path)
    return holder is not None and not _is_mine(holder) and _holder_holds(path, holder)


def _share_target(root: str, base_key: str, shareable: Callable[[str], bool]) -> int:
    """A window another running terminal holds that this one can work in too."""
    for number in _numbers(root, base_key):
        key = base_key + window_suffix(number)
        if _held_by_other(root, key):
            try:
                if shareable(key):
                    return number
            except Exception as exc:  # noqa: BLE001 - unknown means own window
                logger.debug("Could not tell whether %s can be shared: %s", key, exc)
    return 0


def claim(root: str, base_key: str, shareable: Optional[Callable[[str], bool]] = None) -> int:
    """Lease a window for this process and return its number. Never raises.

    ``shareable(window_key)`` says whether a window another terminal holds can be
    worked in by this one too. When it can, this process SHARES it instead of
    starting a Chromium of its own: a window costs ~550MB even with one tab, and
    three of them pushed a 16GB machine into 10GB of swap. A second window is
    only worth it for what a shared one cannot give — a second identity (see
    impersonation); the caller's predicate says no for a window that is
    impersonating, and a terminal that needs to impersonate takes its own with
    open_debug_window(window=<n>).

    Cheap after the first call: it only re-reads this process's own lease, and
    claims again if that lease is gone (deleted by hand, or reclaimed after this
    process was mistaken for dead). A sharing process keeps sharing while the
    holder runs, and takes the same window over when the holder exits.
    """
    if not os.path.isabs(str(root or "")):
        # No real cache dir to keep a lease in. Writing one relative to the cwd
        # would scatter lease files wherever the server happened to start.
        return held_number(base_key)
    with _guard:
        current = _held.get(base_key)
        if current and base_key not in _shared:
            if _is_mine(_read(lease_path(root, base_key + window_suffix(current)))):
                return current
        if (
            current
            and base_key in _shared
            and _held_by_other(root, base_key + window_suffix(current))
        ):
            return current
        if not current and shareable is not None:
            target = _share_target(root, base_key, shareable)
            if target:
                _shared.add(base_key)
                _owned.pop(base_key, None)
                _held[base_key] = target
                return target
        try:
            os.makedirs(root, exist_ok=True)
            number = 0
            for _attempt in range(3):
                with launch_claim(os.path.join(root, f"{_LEASE_PREFIX}{base_key}.claim")) as ok:
                    if ok:
                        number = _scan(root, base_key, prefer=current or 0)
                        break
        except (LaunchBusy, OSError) as exc:
            logger.debug("Could not lease a debug window, sharing window 1: %s", exc)
            number = 0
        if number:
            _shared.discard(base_key)
            _owned[base_key] = (root, base_key + window_suffix(number))
            _also.setdefault(base_key, {})[number] = _owned[base_key]
        else:
            _shared.add(base_key)
            _owned.pop(base_key, None)
            number = 1
        _held[base_key] = number
        return number


def has_claimed(base_key: str) -> bool:
    """True once this process holds (or shares) a window for ``base_key``."""
    return base_key in _held


def free_numbers(root: str, base_key: str) -> List[int]:
    """Window numbers no running, recently active process holds — the ones this process may take."""
    out = []
    for number in _numbers(root, base_key):
        path = lease_path(root, base_key + window_suffix(number))
        holder = _read(path)
        if holder is None or _is_mine(holder) or not _holder_holds(path, holder):
            out.append(number)
    return out


def claim_number(root: str, base_key: str, number: int) -> str:
    """Lease window ``number`` specifically. Never raises.

    ``"ok"`` — it is this process's window now, and its default; windows it
    leased before stay leased. ``"held"`` — another
    running process holds it. ``"invalid"`` — not a window number.
    ``"unavailable"`` — the lease could not be written.
    """
    if int(number) < 1:
        return "invalid"
    if not os.path.isabs(str(root or "")):
        return "unavailable"
    with _guard:
        target = base_key + window_suffix(number)
        try:
            os.makedirs(root, exist_ok=True)
            with launch_claim(os.path.join(root, f"{_LEASE_PREFIX}{base_key}.claim")) as ok:
                if not ok:
                    return "unavailable"
                if not _take(lease_path(root, target)):
                    path = lease_path(root, target)
                    holder = _read(path)
                    return (
                        "held"
                        if holder is not None and _holder_holds(path, holder)
                        else "unavailable"
                    )
        except (LaunchBusy, OSError) as exc:
            logger.debug("Could not lease debug window %s: %s", number, exc)
            return "unavailable"
        # The window held before stays held: one process may drive several.
        _shared.discard(base_key)
        _owned[base_key] = (root, target)
        _also.setdefault(base_key, {})[int(number)] = (root, target)
        _held[base_key] = number
        return "ok"


__all__ = [
    "claim",
    "claim_number",
    "free_numbers",
    "has_claimed",
    "held_number",
    "is_shared",
    "lease_held_elsewhere",
    "lease_is_mine",
    "lease_path",
    "leased_numbers",
    "number_of",
    "owned_number",
    "owned_windows",
    "set_call_window",
    "release",
    "window_suffix",
]
