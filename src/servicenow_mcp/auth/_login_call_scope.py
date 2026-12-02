"""Per-tool-call memory of a login window the user closed or walked away from.

One ``sn_health`` call opened the MFA window three times: the base probe caught
the walked-away login, and each later request in the SAME call re-entered
``get_headers``, waited out the 15s cooldown and opened another window — about
five minutes each, while the client had already given up on the call. Any tool
that swallows an auth error and makes another request does the same.

The cancellation is a fact about the user's answer to THIS call, so it is held
for this call only: the server opens a scope per tool call, ``get_headers``
notes a cancellation in it and refuses to open a second window inside it. The
next tool call starts a new scope and opens exactly one window, which is what
the cancellation message tells the model to do.

No scope (a background thread, a direct library call) means nothing is
remembered and the login behaves as before — never a refusal that outlives
the call that earned it.
"""

import contextvars
from contextlib import contextmanager
from typing import Dict, Iterator, Optional

_SCOPE: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "servicenow_mcp_login_call_scope", default=None
)


@contextmanager
def login_call_scope() -> Iterator[None]:
    """Open a fresh scope for one tool call. A copied context shares the dict."""
    token = _SCOPE.set({})
    try:
        yield
    finally:
        _SCOPE.reset(token)


def note_login_cancelled(message: str) -> None:
    """Record that the login window of this call was closed or timed out."""
    scope = _SCOPE.get()
    if scope is not None:
        scope["cancelled"] = message


def login_cancelled_this_call() -> Optional[str]:
    """The cancellation message if this call already lost its login window."""
    scope = _SCOPE.get()
    return scope.get("cancelled") if scope else None
