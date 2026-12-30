"""manage_portal_action — Employee Center action records, one per call, read back."""

import itertools
from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.tools import portal_action_tools as pa
from servicenow_mcp.tools.portal_action_tools import ManagePortalActionParams, manage_portal_action
from servicenow_mcp.utils.config import ServerConfig

SCOPE = "aaaa1111bbbb2222cccc3333dddd4444"
TYPE_ID = "bbbb2222cccc3333dddd4444eeee5555"
GROUP_ID = "cccc3333dddd4444eeee5555ffff6666"
_NEW_IDS = [f"{c * 4}{d * 4}" * 4 for c, d in zip("0123456789", "fedcba9876", strict=True)]


class FakeServer:
    """Tables of rows behind sn_query_page; POST/PATCH write into them."""

    def __init__(self, rows=None, drop_on_write=(), scope_lands=SCOPE, fail_read=None):
        self.tables = {}
        for table, row in rows or []:
            self.tables.setdefault(table, []).append({"sys_scope": SCOPE, **row})
        # Mimics the Employee Center BR: inserting an action adds a blank
        # string parameter per name in its type's server_parameters.
        self.br_stub_names = []
        self.drop = set(drop_on_write)
        self.scope_lands = scope_lands
        self.fail_read = fail_read
        self.writes = []
        self.fail_delete = set()
        self.keep_on_delete = set()
        self._ids = itertools.cycle(_NEW_IDS)

    def query(self, config, auth, *, table, query, fields, **kw):
        if self.fail_read == table:
            raise RuntimeError("403 Forbidden")
        # Encoded-query semantics the tool relies on: AND of "^", OR of "^OR",
        # field=value and fieldISEMPTY. Anything else fails loudly rather than
        # matching (a fake that ignores a term would hide the real drop).
        groups = []
        for term in (t for t in query.split("^") if t):
            if term.startswith("OR"):
                groups[-1].append(term[2:])
            else:
                groups.append([term])

        def hit(row, term):
            if term.endswith("ISEMPTY"):
                return str(row.get(term[: -len("ISEMPTY")], "")) == ""
            key, eq, value = term.partition("=")
            assert eq, f"fake server does not understand {term!r}"
            return str(row.get(key, "")) == value

        rows = [
            r for r in self.tables.get(table, []) if all(any(hit(r, t) for t in g) for g in groups)
        ]
        return [dict(r) for r in rows], len(rows)

    def request(self, method, url, json=None, **kw):
        self.writes.append((method, url, json))
        body = {k: v for k, v in (json or {}).items() if k not in self.drop}
        parts = url.split("/api/now/table/")[1].split("/")
        table = parts[0]
        if method == "POST":
            row = {"sys_id": next(self._ids), "sys_scope": self.scope_lands, **body}
            self.tables.setdefault(table, []).append(row)
            if table == "sn_ex_sp_action":
                for name in self.br_stub_names:
                    self.tables.setdefault("sn_ex_sp_action_parameter", []).append(
                        {
                            "sys_id": next(self._ids),
                            "name": name,
                            "action": row["sys_id"],
                            "parameter_type": "string",
                            "is_client": "false",
                            "sys_scope": self.scope_lands,
                        }
                    )
        elif method == "DELETE":
            if parts[1] in self.fail_delete:
                raise RuntimeError("403 delete denied")
            row = {}
            if parts[1] not in self.keep_on_delete:
                self.tables[table] = [r for r in self.tables[table] if r["sys_id"] != parts[1]]
        else:
            row = next(r for r in self.tables[table] if r["sys_id"] == parts[1])
            row.update(body)
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"result": row}
        return resp


@pytest.fixture
def cfg():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
    )


def _call(server, cfg, **kw):
    auth = MagicMock()
    auth.get_headers.return_value = {}
    auth.make_request.side_effect = server.request
    with (
        patch.object(pa, "sn_query_page", side_effect=server.query),
        patch.object(pa, "invalidate_query_cache"),
        patch.object(pa, "align_session_for_create", return_value={}) as align,
    ):
        result = manage_portal_action(cfg, auth, ManagePortalActionParams(**kw))
    result["_align"] = align
    return result


def _type_row():
    return ("sn_ex_sp_action_type", {"sys_id": TYPE_ID, "name": "Sample type"})


