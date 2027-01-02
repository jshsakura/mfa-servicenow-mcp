---
title: "ワークフロー管理"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: ja/workflow_management
---

ServiceNow にはワークフローエンジンが 2 つあり、使うツールも異なります。

| エンジン | テーブル | ツール | 権限 |
| --- | --- | --- | --- |
| レガシーワークフロー | `wf_workflow` | `manage_workflow` | パッケージに応じて読み取りと書き込み |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | すべてのパッケージで読み取り専用 |

どちらのエンジンか分からない場合は、まず `manage_flow_designer(action="list")` を実行してください。見つからなければ、`manage_workflow(action="list")` でレガシーのレコードを探します。

## `manage_workflow`

レガシーエンジンはこのツール 1 つで扱い、操作は `action` で選びます。書き込みにはすべて `confirm="approve"` が必要です。先に `dry_run=true` を指定すると、書き込まずに変更内容だけを確認できます。

### 読み取りアクション

| アクション | 必須 | 任意 | 内容 |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | ワークフローを一覧表示します。`limit` を指定しない場合は 10 件を返します。`table` にはテーブル名をカンマ区切りで複数指定できます。 |
| `get` | `workflow_id` | `include_versions`, `include_activities` | ワークフローを 1 件取得します。指定すれば、バージョン履歴やアクティビティも返します。 |
| `list_versions` | `workflow_id` | `published_only` | ワークフローのバージョンを一覧表示します。`published_only=true` を指定すると、公開済みのものだけを返します。 |
| `get_activities` | `workflow_id` / `version_id` | - | 1 つのバージョンのアクティビティを一覧表示します。`version_id` がない場合は、最新の公開済みバージョンを読み取ります。 |
| `export` | `workflow_id` | `version_id`, `output_dir` | バージョン全体をファイルに書き出します。アクティビティとその変数、スクリプト、トランジション、開始条件が含まれます。 |
| `verify` | `workflow_id` | `output_dir` | Workflow Editor で適用したスクリプトの変更がサーバーに反映されたかを、書き出したファイルと比べて確認します。 |

### 書き込みアクション

| アクション | 必須 | 任意 | 内容 |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | ワークフローのレコードを作成します。 |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | ワークフローのレコードを更新します。任意項目を 1 つ以上指定してください。 |
| `activate` | `workflow_id` | - | 最新のバージョンを公開します。公開済みのバージョンがすでにある場合は何も変更しません。 |
| `deactivate` | `workflow_id` | - | 公開済みのバージョンを非公開にします。 |
| `delete` | `workflow_id` | `force` | ワークフローを削除します。実行中のコンテキストがある場合は、`force=true` を指定しない限り削除しません。 |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | バージョンにアクティビティを追加します。`activity_type` には、アクティビティ定義の名前または sys_id を指定します。 |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | アクティビティを更新します。任意項目を 1 つ以上指定してください。 |
| `delete_activity` | `activity_id` | - | アクティビティを削除します。 |
| `reorder_activities` | - | - | サポートしていません。`REORDER_NOT_SUPPORTED` を返し、何も変更しません。 |

### 知っておくべきこと

- **有効化はバージョン単位です。** `wf_workflow` に `active` 列はありません。そのため `create` と `update` は `active` を書き込まず、その旨を応答で知らせます。`activate` と `deactivate` を使ってください。
- **実行順序は接続関係で決まります。** `wf_activity` に順序のフィールドはなく、次に何を実行するかは `wf_transition` のレコードが決めます。順序を変えるには、Workflow Editor でトランジションをつなぎ直してください。
- **スクリプトは Workflow Editor で編集します。** このツールではアクティビティのスクリプトを編集しません。`export` で書き出したファイルを編集し、エディターで適用してから（チェックアウト、貼り付け、公開）、`verify` で確認してください。
- **使えるアクションはパッケージによって異なります。** `standard` では `list` と `get_activities` を使えます。`itsm_developer` では `export` と `verify` も使えます。`portal_developer` ではすべての読み取りアクション、`platform_developer` と `full` ではすべてのアクションを使えます。

### 使用例

有効なワークフローを一覧表示する:

```python
manage_workflow(action="list", active=True, limit=20)
```

ワークフローをバージョン履歴とともに取得する:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

特定のバージョンのアクティビティを取得する:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

ワークフローをファイルに書き出す:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

新しいワークフローをプレビューしてから作成する:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

最新のバージョンを公開する:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

バージョンにアクティビティを追加する:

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

`manage_flow_designer` は、フローの読み取りと分析を行うツールです。フローは変更しません。

| アクション | 必須 | 任意 | 内容 |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | フローとサブフローを検索します。`flow_type` を指定すると、アクション、プレイブック、デシジョンテーブルも一覧表示できます。 |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | フローを 1 件読み取ります。`include_structure=true` を指定すると、条件を読みやすい文に変換したステップツリーが加わります。`node_id` を指定すると、1 つのステップをすべて読み取ります。 |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | 実行履歴を表示します。フィルターを 1 つ以上指定してください。`context_id` を指定すると、1 件の実行を表示します。`source_record` には sys_id またはレコード番号を指定します。`task` 系以外のテーブルの番号を使う場合は `source_table` も指定してください。 |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | 2 つのフローの構造、サブフローの接続、トリガーを比較します。 |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | カスタムアクションの各ステップのスクリプトを読み取ります。 |
| `read_action` | `flow_id` / `action_ref` | - | カスタムアクションの定義を 1 件読み取ります。 |

`standard`、`itsm_developer`、`scripting` アドオンでは `list`、`get_detail`、`get_executions`、`get_action_source` を使えます。`portal_developer`、`platform_developer`、`full` では `compare` と `read_action` も使えます。`core` にあるのは `list` だけです。

### フローを変更するには

フローの保存では processflow のペイロード全体を送り返しますが、このツールが扱えるのは内部形式の一部だけです。実際に、API では正しく読める条件が画面では空になることがありました。そのため、書き込みアクションは削除しました。

変更は Workflow Studio で行ってください。エージェントがデバッグブラウザーで `act_in_debug_window` を使い、直接操作することもできます。このツールは `debug_window` アドオンに含まれます。この方法では、保存は Workflow Studio 自身が処理します。

保存するたびに `get_detail` でフローを読み直し、どの更新セットに記録されたかを `sys_update_xml` で確認してください。手順全体は `flow-designer-build` スキルにあります。

### Flow Designer テーブルマップ

| Workflow Studio のタブ | テーブル |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## トラブルシューティング

| メッセージ | 原因と対処 |
| --- | --- |
| `No published versions found for workflow ...` | 公開済みのバージョンがないワークフローです。`list_versions` で調べた `version_id` を指定してください。 |
| `No activity definition named '...'` | `activity_type` に一致するアクティビティ定義がありません。`candidates` にある名前から選んでください。 |
| `REORDER_NOT_SUPPORTED` | `wf_activity` に順序のフィールドはありません。Workflow Editor でトランジションをつなぎ直してください。 |
| `... active workflow context(s) are still running ...` | このワークフローはまだ実行中です。`dry_run=true` で確認し、それでも削除する場合だけ `force=true` を指定してください。 |
| `Tool '...' is not available in the current package` | 現在のパッケージに含まれていないツールです。含まれるパッケージはメッセージに表示されます。`MCP_TOOL_PACKAGE` を変更し、クライアントを再起動してください。 |

## 関連資料

- [ServiceNow ワークフローのドキュメント](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [ServiceNow ワークフロー API リファレンス](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
