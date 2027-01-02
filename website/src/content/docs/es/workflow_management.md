---
title: "Gestión de flujos de trabajo"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: es/workflow_management
---

ServiceNow tiene dos motores de flujos de trabajo y cada uno usa su propia herramienta.

| Motor | Tabla | Herramienta | Acceso |
| --- | --- | --- | --- |
| Workflow heredado | `wf_workflow` | `manage_workflow` | Lectura y escritura, según el paquete |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | Solo lectura en todos los paquetes |

Si no sabes qué motor usa un proceso, empieza con `manage_flow_designer(action="list")`. Si no aparece, busca los registros heredados con `manage_workflow(action="list")`.

## `manage_workflow`

Una sola herramienta cubre el motor heredado y `action` elige la operación. Toda escritura requiere `confirm="approve"`. Usa antes `dry_run=true` para ver el cambio sin aplicarlo.

### Acciones de lectura

| Acción | Obligatorio | Opcional | Qué hace |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | Lista los workflows. Devuelve 10 registros si no indicas `limit`. `table` admite varios nombres de tabla separados por comas. |
| `get` | `workflow_id` | `include_versions`, `include_activities` | Devuelve un workflow, con su historial de versiones o sus actividades si lo pides. |
| `list_versions` | `workflow_id` | `published_only` | Lista las versiones de un workflow. `published_only=true` devuelve solo las publicadas. |
| `get_activities` | `workflow_id` / `version_id` | - | Lista las actividades de una versión. Sin `version_id`, lee la última versión publicada. |
| `export` | `workflow_id` | `version_id`, `output_dir` | Guarda en disco la estructura completa de una versión: actividades con sus variables y scripts, transiciones y condición de inicio. |
| `verify` | `workflow_id` | `output_dir` | Comprueba si los cambios de script que aplicaste en Workflow Editor llegaron al servidor, comparándolo con los archivos exportados. |

### Acciones de escritura

| Acción | Obligatorio | Opcional | Qué hace |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | Crea un registro de workflow. |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | Actualiza un registro de workflow. Hay que indicar al menos un campo opcional. |
| `activate` | `workflow_id` | - | Publica la versión más reciente, salvo que ya haya una publicada. |
| `deactivate` | `workflow_id` | - | Retira la publicación de la versión publicada. |
| `delete` | `workflow_id` | `force` | Elimina un workflow. Si aún hay contextos en ejecución, lo impide salvo que indiques `force=true`. |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | Añade una actividad a una versión. `activity_type` es el nombre o el sys_id de una definición de actividad. |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | Actualiza una actividad. Hay que indicar al menos un campo opcional. |
| `delete_activity` | `activity_id` | - | Elimina una actividad. |
| `reorder_activities` | - | - | No se admite. Devuelve `REORDER_NOT_SUPPORTED` y no cambia nada. |

### Qué conviene saber

- **La activación pertenece a la versión.** `wf_workflow` no tiene columna `active`, así que `create` y `update` no la escriben y lo indican en la respuesta. Usa `activate` y `deactivate`.
- **El orden lo marcan las conexiones.** `wf_activity` no tiene campo de orden: los registros `wf_transition` deciden qué se ejecuta a continuación. Para cambiar el orden, reconecta las transiciones en Workflow Editor.
- **Edita los scripts en Workflow Editor.** Esta herramienta no edita los scripts de las actividades. Ejecuta `export`, edita el archivo exportado, aplícalo en el editor (checkout, pegar, publicar) y después ejecuta `verify`.
- **El paquete determina las acciones disponibles.** `standard` tiene `list` y `get_activities`; `itsm_developer` añade `export` y `verify`; `portal_developer` tiene todas las acciones de lectura; `platform_developer` y `full` tienen todas las acciones.

### Ejemplos

Listar los workflows activos:

```python
manage_workflow(action="list", active=True, limit=20)
```

Consultar un workflow con sus versiones:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

Consultar las actividades de una versión concreta:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

Exportar un workflow a disco:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

Previsualizar un workflow nuevo y después crearlo:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

Publicar la versión más reciente:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

Añadir una actividad a una versión:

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

`manage_flow_designer` lee y analiza flujos. No los modifica.

| Acción | Obligatorio | Opcional | Qué hace |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | Busca flujos y subflujos. Con `flow_type` también lista acciones, playbooks y tablas de decisión. |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | Lee un flujo. `include_structure=true` añade el árbol de pasos con las condiciones en texto legible; `node_id` lee un paso completo. |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | Muestra el historial de ejecuciones, o una sola con `context_id`. Requiere al menos un filtro. `source_record` admite un sys_id o un número de registro; si el número no es de una tabla derivada de `task`, indica `source_table`. |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | Compara dos flujos: estructura, subflujos vinculados y triggers. |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | Lee los scripts de los pasos de una acción personalizada. |
| `read_action` | `flow_id` / `action_ref` | - | Lee la definición de una acción personalizada. |

`standard`, `itsm_developer` y el complemento `scripting` tienen `list`, `get_detail`, `get_executions` y `get_action_source`. `portal_developer`, `platform_developer` y `full` tienen además `compare` y `read_action`. `core` solo tiene `list`.

### Cómo modificar un flujo

Al guardar un flujo se reenvía todo el payload de processflow, y esta herramienta solo cubre una parte de ese formato interno. En un caso, una condición se leía bien por la API pero aparecía vacía en pantalla. Por eso se retiraron las acciones de escritura.

Haz el cambio en Workflow Studio. El agente también puede hacerlo en el navegador de depuración con `act_in_debug_window`, incluida en el complemento `debug_window`. Así es Workflow Studio quien guarda su propio payload.

Después de cada guardado, vuelve a leer el flujo con `get_detail` y comprueba en `sys_update_xml` qué conjunto de actualizaciones lo capturó. La skill `flow-designer-build` describe todo el procedimiento.

### Mapa de tablas de Flow Designer

| Pestaña de Workflow Studio | Tabla |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## Resolución de problemas

| Mensaje | Causa y solución |
| --- | --- |
| `No published versions found for workflow ...` | El workflow no tiene ninguna versión publicada. Indica un `version_id` obtenido con `list_versions`. |
| `No activity definition named '...'` | `activity_type` no coincide con ninguna definición de actividad. Elige uno de los nombres de `candidates`. |
| `REORDER_NOT_SUPPORTED` | `wf_activity` no tiene campo de orden. Reconecta las transiciones en Workflow Editor. |
| `... active workflow context(s) are still running ...` | Este workflow todavía tiene ejecuciones activas. Revísalas con `dry_run=true` e indica `force=true` solo si aun así quieres eliminarlo. |
| `Tool '...' is not available in the current package` | El paquete actual no incluye la herramienta. El mensaje indica qué paquetes la incluyen. Cambia `MCP_TOOL_PACKAGE` y reinicia el cliente. |

## Recursos adicionales

- [Documentación de Workflow de ServiceNow](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [Referencia de la API de Workflow de ServiceNow](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
