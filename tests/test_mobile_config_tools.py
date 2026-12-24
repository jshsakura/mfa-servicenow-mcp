"""manage_mobile_config — sys_sg_* records: OOTB read-only, fields checked, read back."""

from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.tools import mobile_config_tools as mc
from servicenow_mcp.tools import portal_action_tools as pa
from servicenow_mcp.tools.mobile_config_tools import ManageMobileConfigParams, manage_mobile_config
from servicenow_mcp.utils.config import ServerConfig

OOTB_ID = "aaaa1111bbbb2222cccc3333dddd4444"
MINE_ID = "bbbb2222cccc3333dddd4444eeee5555"
SEGMENT_ID = "cccc3333dddd4444eeee5555ffff6666"
COLUMNS = {"sys_id", "name", "table", "condition", "segment", "item_stream", "order"}
WORK_SET = {"sys_id": "dddd4444eeee5555ffff6666aaaa7777", "name": "Sprint 12 fixes"}


class FakeServer:
    """Tables of rows behind sn_query_page; POST/PATCH write into them."""

    def __init__(self, rows=None, drop_on_write=()):
        self.tables = {}
        for table, row in rows or []:
            self.tables.setdefault(table, []).append(dict(row))
        self.drop = set(drop_on_write)
        self.writes = []
        self._n = 0
        self._clock = 0

    def now(self):
        self._clock += 1
        return f"2026-12-02 10:00:{self._clock:02d}"

    def query(self, config, auth, *, table, query, fields, **kw):
        conds = [c.partition("=") for c in query.split("^") if c and not c.startswith("ORDERBY")]
        rows = [
            r
            for r in self.tables.get(table, [])
            if all(str(r.get(k, "")) == v for k, _, v in conds)
        ]
        return [dict(r) for r in rows], len(rows)

    def request(self, method, url, json=None, **kw):
        self.writes.append((method, url, json))
        body = {k: v for k, v in (json or {}).items() if k not in self.drop}
        body["sys_updated_on"] = self.now()
        table, *rest = url.split("/api/now/table/")[1].split("/")
        if method == "POST":
            self._n += 1
            row = {"sys_id": (f"{self._n:x}" * 32)[:32], **body}
            self.tables.setdefault(table, []).append(row)
        else:
            row = next(r for r in self.tables[table] if r["sys_id"] == rest[0])
            row.update(body)
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"result": row}
        return resp


ENTRY_ID = "eeee5555aaaa1111bbbb2222cccc3333"


@pytest.fixture
def cfg():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth={"type": "basic", "basic": {"username": "admin", "password": "password"}},
    )


def _rows():
    return [
        (
            "sys_sg_data_item",
            {
                "sys_id": OOTB_ID,
                "name": "Shipped item",
                "sys_package.name": "Service Catalog for mobile",
                "sys_package.sys_class_name": "sys_store_app",
            },
        ),
        (
            "sys_sg_data_item",
            {
                "sys_id": MINE_ID,
                "name": "My item",
                "condition": "active=true",
                "sys_package.name": "Global",
                "sys_package.sys_class_name": "sys_scope",
            },
        ),
        ("sys_sg_item_stream_segment", {"sys_id": SEGMENT_ID, "name": "Submitted"}),
    ]


def _call(
    server, cfg, *, current_set=WORK_SET, refs=None, columns=COLUMNS, captured_set="same", **kw
):
    """captured_set: "same" (the gate's set), None (no capture) or a set dict."""
    auth = MagicMock()
    auth.get_headers.return_value = {}

    def request(method, url, json=None, **k):
        resp = server.request(method, url, json=json, **k)
        landed = current_set if captured_set == "same" else captured_set
        if method in ("POST", "PATCH") and landed:
            row = resp.json.return_value["result"]
            table = url.split("/api/now/table/")[1].split("/")[0]
            server.tables.setdefault("sys_update_xml", []).append(
                {
                    "sys_id": ENTRY_ID,
                    "name": f"{table}_{row['sys_id']}",
                    "update_set": landed["sys_id"],
                    "update_set.name": landed["name"],
                    "sys_updated_on": row["sys_updated_on"],
                }
            )
        return resp

    auth.make_request.side_effect = request
    with (
        patch.object(pa, "sn_query_page", side_effect=server.query),
        patch.object(pa, "invalidate_query_cache"),
        patch.object(mc, "align_session_for_create", return_value={}) as align,
        patch.object(mc, "get_current_update_set", return_value=current_set),
        patch.object(mc, "table_columns", return_value=columns),
        patch.object(mc, "_reference_targets", return_value=refs or {}),
    ):
        result = manage_mobile_config(cfg, auth, ManageMobileConfigParams(**kw))
    result["_align"] = align
    return result


