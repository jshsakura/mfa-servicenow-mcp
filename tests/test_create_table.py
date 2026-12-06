"""manage_dictionary create_table: previews, proves absence, re-reads, then adds columns."""

from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from servicenow_mcp.tools import dictionary_tools as dt
from servicenow_mcp.tools.dictionary_tools import ManageDictionaryParams

NEW_ID = "aaaa1111bbbb2222cccc3333dddd4444"


class World:
    def __init__(self):
        self.tables = {
            "task": {"sys_id": "aaaa2222bbbb3333cccc4444dddd5555", "is_extendable": "true"}
        }
        self.docs = []
        self.writes = []
        self.read_fails = False
        self.capture = [{"update_set.name": "Sprint 12 fixes", "update_set.state": "in progress"}]
        self.store_label = lambda text: text

    def read(self, config, auth, table, query, fields, limit=50):
        if self.read_fails:
            raise RuntimeError("boom")
        if table == "sys_db_object":
            name = query.split("name=")[1]
            row = self.tables.get(name)
            return [dict(row, name=name)] if row else []
        if table == "sys_documentation":
            return [d for d in self.docs if d["name"] == query.split("name=")[1].split("^")[0]]
        if table == "sys_update_xml":
            return list(self.capture)
        return []

    def write(self, config, auth, method, table, sys_id, data):
        self.writes.append((method, table, dict(data)))
        if table == "sys_documentation" and method == "POST":
            self.docs.append({"sys_id": "doc2", **data, "label": self.store_label(data["label"])})
        if table == "sys_db_object":
            self.tables[data["name"]] = {
                "sys_id": NEW_ID,
                # The platform title-cases its own copy: "MCP" -> "Mcp".
                "label": data["label"].title(),
                "create_access_controls": data["create_access_controls"],
                "is_extendable": data["is_extendable"],
                "super_class": data.get("super_class", ""),
            }
            # The platform writes the en label row itself.
            self.docs.append(
                {"sys_id": "doc1", "name": data["name"], "language": "en", "label": data["label"]}
            )
            return NEW_ID
        return sys_id or "aaaa9999bbbb2222cccc3333dddd4444"


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(dt, "_read", w.read)
    monkeypatch.setattr(dt, "_write", w.write)
    monkeypatch.setattr(dt, "sn_count", lambda *a, **k: 0)
    monkeypatch.setattr(dt, "_fresh", lambda: None)
    return w


def _call(**kw):
    base = {
        "action": "create_table",
        "table": "u_widget_log",
        "label": "Widget Log",
        "create_access_controls": False,
    }
    base.update(kw)
    return dt._create_table(MagicMock(), MagicMock(), ManageDictionaryParams(**base))


def test_validation_names_the_decisions():
    with pytest.raises(ValidationError, match="starts with u_"):
        ManageDictionaryParams(
            action="create_table", table="widget_log", label="x", create_access_controls=False
        )
    with pytest.raises(ValidationError, match="needs label"):
        ManageDictionaryParams(
            action="create_table", table="u_widget_log", create_access_controls=False
        )
    with pytest.raises(ValidationError, match="create_access_controls"):
        ManageDictionaryParams(action="create_table", table="u_widget_log", label="x")
    with pytest.raises(ValidationError, match="starts with u_"):
        # A column is checked like a create_field call before anything is written.
        ManageDictionaryParams(
            action="create_table",
            table="u_widget_log",
            label="x",
            create_access_controls=False,
            columns=[{"element": "bad", "internal_type": "string", "column_label": "Bad"}],
        )
    with pytest.raises(ValidationError, match="element is required"):
        ManageDictionaryParams(action="get", table="incident")


def test_first_call_is_a_preview_and_writes_nothing(world):
    out = _call()
    assert out["approval_required"] is True
    assert "confirm_table='u_widget_log'" in out["message"]
    assert world.writes == []


def test_an_existing_table_is_refused(world):
    world.tables["u_widget_log"] = {"sys_id": NEW_ID}
    out = _call(confirm_table="u_widget_log")
    assert out["success"] is False and "already exists" in out["message"]
    assert world.writes == []


def test_an_unreadable_catalog_refuses_instead_of_calling_the_name_free(world):
    world.read_fails = True
    out = _call(confirm_table="u_widget_log")
    assert out["success"] is False and "Could not read sys_db_object" in out["message"]
    assert world.writes == []


def test_a_parent_that_is_not_extensible_is_refused(world):
    world.tables["u_closed"] = {"sys_id": NEW_ID, "is_extendable": "false"}
    out = _call(extends="u_closed", confirm_table="u_widget_log")
    assert out["success"] is False and "not extensible" in out["message"]


def test_create_writes_the_table_labels_and_reports_the_capture(world):
    out = _call(extends="task", labels={"ko": "위젯 로그"}, confirm_table="u_widget_log")
    assert out["success"] is True, out
    method, table, data = world.writes[0]
    assert (method, table) == ("POST", "sys_db_object")
    assert data["super_class"] == world.tables["task"]["sys_id"]
    assert data["create_access_controls"] == "false"
    assert out["labels_written"] == {"en": "present", "ko": "created"}
    ko = [w for w in world.writes if w[1] == "sys_documentation"][0][2]
    assert ko == {"name": "u_widget_log", "element": "", "language": "ko", "label": "위젯 로그"}
    assert out["physical_table"] == "readable"
    assert out["update_set_capture"]["update_set"] == "Sprint 12 fixes"


def test_columns_run_through_create_field_and_stop_at_the_first_failure(world, monkeypatch):
    seen = []

    def fake_field(config, auth, p):
        seen.append((p.element, p.confirm_column))
        return {"success": p.element != "u_b", "message": "type missing"}

    monkeypatch.setattr(dt, "_create_field", fake_field)
    cols = [
        {"element": e, "internal_type": "string", "column_label": e} for e in ("u_a", "u_b", "u_c")
    ]
    out = _call(columns=cols, confirm_table="u_widget_log")
    assert seen == [("u_a", "u_widget_log.u_a"), ("u_b", "u_widget_log.u_b")]
    assert out["success"] is False
    assert out["columns"][1] == {"element": "u_b", "success": False, "message": "type missing"}
    assert out["columns_not_attempted"] == ["u_c"]


def test_labels_are_read_back_not_assumed(world):
    out = _call(label="MCP Widget Log", labels={"ko": "위젯 로그"}, confirm_table="u_widget_log")
    assert out["success"] is True, out
    assert out["labels"] == {"en": "MCP Widget Log", "ko": "위젯 로그"}
    # The row's own title-cased copy is not shown as the table's label.
    assert "label" not in out["table"]


def test_a_label_stored_differently_is_a_failure(world):
    world.store_label = lambda text: text[:2]
    out = _call(labels={"ko": "위젯 로그"}, confirm_table="u_widget_log")
    assert out["success"] is False
    assert out["labels_not_applied"] == {"ko": {"requested": "위젯 로그", "actual": "위젯"}}