class TestCreate:
    def test_type_created_active_and_verified(self, cfg):
        s = FakeServer()
        r = _call(
            s,
            cfg,
            action="create",
            kind="type",
            scope=SCOPE,
            fields={"name": "Sample type", "server_script": "(function(){\r\n})();"},
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][2]["active"] == "true"
        assert "preview_delete" in r["undo"] and r["sys_id"] in r["undo"]
        assert r["_align"].call_args.kwargs["scope"] == SCOPE

    def test_action_with_parameters_resolves_type_by_name(self, cfg):
        s = FakeServer(rows=[_type_row()])
        r = _call(
            s,
            cfg,
            action="create",
            kind="action",
            scope=SCOPE,
            fields={"name": "Do it", "table": "sc_req_item", "action_type": "Sample type"},
            parameters=[
                {
                    "name": "sys_id",
                    "parameter_type": "table",
                    "table": "sc_req_item",
                    "field": "sys_id",
                },
                {"name": "targetStage", "parameter_type": "string", "text": "complete"},
            ],
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][2]["action_type"] == TYPE_ID
        params = [w[2] for w in s.writes[1:]]
        assert [p["name"] for p in params] == ["sys_id", "targetStage"]
        assert all(p["action"] == r["sys_id"] for p in params)
        assert len(r["created"]) == 3

    def test_dry_run_writes_nothing_and_does_not_switch_scope(self, cfg):
        s = FakeServer()
        r = _call(
            s, cfg, action="create", kind="group", scope=SCOPE, fields={"name": "G"}, dry_run=True
        )
        assert r["dry_run"] and s.writes == []
        r["_align"].assert_not_called()

    def test_duplicate_is_refused(self, cfg):
        s = FakeServer(rows=[_type_row()])
        r = _call(s, cfg, action="create", kind="type", scope=SCOPE, fields={"name": "Sample type"})
        assert r["success"] is False and r["existing_sys_ids"] == [TYPE_ID] and s.writes == []

    def test_duplicate_card_with_an_encoded_query_condition_is_refused(self, cfg):
        # `conditions` IS an encoded query. Its `^` was stripped before querying,
        # so the filter searched for a string no row holds and the check always
        # said "no duplicate" — a second identical My Items card got created.
        cond = "active=true^opened_by=javascript:gs.getUserID()"
        config_id = "dddd4444eeee5555ffff6666aaaa7777"
        existing = "eeee5555ffff6666aaaa7777bbbb8888"
        s = FakeServer(
            rows=[
                (
                    "sn_ex_sp_activity_config_detail",
                    {
                        "sys_id": existing,
                        "activity_configuration": config_id,
                        "table": "incident",
                        "conditions": cond + "^EQ",
                    },
                )
            ]
        )
        fields = {
            "activity_configuration": config_id,
            "table": "incident",
            "conditions": cond,
            "order": "100",
        }
        r = _call(s, cfg, action="create", kind="activity_detail", scope=SCOPE, fields=fields)
        assert r["success"] is False and r["existing_sys_ids"] == [existing]
        assert s.writes == []

        other = {**fields, "conditions": "active=true^opened_by=other"}
        r = _call(s, cfg, action="create", kind="activity_detail", scope=SCOPE, fields=other)
        assert "existing_sys_ids" not in r

    def test_duplicate_single_condition_stored_with_eq_is_refused(self, cfg):
        # No "^" in the value, so it was filtered server-side by exact match —
        # and missed the stored "active=true^EQ" the condition builder writes.
        config_id = "dddd4444eeee5555ffff6666aaaa7777"
        existing = "eeee5555ffff6666aaaa7777bbbb8888"
        s = FakeServer(
            rows=[
                (
                    "sn_ex_sp_activity_config_detail",
                    {
                        "sys_id": existing,
                        "activity_configuration": config_id,
                        "table": "incident",
                        "conditions": "active=true^EQ",
                    },
                )
            ]
        )
        fields = {
            "activity_configuration": config_id,
            "table": "incident",
            "conditions": "active=true",
            "order": "100",
        }
        r = _call(s, cfg, action="create", kind="activity_detail", scope=SCOPE, fields=fields)
        assert r["success"] is False and r["existing_sys_ids"] == [existing]
        assert s.writes == []

    def test_rows_the_session_cannot_read_are_said_not_cleared(self, cfg):
        s = FakeServer()
        real_query = s.query

        def query_with_hidden_rows(*a, **kw):
            rows, total = real_query(*a, **kw)
            return rows, (
                total + 3 if kw.get("table") == "sn_ex_sp_activity_config_detail" else total
            )

        s.query = query_with_hidden_rows
        fields = {
            "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
            "table": "incident",
            "conditions": "active=true",
            "order": "100",
        }
        r = _call(
            s,
            cfg,
            action="create",
            kind="activity_detail",
            scope=SCOPE,
            fields=fields,
            dry_run=True,
        )
        assert r["success"] and "not readable by this session" in r["duplicate_check"]

    def test_a_server_count_past_the_cap_refuses_even_on_a_short_page(self, cfg):
        # 500 share the other keys, 50 of the first page hidden by ACL: rows
        # past 200 were never fetched, so "hidden by ACL" would be a false story.
        s = FakeServer()
        real_query = s.query

        def query(*a, **kw):
            rows, total = real_query(*a, **kw)
            if kw.get("table") == "sn_ex_sp_activity_config_detail":
                return rows, 500
            return rows, total

        s.query = query
        fields = {
            "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
            "table": "incident",
            "conditions": "active=true",
            "order": "100",
        }
        r = _call(s, cfg, action="create", kind="activity_detail", scope=SCOPE, fields=fields)
        assert r["success"] is False and "cannot be ruled out" in r["message"]
        assert s.writes == []

    def test_a_key_the_server_did_not_return_refuses(self, cfg):
        s = FakeServer(
            rows=[
                (
                    "sn_ex_sp_activity_config_detail",
                    {
                        "sys_id": "eeee5555ffff6666aaaa7777bbbb8888",
                        "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
                        "table": "incident",
                    },
                )
            ]
        )
        fields = {
            "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
            "table": "incident",
            "conditions": "active=true",
            "order": "100",
        }
        r = _call(s, cfg, action="create", kind="activity_detail", scope=SCOPE, fields=fields)
        assert r["success"] is False and "could not read conditions" in r["message"]
        assert s.writes == []

    def test_duplicate_check_capped_by_the_scan_refuses(self, cfg):
        rows = [
            (
                "sn_ex_sp_activity_config_detail",
                {
                    "sys_id": f"{i:04x}" * 8,
                    "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
                    "table": "incident",
                    "conditions": f"n={i}",
                },
            )
            for i in range(pa._DUP_SCAN_LIMIT)
        ]
        s = FakeServer(rows=rows)
        r = _call(
            s,
            cfg,
            action="create",
            kind="activity_detail",
            scope=SCOPE,
            fields={
                "activity_configuration": "dddd4444eeee5555ffff6666aaaa7777",
                "table": "incident",
                "conditions": "a=1^b=2",
                "order": "100",
            },
        )
        assert r["success"] is False and "cannot be ruled out" in r["message"]
        assert s.writes == []

    def test_unreadable_duplicate_check_refuses(self, cfg):
        """An unread table must never read as 'no duplicate'."""
        s = FakeServer(fail_read="sn_ex_sp_action_group")
        r = _call(s, cfg, action="create", kind="group", scope=SCOPE, fields={"name": "G"})
        assert r["success"] is False and "403" in r["message"] and s.writes == []

    def test_unknown_reference_name_is_refused(self, cfg):
        s = FakeServer()
        r = _call(
            s,
            cfg,
            action="create",
            kind="link",
            scope=SCOPE,
            fields={"group": "Nope", "action": "X", "order": 100, "action_visibility": "adv"},
        )
        assert r["success"] is False and "Nope" in r["message"] and s.writes == []

    def test_record_landing_in_another_scope_is_not_confirmed(self, cfg):
        s = FakeServer(scope_lands="global")
        r = _call(s, cfg, action="create", kind="group", scope=SCOPE, fields={"name": "G"})
        assert r["success"] and r["complete"] is False
        assert any("sys_scope" in p for p in r["missing"])

    def test_dropped_field_is_reported(self, cfg):
        s = FakeServer(drop_on_write={"script"})
        s.tables["sn_ex_sp_action_group"] = [{"sys_id": GROUP_ID, "name": "G"}]
        s.tables["sn_ex_sp_action"] = [{"sys_id": TYPE_ID, "name": "A"}]
        r = _call(
            s,
            cfg,
            action="create",
            kind="link",
            scope=SCOPE,
            fields={
                "group": "G",
                "action": "A",
                "order": 100,
                "action_visibility": "adv",
                "primary": True,
                "script": "answer = true;",
            },
        )
        assert r["complete"] is False and any("script" in p for p in r["missing"])
        assert "preview_delete" in r["undo"]

    def test_align_failure_aborts_before_write(self, cfg):
        s = FakeServer()
        auth = MagicMock()
        auth.make_request.side_effect = s.request
        err = {"success": False, "error": "scope_switch_failed"}
        with (
            patch.object(pa, "sn_query_page", side_effect=s.query),
            patch.object(pa, "invalidate_query_cache"),
            patch.object(pa, "align_session_for_create", return_value={"error": err}),
        ):
            r = manage_portal_action(
                cfg,
                auth,
                ManagePortalActionParams(
                    action="create", kind="group", scope=SCOPE, fields={"name": "G"}
                ),
            )
        assert r == err and s.writes == []


