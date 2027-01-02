---
title: "服务目录"
description: "ServiceNow Service Catalog integration tools and workflows."
slug: zh/catalog
---

一个工具 `manage_catalog` 即可处理服务目录的分类（`sc_category`）、目录项（`sc_cat_item`）和目录项变量（`item_option_new`）。

| 工具包 | 操作 |
|---|---|
| `service_desk` | 读取操作 |
| `portal_developer`、`itsm_developer`、`full` | 全部操作 |

与本服务器的其他写入一样，写入操作需要 `confirm='approve'`。

## 读取操作

| 操作 | 参数 | 返回 |
|---|---|---|
| `action="list_categories"` | `limit`、`offset`、`query`、`active`、`count_only` | 分类列表 |
| `action="list_items"` | `limit`、`offset`、`query`、`category`、`active`、`count_only` | 目录项列表 |
| `action="get_item"` | `item_id`、`detail` | 目录项及其变量；`detail="full"` 还会返回变量集、选项、UI 策略和脚本 |
| `action="list_item_variables"` | `catalog_item_id` | 变量列表：名称、标签、类型代码、是否必填、默认值、顺序 |
| `action="collect_structure"` | `catalog_id`、`category_id`、`item_id` 三选一 | 其下的所有记录，作为 `export_record_xml(names=...)` 的 update 名称：类别、条目、关联行、变量集、变量、选项、UI 策略及其动作、客户端脚本。从未定制过的记录（没有 update 版本）单独列出；共享记录（user criteria、flow）和指向其他目录的关联只报告，不导出 |

两个列表操作返回以下字段：

- `count`：本页的行数。
- `total`：服务器上符合条件的总数。
- `more`：只在还有下一页时出现，并给出下一次请求要用的 offset。

服务器没有返回总数时，响应会标出 `total_unknown`，不会自行猜测。`count_only=true` 只返回数量。

## 写入操作

| 操作 | 必填 | 可选 |
|---|---|---|
| `action="create_category"` | `title` | `description`、`parent`、`icon`、`active`、`order` |
| `action="update_category"` | `category_id` 及至少一个字段 | 与 create 相同的字段 |
| `action="update_item"` | `item_id` 及至少一个字段 | `name`、`short_description`、`description`、`category`、`price`、`active`、`order`、`sc_catalogs`、`flow_designer_flow`、`workflow`、`item_options` |
| `action="move_items"` | `item_ids`、`target_category_id` | |
| `action="create_variable"` | `variable_name`、`variable_type`、`label`，以及 `catalog_item_id` 或 `variable_set` 二选一 | `mandatory`、`help_text`、`default_value`、`description`、`order`、`reference_table`、`reference_qualifier`、`max_length`、`min`、`max`、`layout`、`display_title`、`map_to_field`、`target_field` |
| `action="update_variable"` | `variable_id` 及至少一个字段 | `variable_name`、`variable_type`、`label`、`reference_table`、`reference_qualifier`、`mandatory`、`help_text`、`default_value`、`description`、`order`、`max_length`、`min`、`max`、`layout`、`display_title` |
| `action="create_item"` | `name` | `short_description`、`description`、`category`、`sc_catalogs`、`active`、`flow_designer_flow`、`workflow` |
| `action="create_record_producer"` | `name`、`table_name` | `short_description`、`category`、`sc_catalogs`、`script`、`active` |
| `action="copy_item"` | `item_id`、`name` | |
| `action="create_variable_set"` | `title`、`internal_name` | `description`、`set_type`、`order`、`display_title`、`layout` |
| `action="update_variable_set"` | `variable_set` 及至少一个字段 | `title`、`internal_name`、`description`、`set_type`、`order`、`display_title`、`layout` |
| `action="attach_variable_set"` | `catalog_item_id`、`variable_set` | `order` |
| `action="detach_variable_set"` | `catalog_item_id`、`variable_set` | |
| `action="set_choices"` | `variable_id`、`choices` | |
| `action="create_client_script"` | `name`、`script_type`、`script`、`catalog_item_id` 或 `variable_set` 二选一；`onChange` 还需要 `cat_variable` | `ui_type`、`applies_catalog`、`applies_req_item`、`applies_sc_task` |
| `action="create_user_criteria"` | `name`、`conditions` | `short_description`、`match_all` |
| `action="attach_user_criteria"` | `user_criteria`、`access`、`catalog_item_id` 或 `category_id` 二选一 | |
| `action="detach_user_criteria"` | `user_criteria`、`access`、`catalog_item_id` 或 `category_id` 二选一 | |

### 注意事项

- 新建或复制的目录项和记录生成器默认为停用状态。如需立即启用，请在 `action="create_item"` 或 `action="create_record_producer"` 中传入 `active=true`。
- 一个目录项只能设置 `flow_designer_flow` 或 `workflow` 之一。
- `action="set_choices"` 需要传入最终的完整选项列表：`[{value, text, order, inactive}]`。
- 如果实例没有保存部分复制内容，`action="copy_item"` 会返回 `complete: false` 并说明缺少什么。
- `access` 的值为 `available` 或 `not_available`。`conditions` 按 `user`、`group`、`role`、`company`、`department`、`location` 填写 sys_id 列表。

### 变量类型

`item_option_new.type` 存储的是数字代码，而不是单词。传入代码或其标签都可以：

| 代码 | 标签 |
|---|---|
| `6` | Single Line Text |
| `2` | Multi Line Text |
| `5` | Select Box |
| `3` | Multiple Choice |
| `7` | CheckBox |
| `8` | Reference |
| `9` | Date |
| `10` | Date/Time |

写入前会与该实例自己的选项列表（`sys_choice`）核对，因此实例中新增的选项同样可用。不在列表中的值会被拒绝，并列出所有有效代码。如果选项列表无法读取，则不写入任何内容。

### 长度与范围

- `item_option_new` 没有 `max_length` 列。`max_length` 会按平台自身的方式，以 `max_length=N` 的形式保存在变量的 `attributes` 中。
- `min` 和 `max` 设置的是评分量表（rating scale）的范围 `scale_min` 和 `scale_max`。

## 预览

任何写入操作都可以传 `dry_run=true`：

- `action="update_category"` 和 `action="update_item"` 返回逐字段的差异。
- 其他写入操作会显示将要进行的更改。

两种情况都不会写入任何内容。服务器对所有工具强制执行这一规则，预览不可能变成真正的写入。

## 提示示例

- "列出目录分类，以及每个分类下有多少目录项。"
- "显示 'New Laptop' 目录项的变量。"
- "给该目录项添加一个必填的 Single Line Text 变量 'asset_tag'，先预览。"
- "把这三个目录项移到 Hardware 分类。"
