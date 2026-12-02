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
import functools
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, TypeVar

T = TypeVar("T")

_SCOPE: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "servicenow_mcp_login_call_scope", default=None
)


@contextmanager
def login_call_scope() -> Iterator[None]:
    """Open a fresh scope for one tool call."""
    token = _SCOPE.set({})
    try:
        yield
    finally:
        _SCOPE.reset(token)


def carry_call_scope(fn: Callable[..., T]) -> Callable[..., T]:
    """*fn* for a worker thread, run inside the calling tool call's scope.

    A ThreadPoolExecutor worker does not inherit the caller's context, so a
    walk-away noted there was lost and every later worker of the same call
    opened its own window — the very bug the scope exists for. Every pool in
    the package submits through this (pinned by a test). The scope object is
    shared, not copied, so a note in any worker is seen by all of them.
    """
    scope = _SCOPE.get()
    if scope is None:
        return fn

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> T:
        token = _SCOPE.set(scope)
        try:
            return fn(*args, **kwargs)
        finally:
            _SCOPE.reset(token)

    return run


def note_login_cancelled(login: str, message: str) -> None:
    """Record that *login*'s window in this call was closed or timed out.

    Keyed by login — instance AND profile, as AuthManager labels it: a walk-away
    on one says nothing about another the same call uses (compare_instances, two
    profiles on one host), and its message names its own profile.
    """
    scope = _SCOPE.get()
    if scope is not None:
        scope[login] = message


def login_cancelled_this_call(login: str) -> Optional[str]:
    """The cancellation message if *login* already lost its window in this call."""
    scope = _SCOPE.get()
    return scope.get(login) if scope else None
