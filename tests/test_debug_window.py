"""Tests for the shared debug window (servicenow_mcp.browser + its two tools).

These exercise real logic, not wiring: event compaction actually groups and
counts, the duplicate detector actually distinguishes a double-submit from two
deliberate clicks, and the guards actually refuse. The browser itself cannot be
driven in CI, so the boundary tested here is "everything up to the CDP attach".
"""

import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import servicenow_mcp.server as server_module
from servicenow_mcp.browser import (
    _launch_lock,
    actions,
    badge,
)
from servicenow_mcp.browser import capture as capture_module
from servicenow_mcp.browser import (
    cursor,
    evaluate,
    impersonate,
    launch_budget,
    login,
    report,
    reset,
    server_scripts,
    session,
    tab_owner,
    window,
)
from servicenow_mcp.browser.badge import badge_init_script, badge_label, hide_badge_script
from servicenow_mcp.browser.capture import _instance_page
from servicenow_mcp.browser.probe import PROBE_GLOBAL, PROBE_SCRIPT, drain_script, presence_script
from servicenow_mcp.browser.session import describe_window_user
from servicenow_mcp.policies import write_guards
from servicenow_mcp.server import ServiceNowMCP
from servicenow_mcp.tools import browser_debug_tools as tools

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class FakeAuthManager:
    """The read-only surface window.py borrows from the frozen class.

    ``instance_url`` and ``config`` are real inputs, not decoration: the window
    key is derived from them, so a double that hardcoded one URL would make two
    different instances look like the same window.
    """

    def __init__(
        self,
        cache_dir: str,
        suffix: str = "dev_example_com_alice",
        instance_url: str = "https://dev.example.com",
        username: str = "alice@example.com",
    ):
        self._cache_dir = cache_dir
        self._suffix = suffix
        self.instance_url = instance_url
        self.config = SimpleNamespace(
            browser=SimpleNamespace(username=username) if username else None,
            basic=None,
        )

    def _get_cache_dir(self) -> str:
        return self._cache_dir

    def _get_instance_user_suffix(self) -> str:
        return self._suffix


@pytest.fixture
def auth(tmp_path):
    return FakeAuthManager(str(tmp_path))


def _xhr(seq, t, method, url, status=200, req_hash=None, head=None):
    return {
        "seq": seq,
        "t": t,
        "kind": "xhr",
        "method": method,
        "url": url,
        "status": status,
        "ms": 12,
        "req": {"bytes": 40, "hash": req_hash, "head": head} if req_hash or head else None,
    }


def _console(seq, t, msg, level="error"):
    return {"seq": seq, "t": t, "kind": "console", "level": level, "msg": msg}


# ---------------------------------------------------------------------------
# report.py — console compaction
# ---------------------------------------------------------------------------


def test_repeated_console_errors_collapse_to_one_group_with_a_count():
    events = [_console(i, 1000 + i, "TypeError: cannot read 'x' of undefined") for i in range(40)]

    summary = report.summarize_console(events)

    assert summary["errors"] == 40
    assert len(summary["top"]) == 1
    assert summary["top"][0]["count"] == 40


def test_messages_differing_only_by_sys_id_or_number_group_together():
    events = [
        _console(1, 1000, "Widget 8888aaaa9999bbbb0000cccc1111dddd failed at row 3"),
        _console(2, 1001, "Widget 1111111122222222333333334444aaaa failed at row 17"),
    ]

    summary = report.summarize_console(events)

    assert len(summary["top"]) == 1, "sys_id and row number are noise, not distinct errors"
    assert summary["top"][0]["count"] == 2


def test_distinct_errors_stay_distinct():
    events = [
        _console(1, 1000, "TypeError: undefined is not a function"),
        _console(2, 1001, "ReferenceError: spUtil is not defined"),
    ]

    summary = report.summarize_console(events)

    assert len(summary["top"]) == 2


def test_console_groups_beyond_the_cap_are_counted_not_dropped_silently():
    events = [_console(i, 1000 + i, f"distinct error kind {chr(97 + i)}") for i in range(9)]

    summary = report.summarize_console(events)

    assert len(summary["top"]) == report.MAX_CONSOLE_GROUPS
    assert summary["groups_omitted"] == 9 - report.MAX_CONSOLE_GROUPS


# ---------------------------------------------------------------------------
# report.py — duplicate detection (the double-save question)
# ---------------------------------------------------------------------------


def test_same_post_twice_in_quick_succession_is_flagged_as_a_duplicate():
    events = [
        _xhr(
            1,
            10_000,
            "POST",
            "https://x/api/now/sp/widget/abc",
            req_hash="deadbeef",
            head="{'a':1}",
        ),
        _xhr(2, 10_023, "POST", "https://x/api/now/sp/widget/abc", req_hash="deadbeef"),
    ]

    duplicates = report.summarize_network(events)["duplicates"]

    assert len(duplicates) == 1
    assert duplicates[0]["count"] == 2
    assert duplicates[0]["min_gap_ms"] == 23
    assert duplicates[0]["same_payload"] is True


def test_two_posts_far_apart_are_two_deliberate_clicks_not_a_duplicate():
    events = [
        _xhr(1, 10_000, "POST", "https://x/api/now/sp/widget/abc", req_hash="deadbeef"),
        _xhr(
            2,
            10_000 + report.DUPLICATE_WINDOW_MS + 1,
            "POST",
            "https://x/api/now/sp/widget/abc",
            req_hash="deadbeef",
        ),
    ]

    assert report.summarize_network(events)["duplicates"] == []


def test_repeated_gets_are_not_duplicates():
    events = [_xhr(i, 10_000 + i, "GET", "https://x/api/now/table/incident") for i in range(5)]

    assert report.summarize_network(events)["duplicates"] == []


def test_duplicate_grouping_ignores_the_query_string_but_not_the_path():
    events = [
        _xhr(1, 10_000, "POST", "https://x/api/now/sp/widget/abc?v=1", req_hash="h"),
        _xhr(2, 10_010, "POST", "https://x/api/now/sp/widget/abc?v=2", req_hash="h"),
        _xhr(3, 10_020, "POST", "https://x/api/now/sp/widget/OTHER", req_hash="h"),
    ]

    duplicates = report.summarize_network(events)["duplicates"]

    assert len(duplicates) == 1
    assert duplicates[0]["path"] == "/api/now/sp/widget/abc"


def test_failed_requests_are_counted_and_listed():
    events = [
        _xhr(1, 1, "GET", "https://x/api/now/table/sys_user", status=403),
        _xhr(2, 2, "GET", "https://x/api/now/table/incident", status=200),
    ]

    network = report.summarize_network(events)

    assert network["xhr"] == 2
    assert network["failed"] == 1
    assert network["failures"][0]["status"] == 403


# ---------------------------------------------------------------------------
# report.py — verdict and compaction
# ---------------------------------------------------------------------------


def test_verdict_leads_with_the_duplicate_finding():
    events = [
        _xhr(1, 10_000, "POST", "https://x/api/now/sp/widget/abc", req_hash="h"),
        _xhr(2, 10_023, "POST", "https://x/api/now/sp/widget/abc", req_hash="h"),
    ]
    network = report.summarize_network(events)

    verdict = report.build_verdict(report.summarize_console([]), network, watched=0)

    assert "2x" in verdict and "23ms" in verdict
    assert "client fired it more than once" in verdict


def test_clean_page_gets_an_explicit_all_clear():
    verdict = report.build_verdict(
        report.summarize_console([]), report.summarize_network([]), watched=30
    )

    assert "No browser errors" in verdict and "30s" in verdict
    assert "Server log not read" in verdict


def test_an_unobserved_frame_is_never_an_all_clear(tmp_path):
    # Zero events, zero failures — and one frame nobody read. "No errors" here
    # would be a claim about errors raised where no drain reaches.
    raw = {
        "url": "https://x/nav_to.do",
        "seq": 0,
        "events": [],
        "frames": {"observed": 0, "unobserved": [{"url": "https://x/f.do", "reason": "no_probe"}]},
    }

    result = report.compact(raw, artifacts_dir=str(tmp_path))

    assert "No browser errors" not in result["verdict"]
    assert "NOT observed" in result["verdict"] and "no_probe" in result["verdict"]
    assert result["frames_unobserved"] == [{"url": "https://x/f.do", "reason": "no_probe"}]
    assert "console" in result and "network" in result


def test_a_clean_verdict_says_which_child_frames_it_covered(tmp_path):
    raw = {"url": "u", "seq": 0, "events": [], "frames": {"observed": 1, "unobserved": []}}

    result = report.compact(raw, artifacts_dir=str(tmp_path))

    assert result["verdict"].startswith("No browser errors")
    assert "1 child frame(s) included" in result["verdict"]
    assert "frames_unobserved" not in result


def test_the_server_log_call_is_named_once_and_again_on_a_failed_request(tmp_path):
    clean = {"url": "u", "seq": 0, "events": [], "frames": {"observed": 0, "unobserved": []}}
    first = report.compact(clean, artifacts_dir=str(tmp_path / "w"))
    second = report.compact(clean, artifacts_dir=str(tmp_path / "w"))
    failed = report.compact(
        {
            "url": "u",
            "seq": 1,
            "events": [_xhr(1, 1, "POST", "https://x/api/now/table/x", status=500)],
        },
        artifacts_dir=str(tmp_path / "w"),
    )

    assert "get_logs(log_type='system'" in first["server_log"]
    assert "server_log" not in second
    assert "Server log not read" in second["verdict"]
    assert "get_logs" in failed["server_log"]


def test_an_on_page_error_message_leads_the_verdict(tmp_path):
    events = [{"seq": 1, "t": 1, "kind": "ui_message", "level": "error", "msg": "Invalid insert"}]

    result = report.compact({"url": "u", "seq": 1, "events": events}, artifacts_dir=str(tmp_path))

    assert result["verdict"].startswith("1 on-page error message(s): Invalid insert")
    assert result["page_messages"]["top"][0]["msg"] == "Invalid insert"


def test_the_console_detail_names_an_error_not_a_louder_warning():
    events = [
        {"seq": i, "t": i, "kind": "console", "level": "warn", "msg": "noisy warning"}
        for i in range(3)
    ] + [{"seq": 9, "t": 9, "kind": "error", "level": "error", "msg": "real failure"}]

    verdict = report.build_verdict(
        report.summarize_console(events), report.summarize_network([]), watched=0
    )

    assert "1 console error(s): real failure" in verdict


def test_an_error_is_never_pushed_out_of_the_shown_groups_by_warnings():
    events = [
        {"seq": i, "t": i, "kind": "console", "level": "warn", "msg": f"warning {i % 8}"}
        for i in range(40)
    ] + [{"seq": 99, "t": 99, "kind": "error", "level": "error", "msg": "the one error"}]

    summary = report.summarize_console(events)

    assert summary["top"][0]["msg"] == "the one error"


def test_a_frame_event_keeps_its_frame_name_in_the_summary():
    event = dict(_console(1, 1, "boom"), frame="gsft_main")

    assert report.summarize_console([event])["top"][0]["frame"] == "gsft_main"


def test_compact_writes_bodies_to_disk_and_returns_only_a_path(tmp_path):
    events = [_console(1, 1, "boom"), _xhr(2, 2, "POST", "https://x/y", req_hash="h")]
    raw = {"url": "https://x/sp", "title": "t", "seq": 2, "events": events}

    result = report.compact(raw, artifacts_dir=str(tmp_path / "art"))

    assert "events" not in result, "raw events must never be returned inline"
    saved = json.loads(open(result["artifacts"], encoding="utf-8").read())
    assert len(saved) == 2


def _page_chatter(seq):
    return [
        _console(
            seq, 1, 'getMessage (key="5 new notifications received"): synchronous use', "warn"
        ),
        _console(seq + 1, 2, "Requested userPref : glide.ui.date_format does not exist!!!", "warn"),
    ]


def test_a_warning_already_listed_in_this_window_is_counted_not_repeated(tmp_path):
    """Platform chatter rode on nearly every reply: 19% of all debug output, measured."""
    window = str(tmp_path / "w")
    first = report.compact({"events": _page_chatter(1)}, artifacts_dir=window)
    assert len(first["console"]["top"]) == 2

    # The digit in the notification count differs; it is still the same warning.
    again = _page_chatter(10)
    again[0]["msg"] = again[0]["msg"].replace("5", "7")
    second = report.compact(
        {"events": again + [_console(20, 3, "boom"), _console(21, 4, "brand new", "warn")]},
        artifacts_dir=window,
    )

    console = second["console"]
    assert console["warnings"] == 3 and console["warnings_already_shown"] == 2
    assert [g["msg"] for g in console["top"]] == ["boom", "brand new"]


def test_an_error_is_listed_again_on_every_reply(tmp_path):
    """A persisting error is what a caller verifying a fix needs to see again."""
    window = str(tmp_path / "w")
    for _ in range(2):
        out = report.compact({"events": [_console(1, 1, "boom")]}, artifacts_dir=window)
        assert out["console"]["top"][0]["msg"] == "boom"
        assert "warnings_already_shown" not in out["console"]


def test_only_familiar_warnings_leave_a_one_line_console_and_a_clean_verdict(tmp_path):
    window = str(tmp_path / "w")
    report.compact({"events": _page_chatter(1)}, artifacts_dir=window)

    out = report.compact(
        {"events": _page_chatter(5), "frames": {"observed": 0}}, artifacts_dir=window
    )

    assert out["console"] == {"errors": 0, "warnings": 2, "warnings_already_shown": 2}
    assert "network" not in out
    assert out["verdict"].startswith("No browser errors")


def test_another_window_or_no_window_still_lists_the_warning(tmp_path):
    report.compact({"events": _page_chatter(1)}, artifacts_dir=str(tmp_path / "a"))

    other = report.compact({"events": _page_chatter(1)}, artifacts_dir=str(tmp_path / "b"))
    summary = report.summarize_console(_page_chatter(1), limit=None)
    unkeyed = [report._fold_known_warnings(summary, "") for _ in range(2)]

    for console in [other["console"], *unkeyed]:
        assert len(console["top"]) == 2
        assert "warnings_already_shown" not in console


def test_a_new_warning_takes_the_slot_a_familiar_one_gave_up(tmp_path):
    """Folding runs before the cap, so the cap no longer hides the new one."""
    window = str(tmp_path / "w")
    familiar = [
        _console(i * 10 + j, 1, f"old warning {chr(97 + i)}", "warn")
        for i in range(report.MAX_CONSOLE_GROUPS)
        for j in range(3)
    ]
    report.compact({"events": familiar}, artifacts_dir=window)

    out = report.compact(
        {"events": familiar + [_console(999, 2, "new warning", "warn")]}, artifacts_dir=window
    )

    assert [g["msg"] for g in out["console"]["top"]] == ["new warning"]
    assert out["console"]["groups_omitted"] == 0


def test_a_warning_the_cap_left_out_is_still_listed_later(tmp_path):
    """Only what was actually shown counts as told."""
    window = str(tmp_path / "w")
    many = [
        _console(i, 1, f"warning {chr(97 + i)}", "warn")
        for i in range(report.MAX_CONSOLE_GROUPS + 1)
    ]
    first = report.compact({"events": many}, artifacts_dir=window)
    assert first["console"]["groups_omitted"] == 1
    listed = {g["msg"] for g in first["console"]["top"]}
    (left_out,) = {e["msg"] for e in many} - listed

    second = report.compact({"events": many}, artifacts_dir=window)

    assert [g["msg"] for g in second["console"]["top"]] == [left_out]


def test_reply_blocks_drop_nulls_and_empty_lists_but_keep_zero_counts(tmp_path):
    """`source: null, line: null, frame: null` rode on almost every console group."""
    out = report.compact(
        {"events": [_console(1, 1, "boom")], "frames": {"observed": 0}},
        artifacts_dir=str(tmp_path / "w"),
    )

    assert out["console"]["top"] == [{"level": "error", "msg": "boom", "count": 1}]
    assert out["console"]["warnings"] == 0 and out["console"]["groups_omitted"] == 0
    assert out["network"] == {"xhr": 0, "failed": 0}
    assert "1 console error(s): boom" in out["verdict"]


def test_compact_reports_dropped_events_rather_than_hiding_truncation():
    raw = {"url": "u", "seq": 500, "dropped": 120, "events": []}

    result = report.compact(raw, artifacts_dir="")

    assert result["dropped_events"] == 120


def test_compact_omits_screenshot_and_styles_when_not_requested():
    result = report.compact({"url": "u", "seq": 1, "events": []}, artifacts_dir="")

    assert "screenshot" not in result
    assert "styles" not in result


# ---------------------------------------------------------------------------
# launch_budget.py — the runaway-window guard
# ---------------------------------------------------------------------------


def test_relaunching_seconds_after_a_launch_is_refused_as_a_crash_loop(tmp_path):
    path = str(tmp_path / "h.json")
    now = 1_000_000.0
    launch_budget.record_launch(path, now=now)

    with pytest.raises(launch_budget.LaunchBudgetExceeded, match="already gone"):
        launch_budget.check_launch_allowed(path, now=now + 2)


def test_a_relaunch_after_the_cooldown_is_allowed(tmp_path):
    path = str(tmp_path / "h.json")
    now = 1_000_000.0
    launch_budget.record_launch(path, now=now)

    launch_budget.check_launch_allowed(path, now=now + launch_budget.MIN_RELAUNCH_INTERVAL_S + 1)


def test_too_many_launches_in_the_window_are_refused(tmp_path):
    path = str(tmp_path / "h.json")
    now = 1_000_000.0
    for index in range(launch_budget.MAX_LAUNCHES_PER_WINDOW):
        launch_budget.record_launch(path, now=now + index * 30)

    with pytest.raises(launch_budget.LaunchBudgetExceeded, match="reopening in a loop"):
        launch_budget.check_launch_allowed(path, now=now + 300)


def test_launches_older_than_the_window_stop_counting(tmp_path):
    path = str(tmp_path / "h.json")
    now = 1_000_000.0
    for index in range(launch_budget.MAX_LAUNCHES_PER_WINDOW):
        launch_budget.record_launch(path, now=now + index)

    launch_budget.check_launch_allowed(path, now=now + launch_budget.LAUNCH_WINDOW_S + 10)


def test_checking_the_budget_does_not_consume_it(tmp_path):
    path = str(tmp_path / "h.json")

    launch_budget.check_launch_allowed(path, now=1_000_000.0)
    launch_budget.check_launch_allowed(path, now=1_000_000.0)

    assert launch_budget.recent_launches(path, now=1_000_000.0) == []


# ---------------------------------------------------------------------------
# _launch_lock.py — one window across N MCP hosts
# ---------------------------------------------------------------------------


def test_a_second_claim_on_a_live_lock_does_not_succeed(tmp_path):
    path = str(tmp_path / "w.claim")

    assert _launch_lock._try_claim(path) is True
    assert _launch_lock._try_claim(path) is False


def test_the_claim_is_released_when_the_block_exits(tmp_path):
    path = str(tmp_path / "w.claim")

    with _launch_lock.launch_claim(path) as claimed:
        assert claimed is True
        assert os.path.exists(path)

    assert not os.path.exists(path)


def test_the_claim_is_released_even_when_the_block_raises(tmp_path):
    path = str(tmp_path / "w.claim")

    with pytest.raises(ValueError):
        with _launch_lock.launch_claim(path):
            raise ValueError("launch blew up")

    assert not os.path.exists(path)


def test_a_claim_older_than_the_stale_window_is_collectable(tmp_path):
    path = str(tmp_path / "w.claim")
    _launch_lock._try_claim(path)
    old = time.time() - _launch_lock.CLAIM_STALE_AFTER_S - 10
    os.utime(path, (old, old))

    assert _launch_lock._claim_is_stale(path) is True


def test_a_fresh_claim_held_by_a_live_process_is_not_stale(tmp_path):
    path = str(tmp_path / "w.claim")
    _launch_lock._try_claim(path)

    assert _launch_lock._claim_is_stale(path) is False


# ---------------------------------------------------------------------------
# cursor.py — the since_last high-water mark
# ---------------------------------------------------------------------------


def test_cursor_round_trips(tmp_path):
    path = str(tmp_path / "c.json")
    cursor.write_mark(path, "tab-a", 42)

    assert cursor.read_marks(path) == {"tab-a": 42}
    assert cursor.read_cursor(path) == 42


def test_each_tab_keeps_its_own_mark(tmp_path):
    # The bug: seq counts from 1 in every tab, but the mark was one number per
    # WINDOW. A mark of 120 from one tab, applied to a second tab sitting at 40,
    # filtered away every event it had — and `dropped` computed to 0, so the
    # answer was "no errors" over a tab nobody had read.
    path = str(tmp_path / "c.json")
    cursor.write_mark(path, "tab-a", 120)
    cursor.write_mark(path, "tab-b", 40)

    assert cursor.resolve_marks(path, since_last=True) == {"tab-a": 120, "tab-b": 40}


def test_since_last_false_reads_from_the_beginning(tmp_path):
    path = str(tmp_path / "c.json")
    cursor.write_mark(path, "tab-a", 42)

    assert cursor.resolve_marks(path, since_last=False) == {}


def test_an_explicit_after_seq_overrides_the_cursor(tmp_path):
    path = str(tmp_path / "c.json")
    cursor.write_mark(path, "tab-a", 42)

    # Stays an int: it is aimed at whatever tab the call lands on, by definition.
    assert cursor.resolve_marks(path, since_last=True, explicit=7) == 7


def test_a_missing_cursor_reads_everything(tmp_path):
    assert cursor.resolve_marks(str(tmp_path / "nope.json"), since_last=True) == {}


def test_a_pre_tab_cursor_file_is_not_applied_to_a_real_tab(tmp_path):
    # {"seq": N} was written before tab ids existed. It belongs to whichever tab
    # was inspected last and nothing records which, so it must not match one.
    path = str(tmp_path / "c.json")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write('{"seq": 99}')

    marks = cursor.resolve_marks(path, since_last=True)

    assert marks == {cursor.LEGACY_KEY: 99}
    assert "tab-a" not in marks


def test_the_tab_map_stays_bounded(tmp_path):
    path = str(tmp_path / "c.json")
    for index in range(cursor.MAX_TRACKED_TABS + 5):
        cursor.write_mark(path, f"tab-{index}", index + 1)

    marks = cursor.read_marks(path)

    assert len(marks) == cursor.MAX_TRACKED_TABS
    # The least recently written went first; the most recent survive. (Written
    # in ascending seq order, so this case alone cannot tell recency from mark
    # value — that is what the two tests below are for.)
    assert f"tab-{cursor.MAX_TRACKED_TABS + 4}" in marks
    assert "tab-0" not in marks


def test_the_tab_being_inspected_is_not_evicted_for_being_quiet(tmp_path):
    """A mark counts a tab's EVENTS, not when it was read.

    Eviction ranked by mark value, so the quietest tab went first — and the tab
    you just opened is the quietest one on file. It was dropped by the very
    write that recorded it, its cursor never persisted, and every inspect
    re-read the whole buffer while reporting new_events == next_seq.
    """
    path = str(tmp_path / "c.json")
    for index in range(cursor.MAX_TRACKED_TABS):
        cursor.write_mark(path, f"busy-{index}", 500 + index)
    cursor.write_mark(path, "just-opened", 3)

    marks = cursor.read_marks(path)

    assert marks.get("just-opened") == 3, "the active tab must keep its mark"
    assert len(marks) == cursor.MAX_TRACKED_TABS
    assert "busy-0" not in marks, "the longest-idle tab is the one to drop"


def test_rewriting_a_tab_refreshes_its_place_in_the_queue(tmp_path):
    """Recency is insertion order, so a re-read has to move the tab to the end —
    otherwise a tab inspected every call still ages out on its original slot."""
    path = str(tmp_path / "c.json")
    for index in range(cursor.MAX_TRACKED_TABS):
        cursor.write_mark(path, f"tab-{index}", index + 1)
    cursor.write_mark(path, "tab-0", 99)  # oldest slot, read again just now
    cursor.write_mark(path, "newcomer", 7)

    marks = cursor.read_marks(path)

    assert marks.get("tab-0") == 99
    assert "tab-1" not in marks, "tab-1 became the longest-idle once tab-0 moved"


def test_the_drain_script_hands_the_page_the_whole_map():
    # The page picks its own entry, because which tab this lands on is not
    # knowable until it lands — applying another tab's number is the bug.
    script = drain_script({"tab-a": 120, "tab-b": 40})

    assert '"tab-a": 120' in script and '"tab-b": 40' in script
    assert "p.drain(" in script


def test_the_probe_in_the_page_decides_which_shape_it_gets():
    # Found on a live window minutes after v1.24.5 shipped, and not by CI: a
    # window open across the upgrade still runs the OLD probe (the script
    # returns early when its global exists). Its drain treats the argument as a
    # number, so a map made `seq - events.length - {object}` = NaN, which came
    # back as a float NaN and took down EVERY inspect on that window until the
    # page was reloaded — worse than the bug being fixed.
    script = drain_script({"tab-a": 120})

    assert "(p.version || 0) >= 4" in script
    # Old probe: start of buffer. Over-fetches rather than misreporting.
    assert script.rstrip().endswith(": 0); })()")


def test_an_explicit_mark_reaches_an_older_probe_intact():
    # A number is a number in either dialect, so it is not reset to 0.
    script = drain_script(7)

    assert "7 : 7" in script.replace("? ", "").replace(" :", " :")


def test_a_count_the_page_could_not_compute_does_not_take_down_the_report():
    # JavaScript yields NaN where Python raises. A malformed count is worth 0.
    assert report._whole(float("nan")) == 0
    assert report._whole(None) == 0
    assert report._whole("12") == 12
    assert report._whole(-4) == 0


def test_a_tab_the_map_forgot_re_reads_rather_than_reporting_nothing(tmp_path):
    path = str(tmp_path / "c.json")
    cursor.write_mark(path, "tab-a", 40)

    # An unknown tab has no entry, so drain() sees 0 and hands back everything
    # it buffered. Over-fetching is the direction this may fail in.
    assert cursor.resolve_marks(path, since_last=True).get("tab-z", 0) == 0


# ---------------------------------------------------------------------------
# window.py — identity, state, and the "never launch on read" rule
# ---------------------------------------------------------------------------


def test_the_debug_window_is_always_headed_regardless_of_login_headless_config(monkeypatch):
    # The shared window exists to be looked at. SERVICENOW_BROWSER_HEADLESS
    # governs the LOGIN browser and must never reach this launch path — a
    # headless shared screen is a contradiction.
    monkeypatch.setenv("SERVICENOW_BROWSER_HEADLESS", "true")

    args = window._launch_args(port=9333, profile_dir="/tmp/p", viewport=(800, 600), url="")

    assert window.DEBUG_WINDOW_ALWAYS_HEADED is True
    assert not any("headless" in arg for arg in args)