class TestUpdate:
    def test_deactivate_reports_change(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "active": "true"})])
        r = _call(
            s, cfg, action="update", kind="group", record_id=GROUP_ID, fields={"active": False}
        )
        assert r["complete"] is True
        assert r["changes"][0]["changes"] == {"active": {"from": "true", "to": "false"}}

    def test_no_change_writes_nothing(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "active": "true"})])
        r = _call(
            s, cfg, action="update", kind="group", record_id=GROUP_ID, fields={"active": True}
        )
        assert r["message"] == "Nothing to change" and s.writes == []

    def test_not_found(self, cfg):
        r = _call(
            FakeServer(),
            cfg,
            action="update",
            kind="group",
            record_id=GROUP_ID,
            fields={"name": "x"},
        )
        assert r["success"] is False

    def test_dry_run(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "name": "G"})])
        r = _call(
            s,
            cfg,
            action="update",
            kind="group",
            record_id=GROUP_ID,
            fields={"name": "H"},
            dry_run=True,
        )
        assert r["dry_run"] and s.writes == []


class TestParams:
    def test_unknown_field_is_refused(self):
        with pytest.raises(ValueError, match="unknown field"):
            ManagePortalActionParams(
                action="create", kind="group", scope=SCOPE, fields={"name": "G", "nmae": "x"}
            )

    def test_create_needs_required_fields_and_scope(self):
        with pytest.raises(ValueError, match="action_type"):
            ManagePortalActionParams(
                action="create", kind="action", scope=SCOPE, fields={"name": "A"}
            )
        with pytest.raises(ValueError, match="scope"):
            ManagePortalActionParams(action="create", kind="group", fields={"name": "G"})

    def test_parameters_only_on_action_create(self):
        with pytest.raises(ValueError, match="parameters"):
            ManagePortalActionParams(
                action="create",
                kind="group",
                scope=SCOPE,
                fields={"name": "G"},
                parameters=[{"name": "a", "parameter_type": "string"}],
            )

    def test_update_needs_record_id(self):
        with pytest.raises(ValueError, match="record_id"):
            ManagePortalActionParams(action="update", kind="group", fields={"active": False})


ACT_ID = "dddd4444eeee5555ffff6666aaaa1111"
PARAM_ID = "eeee5555ffff6666aaaa1111bbbb2222"
LINK_ID = "ffff6666aaaa1111bbbb2222cccc3333"


