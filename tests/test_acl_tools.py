"""manage_acl: checks before it writes, never lets a dropped condition open a table."""

from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from servicenow_mcp.policies.write_guards import _is_read_only
from servicenow_mcp.tools import acl_tools as at
from servicenow_mcp.tools.acl_tools import ManageAclParams, manage_acl

ACL = "aaaa1111bbbb2222cccc3333dddd0001"
ROLE_A = "aaaa1111bbbb2222cccc3333dddd00a1"
ROLE_B = "aaaa1111bbbb2222cccc3333dddd00b2"


class World:
    def __init__(self):
        self.tables = {"u_widget_log"}
        self.columns = {"u_widget_log": {"sys_id", "u_company", "u_name"}}
        self.roles = {"itil": ROLE_A, "u_widget_reader": ROLE_B}
        self.acls = {}
        self.links = {}
        self.writes = []
        self.strict = "true"
        self.elevated = True

    def read(self, config, auth, table, query, fields, limit=200):
        if table == "sys_db_object":
            name = query.split("name=")[1]
            return [{"sys_id": "x"}] if name in self.tables else []
        if table == "sys_user_role":
            names = query.split("nameIN")[1].split(",")
            return [{"name": n, "sys_id": self.roles[n]} for n in names if n in self.roles]
        if table == "sys_properties":
            return [{"value": self.strict}]
        if table == "sys_security_acl_role":
            ids = query.split("sys_security_aclIN")[1].split(",")
            return [
                {
                    "sys_id": link,
                    "sys_security_acl": acl,
                    "sys_user_role": rid,
                    "sys_user_role.name": rname,
                }
                for link, (acl, rid, rname) in self.links.items()
                if acl in ids
            ]
        if table == "sys_security_acl":
            if query.startswith("sys_id="):
                sid = query.split("=")[1]
                return [dict(self.acls[sid], sys_id=sid)] if sid in self.acls else []
            if query.startswith("name=") and "^operation=" in query:
                parts = dict(p.split("=", 1) for p in query.split("^"))
                return [
                    dict(a, sys_id=s)
                    for s, a in self.acls.items()
                    if a["name"] == parts["name"] and a["operation"] == parts["operation"]
                ]
            return [dict(a, sys_id=s) for s, a in self.acls.items()]
        return []

    def request(self, config, auth, method, path, data=None):
        if not self.elevated:
            raise at._NeedsElevation("ACL Exception Update Failed due to security constraints")
        self.writes.append((method, path, data))
        table = path.split("/")[0]
        if method == "POST" and table == "sys_security_acl":
            self.acls[ACL] = dict(data)
            return {"sys_id": ACL}
        if method == "POST" and table == "sys_security_acl_role":
            link = f"link{len(self.links)}"
            name = next(n for n, i in self.roles.items() if i == data["sys_user_role"])
            self.links[link] = (data["sys_security_acl"], data["sys_user_role"], name)
            return {"sys_id": link}
        if method == "PATCH":
            self.acls[path.split("/")[1]].update(data)
            return {}
        if method == "DELETE" and table == "sys_security_acl_role":
            self.links.pop(path.split("/")[1])
        elif method == "DELETE":
            self.acls.pop(path.split("/")[1])
        return {}


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(at, "_read", w.read)
    monkeypatch.setattr(at, "_request", w.request)
    monkeypatch.setattr(at, "table_columns", lambda c, a, t: w.columns.get(t))

    def unknown(c, a, table, query):
        names = [p.split("=")[0].split("IN")[0] for p in query.split("^") if p]
        return [n for n in names if n not in w.columns.get(table, set())]

    monkeypatch.setattr(at, "unknown_query_fields", unknown)
    return w


def call(**kw):
    return manage_acl(MagicMock(), MagicMock(), ManageAclParams(**kw))


def create(**kw):
    base = {"action": "create", "table": "u_widget_log", "operation": "read", "roles": ["itil"]}
    base.update(kw)
    return call(**base)


