---
title: "サービスカタログ"
description: "ServiceNow Service Catalog integration tools and workflows."
slug: ja/catalog
---

1 つのツール `manage_catalog` で、サービスカタログのカテゴリ（`sc_category`）、アイテム（`sc_cat_item`）、アイテム変数（`item_option_new`）を扱います。

| パッケージ | アクション |
|---|---|
| `service_desk` | 読み取りアクション |
| `portal_developer`, `itsm_developer`, `full` | すべてのアクション |

書き込みアクションには、このサーバーの他の書き込みと同じく `confirm='approve'` が必要です。

## 読み取りアクション

| アクション | 引数 | 戻り値 |
|---|---|---|
| `action="list_categories"` | `limit`, `offset`, `query`, `active`, `count_only` | カテゴリ一覧 |
| `action="list_items"` | `limit`, `offset`, `query`, `category`, `active`, `count_only` | アイテム一覧 |
| `action="get_item"` | `item_id`, `detail` | アイテムとその変数。`detail="full"` を指定すると変数セット、選択肢、UI ポリシー、スクリプトも含む |
| `action="list_item_variables"` | `catalog_item_id` | 変数一覧：名前、ラベル、タイプコード、必須、既定値、順序 |
| `action="collect_structure"` | `catalog_id`、`category_id`、`item_id` のいずれか一つ | その配下の全レコードを `export_record_xml(names=...)` に渡す update 名として：カテゴリ、アイテム、リンク行、変数セット、変数、選択肢、UI ポリシーとアクション、クライアントスクリプト。一度もカスタマイズされていないレコード（update バージョンなし）は別に示し、共有レコード（user criteria、フロー）と他カタログへのリンクは報告のみでエクスポートしません |

2 つの一覧アクションは次の値を返します。

- `count`：このページの件数。
- `total`：サーバー上で条件に一致する件数。
- `more`：次のページがあるときだけ返り、次に指定する offset も示します。

サーバーが件数を返さない場合は推測せず、`total_unknown` と示します。`count_only=true` を指定すると件数だけを返します。

## 書き込みアクション

| アクション | 必須 | 任意 |
|---|---|---|
| `action="create_category"` | `title` | `description`, `parent`, `icon`, `active`, `order` |
| `action="update_category"` | `category_id` と 1 つ以上のフィールド | create と同じフィールド |
| `action="update_item"` | `item_id` と 1 つ以上のフィールド | `name`, `short_description`, `description`, `category`, `price`, `active`, `order`, `sc_catalogs`, `flow_designer_flow`, `workflow`, `item_options` |
| `action="move_items"` | `item_ids`, `target_category_id` | |
| `action="create_variable"` | `variable_name`, `variable_type`, `label` と、`catalog_item_id` または `variable_set` のどちらか | `mandatory`, `help_text`, `default_value`, `description`, `order`, `reference_table`, `reference_qualifier`, `max_length`, `min`, `max`, `layout`, `display_title`, `map_to_field`, `target_field` |
| `action="update_variable"` | `variable_id` と 1 つ以上のフィールド | `variable_name`, `variable_type`, `label`, `reference_table`, `reference_qualifier`, `mandatory`, `help_text`, `default_value`, `description`, `order`, `max_length`, `min`, `max`, `layout`, `display_title` |
| `action="create_item"` | `name` | `short_description`, `description`, `category`, `sc_catalogs`, `active`, `flow_designer_flow`, `workflow` |
| `action="create_record_producer"` | `name`, `table_name` | `short_description`, `category`, `sc_catalogs`, `script`, `active` |
| `action="copy_item"` | `item_id`, `name` | |
| `action="create_variable_set"` | `title`, `internal_name` | `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="update_variable_set"` | `variable_set` と 1 つ以上のフィールド | `title`, `internal_name`, `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="attach_variable_set"` | `catalog_item_id`, `variable_set` | `order` |
| `action="detach_variable_set"` | `catalog_item_id`, `variable_set` | |
| `action="set_choices"` | `variable_id`, `choices` | |
| `action="create_client_script"` | `name`, `script_type`, `script`, `catalog_item_id` または `variable_set` のどちらか。`onChange` の場合は `cat_variable` も必要 | `ui_type`, `applies_catalog`, `applies_req_item`, `applies_sc_task` |
| `action="create_user_criteria"` | `name`, `conditions` | `short_description`, `match_all` |
| `action="attach_user_criteria"` | `user_criteria`, `access`, `catalog_item_id` または `category_id` のどちらか | |
| `action="detach_user_criteria"` | `user_criteria`, `access`, `catalog_item_id` または `category_id` のどちらか | |

### 知っておくべきこと

- 新規作成またはコピーしたアイテムとレコードプロデューサーは、無効な状態で作成されます。すぐに有効にするには、`action="create_item"` または `action="create_record_producer"` に `active=true` を渡してください。
- アイテムに指定できるのは `flow_designer_flow` と `workflow` のどちらか一方です。
- `action="set_choices"` には、最終的な選択肢の一覧全体を渡します：`[{value, text, order, inactive}]`。
- `action="copy_item"` は、インスタンスに保存されなかった内容がある場合、`complete: false` とその内容を返します。
- `access` は `available` または `not_available` です。`conditions` には `user`、`group`、`role`、`company`、`department`、`location` ごとに sys_id の一覧を指定します。

### 変数タイプ

`item_option_new.type` に保存されるのは単語ではなく数値コードです。コードかラベルのどちらかを渡してください。

| コード | ラベル |
|---|---|
| `6` | Single Line Text |
| `2` | Multi Line Text |
| `5` | Select Box |
| `3` | Multiple Choice |
| `7` | CheckBox |
| `8` | Reference |
| `9` | Date |
| `10` | Date/Time |

書き込む前に、そのインスタンス自身の選択肢一覧（`sys_choice`）と照合するため、インスタンスで追加した選択肢も受け付けます。一覧にない値は拒否し、有効なコードをすべて示します。選択肢一覧を読めない場合は何も書き込みません。

### 長さと範囲

- `item_option_new` には `max_length` 列がありません。`max_length` はプラットフォームと同じ方法で、変数の `attributes` に `max_length=N` として保存されます。
- `min` と `max` は評価スケール（rating scale）の範囲である `scale_min`、`scale_max` を設定します。

## プレビュー

どの書き込みアクションにも `dry_run=true` を渡せます。

- `action="update_category"` と `action="update_item"` はフィールドごとの差分を返します。
- それ以外の書き込みアクションは、行われる変更を表示します。

どちらの場合も何も書き込みません。このルールはサーバーがすべてのツールに強制しているため、プレビューが実際の書き込みに変わることはありません。

## プロンプト例

- 「カタログのカテゴリと、カテゴリごとのアイテム数を見せて。」
- 「'New Laptop' アイテムの変数を見せて。」
- 「そのアイテムに必須の Single Line Text 変数 'asset_tag' を追加して。まずプレビューで。」
- 「この 3 つのアイテムを Hardware カテゴリに移して。」