def _button_set():
    """type <- action <- parameter, action <- link -> group."""
    return [
        ("sn_ex_sp_action_type", {"sys_id": TYPE_ID, "name": "T"}),
        ("sn_ex_sp_action", {"sys_id": ACT_ID, "name": "A", "action_type": TYPE_ID}),
        ("sn_ex_sp_action_parameter", {"sys_id": PARAM_ID, "name": "p", "action": ACT_ID}),
        ("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "name": "G"}),
        (
            "sn_ex_sp_m2m_action_group",
            {"sys_id": LINK_ID, "group": GROUP_ID, "action": ACT_ID},
        ),
    ]


_ALL = [
    {"kind": "type", "record_id": TYPE_ID},
    {"kind": "group", "record_id": GROUP_ID},
    {"kind": "action", "record_id": ACT_ID},
    {"kind": "link", "record_id": LINK_ID},
    {"kind": "parameter", "record_id": PARAM_ID},
]


def _deleted_ids(server):
    return [w[1].rsplit("/", 1)[1] for w in server.writes if w[0] == "DELETE"]


def _audit_rows(server, ids):
    for rid in ids:
        server.tables.setdefault("sys_audit_delete", []).append(
            {"sys_id": "aaaa9999" + rid[8:], "documentkey": rid}
        )


def _preview(server, cfg, **target):
    return _call(server, cfg, action="preview_delete", **target)


def _approved_delete(server, cfg, **target):
    """preview_delete, then delete with exactly what the preview returned."""
    p = _preview(server, cfg, **target)
    assert p["preview"] is True, p
    return _call(
        server,
        cfg,
        action="delete",
        preview_token=p["preview_token"],
        confirm_count=p["count"],
        **target,
    )


class TestDelete:
    def test_preview_writes_nothing_and_does_not_switch_scope(self, cfg):
        s = FakeServer(rows=_button_set())
        r = _preview(s, cfg, records=_ALL)
        assert r["count"] == 5 and s.writes == []
        assert [p["kind"] for p in r["plan"]] == ["link", "parameter", "action", "group", "type"]
        assert "explicit go-ahead" in r["next"] and r["preview_token"] in r["next"]
        r["_align"].assert_not_called()

    def test_delete_without_token_is_refused_by_the_schema(self):
        with pytest.raises(ValueError, match="preview_token"):
            ManagePortalActionParams(action="delete", kind="parameter", record_id=PARAM_ID)
        with pytest.raises(ValueError, match="preview_token"):
            ManagePortalActionParams(action="delete", records=_ALL, confirm_count=5)

    def test_single_delete_is_verified_and_reports_recovery(self, cfg):
        s = FakeServer(rows=_button_set())
        _audit_rows(s, [PARAM_ID])
        r = _approved_delete(s, cfg, kind="parameter", record_id=PARAM_ID)
        assert r["complete"] is True and _deleted_ids(s) == [PARAM_ID]
        assert r["deleted"][0]["recoverable"] is True
        assert "Undelete" in r["restore"]

    def test_missing_delete_audit_says_not_restorable(self, cfg):
        s = FakeServer(rows=_button_set())
        r = _approved_delete(s, cfg, kind="parameter", record_id=PARAM_ID)
        assert r["deleted"][0]["recoverable"] is False
        assert "NOT confirmed restorable" in r["restore"]

    def test_whole_set_deletes_children_first(self, cfg):
        s = FakeServer(rows=_button_set())
        _audit_rows(s, [LINK_ID, PARAM_ID, ACT_ID, GROUP_ID, TYPE_ID])
        r = _approved_delete(s, cfg, records=_ALL)
        assert r["complete"] is True, r["missing"]
        assert _deleted_ids(s) == [LINK_ID, PARAM_ID, ACT_ID, GROUP_ID, TYPE_ID]

    def test_wrong_token_deletes_nothing(self, cfg):
        s = FakeServer(rows=_button_set())
        r = _call(
            s,
            cfg,
            action="delete",
            records=_ALL,
            preview_token="0000000000000000",
            confirm_count=5,
        )
        assert r["error"] == "PREVIEW_STALE" and s.writes == []

    def test_wrong_count_deletes_nothing(self, cfg):
        s = FakeServer(rows=_button_set())
        p = _preview(s, cfg, records=_ALL)
        r = _call(
            s,
            cfg,
            action="delete",
            records=_ALL,
            preview_token=p["preview_token"],
            confirm_count=4,
        )
        assert r["error"] == "PREVIEW_STALE" and s.writes == []

    def test_record_edited_after_preview_deletes_nothing(self, cfg):
        s = FakeServer(rows=_button_set())
        p = _preview(s, cfg, records=_ALL)
        s.tables["sn_ex_sp_action_group"][0]["sys_mod_count"] = "7"
        r = _call(
            s,
            cfg,
            action="delete",
            records=_ALL,
            preview_token=p["preview_token"],
            confirm_count=5,
        )
        assert r["error"] == "PREVIEW_STALE" and s.writes == []

    def test_token_for_one_set_does_not_delete_another(self, cfg):
        s = FakeServer(rows=_button_set())
        p = _preview(s, cfg, kind="parameter", record_id=PARAM_ID)
        r = _call(
            s,
            cfg,
            action="delete",
            kind="link",
            record_id=LINK_ID,
            preview_token=p["preview_token"],
            confirm_count=1,
        )
        assert r["error"] == "PREVIEW_STALE" and s.writes == []

    def test_record_still_pointed_at_is_refused_even_in_preview(self, cfg):
        s = FakeServer(rows=_button_set())
        r = _preview(s, cfg, kind="type", record_id=TYPE_ID)
        assert r["success"] is False and r["dependents"][0]["record_id"] == ACT_ID

    def test_dependent_outside_the_request_blocks_all(self, cfg):
        s = FakeServer(rows=_button_set())
        partial = [r for r in _ALL if r["kind"] != "link"]
        r = _preview(s, cfg, records=partial)
        assert r["success"] is False
        assert {d["record_id"] for d in r["dependents"]} == {LINK_ID}

    def test_missing_record_is_refused(self, cfg):
        s = FakeServer(rows=_button_set())
        recs = _ALL + [{"kind": "group", "record_id": "aaaa0000bbbb0000cccc0000dddd0000"}]
        r = _preview(s, cfg, records=recs)
        assert r["success"] is False

    def test_unreadable_dependents_refuse(self, cfg):
        s = FakeServer(rows=_button_set(), fail_read="sn_ex_sp_m2m_action_group")
        r = _preview(s, cfg, kind="group", record_id=GROUP_ID)
        assert r["success"] is False

    def test_stops_at_first_failure_and_reports_remaining(self, cfg):
        s = FakeServer(rows=_button_set())
        s.fail_delete = {ACT_ID}
        r = _approved_delete(s, cfg, records=_ALL)
        assert r["complete"] is False
        assert [d["record_id"] for d in r["deleted"]] == [LINK_ID, PARAM_ID]
        assert [d["record_id"] for d in r["not_deleted"]] == [ACT_ID, GROUP_ID, TYPE_ID]

    def test_record_surviving_delete_is_not_confirmed(self, cfg):
        s = FakeServer(rows=_button_set())
        s.keep_on_delete = {PARAM_ID}
        r = _approved_delete(s, cfg, kind="parameter", record_id=PARAM_ID)
        assert r["complete"] is False and "still exists" in r["missing"][0]


class TestBulkUpdate:
    def _groups(self):
        return [
            ("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "name": "G", "active": "true"}),
            ("sn_ex_sp_action_group", {"sys_id": TYPE_ID, "name": "H", "active": "true"}),
        ]

    _KW = dict(kind="group", record_ids=[GROUP_ID, TYPE_ID], fields={"active": False})

    def test_many_needs_a_preview_token(self):
        with pytest.raises(ValueError, match="preview_token"):
            ManagePortalActionParams(action="update", **self._KW)

    def test_preview_then_apply(self, cfg):
        s = FakeServer(rows=self._groups())
        p = _call(s, cfg, action="preview_update", **self._KW)
        assert p["count"] == 2 and s.writes == []
        r = _call(
            s,
            cfg,
            action="update",
            preview_token=p["preview_token"],
            confirm_count=2,
            **self._KW,
        )
        assert r["complete"] is True and r["updated"] == [GROUP_ID, TYPE_ID]

    def test_count_is_what_actually_changes(self, cfg):
        rows = self._groups()
        rows[1][1]["active"] = "false"
        s = FakeServer(rows=rows)
        p = _call(s, cfg, action="preview_update", **self._KW)
        assert p["count"] == 1

    def test_changed_after_preview_changes_nothing(self, cfg):
        s = FakeServer(rows=self._groups())
        p = _call(s, cfg, action="preview_update", **self._KW)
        s.tables["sn_ex_sp_action_group"][1]["active"] = "false"
        r = _call(
            s,
            cfg,
            action="update",
            preview_token=p["preview_token"],
            confirm_count=2,
            **self._KW,
        )
        assert r["error"] == "PREVIEW_STALE" and s.writes == []

    def test_single_update_needs_no_token(self, cfg):
        s = FakeServer(rows=self._groups())
        r = _call(
            s, cfg, action="update", kind="group", record_id=GROUP_ID, fields={"active": False}
        )
        assert r["complete"] is True


class TestBatchParams:
    def test_records_takes_nothing_else(self):
        with pytest.raises(ValueError, match="not both"):
            ManagePortalActionParams(action="preview_delete", kind="group", records=_ALL)

    def test_record_ids_is_not_for_delete(self):
        with pytest.raises(ValueError, match="nothing else"):
            ManagePortalActionParams(action="preview_delete", kind="group", record_ids=[GROUP_ID])

    def test_duplicates_rejected(self):
        with pytest.raises(ValueError, match="twice"):
            ManagePortalActionParams(
                action="preview_update",
                kind="group",
                record_ids=[GROUP_ID, GROUP_ID],
                fields={"active": False},
            )


class TestPlatformParameterStubs:
    def _create_action(self, s, cfg, params):
        return _call(
            s,
            cfg,
            action="create",
            kind="action",
            scope=SCOPE,
            fields={"name": "Do it", "table": "sc_req_item", "action_type": TYPE_ID},
            parameters=params,
        )

    def test_requested_parameter_fills_the_stub_instead_of_duplicating(self, cfg):
        s = FakeServer(rows=[_type_row()])
        s.br_stub_names = ["sys_id"]
        r = self._create_action(
            s,
            cfg,
            [
                {
                    "name": "sys_id",
                    "parameter_type": "table",
                    "table": "sc_req_item",
                    "field": "sys_id",
                }
            ],
        )
        assert r["complete"] is True, r["missing"]
        params = s.tables["sn_ex_sp_action_parameter"]
        assert len(params) == 1 and params[0]["parameter_type"] == "table"
        assert params[0]["field"] == "sys_id"
        assert "added_by_platform" not in r

    def test_unrequested_stub_is_reported_and_in_undo(self, cfg):
        s = FakeServer(rows=[_type_row()])
        s.br_stub_names = ["sys_id", "targetStage"]
        r = self._create_action(s, cfg, [{"name": "sys_id", "parameter_type": "string"}])
        assert [p["name"] for p in r["added_by_platform"]] == ["targetStage"]
        assert r["undo"].count("parameter") == 2


class TestScopeForChanges:
    def test_delete_reports_the_scope_switch(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "name": "G"})])
        switch = {"scope_switch": {"switched": True}}
        auth = MagicMock()
        auth.get_headers.return_value = {}
        auth.make_request.side_effect = s.request
        with (
            patch.object(pa, "sn_query_page", side_effect=s.query),
            patch.object(pa, "invalidate_query_cache"),
            patch.object(pa, "align_session_for_create", return_value=switch),
        ):
            target = dict(kind="group", record_id=GROUP_ID)
            p = manage_portal_action(
                cfg, auth, ManagePortalActionParams(action="preview_delete", **target)
            )
            r = manage_portal_action(
                cfg,
                auth,
                ManagePortalActionParams(
                    action="delete",
                    preview_token=p["preview_token"],
                    confirm_count=1,
                    **target,
                ),
            )
        assert r["complete"] is True and r["scope_switch"] == {"switched": True}

    def test_update_aligns_to_the_records_scope(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "active": "true"})])
        r = _call(
            s, cfg, action="update", kind="group", record_id=GROUP_ID, fields={"active": False}
        )
        assert r["_align"].call_args.kwargs == {"scope": SCOPE, "update_set": None}

    def test_delete_across_scopes_is_refused(self, cfg):
        s = FakeServer(
            rows=[
                ("sn_ex_sp_action_parameter", {"sys_id": PARAM_ID, "name": "p"}),
                (
                    "sn_ex_sp_action_parameter",
                    {"sys_id": LINK_ID, "name": "q", "sys_scope": "global"},
                ),
            ]
        )
        r = _approved_delete(
            s,
            cfg,
            records=[
                {"kind": "parameter", "record_id": PARAM_ID},
                {"kind": "parameter", "record_id": LINK_ID},
            ],
        )
        assert r["success"] is False and "more than one scope" in r["message"]
        assert s.writes == []

    def test_dry_run_does_not_switch_scope(self, cfg):
        s = FakeServer(rows=[("sn_ex_sp_action_group", {"sys_id": GROUP_ID, "name": "G"})])
        r = _preview(s, cfg, kind="group", record_id=GROUP_ID)
        r["_align"].assert_not_called()


