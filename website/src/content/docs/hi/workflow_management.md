---
title: "वर्कफ़्लो प्रबंधन"
description: "Workflow and Flow Designer tooling exposed by the MCP server."
slug: hi/workflow_management
---

ServiceNow में दो वर्कफ़्लो इंजन हैं, और दोनों के लिए अलग टूल है।

| इंजन | टेबल | टूल | अनुमति |
| --- | --- | --- | --- |
| पुराना (legacy) Workflow | `wf_workflow` | `manage_workflow` | पैकेज के अनुसार पढ़ना और लिखना |
| Flow Designer | `sys_hub_flow` | `manage_flow_designer` | हर पैकेज में केवल पढ़ना |

अगर पता नहीं कि कोई प्रक्रिया कौन सा इंजन इस्तेमाल करती है, तो पहले `manage_flow_designer(action="list")` चलाएँ। वहाँ न मिले, तो `manage_workflow(action="list")` से पुराने रिकॉर्ड देखें।

## `manage_workflow`

पुराने इंजन के लिए यही एक टूल है; काम `action` से चुना जाता है। हर बदलाव के लिए `confirm="approve"` ज़रूरी है। पहले `dry_run=true` देकर बिना कुछ लिखे बदलाव का पूर्वावलोकन देख सकते हैं।

### पढ़ने वाले action

| Action | ज़रूरी | वैकल्पिक | क्या करता है |
| --- | --- | --- | --- |
| `list` | - | `name`, `active`, `table`, `query`, `limit`, `offset`, `count_only` | वर्कफ़्लो की सूची देता है। `limit` न देने पर 10 रिकॉर्ड लौटाता है। `table` में कॉमा से अलग करके कई टेबल दे सकते हैं। |
| `get` | `workflow_id` | `include_versions`, `include_activities` | एक वर्कफ़्लो लौटाता है। माँगने पर उसके वर्शन या एक्टिविटी भी साथ देता है। |
| `list_versions` | `workflow_id` | `published_only` | वर्कफ़्लो के वर्शन की सूची देता है। `published_only=true` देने पर केवल प्रकाशित वर्शन आते हैं। |
| `get_activities` | `workflow_id` / `version_id` | - | एक वर्शन की एक्टिविटी की सूची देता है। `version_id` न होने पर सबसे नया प्रकाशित वर्शन पढ़ता है। |
| `export` | `workflow_id` | `version_id`, `output_dir` | किसी वर्शन की पूरी संरचना डिस्क पर सहेजता है: एक्टिविटी, उनके वेरिएबल और स्क्रिप्ट, ट्रांज़िशन और शुरू होने की शर्त। |
| `verify` | `workflow_id` | `output_dir` | Workflow Editor में लागू किए गए स्क्रिप्ट बदलाव सर्वर तक पहुँचे या नहीं, यह एक्सपोर्ट की गई फ़ाइलों से मिलाकर जाँचता है। |

### लिखने वाले action

| Action | ज़रूरी | वैकल्पिक | क्या करता है |
| --- | --- | --- | --- |
| `create` | `name` | `description`, `table`, `attributes` | वर्कफ़्लो रिकॉर्ड बनाता है। |
| `update` | `workflow_id` | `name`, `description`, `table`, `attributes` | वर्कफ़्लो रिकॉर्ड अपडेट करता है। कम से कम एक वैकल्पिक फ़ील्ड देना ज़रूरी है। |
| `activate` | `workflow_id` | - | सबसे नया वर्शन प्रकाशित करता है। पहले से कोई वर्शन प्रकाशित हो, तो कुछ नहीं बदलता। |
| `deactivate` | `workflow_id` | - | प्रकाशित वर्शन का प्रकाशन हटाता है। |
| `delete` | `workflow_id` | `force` | वर्कफ़्लो हटाता है। अगर कोई context अब भी चल रहा है, तो `force=true` दिए बिना नहीं हटाता। |
| `add_activity` | `workflow_version_id`, `activity_name`, `activity_type` | `activity_description` | किसी वर्शन में एक्टिविटी जोड़ता है। `activity_type` में एक्टिविटी परिभाषा का नाम या sys_id दें। |
| `update_activity` | `activity_id` | `activity_name`, `activity_description` | एक्टिविटी अपडेट करता है। कम से कम एक वैकल्पिक फ़ील्ड देना ज़रूरी है। |
| `delete_activity` | `activity_id` | - | एक्टिविटी हटाता है। |
| `reorder_activities` | - | - | समर्थित नहीं है। `REORDER_NOT_SUPPORTED` लौटाता है और कुछ नहीं बदलता। |

