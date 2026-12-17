"""
Server-side source discovery tools inspired by common ServiceNow productivity workflows.
Designed for MCP use: read-only, token-efficient, and strongly scoped.
"""

import json
import logging
import os
import re
import shutil
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from servicenow_mcp.auth._login_call_scope import carry_call_scope
from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.sn_api import (
    _RETRY_MAX_ATTEMPTS,
    SYS_ID_IN_CHUNK,
    _retry_delay,
    apply_scope_namespace,
    sn_count,
    sn_count_by_group,
    sn_query_all,
    sn_query_all_with_retry,
    sn_query_page,
)
from servicenow_mcp.tools.source_resume import (
    clear_progress,
    load_progress,
    params_fingerprint,
    save_stage,
)
from servicenow_mcp.utils.atomic_io import atomic_write_text
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.download_map import (
    folder_key,
    map_sys_ids,
    merge_map_file,
    read_download_map,
    stale_sys_ids,
)
from servicenow_mcp.utils.progress import emit_progress
from servicenow_mcp.utils.registry import register_tool
from servicenow_mcp.utils.source_layout import (
    FIELD_FILENAME,
    dep_scope_roots,
    field_extension,
    normalize_source_eol,
)
from servicenow_mcp.utils.sync_anchor import (
    BLANK_REMOTE_KEPT,
    CONFLICT_MIRRORED,
    HELD_OUTCOMES,
    IN_SYNC_OUTCOMES,
    LEGACY_KEPT,
    LOCAL_EDITS_KEEP,
    REFRESHED,
    SyncMeta,
)
from servicenow_mcp.utils.sync_anchor import field_sha as _field_sha
from servicenow_mcp.utils.sync_anchor import (
    is_mirror_artifact,
    local_edits_decision,
    metadata_file_sha,
    reconcile_field,
    rerun_call,
    sweep_legacy_baseline,
)
from servicenow_mcp.utils.workspace_roots import record_download_root

logger = logging.getLogger(__name__)


def _record_field_shas(record_dir: Path, source_fields: List[str]) -> Dict[str, str]:
    """Per-field normalized content sha of the FILES just written — the offline edit
    anchor read by sync_tools so a freshly downloaded component can attribute
    yours/theirs without a frozen snapshot (see utils/sync_anchor.py). Hashing the
    on-disk body (not the summary record, whose source may be fetched separately)
    guarantees the anchor matches exactly what the next diff compares."""
    shas: Dict[str, str] = {}
    for sf in source_fields:
        fpath = record_dir / f"{sf}{_FIELD_EXTENSIONS.get(sf, '.txt')}"
        if fpath.exists():
            try:
                shas[sf] = _field_sha(fpath.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
    return shas


MAX_SEARCH_LIMIT = 10
PER_TYPE_LIMIT = 5
MAX_FIELD_LENGTH = 12000
DEFAULT_FIELD_LENGTH = 12000
SNIPPET_RADIUS = 120
MAX_DEP_SCAN_LIMIT = 5000
DEFAULT_DEP_SCAN_LIMIT = 500
DEFAULT_DEP_PAGE_SIZE = 100
MAX_DOWNLOAD_PER_TYPE = 50000
DEFAULT_DOWNLOAD_PER_TYPE = 10000
DEFAULT_DOWNLOAD_PAGE_SIZE = 20
MAX_TABLES_PER_RECORD = 50
DEFAULT_MAX_LINKED_SI = 20
MAX_LINKED_SI = 100

TABLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,79}$")
STRING_TABLE_LITERAL_RE = re.compile(r"[\"']([a-z][a-z0-9_]{1,79})[\"']")
JS_TABLE_ASSIGNMENT_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*[\"']([a-z][a-z0-9_]{1,79})[\"']"
)
GLIDE_CONSTRUCTOR_RE = re.compile(
    r"\bnew\s+(?:global\.)?(GlideRecord|GlideRecordSecure|GlideAggregate)\s*\(\s*([^\)]+?)\s*\)",
    re.IGNORECASE,
)
GLIDE_DB_FUNCTION_RE = re.compile(
    r"\b(?:addToUpdateSet|newRecord|getRecordClassName|getTableName)\s*\(\s*[\"']([a-z][a-z0-9_]{1,79})[\"']\s*\)"
)
GR_SET_TABLE_RE = re.compile(
    r"\b[A-Za-z_$][\w$]*\s*\.\s*setTableName\s*\(\s*[\"']([a-z][a-z0-9_]{1,79})[\"']\s*\)"
)
SCRIPT_INCLUDE_INSTANCE_RE = re.compile(
    r"\bnew\s+(?:global\.)?((?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*)\s*\("
)
IGNORED_CLASS_NAMES = {
    "GlideRecord",
    "GlideRecordSecure",
    "GlideAggregate",
    "GlideDateTime",
    "GlideDuration",
    "GlideElement",
    "GlideAjax",
    "Object",
    "Array",
    "Date",
    "RegExp",
}

