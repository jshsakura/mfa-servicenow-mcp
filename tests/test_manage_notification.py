"""Tests for manage_notification (sysevent_email_action / sysevent_email_template)."""

import unittest
from unittest.mock import MagicMock, patch

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.notification_tools import ManageNotificationParams, manage_notification
from servicenow_mcp.tools.sn_api import invalidate_query_cache
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig

SVC = "servicenow_mcp.services.notification"


def _mock_response(result):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"result": result}
    return resp


class TestManageNotification(unittest.TestCase):
    def setUp(self):
        invalidate_query_cache()
        auth_config = AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="u", password="p"),
        )
        self.config = ServerConfig(
            instance_url="https://test.service-now.com",
            auth=auth_config,
        )
        self.auth = MagicMock(spec=AuthManager)
        self.auth.get_headers.return_value = {"Content-Type": "application/json"}

    def _run(self, **kw):
        return manage_notification(self.config, self.auth, ManageNotificationParams(**kw))

    # --- list ---

    @patch(f"{SVC}.sn_query_page")
    def test_list_happy(self, mock_query):
        mock_query.return_value = (
            [
                {
                    "sys_id": "n1",
                    "subject": "Returned to request",
                    "collection": "x_myapp_alpha",
                    "event_name": "activate.life.cycle.migration",
                    "condition": "stateCHANGESFROM4^stateCHANGESTO3",
                    "category": {"display_value": "Misc"},
                    "template": {"display_value": "request.returned.notice"},
                    "active": {"display_value": "false"},
                    "weight": "0",
                    "recipient_users": "",
                    "recipient_groups": "",
                    "recipient_fields": "assignment_group,requestor",
                    "message_html": "",
                    "message_text": "",
                    "from": "",
                    "reply_to": "",
                    "sys_scope": {"display_value": "TestApp"},
                    "sys_updated_on": "2026-01-01 00:00:00",
                }
            ],
            1,
        )
        result = self._run(action="list", collection="x_myapp_alpha")
        self.assertTrue(result["success"])
        self.assertEqual(1, len(result["notifications"]))
        self.assertEqual("n1", result["notifications"][0]["sys_id"])
        self.assertEqual("Misc", result["notifications"][0]["category"])
        self.assertFalse(result["notifications"][0]["active"])
        _, kwargs = mock_query.call_args
        self.assertEqual("collection=x_myapp_alpha", kwargs["query"])
        self.assertEqual("sysevent_email_action", kwargs["table"])

    @patch("servicenow_mcp.tools.sn_api.sn_count")
    def test_list_count_only(self, mock_count):
        mock_count.return_value = 3
        result = self._run(action="list", active=True, count_only=True)
        self.assertTrue(result["success"])
        self.assertEqual(3, result["count"])
        mock_count.assert_called_once_with(
            self.config, self.auth, "sysevent_email_action", "active=true"
        )

    @patch("servicenow_mcp.tools.sn_api.sn_count")
    def test_list_count_only_reports_a_read_that_failed(self, mock_count):
        mock_count.side_effect = RuntimeError("stats endpoint timed out")
        result = self._run(action="list", count_only=True)
        self.assertFalse(result["success"])
        self.assertIn("timed out", result["message"])
        self.assertNotIn("count", result)

    # --- get ---

    @patch(f"{SVC}.sn_query_page")
    def test_get_not_found(self, mock_query):
        mock_query.return_value = ([], 0)
        result = self._run(action="get", sys_id="ghost")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])

    # --- create: reference resolution ---

    @patch(f"{SVC}.sn_query_page")
    def test_create_resolves_category_and_template_by_name(self, mock_query):
        mock_query.side_effect = [
            ([{"sys_id": "cat1", "name": "Misc"}], 1),  # category lookup
            ([{"sys_id": "tpl1", "name": "request.returned.notice"}], 1),  # template lookup
        ]
        self.auth.make_request.return_value = _mock_response(
            {"sys_id": "n1", "subject": "Returned"}
        )
        result = self._run(
            action="create",
            category="Misc",
            template="request.returned.notice",
            collection="x_myapp_alpha",
            subject="Returned",
        )
        self.assertTrue(result["success"])
        _, kwargs = self.auth.make_request.call_args
        self.assertEqual("cat1", kwargs["json"]["category"])
        self.assertEqual("tpl1", kwargs["json"]["template"])

    @patch(f"{SVC}.sn_query_page")
    def test_create_unresolvable_category_fails_loud(self, mock_query):
        mock_query.return_value = ([], 0)  # category lookup miss
        result = self._run(action="create", category="Nonexistent Category")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])
        self.auth.make_request.assert_not_called()

    @patch(f"{SVC}.sn_query_page")
    def test_create_from_address_maps_to_reserved_field_name(self, mock_query):
        mock_query.return_value = ([{"sys_id": "cat1", "name": "Misc"}], 1)
        self.auth.make_request.return_value = _mock_response({"sys_id": "n1", "subject": "x"})
        result = self._run(action="create", category="Misc", from_address="noreply@example.com")
        self.assertTrue(result["success"])
        _, kwargs = self.auth.make_request.call_args
        self.assertEqual("noreply@example.com", kwargs["json"]["from"])
        self.assertNotIn("from_address", kwargs["json"])

    @patch(f"{SVC}.sn_query_page")
    def test_create_writes_name_and_the_trigger_checkboxes(self, mock_query):
        """The four fields a notification is USELESS without: without them a
        created record has no name and fires on nothing."""
        mock_query.return_value = ([{"sys_id": "cat1", "name": "Misc"}], 1)
        self.auth.make_request.return_value = _mock_response(
            {"sys_id": "n1", "name": "State Changed Return"}
        )
        result = self._run(
            action="create",
            category="Misc",
            name="State Changed Return",
            collection="x_myapp_alpha",
            action_insert=False,
            action_update=True,
            send_self=False,
            active=True,
        )
        self.assertTrue(result["success"])
        _, kwargs = self.auth.make_request.call_args
        body = kwargs["json"]
        self.assertEqual("State Changed Return", body["name"])
        self.assertEqual("false", body["action_insert"])
        self.assertEqual("true", body["action_update"])
        self.assertEqual("false", body["send_self"])
        self.assertEqual("true", body["active"])
        self.assertEqual("State Changed Return", result["name"])

    @patch(f"{SVC}.sn_query_page")
    def test_create_omits_triggers_left_unset(self, mock_query):
        """None means "do not write", not False — an unset checkbox must not
        silently overwrite the platform default."""
        mock_query.return_value = ([{"sys_id": "cat1", "name": "Misc"}], 1)
        self.auth.make_request.return_value = _mock_response({"sys_id": "n1"})
        self._run(action="create", category="Misc", name="Only a name")
        _, kwargs = self.auth.make_request.call_args
        for f in ("action_insert", "action_update", "send_self"):
            self.assertNotIn(f, kwargs["json"])

    @patch(f"{SVC}.sn_query_page")
    def test_an_event_name_the_instance_set_is_reported_as_not_ours(self, mock_query):
        mock_query.return_value = ([{"sys_id": "cat1", "name": "Misc"}], 1)
        self.auth.make_request.return_value = _mock_response(
            {"sys_id": "n1", "event_name": "some.event"}
        )
        result = self._run(action="create", category="Misc", name="Engine notice")
        _, kwargs = self.auth.make_request.call_args
        self.assertNotIn("event_name", kwargs["json"])
        self.assertEqual(result["event_name"], "some.event")
        self.assertIn("did not send one", result["event_name_note"])

    @patch(f"{SVC}.sn_query_page")
    def test_get_reports_trigger_state_as_booleans(self, mock_query):
        mock_query.return_value = (
            [
                {
                    "sys_id": "n1",
                    "name": "State Changed Return",
                    "active": "true",
                    "action_insert": "false",
                    "action_update": "true",
                    "send_self": "false",
                }
            ],
            1,
        )
        notif = self._run(action="get", sys_id="n1")["notification"]
        self.assertEqual("State Changed Return", notif["name"])
        self.assertIs(True, notif["action_update"])
        self.assertIs(False, notif["action_insert"])
        self.assertIs(False, notif["send_self"])

    # --- update ---

    @patch(f"{SVC}.sn_query_page")
    def test_update_recipient_fields(self, mock_query):
        mock_query.return_value = ([{"sys_id": "n1", "subject": "S"}], 1)
        self.auth.make_request.return_value = _mock_response({"sys_id": "n1", "subject": "S"})
        result = self._run(
            action="update", sys_id="n1", recipient_fields="assignment_group,requestor"
        )
        self.assertTrue(result["success"])
        _, kwargs = self.auth.make_request.call_args
        self.assertEqual("assignment_group,requestor", kwargs["json"]["recipient_fields"])

    @patch(f"{SVC}.sn_query_page")
    def test_update_not_found(self, mock_query):
        mock_query.return_value = ([], 0)
        result = self._run(action="update", sys_id="ghost", subject="x")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])
        self.auth.make_request.assert_not_called()

    @patch(f"{SVC}.build_update_preview")
    @patch(f"{SVC}.sn_query_page")
    def test_update_dry_run(self, mock_query, mock_preview):
        mock_query.return_value = ([{"sys_id": "n1", "subject": "S"}], 1)
        mock_preview.return_value = {"dry_run": True, "operation": "update"}
        result = self._run(action="update", sys_id="n1", active=False, dry_run=True)
        self.assertTrue(result["dry_run"])
        self.auth.make_request.assert_not_called()
        mock_preview.assert_called_once()

    # --- templates ---

    @patch(f"{SVC}.sn_query_page")
    def test_list_templates_happy(self, mock_query):
        mock_query.return_value = (
            [
                {
                    "sys_id": "tpl1",
                    "name": "request.returned.notice",
                    "subject": "s",
                    "collection": "",
                    "message_html": "<p>hi</p>",
                    "message_text": "hi",
                    "sys_scope": {"display_value": "TestApp"},
                    "sys_updated_on": "2026-01-01 00:00:00",
                }
            ],
            1,
        )
        result = self._run(action="list_templates", query="returned")
        self.assertTrue(result["success"])
        self.assertEqual(1, len(result["templates"]))
        _, kwargs = mock_query.call_args
        self.assertEqual("sysevent_email_template", kwargs["table"])

    def test_create_template_happy(self):
        self.auth.make_request.return_value = _mock_response(
            {"sys_id": "tpl1", "name": "request.returned.notice"}
        )
        result = self._run(
            action="create_template",
            name="request.returned.notice",
            subject="${number} returned",
            message_html="<p>hi</p>",
        )
        self.assertTrue(result["success"])
        args, kwargs = self.auth.make_request.call_args
        self.assertEqual("POST", args[0])
        self.assertTrue(args[1].endswith("/api/now/table/sysevent_email_template"))
        self.assertEqual("request.returned.notice", kwargs["json"]["name"])

    # --- create: dry_run must not write ---
    # The flag was accepted on create and dropped: it is declared on the params
    # model so every action takes it, and _FIELDS_BY_ACTION leaving it off
    # `create` rejected nothing (that map narrows the ADVERTISED schema, it does
    # not validate). The caller asked for a preview and got a real record.

    @patch(f"{SVC}.sn_query_page")
    def test_create_dry_run_previews_without_posting(self, mock_query):
        mock_query.side_effect = [
            ([{"sys_id": "cat1", "name": "Misc"}], 1),
            ([{"sys_id": "tpl1", "name": "request.returned.notice"}], 1),
        ]
        result = self._run(
            action="create",
            category="Misc",
            template="request.returned.notice",
            collection="x_myapp",
            subject="Returned",
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual("create", result["operation"])
        self.assertEqual("sysevent_email_action", result["target"]["table"])
        # Resolved to sys_ids: the preview shows what the SERVER would receive,
        # not the names the caller typed.
        self.assertEqual("cat1", result["proposed_record"]["category"])
        self.assertEqual("tpl1", result["proposed_record"]["template"])
        self.auth.make_request.assert_not_called()

    def test_create_template_dry_run_previews_without_posting(self):
        result = self._run(
            action="create_template",
            name="request.returned.notice",
            subject="${number} returned",
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual("sysevent_email_template", result["target"]["table"])
        self.assertEqual("request.returned.notice", result["proposed_record"]["name"])
        self.auth.make_request.assert_not_called()

    def test_a_create_preview_has_the_same_shape_as_every_other_preview(self):
        """Built with the shared helper, not hand-rolled.

        A create preview is thinner than an update's by nature — there is no
        existing record to diff against — and that is fine. What is not fine is
        a second preview shape under the same name: a caller who reads
        `warnings` and `precision_notes` on one and not the other cannot tell
        which guarantees it just got.
        """
        result = self._run(action="create_template", name="request.returned.notice", dry_run=True)
        for key in ("dry_run", "operation", "target", "proposed_record", "warnings"):
            self.assertIn(key, result)
        self.assertIn("precision_notes", result)

    @patch(f"{SVC}.sn_query_page")
    def test_update_template_not_found(self, mock_query):
        mock_query.return_value = ([], 0)
        result = self._run(action="update_template", sys_id="ghost", subject="x")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])

    # --- validation ---

    def test_validation_errors(self):
        bad = [
            {"action": "get"},
            {"action": "get_template"},
            {"action": "create"},  # no category
            {"action": "create_template"},  # no name
            {"action": "update", "sys_id": "n1"},  # no field to change
            {"action": "update"},  # no sys_id
            {"action": "update_template", "sys_id": "t1"},  # no field to change
            {"action": "get_mail_script"},
            {"action": "create_mail_script", "script": "x"},  # no name
            {"action": "update_mail_script", "sys_id": "m1"},  # no field to change
            {"action": "update_mail_script", "script": "x"},  # no sys_id
            {"action": "get_layout"},
            {"action": "create_layout", "layout": "<p/>"},  # no name
            {"action": "update_layout", "sys_id": "l1"},  # no field to change
        ]
        for kw in bad:
            with self.assertRaises(ValueError):
                ManageNotificationParams(**kw)

    # --- template -> email layout link ---

    @patch(f"{SVC}.sn_query_page")
    def test_create_template_resolves_email_layout_by_name(self, mock_query):
        mock_query.return_value = ([{"sys_id": "lay1", "name": "Standard Layout"}], 1)
        self.auth.make_request.return_value = _mock_response({"sys_id": "t1", "name": "tpl"})
        result = self._run(action="create_template", name="tpl", email_layout="Standard Layout")
        self.assertTrue(result["success"])
        _, qkw = mock_query.call_args
        self.assertEqual("sys_email_layout", qkw["table"])
        _, kwargs = self.auth.make_request.call_args
        self.assertEqual("lay1", kwargs["json"]["email_layout"])

    @patch(f"{SVC}.sn_query_page")
    def test_update_template_unresolvable_layout_fails_loud(self, mock_query):
        mock_query.side_effect = [
            ([{"sys_id": "t1", "name": "tpl"}], 1),  # existing template
            ([], 0),  # layout lookup miss
        ]
        result = self._run(action="update_template", sys_id="t1", email_layout="Nope")
        self.assertFalse(result["success"])
        self.assertIn("sys_email_layout not found", result["message"])
        self.auth.make_request.assert_not_called()

    def test_update_template_layout_by_sys_id_skips_lookup(self):
        with patch(f"{SVC}.sn_query_page") as mock_query:
            mock_query.return_value = ([{"sys_id": "t1", "name": "tpl"}], 1)
            self.auth.make_request.return_value = _mock_response({"sys_id": "t1", "name": "tpl"})
            result = self._run(action="update_template", sys_id="t1", email_layout="sys_id:lay9")
        self.assertTrue(result["success"])
        self.assertEqual(1, mock_query.call_count)  # only the existence read
        _, kwargs = self.auth.make_request.call_args
        self.assertEqual({"email_layout": "lay9"}, kwargs["json"])

    # --- mail scripts (sys_script_email) ---

    @patch(f"{SVC}.sn_query_page")
    def test_list_mail_scripts_omits_bodies(self, mock_query):
        mock_query.return_value = (
            [
                {
                    "sys_id": "m1",
                    "name": "my_card",
                    "new_lines_to_html": "false",
                    "sys_scope": {"display_value": "Global"},
                    "sys_updated_on": "2026-01-01 00:00:00",
                }
            ],
            1,
        )
        result = self._run(action="list_mail_scripts", query="card")
        self.assertTrue(result["success"])
        row = result["records"][0]
        self.assertEqual("my_card", row["name"])
        self.assertFalse(row["new_lines_to_html"])
        self.assertNotIn("script", row)
        _, kwargs = mock_query.call_args
        self.assertEqual("sys_script_email", kwargs["table"])
        self.assertEqual("nameLIKEcard", kwargs["query"])
        self.assertNotIn("script", kwargs["fields"].split(","))

    @patch("servicenow_mcp.tools.sn_api.sn_count")
    def test_list_layouts_count_only(self, mock_count):
        mock_count.return_value = 4
        result = self._run(action="list_layouts", count_only=True)
        self.assertTrue(result["success"])
        self.assertEqual(4, result["count"])
        mock_count.assert_called_once_with(self.config, self.auth, "sys_email_layout", "")

    @patch(f"{SVC}.sn_query_page")
    def test_get_mail_script_returns_body(self, mock_query):
        mock_query.return_value = (
            [{"sys_id": "m1", "name": "my_card", "script": "template.print('x');"}],
            1,
        )
        result = self._run(action="get_mail_script", sys_id="m1")
        self.assertTrue(result["success"])
        self.assertEqual("template.print('x');", result["record"]["script"])

    @patch(f"{SVC}.sn_query_page")
    def test_get_layout_not_found(self, mock_query):
        mock_query.return_value = ([], 0)
        result = self._run(action="get_layout", sys_id="ghost")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])

    def test_create_mail_script_happy(self):
        self.auth.make_request.return_value = _mock_response({"sys_id": "m1", "name": "my_card"})
        result = self._run(
            action="create_mail_script",
            name="my_card",
            script="template.print('x');",
            new_lines_to_html=True,
        )
        self.assertTrue(result["success"])
        args, kwargs = self.auth.make_request.call_args
        self.assertEqual("POST", args[0])
        self.assertTrue(args[1].endswith("/api/now/table/sys_script_email"))
        self.assertEqual(
            {"name": "my_card", "script": "template.print('x');", "new_lines_to_html": "true"},
            kwargs["json"],
        )

    def test_create_layout_dry_run_previews_without_posting(self):
        result = self._run(
            action="create_layout",
            name="my_layout",
            layout="<div>${notification:body}</div>",
            dry_run=True,
        )
        self.auth.make_request.assert_not_called()
        self.assertTrue(result["dry_run"])
        self.assertEqual("sys_email_layout", result["target"]["table"])
        self.assertEqual("my_layout", result["proposed_record"]["name"])

    def test_create_layout_http_error(self):
        resp = MagicMock()
        resp.raise_for_status.side_effect = RuntimeError("403 Forbidden")
        self.auth.make_request.return_value = resp
        result = self._run(action="create_layout", name="my_layout", layout="<p/>")
        self.assertFalse(result["success"])
        self.assertIn("403", result["message"])

    @patch(f"{SVC}.sn_query_page")
    def test_update_layout_patches_only_given_fields(self, mock_query):
        mock_query.return_value = ([{"sys_id": "l1", "name": "my_layout"}], 1)
        self.auth.make_request.return_value = _mock_response({"sys_id": "l1", "name": "my_layout"})
        result = self._run(action="update_layout", sys_id="l1", advanced=False)
        self.assertTrue(result["success"])
        args, kwargs = self.auth.make_request.call_args
        self.assertEqual("PATCH", args[0])
        self.assertTrue(args[1].endswith("/sys_email_layout/l1"))
        self.assertEqual({"advanced": "false"}, kwargs["json"])

    @patch(f"{SVC}.sn_query_page")
    def test_update_mail_script_not_found(self, mock_query):
        mock_query.return_value = ([], 0)
        result = self._run(action="update_mail_script", sys_id="ghost", script="x")
        self.assertFalse(result["success"])
        self.assertIn("not found", result["message"])
        self.auth.make_request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
