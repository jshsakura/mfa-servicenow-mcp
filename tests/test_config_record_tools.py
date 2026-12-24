"""manage_config_record — any sys_metadata table, checked against the live dictionary."""

from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.tools import config_record_tools as cr
from servicenow_mcp.tools import portal_action_tools as pa
from servicenow_mcp.tools.config_record_tools import (
    ManageConfigRecordParams,
    manage_config_record,
)
from servicenow_mcp.utils.config import ServerConfig

TABLE = "x_myapp_tab_config"
PARENT_ID = "aaaa1111bbbb2222cccc3333dddd4444"
OOTB_ID = "bbbb2222cccc3333dddd4444eeee5555"
MINE_ID = "cccc3333dddd4444eeee5555ffff6666"
SCOPE_ID = "dddd4444eeee5555ffff6666aaaa7777"
WORK_SET = {"sys_id": "eeee5555ffff6666aaaa7777bbbb8888", "name": "Sprint 12 fixes"}
ANCESTRY = [TABLE, "sys_metadata"]


def _dict_row(element, internal_type="string", table=TABLE, **kw):
    return {
        "name": table,
        "element": element,
        "internal_type": internal_type,
        "reference": "",
        "mandatory": "false",
        "default_value": "",
        "choice": "0",
        "display": "false",
        **kw,
    }


DICTIONARY = [
    _dict_row("sys_id", "GUID", table="sys_metadata", mandatory="true"),
    _dict_row("sys_scope", "reference", table="sys_metadata", reference="sys_scope"),
    _dict_row("parent", "reference", reference="x_myapp_parent_config", mandatory="true"),
    _dict_row("tab_name", "translated_text", mandatory="true"),
    _dict_row("type", "choice", mandatory="true", choice="1"),
    _dict_row("order", "integer"),
    _dict_row("script", "script"),
    _dict_row("css_body", "css"),
]


def _matches(row, cond):
    for op in ("ISNOTEMPTY", "ISEMPTY"):
        if cond.endswith(op):
            has = bool(str(row.get(cond[: -len(op)], "")))
            return has if op == "ISNOTEMPTY" else not has
    if "IN" in cond and "=" not in cond:
        field, _, values = cond.partition("IN")
        return str(row.get(field, "")) in values.split(",")
    field, _, value = cond.partition("=")
    assert field and _, f"unparsed condition {cond!r}"
    return str(row.get(field, "")) == value


class FakeServer:
    def __init__(self, rows):
        self.tables = {}
        for table, row in rows:
            self.tables.setdefault(table, []).append(dict(row))
        self.writes = []
        self._n = 0
        self._clock = 0

    def query(self, config, auth, *, table, query, fields, limit=20, **kw):
        conds = [c for c in query.split("^") if c and not c.startswith("ORDERBY")]
        rows = [r for r in self.tables.get(table, []) if all(_matches(r, c) for c in conds)]
        return [dict(r) for r in rows][:limit], len(rows)

    def request(self, method, url, json=None, **kw):
        self.writes.append((method, url, json))
        table, *rest = url.split("/api/now/table/")[1].split("/")
        self._clock += 1
        stamp = f"2026-12-02 10:00:{self._clock:02d}"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if method == "DELETE":
            self.tables[table] = [r for r in self.tables[table] if r["sys_id"] != rest[0]]
            resp.json.return_value = {}
            return resp
        if method == "POST":
            self._n += 1
            row = {
                "sys_id": (f"{self._n:x}" * 32)[:32],
                "sys_scope": self.session_scope,
                **json,
                "sys_updated_on": stamp,
            }
            self.tables.setdefault(table, []).append(row)
        else:
            row = next(r for r in self.tables[table] if r["sys_id"] == rest[0])
            row.update({**json, "sys_updated_on": stamp})
        resp.json.return_value = {"result": row}
        return resp

    session_scope = SCOPE_ID


