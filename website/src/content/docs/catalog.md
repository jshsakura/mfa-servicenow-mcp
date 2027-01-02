---
title: "Service Catalog"
description: "ServiceNow Service Catalog integration tools and workflows."
slug: catalog
---

One tool, `manage_catalog`, covers service catalog categories (`sc_category`),
items (`sc_cat_item`) and item variables (`item_option_new`).

| Package | Actions |
|---|---|
| `service_desk` | the read actions |
| `portal_developer`, `itsm_developer`, `full` | every action |

Write actions need `confirm='approve'`, like every write in this server.

## Read actions

| Action | Arguments | Returns |
|---|---|---|
| `action="list_categories"` | `limit`, `offset`, `query`, `active`, `count_only` | categories |
| `action="list_items"` | `limit`, `offset`, `query`, `category`, `active`, `count_only` | items |
| `action="get_item"` | `item_id`, `detail` | the item and its variables; `detail="full"` adds variable sets, choices, UI policies and scripts |
| `action="list_item_variables"` | `catalog_item_id` | variables: name, label, type code, mandatory, default, order |
| `action="collect_structure"` | one of `catalog_id`, `category_id`, `item_id` | every record under it as update names for `export_record_xml(names=...)`: categories, items, link rows, sets, variables, choices, UI policies and actions, client scripts. Never-customized records (no update version) are listed apart; shared records (user criteria, flows) and links to other catalogs are reported, not exported |

The two list actions return:

- `count`: the rows on this page.
- `total`: how many rows match on the server.
- `more`: present when there is another page. It also gives the offset to ask
  for next.

If the server sends no match count, the response says `total_unknown` instead
of guessing one. `count_only=true` returns just the count.

## Write actions

| Action | Required | Optional |
|---|---|---|
| `action="create_category"` | `title` | `description`, `parent`, `icon`, `active`, `order` |
| `action="update_category"` | `category_id` and one field or more | the same fields as create |
| `action="update_item"` | `item_id` and one field or more | `name`, `short_description`, `description`, `category`, `price`, `active`, `order`, `sc_catalogs`, `flow_designer_flow`, `workflow`, `item_options` |
| `action="move_items"` | `item_ids`, `target_category_id` | |
| `action="create_variable"` | `variable_name`, `variable_type`, `label`, and one of `catalog_item_id`, `variable_set` | `mandatory`, `help_text`, `default_value`, `description`, `order`, `reference_table`, `reference_qualifier`, `max_length`, `min`, `max`, `layout`, `display_title`, `map_to_field`, `target_field` |
| `action="update_variable"` | `variable_id` and one field or more | `variable_name`, `variable_type`, `label`, `reference_table`, `reference_qualifier`, `mandatory`, `help_text`, `default_value`, `description`, `order`, `max_length`, `min`, `max`, `layout`, `display_title` |
| `action="create_item"` | `name` | `short_description`, `description`, `category`, `sc_catalogs`, `active`, `flow_designer_flow`, `workflow` |
| `action="create_record_producer"` | `name`, `table_name` | `short_description`, `category`, `sc_catalogs`, `script`, `active` |
| `action="copy_item"` | `item_id`, `name` | |
| `action="create_variable_set"` | `title`, `internal_name` | `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="update_variable_set"` | `variable_set` and one field or more | `title`, `internal_name`, `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="attach_variable_set"` | `catalog_item_id`, `variable_set` | `order` |
| `action="detach_variable_set"` | `catalog_item_id`, `variable_set` | |
| `action="set_choices"` | `variable_id`, `choices` | |
| `action="create_client_script"` | `name`, `script_type`, `script`, one of `catalog_item_id`, `variable_set`; `cat_variable` for `onChange` | `ui_type`, `applies_catalog`, `applies_req_item`, `applies_sc_task` |
| `action="create_user_criteria"` | `name`, `conditions` | `short_description`, `match_all` |
| `action="attach_user_criteria"` | `user_criteria`, `access`, one of `catalog_item_id`, `category_id` | |
| `action="detach_user_criteria"` | `user_criteria`, `access`, one of `catalog_item_id`, `category_id` | |

### Good to know

- New items, record producers and copies start inactive. Pass `active=true` to `action="create_item"` or `action="create_record_producer"` if you want them live at once.
- Set `flow_designer_flow` or `workflow` on an item, not both.
- `action="set_choices"` takes the complete list you want: `[{value, text, order, inactive}]`.
- `action="copy_item"` returns `complete: false` with notes when the instance did not store part of the copy.
- `access` is `available` or `not_available`. `conditions` maps `user`, `group`, `role`, `company`, `department` or `location` to sys_ids.

### Variable types

`item_option_new.type` stores a number, not a word. Pass the number or its label:

| Code | Label |
|---|---|
| `6` | Single Line Text |
| `2` | Multi Line Text |
| `5` | Select Box |
| `3` | Multiple Choice |
| `7` | CheckBox |
| `8` | Reference |
| `9` | Date |
| `10` | Date/Time |

Before writing, the tool checks the value against the instance's own choice list
(`sys_choice`), so options added on your instance are accepted too. A value
that is not on the list is refused, and the refusal lists every valid code.
If the choice list cannot be read, nothing is written.

### Length and range

- `item_option_new` has no `max_length` column. `max_length` is saved in the
  variable's `attributes` as `max_length=N`, the same way the platform saves it.
- `min` and `max` set `scale_min` and `scale_max`, the range of a rating scale.

## Previews

Pass `dry_run=true` on any write action:

- `action="update_category"` and `action="update_item"` return a field-by-field diff.
- Every other write action shows the change it would make.

Either way, nothing is written. The server enforces this for every tool. A
preview cannot turn into a write.

## Example prompts

- "List the catalog categories and how many items each one holds."
- "Show the variables on the 'New Laptop' item."
- "Add a mandatory Single Line Text variable 'asset_tag' to that item. Preview it first."
- "Move these three items into the Hardware category."