def test_the_launch_binds_the_debugging_port_to_loopback_only():
    args = window._launch_args(port=9333, profile_dir="/tmp/p", viewport=(800, 600), url="")

    assert "--remote-debugging-port=9333" in args
    assert "--remote-allow-origins=http://127.0.0.1" in args


def test_the_debug_profile_is_never_the_login_profile(auth):
    profile = window.window_profile_dir(auth)

    assert "debug_profile_" in os.path.basename(profile)
    assert os.path.basename(profile) != f"profile_{auth._get_instance_user_suffix()}"


def test_two_instances_share_one_window(tmp_path):
    """Instances are TABS, not windows (v1.24.7).

    Cookie isolation is the browser's job and it does it per domain, so a dev
    jar and a test jar live in one profile without ever touching. Keying the
    window on the host bought that isolation a second time and paid a whole
    Chromium for it.
    """
    dev = FakeAuthManager(
        str(tmp_path), "dev_example_com_alice", "https://dev.example.com", "alice@example.com"
    )
    test = FakeAuthManager(
        str(tmp_path), "test_example_com_alice", "https://test.example.com", "alice@example.com"
    )

    assert window.window_state_path(dev) == window.window_state_path(test)
    assert window.window_profile_dir(dev) == window.window_profile_dir(test)
    assert window.window_artifacts_dir(dev) == window.window_artifacts_dir(test)


def test_one_window_still_keeps_one_login_budget_and_marker_per_instance(tmp_path):
    """A session is per host; the window is not. The sidecars follow the session.

    Sharing these would let a dev rejection spend test's only login attempt, and
    would announce a dev impersonation on a test tab.
    """
    dev = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    test = FakeAuthManager(str(tmp_path), "p", "https://test.example.com", "alice@example.com")

    assert window.window_login_path(dev) != window.window_login_path(test)
    assert window.window_impersonation_path(dev) != window.window_impersonation_path(test)


def test_an_unnamed_profile_is_not_merged_with_anything(tmp_path):
    """No account to key on ⇒ fall back to the host, never to a shared window.

    An OAuth or API-key config has no name to merge on, and merging two windows
    nobody can identify is a guess, not a saving.
    """
    dev = FakeAuthManager(str(tmp_path), "p_dev", "https://dev.example.com", "")
    test = FakeAuthManager(str(tmp_path), "p_test", "https://test.example.com", "")

    assert window.window_state_path(dev) != window.window_state_path(test)


def test_two_accounts_on_one_instance_get_separate_windows(tmp_path):
    """A session is a cookie jar per account — impersonating two people needs two."""
    alice = FakeAuthManager(str(tmp_path), "p_dev", "https://dev.example.com", "alice@example.com")
    bob = FakeAuthManager(str(tmp_path), "p_dev", "https://dev.example.com", "bob@example.com")

    assert window.window_state_path(alice) != window.window_state_path(bob)
    assert window.window_profile_dir(alice) != window.window_profile_dir(bob)


def test_a_profile_label_cannot_split_one_instance_into_two_windows(tmp_path):
    """The bug this fixes: same host, same account, two configs, two windows.

    ``_get_instance_user_suffix`` changes key SHAPE when a profile label exists
    (``{profile}_{host}`` vs ``{host}_{user}``), so a labelled config and a bare
    one pointed at the same instance as the same person never found each other's
    window. Nothing about the window key may depend on that label.
    """
    labelled = FakeAuthManager(
        str(tmp_path), "dev_dev_example_com", "https://dev.example.com", "alice@example.com"
    )
    bare = FakeAuthManager(
        str(tmp_path),
        "dev_example_com_alice_at_example_com",
        "https://dev.example.com",
        "alice@example.com",
    )

    assert labelled._get_instance_user_suffix() != bare._get_instance_user_suffix()
    assert window.window_state_path(labelled) == window.window_state_path(bare)
    assert window.window_profile_dir(labelled) == window.window_profile_dir(bare)
    assert window.window_impersonation_path(labelled) == window.window_impersonation_path(bare)


def test_the_window_key_survives_an_instance_url_it_cannot_parse(tmp_path):
    """Nothing to key on falls back rather than raising — paths must never throw."""
    broken = FakeAuthManager(str(tmp_path), "fallback_key", "", "")

    assert "fallback_key" in window.window_state_path(broken)


def test_an_unparseable_instance_url_still_keys_on_the_account(tmp_path):
    """The account is the key, so a URL that cannot be parsed does not cost one."""
    broken = FakeAuthManager(str(tmp_path), "fallback_key", "", "alice@example.com")

    assert "alice_at_example_com" in window.window_state_path(broken)


# ---------------------------------------------------------------------------
# Last-attach stamp — the model's half of "is anyone using this?"
# ---------------------------------------------------------------------------


def test_touching_a_window_records_when_and_persists_it(auth):
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=5.0
    )
    window.write_window_state(auth, state)

    stamped = window.touch_window(auth, state)

    assert stamped.last_used_at > state.started_at
    assert window.read_window_state(auth).last_used_at == stamped.last_used_at


def test_reading_a_window_counts_as_using_it(auth, monkeypatch):
    """An inspect every few minutes is active use; the reaper must see it."""
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=5.0
    )
    window.write_window_state(auth, state)
    monkeypatch.setattr(window, "is_window_alive", lambda s: True)

    found = window.find_window(auth)

    assert found.last_used_at > state.started_at


def test_a_state_file_written_before_the_stamp_existed_reads_as_untouched_since_launch(auth):
    """Legacy files must not read as idle since 1970 — that would reap them at once."""
    path = window.window_state_path(auth)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "pid": 7,
                "port": 8,
                "profile_dir": "/tmp/p",
                "instance_url": "https://dev.example.com",
                "started_at": 4242.0,
            },
            handle,
        )

    assert window.read_window_state(auth).last_used_at == 4242.0


# ---------------------------------------------------------------------------
# The probe's human-presence record
# ---------------------------------------------------------------------------


def test_only_trusted_events_stamp_human_presence():
    assert "if (!e || !e.isTrusted) return;" in PROBE_SCRIPT
    assert "lastHuman = Date.now();" in PROBE_SCRIPT


def test_pointer_and_key_events_are_watched_for_presence():
    """A person reading and clicking never types — input events alone would miss them."""
    assert "['input', 'change', 'pointerdown', 'keydown']" in PROBE_SCRIPT


def test_human_presence_survives_a_navigation():
    """Clicking a link IS an interaction; losing it per document inverts the signal."""
    assert "JSON.stringify({ events, seq, lastHuman, tabId })" in PROBE_SCRIPT
    assert "lastHuman = parsed.lastHuman || 0;" in PROBE_SCRIPT


def test_presence_reports_the_page_clock_alongside_the_stamp():
    """Both readings come from one clock so the caller never compares across processes."""
    assert "now: Date.now()," in PROBE_SCRIPT
    assert "lastHuman: lastHuman," in PROBE_SCRIPT


def test_presence_is_null_when_the_probe_cannot_answer():
    """An old probe survives an upgrade, and must read as no-evidence, not as empty."""
    assert "(p && p.presence) ? p.presence() : null" in presence_script()


def test_window_state_round_trips_through_disk(auth):
    state = window.WindowState(
        pid=4242,
        port=9333,
        profile_dir="/tmp/p",
        instance_url="https://dev.example.com",
        started_at=1.0,
    )

    window.write_window_state(auth, state)

    # caller_url, owner_tab_id and owners_path are the fields that are NOT
    # persisted — they say which instance the reader asked about and which tab
    # THIS session works in, and the file cannot know either.
    assert window.read_window_state(auth) == window.replace_state(
        state,
        caller_url=auth.instance_url,
        owners_path=window.window_owners_path(auth),
        owner_tab_id="",
    )


def test_the_host_a_call_gets_is_the_callers_not_the_windows(tmp_path):
    """One window serves every instance, so the launch URL answers nothing.

    Reading the call's host out of the state file is the shape this repo keeps
    finding: a stale copy of a fact standing in for the live one. Here it would
    hand a dev question a test tab.
    """
    dev = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    test = FakeAuthManager(str(tmp_path), "p", "https://test.example.com", "alice@example.com")
    window.write_window_state(
        dev,
        window.WindowState(
            pid=1,
            port=2,
            profile_dir="/tmp/p",
            instance_url="https://dev.example.com",
            started_at=1.0,
        ),
    )

    # Same file, same window — and each caller is told about its own instance.
    assert window.read_window_state(dev).instance_host == "dev.example.com"
    assert window.read_window_state(test).instance_host == "test.example.com"


def test_malformed_state_is_ignored_rather_than_raised(auth):
    path = window.window_state_path(auth)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")

    assert window.read_window_state(auth) is None


def test_find_window_never_launches(auth, monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("a read must never put a window on the user's screen")

    monkeypatch.setattr(window, "launch_window", _explode)
    monkeypatch.setattr(window, "ensure_window", _explode)

    assert window.find_window(auth) is None


def test_find_window_ignores_a_dead_pid(auth, monkeypatch):
    window.write_window_state(
        auth,
        window.WindowState(
            pid=999_999_999, port=9333, profile_dir="/tmp/p", instance_url="", started_at=1.0
        ),
    )
    monkeypatch.setattr(window, "_is_pid_alive", lambda pid: False)

    assert window.find_window(auth) is None


def test_a_live_pid_with_a_dead_port_is_not_a_live_window(monkeypatch):
    state = window.WindowState(
        pid=1, port=9333, profile_dir="/tmp/p", instance_url="", started_at=1.0
    )
    monkeypatch.setattr(window, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(window, "_cdp_responds", lambda port, timeout_s=1.0: False)

    assert window.is_window_alive(state) is False


# ---------------------------------------------------------------------------
# window.py — liveness reads a tab, not just a pid and a port
#
# Closing the last window does not quit Chromium on macOS: the process stays up
# and the CDP port keeps answering, so pid+port reported a window that had
# nowhere to look as reusable. Measured on this machine — three such processes
# resident, /json/version answering, /json/list empty.
# ---------------------------------------------------------------------------


def _json_endpoint(payload, status=200):
    """Stand in for urlopen(), which window.py uses as a context manager."""

    class _Response:
        def __init__(self):
            self.status = status

        def read(self):
            return json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _open(url, timeout=None):
        return _Response()

    return _open


def _running(monkeypatch, pages):
    """A window whose pid and port are fine; `pages` is what /json/list says."""
    monkeypatch.setattr(window, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(window, "_cdp_responds", lambda port, timeout_s=1.0: True)
    monkeypatch.setattr(window, "_cdp_page_count", lambda port, timeout_s=1.0: pages)
    return window.WindowState(
        pid=1, port=9333, profile_dir="/tmp/p", instance_url="", started_at=1.0
    )


def test_a_window_with_no_tabs_left_is_not_reusable(monkeypatch):
    state = _running(monkeypatch, 0)

    liveness = window.window_liveness(state)
    assert (liveness.process, liveness.port, liveness.pages) == (True, True, 0)
    assert liveness.reusable is False
    assert "no tabs" in liveness.reason
    assert window.is_window_alive(state) is False


def test_a_window_that_cannot_report_its_tabs_is_not_reusable(monkeypatch):
    # `None` is "the question did not get through", NOT "there is nothing".
    # Failing toward a spare window is recoverable; attaching to a dead one is
    # not (CLAUDE.md rule 5).
    state = _running(monkeypatch, None)

    liveness = window.window_liveness(state)
    assert liveness.pages is None
    assert liveness.reusable is False
    assert "did not report" in liveness.reason


def test_a_window_with_a_tab_is_reusable(monkeypatch):
    state = _running(monkeypatch, 2)

    liveness = window.window_liveness(state)
    assert liveness.reusable is True
    assert window.is_window_alive(state) is True


def test_the_tab_count_ignores_devtools_and_non_page_targets(monkeypatch):
    targets = [
        {"type": "page", "url": "https://dev.example.com/nav_to.do"},
        {"type": "page", "url": "devtools://devtools/bundled/inspector.html"},
        {"type": "service_worker", "url": "https://dev.example.com/sw.js"},
        {"type": "background_page", "url": "chrome-extension://abc/bg.html"},
    ]
    monkeypatch.setattr(window.urllib.request, "urlopen", _json_endpoint(targets))

    assert window._cdp_page_count(9333) == 1


def test_an_unreadable_target_list_is_none_not_zero(monkeypatch):
    def _boom(url, timeout=None):
        raise OSError("connection reset")

    monkeypatch.setattr(window.urllib.request, "urlopen", _boom)

    assert window._cdp_page_count(9333) is None


def test_a_tabless_window_is_retired_instead_of_stranded(auth, monkeypatch):
    # Dropping the state file alone would leave the process unreachable AND
    # un-reapable — resident until reboot. It is killed only on a CONFIRMED
    # empty tab list.
    window.write_window_state(
        auth,
        window.WindowState(
            pid=4242, port=9333, profile_dir="/tmp/p", instance_url="", started_at=1.0
        ),
    )
    _running(monkeypatch, 0)
    killed = []
    monkeypatch.setattr(window, "terminate_pid", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(window, "check_launch_allowed", lambda path: None)
    monkeypatch.setattr(window, "record_launch", lambda path: None)
    fresh = window.WindowState(
        pid=77, port=9444, profile_dir="/tmp/p2", instance_url="", started_at=2.0
    )
    monkeypatch.setattr(window, "launch_window", lambda am, **kw: fresh)

    state, opened = window.ensure_window(auth)

    assert (state.pid, opened) == (77, True)
    assert killed == [4242]


def test_a_window_that_cannot_report_its_tabs_is_never_killed(auth, monkeypatch):
    # Same path, unread signal: a new window is opened, but nobody else's
    # browser gets terminated on a question that never got an answer.
    window.write_window_state(
        auth,
        window.WindowState(
            pid=4242, port=9333, profile_dir="/tmp/p", instance_url="", started_at=1.0
        ),
    )
    _running(monkeypatch, None)
    killed = []
    monkeypatch.setattr(window, "terminate_pid", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(window, "check_launch_allowed", lambda path: None)
    monkeypatch.setattr(window, "record_launch", lambda path: None)
    monkeypatch.setattr(
        window,
        "launch_window",
        lambda am, **kw: window.WindowState(
            pid=77, port=9444, profile_dir="/tmp/p2", instance_url="", started_at=2.0
        ),
    )

    _, opened = window.ensure_window(auth)

    assert opened is True
    assert killed == []


# ---------------------------------------------------------------------------
# capture.py — picking the right tab
# ---------------------------------------------------------------------------


def test_the_tab_on_the_instance_wins_over_an_unrelated_one():
    pages = [
        SimpleNamespace(url="https://news.example.org/"),
        SimpleNamespace(url="https://dev.example.com/sp?id=my_page"),
    ]

    assert _instance_page(pages, "dev.example.com") is pages[1]


def test_devtools_tabs_are_never_selected():
    pages = [SimpleNamespace(url="devtools://devtools/bundled/x.html")]

    assert _instance_page(pages, "dev.example.com") is None


def test_with_no_instance_tab_the_first_real_tab_is_used():
    pages = [
        SimpleNamespace(url="devtools://devtools/x"),
        SimpleNamespace(url="about:blank"),
    ]

    assert _instance_page(pages, "dev.example.com") is pages[1]


# ---------------------------------------------------------------------------
# badge.py / probe.py — identity on screen, collector in the page
# ---------------------------------------------------------------------------


def test_the_badge_names_the_profile_so_two_windows_are_distinguishable():
    # NOT the address: the address bar sits directly above the badge, so
    # repeating it spends the whole label on the one fact already on screen.
    assert badge_label("dev") == "MCP DEBUG \u00b7 dev"
    assert "https://" not in badge_init_script("dev")


def test_a_profile_always_draws_the_same_colour():
    """Colour identifies a window across sessions, so it cannot wobble."""
    assert badge.badge_accent("dev") == badge.badge_accent("dev")
    assert badge.badge_accent("DEV") == badge.badge_accent(" dev ")
    assert badge.badge_accent("dev") in badge._PALETTE


def test_names_the_old_keyword_table_could_not_see_get_their_own_colours():
    """The reason the table went: profile names are whatever a person chose.

    Every unrecognized name used to collapse onto one fallback blue, which is
    the badge's own question — "which window is this?" — left unanswered for
    the normal case.
    """
    custom = ["yoko-main", "customer-a", "sandbox2", "aaa", "bbb", "ccc"]
    colours = {name: badge.badge_accent(name) for name in custom}

    assert len(set(colours.values())) > 1, "custom names must not share one colour"


def test_the_meaning_is_in_the_words_not_the_colour():
    """Nothing is reserved, so the name itself has to be on screen — it is.

    A window called prod says so in text whatever colour it happened to draw,
    which is why dropping the reserved red cost nothing.
    """
    script = badge_init_script("prod")

    # The name is resolved in the page (see the instance tests below), so what
    # has to be present is the machinery that writes it into the pill.
    assert "const PROFILE_NAME" in script
    assert "nameEl.textContent = PROFILE_NAME" in script
    assert badge.badge_accent("prod") in script


# ---------------------------------------------------------------------------
# badge.py — WHICH instance. Read in the page, never from the active alias.
# ---------------------------------------------------------------------------


def test_the_instance_alias_comes_from_the_config_not_the_active_env(monkeypatch):
    """The bug: a prod window drew 'dev'.

    ``profile_label`` accepted a config it never looked at and returned the
    process-wide active alias, so a call routed to another instance opened a
    window there and labelled it with the ACTIVE instance's name — the precise
    wrong-instance mistake the badge exists to prevent.
    """
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps(
            {
                "dev": {"url": "https://dev.example.com"},
                "prod": {"url": "https://prod.example.com"},
            }
        ),
    )
    monkeypatch.setenv("SERVICENOW_ACTIVE_INSTANCE", "dev")

    prod_config = SimpleNamespace(instance_url="https://prod.example.com")

    assert badge.profile_label(prod_config) == "prod"


def test_a_single_instance_profile_still_says_default(monkeypatch):
    """No aliases configured means the account carries the identity, as before."""
    monkeypatch.delenv("SERVICENOW_INSTANCE_CONFIG", raising=False)
    monkeypatch.delenv("SERVICENOW_ACTIVE_INSTANCE", raising=False)

    config = SimpleNamespace(instance_url="https://only.example.com")

    assert badge.profile_label(config) == "default"


def test_instance_aliases_are_keyed_by_host(monkeypatch):
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps({"dev": {"url": "https://dev.example.com/"}, "t": {"url": "test.example.com"}}),
    )

    assert badge.instance_labels() == {"dev.example.com": "dev", "test.example.com": "t"}


def test_unreadable_instance_config_labels_nothing_rather_than_raising():
    """A label never takes the window down, and never invents a name either."""
    assert badge.instance_labels("{not json") == {}
    assert badge.instance_labels("") == {}


def test_the_badge_resolves_its_instance_from_the_page_not_from_python(monkeypatch):
    """One window may hold tabs on two instances; a baked-in name fits one.

    The map goes into the script and the lookup happens against
    ``location.hostname``, so the same script labels each tab correctly.
    """
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps(
            {
                "dev": {"url": "https://dev.example.com"},
                "prod": {"url": "https://prod.example.com"},
            }
        ),
    )

    script = badge_init_script("prod")

    assert "location.hostname" in script
    assert '"dev.example.com": "dev"' in script
    assert '"prod.example.com": "prod"' in script
    # Still no address on the badge — the address bar sits right above it.
    assert "https://" not in script


def test_an_unknown_host_is_left_unnamed_rather_than_given_the_fallback(monkeypatch):
    """A wrong label is worse than no label on the thing that answers 'which one'."""
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG", json.dumps({"dev": {"url": "https://dev.example.com"}})
    )

    script = badge_init_script("dev")

    # Known host wins; otherwise the fallback is used ONLY when nothing is
    # configured to compare against.
    assert "Object.keys(KNOWN_INSTANCES).length ? '' : FALLBACK_NAME" in script


def test_the_colour_identifies_the_INSTANCE_now_not_the_window(monkeypatch):
    """It used to identify the window, and that was right while a window was one
    instance. v1.24.7 put every instance in one window as a tab, so every tab
    wore one colour: the channel carried nothing, while dev-or-prod was left to
    reading text.
    """
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps(
            {"dev": {"url": "https://dev.example.com"}, "test": {"url": "https://test.example.com"}}
        ),
    )

    script = badge_init_script("dev", window_id="/cache/debug_profile_alice")

    # A recognised environment name is coloured by what it MEANS (v1.24.29):
    # the hash had given prod a calm fuchsia and dev an alarm red, so the
    # loudest badge on screen belonged to the safest window.
    assert badge.env_accent("dev") in script
    assert badge.env_accent("test") in script
    assert badge.env_accent("dev") != badge.env_accent("test")


def test_production_is_the_loud_one_and_dev_is_the_calm_one(monkeypatch):
    """Severity has to point the same way a person expects, or it misleads."""
    assert badge.env_accent("prod") == "#ff4d4f"
    assert badge.env_accent("dev") == "#60a5fa"
    assert badge.env_accent("prod") != badge.env_accent("test") != badge.env_accent("dev")
    # An unconfigured name still gets a colour — the keyword table this replaced
    # gave every custom profile one shared blue, which answered nothing.
    assert badge.env_accent("some-customer-sandbox-7") is None
    assert badge.badge_accent("some-customer-sandbox-7") in badge._PALETTE


def test_no_instance_colour_can_be_mistaken_for_the_impersonation_warning():
    """The bug that started this: `dev` hashed to #ffd666, amber to any eye.

    #ffc53d means "this window is acting as somebody else". While the accent
    identified the WINDOW nothing could collide with it by meaning; once it
    identified the INSTANCE, a dev tab wore the warning colour permanently and
    the warning stopped being able to warn.
    """

    def rgb(value):
        value = value.lstrip("#")
        return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))

    def distance(a, b):
        return sum((x - y) ** 2 for x, y in zip(rgb(a), rgb(b), strict=False)) ** 0.5

    for colour in list(badge._PALETTE) + list(badge._ENV_ACCENTS.values()):
        assert distance(colour, badge.IMPERSONATING_COLOUR) > 60, (
            f"{colour} is too close to the impersonation amber "
            f"{badge.IMPERSONATING_COLOUR} to be told apart on an 11px chip"
        )


def test_the_badge_is_a_flat_chip_not_frosted_glass():
    """It sat over live UI as a translucent blur, so it smeared whatever was
    under it into itself — the one thing on screen that must be unambiguous."""
    script = badge_init_script("dev", window_id="/cache/debug_profile_alice")
    assert "backdrop-filter" not in script
    assert "blur(" not in script
    assert "background:#151517" in script
    # No drop shadow either. A shadow under the pill reads as a second, softer
    # edge — the exact look of the doubled badge below, on the one element whose
    # whole job is being unambiguous at a glance. The dot keeps its ring: that
    # is the environment signal, not decoration.
    wrap, _, dot = script.partition("const dot = document.createElement")
    assert "box-shadow" not in wrap
    assert "box-shadow:0 0 0 2px" in dot


def test_the_window_colour_survives_as_the_fallback_for_an_unknown_host():
    """Colourless is not an improvement on coloured by the wrong axis."""
    script = badge_init_script("dev", window_id="/cache/debug_profile_alice")

    assert "const WINDOW_ACCENT = '" in script
    assert badge.badge_accent("/cache/debug_profile_alice") in script


def test_with_no_registry_the_window_still_colours_two_windows_apart(monkeypatch):
    """Nothing to resolve per host leaves the old axis, which still answers something."""
    monkeypatch.delenv("SERVICENOW_INSTANCE_CONFIG", raising=False)

    same_label_two_windows = {
        badge_init_script("prod", window_id="/cache/debug_profile_alice"),
        badge_init_script("prod", window_id="/cache/debug_profile_bob"),
    }

    assert len(same_label_two_windows) == 2


def test_the_profile_name_is_the_part_that_carries_the_colour():
    """ "MCP DEBUG" is identical on every window; colouring it answers nothing."""
    script = badge_init_script("dev")

    assert "nameEl.style.cssText" in script
    assert "'color:' + ACCENT" in script
    # The constant half is dimmed rather than tinted, so the name wins the glance.
    assert "text.style.cssText = 'color:rgba(233,233,236,.5)" in script


def test_the_signed_in_user_is_read_in_the_page_not_baked_in():
    # The window has its own session; a name captured when the script was
    # built would go stale the moment someone impersonates.
    script = badge_init_script("dev")

    assert "g_user.userName" in script
    assert "trackUser" in script


def test_the_badge_looks_into_frames_for_the_user():
    # Measured live: the Next Experience shell (/now/nav/ui/...) exposes g_ck but
    # no user at all — the classic UI it wraps sits in an iframe inside a shadow
    # root, and g_user is in there. Reading only this document showed a blank
    # user on every Next Experience page.
    script = badge_init_script("dev")

    assert "el.tagName === 'IFRAME'" in script
    assert "el.contentWindow" in script
    assert "el.shadowRoot && walk(el.shadowRoot, depth + 1)" in script


def test_the_badge_mounts_in_the_top_document_only():
    # add_init_script runs in EVERY frame, and the `window[HOST_ID]` guard is
    # per-window — so a classic form (top document + gsft_main) drew two pills,
    # each position:fixed in its own viewport, a few pixels apart in the same
    # corner. On screen that is one badge with a doubled edge.
    script = badge_init_script("dev")

    assert "window.top !== window.self" in script
    # The frame copy was never what read the session: the resolver walks DOWN
    # into frames from the top document (test above), so leaving frames alone
    # costs the badge nothing.
    assert "el.contentWindow" in script


def test_the_user_watch_slows_down_rather_than_stopping():
    # It used to stop on the first name, because an impersonation reloads the
    # page and re-runs this script. That is false on Next Experience: the shell
    # survives and only the inner frame navigates, so the badge would have gone
    # on naming the account after the session had become somebody else.
    script = badge_init_script("dev")

    assert "if (shown) { setTimeout(tick, 2000); return; }" in script
    assert "if (user && user !== shown)" in script


def test_the_resolved_frame_is_remembered_so_the_watch_stays_cheap():
    script = badge_init_script("dev")

    assert "userSource" in script
    assert "userSource ? readFrom(userSource) : ''" in script


def test_the_badge_claims_its_slot_before_it_can_be_deferred():
    """The guard has to be armed before the DOMContentLoaded branch, not after.

    `add_init_script` is re-registered on every attach, so a document runs as
    many copies of this script as there have been attaches. Arming the guard on
    the last line of mount() only works while mount() runs synchronously: with
    `documentElement` absent every copy took the deferred branch, every listener
    fired, and every one of them mounted — two attaches, two pills.
    """
    script = badge_init_script("dev")

    claim = script.index("window[HOST_ID] = { pending: true }")
    deferred = script.index("'DOMContentLoaded', attempt")
    assert claim < deferred, "the slot must be claimed before mounting can be deferred"
    # And a mount that throws must hand the slot back, or the badge is silent
    # for the rest of the window's life.
    assert "delete window[HOST_ID]" in script


