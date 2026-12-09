"""A write that names its update set leaves the user's session as it found it.

Measured: three sessions of one user share one current app + update set, so a
config write that switched to its named set left the next session's push
landing in (and asked about) that set.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from servicenow_mcp.server import _restore_session_if_set_named
from servicenow_mcp.tools import portal_crud_tools as crud
from servicenow_mcp.tools import session_context_tools as sct

GLB_SET = "aaaa1111bbbb2222cccc3333dddd0021"
APP_SET = "aaaa1111bbbb2222cccc3333dddd0022"
NAMED = "aaaa1111bbbb2222cccc3333dddd0023"
APP = "aaaa1111bbbb2222cccc3333dddd0024"
SET_APP = {GLB_SET: "global", APP_SET: APP, NAMED: APP}


@pytest.fixture
def session():
    state = {"app": "global", "remembered": {"global": GLB_SET, APP: APP_SET}}

    def current(config, auth, endpoint):
        assert endpoint == sct._APP_ENDPOINT
        return {"sys_id": state["app"]}

    def current_set(config, auth):
        return {"sys_id": state["remembered"][state["app"]], "name": "x"}

    def to_app(config, auth, app_id):
        if state["app"] == app_id:
            return {"switched": False, "already_current": True}
        state["app"] = app_id
        return {"switched": True}

    def to_set(config, auth, set_id, **_kw):
        if SET_APP[set_id] != state["app"]:
            return {"switched": False, "error": "x", "message": "Cannot set update set"}
        if state["remembered"][state["app"]] == set_id:
            return {"switched": False, "already_current": True}
        state["remembered"][state["app"]] = set_id
        return {"switched": True}

    with (
        patch.object(sct, "_is_browser_auth", return_value=True),
        patch.object(sct, "_get_current", side_effect=current),
        patch.object(sct, "get_current_update_set", side_effect=current_set),
        patch.object(crud, "get_current_update_set", side_effect=current_set),
        patch.object(sct, "ensure_current_app", side_effect=to_app),
        patch.object(crud, "ensure_current_app", side_effect=to_app),
        patch.object(sct, "ensure_current_update_set", side_effect=to_set),
        patch.object(crud, "ensure_current_update_set", side_effect=to_set),
    ):
        yield state


def test_the_write_lands_in_the_named_set_and_the_session_goes_back(session):
    landed = []

    def impl(config, auth, params):
        crud.align_session_for_create(config, auth, scope=APP, update_set=params.update_set)
        landed.append((session["app"], session["remembered"][session["app"]]))
        return {"success": True}

    params = SimpleNamespace(update_set=NAMED)
    wrapped = _restore_session_if_set_named("manage_config_record", impl, params)
    result = wrapped(SimpleNamespace(), SimpleNamespace(), params)

    assert landed == [(APP, NAMED)]
    assert session["app"] == "global"
    assert session["remembered"] == {"global": GLB_SET, APP: APP_SET}
    assert result["session_restored"]["restored"] is True


def test_a_write_that_raises_still_puts_the_session_back(session):
    def impl(config, auth, params):
        crud.align_session_for_create(config, auth, scope=APP, update_set=params.update_set)
        raise RuntimeError("boom")

    params = SimpleNamespace(update_set=NAMED)
    wrapped = _restore_session_if_set_named("manage_portal_action", impl, params)
    with pytest.raises(RuntimeError):
        wrapped(SimpleNamespace(), SimpleNamespace(), params)
    assert session["app"] == "global"
    assert session["remembered"] == {"global": GLB_SET, APP: APP_SET}


@pytest.mark.parametrize(
    "tool, update_set",
    [
        ("manage_config_record", None),  # no set named: nothing to undo
        ("manage_script_include", NAMED),  # does not switch to a named set
        ("update_remote_from_local", NAMED),  # restores on its own
    ],
)
def test_only_a_named_set_write_is_wrapped(tool, update_set):
    def impl(config, auth, params):
        return {}

    assert _restore_session_if_set_named(tool, impl, SimpleNamespace(update_set=update_set)) is impl


def test_outside_a_named_set_write_nothing_is_journaled(session):
    crud.align_session_for_create(SimpleNamespace(), SimpleNamespace(), scope=APP)
    # The old behaviour for an unwrapped call: the switch stays.
    assert session["app"] == APP
