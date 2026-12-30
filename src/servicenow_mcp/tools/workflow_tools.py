"""
Workflow management tools for the ServiceNow MCP server.

This module provides tools for viewing and managing workflows in ServiceNow.
"""

import logging
import re
from typing import Any, ClassVar, Dict, List, Literal, Optional, Type, TypeVar

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools._preview import (
    build_create_preview,
    build_delete_preview,
    build_update_preview,
)
from servicenow_mcp.tools.sn_api import (
    count_response,
    invalidate_query_cache,
    sn_count,
    sn_query_all,
    sn_query_page,
)
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.registry import register_tool

logger = logging.getLogger(__name__)

# full_sequences, expected_sequences and activity_stages are the version's
# compiled graph: about 70% of a wf_workflow_version row (measured, 2.6 KB
# average), and nothing a version listing is read for. One version in full is a
# single sn_query away.
#
# Ordered by sys_created_on: this table has no `version` column. ORDERBYDESCversion
# was accepted and ignored (versionISEMPTY and versionISNOTEMPTY both match every
# row), so "latest" was whatever the server returned and offset paging could
# repeat or skip versions.
VERSION_LISTING_FIELDS = (
    "sys_id,name,workflow,published,active,checked_out,checked_out_by,validated,table,"
    "condition,condition_type,description,on_cancel,run_multiple,after_business_rules,"
    "order,stage_field,stage_order,schedule,timezone,expected_time,expected_time_type,"
    "relative_duration,pin_type,max_activity_count,requires_ert,not_cacheable,"
    "column_renderer,start,journal,sys_tags,sys_mod_count,sys_created_on,sys_created_by,"
    "sys_updated_on,sys_updated_by"
)
VERSION_FULL_RECORD_HINT = (
    "The compiled graph columns (full_sequences, expected_sequences, activity_stages) "
    "are left out. One version in full: sn_query(table='wf_workflow_version', "
    "query='sys_id=<version>')."
)

# Concurrent activity-order PATCHes per reorder — capped to stay within SN rate
# limits (mirrors sn_api._MAX_PARALLEL_PAGES).

# Type variable for Pydantic models
T = TypeVar("T", bound=BaseModel)


class ListWorkflowsParams(BaseModel):
    """Parameters for listing workflows."""

    limit: Optional[int] = Field(default=10, description="Maximum number of records to return")
    offset: Optional[int] = Field(default=0, description="Offset to start from")
    active: Optional[bool] = Field(default=None, description="Filter by active status")
    name: Optional[str] = Field(default=None, description="Filter by name (contains)")
    table: Optional[str] = Field(default=None, description="Table(s) it runs on, comma-separated")
    query: Optional[str] = Field(default=None, description="Additional query string")
    count_only: bool = Field(
        default=False,
        description="Return count only without fetching records. Uses lightweight Aggregate API.",
    )


class GetWorkflowDetailsParams(BaseModel):
    """Parameters for getting workflow details with optional versions and activities."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    include_versions: bool = Field(
        default=False,
        description="Include version history for this workflow",
    )
    include_activities: bool = Field(
        default=False,
        description="Include ordered activity list. Uses latest published version unless version_id is specified.",
    )
    version_id: Optional[str] = Field(
        default=None,
        description="Specific version sys_id to fetch activities for (only used with include_activities=true)",
    )


class CreateWorkflowParams(BaseModel):
    """Parameters for creating a new workflow."""

    name: str = Field(..., description="Name of the workflow")
    description: Optional[str] = Field(default=None, description="Description of the workflow")
    table: Optional[str] = Field(default=None, description="Table the workflow applies to")
    active: Optional[bool] = Field(default=True, description="Whether the workflow is active")
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional attributes for the workflow"
    )
    dry_run: bool = Field(
        default=False,
        description="Preview the record that would be created without executing.",
    )


class UpdateWorkflowParams(BaseModel):
    """Parameters for updating a workflow."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    name: Optional[str] = Field(default=None, description="Name of the workflow")
    description: Optional[str] = Field(default=None, description="Description of the workflow")
    table: Optional[str] = Field(default=None, description="Table the workflow applies to")
    active: Optional[bool] = Field(default=None, description="Whether the workflow is active")
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional attributes for the workflow"
    )
    dry_run: bool = Field(
        default=False,
        description="Preview field-level changes without executing.",
    )


class ActivateWorkflowParams(BaseModel):
    """Parameters for activating a workflow."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    dry_run: bool = Field(
        default=False,
        description="Preview the active-flag change without executing.",
    )


class DeactivateWorkflowParams(BaseModel):
    """Parameters for deactivating a workflow."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    dry_run: bool = Field(
        default=False,
        description="Preview the active-flag change without executing.",
    )


class AddWorkflowActivityParams(BaseModel):
    """Parameters for adding an activity to a workflow."""

    workflow_version_id: str = Field(..., description="Workflow version ID")
    name: str = Field(..., description="Name of the activity")
    description: Optional[str] = Field(default=None, description="Description of the activity")
    activity_type: str = Field(
        default=..., description="Type of activity (e.g., 'approval', 'task', 'notification')"
    )
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional attributes for the activity"
    )
    dry_run: bool = Field(
        default=False,
        description="Preview the activity that would be created without executing.",
    )


class UpdateWorkflowActivityParams(BaseModel):
    """Parameters for updating a workflow activity."""

    activity_id: str = Field(..., description="Activity ID or sys_id")
    name: Optional[str] = Field(default=None, description="Name of the activity")
    description: Optional[str] = Field(default=None, description="Description of the activity")
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional attributes for the activity"
    )
    dry_run: bool = Field(
        default=False,
        description="Preview field-level changes without executing.",
    )


