---
title: "Catálogo de servicios"
description: "ServiceNow Service Catalog integration tools and workflows."
slug: es/catalog
---

Una sola herramienta, `manage_catalog`, cubre las categorías del catálogo de servicios (`sc_category`), los artículos (`sc_cat_item`) y las variables de artículo (`item_option_new`).

| Paquete | Acciones |
|---|---|
| `service_desk` | las acciones de lectura |
| `portal_developer`, `itsm_developer`, `full` | todas las acciones |

Las acciones de escritura necesitan `confirm='approve'`, como cualquier escritura en este servidor.

## Acciones de lectura

| Acción | Argumentos | Devuelve |
|---|---|---|
| `action="list_categories"` | `limit`, `offset`, `query`, `active`, `count_only` | las categorías |
| `action="list_items"` | `limit`, `offset`, `query`, `category`, `active`, `count_only` | los artículos |
| `action="get_item"` | `item_id`, `detail` | el artículo y sus variables; `detail="full"` añade conjuntos de variables, opciones, políticas de UI y scripts |
| `action="list_item_variables"` | `catalog_item_id` | las variables: nombre, etiqueta, código de tipo, obligatoria, valor por defecto, orden |
| `action="collect_structure"` | uno de `catalog_id`, `category_id`, `item_id` | todos los registros que cuelgan de él, como nombres de update para `export_record_xml(names=...)`: categorías, elementos, filas de enlace, conjuntos, variables, opciones, políticas de UI y sus acciones, client scripts. Los registros nunca personalizados (sin versión de update) se listan aparte; los compartidos (user criteria, flujos) y los enlaces a otros catálogos se informan, no se exportan |

Las dos acciones de listado devuelven:

- `count`: las filas de esta página.
- `total`: cuántas filas coinciden en el servidor.
- `more`: solo aparece cuando hay otra página, e indica el offset que hay que pedir a continuación.

Si el servidor no envía el total, la respuesta indica `total_unknown` en lugar de adivinarlo. Con `count_only=true` solo se devuelve el número.

## Acciones de escritura

| Acción | Obligatorio | Opcional |
|---|---|---|
| `action="create_category"` | `title` | `description`, `parent`, `icon`, `active`, `order` |
| `action="update_category"` | `category_id` y al menos un campo | los mismos campos que create |
| `action="update_item"` | `item_id` y al menos un campo | `name`, `short_description`, `description`, `category`, `price`, `active`, `order`, `sc_catalogs`, `flow_designer_flow`, `workflow`, `item_options` |
| `action="move_items"` | `item_ids`, `target_category_id` | |
| `action="create_variable"` | `variable_name`, `variable_type`, `label` y uno de `catalog_item_id`, `variable_set` | `mandatory`, `help_text`, `default_value`, `description`, `order`, `reference_table`, `reference_qualifier`, `max_length`, `min`, `max`, `layout`, `display_title`, `map_to_field`, `target_field` |
| `action="update_variable"` | `variable_id` y al menos un campo | `variable_name`, `variable_type`, `label`, `reference_table`, `reference_qualifier`, `mandatory`, `help_text`, `default_value`, `description`, `order`, `max_length`, `min`, `max`, `layout`, `display_title` |
| `action="create_item"` | `name` | `short_description`, `description`, `category`, `sc_catalogs`, `active`, `flow_designer_flow`, `workflow` |
| `action="create_record_producer"` | `name`, `table_name` | `short_description`, `category`, `sc_catalogs`, `script`, `active` |
| `action="copy_item"` | `item_id`, `name` | |
| `action="create_variable_set"` | `title`, `internal_name` | `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="update_variable_set"` | `variable_set` y al menos un campo | `title`, `internal_name`, `description`, `set_type`, `order`, `display_title`, `layout` |
| `action="attach_variable_set"` | `catalog_item_id`, `variable_set` | `order` |
| `action="detach_variable_set"` | `catalog_item_id`, `variable_set` | |
| `action="set_choices"` | `variable_id`, `choices` | |
| `action="create_client_script"` | `name`, `script_type`, `script`, uno de `catalog_item_id`, `variable_set`; `cat_variable` si es `onChange` | `ui_type`, `applies_catalog`, `applies_req_item`, `applies_sc_task` |
| `action="create_user_criteria"` | `name`, `conditions` | `short_description`, `match_all` |
| `action="attach_user_criteria"` | `user_criteria`, `access`, uno de `catalog_item_id`, `category_id` | |
| `action="detach_user_criteria"` | `user_criteria`, `access`, uno de `catalog_item_id`, `category_id` | |

### Qué conviene saber

- Los artículos, record producers y copias nuevos se crean inactivos. Para activarlos de inmediato, pasa `active=true` a `action="create_item"` o `action="create_record_producer"`.
- Un artículo admite `flow_designer_flow` o `workflow`, no ambos.
- `action="set_choices"` recibe la lista final completa: `[{value, text, order, inactive}]`.
- `action="copy_item"` devuelve `complete: false` con notas si la instancia no guardó parte de la copia.
- `access` es `available` o `not_available`. `conditions` asigna listas de sys_id a `user`, `group`, `role`, `company`, `department` o `location`.

### Tipos de variable

`item_option_new.type` guarda un número, no una palabra. Pasa el número o su etiqueta:

| Código | Etiqueta |
|---|---|
| `6` | Single Line Text |
| `2` | Multi Line Text |
| `5` | Select Box |
| `3` | Multiple Choice |
| `7` | CheckBox |
| `8` | Reference |
| `9` | Date |
| `10` | Date/Time |

Antes de escribir, la herramienta compara el valor con la lista de opciones de la propia instancia (`sys_choice`), así que también acepta las opciones añadidas en tu instancia. Un valor que no está en la lista se rechaza, y el rechazo enumera todos los códigos válidos. Si la lista de opciones no se puede leer, no se escribe nada.

### Longitud y rango

- `item_option_new` no tiene columna `max_length`. `max_length` se guarda en los `attributes` de la variable como `max_length=N`, igual que lo guarda la plataforma.
- `min` y `max` fijan `scale_min` y `scale_max`, el rango de una escala de valoración.

## Vistas previas

Puedes pasar `dry_run=true` en cualquier acción de escritura:

- `action="update_category"` y `action="update_item"` devuelven las diferencias campo a campo.
- Las demás acciones de escritura muestran el cambio que harían.

En ambos casos no se escribe nada. El servidor lo impone en todas las herramientas, así que una vista previa no puede convertirse en una escritura.

## Ejemplos de instrucciones

- "Lista las categorías del catálogo y cuántos artículos tiene cada una."
- "Muestra las variables del artículo 'New Laptop'."
- "Añade a ese artículo una variable Single Line Text obligatoria llamada 'asset_tag'. Primero una vista previa."
- "Mueve estos tres artículos a la categoría Hardware."
