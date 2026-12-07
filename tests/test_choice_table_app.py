"""manage_choice writes a table's choices from the table's own app, then goes back.

Measured live: re-activating universal_request.state rows (app Universal Request,
configuration_access=false) from a Global session answered 403 on every row,
and the tool returned only "HTTP Error 403: Forbidden" — so the caller told the
user to do it by hand. The fake refuses a sys_choice write whose session app is
not the table's, as the server did: a write that forgets to switch fails here.
"""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from servicenow_mcp.policies import write_guards as wg
from servicenow_mcp.tools import choice_tools as ct
from servicenow_mcp.tools import session_context_tools as sct
from servicenow_mcp.tools.choice_tools import ManageChoiceParams, manage_choice
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig

TABLE_APP = "aaaa1111bbbb2222cccc3333dddd4444"
GLOBAL_SET = "bbbb2222cccc3333dddd4444eeee5555"
APP_SET = "cccc3333dddd4444eeee5555ffff6666"
APP_DEFAULT = "dddd4444eeee5555ffff6666aaaa7777"
ROW = "eeee5555ffff6666aaaa7777bbbb8888"
NAMES = {GLOBAL_SET: "global_work", APP_SET: "app_work", APP_DEFAULT: "Default"}


def _config():
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(type=AuthType.BASIC, basic=BasicAuthConfig(username="u", password="p")),
    )


class _Instance:
    def __init__(self, *, start_app="global", app_set=APP_SET, table_app=TABLE_APP):
        self.app = start_app
        self.remembered = {"global": GLOBAL_SET, TABLE_APP: app_set}
        self.update_set = self.remembered[start_app]
        self.table_app = table_app
        self.app_calls = []
        self.writes = []
        self.row = {
            "sys_id": ROW,
            "name": "my_table",
            "element": "state",
            "value": "1",
            "label": "New",
            "sequence": "1",
            "dependent_value": "",
            "inactive": "true",
            "language": "ko",
        }

    # -- session ---------------------------------------------------------
    def get_current(self, config, auth, endpoint):
        if endpoint == sct._APP_ENDPOINT:
            return {"sys_id": self.app, "name": "Global" if self.app == "global" else "My App"}
        return {"sys_id": self.update_set, "name": NAMES[self.update_set]}

    def ensure_app(self, config, auth, app_id):
        self.app_calls.append(app_id)
        if app_id == self.app:
            return {"switched": False, "already_current": True}
        self.app = app_id
        self.update_set = self.remembered[app_id]
        return {"switched": True, "success": True}

    def ensure_set(self, config, auth, set_id):
        self.update_set = set_id
        return {"switched": True, "success": True}

    # -- table API -------------------------------------------------------
    def query(self, config, auth, *, table, query, fields, **kw):
        if table == "sys_dictionary":
            return [{"name": "my_table", "element": "state", "choice": "1", "dependent": ""}], None
        if table == "sys_db_object":
            return [{"sys_scope": self.table_app, "sys_scope.name": "My App"}], None
        return [dict(self.row)], None

    def request(self, method, url, json=None, **kw):
        resp = MagicMock()
        if self.app != self.table_app:
            err = Exception("HTTP Error 403: Forbidden")
            err.response = MagicMock(status_code=403)
            err.response.json.return_value = {
                "error": {"message": "Operation Failed", "detail": "ACL Exception Update Failed"}
            }
            resp.raise_for_status.side_effect = err
            return resp
        self.writes.append((self.app, self.update_set, json))
        self.row.update(json)
        resp.json.return_value = {"result": {}}
        return resp


@pytest.fixture(autouse=True)
def _fresh_confirmations():
    wg._CONFIRMED_UPDATE_SETS.clear()
    yield
    wg._CONFIRMED_UPDATE_SETS.clear()