### ध्यान रखने योग्य बातें

- **सक्रियता वर्शन से जुड़ी है।** `wf_workflow` में `active` कॉलम नहीं है, इसलिए `create` और `update` इसे नहीं लिखते और जवाब में यह बता देते हैं। `activate` और `deactivate` का उपयोग करें।
- **क्रम कनेक्शन से तय होता है।** `wf_activity` में क्रम का कोई फ़ील्ड नहीं है; आगे क्या चलेगा, यह `wf_transition` रिकॉर्ड तय करते हैं। क्रम बदलने के लिए Workflow Editor में ट्रांज़िशन दोबारा जोड़ें।
- **स्क्रिप्ट Workflow Editor में बदलें।** यह टूल एक्टिविटी की स्क्रिप्ट नहीं बदलता। `export` चलाएँ, एक्सपोर्ट की गई फ़ाइल बदलें, उसे एडिटर में लागू करें (checkout, paste, publish) और फिर `verify` चलाएँ।
- **कौन से action मिलेंगे, यह पैकेज तय करता है।** `standard` में `list` और `get_activities` हैं; `itsm_developer` में `export` और `verify` भी हैं; `portal_developer` में पढ़ने वाले सभी action हैं; `platform_developer` और `full` में सभी action हैं।

### उदाहरण

सक्रिय वर्कफ़्लो की सूची देखें:

```python
manage_workflow(action="list", active=True, limit=20)
```

एक वर्कफ़्लो को उसके वर्शन के साथ देखें:

```python
manage_workflow(action="get", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", include_versions=True)
```

किसी खास वर्शन की एक्टिविटी देखें:

```python
manage_workflow(action="get_activities", version_id="aaaa1111bbbb2222cccc3333dddd0002")
```

वर्कफ़्लो को डिस्क पर एक्सपोर्ट करें:

```python
manage_workflow(action="export", workflow_id="aaaa1111bbbb2222cccc3333dddd0001")
```

नए वर्कफ़्लो का पूर्वावलोकन देखें, फिर उसे बनाएँ:

```python
manage_workflow(action="create", name="Software License Request", table="sc_request", dry_run=True)
manage_workflow(action="create", name="Software License Request", table="sc_request", confirm="approve")
```

सबसे नया वर्शन प्रकाशित करें:

```python
manage_workflow(action="activate", workflow_id="aaaa1111bbbb2222cccc3333dddd0001", confirm="approve")
```

किसी वर्शन में एक्टिविटी जोड़ें:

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

`manage_flow_designer` फ़्लो को पढ़ता और उनका विश्लेषण करता है। उन्हें बदलता नहीं है।