def test_the_badge_removes_a_badge_that_is_already_in_the_document():
    """The window guard cannot see a copy left by another execution context."""
    script = badge_init_script("dev")

    assert "querySelectorAll('[data-sn-mcp-badge]')" in script
    assert script.index("querySelectorAll('[data-sn-mcp-badge]')") < script.index(
        "root.appendChild(host)"
    )


def test_the_badge_lives_in_a_closed_shadow_root_so_page_css_cannot_reach_it():
    script = badge_init_script("dev")

    assert "attachShadow({ mode: 'closed' })" in script
    assert "position:fixed" in script
    # The pill itself takes clicks — that is the collapse control. It is the
    # only part of the overlay that does, and it sits in the corner.
    assert "pointer-events:auto" in script
    assert "cursor:pointer" in script


def test_the_badge_can_be_hidden_for_screenshots():
    assert "'none'" in hide_badge_script()


def test_the_probe_is_idempotent_so_re_injection_is_safe():
    # A second injection never installs a second set of hooks; it only re-arms
    # the message observer when the Window now holds a different document
    # (behaviour pinned in a real browser: tests/test_probe_frames_chromium.py).
    guard = PROBE_SCRIPT.split("if (window[G]) {", 1)[1].split("}\n", 2)
    assert "window[G].rearm(false)" in guard[0] + guard[1]
    assert "return;" in guard[1]


def test_the_probe_caps_its_own_buffer_in_the_page():
    # Trimming at the source is what stops a runaway error loop from becoming a
    # payload this process has to receive and parse.
    assert "events.length > MAX" in PROBE_SCRIPT


def test_the_probe_records_a_payload_hash_not_the_payload():
    assert "hash(text)" in PROBE_SCRIPT
    assert "text.slice(0, HEAD)" in PROBE_SCRIPT


def test_drain_reads_only_events_after_the_high_water_mark():
    # An explicit mark is a plain number, and reaches either probe version as
    # itself — see test_an_explicit_mark_reaches_an_older_probe_intact.
    assert "12 : 12" in drain_script(12)
    assert PROBE_GLOBAL in drain_script(0)


# ---------------------------------------------------------------------------
# session.py — window identity vs API identity
# ---------------------------------------------------------------------------


def test_a_different_user_in_the_window_is_reported_as_a_note_not_a_failure():
    described = describe_window_user({"user": "bob", "source": "g_user"}, "alice")

    assert described["window_user"] == "bob"
    assert "not what the" in described["note"]


def test_the_same_user_produces_no_note():
    described = describe_window_user({"user": "Alice", "source": "g_user"}, "alice")

    assert "note" not in described


def test_an_unreadable_user_is_reported_as_unknown():
    described = describe_window_user(None, "alice")

    assert described["window_user"] is None


# ---------------------------------------------------------------------------
# tools — the side-effect asymmetry
# ---------------------------------------------------------------------------


def test_inspect_reports_no_window_instead_of_opening_one(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("inspect must never launch a window")

    monkeypatch.setattr(tools, "find_window", lambda auth_manager: None)
    monkeypatch.setattr(tools, "ensure_window", _explode)

    result = tools.inspect_debug_window(MagicMock(), MagicMock(), tools.InspectDebugWindowParams())

    assert result["success"] is False
    assert result["window_open"] is False
    assert "open_debug_window" in result["error"]


def test_inspect_rejects_an_unknown_screenshot_mode():
    result = tools.inspect_debug_window(
        MagicMock(), MagicMock(), tools.InspectDebugWindowParams(screenshot="pdf")
    )

    assert result["success"] is False
    assert "viewport" in result["error"]


def test_a_true_or_false_screenshot_reads_as_viewport_or_none():
    # Real use sent screenshot='true' three times and got an error each time.
    assert tools._screenshot_mode("true") == "viewport"
    assert tools._screenshot_mode("False") == "none"
    assert tools._screenshot_mode("full") == "full" and tools._screenshot_mode("pdf") == "pdf"


def test_element_screenshot_requires_a_selector():
    result = tools.inspect_debug_window(
        MagicMock(), MagicMock(), tools.InspectDebugWindowParams(screenshot="element")
    )

    assert result["success"] is False
    assert "selector" in result["error"]


@pytest.fixture(autouse=True)
def _window_answers_by_default(monkeypatch):
    """Reused windows answer unless a test says otherwise — no real CDP probe."""
    monkeypatch.setattr(tools, "window_answers", lambda state: True)


def _reused_state():
    return window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )


def _open_with(monkeypatch, *, answers, busy=(), ack=False):
    state = _reused_state()
    fresh = window.WindowState(
        pid=9, port=3, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=1.0
    )
    calls = {"ensure": 0, "stopped": []}

    def _ensure(auth_manager, **kw):
        calls["ensure"] += 1
        return (state, False) if calls["ensure"] == 1 else (fresh, True)

    monkeypatch.setattr(tools, "ensure_window", _ensure)
    monkeypatch.setattr(tools, "window_answers", lambda s: answers)
    monkeypatch.setattr(tools, "stop_window", lambda a, state: calls["stopped"].append(state.pid))
    monkeypatch.setattr(tools.tab_owner, "busy_others_anywhere", lambda path: list(busy))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(shared_window_ack=ack),
    )
    return result, calls


def test_a_frozen_window_is_restarted_in_place_not_joined_by_another(monkeypatch):
    result, calls = _open_with(monkeypatch, answers=False)

    assert calls["stopped"] == [1] and calls["ensure"] == 2
    assert result["success"] is True and result["restarted"]["old_pid"] == 1
    assert "same profile" in result["restarted"]["reason"]


def test_a_frozen_window_someone_else_is_using_is_not_killed_without_asking(monkeypatch):
    result, calls = _open_with(monkeypatch, answers=False, busy=[{"pid": 7, "host": "x"}])

    assert result["success"] is False and result["window_frozen"] is True
    assert calls["stopped"] == [] and "shared_window_ack=true" in result["error"]


def test_the_user_can_approve_restarting_a_shared_frozen_window(monkeypatch):
    result, calls = _open_with(monkeypatch, answers=False, busy=[{"pid": 7}], ack=True)

    assert calls["stopped"] == [1] and result["restarted"]


@pytest.mark.parametrize("answers", [True, None])
def test_an_answering_or_unasked_window_is_never_restarted(monkeypatch, answers):
    """None is "could not ask" — never read as frozen."""
    result, calls = _open_with(monkeypatch, answers=answers)

    assert calls["stopped"] == [] and calls["ensure"] == 1 and "restarted" not in result


@pytest.mark.parametrize(
    "probes, expected",
    [([False, False], False), ([False, True], True), ([None], None), ([True], True)],
)
def test_frozen_takes_two_misses_in_a_row(monkeypatch, probes, expected):
    from servicenow_mcp.browser import health

    answers = iter(probes)
    monkeypatch.setattr(health, "_probe_once", lambda state: next(answers))

    assert health.window_answers(_reused_state()) is expected


def test_open_reports_reuse_rather_than_opening_a_second_window(monkeypatch):
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(),
    )

    assert result["opened"] is False
    assert result["reused"] is True
    assert result["instance_target"] == "dev.example.com"


def test_opening_arms_the_collector_before_the_user_clicks_anything(monkeypatch):
    # The submit that causes a double-save happens before the first inspect.
    # If arming waited for that inspect, the evidence would never be recorded.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    armed_calls = []
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(
        tools, "arm", lambda state, profile, **kw: armed_calls.append(profile) or {"armed": True}
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=my_page"),
    )

    assert armed_calls == ["default"]
    assert result["recording"] is True


def test_open_reports_the_landed_url_and_user_without_a_follow_up_inspect(monkeypatch):
    # Measured pattern: every open was followed by an inspect whose only job
    # was "did it land, and as whom?". The arm attach already holds the page,
    # so the open answers both itself.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(
        tools,
        "arm",
        lambda state, **kw: {
            "armed": True,
            "url": "https://dev.example.com/sp?id=my_page",
            "user": {"user": "alice", "source": "g_user"},
        },
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=my_page"),
    )

    assert result["url"] == "https://dev.example.com/sp?id=my_page"
    assert result["window_user"] == "alice"


def test_open_never_reports_a_user_read_before_a_login_that_then_landed(monkeypatch):
    # The user was read at arm time; if auto_login SUBMITTED afterwards, that
    # read describes the session the login just replaced — a stale claim about
    # a server fact. Say nothing rather than the wrong thing.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(
        tools,
        "arm",
        lambda state, **kw: {
            "armed": True,
            "url": "https://dev.example.com/login.do",
            "user": None,
        },
    )
    monkeypatch.setattr(tools, "saved_credentials", lambda config: ("alice", "pw"))
    monkeypatch.setattr(tools, "window_login_path", lambda auth_manager: "/tmp/l.json")
    monkeypatch.setattr(
        tools, "auto_login", lambda *a, **kw: {"status": "submitted", "user": "alice"}
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(),
    )

    assert "window_user" not in result
    assert result["auto_login"] == "submitted"


def test_a_window_with_no_tab_reports_that_it_is_not_recording(monkeypatch):
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": False, "reason": "no open tab"})

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(),
    )

    assert result["recording"] is False
    assert "no open tab" in result["recording_note"]


def test_open_refuses_to_discard_unsaved_input_by_default(monkeypatch):
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda auth_manager: "/tmp/h.json")
    monkeypatch.setattr(
        tools,
        "navigate",
        lambda state, url, profile, allow_discard, new_tab, **kw: {
            "navigated": False,
            "url": "https://dev.example.com/form",
            "blocked_by_unsaved_input": ["short_description"],
            "input_basis": "typed",
        },
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=other"),
    )

    assert result["navigated"] is False
    assert result["blocked_by_unsaved_input"] == ["short_description"]
    assert "new_tab=true" in result["hint"]
    assert "discard_unsaved_input=true" in result["hint"]


def test_a_launch_budget_refusal_surfaces_as_an_error_not_an_exception(monkeypatch):
    def _refuse(auth_manager, **kwargs):
        raise launch_budget.LaunchBudgetExceeded("too many windows")

    monkeypatch.setattr(tools, "ensure_window", _refuse)

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(),
    )

    assert result["success"] is False
    assert "too many windows" in result["error"]


def test_relative_urls_resolve_against_the_instance():
    resolved = tools._resolve_url(
        SimpleNamespace(instance_url="https://dev.example.com/"), "/sp?id=x"
    )

    assert resolved == "https://dev.example.com/sp?id=x"


def test_absolute_urls_are_left_alone():
    resolved = tools._resolve_url(
        SimpleNamespace(instance_url="https://dev.example.com"), "https://other.test/x"
    )

    assert resolved == "https://other.test/x"


# ---------------------------------------------------------------------------
# Fake DOM — enough of Playwright's surface for login.py and actions.py
# ---------------------------------------------------------------------------


class FakeLocator:
    """Understands the comma unions login.py builds out of the selector tuples."""

    def __init__(self, target, selector):
        self.target = target
        # Everything `known` here is visible, so the visibility filter narrows nothing.
        self.selector = selector.removesuffix(" >> visible=true")

    def _matches(self):
        return [
            part.strip() for part in self.selector.split(",") if part.strip() in self.target.known
        ]

    def count(self):
        return len(self._matches())

    @property
    def first(self):
        return self

    def _record(self, name, *args):
        if self.selector in self.target.unactionable:
            raise RuntimeError(f"element for {self.selector} is not actionable")
        self.target.calls.append((name, self.selector, *args))

    def click(self, timeout=None):
        self._record("click")

    def dblclick(self, timeout=None):
        self._record("dblclick")

    def fill(self, value, timeout=None):
        self._record("fill", value)

    def select_option(self, value, timeout=None):
        self._record("select", value)

    def check(self, timeout=None):
        self._record("check")

    def uncheck(self, timeout=None):
        self._record("uncheck")

    def hover(self, timeout=None):
        self._record("hover")

    def press(self, key, timeout=None):
        self._record("press", key)

    def scroll_into_view_if_needed(self, timeout=None):
        self._record("scroll_to")

    def is_enabled(self):
        return self.selector not in self.target.disabled

    def bounding_box(self):
        if self.selector in self.target.boxes:
            return self.target.boxes[self.selector]
        return {"x": 0, "y": 0, "width": 10, "height": 10}


class FakeTextHit:
    def __init__(self, text, tag, enabled, attrs=None):
        self.text, self.tag, self.enabled = text, tag, enabled
        self.attrs = attrs or {}

    def get_attribute(self, name, timeout=None):
        return self.attrs.get(name)

    def is_visible(self):
        return True

    def inner_text(self, timeout=None):
        return self.text

    def evaluate(self, _js):
        return self.tag

    def is_enabled(self):
        return self.enabled


class FakeTextHits:
    def __init__(self, hits):
        self.hits = hits

    def count(self):
        return len(self.hits)

    def nth(self, i):
        return FakeTextHit(*self.hits[i])


class FakeTarget:
    """A page or a frame. `known` is what exists in this document."""

    def __init__(
        self,
        known=(),
        url="https://dev.example.com/login.do",
        unactionable=(),
        disabled=(),
        texts=(),
    ):
        self.known = set(known)
        self.url = url
        self.calls = []
        self.unactionable = set(unactionable)
        self.disabled = set(disabled)
        self.boxes = {}
        # (text, tag, enabled, {attr: value}) — reachable only by attribute
        self.labelled = []
        # (visible text, tag, enabled) — what get_by_text can find
        self.texts = list(texts)

    def locator(self, selector):
        if '*="' in selector and selector.endswith(" i]"):
            # near_matches' label-attribute probe: icon buttons named only by an attribute
            needle = selector.split('*="', 1)[1].split('"', 1)[0].lower()
            return FakeTextHits(
                [h for h in self.labelled if any(needle in v.lower() for v in h[3].values())]
            )
        return FakeLocator(self, selector)

    def get_by_text(self, probe):
        return FakeTextHits([t for t in self.texts if probe.lower() in t[0].lower()])

    # Page-level convenience methods, which auth/_browser_dom.py uses directly.
    def fill(self, selector, value):
        if selector not in self.known:
            raise RuntimeError("no such field")
        self.calls.append(("fill", selector, value))

    def click(self, selector):
        if selector not in self.known:
            raise RuntimeError("no such button")
        self.calls.append(("click", selector))


class FakeMouse:
    def __init__(self):
        self.events = []

    def move(self, x, y, steps=1):
        self.events.append(("move", x, y, steps))

    def down(self):
        self.events.append(("down",))

    def up(self):
        self.events.append(("up",))


class FakeKeyboard:
    def __init__(self):
        self.pressed = []

    def press(self, key):
        self.pressed.append(key)


class FakePage(FakeTarget):
    def __init__(self, known=(), frames=(), url="https://dev.example.com/login.do", **kwargs):
        super().__init__(known=known, url=url, **kwargs)
        self._frames = list(frames)
        self.keyboard = FakeKeyboard()
        self.mouse = FakeMouse()
        self.waited_for = []

    @property
    def main_frame(self):
        return self

    @property
    def frames(self):
        return [self] + self._frames

    def wait_for_selector(self, selector, timeout=None, state=None):
        self.waited_for.append(selector)
        if FakeLocator(self, selector).count():
            return object()
        raise RuntimeError("timeout waiting for selector")

    def wait_for_load_state(self, state=None, timeout=None):
        return None

    def evaluate(self, script):
        return self.url if "location.href" in script else 1


# ---------------------------------------------------------------------------
# login.py — credentials, the one-attempt claim, filling
# ---------------------------------------------------------------------------


def _config(browser=None, basic=None):
    return SimpleNamespace(auth=SimpleNamespace(browser=browser, basic=basic))


def test_browser_credentials_win_over_basic():
    config = _config(
        browser=SimpleNamespace(username="alice", password="b-secret"),
        basic=SimpleNamespace(username="bob", password="a-secret"),
    )

    assert login.saved_credentials(config) == ("alice", "b-secret")


def test_basic_credentials_are_used_when_browser_has_none():
    config = _config(
        browser=SimpleNamespace(username=None, password=None),
        basic=SimpleNamespace(username="bob", password="a-secret"),
    )

    assert login.saved_credentials(config) == ("bob", "a-secret")


def test_half_a_credential_is_not_a_credential():
    # Filling a username and submitting nothing useful is worse than not trying.
    config = _config(browser=SimpleNamespace(username="alice", password=None))

    assert login.saved_credentials(config) is None


def test_an_oauth_profile_has_nothing_to_fill():
    assert login.saved_credentials(SimpleNamespace(auth=SimpleNamespace())) is None
    assert login.saved_credentials(SimpleNamespace()) is None


def _state(started_at=100.0):
    return window.WindowState(
        pid=1,
        port=2,
        profile_dir="/tmp/p",
        instance_url="https://dev.example.com",
        started_at=started_at,
    )


def test_the_attempt_marker_is_keyed_to_the_window_not_the_instance(tmp_path):
    # Reopening the window is how a person retries after fixing a typo, so a
    # NEW window must get a fresh attempt even though the file still exists.
    path = str(tmp_path / "login.json")
    first = _state(started_at=100.0)
    login.record_attempt(path, first)

    assert login.already_attempted(path, first) is True
    assert login.already_attempted(path, _state(started_at=200.0)) is False


def test_a_missing_or_corrupt_marker_means_no_attempt_has_been_spent(tmp_path):
    path = str(tmp_path / "login.json")
    assert login.already_attempted(path, _state()) is False

    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    assert login.already_attempted(path, _state()) is False


def test_auto_login_without_credentials_never_touches_the_browser(monkeypatch):
    def _explode():
        raise AssertionError("Playwright must not be required with nothing to fill")

    monkeypatch.setattr(login, "require_playwright", _explode)

    assert login.auto_login(_state(), credentials=None, marker_path="/tmp/x")["status"] == (
        "no_credentials"
    )


def test_a_spent_window_does_not_get_a_second_attempt(tmp_path, monkeypatch):
    # The lockout guard: a wrong password retried on every open is how an
    # account gets locked, and the retry could not succeed anyway.
    path = str(tmp_path / "login.json")
    login.record_attempt(path, _state())
    monkeypatch.setattr(
        login,
        "require_playwright",
        lambda: (_ for _ in ()).throw(AssertionError("must not attach")),
    )

    result = login.auto_login(_state(), credentials=("alice", "s"), marker_path=path)

    assert result["status"] == "already_attempted"


def test_a_login_form_inside_an_iframe_is_still_found():
    frame = FakeTarget(known=["input#user_password"])
    page = FakePage(known=[], frames=[frame])

    assert login._wait_for_login_form(page) is True


def test_a_signed_in_page_is_not_a_login_page():
    page = FakePage(known=["#header"], url="https://dev.example.com/sp")

    assert login._wait_for_login_form(page) is False


def test_filling_submits_with_the_login_button_when_there_is_one():
    page = FakePage(known=["input#user_name", "input#user_password", "button#sysverb_login"])

    outcome = login._fill_and_submit(page, "alice", "s3cret")

    assert outcome == {"filled": True, "submitted": True, "via": "click button#sysverb_login"}
    assert ("fill", "input#user_name", "alice") in page.calls
    assert ("click", "button#sysverb_login") in page.calls


def test_a_form_with_no_recognizable_button_is_submitted_with_enter():
    page = FakePage(known=["input#user_name", "input#user_password"])

    outcome = login._fill_and_submit(page, "alice", "s3cret")

    assert outcome["submitted"] is True
    assert outcome["via"] == "Enter"
    assert ("press", "input#user_password", "Enter") in page.calls


def test_an_sso_form_in_a_frame_is_filled_in_that_frame():
    frame = FakeTarget(
        known=["input[name='loginfmt']", "input[type='password']", "input#idSIButton9"]
    )
    page = FakePage(known=["#chrome"], frames=[frame])

    outcome = login._fill_and_submit(page, "alice", "s3cret")

    assert outcome["filled"] is True
    assert ("fill", "input[name='loginfmt']", "alice") in frame.calls
    assert page.calls == []


def test_an_unrecognized_form_reports_that_rather_than_claiming_success():
    page = FakePage(known=["#nothing_familiar"])

    assert login._fill_and_submit(page, "alice", "s")["filled"] is False


def test_the_submitted_message_hands_mfa_to_the_user():
    note = login.describe({"status": "submitted", "user": "alice"})

    assert "alice" in note
    assert "MFA" in note


def test_the_already_attempted_message_says_how_to_retry():
    note = login.describe({"status": "already_attempted"})

    assert "close the window" in note.lower()


def test_nothing_is_said_when_there_was_nothing_to_fill():
    """An OAuth or API-key profile has no password. That is not a finding."""
    assert login.describe({"status": "no_credentials"}) is None


def test_no_password_field_says_not_visible_yet_rather_than_going_quiet():
    """A cold profile's first launch is slow, and this was silent through it.

    The window came up on a login page with no ``auto_login`` field at all, and
    the missing key read as "it did not need to run" — a lagging source scored
    as a negative answer.
    """
    note = login.describe({"status": "no_login_form"})

    assert note is not None
    assert "had not finished loading" in note
    assert "NOT been spent" in note, "the caller has to know a retry is free"


def test_no_tab_to_look_at_is_also_said(monkeypatch, tmp_path):
    note = login.describe({"status": "no_page"})

    assert note is not None and "no tab" in note


def test_a_quiet_auto_login_status_still_reaches_the_caller(monkeypatch, tmp_path):
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: {"status": "no_login_form"})

    result = tools.open_debug_window(_open_config(), MagicMock(), _open_params())

    assert result["auto_login"] == "no_login_form"


# ---------------------------------------------------------------------------
# login.py — which tab the password may be typed into
# ---------------------------------------------------------------------------

_HOST = "dev.example.com"


def test_the_instance_tab_is_chosen_over_whatever_happens_to_be_first():
    # The window is shared with the person using it, and their tab is routinely
    # the first one. This used to take pages[0] regardless.
    theirs = FakePage(known=["input#user_password"], url="https://intranet.example.org/doc")
    ours = FakePage(known=[], url="https://dev.example.com/navpage.do")

    page, why = login._login_page([theirs, ours], instance_host=_HOST)

    assert page is ours
    assert why == ""


def test_auto_login_never_types_into_a_tab_nobody_here_navigated():
    # The severe version of the bug: a foreign login form filled and submitted
    # with the instance credentials.
    theirs = FakePage(known=["input#user_password"], url="https://intranet.example.org/signin")
    another = FakePage(known=[], url="https://news.example.org/")

    page, why = login._login_page([theirs, another], instance_host=_HOST)

    assert page is None
    assert why == "no_instance_page"


def test_the_tab_we_drove_still_qualifies_after_an_sso_redirect():
    # SSO lands the tab on the IdP's host, so nothing is on the instance host —
    # but it is still our tab, and refusing here would break SSO auto-login.
    theirs = FakePage(known=[], url="https://intranet.example.org/doc")
    ours = FakePage(known=["input#user_password"], url="https://idp.example.org/authorize?x=1")

    page, why = login._login_page(
        [theirs, ours], instance_host=_HOST, driven_url="https://idp.example.org/authorize?x=1"
    )

    assert page is ours
    assert why == ""


def test_a_freshly_launched_window_has_only_the_tab_we_asked_for():
    # The launch case: Chromium got the URL on its command line, so the URL
    # after the redirect was never seen here. One tab means no ambiguity.
    only = FakePage(known=["input#user_password"], url="https://idp.example.org/authorize")

    page, why = login._login_page(
        [only], instance_host=_HOST, driven_url="https://dev.example.com/navpage.do"
    )

    assert page is only
    assert why == ""


def test_one_untouched_foreign_tab_is_still_not_ours():
    # Same single tab, but this call drove nothing — so nothing says it is ours.
    only = FakePage(known=["input#user_password"], url="https://intranet.example.org/signin")

    assert login._login_page([only], instance_host=_HOST) == (None, "no_instance_page")


def test_devtools_tabs_are_not_pages():
    assert login._login_page([FakePage(url="devtools://devtools/x")], instance_host=_HOST) == (
        None,
        "no_page",
    )


# ---------------------------------------------------------------------------
# login.py — the attempt is spent by a REFUSAL, not by a submit
# ---------------------------------------------------------------------------


class _VerdictPage(FakePage):
    """A login page whose form may disappear part-way through the watch.

    ``readings`` is consumed one per poll — True while the password field is
    still standing. ``_credentials_accepted`` reads the document's liveness
    first on every poll, which is where the next reading is applied.
    """

    def __init__(self, readings, readable=True):
        super().__init__(known=["input#user_password"], url="https://dev.example.com/login.do")
        self._readings = list(readings)
        self._standing = True
        self.readable = readable
        self.evaluations = 0

    def evaluate(self, script):
        if not self.readable:
            raise RuntimeError("Target page, context or browser has been closed")
        self.evaluations += 1
        if self._readings:
            self._standing = self._readings.pop(0)
        self.known = {"input#user_password"} if self._standing else set()
        return 1


@pytest.fixture()
def _fast_verdict(monkeypatch):
    monkeypatch.setattr(login, "_VERDICT_POLL_S", 0.0)
    monkeypatch.setattr(login, "CREDENTIAL_VERDICT_S", 0.5)


def test_a_form_that_stays_gone_means_the_credentials_were_not_refused(_fast_verdict):
    # Gone = signed in, or standing at an MFA challenge. Either way the server
    # took the password, and replaying an accepted one cannot lock the account.
    page = _VerdictPage([True, False, False, False, False])

    assert login._credentials_accepted(page) is True


def test_a_form_still_standing_is_a_refusal(_fast_verdict):
    page = _VerdictPage([True])

    assert login._credentials_accepted(page) is False


def test_a_navigation_blip_is_not_an_acceptance(_fast_verdict):
    # A submit navigates, and a page mid-navigation briefly has no fields at
    # all. Reading that single frame as "accepted" would hand the attempt back
    # to a password the instance refused.
    page = _VerdictPage([True, False, True, True, True, True, True, True])

    assert login._credentials_accepted(page) is False


def test_a_page_that_cannot_be_read_proves_nothing(_fast_verdict):
    # _selector_exists answers False for a page it could not read, which looks
    # exactly like "the form is gone". The liveness read is what tells them apart.
    page = _VerdictPage([False], readable=False)

    assert login._credentials_accepted(page) is None


class _NavigatingVerdictPage(_VerdictPage):
    """The submit navigates: the first reads hit a destroyed document."""

    def __init__(self, readings, destroyed_reads):
        super().__init__(readings)
        self.destroyed_reads = destroyed_reads
        self.load_waits = 0

    def evaluate(self, script):
        if self.destroyed_reads:
            self.destroyed_reads -= 1
            raise RuntimeError(
                "Page.evaluate: Execution context was destroyed, "
                "most likely because of a navigation"
            )
        return super().evaluate(script)

    def wait_for_load_state(self, state=None, timeout=None):
        self.load_waits += 1