def _rows(**extra):
    rows = [
        *(("sys_dictionary", r) for r in DICTIONARY),
        ("x_myapp_parent_config", {"sys_id": PARENT_ID}),
        ("sys_scope", {"sys_id": SCOPE_ID, "scope": "x_myapp"}),
        (
            "sys_choice",
            {"name": TABLE, "element": "type", "value": "activity", "inactive": "false"},
        ),
        ("sys_choice", {"name": TABLE, "element": "type", "value": "related", "inactive": "false"}),
        (
            TABLE,
            {
                "sys_id": OOTB_ID,
                "parent": PARENT_ID,
                "type": "activity",
                "tab_name": "Activity",
                "sys_scope": SCOPE_ID,
                "sys_mod_count": "0",
                "sys_package.name": "Shipped app",
                "sys_package.sys_class_name": "sys_store_app",
            },
        ),
        (
            TABLE,
            {
                "sys_id": MINE_ID,
                "parent": PARENT_ID,
                "type": "related",
                "tab_name": "Related",
                "order": "40",
                "sys_scope": SCOPE_ID,
                "sys_mod_count": "2",
                "sys_package.name": "Global",
                "sys_package.sys_class_name": "sys_scope",
            },
        ),
    ]
    for table, row in extra.get("more", []):
        rows.append((table, row))
    return rows


@pytest.fixture
def cfg():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
    )


def _call(server, cfg, *, ancestry=ANCESTRY, capture=True, **kw):
    auth = MagicMock()
    auth.get_headers.return_value = {}

    def request(method, url, json=None, **k):
        resp = server.request(method, url, json=json, **k)
        if capture:
            table, *rest = url.split("/api/now/table/")[1].split("/")
            sys_id = rest[0] if rest else resp.json.return_value["result"]["sys_id"]
            server.tables.setdefault("sys_update_xml", []).append(
                {
                    "name": f"{table}_{sys_id}",
                    "action": "DELETE" if method == "DELETE" else "INSERT_OR_UPDATE",
                    "update_set": WORK_SET["sys_id"],
                    "update_set.name": WORK_SET["name"],
                    "sys_updated_on": f"2026-12-02 10:00:{server._clock:02d}",
                }
            )
        return resp

    auth.make_request.side_effect = request
    gate = {"update_set_verified": dict(WORK_SET)}
    with (
        patch.object(pa, "sn_query_page", side_effect=server.query),
        patch.object(pa, "invalidate_query_cache"),
        patch.object(cr, "invalidate_query_cache"),
        patch.object(cr, "table_ancestry", return_value=ancestry),
        patch.object(cr, "_gate_update_set", return_value=gate) as gate_fn,
    ):
        result = manage_config_record(cfg, auth, ManageConfigRecordParams(**kw))
    result["_gate"] = gate_fn
    return result


NEW_TAB = {"parent": PARENT_ID, "type": "related", "tab_name": "Related", "order": "40"}


class TestParams:
    def test_create_needs_scope(self):
        with pytest.raises(ValueError, match="scope"):
            ManageConfigRecordParams(action="create", table=TABLE, fields=NEW_TAB)

    def test_system_columns_are_not_fields(self):
        with pytest.raises(ValueError, match="set by the platform"):
            ManageConfigRecordParams(
                action="create", table=TABLE, scope="global", fields={"sys_scope": "x"}
            )

    def test_a_tables_own_sys_prefixed_reference_is_a_field(self):
        params = ManageConfigRecordParams(
            action="create",
            table="sys_push_notif_default_reg",
            scope="global",
            fields={"sys_event_email_action_id": "aaaa1111bbbb2222cccc3333dddd4444"},
        )
        assert "sys_event_email_action_id" in params.fields

    def test_unique_on_must_name_given_fields(self):
        with pytest.raises(ValueError, match="unique_on"):
            ManageConfigRecordParams(
                action="create", table=TABLE, scope="global", fields=NEW_TAB, unique_on=["name"]
            )

    def test_delete_needs_the_preview_token(self):
        with pytest.raises(ValueError, match="preview_token"):
            ManageConfigRecordParams(action="delete", table=TABLE, record_id=MINE_ID)

    @pytest.mark.parametrize("table", ["X_TAB", "tab;drop", "", "1abc"])
    def test_table_name_shape(self, table):
        with pytest.raises(ValueError, match="table"):
            ManageConfigRecordParams(action="get", table=table, record_id=MINE_ID)