class TestParams:
    @pytest.mark.parametrize("table", ["sys_script", "incident", "sys_sg_x;drop", ""])
    def test_only_sys_sg_tables(self, table):
        with pytest.raises(ValueError, match="sys_sg_"):
            ManageMobileConfigParams(action="get", table=table, record_id=OOTB_ID)

    def test_system_columns_are_not_fields(self):
        with pytest.raises(ValueError, match="system columns"):
            ManageMobileConfigParams(
                action="create", table="sys_sg_data_item", fields={"sys_scope": "global"}
            )


class TestCreate:
    def test_created_verified_and_names_the_update_set(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests", "table": "sc_request", "condition": "active=true"},
        )
        assert r["success"] and r["complete"], r
        assert r["update_set"] == "Sprint 12 fixes"
        assert r["_align"].call_args.kwargs == {"scope": "global", "update_set": None}

    def test_unknown_column_writes_nothing(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(s, cfg, action="create", table="sys_sg_data_item", fields={"nmae": "x"})
        assert not r["success"] and "nmae" in r["message"]
        assert s.writes == []

    def test_new_link_may_point_at_an_ootb_record(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_item_stream_m2m_segment",
            fields={"segment": SEGMENT_ID, "order": "400"},
            refs={"segment": "sys_sg_item_stream_segment"},
        )
        assert r["success"] and r["complete"], r

    def test_reference_to_a_missing_record_writes_nothing(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_item_stream_m2m_segment",
            fields={"segment": "eeee5555ffff6666aaaa7777bbbb8888"},
            refs={"segment": "sys_sg_item_stream_segment"},
        )
        assert not r["success"] and "no sys_sg_item_stream_segment" in r["message"]
        assert s.writes == []

    def test_reference_by_name_is_refused(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_item_stream_m2m_segment",
            fields={"segment": "Submitted"},
            refs={"segment": "sys_sg_item_stream_segment"},
        )
        assert not r["success"] and "pass a sys_id" in r["message"]

    def test_default_update_set_is_refused(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            current_set={"sys_id": "x", "name": "Default"},
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests"},
        )
        assert not r["success"] and "Default" in r["message"]
        assert s.writes == []

    def test_unreadable_update_set_is_refused(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            current_set=None,
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests"},
        )
        assert not r["success"] and "Could not read the current update set" in r["message"]
        assert s.writes == []

    def test_unparsed_picker_is_refused(self, cfg):
        # get_current_update_set answers {"sys_id": "", "name": ""} when it cannot
        # parse the picker: truthy, not named Default — it used to pass the gate.
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            current_set={"sys_id": "", "name": ""},
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests"},
        )
        assert not r["success"] and "Could not read the current update set" in r["message"]
        assert s.writes == []

    def test_capture_in_another_set_is_not_complete(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            captured_set={"sys_id": "eeee5555ffff6666aaaa7777bbbb8888", "name": "Default"},
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests"},
        )
        assert r["success"] and not r["complete"]
        assert any("not in the verified update set" in m for m in r["missing"])
        assert r["update_set_verified"] == WORK_SET

    def test_dry_run_writes_nothing(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests"},
            dry_run=True,
        )
        assert r["dry_run"] and s.writes == []

    def test_dropped_field_is_reported(self, cfg):
        s = FakeServer(rows=_rows(), drop_on_write={"condition"})
        r = _call(
            s,
            cfg,
            action="create",
            table="sys_sg_data_item",
            fields={"name": "Open requests", "condition": "active=true"},
        )
        assert r["success"] and not r["complete"]
        assert any("condition" in m for m in r["missing"])