class DeleteWorkflowActivityParams(BaseModel):
    """Parameters for deleting a workflow activity."""

    activity_id: str = Field(..., description="Activity ID or sys_id")
    dry_run: bool = Field(
        default=False,
        description="Preview deletion scope without executing.",
    )


class ReorderWorkflowActivitiesParams(BaseModel):
    """Parameters for reordering workflow activities."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    activity_ids: List[str] = Field(..., description="List of activity IDs in the desired order")
    dry_run: bool = Field(
        default=False,
        description="Preview planned order changes without executing.",
    )


class ListWorkflowVersionsParams(BaseModel):
    """Parameters for listing workflow versions."""

    workflow_id: str = Field(..., description="Workflow sys_id")
    limit: int = Field(default=20, description="Maximum number of versions to return")
    offset: int = Field(default=0, description="Pagination offset")
    published_only: bool = Field(
        default=False,
        description="Only return published versions",
    )


class GetWorkflowActivitiesParams(BaseModel):
    """Parameters for getting workflow activities."""

    workflow_id: str = Field(
        ...,
        description="Workflow sys_id. Used to find the latest published version unless version_id is specified.",
    )
    version_id: Optional[str] = Field(
        default=None,
        description="Specific version sys_id. If omitted, uses the latest published version.",
    )
    limit: int = Field(default=100, description="Maximum number of activities to return")


class DeleteWorkflowParams(BaseModel):
    """Parameters for deleting a workflow."""

    workflow_id: str = Field(..., description="Workflow ID or sys_id")
    dry_run: bool = Field(
        default=False,
        description="Preview deletion scope without executing.",
    )
    force: bool = Field(
        default=False,
        description="Delete even if running workflow contexts reference this workflow.",
    )


def _unwrap_params(params: Any, param_class: Type[T]) -> Dict[str, Any]:
    """
    Unwrap parameters if they're wrapped in a Pydantic model.
    This helps handle cases where the parameters are passed as a model instead of a dict.
    """
    if isinstance(params, dict):
        return params
    if isinstance(params, param_class):
        return params.model_dump(exclude_none=True)
    return params


_VERSION_FILTER_CAP = 2000
_WORKFLOW_LIST_FIELDS = (
    "sys_id,name,description,table,template,access,sys_scope.scope,sys_updated_on,sys_updated_by"
)


def _attach_published_version(
    server_config: ServerConfig, auth_manager: AuthManager, rows: List[Dict[str, Any]]
) -> None:
    """Stamp each workflow row with what its published version says.

    `published_version` is "none" only when the read covered the row and found
    nothing; an unread one says "unread", never "none".
    """
    ids = [str(r.get("sys_id") or "") for r in rows if r.get("sys_id")]
    if not ids:
        return
    try:
        versions = sn_query_all(
            server_config,
            auth_manager,
            table="wf_workflow_version",
            query=f"published=true^workflowIN{','.join(ids)}",
            fields="sys_id,workflow,table,condition,active",
            page_size=100,
            max_records=_VERSION_FILTER_CAP,
            display_value=False,
            fail_silently=False,
            parallel=False,
        )
    except Exception as e:
        logger.warning("published-version read failed: %s", e)
        for r in rows:
            r["published_version"] = "unread"
        return
    by_wf = {str(v.get("workflow") or ""): v for v in versions}
    for r in rows:
        v = by_wf.get(str(r.get("sys_id") or ""))
        if not v:
            r["published_version"] = "none"
            continue
        r["published_version"] = v.get("sys_id", "")
        r["run_table"] = v.get("table", "")
        r["run_condition"] = v.get("condition", "")
        r["active"] = v.get("active", "")


def list_workflows(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    List workflows from ServiceNow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for listing workflows

    Returns:
        Dictionary containing the list of workflows
    """
    params = _unwrap_params(params, ListWorkflowsParams)

    # Build query string
    query_parts = []

    # `active` and the run table are NOT wf_workflow facts. wf_workflow has no
    # `active` column (measured live: the condition was dropped and every
    # workflow came back), and its `table` is blank on most records — the table
    # a workflow runs on, and whether it is active, sit on its published
    # wf_workflow_version. Filtering the parent by `table` found 4 of the 9
    # workflows running on the catalog tables. Resolve both through the version.
    tables = [t.strip() for t in str(params.get("table") or "").split(",") if t.strip()]
    if params.get("active") is not None or tables:
        version_q = ["published=true"]
        if params.get("active") is not None:
            version_q.append(f"active={str(params['active']).lower()}")
        if tables:
            version_q.append(f"tableIN{','.join(tables)}")
        try:
            versions = sn_query_all(
                server_config,
                auth_manager,
                table="wf_workflow_version",
                query="^".join(version_q),
                fields="workflow",
                page_size=100,
                max_records=_VERSION_FILTER_CAP,
                display_value=False,
                fail_silently=False,
                parallel=False,
            )
        except Exception as e:
            return {"success": False, "error": f"Could not resolve active/table filter: {e}"}
        ids = sorted({str(v.get("workflow") or "") for v in versions if v.get("workflow")})
        if not ids:
            return {
                "workflows": [],
                "count": 0,
                "total": 0,
                "note": "No PUBLISHED workflow version matches active/table.",
            }
        query_parts.append(f"sys_idIN{','.join(ids)}")

    if params.get("name"):
        query_parts.append(f"nameLIKE{params['name']}")

    if params.get("query"):
        query_parts.append(params["query"])

    query_string = "^".join(query_parts) if query_parts else ""

    if params.get("count_only"):
        return count_response(
            server_config, auth_manager, "wf_workflow", query_string, what="workflows"
        )

    # Make the API request
    try:
        rows, total = sn_query_page(
            server_config,
            auth_manager,
            table="wf_workflow",
            query=query_string,
            fields=_WORKFLOW_LIST_FIELDS,
            limit=params.get("limit", 10),
            offset=params.get("offset", 0),
            display_value=False,
            fail_silently=False,
        )
        _attach_published_version(server_config, auth_manager, rows)
        return {
            "workflows": rows,
            "count": len(rows),
            "total": total or 0,
            "note": (
                "run_table / run_condition / active come from the published version "
                "(wf_workflow.table is often blank). Full graph: action='export'."
            ),
        }
    except Exception as e:
        logger.error(f"Error listing workflows: {e}")
        return {"success": False, "error": str(e)}


