---
title: "Workflow Management"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: workflow_management
---

ServiceNow has two workflow engines, and each has its own tool.

| Engine | Table | Tool | Access |
| --- | --- | --- | --- |
| Legacy Workflow | `wf_workflow` | `manage_workflow` | Read and write, depending on the package |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | Read only in every package |

If you do not know which engine a process uses, start with `manage_flow_designer(action="list")`. If nothing turns up, look at legacy records with `manage_workflow(action="list")`.

## `manage_workflow`

One tool for the legacy engine; `action` selects the operation. Every write needs `confirm="approve"`. Pass `dry_run=true` first to preview a write without making it.

### Read actions

| Action | Required | Optional | What it does |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | Lists workflows. Returns 10 records unless `limit` says otherwise. `table` takes one or more comma-separated table names. |
| `get` | `workflow_id` | `include_versions`, `include_activities` | Returns one workflow, with its version history or activities if you ask for them. |
| `list_versions` | `workflow_id` | `published_only` | Lists the versions of a workflow. `published_only=true` keeps only published ones. |
| `get_activities` | `workflow_id` / `version_id` | - | Lists the activities of one version. Without `version_id` it reads the latest published version. |
| `export` | `workflow_id` | `version_id`, `output_dir` | Writes a version's full graph to disk: activities with their variables and scripts, transitions, and the trigger. |
| `verify` | `workflow_id` | `output_dir` | Checks whether script edits you applied in the Workflow Editor reached the server, by comparing it with the exported files. |

### Write actions

| Action | Required | Optional | What it does |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | Creates a workflow record. |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | Updates a workflow record. At least one optional field is required. |
| `activate` | `workflow_id` | - | Publishes the newest version, unless one is already published. |
| `deactivate` | `workflow_id` | - | Unpublishes the published version. |
| `delete` | `workflow_id` | `force` | Deletes a workflow. Blocked while workflow contexts are still running, unless you pass `force=true`. |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | Adds an activity to a version. `activity_type` is the name or sys_id of an activity definition. |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | Updates an activity. At least one optional field is required. |
| `delete_activity` | `activity_id` | - | Deletes an activity. |
| `reorder_activities` | - | - | Not supported. It returns `REORDER_NOT_SUPPORTED` and changes nothing. |

### Things to know

- **Activation belongs to a version.** `wf_workflow` has no `active` column, so `create` and `update` do not write `active` and say so in the response. Use `activate` and `deactivate`.
- **Order is a graph.** `wf_activity` has no order field. The `wf_transition` records decide what runs next. To change the order, rewire the transitions in the Workflow Editor.
- **Edit scripts in the Workflow Editor.** Activity scripts are not edited through this tool. Run `export`, edit the exported file, apply it in the editor (checkout, paste, publish), then run `verify`.
- **The package decides which actions you get.** `standard` has `list` and `get_activities`; `itsm_developer` adds `export` and `verify`; `portal_developer` has every read action; `platform_developer` and `full` have all actions.

### Examples

List active workflows:

```python
manage_workflow(action="list", active=True, limit=20)
```

Read one workflow with its versions:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

Read the activities of a specific version:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

Export a workflow to disk:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

Preview a new workflow, then create it:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

Publish the newest version:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

Add an activity to a version:

```python
manage_workflow(
    action="add_activity",
    workflow_version_id="aaaa1111bbbb2222cccc3333dddd0002",
    activity_name="Manager Approval",
    activity_type="Approval - User",
    confirm="approve",
)
```

## Flow Designer

`manage_flow_designer` reads and analyses flows. It does not change them.

| Action | Required | Optional | What it does |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | Searches flows and subflows. `flow_type` also lists actions, playbooks and decision tables. |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | Reads one flow. `include_structure=true` adds the step tree with decoded conditions; `node_id` reads one step in full. |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | Shows run history, or one run with `context_id`. At least one filter is required. `source_record` takes a sys_id or a record number; set `source_table` for a number outside `task`. |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | Compares two flows: structure, subflow bindings and triggers. |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | Reads the step scripts of a custom action. |
| `read_action` | `flow_id` / `action_ref` | - | Reads one custom action definition. |

`standard`, `itsm_developer` and the `scripting` add-on have `list`, `get_detail`, `get_executions` and `get_action_source`. `portal_developer`, `platform_developer` and `full` also have `compare` and `read_action`. `core` has only `list`.

### Changing a flow

A flow save sends the whole processflow payload back, and this tool models that internal format only partially. In one case a condition read correctly over the API but was empty on screen. The write actions were removed for that reason.

Make the change in Workflow Studio. The agent can do this itself in the debug browser with `act_in_debug_window`, which is part of the `debug_window` add-on. Workflow Studio then writes its own payload.

After each save, read the flow back with `get_detail` and check in `sys_update_xml` which update set captured it. The `flow-designer-build` skill describes the whole procedure.

### Flow Designer table map

| Workflow Studio tab | Table |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## Troubleshooting

| Message | Cause and fix |
| --- | --- |
| `No published versions found for workflow ...` | The workflow has no published version. Pass a `version_id` from `list_versions`. |
| `No activity definition named '...'` | `activity_type` matched no activity definition. Pick one of the names in `candidates`. |
| `REORDER_NOT_SUPPORTED` | `wf_activity` has no order field. Rewire the transitions in the Workflow Editor. |
| `... active workflow context(s) are still running ...` | Runs of this workflow are still active. Check them with `dry_run=true`; pass `force=true` only if you still want to delete it. |
| `Tool '...' is not available in the current package` | The current package does not include the tool. The message names the packages that do. Change `MCP_TOOL_PACKAGE` and restart the client. |

## Additional resources

- [ServiceNow Workflow documentation](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [ServiceNow Workflow API reference](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