TODO_ID = "dddd4444eeee5555ffff6666aaaa7777"
COND_ID = "eeee5555ffff6666aaaa7777bbbb8888"
FILTER_ID = "ffff6666aaaa7777bbbb8888cccc9999"
TLINK_ID = "aaaa7777bbbb8888cccc9999dddd0000"
ACTIVITY_ID = "bbbb8888cccc9999dddd0000eeee1111"
DETAIL_ID = "cccc9999dddd0000eeee1111ffff2222"
TEXT_ID = "dddd0000eeee1111ffff2222aaaa3333"


def _todo_set():
    return [
        ("sn_hr_sp_todos_config", {"sys_id": TODO_ID, "name": "Sample to-do", "table": "incident"}),
        (
            "sn_hr_sp_todo_filter_condition",
            {"sys_id": COND_ID, "name": "Sample condition", "todo_config": TODO_ID},
        ),
        ("sn_hr_sp_todo_filter", {"sys_id": FILTER_ID, "name": "Sample filter"}),
        (
            "sn_hr_sp_todo_filter_m2m_condition",
            {"sys_id": TLINK_ID, "todo_filter": FILTER_ID, "todos_filter_condition": COND_ID},
        ),
    ]


_TODO_ALL = [
    {"kind": "todo", "record_id": TODO_ID},
    {"kind": "todo_condition", "record_id": COND_ID},
    {"kind": "todo_filter", "record_id": FILTER_ID},
    {"kind": "todo_filter_link", "record_id": TLINK_ID},
]