| Action | ज़रूरी | वैकल्पिक | क्या करता है |
| --- | --- | --- | --- |
| `list` | - | `flow_type`, `name_filter`, `scope`, `flow_status`, `include_inactive`, `query`, `limit`, `offset`, `count_only` | फ़्लो और सबफ़्लो खोजता है। `flow_type` देने पर action, playbook और decision table की सूची भी मिलती है। |
| `get_detail` | `flow_id` / `flow_name` | `include_structure`, `include_triggers`, `include_executions_summary`, `include_subflow_tree`, `trace_pill`, `node_id`, `summary_format`, `repeat_full` | एक फ़्लो पढ़ता है। `include_structure=true` से चरणों का ट्री मिलता है, जिसमें शर्तें पढ़ने लायक टेक्स्ट में होती हैं; `node_id` से एक चरण पूरा पढ़ा जाता है। |
| `get_executions` | - | `context_id`, `flow_id`, `flow_name`, `exec_state`, `source_record`, `source_table`, `errors_only`, `limit`, `offset` | रन का इतिहास दिखाता है। कम से कम एक फ़िल्टर ज़रूरी है; `context_id` देने पर एक रन दिखाता है। `source_record` में sys_id या रिकॉर्ड नंबर दें। नंबर `task` से बाहर की टेबल का हो, तो `source_table` भी दें। |
| `compare` | `flow_id_a` / `name_a`, `flow_id_b` / `name_b` | `include_label_cache` | दो फ़्लो की संरचना, जुड़े सबफ़्लो और ट्रिगर की तुलना करता है। |
| `get_action_source` | `action_ref` | `include_versions`, `limit` | कस्टम action के चरणों की स्क्रिप्ट पढ़ता है। |
| `read_action` | `flow_id` / `action_ref` | - | एक कस्टम action की परिभाषा पढ़ता है। |

`standard`, `itsm_developer` और `scripting` ऐड-ऑन में `list`, `get_detail`, `get_executions` और `get_action_source` हैं। `portal_developer`, `platform_developer` और `full` में `compare` और `read_action` भी हैं। `core` में केवल `list` है।

### फ़्लो बदलना

फ़्लो सहेजते समय पूरा processflow पेलोड वापस भेजा जाता है, और यह टूल उस आंतरिक फ़ॉर्मैट का केवल कुछ हिस्सा सँभालता है। एक मामले में शर्त API से सही पढ़ी गई, लेकिन स्क्रीन पर खाली थी। इसी वजह से लिखने वाले action हटा दिए गए।

बदलाव Workflow Studio में करें। एजेंट यह काम डिबग ब्राउज़र में `act_in_debug_window` से खुद भी कर सकता है; यह टूल `debug_window` ऐड-ऑन में है। तब पेलोड Workflow Studio खुद सहेजता है।

हर बार सहेजने के बाद `get_detail` से फ़्लो दोबारा पढ़ें और `sys_update_xml` में देखें कि वह किस अपडेट सेट में दर्ज हुआ। पूरी प्रक्रिया `flow-designer-build` स्किल में है।

### Flow Designer टेबल मैप

| Workflow Studio टैब | टेबल |
| --- | --- |
| Flows / Subflows | `sys_hub_flow` |
| Actions | `sys_hub_action_type_definition` |
| Playbooks | `sys_pd_process_definition` |
| Decision Tables | `sys_decision` |

## समस्या निवारण

| संदेश | कारण और समाधान |
| --- | --- |
| `No published versions found for workflow ...` | इस वर्कफ़्लो का कोई प्रकाशित वर्शन नहीं है। `list_versions` से मिला `version_id` दें। |
| `No activity definition named '...'` | `activity_type` किसी एक्टिविटी परिभाषा से मेल नहीं खाता। `candidates` में दिए नामों में से चुनें। |
| `REORDER_NOT_SUPPORTED` | `wf_activity` में क्रम का फ़ील्ड नहीं है। Workflow Editor में ट्रांज़िशन दोबारा जोड़ें। |
| `... active workflow context(s) are still running ...` | इस वर्कफ़्लो के कुछ रन अब भी चल रहे हैं। `dry_run=true` से जाँचें; फिर भी हटाना हो तभी `force=true` दें। |
| `Tool '...' is not available in the current package` | मौजूदा पैकेज में यह टूल नहीं है। किन पैकेज में है, यह संदेश में लिखा होता है। `MCP_TOOL_PACKAGE` बदलें और क्लाइंट को रीस्टार्ट करें। |

## अतिरिक्त संसाधन

- [ServiceNow Workflow दस्तावेज़](https://docs.servicenow.com/bundle/tokyo-platform-administration/page/administer/workflow-administration/concept/c_WorkflowAdministration.html)
- [ServiceNow Workflow API संदर्भ](https://developer.servicenow.com/dev.do#!/reference/api/tokyo/rest/c_WorkflowAPI)
