"""Is the window drawing at all? Asked only after something already failed.

With the display off, Chromium stops producing frames. Reads, evals, goto and key
presses keep working, so the window looks healthy, but everything that waits for a
frame hangs: a click ("waiting for element to be stable"), a screenshot, a dialog
that animates in. The failure then reads as a selector or page problem. Measured
2026-12: two bursts of such timeouts matched the machine's display-off log to the
second, and none occurred outside them. A minimized window is NOT this case: it
kept drawing, clicking and screenshotting (measured with the window's own launch
arguments), so the message does not blame one.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any, Optional

logger = logging.getLogger(__name__)

_FRAME_WAIT_MS = 1000
_DREW_JS = """
(ms) => new Promise((done) => {
  requestAnimationFrame(() => done(true));
  setTimeout(() => done(false), ms);
})
"""
_CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"


def display_asleep() -> Optional[bool]:
    """Whether the main display is off. None: cannot tell (or not macOS)."""
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL(_CORE_GRAPHICS)
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
        cg.CGDisplayIsAsleep.restype = ctypes.c_uint32
        return bool(cg.CGDisplayIsAsleep(cg.CGMainDisplayID()))
    except Exception as exc:  # noqa: BLE001 - unknown, not "awake"
        logger.debug("Could not read the display state: %s", exc)
        return None


def not_drawing(page: Any) -> str:
    """What to say when the page drew no frame, or "" when it drew or cannot answer."""
    try:
        drew = page.evaluate(_DREW_JS, _FRAME_WAIT_MS)
    except Exception as exc:  # noqa: BLE001 - unread is not "stopped"
        logger.debug("Could not ask the page for a frame: %s", exc)
        return ""
    if drew is not False:
        return ""
    if display_asleep():
        return (
            "This computer's display is off, so the window draws nothing: clicks, "
            "screenshots and dialogs hang until it is on, whatever the selector. "
            "Ask the user to wake the screen, then read the page before retrying."
        )
    return (
        f"The page drew no frame in {_FRAME_WAIT_MS}ms, which can be the cause: clicks, "
        "screenshots and dialogs wait for one. Why was not determined (a page busy in a "
        "long script does this too). Read the page before retrying."
    )


__all__ = ["display_asleep", "not_drawing"]