class TestTodos:
    def test_todo_created_active_and_verified(self, cfg):
        s = FakeServer()
        r = _call(
            s,
            cfg,
            action="create",
            kind="todo",
            scope=SCOPE,
            fields={"name": "Sample to-do", "table": "incident", "condition": "active=true"},
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][1].endswith("/sn_hr_sp_todos_config")
        assert s.writes[0][2]["active"] == "true"

    def test_condition_resolves_config_by_name(self, cfg):
        s = FakeServer(rows=_todo_set()[:1])
        r = _call(
            s,
            cfg,
            action="create",
            kind="todo_condition",
            scope=SCOPE,
            fields={"name": "Another", "todo_config": "Sample to-do"},
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][2]["todo_config"] == TODO_ID

    def test_ambiguous_condition_name_is_refused(self, cfg):
        rows = _todo_set()[:3] + [
            (
                "sn_hr_sp_todo_filter_condition",
                {"sys_id": DETAIL_ID, "name": "Sample condition", "todo_config": TODO_ID},
            )
        ]
        s = FakeServer(rows=rows)
        r = _call(
            s,
            cfg,
            action="create",
            kind="todo_filter_link",
            scope=SCOPE,
            fields={"todo_filter": "Sample filter", "todos_filter_condition": "Sample condition"},
        )
        assert r["success"] is False and "pass the sys_id" in r["message"] and s.writes == []

    def test_duplicate_link_is_refused(self, cfg):
        s = FakeServer(rows=_todo_set())
        r = _call(
            s,
            cfg,
            action="create",
            kind="todo_filter_link",
            scope=SCOPE,
            fields={"todo_filter": FILTER_ID, "todos_filter_condition": COND_ID},
        )
        assert r["success"] is False and r["existing_sys_ids"] == [TLINK_ID]

    def test_unknown_field_is_refused(self):
        with pytest.raises(ValueError, match="unknown field"):
            ManagePortalActionParams(
                action="create", kind="todo_filter", scope=SCOPE, fields={"label": "x"}
            )

    def test_config_with_a_condition_cannot_be_deleted_alone(self, cfg):
        s = FakeServer(rows=_todo_set())
        r = _preview(s, cfg, kind="todo", record_id=TODO_ID)
        assert r["success"] is False and s.writes == []
        assert [d["record_id"] for d in r["dependents"]] == [COND_ID]

    def test_whole_todo_set_deletes_links_first(self, cfg):
        s = FakeServer(rows=_todo_set())
        _audit_rows(s, [TODO_ID, COND_ID, FILTER_ID, TLINK_ID])
        r = _approved_delete(s, cfg, records=_TODO_ALL)
        assert r["complete"] is True, r["missing"]
        assert _deleted_ids(s) == [TLINK_ID, COND_ID, FILTER_ID, TODO_ID]


class TestActivityCounters:
    def _rows(self):
        return [
            (
                "sn_ex_sp_activity_configuration",
                {
                    "sys_id": ACTIVITY_ID,
                    "activity_name": "Sample counter",
                    "advanced": "false",
                    "items_count_script": "",
                    "sys_mod_count": "3",
                },
            ),
            (
                "sn_ex_sp_activity_config_detail",
                {"sys_id": DETAIL_ID, "activity_configuration": ACTIVITY_ID, "table": "incident"},
            ),
        ]

    def test_update_shows_the_counter_name_and_captures_into_the_named_set(self, cfg):
        s = FakeServer(rows=self._rows())
        script = "new global.SampleCounter().count();"
        r = _call(
            s,
            cfg,
            action="update",
            kind="activity",
            record_id=ACTIVITY_ID,
            update_set="Sprint 12 fixes",
            fields={"advanced": True, "items_count_script": script},
        )
        assert r["complete"] is True, r["missing"]
        assert r["changes"][0]["name"] == "Sample counter"
        assert r["_align"].call_args.kwargs == {"scope": SCOPE, "update_set": "Sprint 12 fixes"}
        assert s.writes[0][2] == {"advanced": "true", "items_count_script": script}

    def test_counter_with_details_cannot_be_deleted_alone(self, cfg):
        s = FakeServer(rows=self._rows())
        r = _preview(s, cfg, kind="activity", record_id=ACTIVITY_ID)
        assert r["success"] is False
        assert r["dependents"][0]["record_id"] == DETAIL_ID
        assert r["dependents"][0]["name"] == "incident"


class TestTranslation:
    _FIELDS = {
        "tablename": "sn_hr_sp_todo_filter",
        "fieldname": "name",
        "documentkey": FILTER_ID,
        "language": "ko",
        "value": "샘플 필터",
    }

    def test_created_in_global_without_a_scope_check(self, cfg):
        """sys_translated_text has no sys_scope; the read-back must not demand one."""
        s = FakeServer()
        s.scope_lands = ""
        r = _call(s, cfg, action="create", kind="translation", scope="global", fields=self._FIELDS)
        assert r["complete"] is True, r["missing"]
        assert r["_align"].call_args.kwargs["scope"] == "global"
        note = r["update_set_note"]
        assert "export_record_xml" in note
        # Removing the parent entry as a stray would lose the translation with it.
        assert "inside the entry of the record it translates" in note

    def test_a_named_set_is_switched_to_without_a_scope(self, cfg):
        """The insert captures the translated record, so the named set must hold."""
        s = FakeServer()
        s.scope_lands = ""

        def from_set(_config, _auth, params):
            params.scope = "global"

        with patch.object(pa, "scope_from_update_set", side_effect=from_set):
            r = _call(
                s,
                cfg,
                action="create",
                kind="translation",
                update_set="Sprint 12 fixes",
                fields=self._FIELDS,
            )
        assert r["complete"] is True, r["missing"]
        assert r["_align"].call_args.kwargs == {
            "scope": "global",
            "update_set": "Sprint 12 fixes",
        }

    def test_a_named_set_that_cannot_be_read_writes_nothing(self, cfg):
        s = FakeServer()
        refusal = {"success": False, "error": "scope_required"}
        with patch.object(pa, "scope_from_update_set", return_value=refusal):
            r = _call(
                s,
                cfg,
                action="create",
                kind="translation",
                update_set="Sprint 12 fixes",
                fields=self._FIELDS,
            )
        assert r["success"] is False and s.writes == []

    def test_existing_language_row_is_refused(self, cfg):
        s = FakeServer(rows=[("sys_translated_text", {"sys_id": TEXT_ID, **self._FIELDS})])
        r = _call(
            s,
            cfg,
            action="create",
            kind="translation",
            scope="global",
            fields={**self._FIELDS, "value": "다른 값"},
        )
        assert r["success"] is False and r["existing_sys_ids"] == [TEXT_ID]

    def test_update_aligns_to_global(self, cfg):
        s = FakeServer(rows=[("sys_translated_text", {"sys_id": TEXT_ID, **self._FIELDS})])
        r = _call(
            s,
            cfg,
            action="update",
            kind="translation",
            record_id=TEXT_ID,
            fields={"value": "새 값"},
        )
        assert r["complete"] is True, r["missing"]
        assert r["_align"].call_args.kwargs["scope"] == "global"
        assert r["changes"][0]["name"] == "샘플 필터"