def test_the_navigation_a_submit_causes_is_not_an_unread_page(_fast_verdict):
    # Measured on PDI: a login that worked came back "unverified" because the
    # first read after the submit landed on the document the submit destroyed.
    page = _NavigatingVerdictPage([False, False, False, False], destroyed_reads=2)

    assert login._credentials_accepted(page) is True
    assert page.load_waits == 2


def test_a_refusal_after_the_navigation_is_still_a_refusal(_fast_verdict):
    # login.do answers a wrong password by navigating back to the form.
    page = _NavigatingVerdictPage([True], destroyed_reads=1)

    assert login._credentials_accepted(page) is False


def test_a_page_that_closes_proves_nothing(_fast_verdict):
    page = _NavigatingVerdictPage([False], destroyed_reads=99)
    page.is_closed = lambda: True

    assert login._credentials_accepted(page) is None
    assert page.load_waits == 0


def test_an_accepted_login_hands_the_attempt_back(tmp_path):
    # The bug this fixes: a window that signed in successfully at 09:00 had no
    # attempt left when its session expired at 14:00, for a login that never
    # failed.
    path = str(tmp_path / "login.json")
    login.record_attempt(path, _state())
    assert login.already_attempted(path, _state()) is True

    login.release_attempt(path)

    assert login.already_attempted(path, _state()) is False


def test_releasing_an_attempt_that_was_never_recorded_is_not_an_error(tmp_path):
    login.release_attempt(str(tmp_path / "nothing.json"))


def test_the_refusal_message_names_the_config_not_the_window(tmp_path):
    note = login.describe({"status": "rejected", "user": "alice"})

    assert "did not accept" in note
    assert "config" in note


def test_an_unreadable_verdict_says_the_attempt_is_held(tmp_path):
    note = login.describe({"status": "unverified", "user": "alice"})

    assert "could not read" in note
    assert "spent" in note


def test_declining_a_foreign_tab_is_said_out_loud():
    # A silent no-op is what let the pages[0] bug go unnoticed.
    note = login.describe({"status": "no_instance_page"})

    assert "other site" in note
    assert "open_debug_window" in note


# ---------------------------------------------------------------------------
# probe.py — credentials never reach the buffer
# ---------------------------------------------------------------------------


def test_the_probe_strips_credentials_in_the_page_before_buffering():
    # The window types a real password into a real form; an IdP that posts it
    # over fetch would otherwise land it in an artifacts file on disk.
    assert "<redacted>" in PROBE_SCRIPT
    assert "password" in PROBE_SCRIPT
    # Redaction happens at the source, not in a later Python stage.
    assert PROBE_SCRIPT.index("const redact") < PROBE_SCRIPT.index("const summarize")


def test_request_urls_are_redacted_too_so_a_query_token_does_not_survive():
    assert "redact(meta.url || '')" in PROBE_SCRIPT
    assert "redact(String((input && input.url) || input || ''))" in PROBE_SCRIPT


def test_the_byte_count_still_describes_the_real_payload():
    # Redaction changes the text; reporting the redacted length would quietly
    # misstate how big the request was.
    assert "const bytes = text.length;" in PROBE_SCRIPT
    assert PROBE_SCRIPT.index("const bytes = text.length;") < PROBE_SCRIPT.index(
        "text = redact(text)"
    )


# ---------------------------------------------------------------------------
# actions.py — validation before the browser is touched
# ---------------------------------------------------------------------------


def test_an_unknown_action_is_rejected_with_the_supported_list():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "swipe", "selector": "#x"}])

    assert "swipe" in str(excinfo.value)
    assert "click" in str(excinfo.value)


def test_expect_with_only_a_selector_waits_for_that_element():
    # Sent as expect(selector='text=Edit flow', state='any') with no value.
    step = actions.normalize([{"action": "expect", "selector": "text=Edit flow"}])[0]
    assert step["action"] == "wait_for" and step["state"] == "visible"
    assert step["timeout_ms"] == actions.EXPECT_DEFAULT_TIMEOUT_MS
    gone = actions.normalize([{"action": "expect", "selector": "#x", "state": "gone"}])[0]
    assert gone["action"] == "wait_for" and gone["state"] == "hidden"


def test_an_empty_batch_is_rejected():
    with pytest.raises(ValueError):
        actions.normalize([])


def test_a_long_batch_is_not_capped():
    # Runners hit the old 25-step cap with 26-27 steps for one record.
    steps = actions.normalize([{"action": "click", "selector": "#x"}] * 60)
    assert len(steps) == 60


def test_a_click_without_a_selector_is_rejected_before_anything_runs():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "click"}])

    assert "selector" in str(excinfo.value)


def test_a_fill_without_a_value_is_rejected():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "fill", "selector": "#x"}])

    assert "value" in str(excinfo.value)


def test_a_press_without_a_key_is_rejected():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "press"}])

    assert "key" in str(excinfo.value)


def test_an_empty_string_is_a_legitimate_fill_value():
    # Clearing a field is a real step; `not value` would have rejected it.
    normalized = actions.normalize([{"action": "fill", "selector": "#x", "value": ""}])

    assert normalized[0]["value"] == ""


def test_timeouts_and_pauses_are_clamped_not_trusted():
    normalized = actions.normalize(
        [
            {"action": "click", "selector": "#x", "timeout_ms": 10_000_000},
            {"action": "wait", "ms": 10_000_000},
        ]
    )

    assert normalized[0]["timeout_ms"] == actions.MAX_STEP_TIMEOUT_MS
    assert normalized[1]["ms"] == actions.MAX_WAIT_MS


def test_the_offload_budget_covers_every_step_in_the_batch():
    one = actions.budget_seconds(actions.normalize([{"action": "click", "selector": "#x"}]))
    three = actions.budget_seconds(actions.normalize([{"action": "click", "selector": "#x"}] * 3))

    assert three > one


# ---------------------------------------------------------------------------
# actions.py — running a step
# ---------------------------------------------------------------------------


def _step(**overrides):
    base = {
        "action": "click",
        "selector": "#x",
        "value": None,
        "key": None,
        "ms": 0,
        "timeout_ms": 500,
        "state": "visible",
    }
    base.update(overrides)
    return base


def test_a_selector_is_resolved_against_frames_not_just_the_page():
    # ServiceNow puts real forms in gsft_main; main-frame-only would miss them.
    frame = FakeTarget(known=["#incident_save"])
    page = FakePage(known=["#header"], frames=[frame])

    actions._run_step(page, _step(selector="#incident_save"), 1)

    assert ("click", "#incident_save") in frame.calls


def test_a_selector_that_never_appears_fails_with_the_step_number():
    page = FakePage(known=["#header"])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="#missing", timeout_ms=100), 3)

    assert excinfo.value.index == 3
    assert "#missing" in str(excinfo.value)
    assert "frame" in str(excinfo.value)


def test_an_element_that_refuses_the_click_reports_why():
    page = FakePage(known=["#save"], unactionable=["#save"])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="#save"), 1)

    assert "not actionable" in str(excinfo.value)


def test_a_disabled_element_fails_fast_with_the_reason(monkeypatch):
    monkeypatch.setattr(actions, "_ENABLE_GRACE_S", 0.05)
    page = FakePage(known=["#save"], disabled=["#save"])

    started = time.time()
    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="#save", timeout_ms=5000), 1)

    assert time.time() - started < 1  # not the 5s step timeout
    assert "disabled" in str(excinfo.value) and "Nothing was clicked" in str(excinfo.value)
    assert page.calls == []


def test_a_disabled_element_does_not_block_a_hover():
    page = FakePage(known=["#save"], disabled=["#save"])

    actions._run_step(page, _step(action="hover", selector="#save"), 1)

    assert ("hover", "#save") in page.calls


def test_a_miss_names_what_resembles_it():
    page = FakePage(
        known=["#header"],
        texts=[("Is empty", "button", True), ("Is empty or null", "button", False)],
    )

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="text=is empty", timeout_ms=100), 2)

    assert excinfo.value.near[0] == {"text": "Is empty", "tag": "button", "enabled": True}
    assert {"text": "Is empty or null", "tag": "button", "enabled": False} in excinfo.value.near


def test_an_icon_button_named_only_by_an_attribute_is_offered():
    page = FakePage(known=["#header"])
    page.labelled = [("", "button", True, {"data-tooltip": "History"})]

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector='button[aria-label="History"]', timeout_ms=100), 1)

    assert excinfo.value.near == [
        {"text": '[data-tooltip="History"]', "tag": "button", "enabled": True}
    ]


def test_a_css_miss_has_no_near_matches():
    page = FakePage(known=["#header"], texts=[("Save", "button", True)])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="#missing", timeout_ms=100), 1)

    assert excinfo.value.near == []


@pytest.mark.parametrize(
    "selector, text",
    [
        ("text=Add a trigger", "Add a trigger"),
        ("button:has-text('Save')", "Save"),
        ("text=/^\\s*\\[sc_request\\]\\s*$/", "[sc_request]"),
        ("#save", ""),
        ('[aria-label*="version" i]', "version"),
    ],
)
def test_text_of_selector(selector, text):
    assert actions._text_of_selector(selector) == text


def test_drag_presses_moves_in_steps_and_releases_on_the_target():
    page = FakePage(known=["#step3", "#if_body"])
    page.boxes = {
        "#step3": {"x": 100, "y": 300, "width": 200, "height": 40},
        "#if_body": {"x": 120, "y": 100, "width": 200, "height": 100},
    }

    out = actions._run_step(
        page, _step(action="drag", selector="#step3", to="#if_body", value="bottom"), 1
    )

    kinds = [e[0] for e in page.mouse.events]
    assert kinds[0] == "move" and kinds[1] == "down" and kinds[-1] == "up"
    assert page.mouse.events[0][1:3] == (200, 320)  # source centre
    last_move = [e for e in page.mouse.events if e[0] == "move"][-1]
    assert abs(last_move[1] - 220) < 1 and abs(last_move[2] - 185) <= 1  # 85% down
    assert any(e[0] == "move" and e[3] > 1 for e in page.mouse.events)  # stepped, not a jump
    assert out == {"dropped_at": "bottom"}


def test_drag_with_a_missing_target_moves_nothing():
    page = FakePage(known=["#step3"])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(
            page, _step(action="drag", selector="#step3", to="#nope", timeout_ms=100), 1
        )

    assert "Nothing was moved" in str(excinfo.value)
    assert ("down",) not in page.mouse.events


def test_drag_needs_a_target_and_a_known_position():
    with pytest.raises(ValueError, match="needs `to`"):
        actions.normalize([{"action": "drag", "selector": "#a"}])
    with pytest.raises(ValueError, match="top, center, bottom"):
        actions.normalize([{"action": "drag", "selector": "#a", "to": "#b", "value": "left"}])


def test_reason_of_reads_playwrights_call_log():
    assert actions._reason_of("element is not enabled - waiting") == "it is disabled"
    assert actions._reason_of("<div> intercepts pointer events") == "another element covers it"
    assert actions._reason_of("timeout") == ""


def test_fill_passes_the_value_through():
    page = FakePage(known=["#short_description"])

    actions._run_step(
        page, _step(action="fill", selector="#short_description", value="broken widget"), 1
    )

    assert ("fill", "#short_description", "broken widget") in page.calls


def test_press_without_a_selector_goes_to_the_keyboard():
    page = FakePage(known=[])

    actions._run_step(page, _step(action="press", selector=None, key="Escape"), 1)

    assert page.keyboard.pressed == ["Escape"]


def test_wait_for_returns_as_soon_as_the_element_is_there():
    page = FakePage(known=[".notification"])

    result = actions._run_step(page, _step(action="wait_for", selector=".notification"), 1)

    assert result == {"state": "visible"}


def test_wait_for_hidden_is_satisfied_by_an_absent_element():
    page = FakePage(known=[])

    result = actions._run_step(
        page, _step(action="wait_for", selector=".spinner", state="hidden"), 1
    )

    assert result == {"state": "hidden"}


def test_wait_for_times_out_with_a_message_naming_the_selector():
    page = FakePage(known=[])

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(action="wait_for", selector=".never", timeout_ms=200), 2)

    assert ".never" in str(excinfo.value)
    assert excinfo.value.index == 2


def test_wait_actually_pauses():
    page = FakePage(known=[])
    started = time.time()

    result = actions._run_step(page, _step(action="wait", selector=None, ms=120), 1)

    assert result == {"waited_ms": 120}
    assert time.time() - started >= 0.1


# ---------------------------------------------------------------------------
# tools — acting is a separate, write-classified tool
# ---------------------------------------------------------------------------


def test_acting_never_opens_a_window(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("acting must never launch a window")

    monkeypatch.setattr(tools, "find_window", lambda auth_manager: None)
    monkeypatch.setattr(tools, "ensure_window", _explode)

    result = tools.act_in_debug_window(
        MagicMock(),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=[{"action": "click", "selector": "#x"}]),
    )

    assert result["success"] is False
    assert result["window_open"] is False
    assert "open_debug_window" in result["error"]


def test_an_invalid_batch_is_rejected_before_the_window_is_even_looked_up(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("validation must happen before the browser is touched")

    monkeypatch.setattr(tools, "find_window", _explode)

    result = tools.act_in_debug_window(
        MagicMock(),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=[{"action": "fill", "selector": "#x"}]),
    )

    assert result["success"] is False
    assert "value" in result["error"]


def test_a_failed_step_still_returns_the_report_that_explains_it(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "act",
        lambda state, **kw: {
            "url": "https://dev.example.com/form",
            "title": "Incident",
            "seq": 7,
            "events": [_console(7, 1000, "TypeError: x is undefined")],
            "steps": [
                {"step": 1, "action": "click", "selector": "#save", "ok": True},
                {"step": 2, "action": "wait_for", "selector": ".ok", "ok": False, "error": "gone"},
            ],
            "dialogs": [],
            "failed_step": 2,
            "skipped": 1,
        },
    )

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[
                {"action": "click", "selector": "#save"},
                {"action": "wait_for", "selector": ".ok"},
            ]
        ),
    )

    assert result["success"] is False
    assert result["failed_step"] == 2
    assert result["skipped_steps"] == 1
    # The point of returning the report anyway: it says WHY the wait failed.
    assert "console error" in result["verdict"]


def test_an_accepted_dialog_is_always_reported(monkeypatch, tmp_path):
    # A confirm box that was answered changes what the click actually did.
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "act",
        lambda state, **kw: {
            "url": "https://dev.example.com/form",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "click", "selector": "#delete", "ok": True}],
            "dialogs": [{"type": "confirm", "message": "Delete this record?", "accepted": True}],
            "failed_step": None,
            "skipped": 0,
        },
    )

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=[{"action": "click", "selector": "#delete"}]),
    )

    assert result["success"] is True
    assert result["dialogs"][0]["message"] == "Delete this record?"
    assert result["dialogs"][0]["accepted"] is True


def test_acting_is_classified_as_a_write():
    # A click on Save creates a record just as surely as the Table API would,
    # and the name matches no mutating prefix — so it must be listed by name.
    assert "act_in_debug_window" in write_guards.MUTATING_TOOL_NAMES
    assert write_guards._is_read_only("act_in_debug_window", {}) is False


# ---------------------------------------------------------------------------
# tools — auto-login on open
# ---------------------------------------------------------------------------


def _open_with_login(monkeypatch, login_result, config):
    state = _state()
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda a: "/tmp/h.json")
    monkeypatch.setattr(tools, "window_login_path", lambda a: "/tmp/l.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: login_result)
    return tools.open_debug_window(config, MagicMock(), tools.OpenDebugWindowParams())


def test_opening_signs_the_window_in_with_the_saved_credentials(monkeypatch):
    config = SimpleNamespace(
        instance_url="https://dev.example.com",
        auth=SimpleNamespace(browser=SimpleNamespace(username="alice", password="s"), basic=None),
    )

    result = _open_with_login(
        monkeypatch, {"status": "submitted", "user": "alice", "via": "click"}, config
    )

    assert result["auto_login"] == "submitted"
    assert "alice" in result["hint"]


def test_opening_says_nothing_about_login_when_there_is_nothing_to_fill(monkeypatch):
    config = SimpleNamespace(
        instance_url="https://dev.example.com", auth=SimpleNamespace(browser=None, basic=None)
    )

    result = _open_with_login(monkeypatch, {"status": "no_credentials"}, config)

    assert "auto_login" not in result
    # The original "it may ask for login once" guidance still applies.
    assert "own ServiceNow session" in result["hint"]


def test_a_failed_auto_login_does_not_fail_the_open(monkeypatch):
    config = SimpleNamespace(
        instance_url="https://dev.example.com",
        auth=SimpleNamespace(browser=SimpleNamespace(username="alice", password="s"), basic=None),
    )

    result = _open_with_login(
        monkeypatch, {"status": "error", "error": "connection refused"}, config
    )

    assert result["success"] is True
    assert result["auto_login"] == "error"
    assert "manually" in result["hint"]


# ---------------------------------------------------------------------------
# evaluate.py — the read door rejects statements by PARSING, not by pattern
# ---------------------------------------------------------------------------


def test_an_expression_is_compiled_as_an_expression():
    script = evaluate.expression_script("$scope.data.items.length")

    assert "new Function('return (' + src + ')')" in script
    # The source is embedded as a JSON string literal, so it cannot terminate
    # the wrapper and rewrite the surrounding script.
    assert '"$scope.data.items.length"' in script


def test_a_source_string_cannot_break_out_of_the_wrapper():
    # The payload IS in the script — as the contents of a string literal, which
    # is the point. What must not happen is it becoming code in the wrapper.
    source = '"); alert(1); ("'
    script = evaluate.expression_script(source)

    assert json.dumps(source) in script
    # Unescaped, the payload would close the call and add a second one.
    assert "})(" + source + ")" not in script
    assert script.count("new Function") == 1


def test_the_wrapper_survives_every_quote_and_newline_shape():
    for source in ('a\\"b', "a'b", "a\nb", "a\\b", "</script>", "`${x}`"):
        script = evaluate.expression_script(source)
        assert json.dumps(source).replace("</", "<\\/") in script


def test_the_body_door_awaits_so_a_fetch_is_not_reported_as_a_promise():
    script = evaluate.body_script("const r = await fetch('/x'); return r.status;")

    assert "async" in script
    assert "await fn()" in script


def _run_body_in_node(source):
    import shutil
    import subprocess

    if not shutil.which("node"):
        pytest.skip("node is not installed")
    js = "(" + evaluate.body_script(source).strip() + ").then(r => console.log(JSON.stringify(r)))"
    done = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    return evaluate.clamp_result(json.loads(done.stdout))


@pytest.mark.parametrize(
    "source, value",
    [
        ("({href: 'https://x/'}).href", "https://x/"),
        ("1 + 1;", 2),
        ("await Promise.resolve(7)", 7),
        ("[1, 2].map(x => x * 2).join(',') // trailing comment", "2,4"),
        ("const a = 2; return a * 3;", 6),
    ],
)
def test_a_bare_expression_sent_to_eval_comes_back_as_its_value(source, value):
    # As a statement body `location.href` was evaluated and thrown away, so the
    # caller saw [undefined] and had to resend it with `return` in front.
    out = _run_body_in_node(source)

    assert out["ok"] is True
    assert out["value"] == value
    assert "note" not in out


def test_a_body_that_returns_nothing_says_so():
    out = _run_body_in_node("let b = 1; b++")

    assert out["value"] == "[undefined]"
    assert "return" in out["note"]


def test_a_failed_evaluation_keeps_the_reason_and_says_it_threw():
    out = evaluate.clamp_result({"ok": False, "error": "x is not defined", "threw": True})

    assert out["ok"] is False
    assert out["threw"] is True
    assert "not defined" in out["error"]


def test_a_small_value_comes_back_whole():
    out = evaluate.clamp_result({"ok": True, "value": {"a": 1}, "type": "object"})

    assert out == {"ok": True, "value": {"a": 1}, "type": "object"}


def test_an_oversized_value_is_cut_and_says_so():
    # Silent truncation is the failure mode here: half a value that reads as
    # complete sends the reader to a wrong conclusion.
    out = evaluate.clamp_result({"ok": True, "value": ["x" * 200] * 200, "type": "object"})

    assert out["truncated"] is True
    assert len(out["value"]) == evaluate.MAX_RESULT_CHARS
    assert "Narrow the expression" in out["note"]


def test_an_unserializable_value_degrades_instead_of_raising():
    out = evaluate.clamp_result({"ok": True, "value": {1, 2, 3}, "type": "object"})

    assert out["ok"] is True


def test_a_page_that_refuses_to_evaluate_is_an_error_not_an_exception():
    class Hostile:
        def evaluate(self, script):
            raise RuntimeError("Execution context was destroyed")

    out = evaluate.run_in_page(Hostile(), expression="1+1")

    assert out["ok"] is False
    assert "refused to evaluate" in out["error"]


# ---------------------------------------------------------------------------
# The eval action — write-classified AND separately approved
# ---------------------------------------------------------------------------


def test_eval_needs_a_source():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "eval"}])

    assert "value" in str(excinfo.value)


def test_eval_needs_no_selector():
    normalized = actions.normalize([{"action": "eval", "value": "return 1"}])

    assert normalized[0]["selector"] is None


def test_an_eval_step_runs_the_source_and_returns_the_described_value():
    class Evaluating(FakePage):
        def __init__(self):
            super().__init__(known=[])
            self.scripts = []

        def evaluate(self, script):
            self.scripts.append(script)
            return {"ok": True, "value": 42, "type": "number"}

    page = Evaluating()
    out = actions._run_step(page, _step(action="eval", selector=None, value="return 42"), 1)

    assert out["result"] == {"ok": True, "value": 42, "type": "number"}
    assert "return 42" in page.scripts[0]


def test_an_eval_that_throws_fails_the_step_with_the_page_error():
    class Throwing(FakePage):
        def evaluate(self, script):
            return {"ok": False, "error": "g_form is not defined", "threw": True}

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(
            Throwing(known=[]), _step(action="eval", selector=None, value="g_form.x"), 2
        )

    assert "g_form is not defined" in str(excinfo.value)
    assert excinfo.value.index == 2


def test_running_code_needs_its_own_approval_on_top_of_the_tools(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("must not reach the window without confirm_eval")

    monkeypatch.setattr(tools, "find_window", _explode)

    result = tools.act_in_debug_window(
        MagicMock(),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[
                {"action": "click", "selector": "#x"},
                {"action": "eval", "value": "return 1"},
            ]
        ),
    )

    assert result["success"] is False
    assert result["eval_steps"] == [2]
    assert "confirm_eval='approve'" in result["error"]


def test_an_approved_eval_batch_proceeds(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "act",
        lambda state, **kw: {
            "url": "https://dev.example.com/sp",
            "seq": 1,
            "events": [],
            "steps": [
                {"step": 1, "action": "eval", "ok": True, "result": {"ok": True, "value": 3}}
            ],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
        },
    )

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[{"action": "eval", "value": "return 3"}], confirm_eval="approve"
        ),
    )

    assert result["success"] is True
    assert result["steps"][0]["result"]["value"] == 3


def test_a_batch_with_no_eval_needs_no_extra_approval(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "act",
        lambda state, **kw: {
            "url": "https://dev.example.com/sp",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "click", "ok": True}],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
        },
    )

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=[{"action": "click", "selector": "#x"}]),
    )

    assert result["success"] is True


# ---------------------------------------------------------------------------
# Reading with evaluate — a read tool that can run code is gated as a write
# ---------------------------------------------------------------------------


def test_inspecting_with_an_expression_returns_its_value(monkeypatch, tmp_path):
    state = _state()
    seen = {}
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))

    def _capture(state, **kw):
        seen.update(kw)
        return {
            "url": "https://dev.example.com/sp",
            "seq": 1,
            "events": [],
            "evaluation": {"ok": True, "value": 12, "type": "number"},
        }

    monkeypatch.setattr(tools, "capture", _capture)

    result = tools.inspect_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.InspectDebugWindowParams(evaluate="$scope.data.items.length"),
    )

    assert seen["evaluate_expression"] == "$scope.data.items.length"
    assert result["evaluation"]["value"] == 12


def test_a_plain_inspect_carries_no_evaluation_key(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "capture",
        lambda state, **kw: {"url": "u", "seq": 1, "events": [], "evaluation": None},
    )

    result = tools.inspect_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.InspectDebugWindowParams(),
    )

    assert "evaluation" not in result


def test_evaluate_flips_the_read_tool_to_a_write():
    # `fetch(...)` is an expression. The read door cannot be promised
    # side-effect-free, so allow_writes=false has to be able to refuse it.
    assert write_guards._is_read_only("inspect_debug_window", {}) is True
    assert write_guards._is_read_only("inspect_debug_window", {"evaluate": "1+1"}) is False
    assert write_guards._is_read_only("inspect_debug_window", {"evaluate": ""}) is True


def test_both_classifiers_read_the_same_table():
    # The scaffold_page bug was two hand-mirrored tables drifting. This one is
    # consulted from server._is_read_only_call and write_guards._is_read_only.
    assert server_module.is_arg_triggered_write is write_guards.is_arg_triggered_write
    assert (
        ServiceNowMCP._is_read_only_call(ServiceNowMCP, "inspect_debug_window", {"evaluate": "1+1"})
        is False
    )


# ---------------------------------------------------------------------------
# Unsaved input: what a human typed vs what a widget filled in
# ---------------------------------------------------------------------------


def test_the_probe_records_only_trusted_input():
    # `isTrusted` is the browser's own "a human did this". Comparing against
    # defaultValue cannot tell a keystroke from `el.value = x`, which is why
    # every ng-model-bound field on a portal page read as half-typed.
    assert "e.isTrusted" in PROBE_SCRIPT
    assert "touched.add" in PROBE_SCRIPT


def test_the_probe_knows_whether_it_saw_the_document_from_the_start():
    # Injected into an already-loaded page, an empty touched set is not
    # evidence that nothing was typed — only that nothing was watched.
    assert "document.readyState !== 'loading'" in PROBE_SCRIPT
    assert "observedFromStart" in PROBE_SCRIPT


def test_typed_fields_are_reported_as_observed():
    class Page:
        def evaluate(self, script):
            return {"fields": ["short_description"], "observedFromStart": True}

    fields, basis = capture_module._dirty_fields(Page())

    assert fields == ["short_description"]
    assert basis == "typed"


def test_a_late_armed_probe_reports_partial_confidence():
    class Page:
        def evaluate(self, script):
            return {"fields": [], "observedFromStart": False}

    assert capture_module._dirty_fields(Page())[1] == "partial"


def test_without_the_probe_the_answer_is_labelled_a_guess():
    # This is the path that produced the false alarm on c.data.requestType.
    class Page:
        def __init__(self):
            self.calls = 0

        def evaluate(self, script):
            self.calls += 1
            return None if self.calls == 1 else ["c.data.requestType"]

    fields, basis = capture_module._dirty_fields(Page())

    assert fields == ["c.data.requestType"]
    assert basis == "guessed"