class TestWhichTables:
    @pytest.mark.parametrize(
        "ancestry, expect",
        [
            (["incident", "task"], "not a configuration table"),
            (["sys_script", "sys_metadata"], "manage_business_rule"),
            (["sp_instance_menu", "sp_instance", "sys_metadata"], "kind='menu'"),
            (["x_custom_instance", "sp_instance", "sys_metadata"], "kind='instance'"),
            (["sys_security_acl", "sys_metadata"], "manage_acl"),
            (["sys_translated_text"], "kind='translation'"),
            (["sys_app", "sys_scope", "sys_metadata"], "security or platform"),
            (["sys_auth_profile", "sys_metadata"], "security or platform"),
            (["sys_hub_flow", "sys_metadata"], "manage_flow_designer"),
            (["sys_sg_data_item", "sys_metadata"], "manage_mobile_config"),
            (["sp_css", "sys_metadata"], "create_stylesheet"),
        ],
    )
    def test_refused_before_any_write(self, cfg, ancestry, expect):
        server = FakeServer(_rows())
        out = _call(
            server,
            cfg,
            ancestry=ancestry,
            action="create",
            table=ancestry[0],
            scope="global",
            fields={"name": "x"},
        )
        assert out["success"] is False
        assert expect in out["message"]
        assert server.writes == []

    def test_a_stylesheet_is_only_created_elsewhere(self):
        # Read, rename and delete stay here; only the create has a better home.
        assert cr._table_refusal(["sp_css", "sys_metadata"]) is None

    def test_unreadable_hierarchy_refuses(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server, cfg, ancestry=None, action="create", table=TABLE, scope="global", fields=NEW_TAB
        )
        assert out["success"] is False and "hierarchy" in out["message"]
        assert server.writes == []


class TestFieldChecks:
    @pytest.mark.parametrize(
        "fields, expect",
        [
            ({**NEW_TAB, "tab_nme": "x"}, "no column(s) ['tab_nme']"),
            ({**NEW_TAB, "script": "answer = true;"}, "hold code"),
            # A CSS body is source: synced and diffed like a script, never a plain value.
            ({**NEW_TAB, "css_body": ".x { color: red; }"}, "hold code"),
            ({"parent": PARENT_ID, "type": "related"}, "requires ['tab_name']"),
            ({**NEW_TAB, "parent": "Ticket config"}, "pass a sys_id"),
            ({**NEW_TAB, "parent": "ffff6666aaaa7777bbbb8888cccc9999"}, "no x_myapp_parent_config"),
            ({**NEW_TAB, "type": "relatd"}, "not a choice"),
        ],
    )
    def test_refused_with_reason(self, cfg, fields, expect):
        server = FakeServer(_rows())
        out = _call(server, cfg, action="create", table=TABLE, scope="x_myapp", fields=fields)
        assert out["success"] is False
        assert expect in out["message"]
        assert server.writes == []

    def test_typo_gets_a_suggestion(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server,
            cfg,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields={**NEW_TAB, "tab_nme": "x"},
        )
        assert "tab_name" in out["message"]

    @pytest.mark.parametrize(
        "value, expect",
        [
            ("incident", None),
            ("no_such_table", "no sys_db_object record with name='no_such_table'"),
            ("aaaa1111bbbb2222cccc3333dddd0031", "not a sys_id: pass 'incident'"),
        ],
    )
    def test_a_keyed_reference_takes_its_key_not_a_sys_id(self, cfg, value, expect):
        # Measured: sys_number.category references sys_db_object with
        # reference_key=name and the shipped rows hold the table NAME.
        server = FakeServer(
            _rows(
                more=[
                    (
                        "sys_dictionary",
                        _dict_row(
                            "category",
                            "reference",
                            reference="sys_db_object",
                            reference_key="name",
                        ),
                    ),
                    (
                        "sys_db_object",
                        {"sys_id": "aaaa1111bbbb2222cccc3333dddd0031", "name": "incident"},
                    ),
                ]
            )
        )
        out = _call(
            server,
            cfg,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields={**NEW_TAB, "category": value},
        )
        if expect is None:
            assert out["success"] is True, out
        else:
            assert out["success"] is False and expect in out["message"]
            assert server.writes == []

    @pytest.mark.parametrize("value, ok", [("incident", True), ("no_such_table", False)])
    def test_a_table_name_column_is_checked_against_the_tables(self, cfg, value, ok):
        # Measured: ticket_configuration.table is table_name with choice=1 and no
        # sys_choice rows, so every value was refused as "choices unreadable".
        server = FakeServer(
            _rows(
                more=[
                    ("sys_dictionary", _dict_row("for_table", "table_name", choice="1")),
                    (
                        "sys_db_object",
                        {"sys_id": "aaaa1111bbbb2222cccc3333dddd0031", "name": "incident"},
                    ),
                ]
            )
        )
        out = _call(
            server,
            cfg,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields={**NEW_TAB, "for_table": value},
        )
        if ok:
            assert out["success"] is True, out
        else:
            assert out["success"] is False and "no table named 'no_such_table'" in out["message"]
            assert server.writes == []

    def test_unreadable_choices_refuse_rather_than_pass(self, cfg):
        rows = [r for r in _rows() if r[0] != "sys_choice"]
        server = FakeServer(rows)
        out = _call(server, cfg, action="create", table=TABLE, scope="x_myapp", fields=NEW_TAB)
        assert out["success"] is False and "Could not read the type choices" in out["message"]
        assert server.writes == []


