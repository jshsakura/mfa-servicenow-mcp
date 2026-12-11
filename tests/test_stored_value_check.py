"""A write the instance stored shorter than it was sent is said, with the limit.

Measured in a test run: a 42-character sys_script name came back as its first
40 characters with a 200; the tool said "Created business rule '<cut>'" and the
caller re-sent the same name three times.
"""

from servicenow_mcp.utils import stored_value_check as svc

NAME = "rule with a long name - RITM - assigned - xy"  # 44 chars
CUT = NAME[:40]


class _Resp:
    def __init__(self, result, status=201):
        self.status_code = status
        self._body = {"result": result}

    def json(self):
        return self._body


class _Auth:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def make_request(self, method, url, max_retries=1, **kwargs):
        if method != "GET":  # the pre-check's dictionary reads are not writes
            self.calls += 1
        return self.response


URL = "https://test.service-now.com/api/now/table/sys_script"


def test_a_cut_string_is_reported_with_both_lengths_and_what_was_lost():
    out = svc.truncations("sys_script", {"name": NAME}, {"name": CUT, "sys_id": "x"})
    assert out == [
        {
            "kind": "truncated",
            "table": "sys_script",
            "sys_id": "x",
            "field": "name",
            "sent_length": 44,
            "stored_length": 40,
            "stored": CUT,
            "lost": NAME[40:],
        }
    ]


def test_rewrites_and_whitespace_are_not_cuts():
    sent = {"name": "abc  ", "state": "Closed", "assigned_to": "alice", "order": 100}
    stored = {
        "name": "abc",
        "state": "3",
        "assigned_to": {"value": "aaaa1111bbbb2222cccc3333dddd4444"},
    }
    assert svc.truncations("t", sent, stored) == []


def test_a_field_the_response_did_not_carry_is_not_checked():
    assert svc.truncations("t", {"name": NAME}, {"sys_id": "x"}) == []


def test_the_watch_collects_per_call_and_never_changes_the_response():
    auth = _Auth(_Resp({"name": CUT, "sys_id": "x"}))
    svc.watch(auth)
    svc.watch(auth)  # idempotent
    token = svc.begin()
    response = auth.make_request("POST", URL, json={"name": NAME})
    auth.make_request("PATCH", URL + "/x", json={"name": NAME})
    notes = svc.end(token)
    assert response is auth.response and auth.calls == 2
    assert [n["field"] for n in notes] == ["name"]  # de-duplicated
    assert "first 40 of 44" in svc.describe(notes)


def test_reads_failures_and_other_apis_are_ignored():
    auth = _Auth(_Resp({"name": CUT}))
    svc.watch(auth)
    token = svc.begin()
    auth.make_request("GET", URL, json={"name": NAME})
    auth.make_request("POST", "https://test.service-now.com/api/now/cmdb/x", json={"name": NAME})
    auth.response = _Resp({"name": CUT}, status=400)
    auth.make_request("POST", URL, json={"name": NAME})
    assert svc.end(token) == []


def test_outside_a_tool_call_nothing_is_collected():
    auth = _Auth(_Resp({"name": CUT}))
    svc.watch(auth)
    auth.make_request("POST", URL, json={"name": NAME})  # no begin(): no error, no notes


# --- before the write: max_length from sys_dictionary ----------------------

import pytest  # noqa: E402


class _Dict:
    """Answers the two reads the pre-check makes, and records writes."""

    def __init__(self, *, fail=False, response=None):
        self.fail = fail
        self.writes = 0
        self.gets = 0
        self.response = response or _Resp({"name": CUT})

    def make_request(self, method, url, max_retries=1, **kwargs):
        if method == "GET":
            self.gets += 1
            if self.fail:
                return _Resp(None, status=403)
            query = kwargs["params"]["sysparm_query"]
            if "sys_db_object" in url:
                parent = "sys_metadata" if query == "name=sys_script" else ""
                return _Resp([{"super_class.name": parent}], status=200)
            return _Resp(
                [
                    {"name": "sys_metadata", "element": "sys_name", "max_length": "255"},
                    {"name": "sys_script", "element": "name", "max_length": "40"},
                ],
                status=200,
            )
        self.writes += 1
        return self.response


@pytest.fixture(autouse=True)
def _fresh_limits():
    svc._LIMITS.clear()
    svc._CHAINS.clear()
    svc._TYPES.clear()


def test_an_over_long_value_is_refused_before_anything_is_sent():
    auth = _Dict()
    svc.watch(auth)
    token = svc.begin()
    with pytest.raises(
        svc.FieldTooLong, match="sys_script.name is 44 characters, its column holds 40"
    ):
        auth.make_request("POST", URL, json={"name": NAME})
    svc.end(token)
    assert auth.writes == 0


