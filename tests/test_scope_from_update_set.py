"""A create that names its update set has said where it goes: the set's application.

Nine creates in one session named ``update_set`` and no ``scope`` and were all
refused for the missing field, though the set itself answers the question.
"""

from types import SimpleNamespace

import pytest

from servicenow_mcp.tools import portal_crud_tools, session_context_tools
from servicenow_mcp.tools.portal_action_tools import ManagePortalActionParams
from servicenow_mcp.tools.portal_crud_tools import (
    ManagePortalComponentParams,
    scope_from_update_set,
)
from servicenow_mcp.tools.session_context_tools import scope_of_update_set

APP = "aaaa1111bbbb2222cccc3333dddd4444"
SET_ID = "eeee5555ffff6666aaaa7777bbbb8888"


def _sets(monkeypatch, rows):
    seen = {}

    def fake(config, auth_manager, **kw):
        seen.update(kw)
        return rows, len(rows)

    monkeypatch.setattr(session_context_tools, "sn_query_page", fake)
    return seen


def test_one_in_progress_set_gives_its_application(monkeypatch):
    seen = _sets(monkeypatch, [{"sys_id": SET_ID, "name": "Sprint 12 fixes", "application": APP}])
    assert scope_of_update_set(None, None, "Sprint 12 fixes") == {
        "scope": APP,
        "update_set": "Sprint 12 fixes",
    }
    assert seen["query"] == "state=in progress^name=Sprint 12 fixes"
    assert seen["display_value"] is False


def test_a_reference_object_and_a_sys_id_are_read_too(monkeypatch):
    seen = _sets(monkeypatch, [{"sys_id": SET_ID, "name": "S", "application": {"value": APP}}])
    assert scope_of_update_set(None, None, SET_ID)["scope"] == APP
    assert seen["query"] == f"sys_id={SET_ID}"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [
            {"sys_id": SET_ID, "name": "Sprint 12 fixes", "application": APP},
            {"sys_id": "1" * 32, "name": "Sprint 12 fixes", "application": "global"},
        ],
        # A dropped filter returns other sets: none of them is the one named.
        [{"sys_id": SET_ID, "name": "Another set", "application": APP}],
    ],
)
def test_no_set_or_several_is_not_a_scope(monkeypatch, rows):
    _sets(monkeypatch, rows)
    out = scope_of_update_set(None, None, "Sprint 12 fixes")
    assert out["error"] == "not_unique" and "Pass scope" in out["message"]


def test_a_set_with_no_application_and_an_unread_set_are_not_a_scope(monkeypatch):
    _sets(monkeypatch, [{"sys_id": SET_ID, "name": "S", "application": ""}])
    assert scope_of_update_set(None, None, "S")["error"] == "no_application"

    def boom(*_a, **_k):
        raise RuntimeError("network")

    monkeypatch.setattr(session_context_tools, "sn_query_page", boom)
    assert scope_of_update_set(None, None, "S")["error"] == "resolve_failed"


def test_a_given_scope_is_never_replaced(monkeypatch):
    monkeypatch.setattr(
        portal_crud_tools, "scope_of_update_set", lambda *_a: pytest.fail("must not read")
    )
    params = SimpleNamespace(scope="global", update_set="S")
    assert scope_from_update_set(None, None, params) is None
    assert params.scope == "global"


def test_a_missing_scope_is_filled_or_the_create_is_refused(monkeypatch):
    monkeypatch.setattr(portal_crud_tools, "scope_of_update_set", lambda *_a: {"scope": APP})
    params = SimpleNamespace(scope=None, update_set="S")
    assert scope_from_update_set(None, None, params) is None
    assert params.scope == APP

    monkeypatch.setattr(
        portal_crud_tools,
        "scope_of_update_set",
        lambda *_a: {"error": "not_unique", "message": "2 sets. Pass scope."},
    )
    params = SimpleNamespace(scope=None, update_set="S")
    out = scope_from_update_set(None, None, params)
    assert out["success"] is False and "Nothing was created" in out["message"]
    assert params.scope is None


def test_the_models_accept_a_named_update_set_in_place_of_scope():
    ManagePortalComponentParams(action="create_widget", name="W", update_set="S")
    ManagePortalActionParams(
        action="create",
        kind="ui_message",
        fields={"key": "k", "language": "en", "message": "m"},
        update_set="S",
    )
    with pytest.raises(ValueError, match="scope is required.*or name update_set"):
        ManagePortalComponentParams(action="create_widget", name="W")


def test_a_page_create_takes_the_scope_from_its_update_set_too(monkeypatch):
    from servicenow_mcp.tools.portal_crud_tools import ManagePortalLayoutParams

    params = ManagePortalLayoutParams(
        action="create_page", page_id="sample_page_one", title="T", update_set="S", dry_run=True
    )
    monkeypatch.setattr(
        portal_crud_tools,
        "scope_of_update_set",
        lambda *_a: {"error": "not_unique", "message": "0 sets. Pass scope."},
    )
    out = portal_crud_tools.manage_portal_layout(None, None, params)
    assert out["success"] is False and out["error"] == "scope_required"
    with pytest.raises(ValueError, match="scope is required"):
        ManagePortalLayoutParams(action="create_page", page_id="p", title="T")
