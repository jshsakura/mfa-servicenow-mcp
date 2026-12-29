"""The display stays on while a batch runs and a few minutes after, no longer."""

import pytest

from servicenow_mcp.browser import actions, keep_awake


class _Hold:
    def __init__(self, seconds):
        self.seconds, self.ended = seconds, False

    def terminate(self):
        self.ended = True

    def wait(self, timeout=None):
        return 0


@pytest.fixture()
def holds(monkeypatch):
    made = []
    monkeypatch.setattr(keep_awake.sys, "platform", "darwin")
    monkeypatch.setattr(keep_awake, "_held", None)
    monkeypatch.setattr(keep_awake, "_spawn", lambda s: made.append(_Hold(s)) or made[-1])
    return made


def test_a_new_hold_replaces_the_last_one(holds):
    keep_awake.hold(900)
    keep_awake.hold(300)

    assert [(h.seconds, h.ended) for h in holds] == [(900, True), (300, False)]


def test_other_platforms_hold_nothing(holds, monkeypatch):
    monkeypatch.setattr(keep_awake.sys, "platform", "win32")
    keep_awake.hold(300)

    assert holds == []


def test_a_hold_that_cannot_start_does_not_stop_the_run(holds, monkeypatch):
    def _missing(seconds):
        raise FileNotFoundError("caffeinate")

    monkeypatch.setattr(keep_awake, "_spawn", _missing)
    keep_awake.hold(300)


def test_the_hold_ends_with_this_server(monkeypatch):
    seen = []
    monkeypatch.setattr(keep_awake.subprocess, "Popen", lambda args, **kw: seen.append(args))
    # conftest stubs _spawn, so the real one is reached through its saved original.
    keep_awake._spawn.real(300)

    assert seen[0][1:] == ["-d", "-t", "300", "-w", str(keep_awake.os.getpid())]


def test_a_batch_that_fails_still_shortens_the_hold(holds, monkeypatch):
    def _boom(work, **kw):
        raise RuntimeError("window gone")

    monkeypatch.setattr(actions, "require_playwright", lambda: None)
    monkeypatch.setattr(actions, "run_off_loop", _boom)
    steps = actions.normalize([{"action": "click", "selector": "#a"}])

    with pytest.raises(RuntimeError):
        actions.act(object(), profile="dev", actions=steps)

    assert holds[0].seconds > keep_awake.AFTER_LAST_BATCH_S and holds[0].ended
    assert holds[-1].seconds == keep_awake.AFTER_LAST_BATCH_S and not holds[-1].ended
