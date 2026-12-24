"""manage_changeset set_parent: putting update sets under one parent (a batch).

The fake is an in-memory instance: PATCH changes the store the reads answer
from, so each write is judged by what the store holds, as the tool does.
"""

from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from servicenow_mcp.services import changeset as svc
from servicenow_mcp.tools.changeset_tools import ManageChangesetParams, manage_changeset
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig

PARENT = "aaaa1111bbbb2222cccc3333dddd0000"
C1 = "aaaa1111bbbb2222cccc3333dddd0001"
C2 = "aaaa1111bbbb2222cccc3333dddd0002"
C3 = "aaaa1111bbbb2222cccc3333dddd0003"
GONE = "aaaa1111bbbb2222cccc3333dddd0009"
APP_A = "ffff1111bbbb2222cccc3333dddd000a"
APP_B = "ffff1111bbbb2222cccc3333dddd000b"
ME = "alice"


def _config():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC, basic=BasicAuthConfig(username="admin", password="password")
        ),
    )


class Instance:
    def __init__(self):
        self.sets = {
            PARENT: self._set(PARENT, "Release batch", "in progress", APP_A, ME),
            C1: self._set(C1, "Sprint 1", "complete", APP_A, ME),
            C2: self._set(C2, "Sprint 2", "complete", APP_B, ME),
            C3: self._set(C3, "Sprint 3", "complete", APP_B, "bob"),
        }
        self.refuse = set()  # sys_ids whose PATCH answers 403
        self.drop = set()  # sys_ids whose PATCH answers 200 and stores nothing
        self.patched = []
        self.app_calls = []
        self.session_app = APP_A
        self.auth = MagicMock()
        self.auth.get_headers.return_value = {}
        self.auth.make_request.side_effect = self.request

    @staticmethod
    def _set(sys_id, name, state, app, author):
        return {
            "sys_id": sys_id,
            "name": name,
            "state": state,
            "application": app,
            "application.name": f"app {app[-1]}",
            "sys_created_by": author,
            "parent": "",
            "base_update_set": "",
        }

    def query_page(self, config, auth, *, table, query, **kw):
        ids = query.partition("sys_idIN")[2].split(",")
        rows = [dict(self.sets[i]) for i in ids if i in self.sets]
        return rows, len(rows)

    def request(self, method, url, json=None, **kw):
        sys_id = url.rsplit("/", 1)[1]
        self.patched.append(sys_id)
        resp = MagicMock()
        if sys_id in self.refuse:
            err = RuntimeError("403")
            err.response = MagicMock(status_code=403)
            resp.raise_for_status.side_effect = err
            return resp
        if sys_id not in self.drop:
            self.sets[sys_id]["parent"] = json["parent"]
            self.sets[sys_id]["base_update_set"] = json["parent"]
        resp.json.return_value = {"result": dict(self.sets[sys_id])}
        return resp


@pytest.fixture
def inst():
    instance = Instance()
    with (
        patch.object(svc, "sn_query_page", side_effect=instance.query_page),
        patch("servicenow_mcp.tools.sn_api._authenticated_user", return_value=ME),
        patch.object(svc, "invalidate_query_cache"),
    ):
        yield instance


def _call(inst, **kw):
    return manage_changeset(
        _config(), inst.auth, ManageChangesetParams(action="set_parent", changeset_id=PARENT, **kw)
    )


def test_dry_run_lists_every_set_and_writes_nothing(inst):
    out = _call(inst, child_ids=[C1, C2, C3], dry_run=True)
    assert out["written"] is False and inst.patched == []
    assert out["to_change"] == 3
    assert out["sets"]["columns"][:5] == ["sys_id", "name", "state", "application", "created_by"]
    assert [r[1] for r in out["sets"]["data"]] == ["Sprint 1", "Sprint 2", "Sprint 3"]
    assert out["approvals"] == {"confirm_other_author": "bob"}
    assert "bob" in out["needs"][0]


def test_another_authors_set_needs_their_name(inst):
    out = _call(inst, child_ids=[C1, C3])
    assert out["success"] is False and inst.patched == []
    assert "confirm_other_author='bob'" in out["message"]


def test_every_child_is_written_and_judged_by_what_was_stored(inst):
    out = _call(inst, child_ids=[C1, C2, C3], confirm_other_author="bob")
    assert out["success"] is True and out["changed"] == 3
    assert all(inst.sets[c]["parent"] == PARENT for c in (C1, C2, C3))
    assert out["base_update_set_stored"] == {PARENT: 3}


def test_a_refused_and_a_dropped_write_are_reported_and_the_rest_still_land(inst):
    inst.refuse.add(C1)
    inst.drop.add(C2)
    out = _call(inst, child_ids=[C1, C2, C3], confirm_other_author="bob")
    assert out["success"] is False and out["changed"] == 1
    why = {f["sys_id"]: f["why"] for f in out["failed"]}
    assert why[C1] == "HTTP 403"
    assert "stored parent=empty" in why[C2]
    assert inst.sets[C3]["parent"] == PARENT


def test_a_set_already_under_the_parent_is_not_written_again(inst):
    inst.sets[C1]["parent"] = PARENT
    out = _call(inst, child_ids=[C1, C2])
    assert inst.patched == [C2]
    assert out["already_under_parent"] == 1 and out["changed"] == 1


def test_a_missing_set_refuses_the_whole_batch(inst):
    out = _call(inst, child_ids=[C1, GONE])
    assert out["success"] is False and out["missing"] == [GONE]
    assert inst.patched == []


def test_a_loop_is_refused(inst):
    inst.sets[PARENT]["parent"] = C1
    out = _call(inst, child_ids=[C1])
    assert out["success"] is False and "loop" in out["message"]
    assert _call(inst, child_ids=[PARENT, C2])["success"] is False
    assert inst.patched == []


def test_the_session_switches_once_per_application(inst):
    from servicenow_mcp.tools import session_context_tools as sct

    def get_current(config, auth, endpoint):
        if endpoint == sct._APP_ENDPOINT:
            return {"sys_id": inst.session_app, "name": "app"}
        return {"sys_id": "aaaa1111bbbb2222cccc3333dddd8888", "name": "their set"}

    def ensure_app(config, auth, app_id):
        inst.app_calls.append(app_id)
        inst.session_app = app_id
        return {"switched": True, "success": True}

    with (
        patch.object(sct, "_is_browser_auth", return_value=True),
        patch.object(sct, "_get_current", get_current),
        patch.object(sct, "ensure_current_app", ensure_app),
        patch.object(sct, "ensure_current_update_set", return_value={"switched": True}),
    ):
        out = _call(inst, child_ids=[C1, C2, C3], confirm_other_author="bob")
    assert out["changed"] == 3
    # C1 is in the session's own app; C2 and C3 share one switch there and back.
    assert inst.app_calls == [APP_B, APP_A]
    assert "session" not in out


@pytest.mark.parametrize(
    "kw, expect",
    [
        ({}, "child_ids is required"),
        ({"child_ids": ["Sprint 1"]}, "32-character sys_ids"),
        ({"child_ids": [f"{i:032x}" for i in range(svc.MAX_PARENT_BATCH + 1)]}, "split the batch"),
    ],
)
def test_bad_arguments_are_refused_before_any_read(kw, expect):
    with pytest.raises(ValidationError, match=expect):
        ManageChangesetParams(action="set_parent", changeset_id=PARENT, **kw)