def get_workflow_details(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Get workflow details, optionally including versions and activities."""
    params = _unwrap_params(params, GetWorkflowDetailsParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    try:
        rows, _ = sn_query_page(
            server_config,
            auth_manager,
            table="wf_workflow",
            query=f"sys_id={workflow_id}",
            fields="",
            limit=1,
            offset=0,
            display_value=False,
            fail_silently=False,
        )
        if not rows:
            return {"success": False, "error": f"Workflow {workflow_id} not found"}

        result: Dict[str, Any] = {"workflow": rows[0]}

        if params.get("include_versions"):
            result["versions"] = _fetch_workflow_versions(server_config, auth_manager, workflow_id)
            result["versions_full_record"] = VERSION_FULL_RECORD_HINT

        if params.get("include_activities"):
            act_result = _fetch_workflow_activities(
                server_config, auth_manager, workflow_id, params.get("version_id")
            )
            result.update(act_result)

        return result
    except Exception as e:
        logger.error(f"Error getting workflow details: {e}")
        return {"success": False, "error": str(e)}


def _fetch_workflow_versions(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    workflow_id: str,
) -> List[Dict[str, Any]]:
    """Fetch version history for a workflow (internal helper)."""
    rows, _ = sn_query_page(
        server_config,
        auth_manager,
        table="wf_workflow_version",
        query=f"workflow={workflow_id}",
        fields=VERSION_LISTING_FIELDS,
        limit=20,
        offset=0,
        orderby="-sys_created_on",
        display_value=False,
        fail_silently=False,
    )
    return rows


_ACTIVITY_READ_CAP = 1000


def _fetch_workflow_activities(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    workflow_id: str,
    version_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch activities for a workflow version (internal helper).

    If version_id is not provided, uses the latest published version.
    """
    if not version_id:
        versions, _ = sn_query_page(
            server_config,
            auth_manager,
            table="wf_workflow_version",
            query=f"workflow={workflow_id}^published=true",
            fields="sys_id",
            limit=1,
            offset=0,
            orderby="-sys_created_on",
            display_value=False,
            fail_silently=False,
        )
        if not versions:
            return {
                "activities": [],
                "activities_error": f"No published versions found for workflow {workflow_id}",
            }
        version_id = versions[0]["sys_id"]

    # wf_activity has no `order` column (verified live — ServiceNow ignored the
    # sort it was asked for), and run order is the wf_transition graph anyway.
    # Page through everything and say whether the read covered it.
    activities = sn_query_all(
        server_config,
        auth_manager,
        table="wf_activity",
        query=f"workflow_version={version_id}",
        fields="",
        page_size=100,
        max_records=_ACTIVITY_READ_CAP,
        display_value=False,
        fail_silently=False,
        parallel=False,
    )
    return {
        "activities": activities,
        "activity_count": len(activities),
        "complete": len(activities) < _ACTIVITY_READ_CAP,
        "version_id": version_id,
        "note": (
            "Unordered: run order is the wf_transition graph, and each activity's logic is in "
            "sys_variable_value. For both, use action='export'."
        ),
    }


def create_workflow(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Create a new workflow in ServiceNow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for creating a workflow

    Returns:
        Dict[str, Any]: Created workflow details
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, CreateWorkflowParams)

    # Validate required parameters
    if not params.get("name"):
        return {"success": False, "error": "Workflow name is required"}

    # Prepare data for the API request
    data = {
        "name": params["name"],
    }

    if params.get("description"):
        data["description"] = params["description"]

    if params.get("table"):
        data["table"] = params["table"]

    # `active` is NOT sent: wf_workflow has no such column, so it was accepted,
    # dropped and reported as saved. Activation is a property of a VERSION —
    # see activate_workflow / _published_version — and quietly writing nothing
    # here is what made that invisible.
    ignored_active = params.get("active") is not None

    if params.get("attributes"):
        # Add any additional attributes
        data.update(params["attributes"])

    if params.get("dry_run"):
        return build_create_preview(table="wf_workflow", proposed=data)

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_workflow"

        response = auth_manager.make_request("POST", url, headers=headers, json=data)
        response.raise_for_status()

        result = response.json()
        invalidate_query_cache(table="wf_workflow")
        response_body: Dict[str, Any] = {
            "workflow": result.get("result", {}),
            "message": "Workflow created successfully",
        }
        if ignored_active:
            response_body["notice"] = (
                "active is not a wf_workflow column and was not written — a legacy "
                "workflow is activated by publishing a version (activate_workflow)."
            )
        return response_body
    except Exception as e:
        logger.error(f"Error creating workflow: {e}")
        return {"success": False, "error": str(e)}


def update_workflow(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Update an existing workflow in ServiceNow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for updating a workflow

    Returns:
        Dict[str, Any]: Updated workflow details
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, UpdateWorkflowParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    # Prepare data for the API request
    data = {}

    if params.get("name"):
        data["name"] = params["name"]

    if params.get("description") is not None:
        data["description"] = params["description"]

    if params.get("table"):
        data["table"] = params["table"]

    # `active` is NOT sent: wf_workflow has no such column, so it was accepted,
    # dropped and reported as saved. Activation is a property of a VERSION —
    # see activate_workflow / _published_version — and quietly writing nothing
    # here is what made that invisible.
    ignored_active = params.get("active") is not None

    if params.get("attributes"):
        # Add any additional attributes
        data.update(params["attributes"])

    if not data:
        return {"success": False, "error": "No update parameters provided"}

    if params.get("dry_run"):
        return build_update_preview(
            server_config,
            auth_manager,
            table="wf_workflow",
            sys_id=workflow_id,
            proposed=data,
            identifier_fields=["name", "active", "published"],
        )

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_workflow/{workflow_id}"

        response = auth_manager.make_request("PATCH", url, headers=headers, json=data)
        response.raise_for_status()

        result = response.json()
        invalidate_query_cache(table="wf_workflow")
        response_body: Dict[str, Any] = {
            "workflow": result.get("result", {}),
            "message": "Workflow updated successfully",
        }
        if ignored_active:
            response_body["notice"] = (
                "active is not a wf_workflow column and was not written — a legacy "
                "workflow is activated by publishing a version (activate_workflow)."
            )
        return response_body
    except Exception as e:
        logger.error(f"Error updating workflow: {e}")
        return {"success": False, "error": str(e)}


def _published_version(
    server_config: ServerConfig, auth_manager: AuthManager, workflow_id: str
) -> Dict[str, Any]:
    """The live version of a legacy workflow, and the versions available.

    `wf_workflow` has NO `active` column. Activation lives on
    `wf_workflow_version.published`, and it is genuinely the marker: measured
    across 51 workflows on a live instance, `published` is true on exactly ONE
    version per workflow (48 of them) or none (3) — never two. `active` on the
    same table is not that signal at all; one workflow carried four active
    versions with none published.

    So activate/deactivate must move `published` on a VERSION, and the
    zero-or-one invariant has to be preserved rather than assumed.
    """
    try:
        versions, _ = sn_query_page(
            server_config,
            auth_manager,
            table="wf_workflow_version",
            query=f"workflow={workflow_id}^ORDERBYDESCsys_created_on",
            fields="sys_id,name,published,active,sys_created_on",
            limit=50,
            offset=0,
            display_value=False,
            fail_silently=False,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller
        return {"error": f"Could not read workflow versions: {exc}"}
    published = [v for v in versions if str(v.get("published")).lower() == "true"]
    return {"versions": versions, "published": published}


def _set_version_published(
    server_config: ServerConfig, auth_manager: AuthManager, version_id: str, value: bool
) -> Dict[str, Any]:
    """PATCH one version's `published` flag and read the result back."""
    url = f"{server_config.instance_url}/api/now/table/wf_workflow_version/{version_id}"
    response = auth_manager.make_request(
        "PATCH",
        url,
        headers=auth_manager.get_headers(),
        json={"published": str(value).lower()},
    )
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or "result" not in body:
        return {"error": "The response was not the expected JSON — re-authenticate and retry."}
    invalidate_query_cache(table="wf_workflow_version")
    return {"result": body["result"]}


def activate_workflow(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Publish a legacy workflow's newest version. See :func:`_published_version`."""
    params = _unwrap_params(params, ActivateWorkflowParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    state = _published_version(server_config, auth_manager, workflow_id)
    if "error" in state:
        return {"success": False, **state}
    versions, published = state["versions"], state["published"]
    if not versions:
        return {
            "success": False,
            "error": "NO_VERSIONS",
            "message": f"No wf_workflow_version rows for workflow {workflow_id}.",
        }
    if published:
        return {
            "success": True,
            "already_published": published[0]["sys_id"],
            "message": "Already active: a version of this workflow is published.",
        }

    target = versions[0]  # newest first
    if params.get("dry_run"):
        return {
            "dry_run": True,
            "table": "wf_workflow_version",
            "sys_id": target["sys_id"],
            "proposed_changes": {"published": "true"},
            "note": f"newest of {len(versions)} version(s), created {target.get('sys_created_on')}",
        }

    try:
        written = _set_version_published(server_config, auth_manager, target["sys_id"], True)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Error activating workflow: {exc}")
        return {"success": False, "error": str(exc)}
    if "error" in written:
        return {"success": False, **written}
    return {
        "success": True,
        "version": written["result"],
        "message": f"Published version {target['sys_id']} of {len(versions)}.",
    }


def deactivate_workflow(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Unpublish the live version of a legacy workflow."""
    params = _unwrap_params(params, DeactivateWorkflowParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    state = _published_version(server_config, auth_manager, workflow_id)
    if "error" in state:
        return {"success": False, **state}
    published = state["published"]
    if not published:
        return {
            "success": True,
            "message": "Already inactive: no published version for this workflow.",
        }
    if len(published) > 1:
        # The measured invariant is one published version. More than one means
        # this instance does not hold to it, and guessing which to retire could
        # take down the wrong one.
        return {
            "success": False,
            "error": "AMBIGUOUS_PUBLISHED_VERSION",
            "message": f"{len(published)} published versions; expected at most one.",
            "candidates": [v["sys_id"] for v in published],
        }

    target = published[0]
    if params.get("dry_run"):
        return {
            "dry_run": True,
            "table": "wf_workflow_version",
            "sys_id": target["sys_id"],
            "proposed_changes": {"published": "false"},
        }

    try:
        written = _set_version_published(server_config, auth_manager, target["sys_id"], False)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Error deactivating workflow: {exc}")
        return {"success": False, "error": str(exc)}
    if "error" in written:
        return {"success": False, **written}
    return {
        "success": True,
        "version": written["result"],
        "message": f"Unpublished version {target['sys_id']}.",
    }


_SYS_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def _resolve_activity_definition(
    server_config: ServerConfig, auth_manager: AuthManager, activity_type: str
) -> Dict[str, Any]:
    """Turn an activity TYPE NAME into the reference wf_activity actually stores.

    The column is `activity_definition`, a reference to `wf_element_definition`.
    The old code assigned the name to `activity_type`, which is not a column on
    wf_activity at all: ServiceNow accepted the write, dropped the field, and the
    tool reported an activity created with a type it never had.

    A name that matches nothing, or matches several definitions, returns the
    candidates rather than a guess — picking one would attach the wrong
    behaviour to a workflow step, which is not something to be casual about.
    """
    if _SYS_ID_RE.match(activity_type.strip()):
        return {"sys_id": activity_type.strip()}
    try:
        exact, _ = sn_query_page(
            server_config,
            auth_manager,
            table="wf_element_definition",
            query=f"name={activity_type}",
            fields="sys_id,name",
            limit=5,
            offset=0,
            display_value=False,
            fail_silently=False,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller
        return {"error": f"Could not resolve activity_type: {exc}"}
    if len(exact) == 1:
        return {"sys_id": exact[0]["sys_id"]}
    if len(exact) > 1:
        return {
            "error": f"'{activity_type}' matches {len(exact)} activity definitions",
            "candidates": [r.get("name") for r in exact],
        }
    near, _ = sn_query_page(
        server_config,
        auth_manager,
        table="wf_element_definition",
        query=f"nameLIKE{activity_type}",
        fields="sys_id,name",
        limit=8,
        offset=0,
        display_value=False,
        fail_silently=True,
    )
    return {
        "error": f"No activity definition named '{activity_type}'",
        "candidates": [r.get("name") for r in near],
    }


def add_workflow_activity(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Add a new activity to a workflow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for adding a workflow activity

    Returns:
        Dict[str, Any]: Added workflow activity details
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, AddWorkflowActivityParams)

    # Validate required parameters
    workflow_version_id = params.get("workflow_version_id")
    if not workflow_version_id:
        return {"success": False, "error": "Workflow version ID is required"}

    activity_name = params.get("name")
    if not activity_name:
        return {"success": False, "error": "Activity name is required"}

    # Prepare data for the API request
    data = {
        "workflow_version": workflow_version_id,
        "name": activity_name,
    }

    if params.get("description"):
        # wf_activity keeps free text in `notes`; `description` is not a column
        # on it and was dropped from the write without any error.
        data["notes"] = params["description"]

    if params.get("activity_type"):
        resolved = _resolve_activity_definition(
            server_config, auth_manager, str(params["activity_type"])
        )
        if "sys_id" not in resolved:
            return {"success": False, **resolved}
        data["activity_definition"] = resolved["sys_id"]

    if params.get("attributes"):
        # Add any additional attributes
        data.update(params["attributes"])

    if params.get("dry_run"):
        return build_create_preview(table="wf_activity", proposed=data)

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_activity"

        response = auth_manager.make_request("POST", url, headers=headers, json=data)
        response.raise_for_status()

        result = response.json()
        invalidate_query_cache(table="wf_activity")
        return {
            "activity": result.get("result", {}),
            "message": "Workflow activity added successfully",
        }
    except Exception as e:
        logger.error(f"Error adding workflow activity: {e}")
        return {"success": False, "error": str(e)}


def update_workflow_activity(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Update an existing activity in a workflow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for updating a workflow activity

    Returns:
        Dict[str, Any]: Updated workflow activity details
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, UpdateWorkflowActivityParams)

    activity_id = params.get("activity_id")
    if not activity_id:
        return {"success": False, "error": "Activity ID is required"}

    # Prepare data for the API request
    data = {}

    if params.get("name"):
        data["name"] = params["name"]

    if params.get("description") is not None:
        # wf_activity keeps free text in `notes` — see add_workflow_activity().
        data["notes"] = params["description"]

    if params.get("attributes"):
        # Add any additional attributes
        data.update(params["attributes"])

    if not data:
        return {"success": False, "error": "No update parameters provided"}

    if params.get("dry_run"):
        return build_update_preview(
            server_config,
            auth_manager,
            table="wf_activity",
            sys_id=activity_id,
            proposed=data,
            identifier_fields=["name", "activity_definition", "workflow_version"],
        )

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_activity/{activity_id}"

        response = auth_manager.make_request("PATCH", url, headers=headers, json=data)
        response.raise_for_status()

        result = response.json()
        invalidate_query_cache(table="wf_activity")
        return {
            "activity": result.get("result", {}),
            "message": "Activity updated successfully",
        }
    except Exception as e:
        logger.error(f"Error updating workflow activity: {e}")
        return {"success": False, "error": str(e)}


def delete_workflow_activity(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Delete an activity from a workflow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for deleting a workflow activity

    Returns:
        Dict[str, Any]: Result of the deletion operation
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, DeleteWorkflowActivityParams)

    activity_id = params.get("activity_id")
    if not activity_id:
        return {"success": False, "error": "Activity ID is required"}

    if params.get("dry_run"):
        return build_delete_preview(
            server_config,
            auth_manager,
            table="wf_activity",
            sys_id=activity_id,
            identifier_fields=["name", "activity_definition", "workflow_version"],
        )

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_activity/{activity_id}"

        response = auth_manager.make_request("DELETE", url, headers=headers)
        response.raise_for_status()

        invalidate_query_cache(table="wf_activity")
        return {
            "message": "Activity deleted successfully",
            "activity_id": activity_id,
        }
    except Exception as e:
        logger.error(f"Error deleting workflow activity: {e}")
        return {"success": False, "error": str(e)}


# `wf_activity` has no `order` column — not on the table and not anywhere on its
# inheritance chain. Measured on a live instance: filtering `order=999999`
# returns all 786 rows, because ServiceNow drops a condition naming a field it
# does not have, and a PATCH setting one is accepted and ignored.
#
# So this tool sent N PATCHes, every one returned 200, `raise_for_status` passed,
# and it reported "Activities reordered" having changed nothing. It had tests —
# for round-trip counts, for parallelism, for partial-failure honesty — and all
# of them passed against a mock that echoed the field back.
#
# Legacy workflow execution order is not a scalar. It is the `wf_transition`
# graph (from -> to, with conditions); `x`/`y` on wf_activity are canvas
# coordinates, not sequence. Reordering therefore means rewiring transitions —
# a different and considerably more dangerous operation than this signature
# describes — so this refuses rather than pretending, and names what actually
# decides the order.
_WF_ACTIVITY_HAS_NO_ORDER: Dict[str, Any] = {
    "success": False,
    "error": "REORDER_NOT_SUPPORTED",
    "message": (
        "wf_activity has no 'order' field, so there is nothing to set: the PATCHes "
        "this tool used to send were accepted and ignored, and it reported success "
        "for a change that never happened. Execution order in a legacy workflow is "
        "the wf_transition graph (from -> to), not a number on the activity. Rewire "
        "the transitions in the Workflow Editor, or ask for transition editing to "
        "be built."
    ),
    "next": (
        "manage_workflow(action='get_activities', workflow_id=...) lists the "
        "activities; wf_transition holds the order."
    ),
}


def reorder_workflow_activities(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Refuse to 'reorder' legacy workflow activities. See the note above."""
    params = _unwrap_params(params, ReorderWorkflowActivitiesParams)

    if not params.get("workflow_id"):
        return {"success": False, "error": "Workflow ID is required"}
    if not params.get("activity_ids"):
        return {"success": False, "error": "Activity IDs are required"}
    # dry_run is not honoured separately: a preview of writes that cannot land
    # is the same false report one step earlier.
    return dict(_WF_ACTIVITY_HAS_NO_ORDER)


def delete_workflow(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Delete a workflow from ServiceNow.

    Args:
        auth_manager: Authentication manager
        server_config: Server configuration
        params: Parameters for deleting a workflow

    Returns:
        Dict[str, Any]: Result of the deletion operation
    """
    # Unwrap parameters if needed
    params = _unwrap_params(params, DeleteWorkflowParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    if params.get("dry_run"):
        return build_delete_preview(
            server_config,
            auth_manager,
            table="wf_workflow",
            sys_id=workflow_id,
            identifier_fields=["name", "description", "active", "published"],
            dependency_checks=[
                {"table": "wf_workflow_version", "field": "workflow", "label": "versions"},
                {
                    "table": "wf_activity",
                    "field": "workflow_version.workflow",
                    "label": "activities",
                },
                {"table": "wf_context", "field": "workflow", "label": "running_contexts"},
            ],
        )

    # The dry-run preview surfaces running contexts; enforce it on the live
    # delete too — deleting a workflow out from under active contexts orphans
    # them. Fail-open when the count can't run (no read access, transient error).
    if not params.get("force"):
        try:
            active_contexts = sn_count(
                server_config,
                auth_manager,
                table="wf_context",
                query=f"workflow={workflow_id}^active=true",
            )
        except Exception:  # noqa: BLE001
            active_contexts = None
        if active_contexts:
            return {
                "error": f"{active_contexts} active workflow context(s) are still running "
                "against this workflow — delete blocked, nothing was deleted.",
                "active_contexts": active_contexts,
                "hint": "Run with dry_run=true to see the full dependency scope; "
                "pass force=true to delete anyway.",
            }

    # Make the API request
    try:
        headers = auth_manager.get_headers()
        url = f"{server_config.instance_url}/api/now/table/wf_workflow/{workflow_id}"

        response = auth_manager.make_request("DELETE", url, headers=headers)
        response.raise_for_status()

        invalidate_query_cache(table="wf_workflow")
        return {
            "message": f"Workflow {workflow_id} deleted successfully",
            "workflow_id": workflow_id,
        }
    except Exception as e:
        logger.error(f"Error deleting workflow: {e}")
        return {"success": False, "error": str(e)}


def list_workflow_versions(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """List version history for a workflow."""
    params = _unwrap_params(params, ListWorkflowVersionsParams)

    workflow_id = params.get("workflow_id")
    if not workflow_id:
        return {"success": False, "error": "Workflow ID is required"}

    query = f"workflow={workflow_id}"
    if params.get("published_only"):
        query += "^published=true"

    try:
        rows, total = sn_query_page(
            server_config,
            auth_manager,
            table="wf_workflow_version",
            query=query,
            fields=VERSION_LISTING_FIELDS,
            limit=params.get("limit", 20),
            offset=params.get("offset", 0),
            orderby="-sys_created_on",
            display_value=False,
            fail_silently=False,
        )
        return {
            "versions": rows,
            "count": len(rows),
            "total": total or 0,
            "workflow_id": workflow_id,
            "full_record": VERSION_FULL_RECORD_HINT,
        }
    except Exception as e:
        logger.error(f"Error listing workflow versions: {e}")
        return {"success": False, "error": str(e)}


def get_workflow_activities(
    server_config: ServerConfig,
    auth_manager: AuthManager,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Get activities for a workflow version."""
    params = _unwrap_params(params, GetWorkflowActivitiesParams)

    workflow_id = params.get("workflow_id")
    version_id = params.get("version_id")
    if not workflow_id and not version_id:
        return {"success": False, "error": "workflow_id or version_id is required"}

    try:
        result = _fetch_workflow_activities(
            server_config, auth_manager, workflow_id or "", version_id
        )
        if workflow_id:
            result["workflow_id"] = workflow_id
        return result
    except Exception as e:
        logger.error(f"Error getting workflow activities: {e}")
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# manage_workflow — bundled CRUD + lifecycle + activity ops for wf_workflow
# ---------------------------------------------------------------------------

_WORKFLOW_UPDATE_FIELDS = ("name", "description", "table", "active", "attributes")
_ACTIVITY_UPDATE_FIELDS = ("activity_name", "activity_description", "attributes")


class ManageWorkflowParams(BaseModel):
    """Manage workflows + activities — table: wf_workflow / wf_activity.

    Required per action:
      create:             name
      update:             workflow_id, at least one workflow field
      activate:           workflow_id
      deactivate:         workflow_id
      delete:             workflow_id
      add_activity:       workflow_version_id, activity_name, activity_type
      update_activity:    activity_id, at least one activity field
      delete_activity:    activity_id
      reorder_activities: NOT SUPPORTED — wf_activity has no order field
      export:             workflow_id (version_id optional) — full graph to disk
      verify:             workflow_id — did the exported script edits reach the server
    """

    action: Literal[
        "list",
        "get",
        "list_versions",
        "get_activities",
        "export",
        "verify",
        "create",
        "update",
        "activate",
        "deactivate",
        "delete",
        "add_activity",
        "update_activity",
        "delete_activity",
        "reorder_activities",
    ] = Field(...)

    # Workflow identifier
    workflow_id: Optional[str] = Field(default=None)
    workflow_version_id: Optional[str] = Field(default=None, description="add_activity")

    # list/get params
    limit: int = Field(default=10, description="Max records")
    offset: int = Field(default=0, description="Pagination offset")
    query: Optional[str] = Field(default=None, description="Additional query string")
    count_only: bool = Field(default=False, description="Return count only")
    include_versions: bool = Field(default=False, description="Include version history")
    include_activities: bool = Field(default=False, description="Include activity list")
    version_id: Optional[str] = Field(default=None, description="Specific version for activities")
    published_only: bool = Field(default=False, description="Only published versions")
    output_dir: Optional[str] = Field(
        default=None,
        description="export/verify: omit — the default path is canonical and reused.",
    )

    # Activity identifier
    activity_id: Optional[str] = Field(default=None)

    # Workflow create/update fields
    name: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)
    table: Optional[str] = Field(
        default=None,
        description="list: table(s) it runs on, comma-separated; create/update: its table",
    )
    active: Optional[bool] = Field(default=None)
    attributes: Optional[Dict[str, Any]] = Field(default=None)

    # Activity-specific (prefixed to avoid clashing with workflow `name`/`description`)
    activity_name: Optional[str] = Field(default=None)
    activity_description: Optional[str] = Field(default=None)
    activity_type: Optional[str] = Field(default=None, description="add_activity only")

    # reorder_activities
    activity_ids: Optional[List[str]] = Field(default=None)

    dry_run: bool = Field(default=False)
    force: bool = Field(
        default=False,
        description="delete: proceed even with running workflow contexts",
    )

    _FIELDS_BY_ACTION: ClassVar[Dict[str, frozenset]] = {
        "list": frozenset({"limit", "offset", "query", "count_only", "active", "name", "table"}),
        "get": frozenset({"workflow_id", "include_versions", "include_activities"}),
        "list_versions": frozenset({"workflow_id", "published_only"}),
        "get_activities": frozenset({"workflow_id", "version_id"}),
        "export": frozenset({"workflow_id", "version_id", "output_dir"}),
        "verify": frozenset({"workflow_id", "output_dir"}),
        "create": frozenset({"name", "description", "table", "active", "attributes", "dry_run"}),
        "update": frozenset(
            {"workflow_id", "name", "description", "table", "active", "attributes", "dry_run"}
        ),
        "activate": frozenset({"workflow_id", "dry_run"}),
        "deactivate": frozenset({"workflow_id", "dry_run"}),
        "delete": frozenset({"workflow_id", "dry_run", "force"}),
        "add_activity": frozenset(
            {
                "workflow_version_id",
                "activity_name",
                "activity_description",
                "activity_type",
                "dry_run",
            }
        ),
        "update_activity": frozenset(
            {"activity_id", "activity_name", "activity_description", "dry_run"}
        ),
        "delete_activity": frozenset({"activity_id", "dry_run"}),
        "reorder_activities": frozenset({"workflow_id", "activity_ids", "dry_run"}),
    }

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManageWorkflowParams":
        a = self.action
        if a == "list":
            pass
        elif a == "get_activities":
            if not self.workflow_id and not self.version_id:
                raise ValueError(
                    "workflow_id or version_id is required for action='get_activities'"
                )
        elif a in ("get", "list_versions", "export", "verify"):
            if not self.workflow_id:
                raise ValueError(f"workflow_id is required for action='{a}'")
        elif a == "create":
            if not self.name:
                raise ValueError("name is required for action='create'")
        elif a == "update":
            if not self.workflow_id:
                raise ValueError("workflow_id is required for action='update'")
            if not any(getattr(self, f) is not None for f in _WORKFLOW_UPDATE_FIELDS):
                raise ValueError("at least one field must be provided for action='update'")
        elif a in ("activate", "deactivate", "delete"):
            if not self.workflow_id:
                raise ValueError(f"workflow_id is required for action='{a}'")
        elif a == "add_activity":
            if not self.workflow_version_id:
                raise ValueError("workflow_version_id is required for action='add_activity'")
            if not self.activity_name:
                raise ValueError("activity_name is required for action='add_activity'")
            if not self.activity_type:
                raise ValueError("activity_type is required for action='add_activity'")
        elif a == "update_activity":
            if not self.activity_id:
                raise ValueError("activity_id is required for action='update_activity'")
            if not any(getattr(self, f) is not None for f in _ACTIVITY_UPDATE_FIELDS):
                raise ValueError("at least one field must be provided for action='update_activity'")
        elif a == "delete_activity":
            if not self.activity_id:
                raise ValueError("activity_id is required for action='delete_activity'")
        elif a == "reorder_activities":
            if not self.workflow_id:
                raise ValueError("workflow_id is required for action='reorder_activities'")
            if not self.activity_ids:
                raise ValueError("activity_ids is required for action='reorder_activities'")
        return self


@register_tool(
    name="manage_workflow",
    params=ManageWorkflowParams,
    description="LEGACY Workflow engine ONLY (wf_workflow/wf_activity); export writes a version's full graph to disk; verify checks edits applied in the editor. Flow Designer -> manage_flow_designer.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_workflow(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManageWorkflowParams,
) -> Dict[str, Any]:
    # All sub-functions share signature (config, auth_manager, params: dict).
    # The dispatcher's job is to pick the action, project ManageWorkflowParams
    # to the relevant dict subset, and forward. Per-action required fields are
    # already enforced by ManageWorkflowParams' model_validator at construction,
    # so the asserts below exist purely to narrow Optional types for mypy.
    a = params.action
    if a == "list":
        return list_workflows(
            config,
            auth_manager,
            {
                "name": params.name,
                "active": params.active,
                "table": params.table,
                "query": params.query,
                "limit": params.limit,
                "offset": params.offset,
                "count_only": params.count_only,
            },
        )
    if a == "get":
        assert params.workflow_id is not None
        return get_workflow_details(
            config,
            auth_manager,
            {
                "workflow_id": params.workflow_id,
                "include_versions": params.include_versions,
                "include_activities": params.include_activities,
                "version_id": params.version_id,
            },
        )
    if a == "list_versions":
        assert params.workflow_id is not None
        return list_workflow_versions(
            config,
            auth_manager,
            {
                "workflow_id": params.workflow_id,
                "limit": params.limit,
                "offset": params.offset,
                "published_only": params.published_only,
            },
        )
    if a == "get_activities":
        return get_workflow_activities(
            config,
            auth_manager,
            {"workflow_id": params.workflow_id, "version_id": params.version_id},
        )
    if a == "export":
        assert params.workflow_id is not None
        from servicenow_mcp.tools.workflow_export import export_workflow

        return export_workflow(
            config, auth_manager, params.workflow_id, params.version_id, params.output_dir
        )
    if a == "verify":
        assert params.workflow_id is not None
        from servicenow_mcp.tools.workflow_verify import verify_workflow

        return verify_workflow(config, auth_manager, params.workflow_id, params.output_dir)
    if a == "create":
        assert params.name is not None
        create_kwargs: Dict[str, Any] = {"name": params.name, "dry_run": params.dry_run}
        for f in ("description", "table", "active", "attributes"):
            v = getattr(params, f)
            if v is not None:
                create_kwargs[f] = v
        return create_workflow(config, auth_manager, create_kwargs)
    if a == "update":
        assert params.workflow_id is not None
        update_kwargs: Dict[str, Any] = {
            "workflow_id": params.workflow_id,
            "dry_run": params.dry_run,
        }
        for f in _WORKFLOW_UPDATE_FIELDS:
            v = getattr(params, f)
            if v is not None:
                update_kwargs[f] = v
        return update_workflow(config, auth_manager, update_kwargs)
    if a == "activate":
        assert params.workflow_id is not None
        return activate_workflow(
            config,
            auth_manager,
            {"workflow_id": params.workflow_id, "dry_run": params.dry_run},
        )
    if a == "deactivate":
        assert params.workflow_id is not None
        return deactivate_workflow(
            config,
            auth_manager,
            {"workflow_id": params.workflow_id, "dry_run": params.dry_run},
        )
    if a == "delete":
        assert params.workflow_id is not None
        return delete_workflow(
            config,
            auth_manager,
            {
                "workflow_id": params.workflow_id,
                "dry_run": params.dry_run,
                "force": params.force,
            },
        )
    if a == "add_activity":
        assert params.workflow_version_id is not None
        assert params.activity_name is not None
        assert params.activity_type is not None
        add_kwargs: Dict[str, Any] = {
            "workflow_version_id": params.workflow_version_id,
            "name": params.activity_name,
            "activity_type": params.activity_type,
            "dry_run": params.dry_run,
        }
        if params.activity_description is not None:
            add_kwargs["description"] = params.activity_description
        if params.attributes is not None:
            add_kwargs["attributes"] = params.attributes
        return add_workflow_activity(config, auth_manager, add_kwargs)
    if a == "update_activity":
        assert params.activity_id is not None
        upd_act_kwargs: Dict[str, Any] = {
            "activity_id": params.activity_id,
            "dry_run": params.dry_run,
        }
        if params.activity_name is not None:
            upd_act_kwargs["name"] = params.activity_name
        if params.activity_description is not None:
            upd_act_kwargs["description"] = params.activity_description
        if params.attributes is not None:
            upd_act_kwargs["attributes"] = params.attributes
        return update_workflow_activity(config, auth_manager, upd_act_kwargs)
    if a == "delete_activity":
        assert params.activity_id is not None
        return delete_workflow_activity(
            config,
            auth_manager,
            {"activity_id": params.activity_id, "dry_run": params.dry_run},
        )
    # reorder_activities
    assert params.workflow_id is not None
    assert params.activity_ids is not None
    return reorder_workflow_activities(
        config,
        auth_manager,
        {
            "workflow_id": params.workflow_id,
            "activity_ids": params.activity_ids,
            "dry_run": params.dry_run,
        },
    )