def test_a_page_that_cannot_be_probed_never_blocks_navigation():
    class Hostile:
        def evaluate(self, script):
            raise RuntimeError("context destroyed")

    assert capture_module._dirty_fields(Hostile()) == ([], "guessed")


def test_a_guess_steps_aside_into_a_new_tab_instead_of_refusing(monkeypatch):
    # A shared window that answers "no" to every navigation is not shared, it is
    # broken: the portal landing page reports eight fields nobody touched. The
    # guess now opens a tab beside them and says why.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda a: "/tmp/h.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: {"status": "no_credentials"})
    monkeypatch.setattr(tools, "window_login_path", lambda a: "/tmp/l.json")
    monkeypatch.setattr(
        tools,
        "navigate",
        lambda state, url, profile, allow_discard, new_tab, **kw: {
            "navigated": True,
            "url": "https://dev.example.com/sp?id=other",
            "new_tab": True,
            "tabs": 2,
            "kept_input": ["c.data.requestType", "request_date_from"],
            "input_basis": "guessed",
        },
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=other"),
    )

    assert result["new_tab"] is True
    assert "2 field(s)" in result["opened_beside"]
    assert "discard_unsaved_input" in result["opened_beside"]


def test_observed_typing_still_refuses(monkeypatch):
    # The guess steps aside; a real person's keystrokes do not get stepped on.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda a: "/tmp/h.json")
    monkeypatch.setattr(
        tools,
        "navigate",
        lambda state, url, profile, allow_discard, new_tab, **kw: {
            "navigated": False,
            "url": "https://dev.example.com/form",
            "blocked_by_unsaved_input": ["short_description"],
            "input_basis": "typed",
        },
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=other"),
    )

    assert result["navigated"] is False
    assert result["input_basis"] == "typed"
    assert "Someone typed" in result["hint"]


def test_a_new_tab_leaves_the_form_alone(monkeypatch):
    # The answer to the block, not a way around it: the half-filled form stays
    # open in its tab while the page being checked loads beside it.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/tmp/p", instance_url="https://dev.example.com", started_at=0.0
    )
    seen = {}
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "budget_status", lambda path: (1, 6))
    monkeypatch.setattr(tools, "window_history_path", lambda a: "/tmp/h.json")
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: {"status": "no_credentials"})
    monkeypatch.setattr(tools, "window_login_path", lambda a: "/tmp/l.json")

    def _navigate(state, url, profile, allow_discard, new_tab, **kw):
        seen.update({"new_tab": new_tab, "allow_discard": allow_discard})
        return {"navigated": True, "url": url, "new_tab": True, "tabs": 2}

    monkeypatch.setattr(tools, "navigate", _navigate)

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sp?id=other", new_tab=True),
    )

    assert seen["new_tab"] is True
    # Never needs to discard: nothing is being navigated away from.
    assert seen["allow_discard"] is False
    assert result["new_tab"] is True
    assert result["tabs"] == 2


# ---------------------------------------------------------------------------
# The activity dot — "was that me or the model?"
# ---------------------------------------------------------------------------


def test_the_ring_is_the_environment_and_the_fill_is_activity():
    # Two signals on one dot, so neither has to be given up: the environment
    # must stay legible AT REST, which is when "I thought this was dev" happens.
    script = badge_init_script("prod")

    assert badge.IDLE_COLOUR in script, "at rest the fill is neutral grey"
    assert badge.badge_accent("prod") in script, "the ring still identifies the window"
    assert "snmcp-pulse" in script


def test_the_dot_reverts_on_its_own_if_a_call_dies_mid_flight():
    # A light that is always on stops being a light.
    script = badge_init_script("dev")

    assert f"setActive(false), {int(badge.ACTIVE_TTL_S * 1000)}" in script


def test_activity_can_be_lit_and_cleared():
    assert "setActive(true)" in badge.badge_activity_script(True)
    assert "setActive(false)" in badge.badge_activity_script(False)


def test_lighting_a_badge_that_was_never_mounted_is_a_no_op():
    # Injected into a page the badge never reached, this must not throw and
    # take the surrounding read down with it.
    assert "ref && ref.setActive" in badge.badge_activity_script(True)


def test_a_page_that_refuses_the_activity_script_does_not_fail_the_read():
    class Hostile:
        def evaluate(self, script):
            raise RuntimeError("context destroyed")

    capture_module._set_activity(Hostile(), True)  # must not raise


# ---------------------------------------------------------------------------
# Impersonation — one window, one session, every MCP session sharing it
# ---------------------------------------------------------------------------


class FakeSessionPage(FakePage):
    """A page that answers the three scripts impersonation runs against it."""

    def __init__(
        self,
        user="alice",
        url="https://dev.example.com/nav_to.do",
        response=None,
        becomes=None,
        dirty=(),
        impersonating=None,
        frames=(),
        guest=None,
        redirects=None,
    ):
        super().__init__(known=[], url=url, frames=frames)
        self.user = user
        self.impersonating = impersonating
        self.becomes = becomes
        self.dirty = list(dirty)
        self.guest = guest
        self.redirects = dict(redirects or {})
        self.response = (
            response
            if response is not None
            else {"sent": True, "ok": True, "status": 200, "had_token": True, "body": ""}
        )
        self.posts = []
        self.gotos = []
        self.reloads = 0

    def evaluate(self, script):
        if "/api/now/ui/impersonate/" in script:
            self.posts.append(script)
            return {"ok": True, "value": self.response, "type": "object"}
        if "p.dirty()" in script:
            return {"fields": self.dirty, "observedFromStart": True}
        if "'guest'" in script:
            return self.guest
        if not self.user:
            return None
        return {"user": self.user, "source": "g_user", "impersonating": self.impersonating}

    def goto(self, url, wait_until=None, timeout=None):
        self.gotos.append(url)
        self.url = self.redirects.get(url, url)

    def reload(self, wait_until=None, timeout=None):
        self.reloads += 1
        self.url = self.redirects.get(self.url, self.url)
        if self.becomes is not None:
            self.user = self.becomes


class FakeUserFrame:
    """A frame that names a user — Next Experience keeps g_user inside one."""

    def __init__(self, user, url="https://dev.example.com/incident_list.do", impersonating=None):
        self.user = user
        self.url = url
        self.impersonating = impersonating
        self.reads = 0

    def evaluate(self, script):
        self.reads += 1
        if not self.user:
            return None
        return {"user": self.user, "source": "g_user", "impersonating": self.impersonating}


def _marker(tmp_path):
    return str(tmp_path / "impersonation.json")


def test_impersonate_needs_a_user_to_become():
    with pytest.raises(ValueError) as excinfo:
        actions.normalize([{"action": "impersonate"}])

    assert "value" in str(excinfo.value)


def test_ending_an_impersonation_needs_no_arguments():
    normalized = actions.normalize([{"action": "end_impersonation"}])

    assert normalized[0]["selector"] is None and normalized[0]["value"] is None


def test_a_session_step_gets_twice_the_budget_because_it_reloads_and_verifies():
    plain = actions.budget_seconds(actions.normalize([{"action": "click", "selector": "#x"}]))
    session = actions.budget_seconds(
        actions.normalize([{"action": "impersonate", "value": "abel.tuter"}])
    )

    assert session > plain


def test_a_marker_from_a_closed_window_cannot_describe_the_next_one(tmp_path):
    path = _marker(tmp_path)
    impersonate.write_marker(path, started_at=100.0, original="alice", impersonated="bob")

    assert impersonate.read_marker(path, 100.0)["as"] == "bob"
    # A new window is a new session, signed in as itself.
    assert impersonate.read_marker(path, 200.0) is None


def test_impersonating_from_a_page_that_is_not_the_instance_is_refused():
    page = FakeSessionPage(url="https://example.org/other")

    out = impersonate.become(
        page, target="bob", marker_path="", started_at=1.0, instance_host="dev.example.com"
    )

    assert out["ok"] is False
    assert "example.org" in out["error"]
    # Never fired: a relative POST would have gone to the wrong origin.
    assert page.posts == []
    assert page.gotos == []


# ---------------------------------------------------------------------------
# Impersonation — reading the user, and carrying the call from somewhere usable
# ---------------------------------------------------------------------------


def test_the_user_is_read_from_a_frame_when_the_shell_does_not_name_one():
    # Measured live: /now/nav/ui/... exposes g_ck but no user — the classic UI
    # it wraps is an iframe inside a shadow root and g_user lives in there.
    # Reading only the main frame turned a switch that HAD happened into "the
    # page never reported a signed-in user".
    inner = FakeUserFrame("alice")
    shell = FakeSessionPage(user=None, url="https://dev.example.com/now/nav/ui/x", frames=[inner])

    identity = impersonate.current_identity(shell)

    assert identity["user"] == "alice"
    assert identity["frame"] == "https://dev.example.com/incident_list.do"


def test_a_frame_on_another_host_is_not_asked_who_we_are():
    # A third-party widget's globals are not this session's.
    stranger = FakeUserFrame("mallory", url="https://ads.example.net/pixel")
    shell = FakeSessionPage(
        user=None, url="https://dev.example.com/now/nav/ui/x", frames=[stranger]
    )

    assert impersonate.current_identity(shell)["user"] == ""
    assert stranger.reads == 0


def test_the_main_document_still_wins_when_it_answers():
    inner = FakeUserFrame("bob")
    page = FakeSessionPage(user="alice", frames=[inner])

    assert impersonate.current_identity(page)["user"] == "alice"
    assert inner.reads == 0


def test_inspect_reads_the_user_out_of_a_frame_too():
    # The third surface with the same root: `inspect` reported "could not read a
    # signed-in user — the window may still need a login" on a signed-in Next
    # Experience window, sending people after a login problem that was not there.
    inner = FakeUserFrame("alice")
    shell = FakeSessionPage(user=None, url="https://dev.example.com/now/nav/ui/x", frames=[inner])

    assert capture_module._effective_user(shell)["user"] == "alice"


def test_one_reader_serves_the_badge_the_inspect_and_the_switch():
    # Three copies of "read the current document" is how one of them stayed
    # wrong. They share session.read_effective_user now.
    inner = FakeUserFrame("alice")
    shell = FakeSessionPage(user=None, url="https://dev.example.com/now/nav/ui/x", frames=[inner])

    assert session.read_effective_user(shell)["frame"] == inner.url
    assert impersonate.current_identity(shell)["frame"] == inner.url
    assert capture_module._effective_user(shell)["frame"] == inner.url


def test_a_signed_out_window_is_told_apart_from_a_missing_role(tmp_path):
    # The login page carries a g_ck of its own, so the "no token" branch never
    # fired there and a signed-out window came back as "you need the
    # impersonator role" — sending the reader to an admin for nothing.
    page = FakeSessionPage(user="", guest=True)

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
    )

    assert out["ok"] is False
    assert "not signed in" in out["error"]
    assert "guest" in out["error"]
    assert page.posts == []


def test_a_page_that_does_not_say_is_not_treated_as_signed_out():
    assert impersonate.signed_out(FakeSessionPage(guest=None)) is None


def test_a_tab_off_the_instance_is_driven_to_the_instance_and_back(tmp_path):
    page = FakeSessionPage(user="alice", url="https://intranet.example.org/doc", becomes="bob")

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
        carrier_url="https://dev.example.com/",
    )

    assert out["ok"] is True
    assert out["now"] == "bob"
    assert page.posts, "the switch has to actually be made on the carrier"
    # There and back: the window is a shared screen, so it is put back.
    assert page.gotos == ["https://dev.example.com/", "https://intranet.example.org/doc"]
    assert out["switched_on"] == "https://dev.example.com/"
    assert out["returned_to"] == "https://intranet.example.org/doc"


def test_relocating_is_not_a_way_around_unsaved_input(tmp_path):
    # Moving the tab destroys input exactly like the reload does.
    page = FakeSessionPage(
        url="https://intranet.example.org/doc", dirty=["short_description"], becomes="bob"
    )

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
        carrier_url="https://dev.example.com/",
    )

    assert out["ok"] is False
    assert out["blocked_by_unsaved_input"] == ["short_description"]
    assert page.gotos == [] and page.posts == []


def test_a_window_signed_out_on_the_carrier_stops_rather_than_posting(tmp_path):
    # Moving the tab cannot fix a session that is not signed in.
    page = FakeSessionPage(user="", url="https://intranet.example.org/doc", guest=True)

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
        carrier_url="https://dev.example.com/",
    )

    assert out["ok"] is False
    assert "not signed in" in out["error"]
    assert out["relocated_to"] == "https://dev.example.com/"
    assert page.posts == []


def test_a_redirect_on_the_way_back_says_the_user_may_not_see_that_page(tmp_path):
    page = FakeSessionPage(
        user="alice",
        url="https://intranet.example.org/doc",
        becomes="bob",
        redirects={"https://intranet.example.org/doc": "https://intranet.example.org/denied"},
    )

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
        carrier_url="https://dev.example.com/",
    )

    assert out["ok"] is True
    assert "denied" in out["landing_note"]


def test_a_reload_that_lands_somewhere_else_is_reported_without_relocating(tmp_path):
    # The common case: the switch happens in place, and the page the caller
    # asked to look at comes back as a different one for the new user.
    page = FakeSessionPage(
        user="alice",
        url="https://dev.example.com/secret_list.do",
        becomes="bob",
        redirects={"https://dev.example.com/secret_list.do": "https://dev.example.com/welcome.do"},
    )

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
    )

    assert out["ok"] is True
    assert "welcome.do" in out["landing_note"]
    assert page.gotos == []


def test_switching_user_refuses_to_reload_a_form_holding_unsaved_input(tmp_path):
    page = FakeSessionPage(dirty=["short_description"], becomes="bob")

    out = impersonate.become(page, target="bob", marker_path=_marker(tmp_path), started_at=1.0)

    assert out["ok"] is False
    assert out["blocked_by_unsaved_input"] == ["short_description"]
    assert "discard_unsaved_input=true" in out["error"]
    assert page.posts == [] and page.reloads == 0


def test_discarding_is_explicit_and_then_the_switch_proceeds(tmp_path):
    page = FakeSessionPage(dirty=["short_description"], becomes="bob")

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        allow_discard=True,
    )

    assert out["ok"] is True and out["now"] == "bob"


def test_a_missing_role_is_reported_as_the_missing_role(tmp_path):
    page = FakeSessionPage(
        response={"sent": True, "ok": False, "status": 403, "had_token": True, "body": ""}
    )

    out = impersonate.become(page, target="bob", marker_path=_marker(tmp_path), started_at=1.0)

    assert out["ok"] is False
    assert "impersonator" in out["error"]


def test_an_unknown_user_says_to_pass_a_user_name_not_a_display_name(tmp_path):
    page = FakeSessionPage(
        response={"sent": True, "ok": False, "status": 404, "had_token": True, "body": ""}
    )

    out = impersonate.become(
        page, target="Bob Smith", marker_path=_marker(tmp_path), started_at=1.0
    )

    assert out["ok"] is False
    assert "user_name" in out["error"]


def test_the_page_is_the_verdict_not_the_http_status(tmp_path):
    # 200 with an unchanged session is a failed impersonation, however the
    # instance chose to answer.
    page = FakeSessionPage(user="alice", becomes="alice")

    out = impersonate.become(page, target="bob", marker_path=_marker(tmp_path), started_at=1.0)

    assert out["ok"] is False
    assert "still 'alice'" in out["error"]


def test_a_switch_that_lands_signed_out_is_a_failure_not_guest(tmp_path):
    # Measured: the instance accepted the switch and the window came back as
    # 'guest'. That was reported as ok, impersonating 'guest'.
    page = FakeSessionPage(user="alice", becomes="guest")

    out = impersonate.become(page, target="bob", marker_path=_marker(tmp_path), started_at=1.0)

    assert out["ok"] is False
    assert "signed out" in out["error"]


def test_a_successful_switch_reloads_the_same_page_rather_than_navigating(tmp_path):
    page = FakeSessionPage(user="alice", becomes="bob", url="https://dev.example.com/sp?id=form")

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
    )

    assert out["ok"] is True and out["before"] == "alice" and out["now"] == "bob"
    assert page.reloads == 1
    assert out["url"] == "https://dev.example.com/sp?id=form"


def test_the_switch_records_who_to_go_back_to(tmp_path):
    path = _marker(tmp_path)
    page = FakeSessionPage(user="alice", becomes="bob")

    impersonate.become(page, target="bob", marker_path=path, started_at=7.0)

    assert impersonate.read_marker(path, 7.0) == {
        "started_at": 7.0,
        "original": "alice",
        "as": "bob",
        "at": pytest.approx(time.time(), abs=30),
        # Which session switched, so an end from a different one is told apart.
        "owner": tab_owner.OWNER_ID,
    }


def test_hopping_between_users_still_points_home_to_the_real_account(tmp_path):
    path = _marker(tmp_path)
    page = FakeSessionPage(user="alice", becomes="bob")
    impersonate.become(page, target="bob", marker_path=path, started_at=7.0)

    page.becomes = "carol"
    impersonate.become(page, target="carol", marker_path=path, started_at=7.0)

    # Not 'bob' — end_impersonation must land on the account that signed in.
    assert impersonate.read_marker(path, 7.0)["original"] == "alice"


def test_any_session_can_end_what_another_session_started(tmp_path):
    path = _marker(tmp_path)
    impersonate.write_marker(path, started_at=7.0, original="alice", impersonated="bob")
    page = FakeSessionPage(user="bob", becomes="alice")

    out = impersonate.restore(page, marker_path=path, started_at=7.0)

    assert out["ok"] is True and out["now"] == "alice"
    assert impersonate.read_marker(path, 7.0) is None


def test_a_hand_made_impersonation_falls_back_to_the_signed_in_account(tmp_path):
    # No marker: the user clicked the avatar menu themselves.
    page = FakeSessionPage(user="bob", becomes="alice")

    out = impersonate.restore(
        page, marker_path=_marker(tmp_path), started_at=7.0, fallback_user="alice"
    )

    assert out["ok"] is True and out["now"] == "alice"


def test_with_nothing_to_go_back_to_it_says_so_instead_of_guessing(tmp_path):
    page = FakeSessionPage(user="bob")

    out = impersonate.restore(page, marker_path=_marker(tmp_path), started_at=7.0)

    assert out["ok"] is False
    assert "records the account it signed in as" in out["error"]


def test_ending_when_already_home_is_a_no_op_that_clears_the_marker(tmp_path):
    path = _marker(tmp_path)
    impersonate.write_marker(path, started_at=7.0, original="alice", impersonated="bob")
    page = FakeSessionPage(user="alice")

    out = impersonate.restore(page, marker_path=path, started_at=7.0)

    assert out["ok"] is True and out["already"] is True
    assert page.posts == []
    assert impersonate.read_marker(path, 7.0) is None


def test_the_page_wins_over_a_stale_marker():
    marker = {"as": "bob", "original": "alice"}

    assert impersonate.describe(marker, "bob") == {"as": "bob", "original": "alice"}
    # Ended by hand in the window: reporting 'bob' would send the next
    # investigation after the wrong account.
    assert impersonate.describe(marker, "alice") is None
    assert impersonate.describe(None, "bob") is None


def test_a_session_step_makes_the_batch_report_who_the_window_now_is(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))
    seen = {}

    def _act(state, **kw):
        seen.update(kw)
        return {
            "url": "https://dev.example.com/sp",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "impersonate", "ok": True, "impersonating": "bob"}],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
            "effective_user": {"user": "bob", "source": "g_user"},
        }

    monkeypatch.setattr(tools, "act", _act)

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[{"action": "impersonate", "value": "bob"}], confirm_impersonate="bob"
        ),
    )

    assert result["window_user"] == "bob"
    assert "every MCP session" in result["session_note"]
    # The tool layer resolves the window-scoped context; actions.py stays dumb.
    assert seen["session"]["marker_path"] == _marker(tmp_path)
    assert seen["session"]["instance_host"] == "dev.example.com"
    assert seen["session"]["started_at"] == state.started_at


def _act_that_impersonates(monkeypatch, tmp_path):
    state = _state()
    ran = []
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))

    def _act(state, **kw):
        ran.append(kw)
        return {
            "url": "u",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "impersonate", "ok": True}],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
            "effective_user": {"user": "bob"},
        }

    monkeypatch.setattr(tools, "act", _act)
    return ran


def _act_call(actions, **extra):
    return tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.ActInDebugWindowParams(actions=actions, **extra),
    )


def test_impersonation_needs_an_approval_that_names_the_user(monkeypatch, tmp_path):
    # Everything done while impersonating is recorded as that person, and the
    # tool confirm is a flag the model sets for itself — so nobody was asked.
    ran = _act_that_impersonates(monkeypatch, tmp_path)

    result = _act_call([{"action": "impersonate", "value": "bob"}])

    assert result["success"] is False
    assert result["needs"] == "confirm_impersonate"
    assert "sys_created_by" in result["error"]
    assert "Ask the user first" in result["error"]
    assert ran == []  # the window was never touched


def test_a_bare_approve_is_not_a_named_approval(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="approve")

    assert result["success"] is False
    assert ran == []


def test_an_approval_for_one_user_does_not_cover_another(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="alice")

    assert result["success"] is False
    assert "does not name 'bob'" in result["error"]
    assert ran == []


def test_one_approval_may_name_every_user_the_batch_becomes(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)
    steps = [{"action": "impersonate", "value": "bob"}, {"action": "impersonate", "value": "alice"}]

    refused = _act_call(steps, confirm_impersonate="bob")
    assert refused["success"] is False
    assert "does not name 'alice'" in refused["error"]
    assert "confirm_impersonate='bob, alice'" in refused["error"]
    assert _act_call(steps, confirm_impersonate="bob, approve")["success"] is False
    assert ran == []

    assert _act_call(steps, confirm_impersonate="Bob,alice")["success"] is True
    assert len(ran) == 1


def test_the_named_approval_lets_the_switch_run(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="Bob")

    assert result["success"] is True
    assert len(ran) == 1


def test_ending_an_impersonation_needs_no_approval(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)

    result = _act_call([{"action": "end_impersonation"}])

    assert result["success"] is True
    assert len(ran) == 1


def test_a_hand_written_impersonate_post_in_an_eval_meets_the_same_gate(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)
    source = "fetch('/api/now/ui/impersonate/bob', {method: 'POST'})"

    result = _act_call([{"action": "eval", "value": source}], confirm_eval="approve")

    assert result["success"] is False
    assert result["needs"] == "confirm_impersonate"
    assert ran == []

    result = _act_call(
        [{"action": "eval", "value": source}], confirm_eval="approve", confirm_impersonate="bob"
    )
    assert result["success"] is True


def test_a_window_left_impersonating_by_another_session_is_not_driven_silently(
    monkeypatch, tmp_path
):
    # A terminal that takes over an idle window inherits its session: still bob.
    ran = _act_that_impersonates(monkeypatch, tmp_path)
    impersonate.write_marker(
        _marker(tmp_path),
        started_at=_state().started_at,
        original="alice",
        impersonated="bob",
        owner="someone-else",
    )
    click = [{"action": "click", "selector": "#save"}]

    result = _act_call(click)
    assert result["success"] is False
    assert result["needs"] == "confirm_impersonate"
    assert "end_impersonation" in result["error"] and "'bob'" in result["error"]
    assert ran == []

    assert _act_call(click, confirm_impersonate="Bob")["success"] is True
    assert _act_call([{"action": "end_impersonation"}], shared_window_ack=True)["success"] is True


def test_this_sessions_own_impersonation_is_not_gated_again(monkeypatch, tmp_path):
    ran = _act_that_impersonates(monkeypatch, tmp_path)
    impersonate.write_marker(
        _marker(tmp_path),
        started_at=_state().started_at,
        original="alice",
        impersonated="bob",
        owner=tools.tab_owner.OWNER_ID,
    )

    assert _act_call([{"action": "click", "selector": "#save"}])["success"] is True
    assert len(ran) == 1


def test_the_read_tool_sends_an_impersonate_expression_to_act(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: pytest.fail("touched"))

    result = tools.inspect_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.InspectDebugWindowParams(
            evaluate="fetch('/api/now/ui/impersonate/bob', {method: 'POST'})"
        ),
    )

    assert result["success"] is False
    assert "confirm_impersonate" in result["error"]


def test_a_read_reports_an_impersonation_another_session_started(monkeypatch, tmp_path):
    state = _state()
    impersonate.write_marker(
        _marker(tmp_path), started_at=state.started_at, original="alice", impersonated="bob"
    )
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))
    monkeypatch.setattr(
        tools,
        "capture",
        lambda state, **kw: {
            "url": "u",
            "seq": 1,
            "events": [],
            "effective_user": {"user": "bob", "source": "g_user"},
        },
    )

    result = tools.inspect_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.InspectDebugWindowParams(),
    )

    assert result["impersonating"] == {"as": "bob", "original": "alice"}


def test_opening_says_up_front_when_it_reuses_an_impersonating_window(monkeypatch, tmp_path):
    state = _state()
    impersonate.write_marker(
        _marker(tmp_path), started_at=state.started_at, original="alice", impersonated="bob"
    )
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: {"status": "no_credentials"})
    monkeypatch.setattr(tools, "window_history_path", lambda a: str(tmp_path / "h.json"))
    monkeypatch.setattr(tools, "window_login_path", lambda a: str(tmp_path / "l.json"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace()),
        MagicMock(),
        tools.OpenDebugWindowParams(),
    )

    assert result["impersonating"]["as"] == "bob"
    assert "end_impersonation" in result["impersonation_note"]


# ---------------------------------------------------------------------------
# The badge — always up, says who you are pretending to be, folds away
# ---------------------------------------------------------------------------


def test_the_badge_draws_an_impersonation_as_account_arrow_user():
    script = badge_init_script("dev", "alice")

    assert "const ACCOUNT = 'alice'" in script
    # account → user, in the "not the normal state" colour.
    assert "ACCOUNT + ' \\u2192 ' + user" in script
    assert badge.IMPERSONATING_COLOUR in script


def test_without_a_known_account_the_badge_just_names_whoever_is_signed_in():
    # An OAuth or API-key profile has no browser username to compare against;
    # inventing one would label every session an impersonation.
    script = badge_init_script("dev")

    assert "const ACCOUNT = ''" in script


def test_the_badge_puts_itself_back_when_the_page_re_renders_it_away():
    script = badge_init_script("dev")

    assert "root.contains(host)" in script
    assert f"}}, {badge.KEEPALIVE_MS})" in script


def test_the_badge_collapses_on_a_click_and_remembers_it_across_reloads():
    script = badge_init_script("dev")

    assert "wrap.addEventListener('click'" in script
    assert badge.COLLAPSED_KEY in script
    assert "localStorage.setItem(COLLAPSED_KEY" in script