class TestCreate:
    def test_creates_reads_back_and_names_the_set(self, cfg):
        server = FakeServer(_rows())
        out = _call(server, cfg, action="create", table=TABLE, scope="x_myapp", fields=NEW_TAB)
        assert out["success"] is True and out["complete"] is True, out
        assert out["update_set"] == WORK_SET["name"]
        method, _, body = server.writes[0]
        assert method == "POST" and body == NEW_TAB
        # The session is pointed at the scope's sys_id, not its name.
        assert out["_gate"].call_args.args[3] == SCOPE_ID

    def test_wrong_landed_scope_is_not_complete(self, cfg):
        server = FakeServer(_rows())
        server.session_scope = "global"
        out = _call(server, cfg, action="create", table=TABLE, scope="x_myapp", fields=NEW_TAB)
        assert out["complete"] is False
        assert "landed in scope global" in out["message"]

    def test_unknown_scope_refuses(self, cfg):
        server = FakeServer(_rows())
        out = _call(server, cfg, action="create", table=TABLE, scope="x_nothere", fields=NEW_TAB)
        assert out["success"] is False and "No application scope" in out["message"]
        assert server.writes == []

    def test_unique_on_refuses_a_second_copy(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server,
            cfg,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields=NEW_TAB,
            unique_on=["parent", "type"],
        )
        assert out["success"] is False and out["existing"] == [MINE_ID]
        assert server.writes == []

    def test_dry_run_writes_nothing(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server,
            cfg,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields=NEW_TAB,
            dry_run=True,
        )
        assert out["dry_run"] is True and out["scope"] == "x_myapp"
        assert server.writes == []
        out["_gate"].assert_not_called()

    def test_uncaptured_write_is_not_complete(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server,
            cfg,
            capture=False,
            action="create",
            table=TABLE,
            scope="x_myapp",
            fields=NEW_TAB,
        )
        assert out["complete"] is False