MENU_ID = "aaaa2222bbbb3333cccc4444dddd5555"
PAGE_ID = "bbbb3333cccc4444dddd5555eeee6666"
WIDGET_ID = "cccc4444dddd5555eeee6666ffff7777"
ITEM_ID = "dddd5555eeee6666ffff7777aaaa8888"


def _menu_rows(*, choices=("page", "url", "sc_cat_item")):
    rows = [
        ("sp_instance_menu", {"sys_id": MENU_ID, "title": "Card Menu", "sp_widget": ""}),
        ("sp_page", {"sys_id": PAGE_ID, "id": "sample_page_one"}),
        # OOTB widgets often carry no id (measured: Header Menu on a PDI).
        ("sp_widget", {"sys_id": WIDGET_ID, "id": "", "name": "Header Menu"}),
    ]
    rows += [
        (
            "sys_choice",
            {"name": "sp_rectangle_menu_item", "element": "type", "inactive": "false", "value": v},
        )
        for v in choices
    ]
    return rows


class TestMenusAndMessages:
    """Records that used to arrive by Background Script: UI messages, menus, items.

    Field names come from a live export and the PDI dictionary (sp_instance_menu
    inherits its columns from sp_instance); all three tables are update_synch.
    """

    def test_ui_message_created_in_the_scope(self, cfg):
        s = FakeServer()
        r = _call(
            s,
            cfg,
            action="create",
            kind="ui_message",
            scope=SCOPE,
            fields={"key": "my.app.subtitle", "language": "ko", "message": "부제목"},
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][1].endswith("/api/now/table/sys_ui_message")
        assert s.writes[0][2] == {"key": "my.app.subtitle", "language": "ko", "message": "부제목"}

    def test_same_key_and_language_is_a_duplicate_other_language_is_not(self, cfg):
        existing = ("sys_ui_message", {"sys_id": ITEM_ID, "key": "my.k", "language": "en"})
        s = FakeServer(rows=[existing])
        same = {"key": "my.k", "language": "en", "message": "x"}
        r = _call(s, cfg, action="create", kind="ui_message", scope=SCOPE, fields=same)
        assert r["success"] is False and r["existing_sys_ids"] == [ITEM_ID]
        other = {**same, "language": "ko"}
        r = _call(s, cfg, action="create", kind="ui_message", scope=SCOPE, fields=other)
        assert r["complete"] is True

    def test_unknown_column_is_refused_before_any_read(self, cfg):
        with pytest.raises(ValueError, match="unknown field"):
            ManagePortalActionParams(
                action="create",
                kind="ui_message",
                scope=SCOPE,
                fields={"key": "k", "language": "en", "message": "m", "lang": "ko"},
            )

    def test_menu_widget_named_by_name_when_it_has_no_id(self, cfg):
        s = FakeServer(rows=_menu_rows())
        r = _call(
            s,
            cfg,
            action="create",
            kind="menu",
            scope=SCOPE,
            fields={"title": "Request Menu", "sp_widget": "Header Menu"},
        )
        assert r["complete"] is True, r["missing"]
        assert s.writes[0][2]["sp_widget"] == WIDGET_ID
        assert s.writes[0][2]["active"] == "true"

    def test_menu_item_resolves_menu_and_page_and_checks_the_type(self, cfg):
        s = FakeServer(rows=_menu_rows())
        r = _call(
            s,
            cfg,
            action="create",
            kind="menu_item",
            scope=SCOPE,
            fields={
                "sp_rectangle_menu": "Card Menu",
                "label": "my.app.request",
                "type": "page",
                "sp_page": "sample_page_one",
                "order": "100",
            },
        )
        assert r["complete"] is True, r["missing"]
        body = s.writes[0][2]
        assert (body["sp_rectangle_menu"], body["sp_page"]) == (MENU_ID, PAGE_ID)

    def test_a_type_the_instance_does_not_offer_is_refused(self, cfg):
        s = FakeServer(rows=_menu_rows())
        fields = {"sp_rectangle_menu": MENU_ID, "label": "x", "type": "link"}
        r = _call(s, cfg, action="create", kind="menu_item", scope=SCOPE, fields=fields)
        assert r["success"] is False and "not a choice here" in r["message"]
        assert r["message"].startswith("Nothing was created")
        assert "page" in r["message"] and s.writes == []

    def test_unreadable_type_choices_refuse_rather_than_allow(self, cfg):
        s = FakeServer(rows=_menu_rows(choices=()))
        fields = {"sp_rectangle_menu": MENU_ID, "label": "x", "type": "page"}
        r = _call(s, cfg, action="create", kind="menu_item", scope=SCOPE, fields=fields)
        assert r["success"] is False and "could not read the type choices" in r["message"]
        assert s.writes == []

    def test_top_level_duplicate_is_found_and_a_sub_item_is_not_one(self, cfg):
        top = {"sys_id": ITEM_ID, "sp_rectangle_menu": MENU_ID, "label": "Go", "type": "page"}
        s = FakeServer(rows=[*_menu_rows(), ("sp_rectangle_menu_item", top)])
        fields = {"sp_rectangle_menu": MENU_ID, "label": "Go", "type": "page"}
        r = _call(s, cfg, action="create", kind="menu_item", scope=SCOPE, fields=fields)
        assert r["success"] is False and r["existing_sys_ids"] == [ITEM_ID]

        sub = {**fields, "sp_rectangle_menu_item": ITEM_ID}
        r = _call(s, cfg, action="create", kind="menu_item", scope=SCOPE, fields=sub)
        assert r["complete"] is True, r["missing"]

    def test_deleting_a_menu_lists_its_items(self, cfg):
        item = {"sys_id": ITEM_ID, "sp_rectangle_menu": MENU_ID, "label": "Go"}
        s = FakeServer(rows=[*_menu_rows(), ("sp_rectangle_menu_item", item)])
        r = _preview(s, cfg, kind="menu", record_id=MENU_ID)
        assert r["success"] is False
        assert [d["record_id"] for d in r["dependents"]] == [ITEM_ID]

        r = _preview(
            s,
            cfg,
            records=[
                {"kind": "menu", "record_id": MENU_ID},
                {"kind": "menu_item", "record_id": ITEM_ID},
            ],
        )
        assert r["success"] is True
        assert [t["kind"] for t in r["plan"]] == ["menu_item", "menu"]

    def test_a_sub_item_is_deleted_before_its_parent_item_whatever_the_order_asked(self, cfg):
        # Same kind, so _DELETE_ORDER cannot order them; the parent listed first
        # used to be deleted first and leave the sub-item dangling.
        sub_id = "eeee6666ffff7777aaaa8888bbbb9999"
        parent = {"sys_id": ITEM_ID, "sp_rectangle_menu": MENU_ID, "label": "Go"}
        sub = {"sys_id": sub_id, "sp_rectangle_menu": MENU_ID, "label": "Sub"}
        sub["sp_rectangle_menu_item"] = ITEM_ID
        s = FakeServer(
            rows=[
                *_menu_rows(),
                ("sp_rectangle_menu_item", parent),
                ("sp_rectangle_menu_item", sub),
            ]
        )
        records = [
            {"kind": "menu", "record_id": MENU_ID},
            {"kind": "menu_item", "record_id": ITEM_ID},
            {"kind": "menu_item", "record_id": sub_id},
        ]
        r = _preview(s, cfg, records=records)
        assert r["success"] is True
        assert [t["record_id"] for t in r["plan"]] == [sub_id, ITEM_ID, MENU_ID]


