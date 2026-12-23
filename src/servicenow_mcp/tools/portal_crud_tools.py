"""
Portal CRUD tools for the ServiceNow MCP server.
Create widgets, angular providers, header/footer, CSS themes,
ng templates, UI pages, pages, and layout components.

Safety features:
- scope is REQUIRED for all component creation (prevents accidental Global scope)
- Duplicate name/id check before creation
- scaffold_page returns full created-record inventory for manual cleanup on partial failure
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.services import portal_component as _comp_svc
from servicenow_mcp.services import portal_layout as _layout_svc
from servicenow_mcp.tools.portal_tools import UpdatePortalComponentParams, update_portal_component
from servicenow_mcp.tools.session_context_tools import (
    ensure_current_app,
    ensure_current_update_set,
    get_current_update_set,
    get_last_update_set_for_record,
    is_default_update_set,
    names_update_set,
    note_app_switched,
    note_session_before_switch,
    scope_of_update_set,
)
from servicenow_mcp.tools.sn_api import invalidate_query_cache, sn_query_page
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.registry import register_tool

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Safety helpers
# ---------------------------------------------------------------------------
def _check_duplicate(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    field: str,
    value: str,
    scope: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Check if a record with the same identifier already exists.

    Returns the existing record dict if found, None otherwise.
    """
    query = f"{field}={value}"
    if scope:
        query += f"^sys_scope={scope}"
    try:
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table=table,
            query=query,
            fields=f"sys_id,{field},sys_scope",
            limit=1,
            offset=0,
            display_value=True,
        )
        return rows[0] if rows else None
    except Exception:
        return None


