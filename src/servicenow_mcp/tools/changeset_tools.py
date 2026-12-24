"""
Changeset tools for the ServiceNow MCP server.

This module provides tools for managing changesets in ServiceNow.
"""

import logging
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.services import changeset as _cs_svc
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.registry import register_tool

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# manage_changeset — bundled CRUD + lifecycle for sys_update_set
# ---------------------------------------------------------------------------

_CHANGESET_UPDATE_FIELDS = ("name", "description", "state")
_SYS_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")

# add_file was inherited from the project this one started from, which modelled
# an update set as a commit of files. It is not: an entry is ServiceNow's own
# serialization of a record, and committing the set applies that XML to the next
# instance. A payload typed by the caller is a hand-written deploy XML with no
# certificate, and the sys_update_xml create ACL refuses it even for admin.
# publish wrote state='published', which is not a sys_update_set state (the
# choices are in progress, complete and ignore). It deployed nothing: the set
# just dropped out of both the open and the completed lists. Moving a set to
# another instance is retrieve, preview and commit ON THAT INSTANCE.
_PUBLISH_RETIRED = (
    "action='publish' was removed: 'published' is not an update set state, and no field "
    "write deploys a set. Mark it done with action='commit' (state complete). To ship it, "
    "retrieve, preview and commit it on the target instance, or use export_record_xml and "
    "verify_deployment_xml."
)
_ADD_FILE_RETIRED = (
    "action='add_file' was removed: an update set entry is ServiceNow's own record of a "
    "change, never a file you write. To move an entry that already exists, use "
    "action='move_file'. To capture a record, make the set current with "
    "manage_session_context(action='set_update_set') and edit the record with its manage_* tool."
)


