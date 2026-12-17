"""compare_instances batch mode: whole tables to files, totals back."""

import json

import pytest

from servicenow_mcp.tools import instance_batch_compare as bc

A1, A2, A3 = (
    "aaaa1111bbbb2222cccc3333dddd4441",
    "aaaa1111bbbb2222cccc3333dddd4442",
    "aaaa1111bbbb2222cccc3333dddd4443",
)
B1, B2 = "bbbb1111cccc2222dddd3333eeee4441", "bbbb1111cccc2222dddd3333eeee4442"
SCOPE_G = "cccc1111dddd2222eeee3333ffff4441"


@pytest.fixture
def fake(monkeypatch):
    data = {
        "dev": {
            "sys_scope": [
                {"sys_id": SCOPE_G, "scope": "global"},
                {"sys_id": "s2", "scope": "x_myapp"},
            ],
            "sys_ui_message": [
                {
                    "sys_id": A1,
                    "key": "k1",
                    "message": "Hello",
                    "sys_scope": SCOPE_G,
                    "sys_updated_on": "1",
                },
                {"sys_id": A2, "key": "k2", "message": "Same  text", "sys_scope": SCOPE_G},
                {"sys_id": A3, "key": "k3", "message": "x", "sys_scope": SCOPE_G},
                {"sys_id": B1, "key": "moved", "message": "m", "sys_scope": SCOPE_G},
            ],
        },
        "qa": {
            "sys_scope": [{"sys_id": SCOPE_G, "scope": "global"}],
            "sys_ui_message": [
                {
                    "sys_id": A1,
                    "key": "k1",
                    "message": "Hi",
                    "sys_scope": SCOPE_G,
                    "sys_updated_on": "2",
                },
                {"sys_id": A2, "key": "k2", "message": "Same text", "sys_scope": SCOPE_G},
                {"sys_id": A3, "key": "k3", "message": "x", "order": "5", "sys_scope": SCOPE_G},
                {"sys_id": B2, "key": "moved", "message": "m", "sys_scope": SCOPE_G},
            ],
        },
    }
    hidden = {"qa": 0}

    def alias(config):
        return config

    def page(config, auth, *, table, **kw):
        rows = data[alias(config)].get(table)
        if rows is None:
            raise RuntimeError("Invalid table")
        return rows[:1], len(rows) + (hidden["qa"] if alias(config) == "qa" else 0)

    def query_all(config, auth, *, table, query, fields, **kw):
        rows = data[alias(config)][table]
        if query.startswith("sys_idIN"):
            ids = set(query[len("sys_idIN") :].split(","))
            rows = [r for r in rows if r["sys_id"] in ids]
        return [dict(r) for r in rows]

    monkeypatch.setattr(bc, "sn_query_page", page)
    monkeypatch.setattr(bc, "sn_query_all", query_all)
    monkeypatch.setattr(bc, "_field_check", lambda *a, **k: (None, True))
    monkeypatch.setattr(bc, "invalidate_query_cache", lambda **k: None)
    return {"contexts": {"dev": ("dev", None), "qa": ("qa", None)}, "hidden": hidden}


def _run(fake, tmp_path, tables, noise=()):
    return bc.batch_compare(
        source="dev",
        target="qa",
        tables=tables,
        noise_fields=list(noise),
        save_dir=str(tmp_path / "out"),
        contexts=fake["contexts"],
    )


def test_a_table_is_compared_whole_and_written_to_its_file(fake, tmp_path):
    out = _run(fake, tmp_path, [{"table": "sys_ui_message"}], noise=["order"])

    row = out["tables"][0]
    assert row["complete"] is True
    # A1 differs; A2 only by spacing; A3 only by a noise field; stamps ignored.
    assert row["totals"] == {
        "dev_total": 4,
        "qa_total": 4,
        "matched": 3,
        "same": 2,
        "noise_only": 1,
        "different": 1,
        "dev_only": 1,
        "qa_only": 1,
    }
    saved = json.loads((tmp_path / "out" / "sys_ui_message.json").read_text())
    assert saved["different"] == [{"key": A1, "fields_changed": ["message"], "scope": "global"}]
    assert saved["dev_only"] == [f"{B1} [global]"]
    assert "sys_updated_on" not in saved["compared_fields"]
    apps = json.loads((tmp_path / "out" / "apps.json").read_text())
    assert apps == {"dev_only_apps": ["x_myapp"], "qa_only_apps": []}
    # Nothing per row comes back to the chat.
    assert "different" not in row and "dev_only" not in row


def test_content_fields_pair_a_record_recreated_under_another_sys_id(fake, tmp_path):
    out = _run(fake, tmp_path, [{"table": "sys_ui_message", "content_fields": ["key"]}])

    assert out["tables"][0]["totals"]["matched_by_content"] == 1
    saved = json.loads((tmp_path / "out" / "sys_ui_message.json").read_text())
    assert saved["matched_by_content"] == [[B1, B2]]
    assert saved["dev_only"] == [] and saved["qa_only"] == []


def test_rows_hidden_from_this_session_mark_the_table_incomplete(fake, tmp_path):
    fake["hidden"]["qa"] = 3

    out = _run(fake, tmp_path, [{"table": "sys_ui_message"}])

    assert out["tables"][0]["complete"] is False
    assert out["incomplete_tables"] == ["sys_ui_message"]
    saved = json.loads((tmp_path / "out" / "sys_ui_message.json").read_text())
    assert "3 of 7 rows not readable" in saved["incomplete_because"][0]


def test_a_table_missing_on_a_side_is_skipped_with_its_reason(fake, tmp_path):
    out = _run(fake, tmp_path, [{"table": "x_nope"}, {"table": "sys_ui_message"}])

    assert "Invalid table" in json.dumps(out["tables"][0]["skipped"])
    assert out["tables"][1]["complete"] is True
    assert out["incomplete_tables"] == ["x_nope"]


def test_scope_file_is_read(tmp_path):
    path = tmp_path / "scope.json"
    path.write_text(json.dumps({"noise_fields": ["order"], "live": [{"table": "t"}]}))
    assert bc.load_scope(str(path))["live"] == [{"table": "t"}]
