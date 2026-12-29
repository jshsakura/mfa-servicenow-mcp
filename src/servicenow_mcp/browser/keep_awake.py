"""Keep the display on while the debug window is being driven (macOS).

With the display off the window draws nothing and a run stalls (painting.py). The
user approved holding it on during a batch and for a few minutes after the last
one, not longer, and not waking a display that is already off.

``caffeinate -d`` ends at whichever comes first, its ``-t`` or the ``-w`` pid
exiting (measured), so a hold cannot outlive this server.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

AFTER_LAST_BATCH_S = 300
_CAFFEINATE = "/usr/bin/caffeinate"
_lock = threading.Lock()
_held: Optional[Any] = None


def _spawn(seconds: int) -> Any:
    return subprocess.Popen(
        [_CAFFEINATE, "-d", "-t", str(seconds), "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def hold(seconds: float) -> None:
    """Keep the display on for ``seconds`` from now, replacing the previous hold."""
    global _held
    if sys.platform != "darwin":
        return
    with _lock:
        previous = _held
        try:
            _held = _spawn(max(1, int(seconds)))
        except Exception as exc:  # noqa: BLE001 - a run without it still runs
            logger.debug("Could not keep the display on: %s", exc)
            return
        if previous is None:
            return
        try:
            previous.terminate()  # our own child, by handle; no-op once it ended
            previous.wait(timeout=2)
        except Exception as exc:  # noqa: BLE001 - it expires by itself
            logger.debug("Previous display hold did not end at once: %s", exc)


__all__ = ["AFTER_LAST_BATCH_S", "hold"]
