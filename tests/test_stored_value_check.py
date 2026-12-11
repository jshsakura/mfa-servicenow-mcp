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
        self.calls += 1
        return self.response


URL = "https://test.service-now.com/api/now/table/sys_script"


def test_a_cut_string_is_reported_with_both_lengths_and_what_was_lost():
    out = svc.truncations("sys_script", {"name": NAME}, {"name": CUT, "sys_id": "x"})
    assert out == [
        {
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
