---
title: "워크플로우 관리"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: ko/workflow_management
---

ServiceNow에는 워크플로우 엔진이 두 가지 있고, 엔진마다 쓰는 도구가 다릅니다.

| 엔진 | 테이블 | 도구 | 권한 |
| --- | --- | --- | --- |
| 레거시 워크플로우 | `wf_workflow` | `manage_workflow` | 패키지에 따라 읽기와 쓰기 |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | 모든 패키지에서 읽기 전용 |

프로세스가 어느 엔진을 쓰는지 모르면 `manage_flow_designer(action="list")`부터 확인하세요. 여기에 없으면 `manage_workflow(action="list")`로 레거시 레코드를 찾아보세요.

## `manage_workflow`

레거시 엔진은 이 도구 하나로 다루며, 할 일은 `action`으로 고릅니다. 모든 쓰기에는 `confirm="approve"`가 필요합니다. 먼저 `dry_run=true`로 호출하면 실제로 쓰지 않고 바뀔 내용만 볼 수 있습니다.

### 읽기 action

| Action | 필수 | 선택 | 하는 일 |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | 워크플로우 목록을 조회합니다. `limit`을 지정하지 않으면 10개를 반환합니다. `table`에는 테이블 이름을 쉼표로 구분해 여러 개 넣을 수 있습니다. |
| `get` | `workflow_id` | `include_versions`, `include_activities` | 워크플로우 하나를 조회합니다. 요청하면 버전 이력과 액티비티도 함께 반환합니다. |
| `list_versions` | `workflow_id` | `published_only` | 워크플로우의 버전 목록을 조회합니다. `published_only=true`를 주면 게시된 버전만 나옵니다. |
| `get_activities` | `workflow_id` / `version_id` | - | 한 버전의 액티비티 목록을 조회합니다. `version_id`가 없으면 가장 최근에 게시된 버전을 읽습니다. |
| `export` | `workflow_id` | `version_id`, `output_dir` | 한 버전의 전체 구조를 파일로 저장합니다. 액티비티와 변수, 스크립트, 트랜지션, 시작 조건이 모두 들어갑니다. |
| `verify` | `workflow_id` | `output_dir` | Workflow Editor에서 적용한 스크립트 수정이 서버에 반영됐는지, 내보낸 파일과 비교해 확인합니다. |

### 쓰기 action

| Action | 필수 | 선택 | 하는 일 |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | 워크플로우 레코드를 만듭니다. |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | 워크플로우 레코드를 수정합니다. 선택 항목을 하나 이상 지정해야 합니다. |
| `activate` | `workflow_id` | - | 가장 최근 버전을 게시합니다. 이미 게시된 버전이 있으면 아무것도 바꾸지 않습니다. |
| `deactivate` | `workflow_id` | - | 게시된 버전의 게시를 해제합니다. |
| `delete` | `workflow_id` | `force` | 워크플로우를 삭제합니다. 실행 중인 컨텍스트가 있으면 `force=true`를 주지 않는 한 삭제를 막습니다. |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | 버전에 액티비티를 추가합니다. `activity_type`에는 액티비티 정의의 이름이나 sys_id를 넣습니다. |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | 액티비티를 수정합니다. 선택 항목을 하나 이상 지정해야 합니다. |
| `delete_activity` | `activity_id` | - | 액티비티를 삭제합니다. |
| `reorder_activities` | - | - | 지원하지 않습니다. `REORDER_NOT_SUPPORTED`를 반환하고 아무것도 바꾸지 않습니다. |

### 알아 둘 점

- **활성화는 버전 단위로 합니다.** `wf_workflow`에는 `active` 컬럼이 없습니다. 그래서 `create`와 `update`는 `active` 값을 쓰지 않고, 쓰지 않았다는 사실을 응답으로 알려 줍니다. `activate`와 `deactivate`를 사용하세요.
- **실행 순서는 연결 관계로 정해집니다.** `wf_activity`에는 순서 필드가 없고, `wf_transition` 레코드가 다음에 실행할 액티비티를 정합니다. 순서를 바꾸려면 Workflow Editor에서 트랜지션을 다시 연결하세요.
- **스크립트는 Workflow Editor에서 수정합니다.** 이 도구로는 액티비티 스크립트를 수정하지 않습니다. `export`로 내보낸 파일을 고치고, 에디터에서 적용한 다음(체크아웃, 붙여넣기, 게시) `verify`로 확인하세요.
- **쓸 수 있는 action은 패키지마다 다릅니다.** `standard`에서는 `list`와 `get_activities`를 쓸 수 있습니다. `itsm_developer`에는 `export`와 `verify`가 추가됩니다. `portal_developer`에서는 읽기 action을 모두, `platform_developer`와 `full`에서는 모든 action을 쓸 수 있습니다.