class TestUpdate:
    def test_shipped_record_is_read_only(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server, cfg, action="update", table=TABLE, record_id=OOTB_ID, fields={"order": "5"}
        )
        assert out["success"] is False and "skip upgrades" in out["message"]
        assert server.writes == []

    def test_updates_own_record(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server, cfg, action="update", table=TABLE, record_id=MINE_ID, fields={"order": "50"}
        )
        assert out["complete"] is True, out
        assert server.writes == [
            (
                "PATCH",
                f"https://test.service-now.com/api/now/table/{TABLE}/{MINE_ID}",
                {"order": "50"},
            )
        ]

    def test_cannot_empty_a_mandatory_field(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server, cfg, action="update", table=TABLE, record_id=MINE_ID, fields={"tab_name": ""}
        )
        assert out["success"] is False and "mandatory" in out["message"]

    def test_nothing_to_change(self, cfg):
        server = FakeServer(_rows())
        out = _call(
            server, cfg, action="update", table=TABLE, record_id=MINE_ID, fields={"order": "40"}
        )
        assert "Nothing to change" in out["message"]
        assert server.writes == []


class TestDelete:
    def _preview(self, server, cfg):
        return _call(server, cfg, action="preview_delete", table=TABLE, record_id=MINE_ID)

    def test_preview_writes_nothing_and_gives_a_token(self, cfg):
        server = FakeServer(_rows())
        out = self._preview(server, cfg)
        assert out["preview"] is True and out["preview_token"]
        # No display column: the first mandatory text column names it.
        assert out["plan"][0]["name"] == "Related"
        assert server.writes == []

    def test_delete_with_the_token(self, cfg):
        server = FakeServer(_rows())
        token = self._preview(server, cfg)["preview_token"]
        out = _call(
            server,
            cfg,
            action="delete",
            table=TABLE,
            record_id=MINE_ID,
            preview_token=token,
            confirm_count=1,
        )
        assert out["success"] is True and out["update_set"] == WORK_SET["name"], out
        assert [w[0] for w in server.writes] == ["DELETE"]

    def test_stale_token_refused(self, cfg):
        server = FakeServer(_rows())
        token = self._preview(server, cfg)["preview_token"]
        next(r for r in server.tables[TABLE] if r["sys_id"] == MINE_ID)["sys_mod_count"] = "3"
        out = _call(
            server,
            cfg,
            action="delete",
            table=TABLE,
            record_id=MINE_ID,
            preview_token=token,
            confirm_count=1,
        )
        assert out["error"] == "PREVIEW_STALE"
        assert server.writes == []

    def test_a_referencing_row_blocks(self, cfg):
        server = FakeServer(
            _rows(
                more=[
                    (
                        "sys_dictionary",
                        _dict_row("tab", "reference", table="x_myapp_tab_option", reference=TABLE),
                    ),
                    (
                        "x_myapp_tab_option",
                        {"sys_id": "ffff6666aaaa7777bbbb8888cccc9999", "tab": MINE_ID},
                    ),
                ]
            )
        )
        out = self._preview(server, cfg)
        assert out["success"] is False
        assert out["dependents"][0]["table"] == "x_myapp_tab_option"
        assert server.writes == []

    def test_a_translation_blocks(self, cfg):
        server = FakeServer(
            _rows(
                more=[
                    (
                        "sys_translated_text",
                        {
                            "sys_id": "ffff6666aaaa7777bbbb8888cccc9999",
                            "documentkey": MINE_ID,
                            "fieldname": "tab_name",
                            "language": "ko",
                        },
                    )
                ]
            )
        )
        out = self._preview(server, cfg)
        assert out["success"] is False and "translation" in out["dependents"][0]["via"]

    def test_shipped_record_is_not_deleted(self, cfg):
        server = FakeServer(_rows())
        out = _call(server, cfg, action="preview_delete", table=TABLE, record_id=OOTB_ID)
        assert out["success"] is False and "skip upgrades" in out["message"]

    def test_uncaptured_delete_is_not_complete(self, cfg):
        server = FakeServer(_rows())
        token = self._preview(server, cfg)["preview_token"]
        out = _call(
            server,
            cfg,
            capture=False,
            action="delete",
            table=TABLE,
            record_id=MINE_ID,
            preview_token=token,
            confirm_count=1,
        )
        assert out["complete"] is False and "no DELETE entry" in out["message"]