def test_list_is_the_only_read_action():
    assert _is_read_only("manage_acl", {"action": "list"})
    for action in ("create", "update", "delete"):
        assert not _is_read_only("manage_acl", {"action": action})


def test_an_acl_with_no_role_and_no_condition_is_refused():
    with pytest.raises(ValidationError, match="every"):
        ManageAclParams(action="create", table="u_widget_log", operation="read")


def test_first_call_previews_and_names_the_elevation(world):
    out = create()
    assert out["approval_required"] is True
    assert "confirm_acl='u_widget_log:read'" in out["message"]
    assert out["elevation"].startswith("required")
    assert world.writes == []


def test_a_condition_on_an_unknown_column_is_refused(world):
    out = create(condition="u_compny=abc", confirm_acl="u_widget_log:read")
    assert out["success"] is False and "DROP" in out["message"]
    assert world.writes == []


@pytest.mark.parametrize(
    "kw,text",
    [
        ({"table": "u_missing"}, "does not exist"),
        ({"field": "u_nope"}, "has no column u_nope"),
        ({"roles": ["no_such_role"]}, "No role named no_such_role"),
    ],
)
def test_bad_targets_are_refused_before_writing(world, kw, text):
    out = create(confirm_acl="x", **kw)
    assert out["success"] is False and text in out["message"]
    assert world.writes == []


def test_create_writes_the_acl_and_its_roles_then_reads_them_back(world):
    out = create(
        field="u_name", roles=["itil", "u_widget_reader"], confirm_acl="u_widget_log.u_name:read"
    )
    assert out["success"] is True, out
    acl = world.writes[0][2]
    assert acl["name"] == "u_widget_log.u_name" and acl["operation"] == "read"
    assert acl["type"] == "record" and acl["advanced"] == "false"
    assert out["acl"]["roles"] == ["itil", "u_widget_reader"]


def test_a_duplicate_acl_points_at_update(world):
    world.acls[ACL] = {"name": "u_widget_log", "operation": "read", "decision_type": "allow"}
    out = create(confirm_acl="u_widget_log:read")
    assert out["success"] is False and "action='update'" in out["message"]


def test_an_unelevated_session_gets_a_named_refusal(world):
    world.elevated = False
    out = create(confirm_acl="u_widget_log:read")
    assert out["error"] == "ELEVATION_REQUIRED"
    assert "Nothing was written" in out["message"]
    # Which session: elevating in a debug window does not reach an API write.
    assert "a debug window is a separate session" in out["message"]


def test_update_replaces_the_role_set(world):
    world.acls[ACL] = {"name": "u_widget_log", "operation": "read", "decision_type": "allow"}
    world.links["link0"] = (ACL, ROLE_A, "itil")
    preview = call(action="update", acl_id=ACL, roles=["u_widget_reader"])
    assert preview["roles_added"] == ["u_widget_reader"] and preview["roles_removed"] == ["itil"]
    out = call(
        action="update", acl_id=ACL, roles=["u_widget_reader"], confirm_acl="u_widget_log:read"
    )
    assert out["success"] is True, out
    assert out["acl"]["roles"] == ["u_widget_reader"]


def test_removing_every_role_without_a_condition_is_refused(world):
    world.acls[ACL] = {"name": "u_widget_log", "operation": "read", "decision_type": "allow"}
    out = call(action="update", acl_id=ACL, roles=[], confirm_acl="u_widget_log:read")
    assert out["success"] is False and "every signed-in user" in out["message"]


def test_delete_removes_links_then_the_acl(world):
    world.acls[ACL] = {"name": "u_widget_log", "operation": "read", "decision_type": "allow"}
    world.links["link0"] = (ACL, ROLE_A, "itil")
    assert call(action="delete", acl_id=ACL)["approval_required"] is True
    out = call(action="delete", acl_id=ACL, confirm_acl="u_widget_log:read")
    assert out == {"success": True, "deleted": "u_widget_log:read", "verified_gone": True}
    assert [w[0] for w in world.writes] == ["DELETE", "DELETE"]