class ManageChangesetParams(BaseModel):
    """Manage update sets — table: sys_update_set.

    Required per action:
      get:      changeset_id (detail) or filters (list)
      create:   name, application
      update:   changeset_id, at least one field
      commit:   changeset_id (runs the Update Set Scan; completes only if it passes)
      scan:     changeset_id (the Update Set Scan alone, nothing completed)
      move_file:   changeset_id, entry_ids, target_changeset_id
      remove_file: changeset_id, entry_ids, confirm_remove
      set_parent:  changeset_id (the parent), child_ids
    """

    action: Literal[
        "get", "create", "update", "commit", "scan", "move_file", "remove_file", "set_parent"
    ] = Field(...)
    changeset_id: Optional[str] = Field(
        default=None, description="Update set sys_id. For move_file/remove_file, the source set."
    )

    # move_file / remove_file
    entry_ids: Optional[List[str]] = Field(
        default=None,
        description=f"sys_update_xml sys_ids from action='get' changes, max {_cs_svc.MAX_ENTRY_BATCH}.",
    )
    target_changeset_id: Optional[str] = Field(
        default=None, description="move_file: sys_id of the in-progress set to move into."
    )
    confirm_remove: Optional[str] = Field(
        default=None,
        description="remove_file: the source update set's name, after the user agrees.",
    )
    child_ids: Optional[List[str]] = Field(
        default=None,
        description=(
            "set_parent: update set sys_ids to put under changeset_id, "
            f"max {_cs_svc.MAX_PARENT_BATCH}."
        ),
    )
    confirm_other_author: Optional[str] = Field(
        default=None,
        description="Comma list of the other authors the user agreed to; dry_run names them.",
    )
    confirm_scan: Optional[str] = Field(
        default=None,
        description="commit: the set's name, if the user accepts a scan that did not pass.",
    )

    # get (list mode) params
    limit: int = Field(default=10, description="Max records (get list mode)")
    offset: int = Field(default=0, description="Pagination offset (get list mode)")
    timeframe: Optional[str] = Field(
        default=None, description="recent/last_week/last_month (get list mode)"
    )
    query: Optional[str] = Field(
        default=None, description="Additional query string (get list mode)"
    )
    count_only: bool = Field(default=False, description="Return count only (get list mode)")
    include_payload: bool = Field(
        default=False, description="get detail: also return each entry's full record XML (large)."
    )

    # Create + update (application and state are also list filters for get)
    name: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)
    application: Optional[str] = Field(
        default=None,
        description="App sys_id, x_scope or name. Required for create; filter for get",
    )
    state: Optional[str] = Field(
        default=None,
        description="update: in progress/ignore (complete is action=commit); get filter",
    )

    # Commit-specific
    commit_message: Optional[str] = Field(default=None)

    dry_run: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _retired_add_file(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("action") == "add_file":
            raise ValueError(_ADD_FILE_RETIRED)
        if isinstance(data, dict) and data.get("action") == "publish":
            raise ValueError(_PUBLISH_RETIRED)
        return data

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManageChangesetParams":
        if self.action == "get":
            pass
        elif self.action == "create":
            if not self.name:
                raise ValueError("name is required for action='create'")
            if not self.application:
                raise ValueError("application is required for action='create'")
        elif self.action == "update":
            if not self.changeset_id:
                raise ValueError("changeset_id is required for action='update'")
            if not any(getattr(self, f) is not None for f in _CHANGESET_UPDATE_FIELDS):
                raise ValueError("at least one field must be provided for action='update'")
        elif self.action in ("commit", "scan"):
            if not self.changeset_id:
                raise ValueError(f"changeset_id is required for action='{self.action}'")
        elif self.action == "set_parent":
            if not self.changeset_id:
                raise ValueError("changeset_id (the parent set) is required for 'set_parent'")
            kids = [str(i).strip().lower() for i in (self.child_ids or []) if str(i).strip()]
            if not kids:
                raise ValueError("child_ids is required for 'set_parent': update set sys_ids")
            bad = [i for i in kids if not _SYS_ID_RE.match(i)]
            if bad:
                raise ValueError(
                    "child_ids must be 32-character sys_ids, not names: " + ", ".join(bad[:5])
                )
            self.child_ids = list(dict.fromkeys(kids))
            if len(self.child_ids) > _cs_svc.MAX_PARENT_BATCH:
                raise ValueError(
                    f"at most {_cs_svc.MAX_PARENT_BATCH} sets per call; split the batch"
                )
        elif self.action in ("move_file", "remove_file"):
            if not self.changeset_id:
                raise ValueError(f"changeset_id (the source set) is required for '{self.action}'")
            ids = [str(i).strip() for i in (self.entry_ids or []) if str(i).strip()]
            if not ids:
                raise ValueError(
                    f"entry_ids is required for '{self.action}': the sys_update_xml sys_ids "
                    "listed under 'changes' by manage_changeset(action='get', changeset_id=...)"
                )
            if len(set(ids)) > _cs_svc.MAX_ENTRY_BATCH:
                raise ValueError(
                    f"at most {_cs_svc.MAX_ENTRY_BATCH} entries per call; split the batch"
                )
            bad = [i for i in ids if not _SYS_ID_RE.match(i)]
            if bad:
                raise ValueError(
                    "entry_ids must be 32-character sys_ids, not names or queries: "
                    + ", ".join(bad[:5])
                )
            self.entry_ids = list(dict.fromkeys(i.lower() for i in ids))
            if self.action == "move_file":
                if not self.target_changeset_id:
                    raise ValueError("target_changeset_id is required for 'move_file'")
                if self.target_changeset_id.strip() == self.changeset_id.strip():
                    raise ValueError("target_changeset_id is the same set as changeset_id")
        return self


@register_tool(
    name="manage_changeset",
    params=ManageChangesetParams,
    description=(
        "Get/create/update/scan/commit an update set (table: sys_update_set). commit scans first. "
        "move_file/remove_file take wrong entries out; set_parent batches sets under a parent. "
        "dry_run=true first."
    ),
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_changeset(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageChangesetParams,
) -> Dict[str, Any]:
    if params.action == "get":
        return _cs_svc.get(
            config,
            auth_manager,
            changeset_id=params.changeset_id,
            limit=params.limit,
            offset=params.offset,
            state=params.state,
            application=params.application,
            timeframe=params.timeframe,
            query=params.query,
            count_only=params.count_only,
            include_payload=params.include_payload,
        )
    if params.action == "create":
        # ManageChangesetParams validator guarantees these are present per action.
        assert params.name is not None
        assert params.application is not None
        return _cs_svc.create(
            config,
            auth_manager,
            name=params.name,
            application=params.application,
            description=params.description,
            dry_run=params.dry_run,
        )
    if params.action == "update":
        assert params.changeset_id is not None
        return _cs_svc.update(
            config,
            auth_manager,
            changeset_id=params.changeset_id,
            name=params.name,
            description=params.description,
            state=params.state,
            dry_run=params.dry_run,
        )
    if params.action == "scan":
        assert params.changeset_id is not None
        if params.dry_run:
            # Started by a GET, which the dry-run guard lets through as a read.
            return {
                "success": True,
                "dry_run": True,
                "written": False,
                "message": "dry_run: the scan was not started (it writes its own result "
                "records). Call action='scan' without dry_run to run it.",
            }
        return _cs_svc.scan(config, auth_manager, changeset_id=params.changeset_id.strip())
    if params.action == "commit":
        assert params.changeset_id is not None
        return _cs_svc.commit(
            config,
            auth_manager,
            changeset_id=params.changeset_id,
            commit_message=params.commit_message,
            confirm_other_author=params.confirm_other_author,
            confirm_scan=params.confirm_scan,
            dry_run=params.dry_run,
        )
    if params.action == "set_parent":
        assert params.changeset_id is not None
        assert params.child_ids is not None
        return _cs_svc.set_parent(
            config,
            auth_manager,
            parent_id=params.changeset_id.strip().lower(),
            child_ids=params.child_ids,
            confirm_other_author=params.confirm_other_author,
            dry_run=params.dry_run,
        )
    # move_file / remove_file
    assert params.changeset_id is not None
    assert params.entry_ids is not None
    return _cs_svc.change_entries(
        config,
        auth_manager,
        action=params.action,
        changeset_id=params.changeset_id.strip(),
        entry_ids=params.entry_ids,
        target_changeset_id=(params.target_changeset_id or "").strip() or None,
        confirm_remove=params.confirm_remove,
        confirm_other_author=params.confirm_other_author,
        dry_run=params.dry_run,
    )