def test_a_collapsed_badge_still_shows_the_environment_and_the_activity():
    # Folding away the names must not fold away the two signals nobody should
    # have to ask about.
    script = badge_init_script("dev")

    collapse_block = script[script.index("const paint = ") : script.index("const setCollapsed")]
    assert "dot" not in collapse_block
    assert "text.style.display" in collapse_block


def test_a_name_arriving_late_does_not_reopen_a_collapsed_badge():
    script = badge_init_script("dev")

    assert "trackUser(sep, userEl, paint)" in script


def test_the_account_the_badge_compares_against_survives_the_impersonation(tmp_path):
    # While impersonating, the page no longer knows the real account — the
    # marker does, and it has to win over the config for the badge to keep
    # drawing 'alice → bob' instead of deciding bob is the account.
    state = _state()
    impersonate.write_marker(
        _marker(tmp_path), started_at=state.started_at, original="alice", impersonated="bob"
    )
    config = SimpleNamespace(
        auth=SimpleNamespace(browser=SimpleNamespace(username="alice", password="x"))
    )

    class Auth(FakeAuthManager):
        pass

    auth_manager = Auth(str(tmp_path))
    original = tools.window_impersonation_path
    try:
        tools.window_impersonation_path = lambda a: _marker(tmp_path)
        assert tools._window_account(config, auth_manager, state) == "alice"
    finally:
        tools.window_impersonation_path = original


# ---------------------------------------------------------------------------
# Mixing the avatar menu with the tool — the live bug this pins
# ---------------------------------------------------------------------------


def test_the_user_we_go_home_to_is_never_one_we_were_pretending_to_be(tmp_path):
    # Found on a live instance: the user impersonated 'heejin' by hand, the tool
    # then impersonated 'carol', and end_impersonation went back to heejin —
    # a user nobody had ever signed in as. The page said so all along.
    path = _marker(tmp_path)
    page = FakeSessionPage(user="heejin", becomes="carol", impersonating=True)

    impersonate.become(page, target="carol", marker_path=path, started_at=3.0, login_user="alice")

    assert impersonate.read_marker(path, 3.0)["original"] == "alice"


def test_when_the_page_says_this_is_the_real_account_that_is_the_account(tmp_path):
    path = _marker(tmp_path)
    page = FakeSessionPage(user="alice", becomes="bob", impersonating=False)

    impersonate.become(page, target="bob", marker_path=path, started_at=3.0, login_user="ignored")

    assert impersonate.read_marker(path, 3.0)["original"] == "alice"


def test_a_hand_made_impersonation_is_reported_even_with_no_marker():
    detected = {"user": "bob", "source": "g_user", "impersonating": True}

    assert impersonate.describe_detected(detected, None) == {"as": "bob", "original": None}


def test_the_page_saying_this_is_the_real_account_beats_a_stale_marker():
    marker = {"as": "bob", "original": "alice"}
    detected = {"user": "alice", "source": "g_user", "impersonating": False}

    assert impersonate.describe_detected(detected, marker) is None


def test_a_page_that_does_not_expose_the_flag_falls_back_to_the_marker():
    marker = {"as": "bob", "original": "alice"}
    detected = {"user": "bob", "source": "g_user", "impersonating": None}

    assert impersonate.describe_detected(detected, marker) == {"as": "bob", "original": "alice"}


def test_ending_a_hand_made_impersonation_uses_the_configured_account(tmp_path):
    page = FakeSessionPage(user="heejin", becomes="alice", impersonating=True)

    out = impersonate.restore(
        page, marker_path=_marker(tmp_path), started_at=3.0, fallback_user="alice"
    )

    assert out["ok"] is True and out["now"] == "alice"


def test_the_effective_user_script_reads_the_platform_impersonation_flag():
    # Measured on a live instance: NOW.user_impersonating is true while
    # impersonating, on a portal page where NOW.user and g_user are both absent.
    from servicenow_mcp.browser.session import EFFECTIVE_USER_SCRIPT

    assert "user_impersonating" in EFFECTIVE_USER_SCRIPT


# ---------------------------------------------------------------------------
# Crash marks — why a reopened window came back with two of the same tab
# ---------------------------------------------------------------------------


def _prefs(profile_dir, payload):
    default = os.path.join(profile_dir, "Default")
    os.makedirs(default, exist_ok=True)
    path = os.path.join(default, "Preferences")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return path


def test_a_crash_mark_is_cleared_so_no_tab_is_restored(tmp_path):
    # Closing by signal (stop_window, the reaper) is what Chromium records as a
    # crash — measured on a real profile: exit_type "Crashed", and the next
    # launch showed the restored tab AND the url we passed on the command line.
    profile = str(tmp_path / "profile")
    path = _prefs(profile, {"profile": {"exit_type": "Crashed"}, "other": {"keep": 1}})

    assert window.clear_restore_state(profile) is True

    saved = json.load(open(path))
    assert saved["profile"]["exit_type"] == "Normal"
    assert saved["profile"]["exited_cleanly"] is True
    # Everything else in that file belongs to Chromium, not to us.
    assert saved["other"] == {"keep": 1}


def test_a_clean_profile_is_left_untouched(tmp_path):
    profile = str(tmp_path / "profile")
    _prefs(profile, {"profile": {"exit_type": "Normal", "exited_cleanly": True}})

    assert window.clear_restore_state(profile) is False


def test_a_profile_that_never_ran_has_nothing_to_clear(tmp_path):
    assert window.clear_restore_state(str(tmp_path / "never")) is False


def test_unreadable_preferences_never_stop_a_window_from_opening(tmp_path):
    profile = str(tmp_path / "profile")
    os.makedirs(os.path.join(profile, "Default"))
    with open(os.path.join(profile, "Default", "Preferences"), "w") as handle:
        handle.write("{not json")

    assert window.clear_restore_state(profile) is False


def test_the_restore_bubble_can_never_cover_the_shared_page():
    args = window._launch_args(
        port=1, profile_dir="/tmp/p", viewport=(800, 600), url="https://x.test"
    )

    assert "--hide-crash-restore-bubble" in args


def test_the_session_files_chromium_restores_from_are_removed(tmp_path):
    # The measured cause: Sessions/Session_* and Tabs_* survive a signal-close,
    # so the next launch restores that tab and adds the one it was asked for —
    # two, then three, growing by one per cycle.
    profile = tmp_path / "profile"
    sessions = profile / "Default" / "Sessions"
    sessions.mkdir(parents=True)
    (sessions / "Session_13429694818788795").write_bytes(b"x")
    (sessions / "Tabs_13429694819516645").write_bytes(b"x")
    (profile / "Default" / "Last Session").write_bytes(b"x")
    cookies = profile / "Default" / "Cookies"
    cookies.write_bytes(b"sqlite")

    assert window.clear_restore_state(str(profile)) is True

    assert list(sessions.iterdir()) == []
    assert not (profile / "Default" / "Last Session").exists()
    # The signed-in session is the whole reason a reopen is silent. Never ours
    # to delete.
    assert cookies.read_bytes() == b"sqlite"


# ---------------------------------------------------------------------------
# Which tab do we continue in? The one someone was working in.
# ---------------------------------------------------------------------------


class PresencePage:
    """A tab that answers the probe's presence question with a stamp."""

    def __init__(self, url, last_human=None, tab_id=""):
        self.url = url
        self.last_human = last_human
        self.tab_id = tab_id

    def evaluate(self, script):
        if "presence" in script:
            if self.last_human is None:
                return None  # unarmed document: no say
            return {"lastHuman": self.last_human, "now": 9_000.0, "tabId": self.tab_id}
        return None


def _pick_state(instance_host, *, pin="", owners_path=""):
    """A WindowState carrying just what tab selection reads.

    ``_active_instance_page`` takes the state rather than a bare host string
    because the choice now also depends on which tab THIS session pinned
    (browser/tab_owner.py) — and the state is the object every call site
    already holds, so nothing new had to be threaded to reach it.
    """
    return window.WindowState(
        pid=1,
        port=2,
        profile_dir="/tmp/p",
        instance_url=f"https://{instance_host}",
        started_at=1.0,
        owner_tab_id=pin,
        owners_path=owners_path,
    )


def _pick(pages, instance_host, *, pin="", owners_path=""):
    picked = capture_module._active_instance_page(
        pages, _pick_state(instance_host, pin=pin, owners_path=owners_path)
    )
    return picked.page if picked else None


def test_with_one_tab_nothing_is_asked():
    only = PresencePage("https://dev.example.com/sp")

    assert _pick([only], "dev.example.com") is only


def test_the_tab_last_worked_in_wins_over_the_first_one():
    # A new tab opened beside a form would otherwise leave the model reading the
    # old page while the person looks at the new one.
    old = PresencePage("https://dev.example.com/sp", last_human=1000.0)
    new = PresencePage("https://dev.example.com/incident_list.do", last_human=8000.0)

    assert _pick([old, new], "dev.example.com") is new


def test_tabs_off_the_instance_are_never_chosen_over_one_on_it():
    off = PresencePage("https://docs.example.org/guide", last_human=9999.0)
    on = PresencePage("https://dev.example.com/sp", last_human=1.0)

    assert _pick([off, on], "dev.example.com") is on


def test_when_no_tab_can_answer_the_first_instance_tab_is_used():
    # An unarmed document is not a reason to pick the wrong page.
    first = PresencePage("https://dev.example.com/sp")
    second = PresencePage("https://dev.example.com/other")

    assert _pick([first, second], "dev.example.com") is first


def test_a_tab_that_refuses_to_answer_does_not_break_the_choice():
    class Hostile(PresencePage):
        def evaluate(self, script):
            raise RuntimeError("execution context destroyed")

    hostile = Hostile("https://dev.example.com/a")
    answering = PresencePage("https://dev.example.com/b", last_human=42.0)

    assert _pick([hostile, answering], "dev.example.com") is answering


def test_devtools_tabs_are_still_never_selected():
    devtools = PresencePage("devtools://devtools/bundled/inspector.html", last_human=9999.0)
    real = PresencePage("https://dev.example.com/sp", last_human=1.0)

    assert _pick([devtools, real], "dev.example.com") is real


class ArmablePage:
    def __init__(self, url, hostile=False):
        self.url = url
        self.hostile = hostile
        self.scripts = []

    def evaluate(self, script):
        if self.hostile:
            raise RuntimeError("execution context destroyed")
        self.scripts.append(script)
        return None


def test_every_instance_tab_gets_the_probe_not_just_the_chosen_one(auth):
    # The circle this breaks: no probe -> no say in which tab is being worked
    # in -> never chosen -> never armed.
    state = window.WindowState(
        pid=1, port=2, profile_dir="/p", instance_url="https://dev.example.com", started_at=0.0
    )
    tabs = [
        ArmablePage("https://dev.example.com/sp"),
        ArmablePage("https://dev.example.com/incident_list.do"),
        ArmablePage("https://docs.example.org/guide"),
        ArmablePage("devtools://devtools/bundled/inspector.html"),
    ]

    armed = capture_module._arm_tabs(tabs, state, "dev")

    assert armed == 2
    assert tabs[0].scripts and tabs[1].scripts
    # Someone's unrelated reading and the devtools window are not ours to touch.
    assert tabs[2].scripts == [] and tabs[3].scripts == []


def test_a_tab_that_refuses_the_probe_does_not_stop_the_others(auth):
    state = window.WindowState(
        pid=1, port=2, profile_dir="/p", instance_url="https://dev.example.com", started_at=0.0
    )
    tabs = [
        ArmablePage("https://dev.example.com/a", hostile=True),
        ArmablePage("https://dev.example.com/b"),
    ]

    assert capture_module._arm_tabs(tabs, state, "dev") == 1
    assert tabs[1].scripts


# ---------------------------------------------------------------------------
# server_scripts.py — running server-side code is not a click
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,surface",
    [
        ("https://dev.example.com/sys.scripts.do", "Background Scripts"),
        ("https://dev.example.com/nav_to.do?uri=sys_script_fix.do%3Fsys_id%3Dab", "Fix Script"),
        # A gate an encoder walks through is not a gate.
        ("https://dev.example.com/nav_to.do?uri=%2Fsys.scripts.do", "Background Scripts"),
        ("https://dev.example.com/SYS.SCRIPTS.DO", "Background Scripts"),
        ("https://dev.example.com/sysauto_script.do?sys_id=1", "Scheduled Script Execution"),
    ],
)
def test_a_script_runner_page_is_recognised_however_it_is_addressed(url, surface):
    assert server_scripts.surface_for_url(url) == surface


def test_an_ordinary_page_is_not_a_script_runner():
    assert server_scripts.surface_for_url("https://dev.example.com/incident.do?sys_id=1") is None
    assert server_scripts.surface_for_url("") is None


def test_pointing_the_window_at_a_script_runner_is_refused_before_it_moves(monkeypatch):
    # v1.24.4 reversal: opening these pages used to be free, on the reasoning
    # that looking is not running. Nobody navigates to Background Scripts to
    # read it — it is an empty textarea — and arriving there is the first move
    # of running something.
    def _explode(*args, **kwargs):
        raise AssertionError("the window must not open or move before the question")

    monkeypatch.setattr(tools, "ensure_window", _explode)

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/sys.scripts.do"),
    )

    assert result["success"] is False
    assert result["script_exec_surface"] == "Background Scripts"
    # A wall, not a door, and the only one in the repo: an approval field here
    # would read as "ask and you shall receive", when the answer is always no.
    assert "retry_with" not in result
    assert "confirm_script_exec" not in result["error"]


def test_an_encoded_script_runner_url_does_not_walk_through_the_door(monkeypatch):
    monkeypatch.setattr(
        tools,
        "ensure_window",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not open")),
    )

    result = tools.open_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.OpenDebugWindowParams(url="/nav_to.do?uri=%2Fsys.scripts.do"),
    )

    assert result["success"] is False


def test_the_navigation_refusal_does_not_claim_a_script_ran():
    # Nothing has run. Saying "this would run a script" about a navigation
    # would be exactly the kind of false claim this repo hunts.
    note = server_scripts.navigation_rejection("Background Scripts", url="/sys.scripts.do")

    assert "RUN a server-side script" not in note
    assert "WRITE THE SCRIPT TO A FILE" in note


def test_the_navigation_refusal_offers_no_way_through():
    # An approval field here would read as "ask and you shall receive". The
    # answer is always no, so it does not offer one.
    note = server_scripts.navigation_rejection("Background Scripts")

    assert "confirm_script_exec" not in note
    assert "approve" not in note


def test_an_ordinary_url_opens_without_any_approval():
    assert tools._script_surface_refusal("https://dev.example.com/incident_list.do") is None
    assert tools._script_surface_refusal("") is None


def test_no_argument_gets_the_window_onto_a_script_runner():
    # The escape hatch that exists for RUNNING does not open this door.
    assert tools._script_surface_refusal("https://dev.example.com/sys.scripts.do") is not None


def test_the_run_verb_is_recognised_without_any_url():
    # A Fix Script run from a list view's context menu never loads its form,
    # so the URL half of the check has nothing to look at.
    assert server_scripts.surface_for_step(_step(selector="text=Run Fix Script")) == "Fix Script"
    assert server_scripts.surface_for_step(_step(selector='input[name="runscript"]')) == (
        "Background Scripts"
    )


def test_typing_a_script_is_not_running_one():
    # fill has to stay free: showing the user what you want run is the outcome
    # this gate is asking for.
    assert server_scripts.surface_for_step(_step(action="fill", value="gs.info('x')")) is None


def test_an_activating_step_on_a_script_runner_fails_that_step(monkeypatch):
    page = FakePage(known=["#run"], url="https://dev.example.com/sys.scripts.do")

    with pytest.raises(actions.ActionError) as excinfo:
        actions._run_step(page, _step(selector="#run"), 3)

    assert "Background Scripts" in str(excinfo.value)
    assert "confirm_script_exec='approve'" in str(excinfo.value)
    assert excinfo.value.index == 3


def test_the_same_step_proceeds_once_approved():
    page = FakePage(known=["#run"], url="https://dev.example.com/sys.scripts.do")

    assert actions._run_step(page, _step(selector="#run"), 1, None, True) == {}


def test_a_click_elsewhere_is_untouched_by_the_gate():
    page = FakePage(known=["#save"], url="https://dev.example.com/incident.do")

    assert actions._run_step(page, _step(selector="#save"), 1) == {}


def test_an_unreadable_url_does_not_break_an_ordinary_click():
    class Detached(FakePage):
        @property
        def url(self):
            raise RuntimeError("page has been closed")

        @url.setter
        def url(self, _value):
            pass

    assert actions._run_step(Detached(known=["#save"]), _step(selector="#save"), 1) == {}


def test_running_a_background_script_needs_its_own_approval(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("must not reach the window without confirm_script_exec")

    monkeypatch.setattr(tools, "find_window", _explode)

    result = tools.act_in_debug_window(
        MagicMock(),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[
                {"action": "fill", "selector": "#script", "value": "gr.deleteMultiple()"},
                {"action": "click", "selector": "text=Run script"},
            ]
        ),
    )

    assert result["success"] is False
    assert result["script_exec_steps"] == [2]
    assert "confirm_script_exec='approve'" in result["error"]
    assert "Background Scripts" in result["error"]


def test_an_eval_that_posts_to_the_runner_needs_both_approvals(monkeypatch):
    monkeypatch.setattr(tools, "find_window", lambda a: pytest.fail("must not reach the window"))

    result = tools.act_in_debug_window(
        MagicMock(),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[{"action": "eval", "value": "fetch('/sys.scripts.do', {method:'POST'})"}],
            confirm_eval="approve",
        ),
    )

    assert result["success"] is False
    assert result["script_exec_steps"] == [1]


def test_an_approved_run_reaches_the_window_with_the_flag(monkeypatch, tmp_path):
    state = _state()
    seen = {}
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))

    def _act(state, **kw):
        seen.update(kw)
        return {
            "url": "https://dev.example.com/sys.scripts.do",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "click", "ok": True}],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
        }

    monkeypatch.setattr(tools, "act", _act)

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(
            actions=[{"action": "click", "selector": "text=Run script"}],
            confirm_script_exec="approve",
        ),
    )

    assert result["success"] is True
    assert seen["allow_server_script"] is True


def test_a_window_already_on_the_runner_refuses_the_whole_batch(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))

    def _act(state, **kw):
        raise server_scripts.ServerScriptBlocked(
            server_scripts.rejection("Background Scripts"), surface="Background Scripts"
        )

    monkeypatch.setattr(tools, "act", _act)

    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        # Neither selector names a run verb — only the live URL knows.
        tools.ActInDebugWindowParams(actions=[{"action": "click", "selector": "#go"}]),
    )

    assert result["success"] is False
    assert result["script_exec_surface"] == "Background Scripts"
    assert "confirm_script_exec='approve'" in result["error"]


def test_the_read_tool_cannot_post_to_the_runner_either(monkeypatch):
    monkeypatch.setattr(tools, "find_window", lambda a: pytest.fail("must not reach the window"))

    result = tools.inspect_debug_window(
        MagicMock(),
        MagicMock(),
        tools.InspectDebugWindowParams(evaluate="fetch('/sys.scripts.do',{method:'POST'})"),
    )

    assert result["success"] is False
    assert result["script_exec_surface"] == "Background Scripts"


def test_an_ordinary_expression_still_reads_freely(monkeypatch, tmp_path):
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(
        tools,
        "capture",
        lambda state, **kw: {
            "url": "https://dev.example.com/sp",
            "seq": 1,
            "events": [],
            "evaluation": {"ok": True, "value": 7},
        },
    )

    result = tools.inspect_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.InspectDebugWindowParams(evaluate="$scope.data.items.length"),
    )

    assert result["success"] is True
    assert result["evaluation"]["value"] == 7


# ---------------------------------------------------------------------------
# One window, many instances (v1.24.7) — tabs, not windows
# ---------------------------------------------------------------------------


class CdpTab:
    """A tab in the shared window, good enough for the probe and the dirty read."""

    def __init__(self, url, dirty=(), last_human=0.0, tab_id=""):
        self.url = url
        self.dirty = list(dirty)
        self.last_human = last_human
        self.tab_id = tab_id
        self.closed = False
        self.goto_urls = []
        self.calls = []

    def evaluate(self, script, *args):
        if "p.dirty()" in script:
            return {"fields": self.dirty, "observedFromStart": True}
        # Matched on "p.presence()", the way the real script reads. It used to
        # match on "lastHuman" — a string presence_script() does not contain, so
        # this tab silently answered None to every presence read and the tests
        # that depended on one were passing on the fallback path.
        if "p.presence()" in script:
            return {"lastHuman": self.last_human, "now": 9_000.0, "tabId": self.tab_id}
        return None

    def goto(self, url, wait_until=None):
        self.goto_urls.append(url)
        self.url = url

    def bring_to_front(self):
        pass

    def close(self):
        self.closed = True


class CdpContext:
    def __init__(self, pages, cookies=()):
        self.pages = list(pages)
        self._cookies = [dict(cookie) for cookie in cookies]
        self.init_scripts = []
        self.cleared_all_cookies = 0

    def add_init_script(self, script):
        self.init_scripts.append(script)

    def new_page(self):
        page = CdpTab("about:blank")
        page.context = self
        self.pages.append(page)
        return page

    def cookies(self):
        return [dict(cookie) for cookie in self._cookies]

    def clear_cookies(self):
        self.cleared_all_cookies += 1
        self._cookies = []

    def add_cookies(self, cookies):
        self._cookies.extend(dict(cookie) for cookie in cookies)

    def new_cdp_session(self, page):
        raise RuntimeError("no CDP in tests")


def _attach(monkeypatch, module, context):
    """Point one browser module's CDP attach at a fake window."""
    browser = SimpleNamespace(contexts=[context], close=lambda: None)

    class _PW:
        chromium = SimpleNamespace(connect_over_cdp=staticmethod(lambda endpoint: browser))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(module, "require_playwright", lambda: None)
    import sys
    import types

    fake = types.ModuleType("playwright.sync_api")
    fake.sync_playwright = lambda: _PW()
    package = types.ModuleType("playwright")
    package.sync_api = fake
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)


def test_navigating_never_takes_over_another_instances_tab(monkeypatch):
    """The active tab is routinely somebody else's session now.

    One window holds every instance the account can reach, so navigating "the
    active tab" would sign the person out of the instance they were working in
    — for a call that was about a different one.
    """
    theirs = CdpTab("https://test.example.com/nav_to.do")
    context = CdpContext([theirs])
    _attach(monkeypatch, capture_module, context)

    moved = capture_module.navigate(_state(), url="https://dev.example.com/sp")

    assert moved["navigated"] is True
    assert moved["new_tab"] is True
    assert moved["opened_beside_url"] == "https://test.example.com/nav_to.do"
    assert theirs.goto_urls == [], "the other instance's tab was never driven"
    assert theirs.closed is False


def test_a_tab_on_this_instance_is_still_reused_in_place(monkeypatch):
    """The cross-instance rule must not turn every navigation into a new tab."""
    mine = CdpTab("https://dev.example.com/home.do")
    context = CdpContext([mine])
    _attach(monkeypatch, capture_module, context)

    moved = capture_module.navigate(_state(), url="https://dev.example.com/sp")

    assert moved["new_tab"] is False
    assert mine.goto_urls == ["https://dev.example.com/sp"]


# ---------------------------------------------------------------------------
# reset — one instance's session, never the window's
# ---------------------------------------------------------------------------


def test_a_cookie_on_the_parent_domain_is_not_this_instances_to_clear():
    """`.service-now.com` is every instance's cookie; taking it signs them all out."""
    assert reset.belongs_to({"domain": "dev.example.com"}, "dev.example.com") is True
    assert reset.belongs_to({"domain": ".dev.example.com"}, "dev.example.com") is True
    assert reset.belongs_to({"domain": ".example.com"}, "dev.example.com") is False
    assert reset.belongs_to({"domain": "test.example.com"}, "dev.example.com") is False
    # No host to scope by is not "everything is mine".
    assert reset.belongs_to({"domain": "dev.example.com"}, "") is False


def test_a_reset_keeps_every_other_instances_session(monkeypatch):
    context = CdpContext(
        [],
        cookies=[
            {"name": "glide_user_session", "domain": "dev.example.com", "value": "a"},
            {"name": "JSESSIONID", "domain": "dev.example.com", "value": "b"},
            {"name": "glide_user_session", "domain": "test.example.com", "value": "c"},
        ],
    )

    outcome = reset._clear_cookies(context, "dev.example.com")

    assert outcome == {"cookies_cleared": 2, "cookies_kept": 1}
    assert [cookie["domain"] for cookie in context.cookies()] == ["test.example.com"]


def test_a_cookie_jar_that_could_not_be_read_is_never_reported_as_cleared():
    class Hostile:
        def cookies(self):
            raise RuntimeError("detached")

    outcome = reset._clear_cookies(Hostile(), "dev.example.com")

    assert outcome["cookies_cleared"] is None
    assert "Could not read cookies" in outcome["cookies_note"]


def test_a_reset_closes_this_instances_tabs_and_leaves_the_others(monkeypatch):
    mine = CdpTab("https://dev.example.com/home.do")
    theirs = CdpTab("https://test.example.com/home.do")
    context = CdpContext(
        [mine, theirs],
        cookies=[{"name": "s", "domain": "dev.example.com", "value": "a"}],
    )
    _attach(monkeypatch, reset, context)

    outcome = reset.reset_session(_state(), landing_url="https://dev.example.com/")

    assert outcome["reset"] is True
    assert mine.closed is True
    assert theirs.closed is False
    assert outcome["cookies_cleared"] == 1
    assert outcome["closed_tabs"] == 1
    # Reported as unread rather than as done: there is no CDP session in tests.
    assert outcome["cache_cleared"] is None


def test_a_reset_refuses_while_a_tab_holds_input(monkeypatch):
    """A reset closes tabs AND clears the session behind them — no stepping aside."""
    mine = CdpTab("https://dev.example.com/incident.do", dirty=["short_description"])
    context = CdpContext([mine], cookies=[{"name": "s", "domain": "dev.example.com"}])
    _attach(monkeypatch, reset, context)

    outcome = reset.reset_session(_state(), landing_url="https://dev.example.com/")

    assert outcome["reset"] is False
    assert outcome["blocked_by_unsaved_input"][0]["fields"] == ["short_description"]
    assert mine.closed is False
    assert context.cookies(), "nothing was cleared"


def _open_params(**kwargs):
    return tools.OpenDebugWindowParams(**kwargs)


def _open_config():
    return SimpleNamespace(instance_url="https://dev.example.com", auth=SimpleNamespace())


def test_a_reset_costs_a_second_approval(monkeypatch):
    called = []
    monkeypatch.setattr(tools, "ensure_window", lambda *a, **k: called.append("opened"))

    result = tools.open_debug_window(_open_config(), MagicMock(), _open_params(reset=True))

    assert result["success"] is False
    assert "confirm_reset" in result["error"]
    assert called == [], "the window is not touched by a refused reset"