def _create_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    table: str,
    body: Dict[str, Any],
    timeout: int = 30,
) -> Dict[str, Any]:
    """POST a new record to ServiceNow Table API. Returns result dict."""
    url = f"{config.instance_url}/api/now/table/{table}"
    headers = auth_manager.get_headers()
    try:
        response = auth_manager.make_request(
            "POST",
            url,
            json=body,
            headers=headers,
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        if "result" not in data:
            return {"success": False, "message": f"No result in response for {table}"}
        invalidate_query_cache(table=table)
        return {"success": True, "result": data["result"]}
    except Exception as e:
        logger.error("Error creating record in %s: %s", table, e)
        return {"success": False, "message": f"Error creating record in {table}: {e}"}


# ===========================================================================
# Phase 1: scaffold_page
# ===========================================================================


# --- scaffold_page -------------------------------------------------


# Appended to "scope is required": the one other way to say where a create goes.
_OR_UPDATE_SET = " (or name update_set: its application is used)"


class ScaffoldRowDef(BaseModel):
    """Row definition within scaffold layout."""

    columns: List[int] = Field(
        ...,
        description="Bootstrap column sizes; must sum to 12.",
    )
    widgets: Optional[List[Optional[str]]] = Field(
        default=None,
        description="Widget sys_id per column (null = empty); length must match columns.",
    )
    widget_params: Optional[List[Optional[str]]] = Field(
        default=None,
        description="JSON widget_parameters for each column's widget. Length must match columns.",
    )
    css_class: Optional[str] = Field(default=None, description="Row CSS class")


class ScaffoldPageParams(BaseModel):
    """Parameters for scaffolding a complete page with layout and widgets."""

    page_id: str = Field(..., description="Page URL path")
    title: str = Field(..., description="Page title")
    description: Optional[str] = Field(default=None, description="Page description")
    css: Optional[str] = Field(default=None, description="Page-level CSS")
    public: bool = Field(default=False, description="Allow unauthenticated access")
    container_width: str = Field(
        default="container",
        description="Container width: 'container' (fixed) or 'container-fluid' (full-width)",
    )
    rows: List[ScaffoldRowDef] = Field(
        ...,
        description="Row definitions: column sizes + optional widget placements.",
    )
    scope: str = Field(
        ..., description="REQUIRED. sys_scope sys_id — the application scope for the page."
    )


# Reached through manage_portal_layout(action='scaffold'); not a tool of its own.
def scaffold_page(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ScaffoldPageParams,
) -> Dict[str, Any]:
    """Create page -> container -> rows -> columns -> widget instances in sequence."""
    created: Dict[str, Any] = {
        "page": None,
        "container": None,
        "rows": [],
        "columns": [],
        "instances": [],
    }
    errors: List[str] = []

    # Validate row definitions
    for i, row in enumerate(params.rows):
        col_sum = sum(row.columns)
        if col_sum != 12:
            return {
                "success": False,
                "message": f"Row {i}: column sizes sum to {col_sum}, must be 12. Columns: {row.columns}",
            }
        if row.widgets and len(row.widgets) != len(row.columns):
            return {
                "success": False,
                "message": (
                    f"Row {i}: widgets list length ({len(row.widgets)}) "
                    f"must match columns ({len(row.columns)})"
                ),
            }
        if row.widget_params and len(row.widget_params) != len(row.columns):
            return {
                "success": False,
                "message": (
                    f"Row {i}: widget_params length ({len(row.widget_params)}) "
                    f"must match columns ({len(row.columns)})"
                ),
            }

    # Duplicate check: page id is globally unique
    existing_page = _check_duplicate(config, auth_manager, "sp_page", "id", params.page_id)
    if existing_page:
        return {
            "success": False,
            "message": f"Page with id '{params.page_id}' already exists.",
            "existing_sys_id": existing_page.get("sys_id"),
            "existing_scope": existing_page.get("sys_scope"),
        }

    # 1. Create page
    page_body: Dict[str, Any] = {
        "id": params.page_id,
        "title": params.title,
        "sys_scope": params.scope,
    }
    if params.description:
        page_body["description"] = params.description
    if params.css:
        page_body["css"] = params.css
    if params.public:
        page_body["public"] = "true"

    page_result = _create_record(config, auth_manager, "sp_page", page_body)
    if not page_result["success"]:
        return {
            "success": False,
            "message": f"Failed to create page: {page_result['message']}",
            "created": created,
        }
    page_sys_id = page_result["result"].get("sys_id")
    created["page"] = {"sys_id": page_sys_id, "id": params.page_id, "title": params.title}

    # 2. Create container
    container_body = {
        "sp_page": page_sys_id,
        "order": "100",
        "width": params.container_width,
    }
    container_result = _create_record(config, auth_manager, "sp_container", container_body)
    if not container_result["success"]:
        errors.append(f"Container creation failed: {container_result['message']}")
        return {
            "success": False,
            "message": "Failed after page creation",
            "created": created,
            "errors": errors,
            "cleanup_hint": "Page was created but layout failed. Delete the page or retry layout manually.",
        }
    container_sys_id = container_result["result"].get("sys_id")
    created["container"] = {"sys_id": container_sys_id}

    # 3. Create rows, columns, and widget instances
    for row_idx, row_def in enumerate(params.rows):
        row_order = (row_idx + 1) * 100
        row_body: Dict[str, Any] = {
            "sp_container": container_sys_id,
            "order": str(row_order),
        }
        if row_def.css_class:
            row_body["class_name"] = row_def.css_class

        row_result = _create_record(config, auth_manager, "sp_row", row_body)
        if not row_result["success"]:
            errors.append(f"Row {row_idx} creation failed: {row_result['message']}")
            continue
        row_sys_id = row_result["result"].get("sys_id")
        created["rows"].append({"sys_id": row_sys_id, "order": row_order})

        for col_idx, col_size in enumerate(row_def.columns):
            col_order = (col_idx + 1) * 100
            col_body = {
                "sp_row": row_sys_id,
                "order": str(col_order),
                "size": str(col_size),
            }
            col_result = _create_record(config, auth_manager, "sp_column", col_body)
            if not col_result["success"]:
                errors.append(
                    f"Row {row_idx}, Col {col_idx} creation failed: {col_result['message']}"
                )
                continue
            col_sys_id = col_result["result"].get("sys_id")
            created["columns"].append({"sys_id": col_sys_id, "row": row_sys_id, "size": col_size})

            # Place widget if specified
            widget_id = (
                row_def.widgets[col_idx]
                if row_def.widgets and col_idx < len(row_def.widgets)
                else None
            )
            if widget_id:
                inst_body: Dict[str, Any] = {
                    "sp_widget": widget_id,
                    "sp_column": col_sys_id,
                    "order": "0",
                }
                widget_param = (
                    row_def.widget_params[col_idx]
                    if row_def.widget_params and col_idx < len(row_def.widget_params)
                    else None
                )
                if widget_param:
                    inst_body["widget_parameters"] = widget_param

                inst_result = _create_record(config, auth_manager, "sp_instance", inst_body)
                if not inst_result["success"]:
                    errors.append(
                        f"Widget instance at row {row_idx}, col {col_idx} failed: "
                        f"{inst_result['message']}"
                    )
                else:
                    created["instances"].append(
                        {
                            "sys_id": inst_result["result"].get("sys_id"),
                            "widget": widget_id,
                            "column": col_sys_id,
                        }
                    )

    success = len(errors) == 0
    result: Dict[str, Any] = {
        "success": success,
        "message": (
            f"Page scaffolded: /{params.page_id}"
            + (f" with {len(errors)} errors" if errors else "")
        ),
        "created": created,
        "summary": {
            "page": params.page_id,
            "containers": 1,
            "rows": len(created["rows"]),
            "columns": len(created["columns"]),
            "widget_instances": len(created["instances"]),
        },
    }
    if errors:
        result["errors"] = errors
        result["cleanup_hint"] = (
            "Some layout components failed to create. Use the 'created' dict "
            "to identify orphaned records for manual cleanup or retry."
        )
    return result


# ---------------------------------------------------------------------------
# manage_portal_layout — page + container/row/column + widget instance ops
# ---------------------------------------------------------------------------

_PAGE_UPDATE_FIELDS = (
    "title",
    "description",
    "css",
    "internal",
    "public",
    "draft",
    "dynamic_title_structure",
)
_ROUTE_UPDATE_FIELDS = ("route_to_page", "portals", "roles", "order", "active", "description")


class ManagePortalLayoutParams(BaseModel):
    """Manage Service Portal layout — pages, containers, rows, columns, widget instances.

    Required per action:
      create_page:    page_id, title, scope
      scaffold:       page_id, title, scope, rows (page + container + rows/columns/widgets)
      update_page:    sys_id, at least one field
      add_container:  sp_page
      add_row:        sp_container
      add_column:     sp_row
      place_widget:   sp_widget, sp_column
      move_widget:    instance_id (and any of sp_column/order/widget_parameters/css/title)
      replace_widget: instance_id, sp_widget (id or sys_id); params/css kept
      create_route:   route_from_page, route_to_page, scope (sp_page_route_map)
      update_route:   route_id, at least one route field (active=false turns it off)
    """

    action: Literal[
        "create_page",
        "scaffold",
        "update_page",
        "add_container",
        "add_row",
        "add_column",
        "place_widget",
        "move_widget",
        "replace_widget",
        "create_route",
        "update_route",
    ] = Field(...)

    # Page identity
    page_id: Optional[str] = Field(default=None, description="URL path (create_page)")
    title: Optional[str] = Field(default=None)
    sys_id: Optional[str] = Field(default=None, description="page sys_id (update_page)")
    description: Optional[str] = Field(default=None)
    css: Optional[str] = Field(default=None)
    internal: Optional[bool] = Field(default=None)
    public: Optional[bool] = Field(default=None)
    draft: Optional[bool] = Field(default=None)
    dynamic_title_structure: Optional[str] = Field(
        default=None, description="Browser tab title pattern, e.g. '%title'; '' clears it"
    )
    category: Optional[str] = Field(default=None)
    scope: Optional[str] = Field(
        default=None, description="sys_scope sys_id (create_page, create_route)"
    )
    update_set: Optional[str] = Field(
        default=None,
        description="Update set name or sys_id to capture this write into; session is restored",
    )

    # Layout container/row/column
    sp_page: Optional[str] = Field(default=None)
    sp_container: Optional[str] = Field(default=None)
    sp_row: Optional[str] = Field(default=None)
    order: Optional[int] = Field(default=None)
    width: Optional[str] = Field(default=None)
    css_class: Optional[str] = Field(
        default=None,
        description="CSS class (container: container_class_name; row/column: class_name)",
    )
    background_color: Optional[str] = Field(default=None)
    size: Optional[int] = Field(default=None, description="Bootstrap col size 1-12")

    # Widget instance
    sp_widget: Optional[str] = Field(
        default=None, description="Widget id or sys_id (replace_widget: the new widget)"
    )
    sp_column: Optional[str] = Field(default=None)
    instance_id: Optional[str] = Field(default=None)
    widget_parameters: Optional[str] = Field(
        default=None,
        description="This placement's option values (JSON). Widget defaults: option_schema",
    )
    instance_css: Optional[str] = Field(default=None, description="Instance-level CSS")
    instance_title: Optional[str] = Field(
        default=None, description="place_widget / move_widget: the instance's Title"
    )

    # Page route (sp_page_route_map)
    route_from_page: Optional[str] = Field(
        default=None, description="create_route: page id or sys_id whose visits are redirected"
    )
    route_to_page: Optional[str] = Field(
        default=None, description="Page id or sys_id shown instead"
    )
    portals: Optional[str] = Field(
        default=None, description="Portal url_suffix or sys_id, comma list; empty = every portal"
    )
    roles: Optional[str] = Field(default=None, description="Role names, comma list; empty = all")
    route_id: Optional[str] = Field(default=None, description="update_route: route sys_id")
    active: Optional[bool] = Field(default=None, description="update_route: false turns it off")

    # Scaffold (whole page in one call)
    rows: Optional[List[ScaffoldRowDef]] = Field(
        default=None, description="scaffold: rows of column sizes (sum 12) + optional widgets"
    )

    dry_run: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManagePortalLayoutParams":
        a = self.action
        if a in ("create_page", "scaffold"):
            for f in ("page_id", "title") + (("rows",) if a == "scaffold" else ()):
                if not getattr(self, f):
                    raise ValueError(f"{f} is required for action='{a}'")
            if not self.scope and not self.update_set:
                raise ValueError(f"scope is required for action='{a}'{_OR_UPDATE_SET}")
        elif a == "update_page":
            if not self.sys_id:
                raise ValueError("sys_id is required for action='update_page'")
            if not any(getattr(self, f) is not None for f in _PAGE_UPDATE_FIELDS):
                raise ValueError("at least one field must be provided for action='update_page'")
        elif a == "add_container":
            if not self.sp_page:
                raise ValueError("sp_page is required for action='add_container'")
        elif a == "add_row":
            if not self.sp_container:
                raise ValueError("sp_container is required for action='add_row'")
        elif a == "add_column":
            if not self.sp_row:
                raise ValueError("sp_row is required for action='add_column'")
        elif a == "place_widget":
            if not self.sp_widget:
                raise ValueError("sp_widget is required for action='place_widget'")
            if not self.sp_column:
                raise ValueError("sp_column is required for action='place_widget'")
        elif a == "move_widget":
            if not self.instance_id:
                raise ValueError("instance_id is required for action='move_widget'")
        elif a == "replace_widget":
            for f in ("instance_id", "sp_widget"):
                if not getattr(self, f):
                    raise ValueError(f"{f} is required for action='replace_widget'")
        elif a == "create_route":
            for f in ("route_from_page", "route_to_page", "scope"):
                if not getattr(self, f):
                    raise ValueError(f"{f} is required for action='create_route'")
        elif a == "update_route":
            if not self.route_id:
                raise ValueError("route_id is required for action='update_route'")
            if all(getattr(self, f) is None for f in _ROUTE_UPDATE_FIELDS):
                raise ValueError("at least one route field must be provided for update_route")
        return self


@register_tool(
    name="manage_portal_layout",
    params=ManagePortalLayoutParams,
    description=(
        "Portal layout: page CRUD, scaffold (page+rows+widgets in one call), "
        "container/row/column, widget placement, page routes (sp_page_route_map)."
    ),
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_portal_layout(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManagePortalLayoutParams,
) -> Dict[str, Any]:
    a = params.action
    aligned: Dict[str, Any] = {}
    if a in ("create_page", "scaffold"):
        refused = scope_from_update_set(config, auth_manager, params)
        if refused:
            return refused
    writes = not (params.dry_run and a in _LAYOUT_HONOURS_DRY_RUN)
    if writes and (params.update_set or a in ("create_route", "update_route")):
        scope, refused = _layout_scope(config, auth_manager, params)
        if refused:
            return refused
        if scope or params.update_set:
            kw_align: Dict[str, Any] = {"scope": scope or None}
            if params.update_set:
                kw_align["update_set"] = params.update_set
            aligned = align_session_for_create(config, auth_manager, **kw_align)
            if aligned.get("error"):
                return aligned["error"]
    result = _layout_action(config, auth_manager, params)
    if isinstance(result, dict):
        for key in ("scope_switch", "update_set_switch", "update_set_warning"):
            if aligned.get(key):
                result.setdefault(key, aligned[key])
    return result


# Actions that write to an existing record: (table, param holding its sys_id).
# The write lands in that record's app, so a named set is entered in that app.
_LAYOUT_TARGET = {
    "update_page": ("sp_page", "sys_id"),
    "add_container": ("sp_page", "sp_page"),
    "add_row": ("sp_container", "sp_container"),
    "add_column": ("sp_row", "sp_row"),
    "place_widget": ("sp_column", "sp_column"),
    "move_widget": ("sp_instance", "instance_id"),
    "replace_widget": ("sp_instance", "instance_id"),
    "update_route": (_layout_svc.ROUTE_TABLE, "route_id"),
}
_LAYOUT_HONOURS_DRY_RUN = frozenset(
    {"scaffold", "update_page", "replace_widget", "create_route", "update_route"}
)


def _layout_scope(
    config: ServerConfig, auth_manager: AuthManager, params: ManagePortalLayoutParams
) -> tuple[str, Optional[Dict[str, Any]]]:
    """(scope the write lands in, refusal). Creates name it; edits read it off the record."""
    target = _LAYOUT_TARGET.get(params.action)
    if not target:
        return params.scope or "", None
    table, arg = target
    sys_id = getattr(params, arg)
    try:
        rows, _ = sn_query_page(
            config,
            auth_manager,
            table=table,
            query=f"sys_id={sys_id}",
            fields="sys_id,sys_scope",
            limit=1,
            offset=0,
            fail_silently=False,
        )
    except Exception as e:
        return "", {
            "success": False,
            "message": f"Could not read {table} {sys_id} to find its app: {e}. Nothing was changed.",
        }
    if not rows:
        if params.update_set:
            return "", {
                "success": False,
                "message": f"No {table} record {sys_id}. Nothing was changed.",
            }
        return "", None
    return _layout_svc._ref(rows[0].get("sys_scope")), None


def _layout_action(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManagePortalLayoutParams,
) -> Dict[str, Any]:
    a = params.action
    if a == "scaffold":
        assert params.page_id and params.title and params.scope and params.rows
        scaffold = ScaffoldPageParams(
            page_id=params.page_id,
            title=params.title,
            description=params.description,
            css=params.css,
            public=bool(params.public),
            container_width=params.width or "container",
            rows=params.rows,
            scope=params.scope,
        )
        if params.dry_run:
            return {
                "success": True,
                "dry_run": True,
                "written": False,
                "would_create": {
                    "page": params.page_id,
                    "containers": 1,
                    "rows": len(params.rows),
                    "columns": sum(len(r.columns) for r in params.rows),
                    "widget_instances": sum(
                        sum(1 for w in (r.widgets or []) if w) for r in params.rows
                    ),
                },
                "message": "Preview only; column sums and duplicates are checked on the real call.",
            }
        return scaffold_page(config, auth_manager, scaffold)
    if a == "create_page":
        kw: Dict[str, Any] = {
            "page_id": params.page_id,
            "title": params.title,
            "scope": params.scope,
        }
        for f in (
            "description",
            "css",
            "internal",
            "public",
            "draft",
            "category",
            "dynamic_title_structure",
        ):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        page_result = _layout_svc.create_page(config, auth_manager, **kw)
        if isinstance(page_result, dict) and page_result.get("success"):
            page_hint = _local_sync_hint(config, "create_page", params, page_result)
            if page_hint:
                page_result.setdefault("local_out_of_sync", page_hint)
        return page_result
    if a == "update_page":
        kw = {"sys_id": params.sys_id, "dry_run": params.dry_run}
        for f in _PAGE_UPDATE_FIELDS:
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        return _layout_svc.update_page(config, auth_manager, **kw)
    if a == "add_container":
        kw = {"sp_page": params.sp_page}
        if params.order is not None:
            kw["order"] = params.order
        for f in ("width", "css_class", "background_color"):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        return _layout_svc.create_container(config, auth_manager, **kw)
    if a == "add_row":
        kw = {"sp_container": params.sp_container}
        if params.order is not None:
            kw["order"] = params.order
        if params.css_class is not None:
            kw["css_class"] = params.css_class
        return _layout_svc.create_row(config, auth_manager, **kw)
    if a == "add_column":
        kw = {"sp_row": params.sp_row}
        if params.order is not None:
            kw["order"] = params.order
        if params.size is not None:
            kw["size"] = params.size
        if params.css_class is not None:
            kw["css_class"] = params.css_class
        return _layout_svc.create_column(config, auth_manager, **kw)
    if a == "place_widget":
        kw = {"sp_widget": params.sp_widget, "sp_column": params.sp_column}
        if params.order is not None:
            kw["order"] = params.order
        if params.widget_parameters is not None:
            kw["widget_parameters"] = params.widget_parameters
        if params.instance_css is not None:
            kw["css"] = params.instance_css
        if params.instance_title is not None:
            kw["title"] = params.instance_title
        return _layout_svc.place_widget(config, auth_manager, **kw)
    if a == "replace_widget":
        assert params.instance_id and params.sp_widget
        return _layout_svc.replace_widget(
            config,
            auth_manager,
            instance_id=params.instance_id,
            sp_widget=params.sp_widget,
            dry_run=params.dry_run,
        )
    if a in ("create_route", "update_route"):
        kw = {"dry_run": params.dry_run}
        for f in ("route_to_page", "portals", "roles", "order", "description"):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        if a == "create_route":
            kw.update(route_from_page=params.route_from_page, scope=params.scope)
            return _layout_svc.create_route(config, auth_manager, **kw)
        if params.active is not None:
            kw["active"] = params.active
        assert params.route_id  # validator guarantees it for update_route
        # The session was put in the route's own scope above: a route in a scoped
        # app answers a write from another current app with 403.
        return _layout_svc.update_route(config, auth_manager, route_id=params.route_id, **kw)
    # move_widget
    kw = {"instance_id": params.instance_id}
    for src, dst in (
        ("sp_column", "sp_column"),
        ("order", "order"),
        ("widget_parameters", "widget_parameters"),
        ("instance_css", "css"),
        ("instance_title", "title"),
    ):
        v = getattr(params, src)
        if v is not None:
            kw[dst] = v
    return _layout_svc.move_widget(config, auth_manager, **kw)


# ---------------------------------------------------------------------------
# manage_portal_component — widget/provider/header_footer/theme/ng_template/
# ui_page/update_code
# ---------------------------------------------------------------------------


class ManagePortalComponentParams(BaseModel):
    """Manage Service Portal components.

    Required per action:
      create_widget:        name, scope
      create_provider:      name, script, scope
      create_header_footer: name, scope
      create_stylesheet:    name, scope (an sp_css Style Sheet; css, theme optional)
      create_ng_template:   template_id, template, scope
      create_ui_page:       name, scope
      update_code:          table, sys_id, update_data
      clone_widget:         source (id|sys_id), new_id, name, scope
      clone_header_footer:  source (id|sys_id), new_id, name, scope
    """

    action: Literal[
        "create_widget",
        "create_provider",
        "create_header_footer",
        "create_stylesheet",
        "create_ng_template",
        "create_ui_page",
        "update_code",
        "clone_widget",
        "clone_header_footer",
    ] = Field(...)

    # Common fields
    name: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)
    scope: Optional[str] = Field(
        default=None, description="sys_scope sys_id (omit to use update_set's application)"
    )
    update_set: Optional[str] = Field(
        default=None,
        description="Update set sys_id or name to capture the create into (browser auth)",
    )

    # widget
    widget_id: Optional[str] = Field(
        default=None, description="Widget technical id (auto if omitted)"
    )
    template: Optional[str] = Field(default=None)
    css: Optional[str] = Field(default=None)
    theme: Optional[str] = Field(
        default=None,
        description="create_stylesheet: also put it on this theme (sp_theme name or sys_id)",
    )
    script: Optional[str] = Field(default=None)
    client_script: Optional[str] = Field(default=None)
    link: Optional[str] = Field(default=None)
    internal: bool = Field(default=False)
    data_table: Optional[str] = Field(default=None)

    # clone
    source: Optional[str] = Field(
        default=None, description="clone: id or sys_id of the record to copy"
    )
    new_id: Optional[str] = Field(default=None, description="clone: technical id of the copy")

    # provider
    provider_type: Optional[str] = Field(
        default=None, description="factory|service|provider|directive|filter"
    )

    # ng_template
    template_id: Optional[str] = Field(default=None, description="ng-include id")

    # ui_page
    html: Optional[str] = Field(default=None)
    processing_script: Optional[str] = Field(default=None)
    category: Optional[str] = Field(default=None)

    # update_code
    table: Optional[str] = Field(
        default=None, description="update_code: code table — BR, notif, SI, ACL, UI, Scripted REST…"
    )
    sys_id: Optional[str] = Field(
        default=None, description="update_code: sys_id of the record to edit (names aren't unique)"
    )
    update_data: Optional[Dict[str, str]] = Field(
        default=None,
        description="update_code: {field: value}; bad field returns allowed-field list",
    )
    base_updated_on: Optional[str] = Field(
        default=None,
        description="sys_updated_on from your last read. Blocks write if remote is newer.",
    )
    force: bool = Field(default=False, description="Override conflict check.")
    confirm_update_set: Optional[str] = Field(
        default=None,
        description="Name of your current update set, when the record was last edited in another.",
    )

    dry_run: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_per_action(self) -> "ManagePortalComponentParams":
        a = self.action
        if a in (
            "create_widget",
            "create_header_footer",
            "create_stylesheet",
            "create_ui_page",
        ):
            if not self.name:
                raise ValueError(f"name is required for action='{a}'")
            if not self.scope and not self.update_set:
                raise ValueError(f"scope is required for action='{a}'{_OR_UPDATE_SET}")
        elif a == "create_provider":
            if not self.name:
                raise ValueError("name is required for action='create_provider'")
            if not self.script:
                raise ValueError("script is required for action='create_provider'")
            if not self.scope and not self.update_set:
                raise ValueError(f"scope is required for action='create_provider'{_OR_UPDATE_SET}")
        elif a == "create_ng_template":
            if not self.template_id:
                raise ValueError("template_id is required for action='create_ng_template'")
            if not self.template:
                raise ValueError("template is required for action='create_ng_template'")
            if not self.scope and not self.update_set:
                raise ValueError(
                    f"scope is required for action='create_ng_template'{_OR_UPDATE_SET}"
                )
        elif a in ("clone_widget", "clone_header_footer"):
            for f in ("source", "new_id", "name"):
                if not getattr(self, f):
                    raise ValueError(f"{f} is required for action='{a}'")
            if not self.scope and not self.update_set:
                raise ValueError(f"scope is required for action='{a}'{_OR_UPDATE_SET}")
        elif a == "update_code":
            if not self.table:
                raise ValueError("table is required for action='update_code'")
            if not self.sys_id:
                raise ValueError("sys_id is required for action='update_code'")
            if not self.update_data:
                raise ValueError("update_data is required for action='update_code'")
        return self


# Create action → the table the new record lands in, for the local-sync nudge.
_CREATE_ACTION_TABLE = {
    "create_widget": "sp_widget",
    "clone_widget": "sp_widget",
    "clone_header_footer": "sp_header_footer",
    "create_angular_provider": "sp_angular_provider",
    "create_header_footer": "sp_header_footer",
    "create_stylesheet": "sp_css",
    "create_ng_template": "sp_ng_template",
    "create_ui_page": "sys_ui_page",
    "create_page": "sp_page",
}


def _local_sync_hint(
    config: ServerConfig, action: str, params: Any, result: Dict[str, Any]
) -> Optional[str]:
    """Advisory nudge: if a local portal download tree already exists under
    temp/<host>/, a record just created remotely is NOT in it. Offline only —
    detects the tree from the filesystem and NEVER writes local files. Returns a
    message string, or None when there is no local tree (nothing to sync) or on
    any error (a nudge must never break a successful create)."""
    table = _CREATE_ACTION_TABLE.get(action)
    if not table:
        return None
    try:
        host = (urlparse(config.instance_url).hostname or "instance").split(".")[0]
        base = Path.cwd() / "temp" / host
        if not base.is_dir():
            return None
        has_local_tree = any(
            (d / "_manifest.json").exists() or (d / table / "_map.json").exists()
            for d in base.iterdir()
            if d.is_dir()
        )
        if not has_local_tree:
            return None
        sys_id = str(result.get("sys_id") or "")
        name = str(result.get("name") or result.get("id") or sys_id)
        scope = getattr(params, "scope", None) or "<scope>"
        if table == "sp_widget":
            ref = str(result.get("id") or sys_id)
            cmd = f"download_portal_sources(scope='{scope}', widget_ids=['{ref}'])"
        else:
            cmd = f"download_portal_sources(scope='{scope}')"
        return (
            f"'{name}' (sys_id={sys_id}) was created on the instance, but your local "
            f"download tree under {base} was NOT updated. Run {cmd} to pull it into local "
            f"so diff/audit stay accurate. (Not done automatically — your call.)"
        )
    except Exception:
        return None


def scope_from_update_set(
    config: ServerConfig, auth_manager: AuthManager, params: Any
) -> Optional[Dict[str, Any]]:
    """Fill a create's missing scope from the update set it named.

    None when scope is now set (given, or read from the set); otherwise the
    refusal to return. Nothing is guessed: the set must be read back as one set
    with an application.
    """
    if params.scope:
        return None
    found = scope_of_update_set(config, auth_manager, params.update_set or "")
    if found.get("error"):
        return {
            "success": False,
            "error": "scope_required",
            "message": f"{found['message']} Nothing was created.",
        }
    params.scope = found["scope"]
    return None


def align_session_for_create(
    config: ServerConfig,
    auth_manager: AuthManager,
    *,
    scope: Optional[str],
    update_set: Optional[str] = None,
) -> Dict[str, Any]:
    """Point the session at *scope* (and *update_set*) before a create.

    ServiceNow assigns a new record's scope from the session's current
    application, not from the insert body, so a create into a scoped app must
    switch first. Browser auth only. A switch that fails hard returns
    ``{"error": <response>}`` — the caller aborts rather than writing into the
    wrong scope or set. Otherwise returns what changed (``scope_switch``,
    ``update_set_switch``, ``update_set_warning``), each only when present.
    """
    out: Dict[str, Any] = {}
    note_session_before_switch(config, auth_manager)
    if scope:
        # If the caller didn't pin an update set, snapshot the current one before
        # the scope switch. ServiceNow may silently move the session to the app's
        # Default set as a side effect of changing the current app — we never
        # create or change sets ourselves, but we warn when that side effect
        # would capture the change somewhere unexpected.
        before_us = None
        if not update_set:
            before_us = get_current_update_set(config, auth_manager)
        ctx = ensure_current_app(config, auth_manager, scope)
        out["scope_switch"] = ctx
        if ctx.get("switched"):
            note_app_switched(config, auth_manager)
        if not ctx.get("switched") and not ctx.get("already_current") and ctx.get("error"):
            return {
                "error": {
                    "success": False,
                    "error": "scope_switch_failed",
                    "message": (
                        "Could not switch the current application to the target scope; "
                        "aborting to avoid creating in the wrong scope. "
                        f"{ctx.get('message', '')}"
                    ),
                    "scope_switch": ctx,
                }
            }
        if before_us is not None and ctx.get("switched"):
            after_us = get_current_update_set(config, auth_manager)
            if after_us and after_us.get("sys_id") != before_us.get("sys_id"):
                landed = after_us.get("name") or after_us.get("sys_id")
                if is_default_update_set(after_us):
                    out["update_set_warning"] = (
                        f"Switching scope moved the session to the '{landed}' update set. "
                        "This change will be captured there. Pass update_set=<name|sys_id> "
                        "to capture into a specific set instead."
                    )
                else:
                    out["update_set_warning"] = (
                        f"Switching scope changed the current update set to '{landed}'. "
                        "Pass update_set if that is not where you want this captured."
                    )

    # Same fail-hard rule: a requested-but-unswitchable set aborts rather than
    # silently capturing into whatever set happens to be current.
    if update_set:
        us = (
            ensure_current_update_set(config, auth_manager, update_set, application=scope)
            if scope
            else ensure_current_update_set(config, auth_manager, update_set)
        )
        out["update_set_switch"] = us
        if not us.get("switched") and not us.get("already_current") and us.get("error"):
            return {
                "error": {
                    "success": False,
                    "error": "update_set_switch_failed",
                    "message": (
                        "Could not switch to the requested update set; aborting to "
                        "avoid capturing into the wrong set. "
                        f"{us.get('message', '')}"
                    ),
                    "update_set_switch": us,
                }
            }
    return out


@register_tool(
    name="manage_portal_component",
    params=ManagePortalComponentParams,
    description="Create portal components; or edit ANY code record by sys_id (BR, notification, SI, ACL, UI, etc.) action=update_code.",
    serialization="raw_dict",
    return_type=Dict[str, Any],
)
def manage_portal_component(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ManagePortalComponentParams,
) -> Dict[str, Any]:
    a = params.action

    # clone_* honours dry_run (no scope/update-set switch, nothing written);
    # create_* ignores it, so it must keep switching.
    is_write_create = a.startswith("create_") or (a.startswith("clone_") and not params.dry_run)
    aligned: Dict[str, Any] = {}
    if a.startswith(("create_", "clone_")):
        refused = scope_from_update_set(config, auth_manager, params)
        if refused:
            return refused
    if is_write_create:
        aligned = align_session_for_create(
            config, auth_manager, scope=params.scope, update_set=params.update_set
        )
        if aligned.get("error"):
            return aligned["error"]
    switch_info = aligned.get("scope_switch")
    update_set_info = aligned.get("update_set_switch")
    update_set_warning = aligned.get("update_set_warning")

    def _attach(result: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(result, dict):
            if switch_info:
                result.setdefault("scope_switch", switch_info)
            if update_set_info:
                result.setdefault("update_set_switch", update_set_info)
            if update_set_warning:
                result.setdefault("update_set_warning", update_set_warning)
            if is_write_create and result.get("success"):
                hint = _local_sync_hint(config, a, params, result)
                if hint:
                    result.setdefault("local_out_of_sync", hint)
        return result

    if a == "create_widget":
        kw: Dict[str, Any] = {"name": params.name, "scope": params.scope}
        if params.widget_id is not None:
            kw["widget_id"] = params.widget_id
        for f in (
            "template",
            "css",
            "script",
            "client_script",
            "link",
            "internal",
            "data_table",
            "description",
        ):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        return _attach(_comp_svc.create_widget(config, auth_manager, **kw))
    if a == "create_provider":
        kw = {
            "name": params.name,
            "script": params.script,
            "scope": params.scope,
        }
        if params.provider_type is not None:
            kw["provider_type"] = params.provider_type
        if params.description is not None:
            kw["description"] = params.description
        return _attach(_comp_svc.create_angular_provider(config, auth_manager, **kw))
    if a == "create_header_footer":
        kw = {"name": params.name, "scope": params.scope}
        for f in ("template", "css"):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        return _attach(_comp_svc.create_header_footer(config, auth_manager, **kw))
    if a == "create_stylesheet":
        kw = {"name": params.name, "scope": params.scope}
        if params.css is not None:
            kw["css"] = params.css
        if params.theme:
            kw["theme"] = params.theme
        return _attach(_comp_svc.create_stylesheet(config, auth_manager, **kw))
    if a == "create_ng_template":
        kw = {
            "template_id": params.template_id,
            "template": params.template,
            "scope": params.scope,
        }
        return _attach(_comp_svc.create_ng_template(config, auth_manager, **kw))
    if a == "create_ui_page":
        kw = {"name": params.name, "scope": params.scope}
        for f in ("html", "client_script", "processing_script", "description", "category"):
            v = getattr(params, f)
            if v is not None:
                kw[f] = v
        return _attach(_comp_svc.create_ui_page(config, auth_manager, **kw))
    if a in ("clone_widget", "clone_header_footer"):
        assert params.source and params.new_id and params.name and params.scope
        return _attach(
            _comp_svc.clone_component(
                config,
                auth_manager,
                table="sp_widget" if a == "clone_widget" else "sp_header_footer",
                source=params.source,
                new_id=params.new_id,
                name=params.name,
                scope=params.scope,
                dry_run=params.dry_run,
            )
        )
    # update_code
    # ManagePortalCrudParams validator guarantees both are present for update_code.
    assert params.table is not None
    assert params.sys_id is not None
    assert params.update_data is not None

    # Intent guard: if this record was last captured in a DIFFERENT update set
    # than the session's current one, editing it now would silently split the
    # record's history across sets. Block until the caller names the current set
    # (the same answer G11 takes on this field) — never auto switch, never proceed
    # unconfirmed. Best-effort: if either side is unknown (basic auth, no prior
    # capture, lookup failure), don't block.
    # update_set named: capture there. It used to be accepted and ignored, and
    # the mismatch guard below then refused the very set the caller had named.
    aligned = {}
    if params.update_set:
        try:
            rows, _ = sn_query_page(
                config,
                auth_manager,
                table=params.table,
                query=f"sys_id={params.sys_id}",
                fields="sys_scope",
                limit=1,
                offset=0,
                fail_silently=False,
            )
        except Exception as exc:  # noqa: BLE001 - no scope, no switch: refuse
            return {
                "success": False,
                "message": f"Could not read {params.table} {params.sys_id} to find its app: "
                f"{exc}. Nothing was changed.",
            }
        if not rows:
            return {
                "success": False,
                "message": f"No {params.table} record {params.sys_id}. Nothing was changed.",
            }
        raw_scope = rows[0].get("sys_scope")
        scope = str(
            (raw_scope.get("value") if isinstance(raw_scope, dict) else raw_scope) or ""
        ).strip()
        aligned = align_session_for_create(
            config, auth_manager, scope=scope or None, update_set=params.update_set
        )
        if aligned.get("error"):
            return aligned["error"]

    last = get_last_update_set_for_record(config, auth_manager, params.table, params.sys_id)
    current = get_current_update_set(config, auth_manager)
    if (
        not params.update_set
        and last
        and current
        and last.get("sys_id")
        and current.get("sys_id")
        and last.get("sys_id") != current.get("sys_id")
        and not names_update_set(params.confirm_update_set, current)
    ):
        current_name = current.get("name") or current.get("sys_id")
        last_name = last.get("name") or last.get("sys_id")
        # Sets are named per app, so two can share a name: then only the ids differ.
        same_name = last_name == current_name
        return {
            "success": False,
            "error": "update_set_mismatch",
            "message": (
                f"This record was last edited in update set '{last_name}'"
                + (f" ({last.get('sys_id')})" if same_name else "")
                + f", but your current set is '{current_name}'"
                + (
                    f" ({current.get('sys_id')}, a different set of the same name)"
                    if same_name
                    else ""
                )
                + ". Proceeding would split its history across sets. To capture into your "
                "current set, re-run with confirm_update_set="
                f"'{current.get('sys_id') if same_name else current_name}'. To use the "
                f"original set, re-run with update_set='{last.get('sys_id')}'."
            ),
            "last_update_set": last,
            "current_update_set": current,
        }

    result = update_portal_component(
        config,
        auth_manager,
        UpdatePortalComponentParams(
            table=params.table,
            sys_id=params.sys_id,
            update_data=params.update_data,
            base_updated_on=params.base_updated_on,
            force=params.force,
        ),
    )
    if isinstance(result, dict) and aligned.get("update_set_switch"):
        result.setdefault("update_set_switch", aligned["update_set_switch"])
    if (
        isinstance(result, dict)
        and params.update_set
        and last
        and current
        and last.get("sys_id") != current.get("sys_id")
    ):
        result["note"] = (
            f"Captured into the named set; this record's previous edit is in "
            f"'{last.get('name') or last.get('sys_id')}' ({last.get('sys_id')})."
        )
    return result
