"""Two askme findings from one pdi session.

1. A business rule refused a route insert and the caller got only
   "HTTP Error 403: Forbidden": the rule's own message was in the body that
   raise_for_status dropped, so the cause had to be hunted down by hand.
2. manage_portal_layout had no update_set, so the only way to capture a page
   into its set was to switch the session every other terminal shares.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from servicenow_mcp.auth._http_session import _carry_server_reason, _SafeRedirectSession
from servicenow_mcp.policies.write_guards import _SWITCHES_TO_NAMED_SET
from servicenow_mcp.server import _restore_session_if_set_named
from servicenow_mcp.tools import portal_crud_tools as pct
from servicenow_mcp.tools.portal_crud_tools import ManagePortalLayoutParams

RULE_MSG = "Configurations of this portal cannot be modified."
SCOPE = "aaaa1111bbbb2222cccc3333dddd0031"
CONTAINER = "aaaa1111bbbb2222cccc3333dddd0032"
PAGE = "aaaa1111bbbb2222cccc3333dddd0033"


def _response(status, body):
    r = requests.Response()
    r.status_code = status
    r.reason = "Forbidden" if status == 403 else "OK"
    r.url = "https://test.service-now.com/api/now/table/sp_page_route_map"
    r._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return r


class TestServerReasonCarried:
    def test_a_refused_write_says_what_the_server_said(self):
        r = _response(403, {"error": {"message": RULE_MSG, "detail": "Operation Failed"}})
        _carry_server_reason(r)
        with pytest.raises(requests.HTTPError) as exc:
            r.raise_for_status()
        text = str(exc.value)
        assert "403" in text and RULE_MSG in text and "Operation Failed" in text
        assert exc.value.response is r

    def test_message_and_detail_are_not_repeated(self):
        r = _response(403, {"error": {"message": "Operation Failed", "detail": "Operation Failed"}})
        _carry_server_reason(r)
        with pytest.raises(requests.HTTPError) as exc:
            r.raise_for_status()
        assert str(exc.value).count("Operation Failed") == 1

    def test_a_non_json_body_leaves_the_status_line(self):
        r = _response(403, b"<html>blocked</html>")
        _carry_server_reason(r)
        with pytest.raises(requests.HTTPError) as exc:
            r.raise_for_status()
        assert "server said" not in str(exc.value)

    def test_a_success_is_untouched(self):
        r = _response(200, {"result": {}})
        _carry_server_reason(r)
        r.raise_for_status()
        assert "raise_for_status" not in vars(r)

    def test_the_session_wrapper_attaches_it(self):
        inner = MagicMock()
        inner.request.return_value = _response(403, {"error": {"message": RULE_MSG}})
        resp = _SafeRedirectSession(inner).request("POST", "https://test.service-now.com/x")
        with pytest.raises(requests.HTTPError, match="server said: " + RULE_MSG):
            resp.raise_for_status()


class TestLayoutUpdateSet:
    def test_an_edit_enters_the_named_set_in_the_records_app(self):
        with (
            patch.object(
                pct, "sn_query_page", return_value=([{"sys_id": CONTAINER, "sys_scope": SCOPE}], 1)
            ) as read,
            patch.object(
                pct,
                "align_session_for_create",
                return_value={"update_set_switch": {"switched": True, "name": "my_set"}},
            ) as align,
            patch.object(pct._layout_svc, "create_row", return_value={"success": True}),
        ):
            r = pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(
                    action="add_row", sp_container=CONTAINER, update_set="my_set"
                ),
            )
        assert read.call_args.kwargs["table"] == "sp_container"
        assert align.call_args.kwargs == {"scope": SCOPE, "update_set": "my_set"}
        assert r["update_set_switch"]["name"] == "my_set"

    def test_a_create_enters_the_named_set_in_the_given_scope(self):
        with (
            patch.object(pct, "sn_query_page") as read,
            patch.object(pct, "align_session_for_create", return_value={}) as align,
            patch.object(pct._layout_svc, "create_page", return_value={"success": True}),
        ):
            pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(
                    action="create_page", page_id="p", title="P", scope=SCOPE, update_set="s"
                ),
            )
        read.assert_not_called()
        assert align.call_args.kwargs == {"scope": SCOPE, "update_set": "s"}

    def test_a_missing_target_changes_nothing(self):
        with (
            patch.object(pct, "sn_query_page", return_value=([], 0)),
            patch.object(pct, "align_session_for_create") as align,
            patch.object(pct._layout_svc, "create_container") as create,
        ):
            r = pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(action="add_container", sp_page=PAGE, update_set="s"),
            )
        assert r["success"] is False and "Nothing was changed" in r["message"]
        align.assert_not_called()
        create.assert_not_called()

    def test_a_failed_switch_writes_nothing(self):
        err = {"success": False, "error": "update_set_switch_failed"}
        with (
            patch.object(pct, "sn_query_page", return_value=([{"sys_scope": SCOPE}], 1)),
            patch.object(pct, "align_session_for_create", return_value={"error": err}),
            patch.object(pct._layout_svc, "create_container") as create,
        ):
            r = pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(action="add_container", sp_page=PAGE, update_set="s"),
            )
        assert r == err
        create.assert_not_called()

    def test_without_a_named_set_an_edit_does_not_touch_the_session(self):
        with (
            patch.object(pct, "sn_query_page") as read,
            patch.object(pct, "align_session_for_create") as align,
            patch.object(pct._layout_svc, "create_row", return_value={"success": True}),
        ):
            pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(action="add_row", sp_container=CONTAINER),
            )
        read.assert_not_called()
        align.assert_not_called()

    def test_a_dry_run_does_not_switch(self):
        with (
            patch.object(pct, "align_session_for_create") as align,
            patch.object(pct._layout_svc, "update_page", return_value={"success": True}),
        ):
            pct.manage_portal_layout(
                SimpleNamespace(),
                MagicMock(),
                ManagePortalLayoutParams(
                    action="update_page", sys_id=PAGE, title="T", dry_run=True, update_set="s"
                ),
            )
        align.assert_not_called()

    def test_the_session_is_restored_and_g11_takes_the_named_set(self):
        assert "manage_portal_layout" in _SWITCHES_TO_NAMED_SET

        def impl(config, auth, params):
            return {}

        wrapped = _restore_session_if_set_named(
            "manage_portal_layout", impl, SimpleNamespace(update_set="s")
        )
        assert wrapped is not impl


class TestSameNameSetResolvedInTheWritesApp:
    """Measured: a set name shared by 4 apps refused a write whose app was known."""

    ROWS = [
        {"sys_id": f"aaaa1111bbbb2222cccc3333dddd004{i}", "name": "s1", "application": app}
        for i, app in enumerate(("Global", "Employee Center", "Universal Request"))
    ]

    def _resolve(self, application, in_app):
        from servicenow_mcp.tools import session_context_tools as sct

        calls = []

        def query(config, auth, **kw):
            calls.append(kw["query"])
            return (in_app if "^application=" in kw["query"] else self.ROWS), None

        with patch.object(sct, "sn_query_page", side_effect=query):
            out = sct._resolve_update_set_by_name(
                SimpleNamespace(), MagicMock(), "s1", application=application
            )
        return out, calls

    def test_the_set_in_the_writes_app_is_taken(self):
        out, calls = self._resolve(SCOPE, [self.ROWS[1]])
        assert out["sys_id"] == self.ROWS[1]["sys_id"]
        assert calls[1] == f"state=in progress^name=s1^application={SCOPE}"

    def test_none_in_that_app_still_asks_and_names_the_right_param(self):
        out, _ = self._resolve(SCOPE, [])
        assert out["error"] == "ambiguous" and len(out["candidates"]) == 3
        assert "update_set=<sys_id>" in out["message"]

    def test_without_an_app_nothing_extra_is_read(self):
        out, calls = self._resolve(None, [])
        assert out["error"] == "ambiguous" and len(calls) == 1


def test_json_text_arrays_and_objects_pass_the_schema():
    from servicenow_mcp.server import _normalize_arguments

    schema = {
        "properties": {
            "query": {"type": "string"},
            "widget_ids": {"type": "array"},
            "fields": {"type": "object"},
        }
    }
    out = _normalize_arguments(
        "any_tool",
        {"query": "[x]", "widget_ids": '["a", "b"]', "fields": '{"k": "v"}'},
        schema,
    )
    assert out == {"query": "[x]", "widget_ids": ["a", "b"], "fields": {"k": "v"}}
    # Not JSON, or JSON of another kind, is left for the schema to refuse.
    out = _normalize_arguments("any_tool", {"widget_ids": "[a, b"}, schema)
    assert out["widget_ids"] == "[a, b"
    out = _normalize_arguments("any_tool", {"widget_ids": '{"a": 1}'}, schema)
    assert out["widget_ids"] == '{"a": 1}'


def test_a_translation_is_created_without_a_scope():
    """sys_translated_text has no sys_scope: requiring one refused it twice."""
    from servicenow_mcp.tools import portal_action_tools as pat

    params = pat.ManagePortalActionParams(
        action="create",
        kind="translation",
        fields={
            "tablename": "sp_page",
            "fieldname": "title",
            "documentkey": PAGE,
            "language": "ko",
            "value": "v",
        },
    )
    assert params.scope is None
    with pytest.raises(ValueError, match="scope is required"):
        pat.ManagePortalActionParams(
            action="create",
            kind="ui_message",
            fields={"key": "k", "language": "ko", "message": "m"},
        )
