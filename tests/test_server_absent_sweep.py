"""Local records a complete download did not return: deleted, or filtered out.

Removed only when the read is proven complete, the sys_id is gone from the
server, and the folder holds only downloaded bodies.
"""

import json
from unittest.mock import MagicMock

import pytest

from servicenow_mcp.tools import source_tools
from servicenow_mcp.tools.source_tools import SOURCE_CONFIG, _sweep_server_absent
from servicenow_mcp.utils.sync_anchor import field_sha

CFG = next(c for c in SOURCE_CONFIG.values() if c["table"] == "sys_script_fix")


def _tree(tmp_path, body="// body\n"):
    type_dir = tmp_path / "sys_script_fix"
    for key, sid in (("Kept_One", "aaaa1111"), ("Gone_One", "bbbb2222")):
        (type_dir / key).mkdir(parents=True)
        (type_dir / key / "_metadata.json").write_text(json.dumps({"sys_id": sid}))
        (type_dir / key / "script.js").write_text(body if key == "Gone_One" else "// x\n")
    (type_dir / "_map.json").write_text(
        json.dumps({"Kept_One": "aaaa1111", "Gone_One": "bbbb2222"})
    )
    (type_dir / "_sync_meta.json").write_text(
        json.dumps(
            {
                "Kept_One": {"sys_id": "aaaa1111"},
                "Gone_One": {
                    "sys_id": "bbbb2222",
                    "field_shas": {"script": field_sha("// body\n")},
                },
            }
        )
    )
    return type_dir


def _run(type_dir, monkeypatch, *, found=(), complete=True, subset=False, fail=False):
    def lookup(*args, **kwargs):
        if fail:
            raise RuntimeError("boom")
        return [{"sys_id": sid} for sid in found if sid in kwargs["query"]]

    monkeypatch.setattr(source_tools, "sn_query_all", lookup)
    warnings: list = []
    candidates = {"fix": ["bbbb2222"]}
    _sweep_server_absent(
        MagicMock(),
        MagicMock(),
        type_dir,
        source_type="fix",
        source_cfg=CFG,
        server_ids={"aaaa1111"},
        complete=complete,
        subset=subset,
        warnings=warnings,
        deletion_candidates=candidates,
    )
    return warnings, candidates


def test_a_deleted_record_holding_only_its_download_is_removed(tmp_path, monkeypatch):
    type_dir = _tree(tmp_path)

    warnings, candidates = _run(type_dir, monkeypatch)

    assert not (type_dir / "Gone_One").exists() and (type_dir / "Kept_One").exists()
    for name in ("_map.json", "_sync_meta.json"):
        assert list(json.loads((type_dir / name).read_text())) == ["Kept_One"]
    assert any("removed 1 server-deleted" in w for w in warnings)
    assert candidates == {}


def test_a_deleted_record_with_an_edit_is_kept(tmp_path, monkeypatch):
    type_dir = _tree(tmp_path, body="// my edit\n")

    warnings, candidates = _run(type_dir, monkeypatch)

    assert (type_dir / "Gone_One").exists()
    assert "Gone_One" in json.loads((type_dir / "_sync_meta.json").read_text())
    assert any("KEPT" in w and "script.js differs" in w for w in warnings)
    assert candidates == {"fix": ["bbbb2222"]}


@pytest.mark.parametrize("subset, warned", [(False, True), (True, False)])
def test_a_record_still_on_the_server_is_never_removed(tmp_path, monkeypatch, subset, warned):
    type_dir = _tree(tmp_path)

    warnings, _ = _run(type_dir, monkeypatch, found=["bbbb2222"], subset=subset)

    assert (type_dir / "Gone_One").exists()
    assert any("out of this download's filter" in w for w in warnings) is warned
    entry = json.loads((type_dir / "_sync_meta.json").read_text())["Gone_One"]
    assert bool(entry.get("outside_query_at")) is warned


@pytest.mark.parametrize("kw", [{"complete": False}, {"fail": True}])
def test_an_unproven_read_or_a_failed_lookup_removes_nothing(tmp_path, monkeypatch, kw):
    type_dir = _tree(tmp_path)

    warnings, _ = _run(type_dir, monkeypatch, **kw)

    assert (type_dir / "Gone_One").exists()
    assert "Gone_One" in json.loads((type_dir / "_map.json").read_text())
    assert not any("server-deleted" in w for w in warnings)


def test_a_record_returned_again_loses_its_out_of_filter_mark(tmp_path, monkeypatch):
    type_dir = _tree(tmp_path)
    meta = json.loads((type_dir / "_sync_meta.json").read_text())
    meta["Kept_One"]["outside_query_at"] = "2026-12-01T00:00:00+00:00"
    (type_dir / "_sync_meta.json").write_text(json.dumps(meta))

    _run(type_dir, monkeypatch, found=["bbbb2222"], complete=False)

    assert (
        "outside_query_at" not in json.loads((type_dir / "_sync_meta.json").read_text())["Kept_One"]
    )