class TestRecordsMadeInsideAStoreApp:
    """A record created in a store app's scope carries that app's package, exactly
    like the rows it shipped with (measured on a PDI). Its first version, captured
    by a local update set when it was created, is what makes it the customer's."""

    MADE_HERE = "ffff6666aaaa7777bbbb8888cccc9999"

    def _server(self, version_source, version_at):
        made = {
            "sys_id": self.MADE_HERE,
            "parent": PARENT_ID,
            "type": "related",
            "tab_name": "Mine",
            "sys_scope": SCOPE_ID,
            "sys_mod_count": "0",
            "sys_created_on": "2026-12-03 00:20:57",
            "sys_update_name": f"{TABLE}_{self.MADE_HERE}",
            "sys_package.name": "Shipped app",
            "sys_package.sys_class_name": "sys_store_app",
        }
        version = {
            "name": f"{TABLE}_{self.MADE_HERE}",
            "source_table": version_source,
            "sys_created_on": version_at,
        }
        return FakeServer(_rows(more=[(TABLE, made), ("sys_update_version", version)]))

    def test_created_through_a_local_set_is_ours(self, cfg):
        server = self._server("sys_update_set", "2026-12-03 00:20:58")
        out = _call(
            server,
            cfg,
            action="update",
            table=TABLE,
            record_id=self.MADE_HERE,
            fields={"order": "45"},
        )
        assert out["complete"] is True, out
        assert server.writes[0][0] == "PATCH"

    def test_a_shipped_row_edited_later_is_not(self, cfg):
        server = self._server("sys_update_set", "2026-12-03 00:20:58")
        server.tables[TABLE][-1]["sys_created_on"] = "2020-02-10 14:05:44"
        out = _call(
            server,
            cfg,
            action="update",
            table=TABLE,
            record_id=self.MADE_HERE,
            fields={"order": "45"},
        )
        assert out["success"] is False
        # Edited here, created elsewhere-or-shipped: which was not read, so the
        # refusal must not assert delivery.
        assert "no local update set recorded that creation" in out["message"]
        assert "ships with" not in out["message"]
        assert server.writes == []

    def test_a_first_version_from_an_install_is_not(self, cfg):
        server = self._server("sys_upgrade_history", "2026-12-03 00:20:58")
        out = _call(server, cfg, action="preview_delete", table=TABLE, record_id=self.MADE_HERE)
        assert out["success"] is False and "skip upgrades" in out["message"]


WIDGET_ID = "ffff6666aaaa7777bbbb8888cccc9999"
WIDGET_ROWS = [
    *(
        ("sys_dictionary", _dict_row(e, t, table="sp_widget"))
        for e, t in (
            ("name", "string"),
            ("roles", "user_roles"),
            ("category", "string"),
            ("template", "html_template"),
            ("option_schema", "string"),
        )
    ),
    (
        "sp_widget",
        {
            "sys_id": WIDGET_ID,
            "name": "My widget",
            "sys_scope": SCOPE_ID,
            "sys_mod_count": "1",
            "sys_package.name": "Global",
            "sys_package.sys_class_name": "sys_scope",
        },
    ),
]


class TestWidgetColumns:
    """A widget's code goes through the source tools; its other columns come here.

    roles/category/description had no writer at all: manage_portal_component edits
    source only, and this tool refused the whole table, so a session wrote them from
    the debug browser with a hand-built REST call."""

    def _update(self, cfg, fields):
        server = FakeServer(_rows(more=WIDGET_ROWS))
        out = _call(
            server,
            cfg,
            ancestry=["sp_widget", "sys_metadata"],
            action="update",
            table="sp_widget",
            record_id=WIDGET_ID,
            fields=fields,
        )
        return server, out

    def test_roles_and_category_are_written_here(self, cfg):
        server, out = self._update(cfg, {"roles": "snc_internal", "category": "other"})
        assert out["complete"] is True, out
        assert server.writes[0][2] == {"roles": "snc_internal", "category": "other"}

    @pytest.mark.parametrize("field", ["template", "option_schema"])
    def test_source_columns_go_to_the_source_tools(self, cfg, field):
        # template is html_template and option_schema a string: neither is a code
        # type, so only the source-field check keeps them off this path.
        server, out = self._update(cfg, {field: "x"})
        assert out["success"] is False and "update_remote_from_local" in out["message"]
        assert server.writes == []

    def test_a_new_widget_is_created_elsewhere(self, cfg):
        server = FakeServer(_rows(more=WIDGET_ROWS))
        out = _call(
            server,
            cfg,
            ancestry=["sp_widget", "sys_metadata"],
            action="create",
            table="sp_widget",
            scope="global",
            fields={"name": "x"},
        )
        assert out["success"] is False and "create_widget" in out["message"]
        assert server.writes == []