CONT_ID = "aaaa3333bbbb4444cccc5555dddd6666"
ROW_ID = "bbbb4444cccc5555dddd6666eeee7777"
COL_ID = "cccc5555dddd6666eeee7777ffff8888"
INST_ID = "dddd6666eeee7777ffff8888aaaa9999"


def _layout_rows():
    return [
        ("sp_container", {"sys_id": CONT_ID, "name": "Top band", "sys_scope": SCOPE}),
        ("sp_row", {"sys_id": ROW_ID, "sp_container": CONT_ID, "sys_scope": SCOPE}),
        ("sp_column", {"sys_id": COL_ID, "sp_row": ROW_ID, "sys_scope": SCOPE}),
        ("sp_instance", {"sys_id": INST_ID, "sp_column": COL_ID, "title": "Finder"}),
    ]


class TestPageLayoutKinds:
    """Containers, rows, columns and instances: created by manage_portal_layout,
    changed and deleted here (fields from the PDI dictionary)."""

    def test_create_points_at_the_one_create_path(self, cfg):
        s = FakeServer(rows=_layout_rows())
        r = _call(s, cfg, action="create", kind="container", scope=SCOPE, fields={"name": "x"})
        assert r["success"] is False and "add_container" in r["message"]
        assert s.writes == []

    def test_the_old_css_class_name_is_refused_with_the_real_columns(self, cfg):
        with pytest.raises(ValueError, match="container_class_name"):
            ManagePortalActionParams(
                action="update", kind="container", record_id=CONT_ID, fields={"css_class": "pad"}
            )

    def test_container_css_class_is_updated(self, cfg):
        s = FakeServer(rows=_layout_rows())
        r = _call(
            s,
            cfg,
            action="update",
            kind="container",
            record_id=CONT_ID,
            fields={"container_class_name": "pad-top"},
        )
        assert r["complete"] is True, r
        assert s.writes[-1][2] == {"container_class_name": "pad-top"}

    def test_instance_title_is_updated(self, cfg):
        s = FakeServer(rows=_layout_rows())
        r = _call(
            s, cfg, action="update", kind="instance", record_id=INST_ID, fields={"title": "Find"}
        )
        assert r["complete"] is True, r

    def test_a_container_with_rows_is_not_deleted_alone(self, cfg):
        s = FakeServer(rows=_layout_rows())
        r = _preview(s, cfg, kind="container", record_id=CONT_ID)
        assert r["success"] is False
        assert [d["record_id"] for d in r["dependents"]] == [ROW_ID]

    def test_the_whole_tree_deletes_inside_out(self, cfg):
        s = FakeServer(rows=_layout_rows())
        records = [
            {"kind": "container", "record_id": CONT_ID},
            {"kind": "row", "record_id": ROW_ID},
            {"kind": "column", "record_id": COL_ID},
            {"kind": "instance", "record_id": INST_ID},
        ]
        r = _preview(s, cfg, records=records)
        assert r["success"] is True, r
        assert [t["kind"] for t in r["plan"]] == ["instance", "column", "row", "container"]

    def test_an_empty_container_deletes(self, cfg):
        s = FakeServer(rows=_layout_rows()[:1])
        r = _approved_delete(s, cfg, kind="container", record_id=CONT_ID)
        assert r["complete"] is True, r


@pytest.mark.parametrize(
    "kind, field, column",
    [
        # One batch sent parent_class seven times: it is the form label of class_name.
        ("container", "parent_class", "'class_name' (labelled 'parent class')"),
        ("container", "css_class", "'container_class_name'"),
        ("row", "css_class", "'class_name'"),
        ("container", "container_clas_name", "'container_class_name'"),
    ],
)
def test_a_field_named_by_its_label_is_pointed_at_its_column(kind, field, column):
    with pytest.raises(ValueError, match="Did you mean") as err:
        ManagePortalActionParams(
            action="update",
            kind=kind,
            record_id="aaaa1111bbbb2222cccc3333dddd4444",
            fields={field: "x"},
        )
    assert column in str(err.value)
