---
title: "工作流管理"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: zh/workflow_management
---

ServiceNow 有两个工作流引擎，分别使用不同的工具。

| 引擎 | 表 | 工具 | 权限 |
| --- | --- | --- | --- |
| 旧版工作流 | `wf_workflow` | `manage_workflow` | 读取和写入，取决于所用的包 |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | 在所有包中均为只读 |

如果不确定流程使用哪个引擎，请先运行 `manage_flow_designer(action="list")`。如果没有找到，再用 `manage_workflow(action="list")` 查找旧版记录。

## `manage_workflow`

旧版引擎只用这一个工具，通过 `action` 选择操作。所有写入都需要 `confirm="approve"`。可以先传入 `dry_run=true`，只预览改动而不实际写入。

### 读取操作

| 操作 | 必填 | 可选 | 作用 |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | 列出工作流。未指定 `limit` 时返回 10 条记录。`table` 可以填写多个表名，用逗号分隔。 |
| `get` | `workflow_id` | `include_versions`, `include_activities` | 获取一个工作流，并可按需返回版本历史或活动。 |
| `list_versions` | `workflow_id` | `published_only` | 列出工作流的各个版本。`published_only=true` 只返回已发布的版本。 |
| `get_activities` | `workflow_id` / `version_id` | - | 列出某个版本的活动。未指定 `version_id` 时读取最新的已发布版本。 |
| `export` | `workflow_id` | `version_id`, `output_dir` | 将一个版本的完整结构写入磁盘，包括活动及其变量和脚本、转换关系以及触发条件。 |
| `verify` | `workflow_id` | `output_dir` | 将服务器与导出的文件进行比较，确认你在 Workflow Editor 中所做的脚本修改是否已经生效。 |

### 写入操作

| 操作 | 必填 | 可选 | 作用 |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | 创建工作流记录。 |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | 更新工作流记录。至少需要指定一个可选字段。 |
| `activate` | `workflow_id` | - | 发布最新的版本。如果已有发布的版本，则不做任何更改。 |
| `deactivate` | `workflow_id` | - | 取消发布当前已发布的版本。 |
| `delete` | `workflow_id` | `force` | 删除工作流。如果仍有正在运行的上下文，除非传入 `force=true`，否则会阻止删除。 |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | 向某个版本添加活动。`activity_type` 填写活动定义的名称或 sys_id。 |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | 更新活动。至少需要指定一个可选字段。 |
| `delete_activity` | `activity_id` | - | 删除活动。 |
| `reorder_activities` | - | - | 不支持。返回 `REORDER_NOT_SUPPORTED`，不做任何更改。 |

### 注意事项

- **启用状态属于版本。** `wf_workflow` 没有 `active` 列，因此 `create` 和 `update` 不会写入 `active`，并会在响应中说明。请使用 `activate` 和 `deactivate`。
- **执行顺序由连接关系决定。** `wf_activity` 没有顺序字段，下一步执行什么由 `wf_transition` 记录决定。要调整顺序，请在 Workflow Editor 中重新连接转换关系。
- **请在 Workflow Editor 中编辑脚本。** 本工具不编辑活动脚本。先用 `export` 导出，修改导出的文件，在编辑器中应用（签出、粘贴、发布），再运行 `verify` 确认。
- **可用的操作取决于包。** `standard` 提供 `list` 和 `get_activities`；`itsm_developer` 还提供 `export` 和 `verify`；`portal_developer` 提供所有读取操作；`platform_developer` 和 `full` 提供全部操作。

### 使用示例

列出活动状态的工作流:

```python
manage_workflow(action="list", active=True, limit=20)
```

获取一个工作流及其版本:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

读取特定版本的活动:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

将工作流导出到磁盘:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

先预览新工作流，再创建:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

发布最新的版本:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

向某个版本添加活动:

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

`manage_flow_designer` 用于读取和分析流程，不会修改流程。

| 操作 | 必填 | 可选 | 作用 |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | 搜索流程和子流程。指定 `flow_type` 还可以列出操作、playbook 和决策表。 |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | 读取一个流程。`include_structure=true` 会附上步骤树，其中的条件已转换为可读文本；`node_id` 用于完整读取某一个步骤。 |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | 显示运行历史，至少需要一个筛选条件；指定 `context_id` 时显示某一次运行。`source_record` 填写 sys_id 或记录编号。如果编号不属于 `task` 系列的表，还需指定 `source_table`。 |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | 比较两个流程的结构、子流程绑定和触发器。 |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | 读取自定义操作中各步骤的脚本。 |
| `read_action` | `flow_id` / `action_ref` | - | 读取一个自定义操作的定义。 |

`standard`、`itsm_developer` 和 `scripting` 附加包提供 `list`、`get_detail`、`get_executions` 和 `get_action_source`。`portal_developer`、`platform_developer` 和 `full` 还提供 `compare` 和 `read_action`。`core` 只有 `list`。

### 修改流程

保存流程时需要送回完整的 processflow 负载，而本工具只能处理该内部格式的一部分。曾经出现过通过 API 读取正常、在界面上却为空的条件，因此写入操作已被移除。

请在 Workflow Studio 中修改。代理也可以在调试浏览器中通过 `act_in_debug_window` 自行操作，该工具包含在 `debug_window` 附加包中。这样，保存由 Workflow Studio 自己完成。

每次保存后，请用 `get_detail` 重新读取流程，并在 `sys_update_xml` 中确认它被哪个更新集捕获。完整步骤见 `flow-designer-build` 技能。

### Flow Designer 表对照

| Workflow Studio 标签页 | 表 |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## 故障排查

| 消息 | 原因与解决方法 |
| --- | --- |
| `No published versions found for workflow ...` | 该工作流没有已发布的版本。请指定从 `list_versions` 获得的 `version_id`。 |
| `No activity definition named '...'` | 没有与 `activity_type` 匹配的活动定义。请从 `candidates` 列出的名称中选择。 |
| `REORDER_NOT_SUPPORTED` | `wf_activity` 没有顺序字段。请在 Workflow Editor 中重新连接转换关系。 |
| `... active workflow context(s) are still running ...` | 该工作流仍有正在运行的实例。请先用 `dry_run=true` 检查；确定仍要删除时再传入 `force=true`。 |
| `Tool '...' is not available in the current package` | 当前包不包含该工具。消息中会列出包含它的包。请修改 `MCP_TOOL_PACKAGE` 并重启客户端。 |

## 其他资源

- [ServiceNow 工作流文档](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [ServiceNow 工作流 API 参考](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