class TestUpdate:
    def test_ootb_record_is_read_only(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="update",
            table="sys_sg_data_item",
            record_id=OOTB_ID,
            fields={"name": "x"},
        )
        assert not r["success"] and "Service Catalog for mobile" in r["message"]
        assert "confirm_shipped='Service Catalog for mobile'" in r["message"]
        assert "SKIP" in r["message"] and "ask the user first" in r["message"]
        assert s.writes == []

    def test_ootb_record_previews_and_changes_once_its_package_is_named(self, cfg):
        s = FakeServer(rows=_rows())
        common = dict(
            action="update", table="sys_sg_data_item", record_id=OOTB_ID, fields={"name": "x"}
        )
        preview = _call(s, cfg, dry_run=True, **common)
        assert preview["success"] and preview["changes"]["name"]["to"] == "x"
        assert "confirm_shipped" in preview["needs_approval"]
        wrong = _call(s, cfg, confirm_shipped="Some other app", **common)
        assert not wrong["success"] and s.writes == []
        done = _call(s, cfg, confirm_shipped="service catalog for mobile", **common)
        assert done["success"] and "SKIP" in done["shipped_record"]
        assert len(s.writes) == 1

    def test_unknown_owner_is_refused(self, cfg):
        rows = _rows()
        del rows[1][1]["sys_package.sys_class_name"]
        s = FakeServer(rows=rows)
        r = _call(
            s,
            cfg,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"name": "x"},
        )
        assert not r["success"] and "Could not tell who owns" in r["message"]

    def test_own_record_updates_with_a_diff_preview(self, cfg):
        s = FakeServer(rows=_rows())
        p = _call(
            s,
            cfg,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"condition": "active=true^u_catalogISNOTEMPTY"},
            dry_run=True,
        )
        assert p["changes"] == {
            "condition": {"from": "active=true", "to": "active=true^u_catalogISNOTEMPTY"}
        }
        assert s.writes == []
        r = _call(
            s,
            cfg,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"condition": "active=true^u_catalogISNOTEMPTY"},
        )
        assert r["success"] and r["complete"] and r["update_set"] == "Sprint 12 fixes"

    def test_an_older_capture_is_not_proof_of_this_write(self, cfg):
        # Last week's edit left an entry in another set; today's PATCH was not
        # captured at all. The old entry used to be reported as this write's set.
        s = FakeServer(rows=_rows())
        s.tables["sys_update_xml"] = [
            {
                "name": f"sys_sg_data_item_{MINE_ID}",
                "update_set": "ffff6666aaaa7777bbbb8888cccc9999",
                "update_set.name": "Last week",
                "sys_updated_on": "2026-11-25 09:00:00",
            }
        ]
        r = _call(
            s,
            cfg,
            captured_set=None,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"condition": "active=false"},
        )
        assert r["success"] and not r["complete"]
        assert r["update_set"] is None
        assert any("no sys_update_xml entry was written" in m for m in r["missing"])

    def test_the_capture_is_found_under_the_records_own_update_name(self, cfg):
        # A field label is captured as sys_documentation_<table>_<element>_<lang>,
        # not <table>_<sys_id>; the lookup by sys_id called a captured write uncaptured.
        rows = _rows()
        rows[1][1]["sys_update_name"] = "sys_sg_data_item_tbl_a_col_b_en"
        s = FakeServer(rows=rows)
        s.tables["sys_update_xml"] = [
            {
                "sys_id": ENTRY_ID,
                "name": "sys_sg_data_item_tbl_a_col_b_en",
                "update_set": WORK_SET["sys_id"],
                "update_set.name": WORK_SET["name"],
                "sys_updated_on": "2026-12-02 10:59:59",
            }
        ]
        r = _call(
            s,
            cfg,
            captured_set=None,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"condition": "active=false"},
        )
        assert r["complete"] and r["update_set"] == WORK_SET["name"]
        assert "next" not in r

    def test_a_capture_in_another_set_names_the_call_that_moves_it(self, cfg):
        other = {"sys_id": "ffff6666aaaa7777bbbb8888cccc9999", "name": "Other session"}
        r = _call(
            FakeServer(rows=_rows()),
            cfg,
            captured_set=other,
            action="update",
            table="sys_sg_data_item",
            record_id=MINE_ID,
            fields={"condition": "active=false"},
        )
        assert not r["complete"] and r["update_set"] == "Other session"
        assert r["next"] == [
            f"manage_changeset(action='move_file', changeset_id='{other['sys_id']}', "
            f"entry_ids=['{ENTRY_ID}'], target_changeset_id='{WORK_SET['sys_id']}')"
        ]

    def test_missing_record(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(
            s,
            cfg,
            action="update",
            table="sys_sg_data_item",
            record_id="eeee5555ffff6666aaaa7777bbbb8888",
            fields={"name": "x"},
        )
        assert not r["success"] and "No sys_sg_data_item record" in r["message"]


class TestGet:
    def test_reads_by_id(self, cfg):
        s = FakeServer(rows=_rows())
        r = _call(s, cfg, action="get", table="sys_sg_data_item", record_id=MINE_ID)
        assert r["count"] == 1 and r["records"][0]["name"] == "My item"
        assert s.writes == []