def test_a_value_that_fits_is_sent_and_limits_are_read_once_per_table():
    auth = _Dict(response=_Resp({"name": "short"}))
    svc.watch(auth)
    token = svc.begin()
    auth.make_request("POST", URL, json={"name": "short", "sys_name": "x" * 200})
    reads = auth.gets
    auth.make_request("PATCH", URL + "/x", json={"name": "short"})
    svc.end(token)
    assert auth.writes == 2 and auth.gets == reads


def test_an_unreadable_dictionary_never_blocks_and_is_not_cached():
    auth = _Dict(fail=True)
    svc.watch(auth)
    token = svc.begin()
    auth.make_request("POST", URL, json={"name": NAME})  # sent, unchecked
    notes = svc.end(token)
    assert auth.writes == 1
    assert svc._LIMITS == {}
    # ...and the after-check still reports the cut it can see.
    assert [n["field"] for n in notes] == ["name"]


def test_an_inherited_limit_applies():
    limits = svc._limits(_Dict().make_request, "https://test.service-now.com", "sys_script")
    assert limits == {"sys_name": 255, "name": 40}
    assert svc.too_long({"sys_name": "y" * 256}, limits)[0]["max_length"] == 255


# --- after the write: sent vs stored, judged by type on a read-back ----------


class _Record:
    """A record store: the write echoes raw values, the read-back gives both."""

    def __init__(self, stored, types, *, types_fail=False):
        self.stored = stored  # field -> (value, display_value)
        self.types = types
        self.types_fail = types_fail
        self.reads = 0

    def make_request(self, method, url, max_retries=1, **kwargs):
        if method != "GET":
            row = {f: v for f, (v, _d) in self.stored.items()}
            return _Resp({"sys_id": "aaaa1111bbbb2222cccc3333dddd4444", **row})
        if "sys_db_object" in url:
            return _Resp([{"super_class.name": ""}], status=200)
        if "sys_dictionary" in url:
            if self.types_fail:
                return _Resp(None, status=403)
            return _Resp(
                [
                    {"name": "incident", "element": f, "internal_type": t}
                    for f, t in self.types.items()
                ],
                status=200,
            )
        self.reads += 1
        fields = kwargs["params"]["sysparm_fields"].split(",")
        return _Resp(
            {f: {"value": self.stored[f][0], "display_value": self.stored[f][1]} for f in fields},
            status=200,
        )


INC = "https://test.service-now.com/api/now/table/incident"


def _write(rec, sent):
    svc.watch(rec)
    token = svc.begin()
    rec.make_request("POST", INC, json=sent)
    return svc.end(token)


def test_conversions_the_platform_makes_are_not_reported():
    rec = _Record(
        {
            "state": ("1", "New"),
            "caller_id": ("aaaa1111bbbb2222cccc3333dddd4444", "Alice Example"),
            "watch_list": ("b,a", "B, A"),
            "impact": ("1.50", "1.50"),
            "work_notes": ("", ""),
            "opened_at": ("2026-12-11 00:00:00", "2026-12-11 09:00:00"),
        },
        {
            "state": "integer",
            "caller_id": "reference",
            "watch_list": "glide_list",
            "impact": "decimal",
            "work_notes": "journal_input",
            "opened_at": "glide_date_time",
        },
    )
    sent = {
        "state": "New",
        "caller_id": "alice example",
        "watch_list": "a,b",
        "impact": "1.5",
        "work_notes": "hello",
        "opened_at": "2026-12-11",
    }
    assert _write(rec, sent) == []


def test_a_value_the_instance_ignored_is_reported_as_dropped():
    rec = _Record({"assignment_group": ("", "")}, {"assignment_group": "reference"})
    notes = _write(rec, {"assignment_group": "Network Team"})
    assert [(n["kind"], n["field"]) for n in notes] == [("dropped", "assignment_group")]
    assert "stored EMPTY" in svc.describe(notes)


def test_a_value_stored_as_something_else_is_reported_with_both():
    rec = _Record({"category": ("inquiry", "Inquiry / Help")}, {"category": "string"})
    notes = _write(rec, {"category": "network"})
    assert notes[0]["kind"] == "differs"
    assert "sent 'network' but stored 'Inquiry / Help' (inquiry)" in svc.describe(notes)


def test_nothing_is_judged_when_the_column_types_could_not_be_read():
    rec = _Record({"category": ("inquiry", "Inquiry")}, {}, types_fail=True)
    assert _write(rec, {"category": "network"}) == []
    assert rec.reads == 0


def test_a_matching_write_costs_no_extra_read():
    rec = _Record({"short_description": ("same", "same")}, {"short_description": "string"})
    assert _write(rec, {"short_description": "same"}) == []
    assert rec.reads == 0