### 사용 예시

활성 워크플로우 목록 조회:

```python
manage_workflow(action="list", active=True, limit=20)
```

워크플로우와 버전 이력 조회:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

특정 버전의 액티비티 조회:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

워크플로우를 파일로 내보내기:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

새 워크플로우를 미리 확인한 뒤 생성:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

가장 최근 버전 게시:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

버전에 액티비티 추가:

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

`manage_flow_designer`는 플로우를 읽고 분석하는 도구입니다. 플로우를 변경하지는 않습니다.

| Action | 필수 | 선택 | 하는 일 |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | 플로우와 서브플로우를 검색합니다. `flow_type`을 지정하면 액션, 플레이북, 의사결정 테이블 목록도 볼 수 있습니다. |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | 플로우 하나를 읽습니다. `include_structure=true`를 주면 조건을 읽기 쉬운 글로 바꾼 단계 트리가 포함됩니다. `node_id`를 주면 한 단계를 전부 읽습니다. |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | 실행 이력을 조회합니다. 필터를 하나 이상 지정해야 하며, `context_id`를 주면 실행 한 건을 봅니다. `source_record`에는 sys_id나 레코드 번호를 넣습니다. `task` 계열이 아닌 테이블의 번호라면 `source_table`도 지정하세요. |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | 두 플로우의 구조, 서브플로우 연결, 트리거를 비교합니다. |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | 커스텀 액션의 단계별 스크립트를 읽습니다. |
| `read_action` | `flow_id` / `action_ref` | - | 커스텀 액션 정의 하나를 읽습니다. |

`standard`, `itsm_developer`, `scripting` 애드온에서는 `list`, `get_detail`, `get_executions`, `get_action_source`를 쓸 수 있습니다. `portal_developer`, `platform_developer`, `full`에서는 `compare`와 `read_action`도 쓸 수 있습니다. `core`에는 `list`만 있습니다.

### 플로우를 변경하려면

플로우를 저장할 때는 processflow 페이로드 전체를 다시 보내야 하는데, 이 도구는 그 내부 형식을 일부만 다룰 수 있습니다. 실제로 API로는 정상으로 읽히는 조건이 화면에서는 비어 있는 일이 있었습니다. 그래서 쓰기 action을 제거했습니다.

변경은 Workflow Studio에서 하세요. 에이전트가 디버그 브라우저에서 `act_in_debug_window`로 직접 조작할 수도 있습니다. 이 도구는 `debug_window` 애드온에 들어 있습니다. 이렇게 하면 저장은 Workflow Studio가 직접 처리합니다.

저장할 때마다 `get_detail`로 플로우를 다시 읽고, 어느 업데이트 세트에 담겼는지 `sys_update_xml`에서 확인하세요. 전체 절차는 `flow-designer-build` 스킬에 있습니다.

### Flow Designer 테이블 맵

| Workflow Studio 탭 | 테이블 |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## 문제 해결

| 메시지 | 원인과 해결 방법 |
| --- | --- |
| `No published versions found for workflow ...` | 게시된 버전이 없는 워크플로우입니다. `list_versions`로 찾은 `version_id`를 지정하세요. |
| `No activity definition named '...'` | `activity_type`과 일치하는 액티비티 정의가 없습니다. `candidates`에 나온 이름 중에서 고르세요. |
| `REORDER_NOT_SUPPORTED` | `wf_activity`에는 순서 필드가 없습니다. Workflow Editor에서 트랜지션을 다시 연결하세요. |
| `... active workflow context(s) are still running ...` | 아직 실행 중인 건이 있습니다. `dry_run=true`로 먼저 확인하고, 그래도 삭제하려면 `force=true`를 지정하세요. |
| `Tool '...' is not available in the current package` | 현재 패키지에 없는 도구입니다. 이 도구가 들어 있는 패키지가 메시지에 나옵니다. `MCP_TOOL_PACKAGE`를 바꾸고 클라이언트를 재시작하세요. |

## 추가 자료

- [ServiceNow 워크플로우 문서](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [ServiceNow 워크플로우 API 참조](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