def test_a_reset_with_no_instance_to_scope_by_is_refused():
    result = tools.open_debug_window(
        SimpleNamespace(instance_url="", auth=SimpleNamespace()),
        MagicMock(),
        _open_params(reset=True, confirm_reset="approve"),
    )

    assert result["success"] is False
    assert "instance_url" in result["error"]


def _reset_wiring(monkeypatch, tmp_path, state):
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, False))
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})
    monkeypatch.setattr(tools, "auto_login", lambda state, **kw: {"status": "no_credentials"})
    monkeypatch.setattr(tools, "window_history_path", lambda a: str(tmp_path / "h.json"))
    monkeypatch.setattr(tools, "window_login_path", lambda a: str(tmp_path / "l.json"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))
    monkeypatch.setattr(tools, "reap_idle_windows", lambda a: [])


def test_a_reset_clears_the_impersonation_marker_it_invalidated(monkeypatch, tmp_path):
    state = _state()
    impersonate.write_marker(
        _marker(tmp_path), started_at=state.started_at, original="alice", impersonated="bob"
    )
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(
        tools,
        "reset_session",
        lambda state, **kw: {"reset": True, "closed_tabs": 2, "cookies_cleared": 3, "url": "u"},
    )

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert result["success"] is True
    assert result["reset"]["cookies_cleared"] == 3
    assert impersonate.read_marker(_marker(tmp_path), state.started_at) is None
    assert "impersonating" not in result


def test_a_reset_does_not_hand_back_the_one_login_attempt(monkeypatch, tmp_path):
    """A reset does not make a refused password correct — see login.py."""
    state = _state()
    budget = tmp_path / "l.json"
    budget.write_text(json.dumps({"started_at": state.started_at}), encoding="utf-8")
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(tools, "reset_session", lambda state, **kw: {"reset": True, "url": "u"})

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert budget.exists(), "the attempt marker survives the reset"
    assert "NOT given back" in result["reset_note"]


def test_a_reset_that_was_refused_is_never_reported_as_done(monkeypatch, tmp_path):
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(
        tools,
        "reset_session",
        lambda state, **kw: {
            "reset": False,
            "blocked_by_unsaved_input": [{"url": "u", "fields": ["x"], "basis": "typed"}],
            "error": "tabs hold input",
        },
    )

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert result["success"] is False
    assert result["blocked_by_unsaved_input"]
    assert result["reset"] is False, "a refusal says so rather than going quiet"


def test_a_reset_that_raised_is_never_reported_as_done(monkeypatch, tmp_path):
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)

    def _boom(state, **kw):
        raise TimeoutError("the window never answered")

    monkeypatch.setattr(tools, "reset_session", _boom)

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert result["success"] is False
    assert "The reset failed" in result["error"]
    assert result["reset"] is False


def test_a_window_that_had_to_be_opened_is_not_claimed_as_reset(monkeypatch, tmp_path):
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(tools, "ensure_window", lambda auth_manager, **kw: (state, True))

    def _never(state, **kw):
        raise AssertionError("a fresh window has nothing to reset")

    monkeypatch.setattr(tools, "reset_session", _never)

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert result["reset"]["skipped"]


# ---------------------------------------------------------------------------
# Another instance's tab is never this call's to read, drive or fall back to
# ---------------------------------------------------------------------------


def _registry(monkeypatch):
    monkeypatch.setenv(
        "SERVICENOW_INSTANCE_CONFIG",
        json.dumps(
            {
                "dev": {"url": "https://dev.example.com"},
                "test": {"url": "https://test.example.com"},
            }
        ),
    )


def test_another_configured_instances_tab_is_never_the_fallback(monkeypatch):
    """The fallback was "first real tab" — which is now somebody else's session.

    Reading it would report a test tab's console errors under the dev label:
    the exact shape this repo keeps finding, an absence answered confidently.
    """
    _registry(monkeypatch)
    theirs = CdpTab("https://test.example.com/incident_list.do")

    assert capture_module._instance_page([theirs], "dev.example.com") is None
    assert _pick([theirs], "dev.example.com") is None


def test_an_unconfigured_page_is_still_a_usable_fallback(monkeypatch):
    """The window is a shared screen; somebody's intranet tab is normal to find.

    Only a PROVEN other instance is excluded — a host the registry does not
    know is not evidence of anything, and refusing on it would break the "just
    tell me what is on the screen" case the window exists for.
    """
    _registry(monkeypatch)
    theirs = CdpTab("https://intranet.example.org/wiki")

    assert capture_module._instance_page([theirs], "dev.example.com") is theirs


def test_with_no_registry_nothing_can_be_proven_foreign(monkeypatch):
    """Single-instance mode has no list, so behaviour is exactly as before."""
    monkeypatch.delenv("SERVICENOW_INSTANCE_CONFIG", raising=False)
    other = CdpTab("https://test.example.com/incident.do")

    assert capture_module._instance_page([other], "dev.example.com") is other


def test_no_tab_of_mine_and_no_tab_at_all_are_different_answers(monkeypatch):
    """One message for both would send someone hunting for a window full of tabs."""
    _registry(monkeypatch)
    theirs = CdpTab("https://test.example.com/incident.do")

    busy = capture_module.no_page_message([theirs], "dev.example.com")
    empty = capture_module.no_page_message([], "dev.example.com")

    assert "no tab on dev.example.com" in busy
    assert "somebody else's session" in busy
    assert "no open tab" in empty


def test_a_batch_never_falls_through_onto_another_instances_tab(monkeypatch):
    """act() drives the page it is given, so the wrong page is a click on it."""
    _registry(monkeypatch)
    theirs = CdpTab("https://test.example.com/incident.do")
    context = CdpContext([theirs])
    _attach(monkeypatch, actions, context)

    with pytest.raises(capture_module.NoPageFound) as raised:
        actions.act(
            _state(),
            profile="dev",
            actions=actions.normalize([{"action": "click", "selector": "#save"}]),
        )

    assert "somebody else's session" in str(raised.value)
    assert theirs.calls == []


def test_a_stalled_window_is_named_on_the_failed_step_and_done_steps_survive(monkeypatch, tmp_path):
    class _Dark(CdpTab):
        frames = ()
        main_frame = None

        def on(self, *a):
            pass

        remove_listener = on

        def title(self):
            return "t"

        def evaluate(self, script, *args):
            if "requestAnimationFrame(() => done" in script:
                return False
            return super().evaluate(script, *args)

        def screenshot(self, **kwargs):
            raise RuntimeError("Page.screenshot: Timeout 15000ms exceeded.")

    monkeypatch.setattr("servicenow_mcp.browser.painting.display_asleep", lambda: True)
    _attach(monkeypatch, actions, CdpContext([_Dark("https://dev.example.com/incident.do")]))

    def _step(page, step, index, *args):
        if index == 2:
            raise actions.ActionError("click on '#b' failed", index=index)
        return {}

    monkeypatch.setattr(actions, "_run_step", _step)

    out = actions.act(
        _state(),
        profile="dev",
        actions=actions.normalize(
            [{"action": "click", "selector": "#a"}, {"action": "click", "selector": "#b"}]
        ),
        screenshot="viewport",
        screenshot_path=str(tmp_path / "s.png"),
    )

    assert [step["ok"] for step in out["steps"]] == [True, False]
    assert "not_drawing" not in out["steps"][0]
    assert "display is off" in out["steps"][1]["not_drawing"]
    assert out["screenshot"] is None and "not_captured" in out["screenshot_note"]


def test_reusing_a_window_gives_this_instance_a_tab_of_its_own(monkeypatch, tmp_path):
    """A merge that leaves an instance with no tab is a feature that did nothing.

    The window is shared, so "open the debug window" for test can land on one
    showing only dev. A tab is opened BESIDE the others, never instead of them.
    """
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)
    armings = [{"armed": False, "reason": "no open tab"}, {"armed": True}]
    monkeypatch.setattr(tools, "arm", lambda state, **kw: armings.pop(0))
    moves = []

    def _navigate(state, **kw):
        moves.append(kw)
        return {"navigated": True, "url": kw["url"], "new_tab": True}

    monkeypatch.setattr(tools, "navigate", _navigate)

    result = tools.open_debug_window(_open_config(), MagicMock(), _open_params())

    assert moves == [
        {
            "url": "https://dev.example.com/",
            "profile": moves[0]["profile"],
            "account": moves[0]["account"],
            "new_tab": True,
        }
    ]
    assert result["recording"] is True
    assert "beside" in result["opened_tab"]


def test_a_window_already_showing_this_instance_is_not_given_a_second_tab(monkeypatch, tmp_path):
    state = _state()
    _reset_wiring(monkeypatch, tmp_path, state)
    monkeypatch.setattr(tools, "arm", lambda state, **kw: {"armed": True})

    def _never(state, **kw):
        raise AssertionError("nothing to open — the instance already has a tab")

    monkeypatch.setattr(tools, "navigate", _never)

    result = tools.open_debug_window(_open_config(), MagicMock(), _open_params())

    assert result["recording"] is True
    assert "opened_tab" not in result


# ---------------------------------------------------------------------------
# The merge renamed the profile dir, and a profile dir IS the session
# ---------------------------------------------------------------------------


def _legacy_profile(tmp_path, host="dev_example_com", account="alice_at_example_com"):
    directory = tmp_path / f"debug_profile_{host}_{account}"
    (directory / "Default").mkdir(parents=True)
    (directory / "Default" / "Cookies").write_text("jar", encoding="utf-8")
    return directory


def test_the_pre_merge_cookie_jar_is_carried_into_the_merged_window(tmp_path):
    """v1.24.7 renamed the window key, and the profile dir goes by that key.

    So the merged window came up on an empty jar and a login page while the jar
    it had been using sat beside it under the old name. Measured, not imagined.
    """
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    legacy = _legacy_profile(tmp_path)

    moved = window.adopt_legacy_profile(auth)

    assert moved == str(legacy)
    assert not legacy.exists(), "moved, not copied — two jars is a second window waiting"
    adopted = tmp_path / "debug_profile_alice_at_example_com"
    assert (adopted / "Default" / "Cookies").read_text(encoding="utf-8") == "jar"


def test_a_merged_profile_that_already_holds_a_session_is_never_overwritten(tmp_path):
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    _legacy_profile(tmp_path)
    live = tmp_path / "debug_profile_alice_at_example_com"
    (live / "Default").mkdir(parents=True)
    (live / "Default" / "Cookies").write_text("mine", encoding="utf-8")

    assert window.adopt_legacy_profile(auth) == ""
    assert (live / "Default" / "Cookies").read_text(encoding="utf-8") == "mine"


def test_a_profile_a_browser_is_holding_is_left_where_it_is(tmp_path, monkeypatch):
    """Renaming a profile out from under a running Chromium kills one of the two."""
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    legacy = _legacy_profile(tmp_path)
    monkeypatch.setattr(window, "_singleton_holder_pid", lambda directory: 4242)

    assert window.adopt_legacy_profile(auth) == ""
    assert legacy.exists()


def test_nothing_to_adopt_is_the_normal_case_and_is_silent(tmp_path):
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")

    assert window.adopt_legacy_profile(auth) == ""


def test_a_profile_with_no_account_has_no_legacy_name_to_look_for(tmp_path):
    """With no account the key never changed, so there is nothing to carry over."""
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "")

    assert window.adopt_legacy_profile(auth) == ""


def test_a_failed_adoption_is_never_fatal(tmp_path, monkeypatch):
    """A window with a fresh profile is a login, not a failure."""
    auth = FakeAuthManager(str(tmp_path), "p", "https://dev.example.com", "alice@example.com")
    legacy = _legacy_profile(tmp_path)

    def _refuse(src, dst):
        raise OSError("cross-device link")

    monkeypatch.setattr(window.os, "rename", _refuse)

    assert window.adopt_legacy_profile(auth) == ""
    assert legacy.exists()


@pytest.fixture
def _cost_note_untold():
    report._COST_NOTE_TOLD.clear()
    yield
    report._COST_NOTE_TOLD.clear()


@pytest.mark.usefixtures("_cost_note_untold")
def test_a_screenshot_reply_states_what_reading_it_costs():
    """Free to take, ~2k tokens to look at — and nothing said so.

    The image never enters the response (only its path does), so the call looks
    free at the point it is made. The expense lands later, when the file is
    read, which is why text questions kept being answered with the visual
    instrument. The reply that hands over the path now names the cost and the
    cheaper call.
    """
    out = report.compact(
        {"screenshot": "/tmp/shot-1.png", "tab_id": "tab-a", "events": []},
        artifacts_dir="",
    )

    assert out["screenshot"] == "/tmp/shot-1.png"
    note = out["screenshot_cost"]
    assert "evaluate" in note and "styles" in note
    assert "750 pixels" in note and "screenshot_note.pixels" in note
    # The path is handed over regardless — this steers, it does not withhold.
    assert "screenshot" in out


@pytest.mark.usefixtures("_cost_note_untold")
def test_the_cost_note_is_told_once_per_window():
    """Measured: on 115 of 126 replies it cost ~50k chars and steered nothing."""
    first = report.compact({"screenshot": "/tmp/a.png", "events": []}, artifacts_dir="/w1")
    again = report.compact({"screenshot": "/tmp/b.png", "events": []}, artifacts_dir="/w1")
    other = report.compact({"screenshot": "/tmp/c.png", "events": []}, artifacts_dir="/w2")

    assert first["screenshot_cost"] == report.SCREENSHOT_COST_NOTE
    # Not silence: a weak model needs the gist at the moment it holds the path.
    assert again["screenshot_cost"] == report.SCREENSHOT_COST_SHORT
    assert "evaluate" in again["screenshot_cost"] and again["screenshot"] == "/tmp/b.png"
    assert other["screenshot_cost"] == report.SCREENSHOT_COST_NOTE


def test_a_clean_pass_is_said_by_the_verdict_alone():
    census = {"observed": 0, "unobserved": []}
    out = report.compact({"tab_id": "t", "events": [], "frames": census}, artifacts_dir="")

    assert "console" not in out and "network" not in out
    assert out["verdict"].startswith("No browser errors")


@pytest.mark.parametrize("frames", [None, "garbage"])
def test_a_read_with_no_frame_census_is_never_an_all_clear(tmp_path, frames):
    # A probe older than frame coverage drains no census. Its child frames'
    # errors are simply absent, so "No browser errors" would be unread-as-clean.
    raw = {"url": "u", "seq": 0, "events": [], "frames": frames}

    out = report.compact(raw, artifacts_dir=str(tmp_path))

    assert not out["verdict"].startswith("No browser errors")
    assert "child frames NOT checked" in out["verdict"]
    assert "console" in out and "network" in out


def test_a_document_with_no_probe_reads_as_unread_not_empty():
    from servicenow_mcp.browser import capture

    page = MagicMock()
    page.evaluate.return_value = None  # drain_script: no probe -> null

    drained = capture._drain(page, {})

    assert drained["events_unread"] is True
    out = report.compact({"events": [], **drained}, artifacts_dir="")
    assert "UNREAD" in out["verdict"]


def test_any_error_keeps_the_evidence_blocks(tmp_path):
    out = report.compact(
        {"tab_id": "t", "events": [_console(1, 0.0, msg="boom")]}, artifacts_dir=str(tmp_path)
    )

    assert out["console"]["errors"] == 1 and "network" in out


def test_an_unread_buffer_keeps_its_zero_blocks():
    """Zero there is not a finding — it is nothing read."""
    out = report.compact({"tab_id": "t", "events": [], "events_unread": True}, artifacts_dir="")

    assert "console" in out and "UNREAD" in out["verdict"]


def test_successful_steps_drop_request_echoes_but_keep_outputs():
    steps = [
        {"step": 1, "action": "click", "selector": "#a", "ok": True, "ms": 5},
        {"step": 2, "action": "wait", "selector": None, "waited_ms": 800, "ok": True, "ms": 801},
        {
            "step": 3,
            "action": "eval",
            "selector": None,
            "result": {"value": 3},
            "ok": True,
            "ms": 2,
        },
        {"step": 4, "action": "click", "selector": "#b", "ok": False, "error": "x", "ms": 9},
    ]

    block = tools._steps_block(steps)

    # Steps that only ran become their numbers; outputs and misses stay whole.
    assert block["ok_steps"] == "1-2"
    assert block["steps"][0]["result"] == {"value": 3}
    assert "selector" not in block["steps"][0]
    assert block["steps"][1]["selector"] == "#b"  # a miss keeps what missed


def test_ok_step_ranges():
    assert tools._ranges([1, 2, 3, 5, 7, 8]) == "1-3,5,7-8"
    assert tools._ranges([4]) == "4"


def test_no_screenshot_means_no_cost_note():
    """A note on every reply is a note nobody reads."""
    out = report.compact({"tab_id": "tab-a", "events": []}, artifacts_dir="")
    assert "screenshot_cost" not in out


# ---------------------------------------------------------------------------
# One window, several MCP sessions: whose tab is this?
#
# The reported symptom was "one terminal holds the debug browser and the other
# cannot use it". Nothing held anything — there is no lock on the use path. All
# four entry points picked "the tab on this instance touched most recently", and
# Playwright's own input is trusted, so the host that acted last owned the tab
# for every host. These pin the way out: a tab a session opened stays its tab,
# and a tab another LIVE session claims is never navigated out from under it.
# ---------------------------------------------------------------------------


def _owners_file(tmp_path, entries):
    """An owners sidecar written by somebody else's session."""
    path = str(tmp_path / "owners.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"pins": entries}, handle)
    return path


def test_a_pin_round_trips_and_is_scoped_per_instance(tmp_path):
    """One window holds several instances, so a session wants a tab in each."""
    path = str(tmp_path / "owners.json")

    tab_owner.write_pin(path, "dev.example.com", "tab-dev")
    tab_owner.write_pin(path, "test.example.com", "tab-test")

    assert tab_owner.read_pin(path, "dev.example.com") == "tab-dev"
    assert tab_owner.read_pin(path, "test.example.com") == "tab-test"
    # A host this session never pinned is not somebody else's tab by default.
    assert tab_owner.read_pin(path, "prod.example.com") == ""


def test_a_missing_or_corrupt_pin_file_is_simply_no_pin(tmp_path):
    """Every way of not knowing means "pick a tab the normal way", never a wrong tab."""
    missing = str(tmp_path / "nope.json")
    assert tab_owner.read_pin(missing, "dev.example.com") == ""

    corrupt = str(tmp_path / "corrupt.json")
    with open(corrupt, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    assert tab_owner.read_pin(corrupt, "dev.example.com") == ""
    assert tab_owner.claimed_by_others(corrupt, "dev.example.com") == set()


def test_only_another_live_session_on_this_host_claims_a_tab(tmp_path):
    """Each condition is required, so each one is checked on its own."""
    path = _owners_file(
        tmp_path,
        {
            # Alive, another session, this host: the one real claim.
            f"other-{os.getpid()}|dev.example.com": {"tab_id": "tab-theirs", "pid": os.getpid()},
            # A process that exited: its terminal is closed, it holds nothing.
            "dead|dev.example.com": {"tab_id": "tab-dead", "pid": 2_147_400_000},
            # Another instance entirely — a different tab, not this question.
            f"other-{os.getpid()}|test.example.com": {
                "tab_id": "tab-other-host",
                "pid": os.getpid(),
            },
            # No tab id identifies no tab.
            f"nameless-{os.getpid()}|dev.example.com": {"pid": os.getpid()},
        },
    )

    assert tab_owner.claimed_by_others(path, "dev.example.com") == {"tab-theirs"}


def test_my_own_pin_is_never_a_claim_against_me(tmp_path):
    """Otherwise a session would step aside from the tab it just opened."""
    path = str(tmp_path / "owners.json")
    tab_owner.write_pin(path, "dev.example.com", "tab-mine")

    assert tab_owner.claimed_by_others(path, "dev.example.com") == set()


def test_a_pin_survives_a_tab_somebody_else_touched_more_recently(tmp_path):
    """THE fix. Recency cannot separate two MCP hosts — a pin can.

    Before this, terminal A's clicks (trusted input, via CDP) made A's tab the
    most recently touched one, and terminal B asking the same question of the
    same window was handed A's page. No error, no lock: just the wrong tab.
    """
    mine = PresencePage("https://dev.example.com/mine", last_human=1.0, tab_id="tab-mine")
    theirs = PresencePage("https://dev.example.com/theirs", last_human=9_000.0, tab_id="tab-theirs")

    picked = capture_module._active_instance_page(
        [theirs, mine], _pick_state("dev.example.com", pin="tab-mine")
    )

    assert picked.page is mine
    assert picked.mine is True
    # Without the pin the newest stamp still wins — the old rule is intact.
    assert _pick([theirs, mine], "dev.example.com") is theirs


def test_a_pin_whose_tab_is_gone_is_dropped_and_falls_back(tmp_path):
    """A pin nobody can match again must not be re-checked forever."""
    path = str(tmp_path / "owners.json")
    tab_owner.write_pin(path, "dev.example.com", "tab-closed")
    live = PresencePage("https://dev.example.com/sp", last_human=5.0, tab_id="tab-live")

    picked = capture_module._active_instance_page(
        [live], _pick_state("dev.example.com", pin="tab-closed", owners_path=path)
    )

    assert picked.page is live
    assert picked.mine is False
    assert tab_owner.read_pin(path, "dev.example.com") == ""


def test_a_pin_is_kept_when_a_tab_could_not_answer(tmp_path):
    """An unread tab may BE the pinned one — "not asked" is not "not here".

    Dropping the pin here would hand this session a brand new tab on every call
    while its own sat in front of it, unrecognised.
    """
    path = str(tmp_path / "owners.json")
    tab_owner.write_pin(path, "dev.example.com", "tab-mine")
    silent = PresencePage("https://dev.example.com/quiet")  # unarmed: no say
    other = PresencePage("https://dev.example.com/sp", last_human=5.0, tab_id="tab-other")

    picked = capture_module._active_instance_page(
        [silent, other], _pick_state("dev.example.com", pin="tab-mine", owners_path=path)
    )

    assert picked.mine is False
    assert tab_owner.read_pin(path, "dev.example.com") == "tab-mine"


def test_navigate_opens_its_own_tab_rather_than_taking_a_claimed_one(monkeypatch, tmp_path):
    """The other half of the fix: never navigate somebody else's page away."""
    theirs = CdpTab("https://dev.example.com/incident.do", last_human=5.0, tab_id="tab-theirs")
    context = CdpContext([theirs])
    _attach(monkeypatch, capture_module, context)
    path = _owners_file(
        tmp_path,
        {f"other-{os.getpid()}|dev.example.com": {"tab_id": "tab-theirs", "pid": os.getpid()}},
    )
    state = window.replace_state(_state(), owners_path=path)

    moved = capture_module.navigate(state, url="https://dev.example.com/sp")

    assert moved["new_tab"] is True
    assert moved["claimed_by_other_url"] == "https://dev.example.com/incident.do"
    # Their page was never touched.
    assert theirs.goto_urls == []
    assert theirs.url == "https://dev.example.com/incident.do"


def test_an_unclaimed_tab_is_still_reused_in_place(monkeypatch, tmp_path):
    """A single terminal must not grow a tab per navigate.

    "I have no pin" is the ordinary state of the only session in the room, and
    of the person's own tab. Stepping aside from that would fill the window with
    pages nobody asked for — the reason the rule is claims, not pins.
    """
    unclaimed = CdpTab("https://dev.example.com/home.do", last_human=5.0, tab_id="tab-free")
    context = CdpContext([unclaimed])
    _attach(monkeypatch, capture_module, context)
    path = _owners_file(
        tmp_path,
        {"dead|dev.example.com": {"tab_id": "tab-free", "pid": 2_147_400_000}},
    )
    state = window.replace_state(_state(), owners_path=path)

    moved = capture_module.navigate(state, url="https://dev.example.com/sp")

    assert moved["new_tab"] is False
    assert unclaimed.goto_urls == ["https://dev.example.com/sp"]
    # Navigating it makes it this session's, so the next call comes back here.
    assert tab_owner.read_pin(path, "dev.example.com") == "tab-free"


def test_reading_a_tab_never_claims_it(monkeypatch, tmp_path):
    """A read that lands on somebody's page must not turn into a standing claim.

    Otherwise one collision becomes permanent: the session that happened to read
    first owns the tab, which is the bug with the sides swapped.
    """
    theirs = CdpTab("https://dev.example.com/sp", last_human=5.0, tab_id="tab-theirs")
    context = CdpContext([theirs])
    _attach(monkeypatch, capture_module, context)
    path = str(tmp_path / "owners.json")
    state = window.replace_state(_state(), owners_path=path)

    capture_module.arm(state, profile="dev")

    assert tab_owner.read_pin(path, "dev.example.com") == ""


# ---------------------------------------------------------------------------
# A window closed mid-call is a state, not a stack trace
# ---------------------------------------------------------------------------


class TestWindowClosedMidCall:
    """Observed once in a real session: `open_debug_window` returned

        BrowserContext.new_page: Target page, context or browser has been closed

    The window was alive when `ensure_window` checked it and gone by the time
    `navigate` asked its context for a tab — someone closed a window that is, by
    design, sitting on their screen. Two things were wrong with that outcome: a
    Playwright internal naming a method reached the caller, and the state file
    was left describing a window that is not there, so the next call would reuse
    a dead pid.
    """

    def test_the_closed_target_family_is_recognised(self):
        for message in (
            "BrowserContext.new_page: Target page, context or browser has been closed",
            "TargetClosedError: target closed",
            "Browser has been closed",
            "Connection closed while reading from the driver",
        ):
            assert window.window_is_gone(RuntimeError(message)), message

    def test_ordinary_failures_are_not_mistaken_for_a_closed_window(self):
        """Narrow on purpose: dropping live window state puts a second Chromium
        on the screen, so only the window going away may trigger it."""
        for message in (
            "Timeout 30000ms exceeded",
            "Element is not attached to the DOM",
            "net::ERR_CONNECTION_REFUSED",
            "waiting for selector '#nope'",
        ):
            assert not window.window_is_gone(RuntimeError(message)), message

    def test_a_closed_window_clears_its_state_and_says_what_to_do(self, auth, tmp_path):
        window.write_window_state(
            auth,
            window.WindowState(
                pid=4242,
                port=9333,
                profile_dir=str(tmp_path),
                instance_url="https://dev.example.com",
                started_at=1.0,
            ),
        )
        assert window.read_window_state(auth) is not None

        result = tools._window_gone_result(
            auth, RuntimeError("Target page, context or browser has been closed")
        )

        assert result["success"] is False
        assert result["window_open"] is False
        assert result["window_closed_mid_call"] is True
        # The next call is named. The raw error named a BrowserContext method.
        assert "open_debug_window" in result["error"]
        assert "BrowserContext" not in result["error"]
        # Stale state dropped, or the next ensure_window reuses a dead pid.
        assert window.read_window_state(auth) is None

    def test_act_does_not_claim_nothing_ran(self, auth, tmp_path):
        """Steps may have run before the window went away — that is unknown, and
        the read paths' "nothing was read or changed" would be a claim nobody
        checked."""
        result = tools._window_gone_result(
            auth,
            RuntimeError("Target page, context or browser has been closed"),
            steps_outcome="unknown",
            error="The debug window was closed while these steps were running, so how "
            "many of them ran is unknown — check the record before re-running "
            "them. Its stale state has been cleared; call open_debug_window to "
            "get a window again.",
        )

        assert result["steps_outcome"] == "unknown"
        assert "unknown" in result["error"]
        assert "nothing was read or changed" not in result["error"]


# ---------------------------------------------------------------------------
# The limit: one identity per instance per window, and saying so
# ---------------------------------------------------------------------------


def _other_session_on(path, host, *, used_ago_s=40.0, pid=4242):
    import json as _json

    pins = {
        "other-session|" + host: {"tab_id": "", "pid": pid, "used_at": time.time() - used_ago_s}
    }
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump({"pins": pins}, handle)


def _alive(monkeypatch, alive=True):
    monkeypatch.setattr(tab_owner, "_is_pid_alive", lambda pid: alive)


def test_others_on_reports_a_live_session_with_how_long_ago_it_called(monkeypatch, tmp_path):
    path = str(tmp_path / "owners.json")
    _other_session_on(path, "dev.example.com", used_ago_s=40.0)
    _alive(monkeypatch)

    others = tab_owner.others_on(path, "dev.example.com")

    assert len(others) == 1
    assert others[0]["pid"] == 4242
    assert 39 <= others[0]["last_used_s"] <= 45
    # Different instance: dev and test never share an identity.
    assert tab_owner.others_on(path, "test.example.com") == []


def test_a_session_whose_process_is_gone_is_not_on_the_instance(monkeypatch, tmp_path):
    path = str(tmp_path / "owners.json")
    _other_session_on(path, "dev.example.com")
    _alive(monkeypatch, alive=False)

    assert tab_owner.others_on(path, "dev.example.com") == []


def test_presence_is_recorded_without_claiming_a_tab(tmp_path):
    path = str(tmp_path / "owners.json")

    tab_owner.touch(path, "dev.example.com")

    assert tab_owner.claimed_by_others(path, "dev.example.com") == set()
    # Our own presence is never "another session".
    assert tab_owner.others_on(path, "dev.example.com") == []


def _shared_state(tmp_path):
    import dataclasses

    return dataclasses.replace(_state(), owners_path=str(tmp_path / "owners.json"))


def _act_on(monkeypatch, tmp_path, state):
    ran = []
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))
    monkeypatch.setattr(tools, "window_impersonation_path", lambda a: _marker(tmp_path))

    def _act(state, **kw):
        ran.append(kw)
        return {
            "url": "u",
            "seq": 1,
            "events": [],
            "steps": [],
            "dialogs": [],
            "failed_step": None,
            "skipped": 0,
            "effective_user": {"user": "bob"},
        }

    monkeypatch.setattr(tools, "act", _act)
    return ran