def _run(inst, *, browser=True, **kw):
    kw.setdefault("action", "deactivate")
    kw.setdefault("inactive", False)
    with ExitStack() as stack:
        stack.enter_context(patch.object(sct, "_is_browser_auth", return_value=browser))
        stack.enter_context(patch.object(sct, "_get_current", inst.get_current))
        stack.enter_context(patch.object(sct, "ensure_current_app", inst.ensure_app))
        stack.enter_context(patch.object(sct, "ensure_current_update_set", inst.ensure_set))
        stack.enter_context(
            patch.object(
                sct,
                "get_current_update_set",
                lambda *a, **k: {"sys_id": inst.update_set, "name": NAMES[inst.update_set]},
            )
        )
        stack.enter_context(patch.object(ct, "sn_query_page", side_effect=inst.query))
        stack.enter_context(patch.object(ct, "table_ancestry", return_value=["my_table"]))
        stack.enter_context(patch.object(ct, "invalidate_query_cache"))
        auth = MagicMock()
        auth.get_headers.return_value = {}
        auth.make_request.side_effect = inst.request
        params = ManageChoiceParams(table="my_table", field="state", value="1", language="ko", **kw)
        return manage_choice(_config(), auth, params)


def _confirm(set_id):
    wg._CONFIRMED_UPDATE_SETS.add(("https://test.service-now.com", set_id))


def test_a_choice_of_a_scoped_table_is_written_from_its_app_and_the_session_goes_back():
    inst = _Instance()
    _confirm(APP_SET)
    out = _run(inst)
    assert out["success"] and out["verified"], out
    assert inst.writes == [(TABLE_APP, APP_SET, {"inactive": "false"})]
    assert inst.app_calls == [TABLE_APP, "global"]
    assert (inst.app, inst.update_set) == ("global", GLOBAL_SET)
    assert out["captured_in"] == {"app": "My App", "update_set": "app_work"}
    assert out["session_application"]["restored"] is True


def test_the_apps_default_set_is_a_question_and_nothing_is_written():
    inst = _Instance(app_set=APP_DEFAULT)
    out = _run(inst, confirm_update_set="Default")
    assert out["error"] == "UPDATE_SET_QUESTION" and out["decision_required"], out
    assert inst.writes == []
    assert (inst.app, inst.update_set) == ("global", GLOBAL_SET)
    assert any("set_app" in n and TABLE_APP in n for n in out["next"])


def test_an_unconfirmed_set_asks_once_then_naming_it_writes():
    inst = _Instance()
    first = _run(inst)
    assert first["error"] == "UPDATE_SET_QUESTION" and inst.writes == []
    assert "confirm_update_set='app_work'" in first["next"][0]
    assert (inst.app, inst.update_set) == ("global", GLOBAL_SET)

    second = _run(inst, confirm_update_set="app_work")
    assert second["success"], second
    assert inst.writes == [(TABLE_APP, APP_SET, {"inactive": "false"})]


def test_a_session_already_in_the_tables_app_writes_without_switching():
    inst = _Instance(start_app=TABLE_APP)
    out = _run(inst)
    assert out["success"], out
    assert inst.app_calls == [] and "session_application" not in out


def test_a_refusal_carries_the_servers_own_reason():
    inst = _Instance()
    out = _run(inst, browser=False)  # no session switching without browser auth
    assert out["success"] is False and out["error"] == "WRITE_REFUSED"
    assert out["http_status"] == 403
    assert "ACL Exception Update Failed" in out["server_message"]
    assert any("configuration_access" in n for n in out["next"])


def test_dry_run_says_the_write_will_switch_apps_and_switches_nothing():
    inst = _Instance()
    out = _run(inst, dry_run=True)
    assert out["dry_run"] and "switches to My App" in out["session_switch"]
    assert inst.app_calls == [] and inst.writes == []


def test_set_on_an_inactive_option_says_it_stays_inactive():
    inst = _Instance(start_app=TABLE_APP)
    out = _run(inst, action="set", label="Fresh", inactive=True)
    assert out["success"], out
    assert "stays inactive" in out["note"] and "inactive=false" in out["note"]