PROP_OOTB = "ffff6666aaaa7777bbbb8888cccc9999"
PROP_SECURE = "aaaa7777bbbb8888cccc9999dddd0000"
PROP_SECRET = "bbbb8888cccc9999dddd0000eeee1111"
PROPS = [
    _dict_row("name", table="sys_properties"),
    _dict_row("value", table="sys_properties"),
    _dict_row("type", "choice", table="sys_properties"),
    _dict_row("description", table="sys_properties"),
]


def _property(sys_id, name, value, ptype="boolean"):
    return (
        "sys_properties",
        {
            "sys_id": sys_id,
            "name": name,
            "value": value,
            "type": ptype,
            "description": "",
            "sys_scope": "global",
            "sys_mod_count": "0",
            "sys_package.name": "Service Catalog",
            "sys_package.sys_class_name": "sys_plugins",
        },
    )


def test_navigator_menus_are_configuration_not_platform():
    for table in ("sys_app_application", "sys_app_module"):
        assert cr._table_refusal([table, "sys_metadata"]) is None


class TestSystemProperties:
    """A delivered property's value is set here; security ones need their name said back."""

    def _server(self):
        return FakeServer(
            _rows(
                more=[
                    *(("sys_dictionary", r) for r in PROPS),
                    _property(PROP_OOTB, "glide.sc.enable.save_as_draft.portal.x", "true"),
                    _property(PROP_SECURE, "glide.security.strict_mode", "true"),
                    _property(PROP_SECRET, "x_myapp.api_key", "old", ptype="password2"),
                ]
            )
        )

    def _update(self, server, cfg, rid, **kw):
        return _call(
            server,
            cfg,
            ancestry=["sys_properties", "sys_metadata"],
            action="update",
            table="sys_properties",
            record_id=rid,
            **kw,
        )

    def test_a_delivered_propertys_value_is_written(self, cfg):
        server = self._server()
        out = self._update(server, cfg, PROP_OOTB, fields={"value": "false"})
        assert out["success"] and out["complete"], out
        assert server.writes[-1][2] == {"value": "false"}

    def test_other_columns_of_a_delivered_property_stay_refused(self, cfg):
        server = self._server()
        out = self._update(server, cfg, PROP_OOTB, fields={"description": "mine"})
        assert out["success"] is False and "ships with" in out["message"]
        assert server.writes == []

    def test_a_security_property_needs_its_name_said_back(self, cfg):
        server = self._server()
        out = self._update(server, cfg, PROP_SECURE, fields={"value": "false"})
        assert out["error"] == "PROPERTY_APPROVAL_REQUIRED" and server.writes == []
        assert "confirm_property='glide.security.strict_mode'" in out["message"]

        out = self._update(
            server,
            cfg,
            PROP_SECURE,
            fields={"value": "false"},
            confirm_property="glide.security.strict_mode",
        )
        assert out["success"], out
        assert server.writes[-1][2] == {"value": "false"}

    def test_a_password_value_is_never_echoed(self, cfg):
        server = self._server()
        out = self._update(
            server,
            cfg,
            PROP_SECRET,
            fields={"value": "s3cr3t-new"},
            confirm_property="x_myapp.api_key",
            dry_run=True,
        )
        assert out["dry_run"] and "s3cr3t" not in str(out) and "old" not in str(out["changes"])