def test_impersonating_with_another_live_session_on_the_instance_states_the_limit(
    monkeypatch, tmp_path
):
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "dev.example.com")
    _alive(monkeypatch)
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="bob")

    assert result["success"] is False
    assert result["limit"] == "one_identity_per_instance"
    assert result["other_sessions"][0]["pid"] == 4242
    assert "shared_window_ack=true" in result["error"]
    assert ran == []

    result = _act_call(
        [{"action": "impersonate", "value": "bob"}],
        confirm_impersonate="bob",
        shared_window_ack=True,
    )
    assert result["success"] is True
    assert len(ran) == 1


def test_alone_on_the_instance_there_is_no_limit_to_state(monkeypatch, tmp_path):
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "test.example.com")  # another instance
    _alive(monkeypatch)
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="bob")

    assert result["success"] is True
    assert len(ran) == 1


def test_ending_your_own_impersonation_is_free_even_when_shared(monkeypatch, tmp_path):
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "dev.example.com")
    _alive(monkeypatch)
    impersonate.write_marker(
        _marker(tmp_path),
        started_at=state.started_at,
        original="alice",
        impersonated="bob",
        owner=tab_owner.OWNER_ID,
    )
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "end_impersonation"}])

    assert result["success"] is True
    assert len(ran) == 1


def test_ending_another_sessions_impersonation_states_the_limit(monkeypatch, tmp_path):
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "dev.example.com")
    _alive(monkeypatch)
    impersonate.write_marker(
        _marker(tmp_path),
        started_at=state.started_at,
        original="alice",
        impersonated="bob",
        owner="other-session",
    )
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "end_impersonation"}])

    assert result["success"] is False
    assert "did not start" in result["error"]
    assert ran == []


def test_a_reset_with_another_live_session_on_the_instance_states_the_limit(monkeypatch, tmp_path):
    owners = str(tmp_path / "owners.json")
    _other_session_on(owners, "dev.example.com")
    _alive(monkeypatch)
    monkeypatch.setattr(tools, "window_owners_path", lambda a: owners)
    called = []
    monkeypatch.setattr(tools, "ensure_window", lambda *a, **k: called.append("opened"))

    result = tools.open_debug_window(
        _open_config(), MagicMock(), _open_params(reset=True, confirm_reset="approve")
    )

    assert result["success"] is False
    assert result["limit"] == "one_identity_per_instance"
    assert called == [], "the window is not touched"


# ---------------------------------------------------------------------------
# Idle is not busy: a running process that has not called in a while holds nothing
# ---------------------------------------------------------------------------

IDLE_AGO_S = tab_owner.BUSY_WITHIN_S + 60.0


def test_others_on_marks_a_recent_caller_busy_and_a_quiet_one_idle(monkeypatch, tmp_path):
    path = str(tmp_path / "owners.json")
    _alive(monkeypatch)

    _other_session_on(path, "dev.example.com", used_ago_s=40.0)
    assert tab_owner.others_on(path, "dev.example.com")[0]["busy"] is True
    assert tab_owner.idle_others(path, "dev.example.com") == []

    _other_session_on(path, "dev.example.com", used_ago_s=IDLE_AGO_S)
    assert tab_owner.others_on(path, "dev.example.com")[0]["busy"] is False
    assert [o["pid"] for o in tab_owner.idle_others(path, "dev.example.com")] == [4242]


def test_a_session_with_no_readable_last_call_still_counts_as_busy(monkeypatch, tmp_path):
    # An unknown last call is not proof that nobody is there.
    import json as _json

    path = str(tmp_path / "owners.json")
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump(
            {"pins": {"other-session|dev.example.com": {"tab_id": "t", "pid": 4242}}}, handle
        )
    _alive(monkeypatch)

    assert tab_owner.others_on(path, "dev.example.com")[0]["busy"] is True
    assert tab_owner.claimed_by_others(path, "dev.example.com") == {"t"}
    refusal = tab_owner.shared_window_refusal(path, "dev.example.com", "This", acknowledged=False)
    assert refusal is not None and refusal["limit"] == "one_identity_per_instance"


def test_an_idle_sessions_tab_is_free_to_use(monkeypatch, tmp_path):
    import json as _json

    path = str(tmp_path / "owners.json")
    now = time.time()
    pins = {
        "busy-session|dev.example.com": {"tab_id": "tab-busy", "pid": 1, "used_at": now - 40},
        "idle-session|dev.example.com": {
            "tab_id": "tab-idle",
            "pid": 2,
            "used_at": now - IDLE_AGO_S,
        },
    }
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump({"pins": pins}, handle)
    _alive(monkeypatch)

    assert tab_owner.claimed_by_others(path, "dev.example.com") == {"tab-busy"}


def test_an_idle_session_does_not_stop_an_impersonation_and_is_named(monkeypatch, tmp_path):
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "dev.example.com", used_ago_s=IDLE_AGO_S)
    _alive(monkeypatch)
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="bob")

    assert result["success"] is True
    assert len(ran) == 1
    overridden = result["idle_sessions_overridden"]
    assert overridden["sessions"][0]["pid"] == 4242
    assert overridden["sessions"][0]["busy"] is False
    assert "without asking" in overridden["note"]


def test_a_busy_and_an_idle_session_together_still_stop_it(monkeypatch, tmp_path):
    import json as _json

    state = _shared_state(tmp_path)
    now = time.time()
    pins = {
        "busy-session|dev.example.com": {"tab_id": "", "pid": 1, "used_at": now - 40},
        "idle-session|dev.example.com": {"tab_id": "", "pid": 2, "used_at": now - IDLE_AGO_S},
    }
    with open(state.owners_path, "w", encoding="utf-8") as handle:
        _json.dump({"pins": pins}, handle)
    _alive(monkeypatch)
    ran = _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "impersonate", "value": "bob"}], confirm_impersonate="bob")

    assert result["success"] is False
    assert [o["pid"] for o in result["other_sessions"]] == [1], "only the busy one is named"
    assert ran == []


def test_a_plain_step_does_not_report_idle_sessions(monkeypatch, tmp_path):
    # Only a session-wide change reaches other sessions' tabs; a click does not.
    state = _shared_state(tmp_path)
    _other_session_on(state.owners_path, "dev.example.com", used_ago_s=IDLE_AGO_S)
    _alive(monkeypatch)
    _act_on(monkeypatch, tmp_path, state)

    result = _act_call([{"action": "click", "selector": "#x"}])

    assert "idle_sessions_overridden" not in result


# ---------------------------------------------------------------------------
# capture._drain — a step that navigates must not take the batch down with it
# ---------------------------------------------------------------------------


class _NavigatingPage:
    """evaluate raises the way Playwright does while a document is replaced."""

    def __init__(self, failures, drained=None):
        self.failures = failures
        self.drained = drained or {"seq": 3, "tabId": "t1", "events": []}
        self.waited = 0

    def evaluate(self, script):
        if self.failures:
            self.failures -= 1
            raise RuntimeError(
                "Page.evaluate: Execution context was destroyed, most likely because of a navigation"
            )
        return self.drained

    def wait_for_load_state(self, state, timeout=None):
        self.waited += 1

    def title(self):
        raise RuntimeError("navigating")


def test_a_drain_that_collides_with_a_navigation_waits_and_reads_again():
    page = _NavigatingPage(failures=1)

    drained = capture_module._drain(page, {})

    assert page.waited == 1
    assert drained["seq"] == 3
    assert not drained.get("events_unread")


def test_a_drain_that_never_reads_is_unread_not_empty():
    drained = capture_module._drain(_NavigatingPage(failures=2), {})

    assert drained["events_unread"] is True
    assert "UNREAD" in drained["events_note"]


def test_an_unread_buffer_never_gets_the_all_clear_verdict():
    raw = {"url": "u", "events": [], "events_unread": True, "events_note": "n"}

    result = report.compact(raw, artifacts_dir="")

    assert "No browser errors" not in result["verdict"]
    assert "UNREAD" in result["verdict"]
    assert result["events_note"] == "n"


def test_a_title_read_mid_navigation_is_empty_not_a_crash():
    assert capture_module._page_title(_NavigatingPage(failures=0)) == ""


# ---------------------------------------------------------------------------
# window._reap_when_done — a closed window must stop counting as alive
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="zombies are a POSIX thing")
def test_a_window_killed_by_someone_else_stops_reading_as_alive():
    import signal
    import subprocess

    from servicenow_mcp.auth._process import _is_pid_alive

    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    window._reap_when_done(process)
    os.kill(process.pid, signal.SIGKILL)  # what a peer server's retire does

    deadline = time.time() + 5
    while _is_pid_alive(process.pid) and time.time() < deadline:
        time.sleep(0.05)
    # Unreaped, the dead window is a zombie that answers kill(pid, 0) — and
    # launch_window refused with "lost track of its debugging port" until the
    # launching server exited.
    assert not _is_pid_alive(process.pid)


# ---------------------------------------------------------------------------
# capture._element_shot — an element screenshot must not cost the batch
# ---------------------------------------------------------------------------


class _Loc:
    def __init__(self, present, visible=True, raises=None):
        self.present, self.visible, self.raises = present, visible, raises
        self.first = self

    def count(self):
        return 1 if self.present else 0

    def is_visible(self):
        return self.visible

    def screenshot(self, timeout=None):
        if self.raises:
            raise RuntimeError(self.raises + "\nCall log:\n  - noise")
        return b"png"


class _Doc:
    def __init__(self, loc):
        self._loc = loc

    def locator(self, selector):
        return self._loc


class _FramedPage(_Doc):
    def __init__(self, top, frames):
        super().__init__(top)
        self.main_frame = object()
        self.frames = [self.main_frame, *frames]


def test_an_element_inside_a_frame_is_found_there():
    page = _FramedPage(_Loc(present=False), [_Doc(_Loc(present=True))])

    raw, why = capture_module._element_shot(page, "#grid")

    assert raw == b"png" and why == ""


def test_a_hidden_element_is_reported_without_waiting_out_a_timeout():
    page = _FramedPage(_Loc(present=True, visible=False), [])

    raw, why = capture_module._element_shot(page, "#grid")

    assert raw is None and "not visible" in why


def test_a_missing_element_says_so():
    raw, why = capture_module._element_shot(_FramedPage(_Loc(present=False), []), "#grid")

    assert raw is None and "not in the page or any of its frames" in why


def test_a_failed_shot_reports_one_line_not_playwrights_call_log():
    page = _FramedPage(_Loc(present=True, raises="Timeout 5000ms exceeded."), [])

    raw, why = capture_module._element_shot(page, "#grid")

    assert raw is None and "Timeout 5000ms" in why and "Call log" not in why


def test_a_probe_timeout_is_a_miss_and_any_other_failure_is_unasked(monkeypatch):
    from servicenow_mcp.browser import health

    def _timeout(fn, timeout_s):
        raise TimeoutError("no reply")

    def _broken(fn, timeout_s):
        raise RuntimeError("cdp refused")

    monkeypatch.setattr(health, "run_off_loop", _timeout)
    assert health._probe_once(_reused_state()) is False
    monkeypatch.setattr(health, "run_off_loop", _broken)
    assert health._probe_once(_reused_state()) is None


def test_the_probe_asks_only_this_instances_tabs(monkeypatch):
    from contextlib import contextmanager

    from servicenow_mcp.browser import health

    ours = MagicMock(url="https://dev.example.com/now")
    other = MagicMock(url="https://other.example.com/")
    browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[ours, other])])

    @contextmanager
    def _cdp(endpoint):
        yield browser

    monkeypatch.setattr(health, "cdp_browser", _cdp)
    monkeypatch.setattr(health, "run_off_loop", lambda fn, timeout_s: fn())

    assert health._probe_once(_reused_state()) is True
    ours.evaluate.assert_called_once_with("1")
    other.evaluate.assert_not_called()


def test_busy_others_anywhere_sees_every_instance_but_not_this_session(tmp_path):
    import json as _json
    import os as _os
    import time as _time

    path = str(tmp_path / "owners.json")
    now = _time.time()
    pins = {
        f"{tab_owner.OWNER_ID}|dev.example.com": {"pid": _os.getpid(), "used_at": now},
        "other-1|dev.example.com": {"pid": _os.getpid(), "used_at": now - 10},
        "other-2|test.example.com": {"pid": _os.getpid(), "used_at": now - 20},
        "other-3|test.example.com": {"pid": _os.getpid(), "used_at": now - 3600},
    }
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump({"pins": pins}, handle)

    busy = tab_owner.busy_others_anywhere(path)

    assert sorted(b["host"] for b in busy) == ["dev.example.com", "test.example.com"]


def test_a_window_action_drops_cached_reads(monkeypatch):
    # A Save click or an eval'd PATCH changes records the MCP never sees; a read
    # right after used to answer from the 30 s cache with the pre-change body.
    from servicenow_mcp.tools import sn_api

    key = sn_api._cache_key(
        "https://dev.example.com",
        "sp_page",
        "id=x",
        "f",
        1,
        0,
        display_value=False,
        no_count=False,
        orderby=None,
    )
    sn_api._cache_put(key, "stale")
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: None)

    tools.act_in_debug_window(
        MagicMock(), MagicMock(), tools.ActInDebugWindowParams(actions=[{"action": "reload"}])
    )

    assert sn_api._cache_get(key) is None


def test_an_inspect_with_an_expression_drops_cached_reads_and_a_plain_one_does_not(monkeypatch):
    from servicenow_mcp.tools import sn_api

    key = sn_api._cache_key(
        "https://dev.example.com",
        "sp_page",
        "id=y",
        "f",
        1,
        0,
        display_value=False,
        no_count=False,
        orderby=None,
    )
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: None)

    sn_api._cache_put(key, "kept")
    tools.inspect_debug_window(MagicMock(), MagicMock(), tools.InspectDebugWindowParams())
    assert sn_api._cache_get(key) == "kept"

    tools.inspect_debug_window(
        MagicMock(), MagicMock(), tools.InspectDebugWindowParams(evaluate="1")
    )
    assert sn_api._cache_get(key) is None


class FakeHoppingPage(FakeSessionPage):
    """Measured: a window impersonating a user without the impersonator role is
    refused (401) the next switch; switching back to the account itself works."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.home = "alice"

    def evaluate(self, script):
        if "/api/now/ui/impersonate/" in script:
            self.posts.append(script)
            target = "alice" if "alice" in script else None
            if self.user != self.home and target != self.home:
                return {
                    "ok": True,
                    "value": {"sent": True, "ok": False, "status": 401, "had_token": True},
                    "type": "object",
                }
            self.becomes = target or self.next_user
            return {"ok": True, "value": self.response, "type": "object"}
        return super().evaluate(script)


def test_hopping_from_a_user_who_may_not_impersonate_goes_home_first(tmp_path):
    path = _marker(tmp_path)
    impersonate.write_marker(path, started_at=5.0, original="alice", impersonated="bob")
    page = FakeHoppingPage(user="bob", impersonating=True)
    page.next_user = "carol"

    out = impersonate.become(page, target="carol", marker_path=path, started_at=5.0)

    assert out["ok"] is True and out["now"] == "carol"
    assert "went back to 'alice'" in out["via_home"]
    assert len(page.posts) == 3  # refused, home, then the switch
    assert impersonate.read_marker(path, 5.0)["original"] == "alice"


def test_a_refusal_on_the_account_itself_is_not_retried(tmp_path):
    page = FakeSessionPage(
        user="alice",
        response={"sent": True, "ok": False, "status": 401, "had_token": True, "body": ""},
    )

    out = impersonate.become(page, target="bob", marker_path=_marker(tmp_path), started_at=1.0)

    assert out["ok"] is False and "impersonator" in out["error"]
    assert len(page.posts) == 1


class FakeServletPage(FakeSessionPage):
    """cache.do and friends: on the instance, but no UI booted, so no g_ck."""

    def __init__(self, tokenless_url, **kw):
        super().__init__(url=tokenless_url, **kw)
        self.tokenless_url = tokenless_url

    def evaluate(self, script):
        if "window.g_ck" in script and "/api/now/ui/impersonate/" not in script:
            return self.url != self.tokenless_url
        return super().evaluate(script)


def test_a_page_without_a_session_token_is_left_for_one_that_has_it(tmp_path):
    # Measured on cache.do: the POST went out with no token, got 401, and was
    # reported as a missing role; the caller re-signed in for nothing.
    page = FakeServletPage("https://dev.example.com/cache.do", user="alice", becomes="bob")

    out = impersonate.become(
        page,
        target="bob",
        marker_path=_marker(tmp_path),
        started_at=1.0,
        instance_host="dev.example.com",
        carrier_url="https://dev.example.com/",
    )

    assert out["ok"] is True and out["now"] == "bob"
    assert page.gotos == ["https://dev.example.com/", "https://dev.example.com/cache.do"]


def test_a_tokenless_refusal_is_not_called_a_missing_role():
    text = impersonate._explain({"status": 401, "had_token": False}, "bob")
    assert "role" not in text.split("Not a role problem")[0]
    assert "no session token" in text
    # With a token, a 401 is still the role answer.
    assert "impersonator" in impersonate._explain({"status": 401, "had_token": True}, "bob")


# ---------------------------------------------------------------------------
# act — screen=full|brief|none
# ---------------------------------------------------------------------------

_FULL_SCREEN = {
    "form": {
        "ui": "classic",
        "table": "incident",
        "sys_id": "aaaa1111bbbb2222cccc3333dddd4444",
        "number": "INC0000001",
        "new_record": False,
        "fields": ["Caller (caller_id) = alice", "State (state) = New"],
    },
    "lists": [{"table": "task", "rows": ["x"]}],
    "buttons": ["Save #sysverb_update"],
    "messages": ["info: Record updated"],
}


def _act_with_screen(monkeypatch, tmp_path, *, screen, failed_step=None):
    seen = {}
    state = _state()
    monkeypatch.setattr(tools, "find_window", lambda auth_manager: state)
    monkeypatch.setattr(tools, "window_cursor_path", lambda a: str(tmp_path / "c.json"))
    monkeypatch.setattr(tools, "window_artifacts_dir", lambda a: str(tmp_path / "artifacts"))

    def _act(state, **kw):
        seen.update(kw)
        return {
            "url": "https://dev.example.com/incident.do",
            "seq": 1,
            "events": [],
            "steps": [{"step": 1, "action": "click", "selector": "#x", "ok": failed_step is None}],
            "dialogs": [],
            "page_state": {"focused": "x"},
            "screen": dict(_FULL_SCREEN),
            "failed_step": failed_step,
            "skipped": 0,
        }

    monkeypatch.setattr(tools, "act", _act)
    params = {"actions": [{"action": "click", "selector": "#x"}]}
    if screen is not None:
        params["screen"] = screen
    result = tools.act_in_debug_window(
        SimpleNamespace(instance_url="https://dev.example.com"),
        MagicMock(),
        tools.ActInDebugWindowParams(**params),
    )
    return result, seen


def test_screen_defaults_to_full_and_sets_the_diff_baseline(monkeypatch, tmp_path):
    result, seen = _act_with_screen(monkeypatch, tmp_path, screen=None)
    assert result["screen"] == _FULL_SCREEN
    assert seen["screen_baseline"] is True


def test_screen_brief_keeps_messages_buttons_and_form_identity(monkeypatch, tmp_path):
    result, seen = _act_with_screen(monkeypatch, tmp_path, screen="brief")
    assert result["screen"] == {
        "messages": ["info: Record updated"],
        "buttons": ["Save #sysverb_update"],
        "form": {
            "ui": "classic",
            "table": "incident",
            "sys_id": "aaaa1111bbbb2222cccc3333dddd4444",
            "number": "INC0000001",
            "new_record": False,
        },
    }
    assert result["page_state"] == {"focused": "x"} and (
        result.get("steps") or result.get("ok_steps")
    )
    # The caller did not see the fields, so a later full read must not diff
    # against them.
    assert seen["screen_baseline"] is False


def test_screen_none_omits_it_but_keeps_steps_and_page_state(monkeypatch, tmp_path):
    result, seen = _act_with_screen(monkeypatch, tmp_path, screen="none")
    assert "screen" not in result
    assert result["page_state"] == {"focused": "x"} and (
        result.get("steps") or result.get("ok_steps")
    )
    assert seen["screen_baseline"] is False


def test_screen_none_still_returns_brief_on_a_failed_step(monkeypatch, tmp_path):
    result, _ = _act_with_screen(monkeypatch, tmp_path, screen="none", failed_step=1)
    assert result["failed_step"] == 1
    assert result["screen"]["messages"] == ["info: Record updated"]
    assert "fields" not in result["screen"]["form"] and "lists" not in result["screen"]


def test_an_unknown_screen_mode_is_refused_before_the_window(monkeypatch, tmp_path):
    result, seen = _act_with_screen(monkeypatch, tmp_path, screen="short")
    assert result["success"] is False and "full, brief, none" in result["error"]
    assert seen == {}


def _posts(path, head, n, gap=50):
    return [
        _xhr(i, 10_000 + i * gap, "POST", f"https://x/{path}", req_hash="cafe", head=head)
        for i in range(n)
    ]


def test_platform_read_chatter_is_not_a_duplicate_until_it_loops():
    display = "sysparm_processor=AjaxClientHelper&sysparm_name=getDisplay&sysparm_table=t"
    assert report.summarize_network(_posts("xmlhttp.do", display, 3))["duplicates"] == []
    i18n = '{"messages":["COMPLIANCE"]}'
    assert report.summarize_network(_posts("angular.do", i18n, 3))["duplicates"] == []
    looping = report.summarize_network(_posts("angular.do", i18n, report.CHATTER_LOOP_COUNT))
    assert looping["duplicates"][0]["count"] == report.CHATTER_LOOP_COUNT


def test_a_graphql_post_counts_as_a_read_only_on_positive_evidence():
    query = '{"operationName":"x","query":"query x { a }"}'
    assert report.summarize_network(_posts("api/now/graphql", query, 2))["duplicates"] == []
    unknown = '{"operationName":"x","variables":{"a":1}}'
    assert len(report.summarize_network(_posts("api/now/graphql", unknown, 2))["duplicates"]) == 1
    mutation = '{"query":"mutation save { a }"}'
    assert len(report.summarize_network(_posts("api/now/graphql", mutation, 2))["duplicates"]) == 1


def test_a_capped_timeout_is_said_with_the_way_to_wait_longer():
    from servicenow_mcp.browser import actions as acts

    asked = acts.MAX_STEP_TIMEOUT_MS + 50_000
    step = acts.normalize([{"action": "wait_for", "value": "x", "timeout_ms": asked}])[0]
    assert step["timeout_ms"] == acts.MAX_STEP_TIMEOUT_MS
    advice = acts._raise_advice(step)
    assert str(asked) in advice and "repeat the wait_for" in advice
    plain = acts.normalize([{"action": "wait_for", "value": "x", "timeout_ms": 9_000}])[0]
    assert "timeout_asked" not in plain
    assert acts._raise_advice(plain) == "Raise timeout_ms if the page is slow."


def test_a_clean_read_omits_the_artifacts_path_but_still_writes_it(tmp_path):
    events = [_xhr(2, 2, "GET", "https://x/y")]
    raw = {
        "url": "https://x/sp",
        "title": "t",
        "seq": 2,
        "events": events,
        "frames": {"observed": 0},
    }

    result = report.compact(raw, artifacts_dir=str(tmp_path / "art"))

    assert "artifacts" not in result
    assert list((tmp_path / "art").glob("events-*.json"))


def test_all_plain_steps_fold_into_ok_steps():
    block = tools._steps_block([{"step": 1, "action": "click", "ok": True, "ms": 3}])
    assert block == {"steps": [], "ok_steps": "1"}