SOURCE_TYPE_ALL = "all"
# Canonical list of supported source types. Also exposed to the LLM as the
# Literal on SearchServerCodeParams/GetMetadataSourceParams below, so adding a
# type here automatically updates the JSON-schema enum.
DEFAULT_SOURCE_TYPE_ORDER = [
    "script_include",
    "widget",
    "angular_provider",
    "business_rule",
    "client_script",
    "catalog_client_script",
    "ui_action",
    "std_ticket_action",
    "ui_script",
    "ui_page",
    "ui_macro",
    "ui_policy",
    "scripted_rest",
    "fix_script",
    "scheduled_job",
    "script_action",
    "email_notification",
    "acl",
    "transform_script",
    "processor",
    "sp_header_footer",
    "sp_css",
    "ng_template",
    "sp_theme",
    "sp_portal",
    "ux_theme",
    "ux_style",
    "update_xml",
]
SourceType = Literal[
    "all",
    "script_include",
    "widget",
    "angular_provider",
    "business_rule",
    "client_script",
    "catalog_client_script",
    "ui_action",
    "std_ticket_action",
    "ui_script",
    "ui_page",
    "ui_macro",
    "ui_policy",
    "scripted_rest",
    "fix_script",
    "scheduled_job",
    "script_action",
    "email_notification",
    "acl",
    "transform_script",
    "processor",
    "sp_header_footer",
    "sp_css",
    "ng_template",
    "sp_theme",
    "sp_portal",
    "ux_theme",
    "ux_style",
    "update_xml",
]
SpecificSourceType = Literal[
    "script_include",
    "widget",
    "angular_provider",
    "business_rule",
    "client_script",
    "catalog_client_script",
    "ui_action",
    "std_ticket_action",
    "ui_script",
    "ui_page",
    "ui_macro",
    "ui_policy",
    "scripted_rest",
    "fix_script",
    "scheduled_job",
    "script_action",
    "email_notification",
    "acl",
    "transform_script",
    "processor",
    "sp_header_footer",
    "sp_css",
    "ng_template",
    "sp_theme",
    "sp_portal",
    "ux_theme",
    "ux_style",
    "update_xml",
]
SOURCE_CONFIG: Dict[str, Dict[str, Any]] = {
    "script_include": {
        "table": "sys_script_include",
        "identifier_field": "api_name",
        "summary_fields": [
            "sys_id",
            "name",
            "api_name",
            "description",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "api_name", "description", "script"],
        "lookup_fields": ["sys_id", "name", "api_name"],
    },
    "business_rule": {
        "table": "sys_script",
        "identifier_field": "name",
        # A BR name is unique only WITHIN its table, not across the scope: one app
        # routinely carries the same rule name (e.g. 'Set defaults') on several
        # tables. Qualify the folder by `collection` so each lands on its own.
        "folder_qualifier_field": "collection",
        # download_server_sources(tables=[...]) filters this type on this column.
        # Types without one are skipped (and named) under a tables filter.
        "target_table_field": "collection",
        # `when` + `active` say WHEN the rule may run; they do not say WHETHER it
        # does. A rule that never fires because of a Filter Condition, a role, or
        # an unticked action checkbox reads from `script` alone as one that always
        # fires — the script is the only thing the tree used to carry, so a reader
        # with no access to the record could not even tell a gate was there.
        "summary_fields": [
            "sys_id",
            "name",
            "collection",
            "when",
            "order",
            "active",
            "advanced",
            # The DML actions it is registered for. Unticked, the script is dead
            # code for that operation no matter what it says.
            "action_insert",
            "action_update",
            "action_delete",
            "action_query",
            # Gate by role, evaluated alongside filter_condition.
            "role_conditions",
            # 'Set field values': the rule mutates the record with NO script at
            # all. An empty script.js is not an empty rule.
            "template",
            "abort_action",
            "add_message",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # filter_condition is a source field, not metadata: it decides whether the
        # script runs, so it has to be diffable and pushable like the script is.
        "source_fields": ["script", "condition", "filter_condition"],
        "search_fields": ["name", "collection", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "client_script": {
        "table": "sys_script_client",
        "identifier_field": "name",
        # Like business_rule: a client script name is unique only within the table
        # it runs on. Its qualifier field is literally named 'table' — see the
        # 'source_table' note in the metadata writer for why that does NOT
        # confuse the pusher.
        "folder_qualifier_field": "table",
        "target_table_field": "table",
        # catalog_script_client EXTENDS sys_script_client, so a query on the parent
        # returns every catalog client script too — and catalog_client_script
        # downloads them again into its own folder: one record, two local copies,
        # two anchors (measured live: 434 of them). Child classes that another type
        # owns are excluded here; ones nobody else downloads stay in.
        "exclude_classes": ["catalog_script_client"],
        "summary_fields": [
            "sys_id",
            "name",
            "table",
            "type",
            "ui_type",
            "order",
            # onChange scripts run for ONE field; without it the script's
            # `newValue` has no subject.
            "field",
            "global",
            "applies_extended",
            "isolate_script",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # 'Condition / onClick' — a UI-policy-style gate on onChange scripts and
        # the handler name on onClick ones. Same reason as the BR filter.
        "source_fields": ["script", "condition"],
        "search_fields": ["name", "table", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ui_action": {
        "table": "sys_ui_action",
        "identifier_field": "name",
        # Same as client_script: 'Save' exists on many tables. Unlike the others,
        # `table` does not fully disambiguate — one table can carry two actions of
        # the same name — so the sys_id suffix still catches the residue.
        "folder_qualifier_field": "table",
        "target_table_field": "table",
        "summary_fields": [
            "sys_id",
            "name",
            "table",
            "action_name",
            "order",
            "active",
            "client",
            # Names the client function that runs INSTEAD of / before the server
            # script. Read `script` alone and you attribute behavior to the wrong
            # body — or to no body, when onclick is all there is.
            "onclick",
            "form_button",
            "list_button",
            "show_insert",
            "show_update",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # `condition` decides whether the button exists for this user/record at
        # all; client_script_v2 is the separate Workspace body (see
        # source_layout.FIELD_FILENAME) — neither used to reach disk.
        "source_fields": ["script", "condition", "client_script_v2"],
        "search_fields": ["name", "table", "action_name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    # Standard Ticket page buttons (Resolve / Close / Reopen on the portal ticket
    # page). Not a sys_ui_action: their bodies live here, and without this entry
    # the only way to read or change one was driving the browser.
    "std_ticket_action": {
        "table": "std_ticket_config_action",
        "identifier_field": "name",
        # `name` is unique only within a ticket configuration ('Resolve' exists
        # once per configured table), so nest by that configuration's table.
        # Downloads read display_value=False, so `name` (translated_text) is the
        # stored value, not the session language's label: one folder per button
        # whatever language the session runs in.
        "folder_qualifier_field": "ticket_configuration.table",
        "target_table_field": "ticket_configuration.table",
        "summary_fields": [
            "sys_id",
            "name",
            "ticket_configuration",
            "ticket_configuration.table",
            "order",
            "active",
            "advanced",
            "user_input",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # applicability_condition is an encoded query; with `advanced` on, the
        # applicability_script decides instead. Both gate whether the button shows.
        "source_fields": ["action_script", "applicability_script", "applicability_condition"],
        "search_fields": ["name", "action_script", "applicability_script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ui_script": {
        "table": "sys_ui_script",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "global",
            "ui_type",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ui_page": {
        "table": "sys_ui_page",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "description",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["html", "client_script", "processing_script"],
        "search_fields": ["name", "description", "html", "client_script", "processing_script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "scripted_rest": {
        "table": "sys_ws_operation",
        "identifier_field": "name",
        # Operation names are unique only WITHIN a parent web service, not across
        # the scope. Two web services can each own an operation named 'end', so a
        # bare-name folder silently collides (one body/sys_id overwrites the
        # other). Qualify the folder by the parent web service's readable name so
        # each operation lands in its own folder with its own sys_id.
        "folder_qualifier_field": "web_service_definition.name",
        "summary_fields": [
            "sys_id",
            "name",
            "http_method",
            "active",
            "web_service_definition",
            # Readable parent name (sys_id under display_value=False is useless as
            # a folder qualifier and for cross-instance target resolution).
            "web_service_definition.name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["operation_script"],
        "search_fields": ["name", "operation_script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "fix_script": {
        "table": "sys_script_fix",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "description",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "description", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "update_xml": {
        "table": "sys_update_xml",
        "identifier_field": "target_name",
        "summary_fields": [
            "sys_id",
            "name",
            "target_name",
            "type",
            "update_set",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["payload"],
        "search_fields": ["name", "target_name", "payload"],
        "lookup_fields": ["sys_id", "name", "target_name"],
    },
    "widget": {
        "table": "sp_widget",
        "identifier_field": "id",
        # sp_header_footer extends sp_widget and has its own type (see
        # client_script for why a child owned elsewhere is excluded).
        "exclude_classes": ["sp_header_footer"],
        "summary_fields": [
            "sys_id",
            "name",
            "id",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["template", "script", "client_script", "css"],
        "search_fields": ["name", "id", "template", "script", "client_script", "css"],
        "lookup_fields": ["sys_id", "id", "name"],
    },
    "angular_provider": {
        "table": "sp_angular_provider",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "type",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # sp_angular_provider carries `script` only — no `client_script`
        # column (verified live). Naming it dropped the whole OR group and the
        # search returned every provider on the instance.
        "source_fields": ["script"],
        "search_fields": ["name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "catalog_client_script": {
        "table": "catalog_script_client",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "cat_item",
            "type",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "cat_item", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ui_macro": {
        "table": "sys_ui_macro",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "description",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["xml"],
        "search_fields": ["name", "description", "xml"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ui_policy": {
        "table": "sys_ui_policy",
        # No `name` column — a UI policy is known by its short description, which
        # is unique only within its table (and not always then: the sys_id suffix
        # catches the residue). Child classes (catalog_ui_policy, wf_ui_policy)
        # have no type of their own, so they stay in; theirs is a blank `table`.
        "identifier_field": "short_description",
        "folder_qualifier_field": "table",
        "target_table_field": "table",
        "summary_fields": [
            "sys_id",
            "short_description",
            "table",
            "sys_class_name",
            "order",
            "active",
            "on_load",
            "reverse_if_false",
            "inherit",
            "global",
            "view",
            "ui_type",
            # Off means script_true/script_false never run, whatever they say.
            "run_scripts",
            "isolate_script",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # `conditions` decides when the policy applies; it is an encoded query,
        # diffable and pushable like a BR filter_condition.
        "source_fields": ["conditions", "script_true", "script_false"],
        # Most policies carry no script at all: what they DO is the field actions
        # (visible / mandatory / read-only) in sys_ui_policy_action. Without the
        # field names an action-only policy reads as an empty one.
        "related_fields": {
            "action_fields": {
                "table": "sys_ui_policy_action",
                "parent_field": "ui_policy",
                "value_field": "field",
            }
        },
        "search_fields": ["short_description", "table", "script_true", "script_false"],
        "lookup_fields": ["sys_id", "short_description"],
    },
    "scheduled_job": {
        "table": "sysauto_script",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "active",
            "run_type",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "script_action": {
        "table": "sysevent_script_action",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "event_name",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "event_name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "email_notification": {
        "table": "sysevent_email_action",
        "identifier_field": "name",
        # Same as business_rule: notification names repeat across target tables.
        "folder_qualifier_field": "collection",
        "target_table_field": "collection",
        "summary_fields": [
            "sys_id",
            "name",
            "collection",
            "event_name",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["subject", "message_html", "message_text"],
        "search_fields": [
            "name",
            "collection",
            "event_name",
            "subject",
            "message_html",
            "message_text",
        ],
        "lookup_fields": ["sys_id", "name"],
    },
    "acl": {
        "table": "sys_security_acl",
        "identifier_field": "name",
        # An ACL names its table in `name`: 'incident' (row) or 'incident.field'.
        "target_table_field": "name",
        "target_table_match": "acl_name",
        "summary_fields": [
            "sys_id",
            "name",
            "type",
            "operation",
            "active",
            # An ACL that admin overrides is not the wall it reads as.
            "admin_overrides",
            "advanced",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        # Most ACLs have no script at all and decide purely on `condition` +
        # roles. Downloading only `script` made exactly those look like empty
        # records.
        "source_fields": ["script", "condition"],
        # Required roles are NOT a column on sys_security_acl — they are rows in
        # an m2m table, which is the only reason they used to be skipped. An ACL
        # that requires a role and one that requires nothing are the same two
        # files on disk without this, so the shape of the fetch is not a good
        # enough reason to drop the answer. Folded into metadata as `roles`
        # (+ `roles_known`) by _resolve_related_values.
        "related_fields": {
            "roles": {
                "table": "sys_security_acl_role",
                "parent_field": "sys_security_acl",
                "value_field": "sys_user_role.name",
            }
        },
        "search_fields": ["name", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "transform_script": {
        "table": "sys_transform_script",
        "identifier_field": "name",
        # sys_transform_script.name is usually blank — a transform script is
        # identified by its map + when + order, not a name. Without this the
        # folder fell back to the bare sys_id. map.name is a dot-walked read so
        # the readable map name comes back even under display_value=False.
        "folder_fields": ["map.name", "when", "order"],
        # There is no `name` COLUMN either — verified against sys_dictionary on a
        # live instance. Naming it in a query does not fail: ServiceNow drops the
        # condition, so `nameLIKEx^ORscriptLIKEx` returned the whole table and
        # search_server_code answered every query with the same 5 rows.
        "summary_fields": [
            "sys_id",
            "map",
            "map.name",
            "when",
            "order",
            "active",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["script"],
        "lookup_fields": ["sys_id"],
    },
    "processor": {
        "table": "sys_processor",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "path",
            "type",
            "active",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["script"],
        "search_fields": ["name", "path", "script"],
        "lookup_fields": ["sys_id", "name"],
    },
    "sp_header_footer": {
        "table": "sp_header_footer",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["template", "script", "client_script", "link", "css"],
        "search_fields": ["name", "template", "script", "client_script", "css"],
        "lookup_fields": ["sys_id", "name"],
    },
    "sp_css": {
        "table": "sp_css",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["css"],
        "search_fields": ["name", "css"],
        "lookup_fields": ["sys_id", "name"],
    },
    # Design: portal theme SCSS variables, a portal's own variable overrides,
    # and Next Experience theme/style JSON. Field names measured on a live instance.
    "sp_theme": {
        "table": "sp_theme",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["css_variables"],
        "search_fields": ["name", "css_variables"],
        "lookup_fields": ["sys_id", "name"],
    },
    "sp_portal": {
        "table": "sp_portal",
        "identifier_field": "url_suffix",
        "summary_fields": [
            "sys_id",
            "url_suffix",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["css_variables"],
        "search_fields": ["url_suffix", "css_variables"],
        "lookup_fields": ["sys_id", "url_suffix"],
    },
    "ux_theme": {
        "table": "sys_ux_theme",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["theme"],
        "search_fields": ["name", "theme"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ux_style": {
        "table": "sys_ux_style",
        "identifier_field": "name",
        "summary_fields": [
            "sys_id",
            "name",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["style"],
        "search_fields": ["name", "style"],
        "lookup_fields": ["sys_id", "name"],
    },
    "ng_template": {
        "table": "sp_ng_template",
        "identifier_field": "id",
        "summary_fields": [
            "sys_id",
            "id",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": ["template"],
        "search_fields": ["id", "template"],
        "lookup_fields": ["sys_id", "id"],
    },
    "sp_page": {
        "table": "sp_page",
        "identifier_field": "id",
        "summary_fields": [
            "sys_id",
            "id",
            "title",
            "short_description",
            "category",
            "internal",
            "public",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": [],
        "search_fields": ["id", "title", "short_description"],
        "lookup_fields": ["sys_id", "id"],
    },
    "sp_instance": {
        "table": "sp_instance",
        "identifier_field": "sys_id",
        "summary_fields": [
            "sys_id",
            "sp_widget",
            "sp_column",
            "widget_parameters",
            "order",
            "title",
            "sys_scope",
            "sys_scope.scope",
            "sys_updated_on",
            "sys_updated_by",
        ],
        "source_fields": [],
        "search_fields": ["title", "widget_parameters"],
        "lookup_fields": ["sys_id"],
    },
}


# ---------------------------------------------------------------------------
# Configuration records — catalog and form/list/choice/rule tables.
#
# A record here has no script body to write: what it IS is its field values.
# So the whole record is fetched (no sysparm_fields), every STORED value lands in
# _metadata.json — never a display value, which follows the session language and
# would read as a change between two instances set to different languages — and
# the record is anchored by one sha over that file (`metadata_sha` in
# _sync_meta), not by field_shas, which name pushable body files.
#
# Scope: most of these tables carry sys_scope. Four do not (measured live:
# sys_choice, sys_ui_element, sys_ui_list_element, sys_ui_related_list_entry),
# and a condition on a column a table lacks is DROPPED by the server — the read
# returns the whole table. Rows of three of them take the scope of the parent
# they hang off (`scope_path`, a dot-walk proven live to filter); sys_choice has
# no parent record and is downloaded only under a tables= filter.
# ---------------------------------------------------------------------------

# Stamps that move on every save and on no change anyone made. Kept in
# _sync_meta (the anchor needs them), never in _metadata.json, so two instances
# holding the same configuration compare equal.
CONFIG_VOLATILE_FIELDS = frozenset(
    {"sys_updated_on", "sys_updated_by", "sys_created_on", "sys_created_by", "sys_mod_count"}
)


def _config_type(
    table: str,
    identifier_fields: List[str],
    *,
    collection_field: Optional[str] = None,
    collection_value: Optional[str] = None,
    cat_item_field: Optional[str] = None,
    scope_path: Optional[str] = "sys_scope.scope",
    target_table_field: Optional[str] = None,
    exclude_classes: Optional[List[str]] = None,
    source_fields: Optional[List[str]] = None,
    extra_fields: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """One configuration-record type for SOURCE_CONFIG.

    identifier_fields — joined with '.', the readable folder key (name + element
        + value + language for a choice); a key two records share gets the usual
        sys_id suffix.
    collection_field / collection_value — the table the record configures,
        written to _metadata.json as `collection` so records group by process.
    cat_item_field — the catalog item it belongs to, written as `cat_item`.
    scope_path — the field the scope filter is put on; None = no scope column
        anywhere, so the type needs tables=.
    extra_fields — dot-walked values a whole-record read cannot return; read
        once more with the same query, sys_id + these fields only.
    """
    summary = ["sys_id", *(f for f in identifier_fields if "." not in f)]
    for field in (collection_field, cat_item_field, target_table_field):
        if field and "." not in field and field not in summary:
            summary.append(field)
    summary += ["sys_updated_on", "sys_updated_by"]
    cfg: Dict[str, Any] = {
        "table": table,
        "config_record": True,
        "identifier_field": identifier_fields[0],
        "identifier_fields": list(identifier_fields),
        "summary_fields": summary,
        "source_fields": list(source_fields or []),
        # Not searched: search_server_code reads code, and a config row has none.
        "search_fields": [],
        "lookup_fields": ["sys_id"],
        "scope_path": scope_path,
        "extra_fields": list(extra_fields or []),
    }
    if collection_field:
        cfg["collection_field"] = collection_field
    if collection_value:
        cfg["collection_value"] = collection_value
    if cat_item_field:
        cfg["cat_item_field"] = cat_item_field
    if target_table_field:
        cfg["target_table_field"] = target_table_field
    if exclude_classes:
        cfg["exclude_classes"] = list(exclude_classes)
    return cfg


_CATALOG_CONFIG_TYPES: Dict[str, Dict[str, Any]] = {
    # Record producers are a child class with bodies of their own; the producer
    # type owns them so one record never lands in two folders.
    "catalog_item": _config_type(
        "sc_cat_item",
        ["name"],
        collection_field="sys_class_name",
        cat_item_field="sys_id",
        exclude_classes=["sc_cat_item_producer"],
    ),
    "record_producer": _config_type(
        "sc_cat_item_producer",
        ["name"],
        collection_field="table_name",
        cat_item_field="sys_id",
        target_table_field="table_name",
        source_fields=["script", "post_insert_script", "save_script"],
    ),
    # A variable name repeats across items (requested_for on every one), so the
    # folder leads with the item — or the variable set — it belongs to.
    "catalog_variable": _config_type(
        "item_option_new",
        ["cat_item.name", "variable_set.name", "name"],
        collection_value="sc_cat_item",
        cat_item_field="cat_item",
        extra_fields=["cat_item.name", "variable_set.name"],
    ),
    "catalog_variable_choice": _config_type(
        "question_choice",
        ["question.cat_item.name", "question.name", "value"],
        collection_value="sc_cat_item",
        extra_fields=["question.cat_item", "question.cat_item.name", "question.name"],
        cat_item_field="question.cat_item",
    ),
    "variable_set": _config_type("item_option_new_set", ["name"], collection_value="sc_cat_item"),
    "variable_set_item": _config_type(
        "io_set_item", ["sys_id"], collection_value="sc_cat_item", cat_item_field="sc_cat_item"
    ),
    # Also a child of sys_ui_policy, so the ui family carries its scripts as
    # files; here it is the whole record, for comparison, with nothing to push.
    "catalog_ui_policy": _config_type(
        "catalog_ui_policy",
        ["catalog_item.name", "variable_set.name", "short_description"],
        collection_value="sc_cat_item",
        cat_item_field="catalog_item",
        extra_fields=["catalog_item.name", "variable_set.name"],
    ),
    "catalog_ui_policy_action": _config_type(
        "catalog_ui_policy_action",
        ["sys_id"],
        collection_value="sc_cat_item",
        cat_item_field="catalog_item",
    ),
    "catalog_item_category": _config_type(
        "sc_cat_item_category",
        ["sys_id"],
        collection_value="sc_cat_item",
        cat_item_field="sc_cat_item",
    ),
}

_FORM_CONFIG_TYPES: Dict[str, Dict[str, Any]] = {
    "choice": _config_type(
        "sys_choice",
        # dependent_value: one subcategory value lives under several categories.
        ["name", "element", "dependent_value", "value", "language"],
        collection_field="name",
        scope_path=None,
        target_table_field="name",
    ),
    "ui_message": _config_type("sys_ui_message", ["key", "language"]),
    "dictionary": _config_type(
        "sys_dictionary", ["name", "element"], collection_field="name", target_table_field="name"
    ),
    "field_label": _config_type(
        "sys_documentation",
        ["name", "element", "language"],
        collection_field="name",
        target_table_field="name",
    ),
    "system_property": _config_type("sys_properties", ["name"]),
    # Catalog UI policy actions are a child class the catalog family owns.
    "ui_policy_action": _config_type(
        "sys_ui_policy_action",
        ["table", "field"],
        collection_field="table",
        target_table_field="table",
        exclude_classes=["catalog_ui_policy_action"],
    ),
    "approval_rule": _config_type(
        "sysrule_approvals",
        ["name"],
        collection_field="table",
        target_table_field="table",
        source_fields=["script"],
    ),
    "assignment_rule": _config_type(
        "sysrule_assignment",
        ["name"],
        collection_field="table",
        target_table_field="table",
        source_fields=["script"],
    ),
    "sla_definition": _config_type(
        "contract_sla", ["name"], collection_field="collection", target_table_field="collection"
    ),
    "form_section": _config_type(
        "sys_ui_section",
        # The view is a reference: view_name is a legacy column, blank on most
        # rows (measured), so the view's own name is read through it.
        ["name", "view.name", "caption"],
        collection_field="name",
        target_table_field="name",
        extra_fields=["view.name"],
    ),
    "form_element": _config_type(
        "sys_ui_element",
        # Identity is the section it sits in plus the field; position is a value
        # (moving a field is a change, not a different record).
        [
            "sys_ui_section.name",
            "sys_ui_section.view.name",
            "sys_ui_section.caption",
            "element",
        ],
        collection_field="sys_ui_section.name",
        scope_path="sys_ui_section.sys_scope.scope",
        target_table_field="sys_ui_section.name",
        extra_fields=["sys_ui_section.name", "sys_ui_section.view.name", "sys_ui_section.caption"],
    ),
    "list_layout": _config_type(
        "sys_ui_list",
        # A related list's layout hangs off its parent table and relationship.
        ["name", "view.name", "parent", "element"],
        collection_field="name",
        target_table_field="name",
        extra_fields=["view.name"],
    ),
    "list_element": _config_type(
        "sys_ui_list_element",
        ["list_id.name", "list_id.view.name", "list_id.parent", "list_id.element", "element"],
        collection_field="list_id.name",
        scope_path="list_id.sys_scope.scope",
        target_table_field="list_id.name",
        extra_fields=["list_id.name", "list_id.view.name", "list_id.parent", "list_id.element"],
    ),
    "related_list": _config_type(
        "sys_ui_related_list",
        ["name", "view.name"],
        collection_field="name",
        target_table_field="name",
        extra_fields=["view.name"],
    ),
    "related_list_entry": _config_type(
        "sys_ui_related_list_entry",
        ["list_id.name", "list_id.view.name", "related_list"],
        collection_field="list_id.name",
        scope_path="list_id.sys_scope.scope",
        target_table_field="list_id.name",
        extra_fields=["list_id.name", "list_id.view.name"],
    ),
}

SOURCE_CONFIG.update(_CATALOG_CONFIG_TYPES)
SOURCE_CONFIG.update(_FORM_CONFIG_TYPES)
CONFIG_RECORD_TYPES = frozenset(_CATALOG_CONFIG_TYPES) | frozenset(_FORM_CONFIG_TYPES)


def _scope_clause(source_cfg: Dict[str, Any], scope: str) -> Optional[str]:
    """The scope condition for this type, or None when it has no scope column."""
    if source_cfg.get("config_record"):
        path = source_cfg.get("scope_path")
        return f"{path}={scope}" if path else None
    return f"sys_scope.scope={scope}"


def _config_metadata(
    record: Dict[str, Any], source_cfg: Dict[str, Any], base: Dict[str, Any]
) -> Dict[str, Any]:
    """_metadata.json for a configuration record: every stored value, sorted keys.

    Body fields that are written as files are left out (the file is the copy),
    as are the volatile stamps. A password-type property's value is ciphertext
    tied to the instance it came from: kept out, its presence noted instead.
    """
    meta = dict(base)
    skip = set(source_cfg.get("source_fields") or []) | CONFIG_VOLATILE_FIELDS
    for key, value in record.items():
        if key in skip or key in base or "." in key:
            continue
        meta[key] = value if isinstance(value, str) else ("" if value is None else str(value))
    if source_cfg["table"] == "sys_properties" and str(meta.get("type", "")).startswith("password"):
        meta["value"] = "<not stored: password property>"
    coll_field = source_cfg.get("collection_field")
    if coll_field:
        meta["collection"] = str(record.get(coll_field) or "")
    elif source_cfg.get("collection_value"):
        meta["collection"] = source_cfg["collection_value"]
    cat_field = source_cfg.get("cat_item_field")
    if cat_field:
        meta["cat_item"] = str(record.get(cat_field) or "")
    for field in source_cfg.get("extra_fields") or []:
        meta[field] = str(record.get(field) or "")
    return {k: meta[k] for k in sorted(meta)}


def _type_of(name: Any) -> Any:
    """A table name (sp_widget) as its source type (widget); anything else unchanged.

    Callers name the table far more often than the type: 36 searches in the logs
    passed tables=['sp_widget'] and got nothing run."""
    if not isinstance(name, str):
        return name
    key = name.strip().lower()
    if key in SOURCE_CONFIG or key == SOURCE_TYPE_ALL:
        return key
    for source_type, cfg in SOURCE_CONFIG.items():
        if cfg.get("table") == key:
            return source_type
    return name


class SearchServerCodeParams(BaseModel):
    query: str = Field(..., description="Text to search in names, identifiers, and source fields")
    source_type: SourceType = Field(
        default="all",
        description="Source type to search; 'all' covers every supported type.",
    )
    tables: Optional[List[str]] = Field(
        default=None,
        description="Several tables or types to search, e.g. ['sp_widget','sys_script_include']",
    )
    limit: int = Field(
        default=5,
        description=f"Maximum number of total matches to return. Clamped to {MAX_SEARCH_LIMIT}.",
    )
    scope: str | None = Field(default=None, description="Optional scope filter")
    updated_by: str | None = Field(default=None, description="Optional updated_by filter")
    max_snippet_length: int = Field(
        default=300, description="Maximum snippet size returned for each match"
    )

    @field_validator("source_type", mode="before")
    @classmethod
    def _table_as_type(cls, value: Any) -> Any:
        return _type_of(value)

    @field_validator("tables", mode="before")
    @classmethod
    def _tables_as_types(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            # A client that never loaded the schema sends the list as text.
            text = value.strip()
            try:
                value = json.loads(text) if text.startswith("[") else text.split(",")
            except ValueError:
                value = text.strip("[]").replace('"', "").split(",")
        names = [str(v).strip() for v in value if str(v).strip()]
        types = [_type_of(n) for n in names]
        config_only = [
            n
            for n, t in zip(names, types, strict=True)
            if SOURCE_CONFIG.get(t, {}).get("config_record")
            and not SOURCE_CONFIG[t]["search_fields"]
        ]
        if config_only:
            raise ValueError(
                f"{config_only} hold configuration, not code: read rows with "
                "sn_query(table=..., query=...), or bring them local with "
                "download_server_sources(families=['catalog'|'config'], tables=[...])."
            )
        unknown = [n for n, t in zip(names, types, strict=True) if t not in SOURCE_CONFIG]
        if unknown:
            raise ValueError(
                f"tables has no source type for {unknown}; searchable tables: "
                + ", ".join(
                    sorted(c["table"] for c in SOURCE_CONFIG.values() if c["search_fields"])
                )
            )
        return list(dict.fromkeys(types))


class GetMetadataSourceParams(BaseModel):
    source_type: SpecificSourceType = Field(
        default=...,
        description="Specific source type (not 'all').",
    )
    source_id: str = Field(..., description="sys_id, name, or logical identifier")
    max_field_length: int = Field(
        default=DEFAULT_FIELD_LENGTH,
        description=f"Maximum length for each returned source field. Clamped to {MAX_FIELD_LENGTH}.",
    )

    @field_validator("source_type", mode="before")
    @classmethod
    def _table_as_type(cls, value: Any) -> Any:
        return _type_of(value)


class ExtractTableDependenciesParams(BaseModel):
    scope: str | None = Field(
        default=None,
        description="App scope filter (sys_scope), e.g. x_company_bpm",
    )
    widget_id: str | None = Field(
        default=None,
        description="Limit to ONE widget (sys_id/id/name). Omit for a scope-wide scan.",
    )
    max_linked_script_includes: int = Field(
        default=DEFAULT_MAX_LINKED_SI,
        description=f"widget_id mode: max linked SIs to resolve. Clamped to {MAX_LINKED_SI}.",
    )
    include_widgets: bool = Field(
        default=True,
        description="Scan widget server scripts (sp_widget.script) for table dependencies",
    )
    include_business_rules: bool = Field(
        default=True,
        description="Scan business rules (sys_script.script) for table dependencies",
    )
    include_linked_script_includes: bool = Field(
        default=True,
        description="Also resolve + scan Script Includes referenced by scanned scripts.",
    )
    only_active: bool = Field(
        default=True,
        description="When supported by the source table, scan only active records",
    )
    max_records_per_source: int = Field(
        default=DEFAULT_DEP_SCAN_LIMIT,
        description=f"Maximum records scanned per source type. Clamped to {MAX_DEP_SCAN_LIMIT}.",
    )
    page_size: int = Field(
        default=DEFAULT_DEP_PAGE_SIZE,
        description="Fetch page size for each API call. Clamped to 10..200.",
    )
    include_loose_literal_scan: bool = Field(
        default=False,
        description="Also scan table-name-like string literals (higher recall, lower precision).",
    )


class ExtractWidgetTableDependenciesParams(BaseModel):
    widget_id: str = Field(..., description="Widget sys_id, id, or name")
    scope: str | None = Field(
        default=None,
        description="App scope filter (sys_scope), e.g. x_company_bpm",
    )
    include_linked_script_includes: bool = Field(
        default=True,
        description="Resolve script includes referenced by the widget and include their table dependencies",
    )
    only_active: bool = Field(
        default=True,
        description="When supported by table, include only active records",
    )
    include_loose_literal_scan: bool = Field(
        default=False,
        description="Also scan table-name-like string literals (higher recall, lower precision).",
    )
    max_linked_script_includes: int = Field(
        default=DEFAULT_MAX_LINKED_SI,
        description=f"Maximum linked script includes to resolve per widget. Clamped to {MAX_LINKED_SI}.",
    )


def _normalize_source_type(source_type: str) -> str:
    normalized = (source_type or SOURCE_TYPE_ALL).strip().lower()
    if normalized == SOURCE_TYPE_ALL or normalized in SOURCE_CONFIG:
        return normalized
    raise ValueError(f"Unsupported source_type '{source_type}'")


def _clamp_limit(limit: int) -> int:
    return max(1, min(limit, MAX_SEARCH_LIMIT))


def _clamp_field_length(field_length: int) -> int:
    return max(200, min(field_length, MAX_FIELD_LENGTH))


def _escape_query_value(value: str) -> str:
    return str(value).replace("^", "^^").replace("=", r"\=").replace("@", r"\@")


def _build_search_query(config: Dict[str, Any], params: SearchServerCodeParams) -> str:
    safe_query = _escape_query_value(params.query)
    query_parts: List[str] = [f"{field}LIKE{safe_query}" for field in config["search_fields"]]
    if params.scope:
        query_parts.append(f"sys_scope.scope={_escape_query_value(params.scope)}")
    if params.updated_by:
        query_parts.append(f"sys_updated_by={_escape_query_value(params.updated_by)}")
    return "^OR".join(query_parts[: len(config["search_fields"])]) + (
        "^" + "^".join(query_parts[len(config["search_fields"]) :])
        if len(query_parts) > len(config["search_fields"])
        else ""
    )


def _build_lookup_query(config: Dict[str, Any], source_id: str) -> str:
    safe_source_id = _escape_query_value(source_id)
    return "^OR".join(f"{field}={safe_source_id}" for field in config["lookup_fields"])


# Cap the fuzzy candidate probe so a mistyped name can't scan a huge table.
_CANDIDATE_LOOKUP_LIMIT = 10


def _name_variants(source_id: str) -> List[str]:
    """De-duplicated name forms to try on an exact-match miss: the original plus
    underscore↔space swaps (LLMs guess ``My_Rule`` when the record is named
    ``My Rule`` and vice-versa). ServiceNow's LIKE is case-insensitive, so no
    case variants are needed."""
    variants = [source_id, source_id.replace("_", " "), source_id.replace(" ", "_")]
    seen: set = set()
    out: List[str] = []
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _what_this_sys_id_is(config: ServerConfig, auth_manager: AuthManager, sys_id: str) -> Dict:
    """A sys_id the asked table does not hold: which metadata record it IS here.

    Measured: three ids passed as catalog client scripts came back as a bare
    "not found", leaving the caller to guess the table. Best-effort; an
    unreadable lookup says nothing rather than "it does not exist".
    """
    try:
        rows = _make_request(
            config,
            auth_manager,
            table="sys_metadata",
            query=f"sys_id={sys_id}",
            fields=["sys_class_name", "sys_name"],
            limit=1,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("sys_metadata lookup failed for %s: %s", sys_id, exc)
        return {}
    if not rows:
        return {
            "sys_id_found": False,
            "hint": "No metadata record has this sys_id on this instance (another instance's id?).",
        }
    table = str(rows[0].get("sys_class_name") or "")
    hint: Dict[str, Any] = {"sys_id_is": {"table": table, "name": rows[0].get("sys_name")}}
    match = next((t for t, c in SOURCE_CONFIG.items() if c.get("table") == table), None)
    hint["hint"] = (
        f"This sys_id is a {table} record; retry with source_type='{match}'."
        if match
        else f"This sys_id is a {table} record, not a source type this tool reads; use sn_query."
    )
    return hint


def _lookup_candidates(
    config: ServerConfig,
    auth_manager: AuthManager,
    source_cfg: Dict[str, Any],
    source_id: str,
) -> List[Dict[str, Any]]:
    """Best-effort fuzzy candidates for an exact-match miss: CONTAINS (LIKE) on
    the name-ish lookup fields, across underscore/space variants. Returns a small
    ``[{name, sys_id, identifier}]`` list for the error message; never raises."""
    name_fields = [f for f in source_cfg["lookup_fields"] if f != "sys_id"]
    if not name_fields:
        return []
    clauses: List[str] = []
    for variant in _name_variants(source_id):
        safe = _escape_query_value(variant)
        clauses.extend(f"{field}LIKE{safe}" for field in name_fields)
    query = "^OR".join(clauses)
    identifier_field = source_cfg["identifier_field"]
    fields = _dedupe_preserve(["sys_id", "name", identifier_field])
    try:
        rows = _make_request(
            config,
            auth_manager,
            table=source_cfg["table"],
            query=query,
            fields=fields,
            limit=_CANDIDATE_LOOKUP_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 — suggestions are best-effort
        logger.debug("candidate lookup failed for %s: %s", source_cfg["table"], exc)
        return []
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        candidates.append(
            {
                "name": row.get("name"),
                "sys_id": row.get("sys_id"),
                "identifier": row.get(identifier_field) or row.get("name"),
            }
        )
    return candidates


def _dedupe_preserve(items: List[str]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for i in items:
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _escape_query_fragment(value: str) -> str:
    return str(value).replace("^", "^^").replace("=", r"\=").replace("@", r"\@")


def _clamp_dep_scan_limit(value: int) -> int:
    return max(1, min(value, MAX_DEP_SCAN_LIMIT))


def _clamp_page_size(value: int) -> int:
    return max(10, min(value, 200))


def _clamp_linked_si_limit(value: int) -> int:
    return max(1, min(value, MAX_LINKED_SI))


def _build_dependency_query(
    *, scope: str | None, only_active: bool, source_table: str
) -> str | None:
    parts: List[str] = []
    if scope:
        parts.append(f"sys_scope.scope={_escape_query_fragment(scope)}")

    supports_active = source_table in {"sp_widget", "sys_script", "sys_script_include"}
    if only_active and supports_active:
        parts.append("active=true")

    return "^".join(parts) if parts else None


def _fetch_records_paginated(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    table: str,
    fields: List[str],
    query: str | None,
    page_size: int,
    max_records: int,
) -> List[Dict[str, Any]]:
    return sn_query_all(
        config,
        auth_manager,
        table=table,
        query=query or "",
        fields=",".join(fields),
        page_size=min(page_size, 100),
        max_records=max_records,
        display_value=False,
    )


def _normalize_table_candidate(candidate: str) -> str | None:
    token = candidate.strip().strip("\"'").lower()
    if not token:
        return None
    if TABLE_NAME_RE.match(token):
        return token
    return None


def _parse_string_arg(arg: str) -> str | None:
    value = arg.strip()
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return _normalize_table_candidate(value[1:-1])
    return None


def _extract_table_names_from_script(
    script: str, *, include_loose_literal_scan: bool = False
) -> Set[str]:
    if not script:
        return set()

    tables: Set[str] = set()
    var_to_table: Dict[str, str] = {}

    for var_name, table_name in JS_TABLE_ASSIGNMENT_RE.findall(script):
        normalized = _normalize_table_candidate(table_name)
        if normalized:
            var_to_table[var_name] = normalized

    for _ctor_name, raw_arg in GLIDE_CONSTRUCTOR_RE.findall(script):
        direct = _parse_string_arg(raw_arg)
        if direct:
            tables.add(direct)
            continue

        var_name = raw_arg.strip()
        if var_name in var_to_table:
            tables.add(var_to_table[var_name])

    for table_name in GLIDE_DB_FUNCTION_RE.findall(script):
        normalized = _normalize_table_candidate(table_name)
        if normalized:
            tables.add(normalized)

    for table_name in GR_SET_TABLE_RE.findall(script):
        normalized = _normalize_table_candidate(table_name)
        if normalized:
            tables.add(normalized)

    if include_loose_literal_scan and len(tables) < MAX_TABLES_PER_RECORD:
        for candidate in STRING_TABLE_LITERAL_RE.findall(script):
            normalized = _normalize_table_candidate(candidate)
            if normalized:
                tables.add(normalized)
            if len(tables) >= MAX_TABLES_PER_RECORD:
                break

    return tables


def _extract_script_include_refs(script: str, known_script_include_names: Set[str]) -> Set[str]:
    if not script:
        return set()

    # Build a lookup dict that maps both full names and short (dotted-last) names
    # to the canonical known name — reduces two set lookups to one dict lookup.
    lookup: Dict[str, str] = {}
    for name in known_script_include_names:
        lookup[name] = name
        short = name.split(".")[-1]
        if short != name:
            lookup.setdefault(short, name)

    refs: Set[str] = set()
    for candidate in SCRIPT_INCLUDE_INSTANCE_RE.findall(script):
        found = lookup.get(candidate)
        if found:
            refs.add(found)
        else:
            short = candidate.split(".")[-1]
            found = lookup.get(short)
            if found:
                refs.add(found)
    return refs


def _extract_script_include_candidates(script: str) -> Set[str]:
    if not script:
        return set()

    candidates: Set[str] = set()
    for raw in SCRIPT_INCLUDE_INSTANCE_RE.findall(script):
        short_name = raw.split(".")[-1]
        if short_name and short_name not in IGNORED_CLASS_NAMES:
            candidates.add(short_name)
    return candidates


def _find_script_include_by_candidate(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    candidate: str,
    scope: str | None,
    only_active: bool,
) -> Dict[str, Any] | None:
    safe_candidate = _escape_query_fragment(candidate)
    query_parts = [
        f"name={safe_candidate}^ORapi_name={safe_candidate}^ORapi_nameENDSWITH.{safe_candidate}"
    ]
    if scope:
        query_parts.append(f"sys_scope.scope={_escape_query_fragment(scope)}")
    if only_active:
        query_parts.append("active=true")
    query = "^".join(query_parts)

    rows = _make_request(
        config,
        auth_manager,
        table="sys_script_include",
        query=query,
        fields=["sys_id", "name", "api_name", "script"],
        limit=1,
    )
    return rows[0] if rows else None


def _batch_resolve_script_includes(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    candidates: List[str],
    scope: str | None,
    only_active: bool,
) -> Dict[str, Dict[str, Any]]:
    """Resolve multiple SI candidates in batched queries instead of N+1."""
    if not candidates:
        return {}

    result_map: Dict[str, Dict[str, Any]] = {}
    safe_candidates = [(c, _escape_query_fragment(c)) for c in candidates]

    # Chunk size 20 — each candidate appears three times in the query
    # (nameIN, api_nameIN, api_nameENDSWITH.X), so 20 candidates produce
    # ~60 query slots. With ~30-char Script Include names, 50-chunk URLs
    # were hitting ServiceNow's "sysparm_query too long" 400 in the
    # field. Smaller chunks trade a few extra round-trips for reliability.
    for chunk in _chunked([s for _, s in safe_candidates], 20):
        name_in = ",".join(chunk)
        query_parts = [f"nameIN{name_in}^ORapi_nameIN{name_in}"]
        for sc in chunk:
            query_parts[0] += f"^ORapi_nameENDSWITH.{sc}"
        if scope:
            query_parts.append(f"sys_scope.scope={_escape_query_fragment(scope)}")
        if only_active:
            query_parts.append("active=true")
        query = "^".join(query_parts)

        rows = _make_request(
            config,
            auth_manager,
            table="sys_script_include",
            query=query,
            fields=["sys_id", "name", "api_name", "script"],
            limit=len(chunk) * 3,
        )

        row_index: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            rname = str(row.get("name") or "")
            rapi = str(row.get("api_name") or "")
            if rname:
                row_index.setdefault(rname, row)
            if rapi:
                row_index.setdefault(rapi, row)
                short = rapi.split(".")[-1]
                if short:
                    row_index.setdefault(short, row)

        for orig, safe in safe_candidates:
            if orig in result_map:
                continue
            match = row_index.get(orig) or row_index.get(safe)
            if match:
                result_map[orig] = match

    return result_map


def _chunked(values: List[str], size: int) -> List[List[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


def _build_label_map(
    config: ServerConfig,
    auth_manager: AuthManager,
    table_names: Set[str],
) -> Dict[str, str]:
    if not table_names:
        return {}

    label_map: Dict[str, str] = {}
    sorted_names = sorted(table_names)
    for chunk in _chunked(sorted_names, 50):
        encoded_names = ",".join(_escape_query_fragment(name) for name in chunk)
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table="sys_db_object",
            query=f"nameIN{encoded_names}",
            fields="name,label",
            limit=100,
            offset=0,
            display_value=False,
            no_count=True,
            fail_silently=False,
        )
        for row in rows:
            name = row.get("name")
            label = row.get("label")
            if isinstance(name, str) and isinstance(label, str):
                label_map[name] = label

    return label_map


def _append_table_references(
    table_to_sources: Dict[str, List[Dict[str, str]]],
    source_type: str,
    source_sys_id: str,
    source_name: str,
    discovered_tables: Set[str],
) -> None:
    for table_name in discovered_tables:
        table_to_sources[table_name].append(
            {
                "source_type": source_type,
                "source_sys_id": source_sys_id,
                "source_name": source_name,
            }
        )


def _truncate_text(value: str, max_length: int) -> str:
    if len(value) <= max_length:
        return value
    return value[:max_length] + f"... (truncated, original length: {len(value)})"


def _make_request(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    table: str,
    query: str,
    fields: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    rows, _ = sn_query_page(
        config,
        auth_manager,
        table=table,
        query=query,
        fields=",".join(fields),
        limit=limit,
        offset=0,
        display_value=True,
        fail_silently=False,
    )
    return rows


def _extract_match_fields(record: Dict[str, Any], fields: List[str], query: str) -> List[str]:
    lowered = query.lower()
    matched_fields: List[str] = []
    for field in fields:
        value = record.get(field)
        if isinstance(value, str) and lowered in value.lower():
            matched_fields.append(field)
    return matched_fields


def _build_snippet(record: Dict[str, Any], fields: List[str], query: str, max_length: int) -> str:
    lowered = query.lower()
    for field in fields:
        value = record.get(field)
        if not isinstance(value, str) or not value:
            continue
        index = value.lower().find(lowered)
        if index == -1:
            continue
        start = max(0, index - SNIPPET_RADIUS)
        end = min(len(value), index + len(query) + SNIPPET_RADIUS)
        return _truncate_text(value[start:end].strip(), max_length)
    return ""


@register_tool(
    "search_server_code",
    params=SearchServerCodeParams,
    description="Fast keyword search across 22 server-side code types (SI/BR/ACL). Portal regex+snippets: search_portal_regex_matches.",
    serialization="raw_dict",
    return_type=dict,
)
def search_server_code(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: SearchServerCodeParams,
) -> Dict[str, Any]:
    try:
        normalized_type = _normalize_source_type(params.source_type)
    except ValueError as exc:
        return {"success": False, "message": str(exc), "results": []}

    limit = _clamp_limit(params.limit)
    if params.tables:
        source_types = list(params.tables)
    else:
        source_types = (
            DEFAULT_SOURCE_TYPE_ORDER if normalized_type == SOURCE_TYPE_ALL else [normalized_type]
        )
    results: List[Dict[str, Any]] = []
    searched_types: List[str] = []
    unfiltered_types: List[Dict[str, Any]] = []

    for source_type in source_types:
        if len(results) >= limit:
            break
        searched_types.append(source_type)
        source_cfg = SOURCE_CONFIG[source_type]
        query = _build_search_query(source_cfg, params)
        fields = source_cfg["summary_fields"] + source_cfg["source_fields"]

        try:
            records = _make_request(
                config,
                auth_manager,
                table=source_cfg["table"],
                query=query,
                fields=fields,
                limit=min(PER_TYPE_LIMIT, max(1, limit - len(results))),
            )
        except Exception as exc:
            logger.error("Failed to search source type %s: %s", source_type, exc)
            continue

        # A row the server returned is not yet a hit. ServiceNow DROPS a
        # condition naming a column the table does not have, so a single wrong
        # field name in `search_fields` turns the read into "the whole table"
        # with success on it — measured: every query answered with the same 5
        # sys_transform_script rows, and the sweep then stopped there because a
        # type that "found something" ends it. So each row is re-checked against
        # the search fields that were actually fetched; one that matches none of
        # them is not returned, and the type is reported as unfiltered rather
        # than as empty.
        fetched = set(fields)
        verifiable = [f for f in source_cfg["search_fields"] if f in fetched]
        unverified_rows = 0
        found_in_current_type = False
        for record in records:
            matched_fields = _extract_match_fields(
                record, source_cfg["search_fields"], params.query
            )
            if verifiable and not matched_fields:
                unverified_rows += 1
                continue
            results.append(
                {
                    "source_type": source_type,
                    "table": source_cfg["table"],
                    "sys_id": record.get("sys_id"),
                    "name": record.get("name"),
                    "identifier": record.get(source_cfg["identifier_field"]) or record.get("name"),
                    "updated_on": record.get("sys_updated_on"),
                    "updated_by": record.get("sys_updated_by"),
                    "scope": record.get("sys_scope"),
                    "matched_fields": matched_fields,
                    "snippet": _build_snippet(
                        record,
                        source_cfg["source_fields"]
                        + ["name", source_cfg["identifier_field"], "description"],
                        params.query,
                        max(80, params.max_snippet_length),
                    ),
                }
            )
            found_in_current_type = True

        if unverified_rows:
            unfiltered_types.append(
                {
                    "source_type": source_type,
                    "table": source_cfg["table"],
                    "rows_discarded": unverified_rows,
                    "searched_fields": list(source_cfg["search_fields"]),
                }
            )

        if normalized_type == SOURCE_TYPE_ALL and found_in_current_type:
            break

    trimmed_results = results[:limit]
    response: Dict[str, Any] = {
        "success": True,
        "query": params.query,
        "searched_types": searched_types,
        "count": len(trimmed_results),
        "limit_applied": limit,
        "results": trimmed_results,
        "safety_notice": "Searches only supported source tables with capped limits and truncated snippets.",
    }
    if unfiltered_types:
        response["unfiltered_types"] = unfiltered_types
        response["warning"] = (
            "Some tables returned rows that match none of the searched fields — the "
            "server dropped the filter (a searched column does not exist on that table). "
            "Those rows were discarded, not returned; results for those types are "
            "UNCHECKED, not empty. See unfiltered_types."
        )
    return response


@register_tool(
    "get_metadata_source",
    params=GetMetadataSourceParams,
    description="Get one source record (SI/BR/widget) by name/sys_id. Returns body; 'complete' flags if truncated preview.",
    serialization="raw_dict",
    return_type=dict,
)
def get_metadata_source(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: GetMetadataSourceParams,
) -> Dict[str, Any]:
    try:
        source_type = _normalize_source_type(params.source_type)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}

    if source_type == SOURCE_TYPE_ALL:
        return {"success": False, "message": "source_type must be a specific supported type"}

    source_cfg = SOURCE_CONFIG[source_type]
    fields = source_cfg["summary_fields"] + source_cfg["source_fields"]

    try:
        records = _make_request(
            config,
            auth_manager,
            table=source_cfg["table"],
            query=_build_lookup_query(source_cfg, params.source_id),
            fields=fields,
            limit=1,
        )
    except Exception as exc:
        logger.error("Failed to fetch source metadata for %s: %s", source_type, exc)
        return {
            "success": False,
            "message": f"Failed to fetch source from {source_cfg['table']}: {exc}",
        }

    if not records:
        candidates = _lookup_candidates(config, auth_manager, source_cfg, params.source_id)
        not_found: Dict[str, Any] = {
            "success": False,
            "message": f"Source not found for type '{source_type}' and id '{params.source_id}'",
        }
        if candidates:
            not_found["candidates"] = candidates
            not_found["message"] += (
                f". {len(candidates)} similar name(s) found (case/underscore-insensitive) — "
                "retry with one of the candidate names or its sys_id."
            )
        elif re.fullmatch(r"[0-9a-f]{32}", params.source_id or ""):
            not_found.update(_what_this_sys_id_is(config, auth_manager, params.source_id))
        return not_found

    record = records[0]
    metadata = {
        "source_type": source_type,
        "table": source_cfg["table"],
        "sys_id": record.get("sys_id"),
        "name": record.get("name"),
        "identifier": record.get(source_cfg["identifier_field"]) or record.get("name"),
        "updated_on": record.get("sys_updated_on"),
        "updated_by": record.get("sys_updated_by"),
        "scope": record.get("sys_scope"),
    }
    max_field_length = _clamp_field_length(params.max_field_length)
    sources: Dict[str, str] = {}
    truncated_fields: List[Dict[str, Any]] = []
    for field in source_cfg["source_fields"]:
        raw = record.get(field)
        if not raw:
            continue
        original_length = len(raw)
        if original_length > max_field_length:
            sources[field] = _truncate_text(raw, max_field_length)
            truncated_fields.append(
                {
                    "field": field,
                    "returned_length": max_field_length,
                    "original_length": original_length,
                    # The visible prefix cannot be compared; the whole-body hash can
                    # (same normalization as the sync anchor and sn_query).
                    "full_sha256": _field_sha(raw),
                }
            )
        else:
            sources[field] = raw

    complete = not truncated_fields
    result: Dict[str, Any] = {
        "success": True,
        "complete": complete,
        "metadata": metadata,
        "sources": sources,
    }
    if complete:
        result["safety_notice"] = "Full source bodies returned — no field was truncated."
    else:
        result["truncated_fields"] = truncated_fields
        result["safety_notice"] = (
            "PREVIEW ONLY — these field(s) are truncated, NOT the full body: "
            f"{', '.join(t['field'] for t in truncated_fields)}. Do NOT save/push this as source. "
            "Use download_app_sources for the complete body."
        )
    return result


@register_tool(
    "extract_table_dependencies",
    params=ExtractTableDependenciesParams,
    description="GlideRecord table dependency graph from server scripts (SI/BR/widgets). Pass widget_id for one widget.",
    serialization="raw_dict",
    return_type=dict,
)
def extract_table_dependencies(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ExtractTableDependenciesParams,
) -> Dict[str, Any]:
    # widget_id present → single-widget mode (delegated to the widget scanner).
    if params.widget_id:
        return extract_widget_table_dependencies(
            config,
            auth_manager,
            ExtractWidgetTableDependenciesParams(
                widget_id=params.widget_id,
                scope=params.scope,
                include_linked_script_includes=params.include_linked_script_includes,
                only_active=params.only_active,
                include_loose_literal_scan=params.include_loose_literal_scan,
                max_linked_script_includes=params.max_linked_script_includes,
            ),
        )

    started = time.perf_counter()
    max_records = _clamp_dep_scan_limit(params.max_records_per_source)
    page_size = _clamp_page_size(params.page_size)

    table_to_sources: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    script_include_refs: Set[str] = set()

    scanned_counts: Counter[str] = Counter()
    failed_sources: List[Dict[str, str]] = []

    script_include_records: List[Dict[str, Any]] = []
    known_si_names: Set[str] = set()
    si_script_by_key: Dict[str, str] = {}

    if params.include_linked_script_includes:
        si_query = _build_dependency_query(
            scope=params.scope,
            only_active=params.only_active,
            source_table="sys_script_include",
        )
        try:
            script_include_records = _fetch_records_paginated(
                config,
                auth_manager,
                table="sys_script_include",
                fields=["sys_id", "name", "api_name", "script"],
                query=si_query,
                page_size=page_size,
                max_records=max_records,
            )
            scanned_counts["script_include_candidates"] = len(script_include_records)
            for row in script_include_records:
                name = row.get("name")
                api_name = row.get("api_name")
                script = row.get("script")
                if isinstance(name, str):
                    known_si_names.add(name)
                    if isinstance(script, str):
                        si_script_by_key[name] = script
                if isinstance(api_name, str):
                    known_si_names.add(api_name)
                    short_name = api_name.split(".")[-1]
                    if short_name:
                        known_si_names.add(short_name)
                    if isinstance(script, str):
                        si_script_by_key[api_name] = script
                        if short_name:
                            si_script_by_key[short_name] = script
        except Exception as exc:
            failed_sources.append(
                {
                    "source_type": "script_include_candidates",
                    "message": str(exc),
                }
            )

    if params.include_widgets:
        widget_query = _build_dependency_query(
            scope=params.scope,
            only_active=params.only_active,
            source_table="sp_widget",
        )
        try:
            widget_rows = _fetch_records_paginated(
                config,
                auth_manager,
                table="sp_widget",
                fields=["sys_id", "name", "id", "script"],
                query=widget_query,
                page_size=page_size,
                max_records=max_records,
            )
            scanned_counts["widget"] = len(widget_rows)
            for row in widget_rows:
                script = row.get("script")
                if not isinstance(script, str):
                    continue
                source_name = str(row.get("name") or row.get("id") or "")
                source_sys_id = str(row.get("sys_id") or "")

                discovered_tables = _extract_table_names_from_script(
                    script,
                    include_loose_literal_scan=params.include_loose_literal_scan,
                )
                _append_table_references(
                    table_to_sources,
                    "widget",
                    source_sys_id,
                    source_name,
                    discovered_tables,
                )

                if params.include_linked_script_includes and known_si_names:
                    refs = _extract_script_include_refs(script, known_si_names)
                    script_include_refs.update(refs)
        except Exception as exc:
            failed_sources.append({"source_type": "widget", "message": str(exc)})

    if params.include_business_rules:
        br_query = _build_dependency_query(
            scope=params.scope,
            only_active=params.only_active,
            source_table="sys_script",
        )
        try:
            br_rows = _fetch_records_paginated(
                config,
                auth_manager,
                table="sys_script",
                fields=["sys_id", "name", "collection", "script"],
                query=br_query,
                page_size=page_size,
                max_records=max_records,
            )
            scanned_counts["business_rule"] = len(br_rows)
            for row in br_rows:
                script = row.get("script")
                source_name = str(row.get("name") or "")
                source_sys_id = str(row.get("sys_id") or "")

                discovered_tables = set()
                if isinstance(script, str):
                    discovered_tables = _extract_table_names_from_script(
                        script,
                        include_loose_literal_scan=params.include_loose_literal_scan,
                    )
                collection = row.get("collection")
                if isinstance(collection, str):
                    normalized_collection = _normalize_table_candidate(collection)
                    if normalized_collection:
                        discovered_tables.add(normalized_collection)

                _append_table_references(
                    table_to_sources,
                    "business_rule",
                    source_sys_id,
                    source_name,
                    discovered_tables,
                )

                if (
                    params.include_linked_script_includes
                    and known_si_names
                    and isinstance(script, str)
                ):
                    refs = _extract_script_include_refs(script, known_si_names)
                    script_include_refs.update(refs)
        except Exception as exc:
            failed_sources.append({"source_type": "business_rule", "message": str(exc)})

    scanned_si_count = 0
    if params.include_linked_script_includes and script_include_refs:
        for ref_name in sorted(script_include_refs):
            script = si_script_by_key.get(ref_name)
            if not script:
                continue
            scanned_si_count += 1
            discovered_tables = _extract_table_names_from_script(
                script,
                include_loose_literal_scan=params.include_loose_literal_scan,
            )
            source_row = next(
                (row for row in script_include_records if row.get("name") == ref_name), None
            )
            source_sys_id = str(source_row.get("sys_id") if source_row else "")
            _append_table_references(
                table_to_sources,
                "script_include",
                source_sys_id,
                ref_name,
                discovered_tables,
            )

    scanned_counts["linked_script_include"] = scanned_si_count

    all_tables = set(table_to_sources.keys())
    try:
        label_map = _build_label_map(config, auth_manager, all_tables)
    except Exception as exc:
        label_map = {}
        failed_sources.append({"source_type": "sys_db_object", "message": str(exc)})

    table_entries: List[Dict[str, Any]] = []
    for table_name in sorted(all_tables):
        source_refs = table_to_sources[table_name]
        type_counter = Counter(ref["source_type"] for ref in source_refs)
        table_entries.append(
            {
                "table_name": table_name,
                "table_label": label_map.get(table_name, ""),
                "reference_count": len(source_refs),
                "source_type_counts": dict(type_counter),
                "sources": source_refs,
            }
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {
        "success": True,
        "scope": params.scope,
        "scan_summary": {
            "widgets_scanned": scanned_counts["widget"],
            "business_rules_scanned": scanned_counts["business_rule"],
            "script_include_candidates_scanned": scanned_counts["script_include_candidates"],
            "linked_script_includes_scanned": scanned_counts["linked_script_include"],
            "tables_discovered": len(table_entries),
            "scan_duration_ms": elapsed_ms,
            "max_records_per_source": max_records,
            "page_size": page_size,
        },
        "tables": table_entries,
        "dependency_summary": {
            "referenced_script_include_count": len(script_include_refs),
            "referenced_script_includes": sorted(script_include_refs),
        },
        "warnings": failed_sources,
        "safety_notice": "Dependency graph output only. Raw script bodies are never returned to prevent context overload.",
    }


# Internal helper — no longer a standalone tool. Reached via
# extract_table_dependencies(widget_id=...) which delegates here. Kept as a
# function so the single-widget logic and its tests stay intact.
def extract_widget_table_dependencies(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ExtractWidgetTableDependenciesParams,
) -> Dict[str, Any]:
    started = time.perf_counter()
    table_to_sources: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    failed_sources: List[Dict[str, str]] = []

    widget_cfg = SOURCE_CONFIG["widget"]
    widget_query = _build_lookup_query(widget_cfg, params.widget_id)
    if params.scope:
        widget_query += f"^sys_scope.scope={_escape_query_fragment(params.scope)}"
    if params.only_active:
        widget_query += "^active=true"

    try:
        widget_rows = _make_request(
            config,
            auth_manager,
            table="sp_widget",
            query=widget_query,
            fields=["sys_id", "name", "id", "script", "sys_scope"],
            limit=1,
        )
    except Exception as exc:
        return {
            "success": False,
            "message": f"Failed to fetch widget: {exc}",
            "widget": None,
            "tables": [],
        }

    if not widget_rows:
        return {
            "success": False,
            "message": f"Widget not found for id '{params.widget_id}'",
            "widget": None,
            "tables": [],
        }

    widget = widget_rows[0]
    widget_sys_id = str(widget.get("sys_id") or "")
    widget_name = str(widget.get("name") or widget.get("id") or "")
    widget_identifier = str(widget.get("id") or widget.get("name") or "")
    widget_scope = str(widget.get("sys_scope") or "")
    widget_script = widget.get("script")

    if isinstance(widget_script, str):
        widget_tables = _extract_table_names_from_script(
            widget_script,
            include_loose_literal_scan=params.include_loose_literal_scan,
        )
        _append_table_references(
            table_to_sources,
            "widget",
            widget_sys_id,
            widget_name,
            widget_tables,
        )

    linked_script_includes: List[Dict[str, str]] = []
    linked_si_limit = _clamp_linked_si_limit(params.max_linked_script_includes)
    if params.include_linked_script_includes and isinstance(widget_script, str):
        si_candidates = sorted(_extract_script_include_candidates(widget_script))[:linked_si_limit]
        try:
            si_map = _batch_resolve_script_includes(
                config,
                auth_manager,
                candidates=si_candidates,
                scope=params.scope,
                only_active=params.only_active,
            )
        except Exception as exc:
            failed_sources.append(
                {
                    "source_type": "script_include_lookup",
                    "message": f"batch resolve: {exc}",
                }
            )
            si_map = {}
        for candidate in si_candidates:
            si_row = si_map.get(candidate)

            if not si_row:
                continue

            si_name = str(si_row.get("name") or candidate)
            si_api_name = str(si_row.get("api_name") or "")
            si_sys_id = str(si_row.get("sys_id") or "")
            linked_script_includes.append(
                {
                    "name": si_name,
                    "api_name": si_api_name,
                    "sys_id": si_sys_id,
                }
            )

            si_script = si_row.get("script")
            if isinstance(si_script, str):
                si_tables = _extract_table_names_from_script(
                    si_script,
                    include_loose_literal_scan=params.include_loose_literal_scan,
                )
                _append_table_references(
                    table_to_sources,
                    "script_include",
                    si_sys_id,
                    si_name,
                    si_tables,
                )

    all_tables = set(table_to_sources.keys())
    try:
        label_map = _build_label_map(config, auth_manager, all_tables)
    except Exception as exc:
        label_map = {}
        failed_sources.append({"source_type": "sys_db_object", "message": str(exc)})

    table_entries: List[Dict[str, Any]] = []
    for table_name in sorted(all_tables):
        refs = table_to_sources[table_name]
        type_counter = Counter(ref["source_type"] for ref in refs)
        table_entries.append(
            {
                "table_name": table_name,
                "table_label": label_map.get(table_name, ""),
                "reference_count": len(refs),
                "source_type_counts": dict(type_counter),
                "sources": refs,
            }
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {
        "success": True,
        "widget": {
            "sys_id": widget_sys_id,
            "name": widget_name,
            "identifier": widget_identifier,
            "scope": widget_scope,
        },
        "scan_summary": {
            "linked_script_includes_scanned": len(linked_script_includes),
            "tables_discovered": len(table_entries),
            "scan_duration_ms": elapsed_ms,
            "max_linked_script_includes": linked_si_limit,
        },
        "tables": table_entries,
        "dependency_summary": {
            "linked_script_includes": linked_script_includes,
        },
        "warnings": failed_sources,
        "safety_notice": "Dependency graph output only. Raw script bodies are never returned to prevent context overload.",
    }


# ---------------------------------------------------------------------------
# Source download infrastructure
# ---------------------------------------------------------------------------

# File extension per source field — derived from the single source of truth in
# source_layout so the generic downloader writes the exact filenames the portal
# downloader and the uploader expect (no per-module drift). See source_layout.
_FIELD_EXTENSIONS: Dict[str, str] = {field: field_extension(field) for field in FIELD_FILENAME}

# Tables that support the 'active' field
_ACTIVE_SUPPORTED_TABLES = {
    "sys_script",
    "sys_script_include",
    "sys_ui_action",
    "sys_security_acl",
    "sys_script_fix",
    "sysauto_script",
    "sysevent_script_action",
    "sysevent_email_action",
    "catalog_script_client",
    "sys_ui_macro",
    "sys_ui_policy",
}


def _clamp_download_per_type(value: int) -> int:
    return max(1, min(value, MAX_DOWNLOAD_PER_TYPE))


# ---------------------------------------------------------------------------
# Dependency reference extraction patterns (cross-scope resolution)
# ---------------------------------------------------------------------------

_DEP_GS_INCLUDE_RE = re.compile(r"""\bgs\.include\s*\(\s*["']([^"']+)["']\s*\)""")
_DEP_WIDGET_EMBED_RE = re.compile(r"""<sp-widget\s+id=["']([^"']+)["']""", re.IGNORECASE)
_DEP_SP_WIDGET_RE = re.compile(r"""\$sp\.getWidget(?:FromInstance)?\s*\(\s*["']([^"']+)["']\s*\)""")
_DEP_INJECT_RE = re.compile(r"""\$inject\s*=\s*\[([^\]]+)\]""")
_DEP_ANGULAR_REQUIRES_RE = re.compile(
    r"""angular\.module\s*\(\s*["'][^"']*["']\s*,\s*\[([^\]]+)\]"""
)
# Client-side SI lookup: new GlideAjax('ScriptIncludeName')
_DEP_GLIDE_AJAX_RE = re.compile(r"""\bGlideAjax\s*\(\s*["']([A-Za-z_$][\w$.]*)["']""")
# Jelly macro references: <g:macro_name …> or <g2:macro_name …> (UI macros in global)
_DEP_JELLY_MACRO_RE = re.compile(r"""<g2?:([a-z][a-z0-9_]*)\b""", re.IGNORECASE)
_JELLY_BUILTIN_TAGS: Set[str] = {
    "evaluate",
    "if",
    "else",
    "elseif",
    "set",
    "include",
    "include_script",
    "insert",
    "call",
    "declare",
    "foreach",
    "for_each",
    "while",
    "break",
    "switch",
    "case",
    "default",
    "try",
    "catch",
    "throw",
    "return",
    "choose",
    "when",
    "otherwise",
    "ui_form",
    "ui_input_field",
    "ui_reference",
    "xml_to_json",
    "comment",
    "form",
    "panel",
    "tab",
    "section",
}


def _scan_scope_dep_refs(scope_root: Path) -> Dict[str, Set[str]]:
    """Scan downloaded source files for cross-scope (SI/widget/provider/ui_macro) refs."""
    si_refs: Set[str] = set()
    widget_refs: Set[str] = set()
    provider_refs: Set[str] = set()
    ui_macro_refs: Set[str] = set()

    for src_file in scope_root.rglob("*"):
        if not src_file.is_file():
            continue
        # Skip _deps folder to avoid re-scanning fetched deps
        if "_deps" in src_file.parts:
            continue
        # Skip baseline snapshots / conflict sidecars (would double-count refs)
        if is_mirror_artifact(src_file):
            continue
        if src_file.suffix.lower() not in {".js", ".html", ".xml"}:
            continue
        try:
            text = src_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for m in SCRIPT_INCLUDE_INSTANCE_RE.finditer(text):
            cls = m.group(1).split(".")[-1]
            if cls and cls[0].isupper() and cls not in IGNORED_CLASS_NAMES:
                si_refs.add(cls)
        for m in _DEP_GS_INCLUDE_RE.finditer(text):
            n = m.group(1).strip()
            if n:
                si_refs.add(n)
        for m in _DEP_GLIDE_AJAX_RE.finditer(text):
            n = m.group(1).strip()
            if n:
                si_refs.add(n)
        for wid in _DEP_WIDGET_EMBED_RE.findall(text):
            if wid:
                widget_refs.add(wid)
        for wid in _DEP_SP_WIDGET_RE.findall(text):
            if wid:
                widget_refs.add(wid)
        for block in _DEP_INJECT_RE.findall(text):
            for n in re.findall(r'["\']([^"\']+)["\']', block):
                if n:
                    provider_refs.add(n)
        for block in _DEP_ANGULAR_REQUIRES_RE.findall(text):
            for n in re.findall(r'["\']([^"\']+)["\']', block):
                if n:
                    provider_refs.add(n)
        # Jelly macros only appear in .xml / .html (legacy UI macros)
        if src_file.suffix.lower() in {".xml", ".html"}:
            for name in _DEP_JELLY_MACRO_RE.findall(text):
                n = name.lower()
                if n and n not in _JELLY_BUILTIN_TAGS:
                    ui_macro_refs.add(n)

    return {
        "script_includes": si_refs,
        "widgets": widget_refs,
        "angular_providers": provider_refs,
        "ui_macros": ui_macro_refs,
    }


def _collect_downloaded_names(scope_root: Path, table: str, id_field: str) -> Set[str]:
    """Identifier values already downloaded for a table.

    Reads BOTH metadata formats: the source download writes _metadata.json, the
    PORTAL download writes _widget.json (id lives in the nested "widget" payload).
    Counting only one made the dep resolver blind to portal-downloaded widgets, so
    it re-downloaded every widget on every run and kept recreating scope-prefixed
    folders. Both formats now count. The scope-stripped form is also added so a
    plain ref (e.g. $sp.getWidget('Name')) matches a scoped id (scope.Name).
    """
    names: Set[str] = set()
    table_dir = scope_root / table
    if not table_dir.is_dir():
        return names

    def _add(val: Any) -> None:
        if val:
            names.add(str(val))
            names.add(str(val).split(".")[-1])

    for meta_file in table_dir.rglob("_metadata.json"):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            _add(data.get(id_field) or data.get("name"))
        except (OSError, json.JSONDecodeError, AttributeError):
            # OSError: file vanished mid-scan; JSONDecodeError: corrupted metadata
            # written by a previous interrupted run; AttributeError: data is not a dict.
            pass
    for widget_file in table_dir.rglob("_widget.json"):
        try:
            data = json.loads(widget_file.read_text(encoding="utf-8"))
            payload = data.get("widget") if isinstance(data, dict) else None
            if isinstance(payload, dict):
                _add(payload.get(id_field) or payload.get("name"))
            _add(data.get("name") if isinstance(data, dict) else None)
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    return names


def _collect_downloaded_names_multi(base: Path, table: str, id_field: str) -> Set[str]:
    """Union of identifiers downloaded for `table` across ALL scope trees under base
    (temp/<instance>). Dependencies route to their own scope tree, so the resolver
    must look beyond the current app's scope_root to know a dep is already present —
    otherwise it re-fetches the same sibling-scope record on every pass."""
    names: Set[str] = set()
    if not base.is_dir():
        return names
    for child in sorted(base.iterdir()):
        if child.is_dir():
            names |= _collect_downloaded_names(child, table, id_field)
    return names


# Download concurrency cap. A single application scope can hold thousands of
# records across ~24 source types; fetched serially that overruns the client's
# 120s call timeout (a real scope measured ~4 min). Source types are mutually
# independent (own query, own scope_root/<table> dir), so we fan them out under
# this cap. Kept deliberately low so we stay well under per-instance rate limits
# / bot detection — the win is parallelism, not flooding the instance.
_DOWNLOAD_MAX_WORKERS = 4
_DEP_MAX_WORKERS = _DOWNLOAD_MAX_WORKERS  # max concurrent API calls during dep resolution
_DEP_CHUNK_SIZE = 30  # names per API query chunk (smaller = safer under rate limits)
# sys_ids per body query when a remote-first incremental narrowed the fetch set.
# The shared measured limit: 50 here was refused outright by a live instance
# (see sn_api.SYS_ID_IN_CHUNK), on the path whose whole job is not to miss one.
_INCREMENTAL_ID_CHUNK = SYS_ID_IN_CHUNK

# Row cap for ONE related-table (m2m) chunk read. Generous: a chunk covers 30
# parents, and a parent with more than 40 related rows does not exist in
# practice. Hitting it means the read was truncated, which is reported as
# not-complete rather than absorbed — see _resolve_related_values.
_RELATED_MAX_ROWS = 2000

# Markers that mean "no point retrying or fanning out more requests": the
# session/account can't authenticate to the API. Re-auth either already failed
# or would just produce another rejected session. When one parallel worker hits
# this, the rest abort instead of each firing the same doomed call (the "401
# bomb" — N source types × _DOWNLOAD_MAX_WORKERS all 401-ing at once).
_AUTH_FAILURE_MARKERS = (
    "fresh_session_rejected",
    "acl_blocked",
    "not authenticated",
    "401",
)


def _text_indicates_auth_failure(text: str) -> bool:
    """True when a message/error string carries an auth-failure marker."""
    t = (text or "").lower()
    return any(marker in t for marker in _AUTH_FAILURE_MARKERS)


def _is_auth_failure(exc: Exception) -> bool:
    """True when an exception indicates an unrecoverable auth failure."""
    return _text_indicates_auth_failure(str(exc))


_DEP_MAX_DEPTH_DEFAULT = 2  # transitive resolution passes (conservative default)
_DEP_MAX_DEPTH_CAP = 6  # hard ceiling — each extra pass fans out more API calls


def _dep_max_depth() -> int:
    """How many transitive dependency-resolution passes to run. Default is a
    conservative 2 (don't force deep resolution); raise it via
    SERVICENOW_DEP_MAX_DEPTH to chase longer cross-scope chains. Clamped to
    [1, _DEP_MAX_DEPTH_CAP] so a typo can't trigger runaway API fan-out."""
    raw = os.getenv("SERVICENOW_DEP_MAX_DEPTH", "").strip()
    if not raw:
        return _DEP_MAX_DEPTH_DEFAULT
    try:
        return max(1, min(int(raw), _DEP_MAX_DEPTH_CAP))
    except ValueError:
        return _DEP_MAX_DEPTH_DEFAULT


def _download_dep_records(
    config: ServerConfig,
    auth_manager: AuthManager,
    source_type: str,
    id_field: str,
    names: List[str],
    scope_root: Path,
    page_size: int,
) -> Dict[str, Any]:
    """Fetch records by name (no scope filter); route each to ITS OWN scope tree.

    A record is written under `<base>/<record_namespace>/{table}/<bare_name>` where
    base = scope_root.parent — so a global dependency lands in the `global` tree and
    an app-scope one in that app's tree, never buried under the scope that happened
    to pull it. Same-scope deps resolve back to scope_root. Returns the set of scope
    roots written (so the resolver can scan them for transitive refs).

    Parallel chunk queries are bounded by _DEP_MAX_WORKERS.
    Already-present files are skipped (idempotent / concurrency-safe).
    """
    if not names:
        return {"count": 0, "files": 0, "scope_roots": set()}

    cfg = SOURCE_CONFIG[source_type]
    table = cfg["table"]
    all_fields = list(cfg["summary_fields"]) + list(cfg["source_fields"])
    effective_page_size = min(page_size, 10) if cfg["source_fields"] else page_size

    chunks = _chunked(names, _DEP_CHUNK_SIZE)
    use_inner_page_parallel = len(chunks) <= 1

    def _fetch_chunk(chunk: List[str]) -> List[Dict[str, Any]]:
        escaped = ",".join(_escape_query_fragment(n) for n in chunk)
        try:
            # Retry transient failures — a dropped chunk here silently loses
            # dependencies from the local tree (looks complete, isn't).
            return sn_query_all_with_retry(
                config,
                auth_manager,
                table=table,
                query=f"{id_field}IN{escaped}",
                fields=",".join(all_fields),
                page_size=effective_page_size,
                max_records=500,
                # If dependency names split into multiple chunks, this function
                # already fans out chunk queries via _DEP_MAX_WORKERS. Keep
                # inner pagination sequential in that case so one download job
                # does not stack chunk-level and page-level parallelism. A
                # single chunk keeps the normal page fetch parallelism.
                parallel=use_inner_page_parallel,
                query_all_fn=sn_query_all,
            )
        except Exception as exc:
            logger.warning("dep fetch %s chunk: %s", source_type, exc)
            return []

    all_rows: List[Dict[str, Any]] = []
    if len(chunks) <= 1:
        all_rows = _fetch_chunk(chunks[0]) if chunks else []
    else:
        with ThreadPoolExecutor(max_workers=_DEP_MAX_WORKERS) as pool:
            for batch in pool.map(carry_call_scope(_fetch_chunk), chunks):
                all_rows.extend(batch)

    base = scope_root.parent
    fetched = 0
    file_count = 0
    written_roots: Set[str] = set()

    for record in all_rows:
        sys_id = str(record.get("sys_id") or "")
        # Route each dep to ITS OWN scope tree (global deps -> the 'global' tree,
        # app-scope deps -> that scope) so a record always lands at the same path
        # regardless of which download pulled it. The record's own namespace also
        # strips its prefix, so the folder is the same bare name as a direct download.
        ns = _record_scope_namespace(record, scope_root.name)
        rec_scope_root = base / _safe_filename(ns)
        _, safe_name = _record_identifier_and_folder(record, cfg, ns)
        rec_dir = rec_scope_root / table / safe_name
        meta_path = rec_dir / "_metadata.json"
        written_roots.add(str(rec_scope_root))

        # Skip if already present (idempotent — safe under concurrent calls)
        if meta_path.exists():
            continue

        metadata: Dict[str, Any] = {
            "source_type": source_type,
            "table": table,
            "source_table": table,
            "sys_id": sys_id,
            "is_dependency": True,
            "scope_namespace": ns,
        }
        for sf in cfg["summary_fields"]:
            val = record.get(sf)
            if val is not None:
                metadata[sf] = str(val) if not isinstance(val, str) else val
        _dl_write_json(meta_path, metadata)
        fetched += 1

        for sf in cfg["source_fields"]:
            content = record.get(sf)
            if content and isinstance(content, str) and content.strip():
                ext = _FIELD_EXTENSIONS.get(sf, ".txt")
                dest = rec_dir / f"{sf}{ext}"
                if not dest.exists():
                    _dl_write_file(dest, content)
                    file_count += 1

    return {"count": fetched, "files": file_count, "scope_roots": written_roots}


def _auto_resolve_deps(
    config: ServerConfig,
    auth_manager: AuthManager,
    scope_root: Path,
    page_size: int,
) -> Dict[str, Any]:
    """Scan downloaded scope and fetch missing cross-scope SI/widget/provider/ui_macro deps.

    Saves deps into scope_root/{table}/ (same structure as main scope, marked
    with is_dependency=true in _metadata.json). Runs up to _dep_max_depth() passes
    to catch transitive dependencies. Names already attempted are never re-queried.
    """
    # Track all names ever attempted (avoids re-querying unfound names on next pass)
    attempted_si: Set[str] = set()
    attempted_widgets: Set[str] = set()
    attempted_providers: Set[str] = set()
    attempted_ui_macros: Set[str] = set()

    total_counts: Dict[str, Dict[str, int]] = {
        "script_include": {"count": 0, "files": 0},
        "widget": {"count": 0, "files": 0},
        "angular_provider": {"count": 0, "files": 0},
        "ui_macro": {"count": 0, "files": 0},
    }
    total_refs: Dict[str, int] = {
        "script_includes": 0,
        "widgets": 0,
        "angular_providers": 0,
        "ui_macros": 0,
    }

    base = scope_root.parent
    # Roots scanned for transitive refs: the app scope plus every sibling tree a
    # dep was routed into, so a routed dep's own refs are discovered on later passes.
    dep_roots: Set[Path] = {scope_root}

    def _saved_names(table: str, id_field: str) -> Set[str]:
        # Cross-scope: a dep already present in a SIBLING scope tree (e.g. global)
        # must count as downloaded so it is not re-fetched every pass. Counts BOTH
        # _metadata.json and the portal _widget.json format across all scope trees.
        return _collect_downloaded_names_multi(base, table, id_field)

    for depth in range(_dep_max_depth()):
        # Scan the app scope + every sibling tree deps were routed into (picks up
        # newly fetched deps from prior passes for transitive resolution).
        refs: Dict[str, Set[str]] = {
            "script_includes": set(),
            "widgets": set(),
            "angular_providers": set(),
            "ui_macros": set(),
        }
        for root in dep_roots:
            part = _scan_scope_dep_refs(root)
            for key in refs:
                refs[key] |= part.get(key, set())

        if depth == 0:
            total_refs["script_includes"] = len(refs["script_includes"])
            total_refs["widgets"] = len(refs["widgets"])
            total_refs["angular_providers"] = len(refs["angular_providers"])
            total_refs["ui_macros"] = len(refs.get("ui_macros", set()))

        si_saved = _saved_names("sys_script_include", "api_name")
        widget_saved = _saved_names("sp_widget", "id")
        provider_saved = _saved_names("sp_angular_provider", "name")
        ui_macro_saved = _saved_names("sys_ui_macro", "name")

        missing_si = [
            n for n in refs["script_includes"] if n not in si_saved and n not in attempted_si
        ]
        missing_widgets = [
            n for n in refs["widgets"] if n not in widget_saved and n not in attempted_widgets
        ]
        missing_providers = [
            n
            for n in refs["angular_providers"]
            if n not in provider_saved and n not in attempted_providers
        ]
        missing_ui_macros = [
            n
            for n in refs.get("ui_macros", set())
            if n not in ui_macro_saved and n not in attempted_ui_macros
        ]

        # Mark attempted before fetching — prevents infinite loops on not-found names
        attempted_si.update(missing_si)
        attempted_widgets.update(missing_widgets)
        attempted_providers.update(missing_providers)
        attempted_ui_macros.update(missing_ui_macros)

        if (
            not missing_si
            and not missing_widgets
            and not missing_providers
            and not missing_ui_macros
        ):
            break

        if missing_si:
            r = _download_dep_records(
                config, auth_manager, "script_include", "name", missing_si, scope_root, page_size
            )
            total_counts["script_include"]["count"] += r["count"]
            total_counts["script_include"]["files"] += r["files"]
            dep_roots |= {Path(p) for p in r.get("scope_roots", ())}

        if missing_widgets:
            r = _download_dep_records(
                config, auth_manager, "widget", "id", missing_widgets, scope_root, page_size
            )
            total_counts["widget"]["count"] += r["count"]
            total_counts["widget"]["files"] += r["files"]
            dep_roots |= {Path(p) for p in r.get("scope_roots", ())}

        if missing_providers:
            r = _download_dep_records(
                config,
                auth_manager,
                "angular_provider",
                "name",
                missing_providers,
                scope_root,
                page_size,
            )
            total_counts["angular_provider"]["count"] += r["count"]
            total_counts["angular_provider"]["files"] += r["files"]
            dep_roots |= {Path(p) for p in r.get("scope_roots", ())}

        if missing_ui_macros:
            r = _download_dep_records(
                config,
                auth_manager,
                "ui_macro",
                "name",
                missing_ui_macros,
                scope_root,
                page_size,
            )
            total_counts["ui_macro"]["count"] += r["count"]
            total_counts["ui_macro"]["files"] += r["files"]
            dep_roots |= {Path(p) for p in r.get("scope_roots", ())}

    # Record which sibling scopes hold this app's deps so audit/schema can include
    # exactly those trees (not unrelated apps) when scanning this scope.
    sibling_ns = sorted({r.name for r in dep_roots} - {scope_root.name})
    if sibling_ns:
        _dl_write_json(scope_root / "_dep_scopes.json", {"dep_scopes": sibling_ns})

    total_new = sum(v["count"] for v in total_counts.values())
    return {
        "refs_found": total_refs,
        "downloaded": {k: v for k, v in total_counts.items() if v["count"] > 0},
        "total_new_records": total_new,
        "dep_scopes": sibling_ns,
    }


def _safe_filename(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return safe.strip("._") or "unnamed"


def _safe_config_filename(value: str) -> str:
    """_safe_filename that keeps letters of any script (\\w is Unicode)."""
    safe = re.sub(r"[^\w.-]+", "_", value.strip())
    return safe.strip("._") or "unnamed"


# Qualifier segment for a record whose qualifier field is empty (e.g. a
# notification with no target table). Leading '_' is unreachable from
# _safe_filename, which strips it — so a real qualifier can never land here.
_UNQUALIFIED_SEGMENT = "_unqualified"


def _strip_scope_prefix(identifier: str, scope: str) -> str:
    """Drop a redundant leading '<scope>.' from a record identifier.

    script_include is keyed on api_name ('x_app.Foo') while every other type uses
    the bare name ('Foo'); an SI with an empty api_name falls back to name. Writing
    the raw value therefore mixed 'x_app.Foo' and 'Foo' folders in one SI tree. The
    scope is already the parent directory, so the prefix is pure duplication — strip
    it so every folder lands in one consistent bare-name style.
    """
    prefix = f"{scope}."
    if scope and identifier.startswith(prefix):
        return identifier[len(prefix) :]
    return identifier


def _record_identifier_and_folder(
    record: Dict[str, Any], source_cfg: Dict[str, Any], scope: str
) -> tuple[str, str]:
    """Single source of truth for a downloaded record's identifier + folder name.

    Every download path (main scope loop, dependency fetch, by-name fetch) routes
    through this, so a record lands at the SAME readable path no matter how it was
    fetched. Order:
      1. identifier_field (api_name for SI) or `name`;
      2. if blank, compose from `folder_fields` (e.g. transform_script:
         map.name + when + order) so nameless tables stay readable, not a sys_id;
      3. else the sys_id (last resort);
      4. strip the redundant leading '<scope>.' — the scope is already the
         parent directory, so the prefix only duplicated it;
      5. if `folder_qualifier_field` is set (e.g. business_rule → its table,
         scripted_rest → parent web service), NEST the record under a
         '<qualifier>/' directory so records whose name is unique only within a
         parent don't collide into one folder. A blank qualifier still nests, under
         `_UNQUALIFIED_SEGMENT`, so depth never varies within a type. The returned
         display identifier stays the bare name — the qualifier changes only where
         the record lands on disk, not its ServiceNow identity;
      6. sanitize each path segment to a filesystem-safe name.
    Returns (display_identifier, folder_path) where folder_path is a POSIX
    RELATIVE PATH under the table dir — one segment normally, two when qualified.
    Readers must not assume a fixed depth: resolve a record's table from its
    _metadata.json, never from its parent directory's name.
    """
    sys_id = str(record.get("sys_id") or "")
    identifier_fields = source_cfg.get("identifier_fields")
    name: Any
    if identifier_fields:
        # A configuration row is known by several columns (table.element.value.
        # language for a choice); no `name` fallback — on these tables `name` is
        # the TABLE, and every row of one table would share a folder.
        name = ".".join(str(record.get(f)) for f in identifier_fields if record.get(f))
    else:
        name = record.get(source_cfg["identifier_field"]) or record.get("name")
    if not name:
        folder_fields = source_cfg.get("folder_fields")
        if folder_fields:
            name = "_".join(str(record[f]) for f in folder_fields if record.get(f))
    name = str(name or sys_id)
    if identifier_fields:
        # Configuration keys are mostly human labels (catalog item names in any
        # language): keep letters of every script, or 'Laptop 요청' and 'Laptop
        # 신청' both become 'Laptop_' and only a sys_id tells them apart. New
        # tables only — an existing family's folders must not move.
        segments = [_safe_config_filename(_strip_scope_prefix(name, scope))]
    else:
        segments = [_safe_filename(_strip_scope_prefix(name, scope))]
    qualifier_field = source_cfg.get("folder_qualifier_field")
    if qualifier_field:
        # Depth is uniform WITHIN a type. A blank qualifier would otherwise drop
        # the record one level up, next to the qualifier directories, so `ls
        # <table>/` would mix records with groups — and a reader eyeballing the
        # tree could not tell which it was looking at.
        qualifier = str(record.get(qualifier_field) or "").strip()
        segments.insert(0, _safe_filename(qualifier) if qualifier else _UNQUALIFIED_SEGMENT)
    # POSIX separator, always — this string is also a _map.json / _sync_meta.json
    # key, and a backslash would make those files platform-dependent.
    return name, "/".join(segments)


def _record_scope_namespace(record: Dict[str, Any], fallback: str) -> str:
    """The record's own application scope namespace (e.g. 'x_app', 'global').

    Under display_value=False, sys_scope is a sys_id, so the reliable source is the
    dot-walked 'sys_scope.scope' field (added to every scope-scoped summary_fields).
    For script includes the api_name prefix ('x_app.Foo') is a secondary source.
    Falls back to the current download scope when neither is present, so an unknown
    namespace never mis-routes a record away from where it would already land.
    """
    ns = str(record.get("sys_scope.scope") or "").strip()
    if not ns:
        api = str(record.get("api_name") or "")
        if "." in api:
            ns = api.split(".", 1)[0].strip()
    return ns or fallback


def _dl_write_file(path: Path, content: str) -> None:
    # Atomic: an interrupted download never leaves a truncated file that
    # resume-skip would later trust as "already downloaded". EOL canonicalized to
    # LF so the same script downloaded from two instances compares clean.
    atomic_write_text(path, normalize_source_eol(content))


def _dl_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))


def _resolve_scope_root(
    config: ServerConfig,
    scope: str,
    output_dir: Optional[str],
) -> tuple[Path, Path]:
    """Returns (root, scope_root) paths.

    When ``output_dir`` is provided, it is treated as the final scope root —
    no instance/scope segments are appended. This avoids duplicated nesting
    like ``temp/inst/x_app/inst/x_app`` when callers pre-build the full path.
    Default (no ``output_dir``): ``./temp/{instance}/{scope}``.
    """
    scope_name = _safe_filename(scope)
    if output_dir:
        scope_root = Path(output_dir).expanduser().resolve()
    else:
        instance_name = (urlparse(config.instance_url).hostname or "instance").split(".")[0]
        scope_root = Path.cwd() / "temp" / instance_name / scope_name
    root = scope_root.parent
    scope_root.mkdir(parents=True, exist_ok=True)
    # Remember where downloads actually land (default OR caller's output_dir)
    # so offline surfaces look at the user's real roots, not an assumed ./temp.
    record_download_root(scope_root)
    return root, scope_root


def _fetch_record_fields(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    sys_id: str,
    fields: List[str],
    source_type: str,
    rname: str,
    warnings: List[str],
) -> Dict[str, str]:
    """One targeted fetch of specific fields for one record (bulk body came back blank)."""
    try:
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table=table,
            query=f"sys_id={sys_id}",
            fields=",".join(fields),
            limit=1,
            offset=0,
            display_value=False,
            no_count=True,
        )
        if rows:
            return {sf: rows[0][sf] for sf in fields if isinstance(rows[0].get(sf), str)}
    except Exception as exc:
        warnings.append(f"{source_type}/{rname}: field fetch failed — {exc}")
    return {}


def _ref_sys_id(value: Any) -> str:
    """sys_id of a reference cell, whichever shape the Table API returned."""
    if isinstance(value, dict):
        return str(value.get("value") or "")
    return str(value or "")


def _resolve_related_values(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    spec: Dict[str, str],
    sys_ids: List[str],
    source_type: str,
    field_key: str,
    warnings: List[str],
) -> Tuple[Dict[str, str], bool]:
    """Read a related (m2m) table and fold it into one value per parent record.

    Some of what gates a record does not live on the record. An ACL's required
    roles are rows in ``sys_security_acl_role``, so a downloader that only ever
    reads the record's own columns writes an ACL that demands ``admin`` and one
    that demands nothing as the same two files. The value is dot-walked to the
    role NAME (``sys_user_role.name``) rather than its sys_id: a role sys_id
    differs per instance, so an id would be unreadable here and wrong anywhere
    it was compared.

    Returns ``(value_by_parent_sys_id, complete)``. **complete is the point.**
    An empty result means "this parent has no related rows" ONLY if the read
    covered everything; a failed chunk or a capped page makes every silent
    parent unproven, and "no roles" is exactly the reassuring answer that must
    never be produced by a read that did not happen.
    """
    collected: Dict[str, List[str]] = {}
    complete = True
    parent_field = spec["parent_field"]
    value_field = spec["value_field"]
    for chunk in _chunked(sorted(set(sys_ids)), _INCREMENTAL_ID_CHUNK):
        try:
            rows = sn_query_all(
                config,
                auth_manager,
                table=spec["table"],
                query=f"{parent_field}IN{','.join(chunk)}",
                fields=f"{parent_field},{value_field}",
                page_size=100,
                max_records=_RELATED_MAX_ROWS,
                display_value=False,
                fail_silently=False,
                # Serial: per-type workers already run under the download cap.
                parallel=False,
            )
        except Exception as exc:
            complete = False
            warnings.append(
                f"{source_type}: could not read {field_key} from {spec['table']} — {exc}. "
                f"Records in this batch are marked {field_key}_known=false; a blank "
                f"{field_key} there means UNREAD, not none."
            )
            continue
        if len(rows) >= _RELATED_MAX_ROWS:
            complete = False
            warnings.append(
                f"{source_type}: {field_key} read hit the {_RELATED_MAX_ROWS}-row cap; "
                f"some records may list fewer {field_key} than they require."
            )
        for row in rows:
            parent = _ref_sys_id(row.get(parent_field))
            value = str(row.get(value_field) or "").strip()
            if parent and value:
                collected.setdefault(parent, []).append(value)
    return {p: ", ".join(sorted(set(v))) for p, v in collected.items()}, complete


def _retry_empty_source(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    source_fields: List[str],
    source_type: str,
    record: tuple,
    warnings: List[str],
) -> int:
    """Fetch source for a single record that came back empty in batch. Returns file count."""
    rid, rname, rdir = record
    fetched = 0
    contents = _fetch_record_fields(
        config, auth_manager, table, rid, source_fields, source_type, rname, warnings
    )
    for sf, content in contents.items():
        if content and content.strip():
            ext = _FIELD_EXTENSIONS.get(sf, ".txt")
            fpath = rdir / f"{sf}{ext}"
            _dl_write_file(fpath, content)
            fetched += 1
    return fetched


def _write_download_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    type_dir: Path,
    *,
    source_type: str,
    table: str,
    query: str,
    read: int,
    capped: bool,
    incremental: bool,
    subset: bool,
    warnings: List[str],
) -> Dict[str, Any]:
    """Write ``<table>/_download.json``: what this download proves it covered.

    ``full`` is the last run over the whole scope query; ``last_subset`` the last
    run narrowed by sys_ids / tables / package. A subset run never touches
    ``full``: re-fetching three records must not erase the proof that the whole
    table was read.

    A record missing locally means "absent on the server" ONLY if the table was
    read completely under the same query. ``capped=false`` never said that — a
    pager that stopped early, or rows hidden by ACLs, leave it false while
    records are missing. So the server's own count is read and kept beside the
    number read; ``complete`` is true only when both are known and agree.
    """
    server_total: Optional[int]
    try:
        server_total = sn_count(config, auth_manager, table, query)
        total_error = ""
    except Exception as exc:
        server_total = None
        total_error = str(exc)
    complete = server_total is not None and not capped and read >= server_total
    record: Dict[str, Any] = {
        "source_type": source_type,
        "table": table,
        "query": query,
        "server_total": server_total,
        "records_read": read,
        "capped": capped,
        "complete": complete,
        "incremental": incremental,
        # Where it came from, so an offline comparison can link each record.
        "instance_url": str(config.instance_url or "").rstrip("/"),
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
    }
    if server_total is None:
        record["server_total_error"] = total_error
        warnings.append(
            f"{source_type}: could not read the server's count for this query ({total_error}) "
            "— completeness UNVERIFIED; a record missing locally may still exist on the server."
        )
    elif not complete and not capped and read < server_total:
        warnings.append(
            f"{source_type}: INCOMPLETE — the server counts {server_total} records for this "
            f"query, {read} were readable. Missing ones may be hidden by ACLs from this "
            "session; do not read a record missing locally as absent on the server."
        )
    path = type_dir / "_download.json"
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, ValueError):
        existing = {}
    existing["last_subset" if subset else "full"] = record
    type_dir.mkdir(parents=True, exist_ok=True)
    _dl_write_json(path, existing)
    return record


def _class_exclusion_filters(source_cfg: Dict[str, Any]) -> List[str]:
    """`sys_class_name!=X` for each child class another type downloads itself."""
    return [
        f"sys_class_name!={_escape_query_value(c)}" for c in source_cfg.get("exclude_classes") or []
    ]


_NAME_CLASH_CHUNK = 25


_ABSENT_LOOKUP_CHUNK = 100


def _sweep_server_absent(
    config: ServerConfig,
    auth_manager: AuthManager,
    type_dir: Path,
    *,
    source_type: str,
    source_cfg: Dict[str, Any],
    server_ids: Set[str],
    complete: bool,
    subset: bool,
    warnings: List[str],
    deletion_candidates: Dict[str, List[str]],
) -> None:
    """Local records a complete read did not return: deleted, or outside the query.

    Only after a read PROVEN complete (_download.json: the server's own count
    agrees, no cap) — an ACL-hidden or capped read proves nothing missing. Each
    missing sys_id is then looked up with no filter: still there means it left
    this download's filter (another scope, acl_script_only, active), and its
    copy is reported, never removed. Not there means the server deleted it;
    the folder goes when it holds only downloaded bodies, and an edit keeps it.
    A failed lookup removes nothing.
    """
    map_path, meta_path = type_dir / "_map.json", type_dir / "_sync_meta.json"
    meta = read_download_map(meta_path)
    # A record this read returned is back inside the query: drop the mark an
    # earlier run left (an incremental run does not rewrite unchanged entries).
    back = {
        key: {k: v for k, v in entry.items() if k != "outside_query_at"}
        for key, entry in meta.items()
        if isinstance(entry, dict)
        and entry.get("outside_query_at")
        and str(entry.get("sys_id") or "") in server_ids
    }
    if back:
        meta = merge_map_file(meta_path, back, writer=_dl_write_json, label=f"source_{source_type}")
    if not complete:
        return
    keys_by_id: Dict[str, List[str]] = {}
    for path in (map_path, meta_path):
        for key, value in read_download_map(path).items():
            sid = str(value.get("sys_id") or "") if isinstance(value, dict) else str(value or "")
            if sid and key not in keys_by_id.setdefault(sid, []):
                keys_by_id[sid].append(key)
    missing = sorted(sid for sid in keys_by_id if sid not in server_ids)
    if not missing:
        return
    still_there: Set[str] = set()
    try:
        for chunk in _chunked(missing, _ABSENT_LOOKUP_CHUNK):
            rows = sn_query_all(
                config,
                auth_manager,
                table=source_cfg["table"],
                query="sys_idIN" + ",".join(chunk),
                fields="sys_id",
                page_size=_ABSENT_LOOKUP_CHUNK,
                max_records=len(chunk),
                display_value=False,
                fail_silently=False,
                parallel=False,
            )
            still_there.update(str(r.get("sys_id") or "") for r in rows)
    except Exception as exc:
        warnings.append(
            f"{source_type}: {len(missing)} local record(s) were not returned, and the "
            f"lookup that tells deleted from filtered out failed ({exc}) — nothing removed."
        )
        return
    gone = [sid for sid in missing if sid not in still_there]
    outside = [sid for sid in missing if sid in still_there]
    removed: List[str] = []
    kept: List[str] = []
    drop: Set[str] = set()
    for sid in gone:
        keys = keys_by_id[sid]
        reasons = []
        for key in keys:
            if (type_dir / key).is_dir():
                reason = _old_folder_keep_reason(
                    type_dir, key, sid, [meta.get(key)], {}, source_cfg
                )
                if reason:
                    reasons.append(f"{key} ({reason})")
        if reasons:
            kept.extend(reasons)
            continue
        try:
            for key in keys:
                if (type_dir / key).is_dir():
                    shutil.rmtree(type_dir / key)
        except OSError as exc:
            kept.append(f"{keys[0]} (could not remove: {exc})")
            continue
        drop.update(keys)
        removed.append(keys[0])
    if drop:
        for path in (map_path, meta_path):
            merge_map_file(
                path, {}, writer=_dl_write_json, label=f"source_{source_type}", drop_keys=drop
            )
        removed_ids = {sid for sid in gone if set(keys_by_id[sid]) <= drop}
        remaining = [
            sid for sid in deletion_candidates.get(source_type, []) if sid not in removed_ids
        ]
        if remaining:
            deletion_candidates[source_type] = remaining
        else:
            deletion_candidates.pop(source_type, None)
    if removed:
        warnings.append(
            f"{source_type}: removed {len(removed)} server-deleted record(s) — a complete read "
            "did not return them and a lookup by sys_id found nothing: " + ", ".join(removed[:10])
        )
    if kept:
        warnings.append(
            f"{source_type}: {len(kept)} server-deleted record(s) KEPT — the folder holds "
            "something no download wrote (your edit?). Copy what you need, then remove: "
            + ", ".join(kept[:10])
        )
    if outside and not subset:
        # Marked on the anchor, so an offline comparison does not read this
        # copy as the record's current state. The next download that returns
        # the record writes a fresh entry without the mark.
        stamp = datetime.now(timezone.utc).isoformat()
        marked = {
            key: {**meta[key], "outside_query_at": stamp}
            for sid in outside
            for key in keys_by_id[sid]
            if isinstance(meta.get(key), dict)
        }
        if marked:
            merge_map_file(meta_path, marked, writer=_dl_write_json, label=f"source_{source_type}")
        names = [keys_by_id[sid][0] for sid in outside]
        warnings.append(
            f"{source_type}: {len(outside)} local record(s) still exist on the server but are "
            "out of this download's filter (another scope, or a filter such as "
            "acl_script_only / only_active) — their copies were NOT refreshed and may be "
            "stale: " + ", ".join(names[:10])
        )


def _unsuffixed(key: str, entry: Dict[str, Any]) -> str:
    """*key* without the ``.<sys_id[:8]>`` a name collision appended to it."""
    tail = "." + str(entry.get("sys_id") or "")[:8]
    return key[: -len(tail)] if len(tail) > 1 and key.endswith(tail) else key


def _old_folder_keep_reason(
    type_dir: Path,
    old_key: str,
    sys_id: str,
    old_entries: List[Any],
    tracked_meta: Dict[str, Any],
    source_cfg: Dict[str, Any],
) -> str:
    """Why an abandoned record folder must stay, or "" when it is provably a copy.

    It goes only when EVERY file in it is a body some download wrote: the sha
    its old anchor recorded, the record's current anchor, or a body in that
    anchor's history. Anything else — an edit, a .remote sidecar, a file no download
    writes — is the user's, and the folder is kept.
    """
    old_dir = type_dir / old_key
    entries = [e for e in old_entries if isinstance(e, dict)]
    ids = {sys_id} | {str(e.get("sys_id") or "") for e in entries}
    # The record itself, and its case twins: a record whose key, less the
    # sys_id suffix the collision gave it, is this folder's name. The twin's
    # body was written here by the case-insensitive overwrite.
    twin_of = folder_key(old_key)
    tracked = [
        e
        for k, e in tracked_meta.items()
        if isinstance(e, dict)
        and (str(e.get("sys_id")) in ids or folder_key(_unsuffixed(k, e)) == twin_of)
    ]
    known: Dict[str, Set[str]] = {}
    known_meta: Set[str] = set()
    for entry in entries + tracked:
        for field, sha in (entry.get("field_shas") or {}).items():
            known.setdefault(field, set()).add(str(sha))
        # Older bodies the server provably held (sync_anchor.advance_sha_history).
        for field, shas in (entry.get("field_sha_history") or {}).items():
            if isinstance(shas, list):
                known.setdefault(field, set()).update(str(h) for h in shas)
        if entry.get("metadata_sha"):
            known_meta.add(str(entry["metadata_sha"]))
    by_file = {f"{sf}{_FIELD_EXTENSIONS.get(sf, '.txt')}": sf for sf in source_cfg["source_fields"]}
    for path in old_dir.rglob("*"):
        if path.is_dir():
            continue
        rel = path.relative_to(old_dir).as_posix()
        if is_mirror_artifact(path):
            return f"unresolved server copy {rel}"
        if rel == "_metadata.json":
            if source_cfg.get("config_record") and metadata_file_sha(old_dir) not in known_meta:
                return "_metadata.json differs from every download"
            continue
        field = by_file.get(rel)
        if not field:
            return f"{rel} is not a file a download writes"
        try:
            sha = _field_sha(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return f"{rel} could not be read"
        if sha not in known.get(field, set()):
            return f"{rel} differs from every downloaded copy"
    return ""


def _moved_record_keys(type_dir: Path, name_map: Dict[str, str]) -> Set[str]:
    """Existing map keys of records this run wrote under a different key."""
    written = {sid: key for key, sid in name_map.items() if sid}
    moved: Set[str] = set()
    for path in (type_dir / "_map.json", type_dir / "_sync_meta.json"):
        for key, value in read_download_map(path).items():
            sid = str(value.get("sys_id") or "") if isinstance(value, dict) else str(value or "")
            if sid in written and written[sid] != key:
                moved.add(key)
    return moved


def _scope_name_clashes(
    config: ServerConfig,
    auth_manager: AuthManager,
    source_cfg: Dict[str, Any],
    scope: str,
    records: List[Dict[str, Any]],
    page_size: int,
    narrow: Optional[str] = None,
) -> Dict[str, Set[str]]:
    """Folder -> sys_ids for every record in the SCOPE sharing a folder with *records*.

    Reads only the rows whose identifier matches one in hand (an OR chain of
    equalities, chunked — not IN, since a UI policy description can hold a
    comma), with just the fields the folder is built from. Raises on a failed
    read: the caller must not choose a folder it could not check.
    """
    ident = source_cfg["identifier_field"]
    names = sorted({str(r.get(ident)) for r in records if r.get(ident)})
    if not names:
        return {}
    scope_clause = _scope_clause(source_cfg, _escape_query_value(scope))
    if scope_clause is None:
        # No scope column: there is no "whole scope" to check against, and a
        # condition on sys_scope would be dropped — the read would be the table.
        return {}
    fields = {"sys_id", ident}
    if not source_cfg.get("config_record"):
        fields.add("sys_scope.scope")
    if "name" in source_cfg["summary_fields"]:  # the identifier's fallback, where it exists
        fields.add("name")
    if source_cfg.get("folder_qualifier_field"):
        fields.add(source_cfg["folder_qualifier_field"])
    fields.update(source_cfg.get("folder_fields") or [])
    fields.update(source_cfg.get("identifier_fields") or [])
    base = [scope_clause] + _class_exclusion_filters(source_cfg)
    if narrow:
        # A configuration key leads with the table it configures, so namesakes
        # only ever sit on the same table — the tables= filter is all of them.
        base.append(narrow)
    clashes: Dict[str, Set[str]] = {}
    for chunk in _chunked(names, _NAME_CLASH_CHUNK):
        names_q = "^OR".join(f"{ident}={_escape_query_value(n)}" for n in chunk)
        rows = sn_query_all(
            config,
            auth_manager,
            table=source_cfg["table"],
            query="^".join(base + [names_q]),
            fields=",".join(sorted(fields)),
            page_size=max(10, min(page_size, 100)),
            max_records=MAX_DOWNLOAD_PER_TYPE,
            display_value=False,
            fail_silently=False,
            parallel=False,
        )
        for row in rows:
            _, cand = _record_identifier_and_folder(row, source_cfg, scope)
            clashes.setdefault(cand, set()).add(str(row.get("sys_id") or ""))
    return clashes


def _download_source_types(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    scope: str,
    source_types: List[str],
    scope_root: Path,
    root: Path,
    max_per_type: int = DEFAULT_DOWNLOAD_PER_TYPE,
    page_size: int = DEFAULT_DOWNLOAD_PAGE_SIZE,
    only_active: bool = False,
    extra_query: Optional[Dict[str, str]] = None,
    query_override: Optional[Dict[str, str]] = None,
    skip_empty_source_retry: Optional[Set[str]] = None,
    incremental: bool = False,
    reconcile_deletions: bool = False,
    emit_per_type: bool = False,
    on_local_edits: str = LOCAL_EDITS_KEEP,
    subset: bool = False,
    clash_narrow: Optional[Dict[str, str]] = None,
    sweep_absent: bool = True,
) -> Dict[str, Any]:
    """Core download loop shared by all individual download tools.

    Args:
        extra_query: Per-source_type extra query clauses (e.g. {"acl": "scriptISNOTEMPTY"}).
        query_override: Per-source_type full query replacement (replaces sys_scope filter).
        skip_empty_source_retry: Source types whose blank source fields are valid and
            should not trigger per-record retry.
        incremental: Only fetch records the SERVER reports as moved since last sync —
            a per-record sys_mod_count/sys_updated_on comparison against each record's
            own anchor in _sync_meta.json, never a single max watermark. Disables the
            resume-skip so changed records overwrite stale local files.
        reconcile_deletions: Warn (no auto-delete) about records present locally but gone
            remotely, via a sys_id-only list query per family.
        on_local_edits: The user's answer for files carrying local edits — keep
            (default), clean or stash (see sync_anchor.reconcile_field).
        subset: The query was narrowed below the scope (sys_ids / tables / package).
            Folder names are then checked against the whole scope, so a record
            lands where a full download would put it (see _scope_name_clashes).
        sweep_absent: After a read proven complete, local records the query did
            not return are looked up by sys_id: gone from the server, their
            folder is removed when it holds only downloaded bodies (see
            _sweep_server_absent). Off for a sys_ids= refresh.

    Returns dict with keys: type_results, manifest_entries, warnings, total_files,
    deletion_candidates, held_local_edits, fetched_sys_ids.
    """
    max_per_type = _clamp_download_per_type(max_per_type)
    page_size = max(10, min(page_size, 100))
    extra_query = extra_query or {}
    skip_empty_source_retry = skip_empty_source_retry or set()

    type_results: Dict[str, Dict[str, Any]] = {}
    manifest_entries: List[Dict[str, Any]] = []
    warnings: List[str] = []
    deletion_candidates: Dict[str, List[str]] = {}
    total_files = 0
    # Paths whose local edits were held back — appended from worker threads
    # (list.append is atomic), sorted once at the end for stable output.
    held_local_edits: List[str] = []
    # sys_ids whose bodies came back, so a caller that asked for specific records
    # can name the ones that did not (never "downloaded" for a record never seen).
    fetched_sys_ids: List[str] = []

    # Tripped by the first worker that hits an unrecoverable auth failure, so
    # the remaining (queued) types bail immediately instead of each re-firing
    # the same doomed call against a dead session.
    auth_failure = threading.Event()

    def _process_one_type(source_type):
        # Per-type LOCAL accumulators. Threads never touch the shared outer
        # accumulators — each type's partial result is merged back in input
        # order after the parallel run, so output stays deterministic.
        type_results: Dict[str, Dict[str, Any]] = {}
        manifest_entries: List[Dict[str, Any]] = []
        warnings: List[str] = []
        deletion_candidates: Dict[str, List[str]] = {}
        total_files = 0

        # Fail-fast: a sibling type already proved auth is dead. Skip silently
        # (the originating type carries the actionable error) — no 401 bomb.
        if auth_failure.is_set():
            type_results[source_type] = {"count": 0, "skipped": "auth_failure_abort"}
            return type_results, manifest_entries, warnings, deletion_candidates, total_files

        if source_type not in SOURCE_CONFIG:
            warnings.append(f"Unknown source type: {source_type}")
            return type_results, manifest_entries, warnings, deletion_candidates, total_files

        source_cfg = SOURCE_CONFIG[source_type]
        table = source_cfg["table"]
        type_dir = scope_root / table

        all_fields = list(source_cfg["summary_fields"]) + list(source_cfg["source_fields"])
        # sys_mod_count: the live-authority drift anchor recorded in _sync_meta so the
        # FIRST diff/push after download already decides "did the server move" by the
        # server's own monotonic counter, not a local snapshot (see sync_tools).
        if "sys_mod_count" not in all_fields:
            all_fields.append("sys_mod_count")
        is_config = bool(source_cfg.get("config_record"))
        # A configuration record is read WHOLE (no sysparm_fields): its values are
        # the content, and a hand-kept field list is one more list to drift from
        # the table. References come back as bare sys_ids (exclude_reference_link).
        body_fields = "" if is_config else ",".join(all_fields)
        restrict_source_page_size = (
            bool(source_cfg["source_fields"]) and source_type not in skip_empty_source_retry
        )
        effective_page_size = min(page_size, 10) if restrict_source_page_size else page_size
        if is_config and not source_cfg["source_fields"]:
            effective_page_size = 100

        # Build base query filters (class, active, extra)
        base_filters: List[str] = _class_exclusion_filters(source_cfg)
        if only_active and table in _ACTIVE_SUPPORTED_TABLES:
            base_filters.append("active=true")
        if source_type in extra_query:
            base_filters.append(extra_query[source_type])

        scope_clause = _scope_clause(source_cfg, scope)
        if query_override and source_type in query_override:
            parts = [query_override[source_type]] + base_filters
        elif scope_clause is None:
            # No scope column (sys_choice): the caller's filter IS the query.
            # Refuse rather than read the whole table: a type with no filter at
            # all would be every row on the instance.
            if not base_filters:
                warnings.append(
                    f"{source_type}: {table} has no scope column, so it is read only "
                    "under a tables= filter — skipped."
                )
                type_results[source_type] = {"count": 0, "skipped": "needs_tables_filter"}
                return type_results, manifest_entries, warnings, deletion_candidates, total_files
            parts = base_filters
        else:
            parts = [scope_clause] + base_filters
        query = "^".join(parts)

        if query_override and source_type in query_override:
            recon_query = query_override[source_type]
        elif scope_clause is None:
            recon_query = query
        else:
            recon_query = scope_clause

        # Incremental is REMOTE-FIRST: read the server's ledger for this family
        # (sys_id + stamps, no bodies) and let each record's own anchor decide
        # whether its body is worth fetching. The old gate asked the server for
        # `sys_updated_on >= max(local anchors)`, so a record whose anchor had
        # lagged (conflict / kept local edits / legacy tree / deleted folder) sat
        # below a MAX its siblings had already pushed up, and the query simply
        # never returned it — the download said "0 changed" and meant it, while
        # the local copy stayed stale forever. See download_map.stale_sys_ids.
        ledger: List[Dict[str, Any]] = []
        ledger_query = query if incremental else recon_query
        if incremental or reconcile_deletions:
            try:
                ledger = sn_query_all(
                    config,
                    auth_manager,
                    table=table,
                    query=ledger_query,
                    fields="sys_id,sys_updated_on,sys_mod_count",
                    page_size=page_size,
                    max_records=max_per_type,
                    display_value=False,
                    fail_silently=True,
                    # Serial paging: types already fan out under the
                    # _DOWNLOAD_MAX_WORKERS cap, so this worker must not
                    # also borrow the shared page pool (would stack >cap).
                    parallel=False,
                )
            except Exception as exc:  # ledger is an optimizer, never a blocker
                warnings.append(f"{source_type}: change ledger read failed — {exc}")
                ledger = []
            # A truncated ledger is worse than no ledger: the records past the cap
            # are invisible to it, so it would report them as up to date. Say so
            # LOUDLY — a list that silently drops entries makes every verdict
            # downstream worthless.
            if len(ledger) >= max_per_type:
                warnings.append(
                    f"{source_type}: INCOMPLETE CHANGE LIST — the change ledger hit the "
                    f"max_records_per_type cap ({max_per_type}), so records beyond it were "
                    f"NOT checked for changes and may be stale on disk. Re-run with a higher "
                    f"max_records_per_type."
                )

        # Which records to pull bodies for. Empty ledger under incremental =>
        # the probe told us nothing, so fall back to the full query: over-fetching
        # is recoverable, silently skipping a changed record is not.
        id_chunks: Optional[List[List[str]]] = None
        nothing_stale = False
        if incremental and ledger:
            stale = stale_sys_ids(type_dir / "_sync_meta.json", ledger, record_root=type_dir)
            # Proven, not assumed: every record the server currently holds matches
            # its own anchor. Reconcile still runs below — "nothing changed" and
            # "nothing was deleted" are different questions.
            nothing_stale = not stale
            id_chunks = _chunked(sorted(stale), _INCREMENTAL_ID_CHUNK) if stale else []

        # Deletion reconcile (warn-only): records present locally but gone remotely.
        if reconcile_deletions:
            local_ids = map_sys_ids(type_dir / "_map.json")
            if local_ids:
                try:
                    # The ledger already read this family. Reuse it when it was
                    # taken over the same record set; re-read only when the
                    # download filters (active / extra query) narrowed it, since
                    # a filtered-out record is not a deleted one.
                    if ledger and ledger_query == recon_query:
                        recon_rows: List[Dict[str, Any]] = ledger
                    else:
                        recon_rows = sn_query_all(
                            config,
                            auth_manager,
                            table=table,
                            query=recon_query,
                            fields="sys_id",
                            page_size=page_size,
                            max_records=max_per_type,
                            display_value=False,
                            fail_silently=True,
                            parallel=False,
                        )
                    remote_ids = {str(r.get("sys_id") or "") for r in recon_rows if r.get("sys_id")}
                    gone = sorted(local_ids - remote_ids)
                    if gone:
                        deletion_candidates[source_type] = gone
                        warnings.append(
                            f"{source_type}: reconcile — {len(gone)} local record(s) no longer "
                            "exist remotely (deletion candidates, not removed): "
                            + ", ".join(gone[:20])
                        )
                except Exception as exc:  # reconcile is best-effort, never fatal
                    warnings.append(f"{source_type}: reconcile check failed — {exc}")

        if nothing_stale:
            dl_record = _write_download_record(
                config,
                auth_manager,
                type_dir,
                source_type=source_type,
                table=table,
                query=query,
                read=len(ledger),
                capped=len(ledger) >= max_per_type,
                incremental=True,
                subset=subset,
                warnings=warnings,
            )
            type_results[source_type] = {
                "count": 0,
                "up_to_date": len(ledger),
                "server_total": dl_record["server_total"],
                "complete": dl_record["complete"],
            }
            if sweep_absent:
                _sweep_server_absent(
                    config,
                    auth_manager,
                    type_dir,
                    source_type=source_type,
                    source_cfg=source_cfg,
                    server_ids={str(r.get("sys_id") or "") for r in ledger},
                    complete=bool(dl_record["complete"]),
                    subset=subset,
                    warnings=warnings,
                    deletion_candidates=deletion_candidates,
                )
            return type_results, manifest_entries, warnings, deletion_candidates, total_files

        _last_exc: Optional[Exception] = None
        records: List[Dict[str, Any]] = []
        # One body query, or one per sys_id chunk when the ledger narrowed the set.
        # `is not None`, not truthiness: an empty chunk list means "the ledger
        # answered and nothing is stale", which is handled above — it must never
        # silently widen back into a full-scope fetch.
        body_queries = (
            [f"sys_idIN{','.join(chunk)}" for chunk in id_chunks]
            if id_chunks is not None
            else [query]
        )
        try:
            for body_query in body_queries:
                remaining = max_per_type - len(records)
                if remaining <= 0:
                    break
                records.extend(
                    sn_query_all_with_retry(
                        config,
                        auth_manager,
                        table=table,
                        query=body_query,
                        fields=body_fields,
                        page_size=effective_page_size,
                        max_records=remaining,
                        display_value=False,
                        # Serial paging — see reconcile call above. Per-type workers
                        # run under the cap; the shared page pool stays unused here.
                        parallel=False,
                        # Module-local reference so test patches on this module apply.
                        query_all_fn=sn_query_all,
                    )
                )
        except Exception as exc:
            _last_exc = exc
        if _last_exc is not None:
            logger.error("Failed to download %s: %s", source_type, _last_exc)
            # Auth failure → trip the shared flag so queued types abort instead
            # of re-firing. Re-auth already failed (or would); retrying is just
            # a 401 bomb. The error message stays actionable ("re-login needed").
            if _is_auth_failure(_last_exc):
                auth_failure.set()
                warnings.append(
                    f"{source_type}: auth failed — {_last_exc}. Download aborted; "
                    "remaining source types skipped. Re-authenticate and retry."
                )
            else:
                warnings.append(f"{source_type}: fetch failed — {_last_exc}")
            type_results[source_type] = {"count": 0, "error": str(_last_exc)}
            return type_results, manifest_entries, warnings, deletion_candidates, total_files

        # Dot-walked values a whole-record read cannot return (the parent's table
        # for a form element). Read once more under the same queries, sys_id +
        # those fields only. A failed read is named and leaves the value blank
        # with `<field>_known: false` — never a blank that reads as "none".
        extras_known = True
        if is_config and source_cfg.get("extra_fields") and records:
            extra_by_id: Dict[str, Dict[str, Any]] = {}
            try:
                for body_query in body_queries:
                    for row in sn_query_all(
                        config,
                        auth_manager,
                        table=table,
                        query=body_query,
                        fields=",".join(["sys_id", *source_cfg["extra_fields"]]),
                        page_size=100,
                        max_records=max_per_type,
                        display_value=False,
                        fail_silently=False,
                        parallel=False,
                    ):
                        extra_by_id[str(row.get("sys_id") or "")] = row
            except Exception as exc:  # noqa: BLE001 - reported, never silent
                extras_known = False
                warnings.append(
                    f"{source_type}: could not read {source_cfg['extra_fields']} ({exc}) — "
                    "those values are blank and marked unknown in _metadata.json."
                )
            for rec in records:
                row = extra_by_id.get(str(rec.get("sys_id") or ""), {})
                for field in source_cfg["extra_fields"]:
                    rec[field] = row.get(field, "")

        # Incremental: the ledger is the full read of the query; the body fetch
        # only covered the stale part of it.
        covered = len(ledger) if id_chunks is not None else len(records)
        dl_record = _write_download_record(
            config,
            auth_manager,
            type_dir,
            source_type=source_type,
            table=table,
            query=query,
            read=covered,
            capped=covered >= max_per_type,
            incremental=id_chunks is not None,
            subset=subset,
            warnings=warnings,
        )

        if id_chunks is not None:
            served_ids = {str(r.get("sys_id") or "") for r in ledger}
        else:
            served_ids = {str(r.get("sys_id") or "") for r in records}

        if not records:
            type_results[source_type] = {
                "count": 0,
                "server_total": dl_record["server_total"],
                "complete": dl_record["complete"],
            }
            if sweep_absent:
                _sweep_server_absent(
                    config,
                    auth_manager,
                    type_dir,
                    source_type=source_type,
                    source_cfg=source_cfg,
                    server_ids=served_ids,
                    complete=bool(dl_record["complete"]),
                    subset=subset,
                    warnings=warnings,
                    deletion_candidates=deletion_candidates,
                )
            return type_results, manifest_entries, warnings, deletion_candidates, total_files

        # Completeness guard: sn_query_all returns exactly `max_per_type` rows
        # only when the scope holds at least that many, so hitting the cap means
        # records were almost certainly left behind. Surface it loudly — a silent
        # cap makes an incomplete download look complete. Zero extra API cost.
        capped = len(records) >= max_per_type
        if capped:
            warnings.append(
                f"{source_type}: INCOMPLETE — fetched {len(records)} records, which equals the "
                f"max_records_per_type cap ({max_per_type}). The scope likely has more that were "
                f"NOT downloaded. Re-run with a higher max_records_per_type to capture everything."
            )

        # Gates that live in a related table, resolved once for the whole family
        # (chunked IN queries, not one call per record) before anything is
        # written. field_key -> (value_by_parent_sys_id, complete).
        related_values: Dict[str, Tuple[Dict[str, str], bool]] = {}
        for _key, _spec in (source_cfg.get("related_fields") or {}).items():
            related_values[_key] = _resolve_related_values(
                config,
                auth_manager,
                spec=_spec,
                sys_ids=[str(r.get("sys_id") or "") for r in records if r.get("sys_id")],
                source_type=source_type,
                field_key=_key,
                warnings=warnings,
            )

        type_dir = scope_root / table
        name_map: Dict[str, str] = {}
        sync_meta: SyncMeta = {}
        # Collision net: two records mapping to one folder means one body + sys_id
        # silently overwrites the other (the download looks complete but is
        # scrambled). folder_qualifier_field prevents this for tables whose name is
        # unique only within a parent (scripted_rest, business_rule,
        # email_notification); the pre-pass below catches any OTHER table where a
        # name still isn't unique, and every record is written — never dropped.
        #
        # Suffixing must not depend on iteration order: if the "loser" of a pair
        # took the suffix, a reordered result set would flip which folder gets it
        # and churn the tree on every download. So a duplicate name suffixes ALL
        # of its members, making the folder a pure function of the record.
        #
        # Keyed by folder_key, not the raw name: on a case-insensitive disk
        # (macOS, Windows) 'Request_Completed' and 'Request_completed' are one
        # folder, so a raw-string check let one record's files overwrite the
        # other's while each kept its own anchor.
        dup_sys_ids: Dict[str, Set[str]] = {}
        for record in records:
            _, cand = _record_identifier_and_folder(record, source_cfg, scope)
            dup_sys_ids.setdefault(folder_key(cand), set()).add(str(record.get("sys_id") or ""))
            fetched_sys_ids.append(str(record.get("sys_id") or ""))
        if subset:
            # A narrowed set cannot see the namesakes it left out, so on its own it
            # would leave unsuffixed a folder a full download suffixes — the same
            # record in two folders with two anchors. Ask the scope instead; a
            # read that fails writes nothing rather than guessing a folder.
            try:
                for cand, ids in _scope_name_clashes(
                    config,
                    auth_manager,
                    source_cfg,
                    scope,
                    records,
                    page_size,
                    narrow=(clash_narrow or {}).get(source_type),
                ).items():
                    dup_sys_ids.setdefault(folder_key(cand), set()).update(ids)
            except Exception as exc:
                warnings.append(
                    f"{source_type}: could not check folder names against the whole scope "
                    f"({exc}) — nothing written for this type, since a folder chosen "
                    "without that check can differ from a full download's. Retry."
                )
                type_results[source_type] = {"count": 0, "error": f"name check failed: {exc}"}
                return type_results, manifest_entries, warnings, deletion_candidates, total_files
        ambiguous = {n for n, ids in dup_sys_ids.items() if len(ids) > 1}
        suffixed: List[str] = []
        seen_safe_names: Dict[str, str] = {}
        # Prior on-disk watermarks. Used by the resume-skip branch to preserve a
        # record's existing sys_updated_on (never bump a skipped record to the
        # current remote value) and to flag local copies that went stale.
        prior_meta = read_download_map(type_dir / "_sync_meta.json")
        stale_skipped: List[Dict[str, str]] = []
        # Records whose resume-skip preserved existing files but had to backfill
        # one or more source-field files a prior download left missing.
        backfilled_records: List[str] = []
        # 3-way outcomes (baseline-aware): clean local files the server had
        # updated (auto-refreshed) and true conflicts (local edits AND server
        # moved — kept local, server copy saved as a .remote sidecar).
        refreshed_records: List[str] = []
        conflict_records: List[Dict[str, str]] = []
        type_file_count = 0
        retry_records: List[tuple] = []

        for record in records:
            sys_id = str(record.get("sys_id") or "")
            name, safe_name = _record_identifier_and_folder(record, source_cfg, scope)

            if folder_key(safe_name) in ambiguous:
                safe_name = f"{safe_name}.{sys_id[:8]}"
                if is_config:
                    # Expected on configuration rows (duplicate choices, a field
                    # split across a section): one line per type, not per row.
                    suffixed.append(safe_name)
                else:
                    warnings.append(
                        f"{source_type}: '{name}' is not unique in this scope; wrote it to "
                        f"folder '{safe_name}' (sys_id-suffixed). Consider a "
                        f"folder_qualifier_field for {table} to give it a readable folder."
                    )
            prior_sys_id = seen_safe_names.get(folder_key(safe_name))
            if prior_sys_id and prior_sys_id != sys_id:
                # Unreachable short of an 8-hex-prefix clash. Suffix the full sys_id
                # rather than drop the record: uniqueness is guaranteed by sys_id.
                safe_name = f"{safe_name}.{sys_id}"
                warnings.append(
                    f"{source_type}: COLLISION — '{name}' (sys_id={sys_id}) still collided with "
                    f"sys_id={prior_sys_id}; wrote it to folder '{safe_name}'."
                )
            seen_safe_names[folder_key(safe_name)] = sys_id

            # 'source_table' is the table this record LIVES IN. It duplicates
            # 'table' because 'table' is not safe to read back: several types
            # (client_script, ui_action) carry a summary field literally named
            # 'table' holding the table they TARGET, and the loop below overwrites
            # the key with it. The pusher resolves a record's identity from
            # 'source_table', which no summary field can shadow.
            metadata: Dict[str, Any] = {
                "source_type": source_type,
                "table": table,
                "source_table": table,
                "sys_id": sys_id,
            }
            if is_config:
                metadata = _config_metadata(record, source_cfg, metadata)
                if not extras_known:
                    for field in source_cfg.get("extra_fields") or []:
                        metadata[f"{field}_known"] = "false"
            else:
                for sf in source_cfg["summary_fields"]:
                    val = record.get(sf)
                    if val is not None:
                        metadata[sf] = str(val) if not isinstance(val, str) else val

            # Related-table gates. `<key>_known` travels WITH the value because a
            # blank one has two meanings: this record requires none, or the read
            # that would have told us did not complete. Written even when blank,
            # so a reader is never left inferring the reassuring one.
            for _key, (_by_parent, _complete) in related_values.items():
                value = _by_parent.get(sys_id, "")
                if value:
                    metadata[_key] = value
                elif _complete:
                    metadata[_key] = ""
                metadata[f"{_key}_known"] = "true" if _complete else "false"

            record_dir = type_dir / safe_name
            sweep_legacy_baseline(record_dir)  # self-tidy any pre-anchor _baseline/

            # A record already on disk is reconciled PER FIELD against the batch
            # content in hand (no extra API call) using the recorded content-sha
            # anchor as the common ancestor (utils/sync_anchor.py):
            #   - untouched local + server moved  -> auto-refreshed
            #   - your edits + server unmoved     -> kept
            #   - your edits + server moved       -> kept, server copy saved as
            #     a <field>.remote sidecar (never a silent overwrite/loss)
            # Legacy trees (no _baseline/) keep the historical behavior: preserve
            # under resume, overwrite under incremental. Missing field files
            # (interrupted prior download) are backfilled from batch content, or
            # one targeted fetch when the batch body came back blank.
            if source_cfg["source_fields"]:
                field_paths = {
                    sf: record_dir / f"{sf}{_FIELD_EXTENSIONS.get(sf, '.txt')}"
                    for sf in source_cfg["source_fields"]
                }
                present = {sf for sf, p in field_paths.items() if p.exists()}
                if present:
                    name_map[safe_name] = sys_id
                    actions: Dict[str, str] = {}
                    # field -> the anchor sha reconcile says is safe to record.
                    reconciled_shas: Dict[str, str] = {}
                    backfilled = 0
                    still_missing: List[str] = []
                    remote_updated = str(record.get("sys_updated_on") or "")
                    prior_entry = prior_meta.get(safe_name, {})
                    prior_updated = str(prior_entry.get("sys_updated_on") or "")
                    prior_field_shas = prior_entry.get("field_shas", {}) or {}
                    remote_moved = bool(
                        prior_updated and remote_updated and remote_updated > prior_updated
                    )
                    for sf in source_cfg["source_fields"]:
                        content = record.get(sf)
                        content_str = content if isinstance(content, str) else ""
                        if sf in present:
                            if (
                                not content_str.strip()
                                and sys_id
                                and (incremental or remote_moved)
                                and prior_field_shas.get(sf)
                            ):
                                # The record changed on the server but the bulk
                                # body came back blank (spurious on some
                                # instances) — fetch the real body once so the
                                # reconcile decision sees actual content. Bounded to
                                # records whose watermark actually moved.
                                content_str = _fetch_record_fields(
                                    config,
                                    auth_manager,
                                    table,
                                    sys_id,
                                    [sf],
                                    source_type,
                                    name,
                                    warnings,
                                ).get(sf, "")
                            # Keep the sha reconcile hands back, not just the
                            # outcome. It is the anchor the caller "may always
                            # write back safely" (sync_anchor.reconcile_field) —
                            # discarding it is what left mixed-outcome records
                            # with no field_shas at all, and an unanchored record
                            # is one the push gate cannot judge.
                            actions[sf], reconciled_shas[sf] = reconcile_field(
                                field_paths[sf],
                                content_str,
                                prior_field_shas.get(sf, ""),
                                legacy_overwrite=incremental,
                                blank_remote_is_unknown=True,
                                known_shas=(prior_entry.get("field_sha_history") or {}).get(sf)
                                or (),
                                on_local_edits=on_local_edits,
                            )
                            if actions[sf] in HELD_OUTCOMES:
                                held_local_edits.append(str(field_paths[sf]))
                        elif content_str.strip():
                            _dl_write_file(field_paths[sf], content_str)
                            backfilled += 1
                        else:
                            still_missing.append(sf)
                    # still_missing holds ONLY fields the batch returned blank for
                    # (a non-blank body was written by the branch above), so the
                    # question here is whether that blank is real or spurious.
                    # Most optional fields — a BR with no filter_condition, a UI
                    # action with no Workspace script — are blank on purpose and
                    # forever, and re-asking per record turns "add one field to a
                    # family" into one extra HTTP call per record on EVERY
                    # download. The evidence that a blank is suspicious is that
                    # content used to be there: an anchor sha for that field. An
                    # unanchored record (legacy tree, first reconcile) has no such
                    # evidence either way, so it still pays for the round trip —
                    # over-fetch where we cannot tell, never where we can.
                    suspect_missing = [
                        sf
                        for sf in still_missing
                        if not prior_field_shas or prior_field_shas.get(sf)
                    ]
                    if suspect_missing and sys_id:
                        backfilled += _retry_empty_source(
                            config,
                            auth_manager,
                            table,
                            suspect_missing,
                            source_type,
                            (sys_id, safe_name, record_dir),
                            warnings,
                        )
                    if backfilled:
                        backfilled_records.append(name)

                    refreshed = [sf for sf, a in actions.items() if a == REFRESHED]
                    conflicted = [sf for sf, a in actions.items() if a == CONFLICT_MIRRORED]
                    if refreshed:
                        refreshed_records.append(name)
                    if conflicted:
                        conflict_records.append(
                            {
                                "name": name,
                                "sys_id": sys_id,
                                "fields": ", ".join(sorted(conflicted)),
                                "remote_sys_updated_on": remote_updated,
                                "remote_sys_updated_by": str(record.get("sys_updated_by") or ""),
                            }
                        )

                    if all(a in IN_SYNC_OUTCOMES for a in actions.values()):
                        # Every on-disk field provably equals the current remote
                        # body -> safe to bump the watermark and refresh metadata.
                        _dl_write_json(record_dir / "_metadata.json", metadata)
                        sync_meta[safe_name] = {
                            "sys_id": sys_id,
                            "name": name,
                            "sys_updated_on": remote_updated,
                            "sys_updated_by": str(record.get("sys_updated_by") or ""),
                            "sys_mod_count": str(record.get("sys_mod_count") or ""),
                            "field_shas": _record_field_shas(
                                record_dir, source_cfg["source_fields"]
                            ),
                            # Stamped AFTER this record's files are written.
                            # A single timestamp taken before the loop predates
                            # every file it claims to describe, which made a
                            # freshly downloaded tree read as locally edited.
                            "downloaded_at": datetime.now(timezone.utc).isoformat(),
                        }
                        manifest_entries.append(
                            {
                                "source_type": source_type,
                                "table": table,
                                "sys_id": sys_id,
                                "name": name,
                                "path": str(record_dir.relative_to(root)),
                            }
                        )
                    else:
                        # Watermark rule: some local file may be older than (or
                        # divergent from) the remote — DON'T bump. merge_map_file
                        # keeps the prior entry so a later push flags the conflict.
                        # Timestamp-based stale evidence covers the cases where
                        # content couldn't be compared (legacy tree, blank body).
                        if any(a in (LEGACY_KEPT, BLANK_REMOTE_KEPT) for a in actions.values()):
                            if remote_moved:
                                stale_skipped.append(
                                    {
                                        "name": name,
                                        "sys_id": sys_id,
                                        "local_sys_updated_on": prior_updated,
                                        "remote_sys_updated_on": remote_updated,
                                    }
                                )
                        # Anchor what we CAN prove, WITHOUT bumping the watermark.
                        # A record that never earns a field_shas entry stays
                        # unverifiable forever — and the push gate refuses an
                        # unverifiable copy rather than guess. Recording the shas
                        # reconcile vouched for lets a legacy/partially-conflicted
                        # tree anchor itself field by field across downloads,
                        # instead of needing the folder deleted to recover.
                        proven = {sf: sha for sf, sha in reconciled_shas.items() if sha}
                        if proven:
                            merged_shas = dict(prior_field_shas)
                            merged_shas.update(proven)
                            sync_meta[safe_name] = {
                                **prior_entry,
                                "sys_id": sys_id,
                                "name": name,
                                # Deliberately the PRIOR stamps: only the content
                                # anchor advanced, the record is not in sync.
                                "sys_updated_on": prior_updated,
                                "sys_mod_count": str(prior_entry.get("sys_mod_count") or ""),
                                "field_shas": merged_shas,
                            }
                    type_file_count += len(present) + backfilled
                    continue

            _dl_write_json(record_dir / "_metadata.json", metadata)

            # Write source from batch response
            has_source = False
            for source_field in source_cfg["source_fields"]:
                content = record.get(source_field)
                if not content or not isinstance(content, str) or not content.strip():
                    continue
                has_source = True
                ext = _FIELD_EXTENSIONS.get(source_field, ".txt")
                fpath = record_dir / f"{source_field}{ext}"
                _dl_write_file(fpath, content)
                type_file_count += 1

            # Queue for individual retry if batch returned empty source
            if (
                not has_source
                and sys_id
                and source_cfg["source_fields"]
                and source_type not in skip_empty_source_retry
            ):
                retry_records.append((sys_id, safe_name, record_dir))

            name_map[safe_name] = sys_id
            sync_meta[safe_name] = {
                "sys_id": sys_id,
                "name": name,
                "sys_updated_on": str(record.get("sys_updated_on") or ""),
                # Named anchor: WHO owned the record at download. Free —
                # sys_updated_by is already in every family's summary_fields. Lets
                # a later push/diff say "you downloaded when X owned it".
                "sys_updated_by": str(record.get("sys_updated_by") or ""),
                # Live-authority drift anchor: the server's monotonic counter at
                # download, so the next diff/push judges movement by fact, not a
                # possibly-stale local snapshot (see sync_tools._assess_server_drift).
                "sys_mod_count": str(record.get("sys_mod_count") or ""),
                # Offline edit anchor: per-field content sha so a later diff can
                # attribute yours/theirs with no network and no frozen snapshot.
                "field_shas": _record_field_shas(record_dir, source_cfg["source_fields"]),
                # After this record's writes — see the note above.
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
            }
            manifest_entries.append(
                {
                    "source_type": source_type,
                    "table": table,
                    "sys_id": sys_id,
                    "name": name,
                    "path": str(record_dir.relative_to(root)),
                }
            )

        # Serial retry: the concurrency budget is already spent fanning out
        # source types, so empty-source records are re-fetched serially here.
        # Keeps total in-flight API calls at the cap instead of workers × types.
        if retry_records:
            _src_fields = list(source_cfg["source_fields"])
            for rec in retry_records:
                type_file_count += _retry_empty_source(
                    config, auth_manager, table, _src_fields, source_type, rec, warnings
                )
            # Retry wrote the source AFTER the per-record meta was built, so the
            # field-sha anchor computed then was empty — backfill it from the files
            # now on disk (the anchor must match exactly what the next diff reads).
            for _sid, safe_name, record_dir in retry_records:
                if safe_name in sync_meta:
                    sync_meta[safe_name]["field_shas"] = _record_field_shas(record_dir, _src_fields)

        if suffixed:
            warnings.append(
                f"{source_type}: {len(suffixed)} record(s) share a key with another and were "
                f"written to sys_id-suffixed folders, e.g. {', '.join(suffixed[:3])}."
            )
        if is_config:
            # The record's anchor: one sha over the file that IS its content, so
            # an incremental read can tell a copy on disk from a claim about one
            # (sync_anchor.anchor_matches_disk).
            for safe_name, entry in sync_meta.items():
                entry["metadata_sha"] = metadata_file_sha(type_dir / safe_name)

        # A record written under a new key (its name now clashes, or clashed
        # only by case before) leaves its old entries behind as a second claim
        # on the same sys_id, describing a folder it no longer lives in.
        moved_keys = _moved_record_keys(type_dir, name_map)
        merge_map_file(
            type_dir / "_map.json",
            name_map,
            writer=_dl_write_json,
            label=f"source_{source_type}",
            drop_keys=moved_keys,
        )
        merged_meta = merge_map_file(
            type_dir / "_sync_meta.json",
            sync_meta,
            writer=_dl_write_json,
            label=f"source_{source_type}_sync_meta",
            drop_keys=moved_keys,
        )
        # Untracked record folders: a record that moved (namesake, case-only
        # pair) leaves one, and so does every earlier run that moved one — the
        # map no longer names those, so they are found on disk by their
        # _metadata.json, not by this run's moves.
        live_folders = {folder_key(k) for k in merged_meta}
        tracked_ids = {
            str(e.get("sys_id") or "") for e in merged_meta.values() if isinstance(e, dict)
        }
        left_behind: Dict[str, str] = {}
        for meta_file in sorted(type_dir.rglob("_metadata.json")):
            rel = meta_file.parent.relative_to(type_dir)
            if not rel.parts or any(p.startswith(("_", ".")) for p in rel.parts):
                continue
            key = rel.as_posix()
            if folder_key(key) in live_folders:
                continue
            try:
                left_behind[key] = str(
                    json.loads(meta_file.read_text(encoding="utf-8")).get("sys_id") or ""
                )
            except (OSError, ValueError, AttributeError):
                left_behind[key] = ""
        # This run's moves, whose folder may carry no _metadata.json.
        for key in sorted(moved_keys):
            prior = prior_meta.get(key)
            if (
                folder_key(key) not in live_folders
                and (type_dir / key).is_dir()
                and not any(folder_key(k) == folder_key(key) for k in left_behind)
                and isinstance(prior, dict)
            ):
                left_behind[key] = str(prior.get("sys_id") or "")
        kept_behind: List[str] = []
        removed_behind: List[str] = []
        for old_key, old_sys_id in left_behind.items():
            if old_sys_id not in tracked_ids:
                kept_behind.append(
                    f"{old_key} (its record is in no download here — deleted on the server, "
                    "or outside this download's scope)"
                )
                continue
            reason = _old_folder_keep_reason(
                type_dir,
                old_key,
                old_sys_id,
                [prior_meta.get(k) for k in moved_keys if folder_key(k) == folder_key(old_key)],
                merged_meta,
                source_cfg,
            )
            if reason:
                kept_behind.append(f"{old_key} ({reason})")
                continue
            try:
                shutil.rmtree(type_dir / old_key)
                removed_behind.append(old_key)
            except OSError as exc:
                kept_behind.append(f"{old_key} (could not remove: {exc})")
        if removed_behind:
            warnings.append(
                f"{source_type}: removed {len(removed_behind)} untracked old folder(s) of records "
                "that now live in another folder; every file in them matched a downloaded "
                "copy: " + ", ".join(removed_behind[:10])
            )
        if kept_behind:
            warnings.append(
                f"{source_type}: {len(kept_behind)} untracked old folder(s) were KEPT — each "
                "holds something no download here accounts for. Copy what you need, then "
                "remove: " + ", ".join(kept_behind[:10])
            )
        if sweep_absent:
            _sweep_server_absent(
                config,
                auth_manager,
                type_dir,
                source_type=source_type,
                source_cfg=source_cfg,
                server_ids=served_ids,
                complete=bool(dl_record["complete"]),
                subset=subset,
                warnings=warnings,
                deletion_candidates=deletion_candidates,
            )
        if conflict_records:
            details = "; ".join(
                f"{c['name']} [{c['fields']}] (server edited by {c['remote_sys_updated_by'] or '?'}"
                f" at {c['remote_sys_updated_on'] or '?'})"
                for c in conflict_records[:10]
            )
            more = "" if len(conflict_records) <= 10 else f" (+{len(conflict_records) - 10} more)"
            warnings.append(
                f"{source_type}: CONFLICT — {len(conflict_records)} record(s) have BOTH your local "
                f"edits and newer server changes. Your files were kept; the server's version was "
                f"saved next to each as '<field>.remote.<ext>'. Merge, then push (or delete the "
                f"sidecar to discard the server's change): {details}{more}"
            )
        if refreshed_records:
            names = ", ".join(refreshed_records[:10])
            more = "" if len(refreshed_records) <= 10 else f" (+{len(refreshed_records) - 10} more)"
            warnings.append(
                f"{source_type}: auto-refreshed {len(refreshed_records)} local record(s) you had "
                f"not edited but the server had updated: {names}{more}"
            )
        if stale_skipped:
            names = ", ".join(s["name"] for s in stale_skipped[:10])
            more = "" if len(stale_skipped) <= 10 else f" (+{len(stale_skipped) - 10} more)"
            warnings.append(
                f"{source_type}: {len(stale_skipped)} local file(s) are OLDER than the server — "
                f"the remote changed after your download, but resume kept your local copy (no "
                f"baseline snapshot exists to tell your edits from stale content). Nothing was "
                f"overwritten; the sync watermark was preserved, so a push will flag the conflict. "
                f"Re-download with incremental=true to pull the server's version: {names}{more}"
            )

        if backfilled_records:
            names = ", ".join(backfilled_records[:10])
            more = (
                "" if len(backfilled_records) <= 10 else f" (+{len(backfilled_records) - 10} more)"
            )
            warnings.append(
                f"{source_type}: backfilled missing source file(s) for "
                f"{len(backfilled_records)} record(s) a prior download left incomplete "
                f"(existing files untouched): {names}{more}"
            )

        type_results[source_type] = {
            "count": len(records),
            "files": type_file_count,
            "path": str(type_dir.relative_to(root)),
            # Machine-readable completeness flag so any analysis built on this
            # tree can refuse/flag instead of trusting a truncated source.
            "capped": capped,
            "server_total": dl_record["server_total"],
            "complete": dl_record["complete"],
        }
        if backfilled_records:
            # Disk-truth signal: records whose missing field files were just
            # filled in (= a prior "success" had not actually written them).
            type_results[source_type]["backfilled"] = len(backfilled_records)
        total_files += type_file_count
        return type_results, manifest_entries, warnings, deletion_candidates, total_files

    # Fan out source types under the concurrency cap. They are independent
    # (own query, own scope_root/<table> dir — verified no two types share a
    # table), so the only shared state is the merged result, combined below in
    # input order for deterministic output. pool.map preserves that order.
    # submit + as_completed (not pool.map) so each finished type can stream a
    # progress tick as it lands; results are reassembled in input order below so
    # output stays deterministic regardless of completion order. emit_per_type is
    # set ONLY by standalone download_server_sources — download_app_sources owns
    # its own per-STAGE counter (_run_stage), and mixing a per-type counter that
    # restarts at 1 each group call would make progress non-monotonic there. emit
    # runs in the orchestrator thread, where the progress contextvar is live
    # (worker threads don't inherit it); it's a no-op without a whitelisted token.
    total_types = len(source_types)
    results_by_type: Dict[str, tuple] = {}
    with ThreadPoolExecutor(max_workers=_DOWNLOAD_MAX_WORKERS) as pool:
        process_one_type = carry_call_scope(_process_one_type)
        future_to_type = {pool.submit(process_one_type, st): st for st in source_types}
        done = 0
        for fut in as_completed(future_to_type):
            st = future_to_type[fut]
            results_by_type[st] = fut.result()
            done += 1
            if emit_per_type:
                emit_progress(done, total_types, f"downloaded: {st}")
    per_type_results = [results_by_type[st] for st in source_types]

    for tr, me, wn, dc, fc in per_type_results:
        type_results.update(tr)
        manifest_entries.extend(me)
        warnings.extend(wn)
        deletion_candidates.update(dc)
        total_files += fc

    return {
        "type_results": type_results,
        "manifest_entries": manifest_entries,
        "warnings": warnings,
        "total_files": total_files,
        "deletion_candidates": deletion_candidates,
        "held_local_edits": sorted(held_local_edits),
        "fetched_sys_ids": fetched_sys_ids,
    }


def _rerun_for(config: ServerConfig, tool: str, params: BaseModel) -> str:
    """This call again for the held-edits question — see sync_anchor.rerun_call."""
    from servicenow_mcp.tools.sync_tools import _alias_for_instance_url

    return rerun_call(
        tool, params.model_dump(exclude_defaults=True), _alias_for_instance_url(config.instance_url)
    )


def _build_download_result(
    scope: str,
    scope_root: Path,
    dl: Dict[str, Any],
    elapsed_ms: int,
    tool_name: str,
    scope_resolution: Optional[str] = None,
    rerun: str = "",
) -> Dict[str, Any]:
    """Build a standard return dict from _download_source_types output.

    ``rerun``: the caller's own call (sync_anchor.rerun_call) for the held-edits
    question; without it the question carries no ready calls."""
    result: Dict[str, Any] = {
        "success": True,
        "tool": tool_name,
        "scope": scope,
        "output_root": str(scope_root),
        "duration_ms": elapsed_ms,
        "source_types": dl["type_results"],
        "total_records": sum(r.get("count", 0) for r in dl["type_results"].values()),
        "total_files": dl["total_files"],
        "safety_notice": (
            "All source files written to disk in full — no truncation. "
            "Only this summary is returned to the conversation context."
        ),
    }
    # The scope the download resolved to drives the folder name; surface it as
    # its own field (not buried in warnings) so the caller sees where it landed.
    if scope_resolution:
        result["scope_resolution"] = scope_resolution
    if dl["warnings"]:
        result["warnings"] = dl["warnings"]
    if dl.get("held_local_edits"):
        result["local_edits_decision"] = local_edits_decision(
            dl["held_local_edits"],
            rerun or f"{tool_name}(scope='{scope}', on_local_edits='{{mode}}')",
        )
    return result


# --- Common params mixin ---


class _ScopeDownloadParams(BaseModel):
    scope: str = Field(
        ..., description="Scope namespace (x_app) or app name; auto-resolved to the namespace."
    )
    on_local_edits: Literal["keep", "clean", "stash"] = Field(
        default="keep",
        description="Files with your edits: keep, clean (take server), stash (set aside, take server).",
    )
    max_records_per_type: int = Field(
        default=DEFAULT_DOWNLOAD_PER_TYPE,
        description=f"Max records per type. Clamped to {MAX_DOWNLOAD_PER_TYPE}.",
    )
    page_size: int = Field(
        default=DEFAULT_DOWNLOAD_PAGE_SIZE, description="Records per page (10..100)."
    )
    only_active: bool = Field(default=False, description="Download only active records.")
    output_dir: Optional[str] = Field(
        default=None,
        description="Omit — default path is canonical and reused. Set only for one-off export.",
    )


# ---------------------------------------------------------------------------
# Individual download tools (each registered as MCP tool, also called by
# download_app_sources orchestrator)
# ---------------------------------------------------------------------------

_SCRIPT_INCLUDE_TYPES = ["script_include"]
_SERVER_SCRIPT_TYPES = ["business_rule", "client_script", "catalog_client_script"]
_UI_COMPONENT_TYPES = [
    "ui_action",
    "std_ticket_action",
    "ui_script",
    "ui_page",
    "ui_macro",
    "ui_policy",
]
_API_SOURCE_TYPES = ["scripted_rest", "processor"]
_SECURITY_SOURCE_TYPES = ["acl"]
_THEME_TYPES = ["sp_theme", "sp_portal", "sp_css", "sp_header_footer", "ux_theme", "ux_style"]
_ADMIN_SCRIPT_TYPES = [
    "fix_script",
    "scheduled_job",
    "script_action",
    "email_notification",
    "transform_script",
]


# Consolidated targeted source-family download. The former six per-family tools
# (download_script_includes/server_scripts/ui_components/api_sources/
# security_sources/admin_scripts) were byte-identical but for their source-type
# list — collapsed into one tool with a `families` param to cut the LLM context
# cost of `full` without losing the targeted-refresh capability. download_app_sources
# still orchestrates a FULL dump; both call _download_source_types directly.

# family name -> source types. Short, intent-clear names for the LLM.
_SOURCE_FAMILIES: Dict[str, List[str]] = {
    "script_includes": _SCRIPT_INCLUDE_TYPES,
    "server_scripts": _SERVER_SCRIPT_TYPES,  # business rules, client + catalog client scripts
    "ui": _UI_COMPONENT_TYPES,  # UI actions, ticket page actions, scripts/pages/macros/policies
    "api": _API_SOURCE_TYPES,  # scripted REST + processors
    "security": _SECURITY_SOURCE_TYPES,  # ACLs
    "admin": _ADMIN_SCRIPT_TYPES,  # fix scripts, scheduled jobs, script actions, notifications, transforms
    "theme": _THEME_TYPES,  # portal theme/variables/CSS/header-footer, Next Experience theme/style
    # Configuration records (no body to speak of): whole record in _metadata.json.
    "catalog": list(
        _CATALOG_CONFIG_TYPES
    ),  # items, producers, variables, sets, catalog UI policies
    "config": list(_FORM_CONFIG_TYPES),  # choices, messages, dictionary, properties, rules, layouts
}
# Families too large on scope='global' to read without a tables= filter:
# sys_dictionary / sys_documentation / sys_choice run to tens of thousands of rows.
_FILTER_REQUIRED_ON_GLOBAL = {"config"}
_SOURCE_FAMILY_NAMES = sorted(_SOURCE_FAMILIES)


class DownloadSourcesParams(_ScopeDownloadParams):
    families: List[str] = Field(
        ...,
        description=(
            "Families: script_includes, server_scripts, ui, api, security, admin, theme; "
            "catalog, config = config records (whole record, no body)."
        ),
    )

    @field_validator("families", mode="before")
    @classmethod
    def _family_of(cls, value: Any) -> Any:
        """A source type or table read as the family that holds it.

        Callers name what they want (script_include, sys_script) rather than the
        family it ships in; an unmapped name is left for the tool to refuse."""
        if isinstance(value, str):
            value = [v for v in value.replace("[", "").replace("]", "").split(",")]
        if not isinstance(value, list):
            return value
        out: List[str] = []
        for raw in value:
            name = str(raw).strip().strip("'\"").lower()
            if name not in _SOURCE_FAMILIES:
                source_type = _type_of(name)
                name = next(
                    (f for f, types in _SOURCE_FAMILIES.items() if source_type in types), name
                )
            if name and name not in out:
                out.append(name)
        return out

    acl_script_only: bool = Field(
        default=True, description="security family: only ACLs that have a script."
    )
    sys_ids: Optional[List[str]] = Field(
        default=None,
        description="Only these records (sys_ids) within families; any not found are named.",
    )
    tables: Optional[List[str]] = Field(
        default=None,
        description="Only records on these tables. Types with no table (e.g. SIs) are skipped.",
    )
    customer_only: bool = Field(
        default=False,
        description="scope=global: Global-package records only. Edited OOTB is NOT included.",
    )


_SYS_ID_RE = re.compile(r"[0-9a-f]{32}")
_TABLE_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
# The Global package's sys_id is the literal 'global' (sys_scope extends
# sys_package; the global scope is that record). Records a customer creates in
# global land in it; OOTB records stay in their plugin's package.
_CUSTOMER_PACKAGE_FILTER = "sys_package=global"


def _table_filter_clause(source_cfg: Dict[str, Any], tables: List[str]) -> Optional[str]:
    """Encoded-query clause limiting *source_cfg*'s type to *tables*, or None.

    None means the type has no table column, and the caller must skip it rather
    than send a condition on a column the table lacks: ServiceNow drops such a
    condition without a word and returns the whole table.
    """
    field = source_cfg.get("target_table_field")
    if not field:
        return None
    if source_cfg.get("target_table_match") == "acl_name":
        return "^OR".join(f"{field}={t}^OR{field}STARTSWITH{t}." for t in tables)
    return f"{field}IN{','.join(tables)}"


def _report_other_scopes(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: "DownloadSourcesParams",
    source_types: List[str],
    tables: List[str],
    result: Dict[str, Any],
) -> None:
    """Name the records on *tables* that live in OTHER scopes.

    A download is one scope, so "102 business rules on sc_request" read as all of
    them while 11 more sat in other app scopes — found only because the caller
    counted the server side by hand. Counted per type, grouped by scope, no
    bodies. An unread count says so; it is never left out as if it were zero.
    """
    by_scope: Dict[str, Dict[str, int]] = {}
    unread: List[str] = []
    for st in source_types:
        cfg = SOURCE_CONFIG[st]
        clause = _table_filter_clause(cfg, tables)
        scope_field = cfg.get("scope_path", "sys_scope.scope")
        if clause is None or not scope_field:
            continue
        parts = [f"{scope_field}!={_escape_query_value(params.scope)}"]
        parts += _class_exclusion_filters(cfg)
        if st == "acl" and params.acl_script_only:
            parts.append("scriptISNOTEMPTY")
        parts.append(clause)  # last: its ^OR chain binds to its own first term
        query = "^".join(parts)
        # The grouped read returns {} on a failed request as readily as on an
        # empty one, so it only counts when its sum matches a count that raises.
        try:
            total = sn_count(config, auth_manager, cfg["table"], query)
        except Exception:
            unread.append(st)
            continue
        if not total:
            continue
        groups = sn_count_by_group(config, auth_manager, cfg["table"], query, scope_field)
        if groups is None or sum(groups.values()) != total:
            unread.append(f"{st} ({total} records, scopes unread)")
            continue
        for scope_name, n in groups.items():
            if n:
                by_scope.setdefault(scope_name or "(blank)", {})[st] = n
    if by_scope:
        fams = ", ".join(repr(f) for f in params.families)
        tbls = ", ".join(repr(t) for t in tables)
        result["other_scopes"] = by_scope
        result["other_scopes_note"] = (
            "Records on these tables in OTHER scopes — not in this download. Fetch with "
            f"download_server_sources(scope='<scope>', families=[{fams}], tables=[{tbls}])."
        )
    if unread:
        result["other_scopes_unread"] = unread


@register_tool(
    "download_server_sources",
    params=DownloadSourcesParams,
    description=(
        "Targeted source families (SIs/BRs/UI/api/security/admin/theme) or config records "
        "(catalog/config). Whole app: download_app_sources."
    ),
    serialization="raw_dict",
    return_type=dict,
)
def download_server_sources(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DownloadSourcesParams,
) -> Dict[str, Any]:
    if not params.families:
        return {"success": False, "message": "Specify at least one source family."}
    unknown = [f for f in params.families if f not in _SOURCE_FAMILIES]
    if unknown:
        return {
            "success": False,
            "message": (
                f"Unknown source families: {unknown}. Valid: {', '.join(_SOURCE_FAMILY_NAMES)}."
            ),
        }

    sys_ids = [str(i).strip().lower() for i in (params.sys_ids or []) if str(i).strip()]
    bad_ids = [i for i in sys_ids if not _SYS_ID_RE.fullmatch(i)]
    if bad_ids:
        return {"success": False, "message": f"Not sys_ids (32 hex chars): {bad_ids[:5]}."}
    tables = [str(t).strip() for t in (params.tables or []) if str(t).strip()]
    bad_tables = [t for t in tables if not _TABLE_NAME_RE.fullmatch(t)]
    if bad_tables:
        return {"success": False, "message": f"Not table names: {bad_tables[:5]}."}

    params, scope_resolution = apply_scope_namespace(config, auth_manager, params)
    config_families = [f for f in params.families if f in ("catalog", "config")]
    if params.customer_only and config_families:
        # Several configuration tables have no sys_package column, and a
        # condition on a missing column is dropped: the read would be the table.
        return {
            "success": False,
            "message": (
                f"customer_only does not apply to {config_families}: some of their tables have "
                "no package column. Filter them with tables= or sys_ids= instead."
            ),
        }
    if params.customer_only and params.scope != "global":
        return {
            "success": False,
            "message": (
                "customer_only applies to scope='global' only — every record in a scoped "
                f"app ('{params.scope}') is already that app's. Drop it or use scope='global'."
            ),
        }
    started = time.perf_counter()
    root, scope_root = _resolve_scope_root(config, params.scope, params.output_dir)

    # Preserve request order, de-dupe (families don't overlap today, but be safe).
    source_types: List[str] = []
    for fam in params.families:
        for t in _SOURCE_FAMILIES[fam]:
            if t not in source_types:
                source_types.append(t)

    extra_q: Dict[str, str] = {}
    skip_empty_source_retry: Set[str] = set()
    if "security" in params.families and not params.acl_script_only:
        skip_empty_source_retry = {"acl"}
    no_table_column: List[str] = []
    needs_filter: List[str] = []
    clash_narrow: Dict[str, str] = {}
    unfiltered = not (tables or sys_ids)
    for st in source_types:
        cfg = SOURCE_CONFIG[st]
        if unfiltered and cfg.get("config_record"):
            family = next(f for f, types in _SOURCE_FAMILIES.items() if st in types)
            if cfg.get("scope_path") is None or (
                params.scope == "global" and family in _FILTER_REQUIRED_ON_GLOBAL
            ):
                needs_filter.append(st)
                continue
        clauses: List[str] = []
        if st == "acl" and params.acl_script_only:
            clauses.append("scriptISNOTEMPTY")
        if params.customer_only:
            clauses.append(_CUSTOMER_PACKAGE_FILTER)
        if sys_ids:
            clauses.append(f"sys_idIN{','.join(sys_ids)}")
        if tables:
            clause = _table_filter_clause(SOURCE_CONFIG[st], tables)
            if clause is None:
                no_table_column.append(st)
                continue
            clauses.append(clause)  # last: its ^OR chain binds to its own first term
            if cfg.get("config_record"):
                clash_narrow[st] = clause
        if clauses:
            extra_q[st] = "^".join(clauses)
    source_types = [
        st for st in source_types if st not in no_table_column and st not in needs_filter
    ]
    if not source_types:
        if needs_filter and not no_table_column:
            return {
                "success": False,
                "message": (
                    f"{needs_filter} need tables= (or sys_ids=): "
                    + (
                        "on scope='global' they run to tens of thousands of rows"
                        if params.scope == "global"
                        else "they have no scope column"
                    )
                    + ". e.g. tables=['incident']."
                ),
            }
        return {
            "success": False,
            "message": (
                f"None of these families has a table column to filter on: {no_table_column}. "
                "Drop tables=, or use sys_ids= for specific records."
            ),
        }
    subset = bool(sys_ids or tables or params.customer_only)

    dl = _download_source_types(
        config,
        auth_manager,
        scope=params.scope,
        source_types=source_types,
        scope_root=scope_root,
        root=root,
        max_per_type=params.max_records_per_type,
        page_size=params.page_size,
        only_active=params.only_active,
        extra_query=extra_q or None,
        skip_empty_source_retry=skip_empty_source_retry or None,
        emit_per_type=True,
        on_local_edits=params.on_local_edits,
        subset=subset,
        clash_narrow=clash_narrow or None,
        sweep_absent=not sys_ids,
    )
    result = _build_download_result(
        params.scope,
        scope_root,
        dl,
        int((time.perf_counter() - started) * 1000),
        "download_server_sources",
        scope_resolution=scope_resolution,
        rerun=_rerun_for(config, "download_server_sources", params),
    )
    if no_table_column:
        result["skipped_no_table_column"] = no_table_column
    if needs_filter:
        result["skipped_needs_tables"] = needs_filter
        result["skipped_needs_tables_note"] = (
            "Not read: these need tables= (or sys_ids=) — no scope column, or too large on "
            "scope='global'. Re-run with tables=['<table>']."
        )
    if tables and not sys_ids:
        _report_other_scopes(config, auth_manager, params, source_types, tables, result)
    if params.customer_only:
        result["customer_only_note"] = (
            "Global-package records only. An OOTB record your team edited stays in its "
            "plugin's package, so it is NOT in this download — fetch it by sys_ids=."
        )
    if sys_ids:
        fetched = set(dl.get("fetched_sys_ids") or [])
        missing = [i for i in sys_ids if i not in fetched]
        if missing:
            failed = [st for st, r in dl["type_results"].items() if r.get("error")]
            result["sys_ids_not_returned"] = missing
            result["sys_ids_note"] = (
                f"Not returned by {source_types} in scope '{params.scope}': wrong scope or "
                "family, or deleted."
                + (
                    f" {failed} FAILED (see warnings), so these may simply be unread."
                    if failed
                    else ""
                )
            )
    return result


# ---------------------------------------------------------------------------
# 7. download_table_schema
# ---------------------------------------------------------------------------


class DownloadTableSchemaParams(BaseModel):
    tables: Optional[List[str]] = Field(
        default=None,
        description="Tables to fetch schema for; omitted = auto-scan source_root for refs.",
    )
    source_root: Optional[str] = Field(
        default=None,
        description="Downloaded source dir (e.g. temp/<inst>/<scope>); scanned for GlideRecord refs.",
    )
    output_dir: Optional[str] = Field(
        default=None,
        description="Where to write schema JSON files. Defaults to <source_root>/_schema/",
    )


def _scan_tables_from_source_root(source_root: Path) -> Set[str]:
    """Scan .js/.html files for GlideRecord table references across source_root AND
    the sibling scope trees its dependencies were routed into."""
    tables: Set[str] = set()
    for root in [source_root, *dep_scope_roots(source_root)]:
        for js_file in root.rglob("*.js"):
            if is_mirror_artifact(js_file):
                continue
            try:
                script_text = js_file.read_text(encoding="utf-8")
                tables.update(
                    _extract_table_names_from_script(script_text, include_loose_literal_scan=False)
                )
            except (OSError, UnicodeDecodeError):
                pass
        for meta_file in root.rglob("_metadata.json"):
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                for field in ("collection", "table"):
                    val = meta.get(field)
                    if isinstance(val, str) and TABLE_NAME_RE.match(val):
                        tables.add(val)
            except (OSError, json.JSONDecodeError, AttributeError):
                pass
    return tables


def _fetch_and_write_schema(
    config: ServerConfig,
    auth_manager: AuthManager,
    table_names: Set[str],
    schema_dir: Path,
) -> tuple[Dict[str, int], List[str]]:
    """Fetch sys_dictionary for given tables and write per-table JSON files."""
    schema_dir.mkdir(parents=True, exist_ok=True)
    schema_results: Dict[str, int] = {}
    warnings: List[str] = []

    for table_chunk in _chunked(sorted(table_names), 50):
        encoded_names = ",".join(table_chunk)
        try:
            dict_rows = sn_query_all_with_retry(
                config,
                auth_manager,
                table="sys_dictionary",
                query=f"nameIN{encoded_names}^internal_type!=collection",
                fields="name,element,column_label,internal_type,max_length,mandatory,reference",
                page_size=100,
                max_records=5000,
                display_value=True,
                query_all_fn=sn_query_all,
            )
            table_fields: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for row in dict_rows:
                tbl = row.get("name")
                if tbl and row.get("element"):
                    table_fields[tbl].append(
                        {
                            "field": row["element"],
                            "label": row.get("column_label", ""),
                            "type": row.get("internal_type", ""),
                            "max_length": row.get("max_length", ""),
                            "mandatory": row.get("mandatory", ""),
                            "reference": row.get("reference", ""),
                        }
                    )
            for tbl, fields_list in table_fields.items():
                _dl_write_json(
                    schema_dir / f"{tbl}.json",
                    {
                        "table": tbl,
                        "field_count": len(fields_list),
                        "fields": fields_list,
                    },
                )
                schema_results[tbl] = len(fields_list)
        except Exception as exc:
            warnings.append(f"schema fetch failed for chunk: {exc}")

    _dl_write_json(
        schema_dir / "_index.json",
        {
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "tables": schema_results,
            "total_tables": len(schema_results),
            "total_fields": sum(schema_results.values()),
        },
    )
    return schema_results, warnings


@register_tool(
    "download_table_schema",
    params=DownloadTableSchemaParams,
    description="Download sys_dictionary field defs. Specify tables or auto-detect from local sources.",
    serialization="raw_dict",
    return_type=dict,
)
def download_table_schema(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DownloadTableSchemaParams,
) -> Dict[str, Any]:
    started = time.perf_counter()
    if params.tables:
        table_names = {t.strip().lower() for t in params.tables if t.strip()}
    elif params.source_root:
        source_path = Path(params.source_root).expanduser().resolve()
        if not source_path.is_dir():
            return {"success": False, "message": f"source_root not found: {params.source_root}"}
        table_names = _scan_tables_from_source_root(source_path)
    else:
        return {"success": False, "message": "Either tables or source_root must be provided."}

    if not table_names:
        return {"success": True, "message": "No tables found to fetch schema for.", "tables": 0}

    if params.output_dir:
        schema_dir = Path(params.output_dir).expanduser().resolve()
    elif params.source_root:
        schema_dir = Path(params.source_root).expanduser().resolve() / "_schema"
    else:
        schema_dir = Path.cwd() / "temp" / "_schema"

    schema_results, warnings = _fetch_and_write_schema(
        config, auth_manager, table_names, schema_dir
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    result: Dict[str, Any] = {
        "success": True,
        "schema_dir": str(schema_dir),
        "tables_requested": len(table_names),
        "tables_fetched": len(schema_results),
        "total_fields": sum(schema_results.values()),
        "duration_ms": elapsed_ms,
        "safety_notice": "Schema JSON files written to disk. Only this summary returned to context.",
    }
    if warnings:
        result["warnings"] = warnings
    return result


# ---------------------------------------------------------------------------
# 8. download_app_sources  (Orchestrator)
# ---------------------------------------------------------------------------


class DownloadAppSourcesParams(BaseModel):
    scope: str = Field(
        ...,
        description="REQUIRED app namespace (x_...) or app name. Ask the user if not given.",
    )
    include_widget_sources: bool = Field(
        default=True,
        description="Download widgets, providers, header/footer, CSS via download_portal_sources.",
    )
    include_schema: bool = Field(
        default=True,
        description="Auto-detect referenced tables and download their schemas.",
    )
    max_records_per_type: int = Field(
        default=DEFAULT_DOWNLOAD_PER_TYPE,
        description=f"Max records per type. Clamped to {MAX_DOWNLOAD_PER_TYPE}.",
    )
    page_size: int = Field(
        default=DEFAULT_DOWNLOAD_PAGE_SIZE, description="Records per page (10..100)."
    )
    only_active: bool = Field(default=False, description="Download only active records.")
    acl_script_only: bool = Field(default=True, description="Only download ACLs with scripts.")
    auto_resolve_deps: bool = Field(
        default=True,
        description="After download, fetch missing cross-scope SI/widget/provider/ui_macro deps.",
    )
    output_dir: Optional[str] = Field(
        default=None,
        description="Omit — default path is canonical and reused. Set only for one-off export.",
    )
    incremental: bool = Field(
        default=False,
        description="Re-download only records changed since last sync (per-record sys_mod_count).",
    )
    reconcile_deletions: bool = Field(
        default=False,
        description="Warn about local records deleted on the instance. No auto-delete.",
    )
    on_local_edits: Literal["keep", "clean", "stash"] = Field(
        default="keep",
        description="Files with your edits: keep, clean (take server), stash (set aside, take server).",
    )
    build_graph: bool = Field(
        default=False,
        description="Also run the offline audit (relationship graphs) after download. No API cost.",
    )
    resume: bool = Field(
        default=True,
        description="Skip stages a prior timed-out call finished. false = download everything again.",
    )
    background: bool = Field(
        default=False,
        description="Run in background; call again (same args) to poll progress, then result.",
    )


# Background download jobs (no new tool: download_app_sources(background=true)
# starts one and polls it). Keyed by (instance host, scope, params fingerprint)
# so polling with the same args maps to the same job. The work runs in a daemon
# thread; progress is also on disk (source_resume), so a server/thread death is
# survivable — a later call resumes from disk.
_BG_JOBS: Dict[str, Dict[str, Any]] = {}
_BG_JOBS_LOCK = threading.Lock()

# Server-side long-poll: when a poll lands on a still-running job, block here up
# to _BG_POLL_MAX_BLOCK_SECONDS (re-checking every _BG_POLL_TICK_SECONDS) instead
# of returning instantly. Without this, a client busy-spins identical "still
# running" polls — wasted round-trips + context churn while the disk progress
# counter is flat across a long stage (schema/graph build). The wait is bounded
# (never indefinite) and well under the client's 120s call timeout, and it
# returns the moment the job finishes mid-wait. The cap is deterministic here so
# correct cadence does not depend on the LLM choosing to sleep between polls.
_BG_POLL_MAX_BLOCK_SECONDS = 20.0
_BG_POLL_TICK_SECONDS = 2.0

# How long a FINISHED job may keep answering calls that share its arguments.
# A completed job used to live for the life of the process with no expiry and no
# eviction, so the first successful download of a given (host, scope, args)
# answered every later request for that scope forever: back in milliseconds,
# `success: true`, carrying a `duration_ms` nobody had spent and counts from a
# tree that might since have been deleted. Observed in the wild on a server up
# for three days — a morning's re-download was served the previous week's run,
# and no argument the caller could pass escaped it. The window is long enough to
# re-deliver a result whose response was dropped, far too short to outlive the
# question it answered.
_BG_JOB_RESULT_TTL_SECONDS = 60.0


def _bg_job_key(instance_host: str, scope: str, fingerprint: str, resume: bool) -> str:
    """Identity of a download REQUEST.

    `resume` belongs here and deliberately NOT in the disk fingerprint: the
    fingerprint identifies a partial TREE (which stages are already on disk),
    while this key identifies an ASK. Leaving it out meant `resume=false` — the
    one knob a caller reaches for to say "download it again" — hashed to exactly
    the same key as the run it was trying to replace, and got that run's stored
    result back. The escape hatch and the trap were the same string.
    """
    return f"{instance_host}|{scope}|{fingerprint}|resume={int(bool(resume))}"


def _read_job(key: str) -> Optional[Dict[str, Any]]:
    """Snapshot a job's terminal-relevant fields under the lock.

    A job marked running whose thread has died was interrupted (server restart /
    kill); mark it so the caller restarts a resume rather than reporting a dead
    thread as alive. Returns a fresh dict (never the shared one) so callers read
    status/result without holding the lock; None means no job for this key.

    Terminal jobs do not live forever:

    - **done** expires after `_BG_JOB_RESULT_TTL_SECONDS`, and the count of
      deliveries travels with it so the caller can label a re-delivery. A stored
      answer returned as *this* call's answer is the defect this module keeps
      being bitten by — it arrives in milliseconds wearing a duration nobody
      spent, and nothing in it says it is old.
    - **failed** is dropped as it is reported. A sticky failure means "try
      again" can never try anything, which is the same bug pointing the other
      way: the reassuring branch is not the only one that must not be cached.
    """
    with _BG_JOBS_LOCK:
        job = _BG_JOBS.get(key)
        if job is None:
            return None
        if job["status"] == "running":
            thread = job.get("thread")
            if thread is None or not thread.is_alive():
                job["status"] = "interrupted"
        if job["status"] == "failed":
            _BG_JOBS.pop(key, None)
            return {"status": "failed", "result": None, "error": job.get("error")}
        if job["status"] == "done":
            age = time.time() - float(job.get("finished_at") or 0.0)
            if age > _BG_JOB_RESULT_TTL_SECONDS:
                _BG_JOBS.pop(key, None)
                return None
            job["deliveries"] = int(job.get("deliveries") or 0) + 1
            return {
                "status": "done",
                "result": job.get("result"),
                "error": None,
                "deliveries": job["deliveries"],
                "finished_ago": age,
            }
        return {"status": job["status"], "result": job.get("result"), "error": job.get("error")}


def _bg_progress_snapshot(scope_root: Path, fingerprint: str) -> Dict[str, Any]:
    """Cheap, disk-derived progress — works even across a server restart."""
    prog = load_progress(scope_root, fingerprint) or {}
    files = sum(int((v or {}).get("files") or 0) for v in prog.values() if isinstance(v, dict))
    return {"stages_done": sorted(prog.keys()), "files_so_far": files}


def _run_or_poll_background(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DownloadAppSourcesParams,
    scope_root: Path,
    fingerprint: str,
) -> Dict[str, Any]:
    """Start the download in a daemon thread, or report an existing job's state.

    Same tool, same args: first call starts, later calls poll, and once finished
    a call returns the full sync result. No second tool, no client-side timeout —
    the thread runs as long as it needs while polls stay fast.
    """
    instance_host = urlparse(config.instance_url).hostname or config.instance_url
    key = _bg_job_key(instance_host, params.scope, fingerprint, params.resume)

    job = _read_job(key)

    # In-flight: block server-side up to the cap so each client poll is productive
    # instead of busy-spinning identical snapshots. Bounded loop, lock never held
    # across the sleep; returns early the moment the worker finishes.
    if job is not None and job["status"] == "running":
        waited = 0.0
        while waited < _BG_POLL_MAX_BLOCK_SECONDS and job["status"] == "running":
            tick = min(_BG_POLL_TICK_SECONDS, _BG_POLL_MAX_BLOCK_SECONDS - waited)
            time.sleep(tick)
            waited += tick
            job = _read_job(key) or {"status": "interrupted", "result": None, "error": None}

    snapshot = _bg_progress_snapshot(scope_root, fingerprint)

    if job is not None and job["status"] == "running":
        return {
            "success": True,
            "background": True,
            "status": "running",
            "scope": params.scope,
            "progress": snapshot,
            "next_poll_after_seconds": 0,
            "message": (
                "Download still running. This poll already waited "
                f"~{int(_BG_POLL_MAX_BLOCK_SECONDS)}s server-side — call again (same "
                "args) immediately to keep polling; no client-side sleep needed."
            ),
        }
    if job is not None and job["status"] == "done":
        result = job["result"]
        if not isinstance(result, dict) or int(job.get("deliveries") or 1) <= 1:
            return result
        # Same args, same finished job, second time. It is still the honest
        # answer to the first ask and worth handing back — but the caller has no
        # other way to tell it apart from a download that just ran, so say it
        # here rather than let a fast `success: true` imply freshness.
        age = int(job.get("finished_ago") or 0)
        return {
            **result,
            "replayed": True,
            "finished_seconds_ago": age,
            "message": (
                f"REPLAY — the stored result of a download that finished {age}s ago. "
                "THIS call downloaded nothing and touched no file on disk. It expires in "
                f"{max(0, int(_BG_JOB_RESULT_TTL_SECONDS) - age)}s, after which the same "
                "call starts a real download."
            ),
        }
    if job is not None and job["status"] == "failed":
        return {
            "success": False,
            "background": True,
            "status": "failed",
            "scope": params.scope,
            "error": job.get("error"),
            "progress": snapshot,
            "message": (
                "This failure is NOT kept — calling again with the same args starts a "
                "real retry, not a replay of this error."
            ),
        }

    with _BG_JOBS_LOCK:
        # Re-check under the lock: a concurrent poll may have (re)started a job
        # between the lock-free _read_job above and here. If one is now in flight
        # or finished, report it rather than starting a duplicate.
        existing = _BG_JOBS.get(key)
        if (
            existing is not None
            and existing["status"] == "running"
            and existing.get("thread") is not None
            and existing["thread"].is_alive()
        ):
            return {
                "success": True,
                "background": True,
                "status": "running",
                "scope": params.scope,
                "progress": snapshot,
                "next_poll_after_seconds": 0,
                "message": "Download still running. Call again (same args) to poll.",
            }

        # No job, or a prior one was interrupted → (re)start. Resume picks up any
        # disk progress, so a restart never re-downloads completed stages.
        # `new_job` is a distinct, definitely-non-None local so the worker
        # closure indexes a dict, not the dict|None from _BG_JOBS.get() above.
        sync_params = params.model_copy(update={"background": False})
        new_job: Dict[str, Any] = {
            "status": "running",
            "thread": None,
            "result": None,
            "error": None,
            "scope": params.scope,
            # Stamped when the worker finishes; until then the job is not
            # terminal and neither field is read.
            "finished_at": 0.0,
            "deliveries": 0,
        }

        def _worker() -> None:
            try:
                result = download_app_sources(config, auth_manager, sync_params)
                with _BG_JOBS_LOCK:
                    new_job["status"] = "done"
                    new_job["result"] = result
                    new_job["finished_at"] = time.time()
            except BaseException as exc:  # noqa: BLE001 — surfaced via poll
                with _BG_JOBS_LOCK:
                    new_job["status"] = "failed"
                    new_job["error"] = str(exc)
                    new_job["finished_at"] = time.time()

        thread = threading.Thread(target=_worker, name=f"dl-{params.scope}", daemon=True)
        new_job["thread"] = thread
        _BG_JOBS[key] = new_job
        thread.start()
        return {
            "success": True,
            "background": True,
            "status": "started",
            "scope": params.scope,
            "progress": snapshot,
            "message": (
                "Download started in background. Call download_app_sources again with the "
                "same args (background=true) to poll progress, then the final result."
            ),
        }


@register_tool(
    "download_app_sources",
    params=DownloadAppSourcesParams,
    description="FULL/all source of an app scope to disk (all groups+deps). scope REQUIRED — ask user. Step 1, not portal.",
    serialization="raw_dict",
    return_type=dict,
)
def download_app_sources(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DownloadAppSourcesParams,
) -> Dict[str, Any]:
    params, scope_resolution = apply_scope_namespace(config, auth_manager, params)
    started = time.perf_counter()
    root, scope_root = _resolve_scope_root(config, params.scope, params.output_dir)

    # Background mode: hand off to a daemon thread and return immediately (or
    # report an in-flight/finished job). Keeps the call under the client's 120s
    # timeout while the download runs as long as it needs. Done here — AFTER
    # scope_root is resolved — so start and poll share the same job key.
    if params.background:
        fingerprint = params_fingerprint(params.model_copy(update={"background": False}))
        return _run_or_poll_background(config, auth_manager, params, scope_root, fingerprint)

    all_type_results: Dict[str, Dict[str, Any]] = {}
    all_manifest_entries: List[Dict[str, Any]] = []
    all_warnings: List[str] = []
    all_deletion_candidates: Dict[str, List[str]] = {}
    all_held: List[str] = []
    all_files = 0
    widget_summary: Optional[Dict[str, Any]] = None
    schema_summary: Optional[Dict[str, Any]] = None
    dep_summary: Optional[Dict[str, Any]] = None

    # --- Resumable progress: replay stages a prior (timed-out) call finished ---
    # Large scopes can exceed the client's 120s call timeout. Each stage records
    # its result on completion; a re-invocation replays finished stages from disk
    # (no API) and only runs what is still missing, converging over short calls.
    fingerprint = params_fingerprint(params)
    done_stages = (load_progress(scope_root, fingerprint) or {}) if params.resume else {}
    resumed: List[str] = []

    # Orchestrator-level auth abort. The per-type abort inside
    # _download_source_types only covers the source-types stage; portal / schema
    # / deps each run independently. Without this, a dead session 401-bombs every
    # stage (observed: a 100s download of pure 401s). The first stage to surface
    # an auth failure trips this, and every later stage short-circuits.
    _auth_abort = {"hit": False}

    # Perceived-speed: report each stage as it starts so a long download streams
    # "downloading: <stage>" instead of going silent until the end. Indeterminate
    # total (None) — the group count is dynamic and replayed stages pass through
    # here too. No-op unless the server installed a progress emitter for the call.
    _stage_n = {"i": 0}

    def _run_stage(key, fn):
        """Run a stage, or replay it from saved progress.

        Captures the delta a stage adds to the shared accumulators so replay is
        equivalent to a real run. A stage is recorded ONLY after fn() returns —
        a mid-stage timeout leaves no record, so the next call re-runs it in full
        (a partially finished stage is never mistaken for a complete one).
        """
        nonlocal all_files
        _stage_n["i"] += 1
        emit_progress(_stage_n["i"], None, f"downloading: {key}")
        # A prior stage already proved auth is dead — skip without running and
        # WITHOUT caching (so a resume after re-login retries this stage).
        if _auth_abort["hit"]:
            all_warnings.append(
                f"{key}: skipped — download aborted after an auth failure. "
                "Re-authenticate and retry."
            )
            return {}
        if key in done_stages:
            p = done_stages[key] or {}
            all_type_results.update(p.get("type_results") or {})
            all_manifest_entries.extend(p.get("manifest_entries") or [])
            all_warnings.extend(p.get("warnings") or [])
            all_deletion_candidates.update(p.get("deletion_candidates") or {})
            all_held.extend(p.get("held_local_edits") or [])
            all_files += int(p.get("files") or 0)
            resumed.append(key)
            return p.get("extra") or {}
        tr0 = set(all_type_results)
        me0 = len(all_manifest_entries)
        wn0 = len(all_warnings)
        dc0 = set(all_deletion_candidates)
        h0 = len(all_held)
        f0 = all_files
        extra = fn() or {}
        # Detect an auth failure surfaced by this stage (warnings or per-type
        # errors). If found, trip the abort and do NOT cache this stage, so a
        # resume after re-login re-runs it instead of replaying the failure.
        new_warnings = all_warnings[wn0:]
        new_results = [v for k, v in all_type_results.items() if k not in tr0]
        if _text_indicates_auth_failure(" ".join(new_warnings)) or any(
            _text_indicates_auth_failure(str(r.get("error", "")))
            for r in new_results
            if isinstance(r, dict)
        ):
            _auth_abort["hit"] = True
            all_warnings.append(
                "Download aborted: authentication failed (session rejected by "
                "ServiceNow). Re-authenticate and retry — remaining stages skipped, "
                "this stage not cached."
            )
            return extra
        save_stage(
            scope_root,
            fingerprint,
            key,
            {
                "type_results": {k: v for k, v in all_type_results.items() if k not in tr0},
                "manifest_entries": all_manifest_entries[me0:],
                "warnings": all_warnings[wn0:],
                "deletion_candidates": {
                    k: v for k, v in all_deletion_candidates.items() if k not in dc0
                },
                "held_local_edits": all_held[h0:],
                "files": all_files - f0,
                "extra": extra,
            },
        )
        return extra

    # --- Portal sources (widgets, providers, CSS via portal_tools) ---
    def _stage_portal():
        nonlocal all_files, widget_summary
        portal_failed = False
        try:
            from servicenow_mcp.tools.portal_tools import DownloadPortalSourcesParams as _DPSParams
            from servicenow_mcp.tools.portal_tools import download_portal_sources as _dps

            ws_params = _DPSParams(
                scope=params.scope,
                max_widgets=min(params.max_records_per_type, 1000),
                output_dir=str(scope_root),
                include_linked_angular_providers=True,
                include_linked_script_includes=True,
                incremental=params.incremental,
                reconcile_deletions=params.reconcile_deletions,
                on_local_edits=params.on_local_edits,
            )
            # Explicit retry: transient API errors surface as success=False.
            # Retry up to _RETRY_MAX_ATTEMPTS times before falling back.
            _portal_attempt = 0
            while True:
                # emit_phases=False: this orchestrator owns the per-stage progress
                # counter; portal phase ticks would make the stream non-monotonic.
                widget_summary = _dps(config, auth_manager, ws_params, emit_phases=False)
                assert widget_summary is not None
                if widget_summary.get("success"):
                    break
                _portal_attempt += 1
                if _portal_attempt > _RETRY_MAX_ATTEMPTS:
                    break
                _portal_delay = _retry_delay(_portal_attempt - 1)
                logger.warning(
                    "download_portal_sources failed (attempt %d/%d), retrying in %.1fs: %s",
                    _portal_attempt,
                    _RETRY_MAX_ATTEMPTS + 1,
                    _portal_delay,
                    widget_summary.get("error") or "success=False",
                )
                time.sleep(_portal_delay)

            ws = widget_summary.get("summary") or {}
            if not widget_summary.get("success"):
                portal_failed = True
                err = (
                    widget_summary.get("error")
                    or widget_summary.get("message")
                    or "download_portal_sources reported success=False"
                )
                all_warnings.append(f"widget sources: {err}")
            else:
                widget_count = int(ws.get("widgets", 0) or 0)
                provider_count = int(ws.get("angular_providers", 0) or 0)
                si_count = int(ws.get("script_includes", 0) or 0)
                all_type_results["widget"] = {"count": widget_count}
                all_type_results["angular_provider"] = {"count": provider_count}
                all_files += widget_count + provider_count
                # Forward portal's own warnings (clamps, skipped widgets, etc.) so they
                # are not lost when the orchestrator wraps the result.
                for w in widget_summary.get("warnings") or []:
                    all_warnings.append(f"widget sources: {w}")
                all_held.extend(
                    (widget_summary.get("local_edits_decision") or {}).get("files") or []
                )
                portal_gone = widget_summary.get("deleted_widget_candidates") or []
                if portal_gone:
                    all_deletion_candidates["widget"] = list(portal_gone)
                if widget_count == 0:
                    all_warnings.append(
                        "widget sources: 0 widgets returned for scope "
                        f"'{params.scope}' — verify scope name and sys_scope.scope filter "
                        "(run download_portal_sources directly to cross-check)."
                    )
                # Linked SI count flows through the dedicated script_include group below;
                # surface it here only as an info hint.
                if si_count:
                    all_warnings.append(
                        f"widget sources: fetched {si_count} linked script includes "
                        "(deduped against scope-wide script_include group)."
                    )
        except Exception as exc:
            portal_failed = True
            all_warnings.append(f"widget sources: {exc}")

        if portal_failed:
            # Fallback: download portal types via SOURCE_CONFIG so the user still gets
            # widget/provider source files even when the portal sub-call fails.
            try:
                dl = _download_source_types(
                    config,
                    auth_manager,
                    scope=params.scope,
                    source_types=[
                        "widget",
                        "angular_provider",
                        "sp_header_footer",
                        "sp_css",
                        "ng_template",
                    ],
                    scope_root=scope_root,
                    root=root,
                    max_per_type=params.max_records_per_type,
                    page_size=params.page_size,
                    only_active=params.only_active,
                    incremental=params.incremental,
                    reconcile_deletions=params.reconcile_deletions,
                    on_local_edits=params.on_local_edits,
                )
                all_type_results.update(dl["type_results"])
                all_manifest_entries.extend(dl["manifest_entries"])
                all_warnings.extend(dl["warnings"])
                all_deletion_candidates.update(dl.get("deletion_candidates", {}))
                all_held.extend(dl.get("held_local_edits") or [])
                all_files += dl["total_files"]
            except Exception as exc:
                all_warnings.append(f"widget sources fallback failed: {exc}")
        return {"widget_summary": widget_summary}

    if params.include_widget_sources:
        widget_summary = _run_stage("portal", _stage_portal).get("widget_summary")

    # --- Server-side sources (7 groups) ---
    # angular_provider is always fetched here by scope — download_portal_sources
    # only fetches widget-linked providers which may be a subset.
    _groups = [
        ["script_include"],
        ["business_rule", "client_script", "catalog_client_script"],
        list(_UI_COMPONENT_TYPES),
        ["scripted_rest", "processor"],
        ["acl"],
        ["fix_script", "scheduled_job", "script_action", "email_notification", "transform_script"],
        ["angular_provider", "sp_header_footer", "sp_css", "ng_template"],
        ["sp_theme", "sp_portal", "ux_theme", "ux_style"],
        ["sp_page", "sp_instance"],
    ]
    extra_query: Dict[str, str] = {}
    if params.acl_script_only:
        extra_query["acl"] = "scriptISNOTEMPTY"

    def _make_group_stage(group):
        def _run():
            nonlocal all_files
            dl = _download_source_types(
                config,
                auth_manager,
                scope=params.scope,
                source_types=group,
                scope_root=scope_root,
                root=root,
                max_per_type=params.max_records_per_type,
                page_size=params.page_size,
                only_active=params.only_active,
                extra_query=extra_query,
                skip_empty_source_retry=set() if params.acl_script_only else {"acl"},
                incremental=params.incremental,
                reconcile_deletions=params.reconcile_deletions,
                on_local_edits=params.on_local_edits,
            )
            all_type_results.update(dl["type_results"])
            all_manifest_entries.extend(dl["manifest_entries"])
            all_warnings.extend(dl["warnings"])
            all_deletion_candidates.update(dl.get("deletion_candidates", {}))
            all_held.extend(dl.get("held_local_edits") or [])
            all_files += dl["total_files"]
            return {}

        return _run

    for _gi, group in enumerate(_groups):
        _run_stage(f"group:{_gi}", _make_group_stage(group))

    # --- Global sp_instance: widget placements live in global scope, not app scope ---
    # Query: sp_widget.sys_scope.scope=<app_scope> to get all page placements of app widgets.
    def _stage_global():
        nonlocal all_files
        global_root = root / "global"
        global_root.mkdir(parents=True, exist_ok=True)
        dl_global = _download_source_types(
            config,
            auth_manager,
            scope="global",
            source_types=["sp_instance"],
            scope_root=global_root,
            root=root,
            max_per_type=params.max_records_per_type,
            page_size=params.page_size,
            query_override={
                "sp_instance": f"sp_widget.sys_scope.scope={_escape_query_value(params.scope)}"
            },
            incremental=params.incremental,
            reconcile_deletions=params.reconcile_deletions,
            on_local_edits=params.on_local_edits,
        )
        gi = dl_global["type_results"].get("sp_instance", {"count": 0})
        all_type_results["sp_instance_global"] = gi
        all_warnings.extend(dl_global["warnings"])
        all_deletion_candidates.update(dl_global.get("deletion_candidates", {}))
        all_held.extend(dl_global.get("held_local_edits") or [])
        all_files += dl_global["total_files"]
        return {}

    _run_stage("global_sp_instance", _stage_global)

    # --- Table schema ---
    def _stage_schema():
        nonlocal schema_summary
        table_names = _scan_tables_from_source_root(scope_root)
        if table_names:
            schema_results, schema_warnings = _fetch_and_write_schema(
                config,
                auth_manager,
                table_names,
                scope_root / "_schema",
            )
            schema_summary = {
                "tables_fetched": len(schema_results),
                "total_fields": sum(schema_results.values()),
            }
            all_warnings.extend(schema_warnings)
        return {"schema_summary": schema_summary}

    if params.include_schema:
        schema_summary = _run_stage("schema", _stage_schema).get("schema_summary")

    # --- Auto-resolve cross-scope dependencies ---
    def _stage_deps():
        nonlocal all_files, dep_summary
        try:
            dep_summary = _auto_resolve_deps(config, auth_manager, scope_root, params.page_size)
            if dep_summary.get("total_new_records", 0) > 0:
                all_files += dep_summary["total_new_records"]
        except Exception as exc:
            all_warnings.append(f"dep_resolve: {exc}")
        return {"dep_summary": dep_summary}

    if params.auto_resolve_deps:
        dep_summary = _run_stage("deps", _stage_deps).get("dep_summary")

    # --- Write unified manifest ---
    _dl_write_json(
        scope_root / "_manifest.json",
        {
            "scope": params.scope,
            "instance": config.instance_url,
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "source_types": all_type_results,
            "total_records": sum(r.get("count", 0) for r in all_type_results.values()),
            "total_files": all_files,
            "schema": schema_summary,
            # Persist warnings on disk, not just in the tool response: a caller that
            # never sees the response (or reads the tree days later) must still be
            # able to tell an incomplete/renamed download from a clean one.
            "warnings": all_warnings,
            "entries": all_manifest_entries,
        },
    )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    summary: Dict[str, Any] = {
        "success": True,
        "scope": params.scope,
        "output_root": str(scope_root),
        "duration_ms": elapsed_ms,
        "incremental": params.incremental,
        "source_types": all_type_results,
        "total_records": sum(r.get("count", 0) for r in all_type_results.values()),
        "total_files": all_files,
        "next_step": (
            f"Run audit_local_sources(source_root='{scope_root}') to build the "
            "relationship graphs (_graph.json, _page_graph.json, _cross_references.json) "
            "and answer dependency questions offline without further API calls."
        ),
    }
    # Single trustworthy completeness signal: false when any source family hit
    # its cap (records left behind). Analysis on an incomplete tree is unreliable,
    # so callers should treat complete=false as "do not trust derived results".
    capped_types = [
        t for t, r in all_type_results.items() if isinstance(r, dict) and r.get("capped")
    ]
    summary["complete"] = not capped_types
    if capped_types:
        summary["incomplete_types"] = capped_types

    if widget_summary and widget_summary.get("success"):
        summary["widget_summary"] = widget_summary.get("summary")
    if schema_summary:
        summary["schema_summary"] = schema_summary
    if dep_summary:
        summary["dep_summary"] = dep_summary
    if all_deletion_candidates:
        summary["deletion_candidates"] = all_deletion_candidates
    if all_held:
        summary["local_edits_decision"] = local_edits_decision(
            sorted(set(all_held)), _rerun_for(config, "download_app_sources", params)
        )
    if params.incremental:
        all_warnings.append(
            "incremental: each family's records were compared to the live server "
            "per record (sys_mod_count/sys_updated_on vs its own anchor); only the "
            "ones the server reports as moved were fetched."
        )
    if scope_resolution:
        summary["scope_resolution"] = scope_resolution

    # Opt-in: build the offline relationship graphs right after download so a
    # single call yields complete metadata. No API cost. A graph is only as
    # trustworthy as the download under it — failure here never fails the
    # download, it just surfaces a warning.
    if params.build_graph:
        try:
            from servicenow_mcp.tools.source_audit_tools import (
                AuditAppSourcesParams,
                audit_local_sources,
            )

            graph = audit_local_sources(
                config, auth_manager, AuditAppSourcesParams(source_root=str(scope_root))
            )
            summary["graph"] = graph.get("summary", graph) if isinstance(graph, dict) else graph
        except Exception as exc:
            all_warnings.append(f"build_graph: relationship audit failed: {exc}")

    if resumed:
        summary["resumed_stages"] = resumed
    if all_warnings:
        summary["warnings"] = all_warnings
    summary["safety_notice"] = (
        "All source files written to disk in full — no truncation. "
        "Only this summary is returned to the conversation context."
    )
    # Reached the end → every stage finished. Drop the progress file so the next
    # call starts fresh. Done LAST (after build_graph) so a graph timeout replays
    # cheap cached stages instead of forcing a full re-download.
    clear_progress(scope_root)
    return summary
