# MFA ServiceNow MCP

🌐 [English](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.md) | 🇰🇷 [한국어](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.ko.md) | 🇯🇵 [日本語](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.ja.md) | 🇮🇳 [हिन्दी](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.hi.md) | 🇨🇳 [简体中文](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.zh.md) | 🇪🇸 [Español](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.es.md) | 🚀 [**GitHub Pages**](https://jshsakura.github.io/mfa-servicenow-mcp/)

MFA-first ServiceNow MCP सर्वर। एक असली ब्राउज़र (Playwright) के ज़रिए प्रमाणीकरण करता है ताकि Okta, Entra ID, SAML, और कोई भी MFA/SSO लॉगिन बिना किसी झंझट के काम करे। headless/Docker वातावरणों के लिए API Key का भी समर्थन करता है।

[![PyPI version](https://img.shields.io/pypi/v/mfa-servicenow-mcp.svg)](https://pypi.org/project/mfa-servicenow-mcp/)
[![Python Version](https://img.shields.io/pypi/pyversions/mfa-servicenow-mcp)](https://pypi.org/project/mfa-servicenow-mcp/)
[![CI](https://github.com/jshsakura/mfa-servicenow-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/jshsakura/mfa-servicenow-mcp/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-mfa--servicenow--mcp-blue?logo=docker)](https://ghcr.io/jshsakura/mfa-servicenow-mcp)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![GitHub Pages](https://img.shields.io/badge/GitHub%20Pages-live-blue?logo=github)](https://jshsakura.github.io/mfa-servicenow-mcp/)

> [!WARNING]
> **व्यक्तिगत उपयोग के लिए बनाया गया, अपने जोखिम पर उपयोग करें।** यह परियोजना मुख्य रूप से लेखक के अपने वर्कफ़्लो के लिए बनाई गई थी। जोखिम को सक्रिय रूप से कम किया गया है (read-only डिफ़ॉल्ट, write गार्ड, dry-run पूर्वावलोकन, और हर write पर `confirm='approve'` गेट), लेकिन यह **लाइव ServiceNow इंस्टेंस** के विरुद्ध काम करता है। यह आपके इंस्टेंस पर जो कुछ करता है उसके लिए आप पूरी तरह से ज़िम्मेदार हैं। **"जैसा है" वैसा ही प्रदान किया गया, किसी भी प्रकार की वारंटी के बिना** (Apache-2.0, देखें [LICENSE](LICENSE))। किसी टूल को मंज़ूरी देने से पहले समीक्षा करें कि वह क्या करेगा।

---

## विषय-सूची

- [Features](https://github.com/jshsakura/mfa-servicenow-mcp#features)
- [Setup](https://github.com/jshsakura/mfa-servicenow-mcp#setup)
- [MCP Client Configuration](https://github.com/jshsakura/mfa-servicenow-mcp#mcp-client-configuration)
- [Authentication](https://github.com/jshsakura/mfa-servicenow-mcp#authentication)
- [Tool Packages](https://github.com/jshsakura/mfa-servicenow-mcp#tool-packages)
- [CLI Reference](https://github.com/jshsakura/mfa-servicenow-mcp#cli-reference)
- [Keeping Up to Date](https://github.com/jshsakura/mfa-servicenow-mcp#keeping-up-to-date)
- [Safety Policy](https://github.com/jshsakura/mfa-servicenow-mcp#safety-policy)
- [Performance Optimizations](https://github.com/jshsakura/mfa-servicenow-mcp#performance-optimizations)
- [Local Source Audit](https://github.com/jshsakura/mfa-servicenow-mcp#local-source-audit)
- [Skills](https://github.com/jshsakura/mfa-servicenow-mcp#skills)
- [Docker](https://github.com/jshsakura/mfa-servicenow-mcp#docker)
- [Developer Setup](https://github.com/jshsakura/mfa-servicenow-mcp#developer-setup)
- [Documentation](https://github.com/jshsakura/mfa-servicenow-mcp#documentation)
- [Related Projects](https://github.com/jshsakura/mfa-servicenow-mcp#related-projects-and-acknowledgements)
- [License](https://github.com/jshsakura/mfa-servicenow-mcp#license)

---

## Setup

दो चरण: **install**, फिर **अपने MCP क्लाइंट कॉन्फ़िग में सर्वर जोड़ें**। कोई installer कमांड नहीं, कोई प्रति-क्लाइंट फ़्लैग नहीं।

### 1. Install

डिफ़ॉल्ट रास्ता **`uvx`** है: कोई अलग install चरण नहीं, यह बस चल पड़ता है। अधिकांश लोगों के लिए कहानी यहीं ख़त्म हो जाती है।

```bash
# macOS/Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version  # fetch + verify the server
uvx --with playwright playwright install chromium                                   # Chromium for MFA/SSO login
```

**Edge या Chrome install है, तो Chromium install करने वाली कमांड छोड़ सकते हैं।** सर्वर उसी ब्राउज़र को अलग प्रोफ़ाइल में खोलता है। बाद में Chromium डाउनलोड करने पर सर्वर Chromium इस्तेमाल करेगा और एक बार फिर लॉगिन करना होगा।

**अपडेट करने के लिए**: uvx अपने द्वारा डाउनलोड किए गए अंतिम version को cache करके उसी का पुनः उपयोग करता रहता है, इसलिए हर नए release को `--refresh` के साथ स्पष्ट रूप से खींचना पड़ता है:

```bash
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
uvx --with playwright playwright install chromium     # नया Playwright आया हो तो नया Chromium build चाहिए
```

#### यदि uvx ब्लॉक हो: `pip`

Windows Smart App Control uvx को चलने ही नहीं देता: uvx हर बार चलते समय एक unsigned अस्थायी executable unpack करता है, और SAC उसे ब्लॉक कर देता है। यदि किसी Windows अपडेट के ठीक बाद uvx ने अचानक काम करना बंद कर दिया, तो कारण लगभग निश्चित रूप से यही है। ऐसे में pip का उपयोग करें:

```powershell
pip install mfa-servicenow-mcp playwright
python -m playwright install chromium
```

**अपडेट करने के लिए:**

```powershell
pip install --upgrade mfa-servicenow-mcp playwright
python -m playwright install chromium
```

[python.org installer](https://www.python.org/downloads/) से लिया गया Python (signed, 3.10+) SAC से जस का तस गुज़र जाता है। इसे `servicenow-mcp` console script के बजाय `python -m servicenow_mcp` से चलाएँ। वह script pip द्वारा जनित एक unsigned `.exe` shim है, और SAC उसे भी ब्लॉक करता है।

> mac/Linux पर pip की एकमात्र चेतावनी यह है कि Homebrew और distro Pythons [PEP 668](https://peps.python.org/pep-0668/) के तहत global installs से इनकार कर देते हैं (`externally-managed-environment`)। python.org installer का उपयोग करें, या बस uvx पर बने रहें।

Chromium को **पहले से** install करना दोनों ही रास्तों में मायने रखता है। इसे पहले टूल कॉल तक टालने का मतलब है ~150 MB का डाउनलोड जो MCP host की handshake समय-सीमा से होड़ लगाता है, और यह `connection closed` के रूप में सामने आता है।

> **निर्देशित सेटअप।** बिना किसी फ़्लैग के `servicenow-mcp setup` (pip: `python -m servicenow_mcp setup`) चलाने पर यह आपको क्रमांकित मेनू के ज़रिए ले जाता है (क्लाइंट और auth प्रकार को नंबर या नाम से चुनें; कोई free-text अनुमान नहीं), अंग्रेज़ी या कोरियाई में (आपकी locale से स्वतः-पहचाना जाता है; `SERVICENOW_MCP_LANG=ko|en` से बाध्य करें)।

### 2. अपना MCP क्लाइंट कॉन्फ़िगर करें

सर्वर को अपने क्लाइंट की कॉन्फ़िग फ़ाइल में जोड़ें। **आपने चाहे जिस भी तरीके से install किया हो, `env` block एक जैसा ही रहता है**: केवल `command`/`args` उस रास्ते के हिसाब से बदलते हैं जो आपने ऊपर चुना:

| Install | `command` | `args` |
|---|---|---|
| uvx (डिफ़ॉल्ट) | `uvx` | `["--with","playwright","--from","mfa-servicenow-mcp","servicenow-mcp"]` |
| pip | `python` | `["-m","servicenow_mcp"]` |

नीचे दिए गए उदाहरण uvx वाले हैं। केवल दो env vars आवश्यक हैं; `MCP_TOOL_PACKAGE` डिफ़ॉल्ट रूप से `standard` होता है, इसलिए जब तक आपको कोई भिन्न पैकेज न चाहिए, इसे छोड़ दें।

#### एकल इंस्टेंस

यदि आप केवल एक ही इंस्टेंस इस्तेमाल करते हैं, तो इतना ही काफ़ी है।

**Claude Code**: `.mcp.json` (project root) / `~/.claude.json` (global):

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser"
      }
    }
  }
}
```

यदि आपने pip से install किया है, तो केवल `command`/`args` इस तरह बदलें। बाकी सब वैसा ही रहता है:

```json
      "command": "python",
      "args": ["-m", "servicenow_mcp"],
```

**Codex**: `.codex/config.toml` (project) / `~/.codex/config.toml` (global):

```toml
[mcp_servers.servicenow]
command = "uvx"
args = ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"]
# pip: command = "python"  /  args = ["-m", "servicenow_mcp"]

[mcp_servers.servicenow.env]
SERVICENOW_INSTANCE_URL = "https://your-instance.service-now.com"
SERVICENOW_AUTH_TYPE = "browser"
```

**OpenCode**: `opencode.json` (project root):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servicenow": {
      "type": "local",
      "command": ["uvx", "--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "enabled": true,
      "environment": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser"
      }
    }
  }
}
```

अन्य क्लाइंट (Cursor, VS Code, Antigravity, Zed, …) और पूर्ण env विकल्प (auth प्रकार, tool पैकेज) [MCP Client Configuration](https://github.com/jshsakura/mfa-servicenow-mcp#mcp-client-configuration) में हैं।

फिर क्लाइंट को पुनः आरंभ करें। पहला ब्राउज़र टूल कॉल Okta/Entra ID/SAML/MFA लॉगिन के लिए एक विंडो खोलता है। सत्र बने रहते हैं, हर बार पुनः-लॉगिन की ज़रूरत नहीं।

#### कई इंस्टेंस (dev / test / prod)

यदि आप dev / test / prod साथ-साथ चलाते हैं, तो **कई सर्वर मत खड़े कीजिए।** सिर्फ़ `env` बदलने से एक ही कनेक्शन इन सबको संभाल लेता है:

```json
      "env": {
        "SERVICENOW_ACTIVE_INSTANCE": "dev",
        "SERVICENOW_INSTANCE_CONFIG": "{ \"dev\": { \"url\": \"https://acme-dev.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"prod\": { \"url\": \"https://acme.service-now.com\", \"auth_type\": \"browser\" } }"
      }
```

बदलता सिर्फ़ इतना है कि `SERVICENOW_INSTANCE_URL` की जगह alias की सूची आ जाती है; `command`/`args` वैसे ही रहते हैं। इससे:

- **प्रोडक्शन डिफ़ॉल्ट रूप से सुरक्षित**: जिस alias को `allow_writes` नहीं दिया, वह read-only है। ऊपर के उदाहरण में `prod` पर लिखा ही नहीं जा सकता।
- **बिना रीस्टार्ट दूसरे इंस्टेंस से पूछताछ**: पढ़ने वाले टूल को `instance` दे दें, जैसे `sn_query(instance="prod", ...)`।
- **इंस्टेंस के बीच तुलना**: `compare_instances` से dev और prod के एक ही कंपोनेंट को आमने-सामने रखें।

पूरे नियम (write routing, गेट, `${ENV}` संदर्भ) [कई इंस्टेंस: दो तरीके](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.hi.md#प्रोफ़ाइल-बनाम-मल्टी-प्रोसेस) में हैं। वहाँ का **B. मल्टी-प्रोसेस** केवल तभी देखें जब क्लाइंट के UI में कनेक्शन दिखने में अलग-अलग होने ज़रूरी हों।

> क्या आप चाहते हैं कि कोई AI इसे करे? Claude Code / Cursor / Codex / आदि में पेस्ट करें:
> `Install and configure mfa-servicenow-mcp following https://raw.githubusercontent.com/jshsakura/mfa-servicenow-mcp/main/docs/llm-setup.md`

### यदि आपका कॉर्पोरेट नेटवर्क install को ब्लॉक करता है

TLS-निरीक्षण करने वाले proxies (Zscaler और उसके जैसे) और ब्लॉक की गई PyPI पहुँच के लिए अलग रास्ता है। देखें [Install (ऑफ़लाइन / कॉर्पोरेट)](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.hi.md#install-ऑफ़लाइन--कॉर्पोरेट)।

---

## Features

- MFA/SSO वातावरणों (Okta, Entra ID, SAML, MFA) के लिए **ब्राउज़र प्रमाणीकरण**
- **4 auth मोड**: Browser, Basic, OAuth, API Key
- **83 पंजीकृत टूल** के साथ **6 सक्रिय पैकेज प्रोफ़ाइल** और साथ ही disabled `none`, न्यूनतम read-only से लेकर व्यापक bundled CRUD तक
- **10 वर्कफ़्लो skills** सुरक्षा गेट, sub-agent डेलिगेशन, और सत्यापित पाइपलाइनों के साथ
- **Streamable HTTP transport**: डिफ़ॉल्ट के रूप में stdio रखें, या HTTP-सक्षम क्लाइंट और ब्रिज के लिए `/mcp` एक्सपोज़ करें
- HTML रिपोर्ट, क्रॉस-रेफ़रेंस ग्राफ़, dead code पहचान, और स्वतः-जनित डोमेन ज्ञान के साथ **लोकल सोर्स ऑडिट**
- **डिस्क पर आधिकारिक संबंध ग्राफ़**: `_graph.json` (widget→Angular Provider, लाइव M2M से) और `_page_graph.json` (page→widget, `sp_instance` से) LLM को इंस्टेंस को फिर से query किए बिना ऑफ़लाइन निर्भरता प्रश्नों के उत्तर देने देते हैं
- **इंक्रीमेंटल sync** (`incremental=True`): केवल उन रिकॉर्ड्स को फिर से डाउनलोड करें जो पिछले sync के बाद बदले हैं (हर रिकॉर्ड server से मिलाकर), `git pull` की तरह; `reconcile_deletions=True` इंस्टेंस पर डिलीट किए गए रिकॉर्ड्स को फ़्लैग करता है
- `download_app_sources` में **क्रॉस-स्कोप dep स्वतः-समाधान**: global-scope Script Includes, Widgets, Angular Providers, और UI Macros को खींचता है जिन्हें ऐप संदर्भित करता है, ताकि लोकल bundle विश्लेषण के लिए स्व-निहित हो
- **अटैचमेंट डाउनलोड** (`download_attachment`): अटैचमेंट को लोकल डिस्क पर सहेजकर `saved_path` लौटाता है; सफल छोटे डाउनलोड के साथ अल्पकालिक MCP `ResourceLink` भी मिलता है, ताकि अलग क्लाइंट शुरुआती LLM context में base64 डाले बिना ज़रूरत पर फ़ाइल को binary resource के रूप में प्राप्त कर सकें
- **बिना boilerplate के Excel** (`manage_workbook`): किसी tracking workbook की sheets सूचीबद्ध करें, rows पढ़ें और regex से खोजें; सिर्फ़ data spec दें और header/border/wrap जैसी styling सर्वर लगाकर sheet बना देता है; या किसी कंपनी फ़ॉर्म की COPY में मान भरें और screenshots embed करें। Sign-off और hand-over दस्तावेज़ों के लिए बना है; मूल फ़ॉर्म एक input है और कभी नहीं बदला जाता
- हर write टूल पर **dry-run पूर्वावलोकन** (`dry_run=True`): किसी भी side effect से पहले field-level diff, निर्भरता गणना, और परिशुद्धता नोट्स लौटाता है। read-only APIs का उपयोग करता है, सभी auth मोड के अंतर्गत काम करता है।
- `confirm='approve'` के साथ सुरक्षित write पुष्टिकरण
- Payload सुरक्षा सीमाएँ, प्रति-field truncation, और कुल प्रतिक्रिया बजट (200K वर्ण)
- backoff के साथ क्षणिक नेटवर्क त्रुटि पुनः प्रयास
- core, standard, service desk, portal डेवलपर्स, और platform डेवलपर्स के लिए tool पैकेज; उन्नत उपयोगकर्ताओं के लिए `full` उपलब्ध (देखें [warning](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_PACKAGES.md))
- डेवलपर उत्पादकता टूल: गतिविधि ट्रैकिंग, अप्रतिबद्ध परिवर्तन, निर्भरता मैपिंग, दैनिक सारांश
- core ServiceNow artifact तालिकाओं की पूर्ण कवरेज (देखें [Supported Tables](https://github.com/jshsakura/mfa-servicenow-mcp#supported-servicenow-tables))
- auto-tagging, PyPI publishing, और Docker multi-platform builds के साथ CI/CD

#### अलग-थलग environment में attachment पाना

`download_attachment` हमेशा पहले फ़ाइल को डिस्क पर सहेजता है। लोकल agent और साझा volume वाले container `saved_path` पढ़ें। 10 MiB तक की फ़ाइलों के साथ MCP `ResourceLink` भी मिलता है; remote client 15 मिनट के भीतर `resources/read` कॉल करके वही फ़ाइल binary रूप में ले सकता है। पहले response में base64 नहीं होता। सीमा `SERVICENOW_ATTACHMENT_RESOURCE_MAX_MB` से बदलें, अधिकतम 25 MiB। Link केवल उसे जारी करने वाले server process में मान्य है और restart पर समाप्त हो जाता है। बड़ी फ़ाइलें भी डाउनलोड होती हैं; response में `saved_path` और link न मिलने का कारण रहता है।

### समर्थित ServiceNow तालिकाएँ

| Artifact Type | Table Name | Source Search | Developer Tracking | Safety (Heavy Table) |
|--------------|------------|:---:|:---:|:---:|
| Script Include | `sys_script_include` | ✅ | ✅ | 🛡️ |
| Business Rule | `sys_script` | ✅ | ✅ | 🛡️ |
| Client Script | `sys_script_client` | ✅ | ✅ | 🛡️ |
| Catalog Client Script | `catalog_script_client` | ✅ | ⬜ | ⬜ |
| UI Action | `sys_ui_action` | ✅ | ✅ | 🛡️ |
| UI Script | `sys_ui_script` | ✅ | ✅ | 🛡️ |
| UI Page | `sys_ui_page` | ✅ | ✅ | 🛡️ |
| UI Macro | `sys_ui_macro` | ✅ | ⬜ | 🛡️ |
| Scripted REST API | `sys_ws_operation` | ✅ | ✅ | 🛡️ |
| Fix Script | `sys_script_fix` | ✅ | ✅ | 🛡️ |
| Scheduled Job | `sysauto_script` | ✅ | ⬜ | ⬜ |
| Script Action | `sysevent_script_action` | ✅ | ⬜ | ⬜ |
| Email Notification | `sysevent_email_action` | ✅ | ⬜ | ⬜ |
| ACL | `sys_security_acl` | ✅ | ⬜ | ⬜ |
| Transform Script | `sys_transform_script` | ✅ | ⬜ | ⬜ |
| Processor | `sys_processor` | ✅ | ⬜ | ⬜ |
| Service Portal Widget | `sp_widget` | ✅ | ✅ | 🛡️ |
| Angular Provider | `sp_angular_provider` | ✅ | ✅ | ⬜ |
| Portal Header/Footer | `sp_header_footer` | ✅ | ⬜ | ⬜ |
| Portal CSS | `sp_css` | ✅ | ⬜ | ⬜ |
| Angular Template | `sp_ng_template` | ✅ | ⬜ | ⬜ |
| Metadata / XML Definitions | `sys_metadata` | ✅ | ⬜ | 🛡️ |
| Update XML | `sys_update_xml` | ✅ | ⬜ | ⬜ |

---

## Install (ऑफ़लाइन / कॉर्पोरेट)

अधिकांश उपयोगकर्ताओं के लिए ऊपर दिया गया [Setup](https://github.com/jshsakura/mfa-servicenow-mcp#setup) (uvx) ही पर्याप्त है। कॉर्पोरेट नेटवर्क के दो मामले ध्यान देने योग्य हैं।

सबसे आम स्थिति है **PyPI पहुँच योग्य है, लेकिन HTTPS TLS-निरीक्षित है** (Zscaler / Netskope / कॉर्पोरेट MITM)। ठीक नीचे वाला सेक्शन इसी को कवर करता है।

यदि PyPI स्वयं पूरी तरह ब्लॉक है, तो uvx और pip दोनों में से कोई भी पैकेज तक नहीं पहुँच सकता। अपनी IT टीम से `pypi.org` और `files.pythonhosted.org` को allowlist कराने के लिए कहें, या पैकेज को किसी आंतरिक index पर मिरर करवाएँ जिसकी ओर आप `pip install --index-url` से इंगित कर सकें।

### TLS-निरीक्षण करने वाले proxy के पीछे install (Zscaler आदि)

इसका उपयोग तब करें जब PyPI पहुँच योग्य **है** लेकिन एक TLS-निरीक्षण करने वाला proxy HTTPS को फिर से साइन करता है, जिससे installs और रनटाइम कॉल `SSL: CERTIFICATE_VERIFY_FAILED` के साथ विफल हो जाते हैं। proxy के root CA को **OS trust store** में पंजीकृत करना **पर्याप्त नहीं है**: Python (`pip`, `requests`, `httpx`), `curl_cffi`, और Playwright प्रत्येक अपना स्वयं का CA bundle (certifi / libcurl / node) रखते हैं और जब तक आप उन्हें env के ज़रिए cert की ओर इंगित न करें, OS store को अनदेखा करते हैं।

**1. proxy root CA प्राप्त करें** एक PEM फ़ाइल के रूप में (IT से पूछें, या इसे OS keychain से export करें)। मान लें यह `/etc/ssl/zscaler-root.pem` पर पहुँचती है (Windows: `C:\certs\zscaler-root.pem`)।

**2. Install**: installer को cert की ओर इंगित करें:

```bash
pip install --cert /etc/ssl/zscaler-root.pem mfa-servicenow-mcp
python -m playwright install chromium     # NODE_EXTRA_CA_CERTS (step 3) covers its download
```

uvx पसंद है? `uv` सीधे OS trust store का उपयोग कर सकता है (जहाँ proxy CA पहले से पंजीकृत है):

```bash
UV_NATIVE_TLS=1 uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
```

**3. रनटाइम: अपने MCP क्लाइंट `env` में CA path सेट करें।** जो स्पष्ट नहीं है: लाइव ServiceNow कॉल **curl_cffi (libcurl)** के माध्यम से जाती हैं, जो `CURL_CA_BUNDLE` पढ़ता है, *न कि* `REQUESTS_CA_BUNDLE`। इन सभी को सेट करें ताकि हर परत proxy पर भरोसा करे:

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "python",
      "args": ["-m", "servicenow_mcp"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser",
        "CURL_CA_BUNDLE": "/etc/ssl/zscaler-root.pem",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/zscaler-root.pem",
        "SSL_CERT_FILE": "/etc/ssl/zscaler-root.pem",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/zscaler-root.pem"
      }
    }
  }
}
```

| Env var | यह जिस परत को ठीक करता है |
|---------|----------------|
| `CURL_CA_BUNDLE` | **curl_cffi / libcurl: असली ServiceNow API + browser-login probe कॉल** |
| `REQUESTS_CA_BUNDLE` | `requests` (OAuth / API-key token कॉल, fallback HTTP path) |
| `SSL_CERT_FILE` | Python stdlib `ssl` / `httpx` / `uv` |
| `NODE_EXTRA_CA_CERTS` | Playwright का Chromium डाउनलोड |
| `PIP_CERT` (केवल install) | PyPI से fetch करता `pip` (`--cert` के समान) |

पूरी तरह-निरीक्षित नेटवर्क में proxy हर host को फिर से साइन करता है, इसलिए एकल proxy-root PEM सभी HTTPS को कवर करता है। यदि कुछ hosts proxy को **bypass** करते हैं, तो proxy root को certifi के bundle के साथ जोड़ें (`python -m certifi` इसका path प्रिंट करता है) एक PEM में और env vars को उसकी ओर इंगित करें।

> अंतिम उपाय यदि आप वास्तव में PEM प्राप्त नहीं कर सकते: `pip install --trusted-host pypi.org --trusted-host files.pythonhosted.org mfa-servicenow-mcp` केवल **install के लिए** सत्यापन को छोड़ देता है; यह रनटाइम ServiceNow कॉल के लिए कुछ नहीं करता, जिन्हें अभी भी `CURL_CA_BUNDLE` की ज़रूरत होती है। cert path को प्राथमिकता दें; `--trusted-host` एक सुरक्षा नियंत्रण को अक्षम करता है।

## MCP Client Configuration

> अनुशंसित: ऊपर दिए गए [Setup](https://github.com/jshsakura/mfa-servicenow-mcp#setup) का उपयोग करें। नीचे दिए गए copy-paste कॉन्फ़िग का उपयोग तब करें जब आपको किसी क्लाइंट कॉन्फ़िग फ़ाइल का निरीक्षण, मरम्मत, या हाथ से-प्रबंधन करना हो।

प्रत्येक प्रोजेक्ट एक अलग ServiceNow इंस्टेंस से कनेक्ट हो सकता है। कॉन्फ़िग को अपनी **प्रोजेक्ट डायरेक्टरी** में सेट करें ताकि हर प्रोजेक्ट का अपना इंस्टेंस URL और क्रेडेंशियल हो।

| Client | Project Config | Global Config | Format |
|--------|---------------|--------------|--------|
| Claude Code | `.mcp.json` | `~/.claude.json` | JSON |
| Cursor | `.cursor/mcp.json` | *केवल प्रोजेक्ट* | JSON |
| VS Code (Copilot) | `.vscode/mcp.json` | *केवल प्रोजेक्ट* | JSON |
| Zed | *केवल Global* | `~/.config/zed/settings.json` | JSON |
| OpenAI Codex | `.codex/config.toml` | `~/.codex/config.toml` | TOML |
| OpenCode | `opencode.json` | *केवल प्रोजेक्ट* | JSON |
| Windsurf | *केवल Global* | `~/.codeium/windsurf/mcp_config.json` | JSON |
| Claude Desktop | *केवल Global* | `claude_desktop_config.json` | JSON |
| AntiGravity | *केवल Global* | `~/.gemini/antigravity/mcp_config.json` | JSON |
| Docker | *केवल Env vars* | *केवल Env vars* | Env vars |

प्रत्येक क्लाइंट के लिए copy-paste कॉन्फ़िग: **[Client Setup Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.md)**

> `SERVICENOW_USERNAME` / `SERVICENOW_PASSWORD` वैकल्पिक हैं; ये MFA लॉगिन फ़ॉर्म को prefill करते हैं। Windows पर, इन्हें सिस्टम environment variables के रूप में सेट करें।

#### प्रोफ़ाइल बनाम मल्टी-प्रोसेस

ऊपर दिए गए उदाहरण single-instance हैं, यही डिफ़ॉल्ट रहता है। एक से ज़्यादा इंस्टेंस होने पर दो रास्ते हैं, और **कुछ भी कॉन्फ़िगर करने से पहले इनमें से एक चुन लेना बेहतर है:**

| | **A. प्रोफ़ाइल** (अनुशंसित) | **B. मल्टी-प्रोसेस** |
|---|---|---|
| सर्वर प्रक्रियाएँ | 1 | प्रति इंस्टेंस एक |
| क्लाइंट को दिखने वाले कनेक्शन | 1 | 3 |
| इंस्टेंस चुनना | प्रति कॉल `instance="test"` | प्रक्रिया पर fixed |
| इंस्टेंस-के-पार तुलना | **काम करती है** (`compare_instances`) | असंभव: प्रक्रियाएँ एक-दूसरे को जानती ही नहीं |
| ब्राउज़र लॉगिन | हर इंस्टेंस पर एक बार | हर इंस्टेंस पर एक बार |
| Write नियंत्रण | प्रति alias `allow_writes` | प्रति-प्रक्रिया कॉन्फ़िग |

**अधिकांश लोगों को A चाहिए।** Write सुरक्षा वहाँ पहले से हल है: किसी prod alias पर `allow_writes` न लगाएँ और वह read-only हो जाता है, और किसी non-active इंस्टेंस पर write को `confirm_instance` गेट पार करना ही पड़ता है। इसके ऊपर से, इंस्टेंस-के-पार तुलना केवल A में मिलती है।

**B तभी चुनें जब कनेक्शन क्लाइंट UI में दिखने में अलग-अलग होने चाहिए।** टूल के नाम `mcp_snow-prd_*` की तरह आते हैं, इसलिए इंसान एक नज़र में फ़र्क़ कर लेता है। बदले में तुलना नहीं मिलती और कॉन्फ़िग की तीन प्रतियाँ सँभालनी पड़ती हैं। विवरण: [कई कनेक्शन में फ़र्क़ करना](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.hi.md#कई-कनेक्शन-में-फ़र्क़-करना---server-name)।

##### A. प्रोफ़ाइल

एक क्लाइंट से कई इंस्टेंस के बीच स्विच करने के लिए, उन्हें `SERVICENOW_INSTANCE_CONFIG` (alias → settings) में सूचीबद्ध करें और सक्रिय वाले को `SERVICENOW_ACTIVE_INSTANCE` से चुनें। प्रत्येक alias अपने **स्वयं के क्रेडेंशियल** (`username` / `password` / `auth_type` / `api_key`) रख सकता है; `${ENV}` संदर्भ secrets को JSON से बाहर रखते हैं। single-instance `SERVICENOW_INSTANCE_URL` रूप अभी भी fallback के रूप में काम करता है।

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "env": {
        "MCP_TOOL_PACKAGE": "standard",
        "SERVICENOW_ACTIVE_INSTANCE": "dev",
        "SERVICENOW_INSTANCE_CONFIG": "{ \"dev\": { \"url\": \"https://acme-dev.service-now.com\", \"auth_type\": \"browser\", \"username\": \"dev_user\", \"password\": \"${SERVICENOW_DEV_PASSWORD}\", \"allow_writes\": true }, \"test\": { \"url\": \"https://acme-test.service-now.com\", \"auth_type\": \"browser\", \"username\": \"test_user\", \"password\": \"${SERVICENOW_TEST_PASSWORD}\" } }"
      }
    }
  }
}
```

`SERVICENOW_ACTIVE_INSTANCE` वह इंस्टेंस है जहाँ writes डिफ़ॉल्ट रूप से जाते हैं; read टूल `instance="test"` के साथ अन्य में झाँक सकते हैं, और `instance="test" confirm_instance="test" confirm="approve"` के साथ एक single write को किसी non-active इंस्टेंस पर route किया जा सकता है (गार्डेड, और land होने के बाद सत्यापित)। पूर्ण नियम (write routing, gating, तुलना, `${ENV}`): [Multi-Instance Mode](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.md#multi-instance-mode-comparison--guarded-single-call-writes)।

##### B. मल्टी-प्रोसेस

यह तभी सार्थक है जब आप कनेक्शन को क्लाइंट UI में अलग-अलग देखना चाहते हैं। हर entry **एक इंस्टेंस पर fixed** होती है और `--server-name` से उसे अपना नाम मिलता है:

```json
{
  "mcpServers": {
    "snow-dev": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp", "--server-name", "snow-dev"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://acme-dev.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser"
      }
    },
    "snow-prd": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp", "--server-name", "snow-prd"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://acme.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser",
        "MCP_TOOL_PACKAGE": "standard"
      }
    }
  }
}
```

इसके बाद टूल के नाम `mcp_snow-dev_*` / `mcp_snow-prd_*` पर fixed हो जाते हैं। `--server-name` हटा दें तो दोनों स्वयं को `ServiceNow` बताते हैं, इसलिए क्लाइंट उन्हें load क्रम से नंबर दे देता है (`mcp_servicenow`, `mcp_servicenow2`), और वह क्रमांकन पुनः आरंभ के बीच बदल सकता है, यानी आप कभी भरोसा नहीं कर सकते कि कौन-सा production है।

production कनेक्शन को read-only रखने के लिए उसे एक read-only `MCP_TOOL_PACKAGE` दें। A के विपरीत यहाँ कोई `allow_writes` alias गेट नहीं है: **writes को रोकने वाली एकमात्र चीज़ tool पैकेज ही है।**

> लॉगिन प्रॉम्प्ट प्रति प्रक्रिया आते हैं, और `compare_instances` जैसे cross-instance टूल उपलब्ध नहीं होते, क्योंकि हर प्रक्रिया केवल अपना ही इंस्टेंस जानती है। यदि यह खटकता है, तो A चुनें।

---

## Authentication

अपने ServiceNow वातावरण के आधार पर auth मोड चुनें।

### Browser Auth (MFA/SSO): Default

[Setup](https://github.com/jshsakura/mfa-servicenow-mcp#setup) कमांड डिफ़ॉल्ट रूप से browser auth का उपयोग करता है। वैकल्पिक फ़्लैग:

| Flag | Env Variable | Default | Description |
|------|-------------|---------|-------------|
| `--browser-username` | `SERVICENOW_USERNAME` | - | लॉगिन फ़ॉर्म username को prefill करें |
| `--browser-password` | `SERVICENOW_PASSWORD` | - | लॉगिन फ़ॉर्म password को prefill करें |
| `--browser-headless` | `SERVICENOW_BROWSER_HEADLESS` | `false` | ब्राउज़र को GUI के बिना चलाएँ |
| `--browser-timeout` | `SERVICENOW_BROWSER_TIMEOUT` | `90` | सेकंड में लॉगिन timeout |
| `--browser-session-ttl` | `SERVICENOW_BROWSER_SESSION_TTL` | `30` | मिनटों में सत्र TTL |
| `--browser-user-data-dir` | `SERVICENOW_BROWSER_USER_DATA_DIR` | - | sessions और browser प्रोफ़ाइल रखने का मूल फ़ोल्डर। शायद ही कभी आवश्यक; सेट करने से पहले नीचे का नोट देखें। |
| `--browser-probe-path` | `SERVICENOW_BROWSER_PROBE_PATH` | `/api/now/table/sys_user_preference?sysparm_limit=1&sysparm_fields=sys_id` | सत्र सत्यापन endpoint (non-admin सत्रों पर 401 से बचता है) |
| `--browser-login-url` | `SERVICENOW_BROWSER_LOGIN_URL` | - | कस्टम लॉगिन पेज URL |
| - | `SERVICENOW_BROWSER_CHANNEL` | - | लॉगिन और डिबग विंडो के लिए ब्राउज़र: `msedge`, `chrome` या `chromium` (साथ आने वाला)। सेट न होने पर, पहले से डाउनलोड किया हुआ Chromium इस्तेमाल होता है; वह न हो, तो install किया हुआ Edge या Chrome, जिसमें आपका डिफ़ॉल्ट ब्राउज़र पहले चुना जाता है; दोनों न हों, तो Chromium डाउनलोड होता है। हर ब्राउज़र की अपनी प्रोफ़ाइल होती है, इसलिए बदलने के बाद पहली बार फिर से लॉगिन करना होगा। |

#### hosts और instances के बीच लॉगिन साझाकरण: यह वास्तव में कैसे काम करता है

सर्वर `~/.mfa_servicenow_mcp/` के अंतर्गत दो चीज़ें cache करता है: Playwright प्रोफ़ाइल (Chromium SSO cookies) और एक session JSON (अगले स्टार्ट पर पुनः उपयोग किए गए parsed cookies)। दोनों **प्रति instance + username स्कोप किए गए हैं**: फ़ाइलों के नाम `profile_<host>_<user>` और `session_<host>_<user>.json` हैं।

वह स्कोपिंग आपके लिए स्वतः दो चीज़ें करती है, **बिना किसी कॉन्फ़िगरेशन** के:

- **कई hosts एक लॉगिन साझा करते हैं।** एक ही मशीन पर Claude Code और Codex दोनों `~/.mfa_servicenow_mcp/` को resolve करते हैं, इसलिए जो भी पहले लॉगिन करता है वह session लिखता है और दूसरा उसका पुनः उपयोग करता है, कोई दूसरा MFA प्रॉम्प्ट नहीं।
- **विभिन्न instances / विभिन्न क्रेडेंशियल अलग रहते हैं।** प्रत्येक instance+user को अपनी प्रोफ़ाइल और session फ़ाइल मिलती है, इसलिए dev और test (या दो खाते) कभी टकराते नहीं। कई instances के लिए, उन्हें `SERVICENOW_INSTANCE_CONFIG` (JSON) में कॉन्फ़िगर करें; प्रत्येक alias को अपना स्कोप किया गया cache मिलता है; आप इसे प्रोफ़ाइल path से प्रबंधित **नहीं** करते।

**लॉगिन साझा करने के लिए `SERVICENOW_BROWSER_USER_DATA_DIR` की आवश्यकता नहीं है।** यह उस मूल फ़ोल्डर को बदलता है जहाँ ये फ़ाइलें रहती हैं। इसे केवल ऐसे **sandboxed** client (जैसे macOS पर Claude Desktop) के लिए सेट करें जिसका `HOME` टर्मिनल से अलग हो, और असली home दें:

```bash
# Only when a sandbox remapped HOME
export SERVICENOW_BROWSER_USER_DATA_DIR="/Users/you/.mfa_servicenow_mcp"
```

उस फ़ोल्डर में भी फ़ाइलें instance और user के अनुसार अलग रहती हैं।

### SSO पेज से लॉगिन: `auth_type: "sso"`

जब instance के उपयोगकर्ता सामान्य लॉगिन फ़ॉर्म के बजाय "Login with SSO" पेज (`login_locate_sso.do`) से लॉगिन करते हैं, तब `sso` का उपयोग करें। अगर लॉगिन पेज अपने आप Okta, Entra ID या किसी अन्य identity provider पर भेज देता है, तो `browser` ही रखें।

```json
"SERVICENOW_INSTANCE_URL": "https://acme-qa.service-now.com",
"SERVICENOW_AUTH_TYPE": "sso",
"SERVICENOW_USERNAME": "alice"
```

Multi-instance कॉन्फ़िगरेशन में इसे alias पर लिखें: `"qa": { "url": "https://acme-qa.service-now.com", "auth_type": "sso", "username": "alice" }`

1. लॉगिन विंडो उस instance का `login_locate_sso.do` खोलती है।
2. सर्वर user ID भरकर Submit दबाता है। डिबग ब्राउज़र भी यही करता है।
3. इसके बाद identity provider का लॉगिन (पासवर्ड, MFA) आप स्वयं पूरा करते हैं।

| | `browser` | `sso` |
|---|---|---|
| खुलने वाला पेज | instance का लॉगिन पेज | `login_locate_sso.do` |
| अपने आप भरा जाता है | username और password (जब दोनों सेट हों) | केवल username |
| `password` | फ़ॉर्म में पहले से भरा जाता है | अनदेखा किया जाता है, कहीं नहीं भरा जाता |

`sso` भी browser auth ही है, केवल शुरुआती पेज अलग है: session, उसका पुनः उपयोग और उपलब्ध टूल `browser` जैसे ही हैं। पेज बदलने के लिए `SERVICENOW_BROWSER_LOGIN_URL` (alias में `login_url`) सेट करें। `servicenow-mcp setup` में `sso` का विकल्प नहीं है: वहाँ `browser` चुनें, फिर बने हुए कॉन्फ़िगरेशन में `SERVICENOW_AUTH_TYPE` बदलें।

### Basic Auth

इसका उपयोग PDIs या MFA के बिना instances के लिए करें।

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "basic" \
  --username "your_id" \
  --password "your_password"
```

### OAuth

वर्तमान CLI समर्थन OAuth password grant inputs की अपेक्षा करता है।

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "oauth" \
  --client-id "your_client_id" \
  --client-secret "your_client_secret" \
  --username "your_id" \
  --password "your_password"
```

यदि `--token-url` छोड़ दिया जाता है, तो सर्वर डिफ़ॉल्ट रूप से `https://<instance>/oauth_token.do` पर जाता है।

### API Key

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "api_key" \
  --api-key "your_api_key"
```

डिफ़ॉल्ट header: `X-ServiceNow-API-Key` (`--api-key-header` के साथ अनुकूलन योग्य)।

---

## Tool Packages

`MCP_TOOL_PACKAGE` नियंत्रित करता है कि सर्वर कौन से टूल एक्सपोज़ करता है। **डिफ़ॉल्ट: `standard`**। अधिकांश उपयोगकर्ताओं के लिए कोई कॉन्फ़िग आवश्यक नहीं।

> [!WARNING]
> **`standard` से ऊपर कोई भी पैकेज write पहुँच देता है और एक उन्नत विकल्प है।** `service_desk`, `portal_developer`, `platform_developer`, और `full` सभी एक AI agent को रिकॉर्ड्स बनाने, अपडेट करने, और डिलीट करने देते हैं, और `full` ऐसा हर डोमेन में एक साथ करता है। अधिकांश उपयोगकर्ताओं को read-only डिफ़ॉल्ट `standard` पर बने रहना चाहिए और केवल उतने ही संकीर्ण write पैकेज तक opt up करना चाहिए जितना उनका कार्य वास्तव में आवश्यक करता है।

Read-only (सुरक्षित डिफ़ॉल्ट):

| Package | Tools | अधिकतम टोकन | अधिकतम (3 instances) | Description |
| :--- | :---: | :---: | :---: | :--- |
| `none` | 0 | 0 | 0 | जानबूझकर टूल बंद करने के लिए Disabled प्रोफ़ाइल |
| `core` | 12 | ~2.2K | ~2.7K | health, schema, discovery, और प्रमुख artifact lookups के लिए न्यूनतम read-only आवश्यक चीज़ें |
| `standard` | 31 | ~7.4K | ~8.3K | **(Default)** incidents, changes, portal, logs, और source विश्लेषण के पार read-only |

⚠️ Write-capable (उन्नत, create/update/delete देता है):

| Package | Tools | अधिकतम टोकन | अधिकतम (3 instances) | Description |
| :--- | :---: | :---: | :---: | :--- |
| `service_desk` | 34 | ~8.3K | ~9.3K | ⚠️ standard + incident और change ऑपरेशनल writes |
| `portal_developer` | 54 | ~16.8K | ~18.6K | ⚠️ standard + portal, changeset, script include, और local-sync डिलीवरी writes |
| `platform_developer` | 49 | ~13.7K | ~15.3K | ⚠️ standard + workflow, Flow Designer, UI policy, incident/change, और script writes |
| `full` | 79 | ~21.8K | ~24.2K | ⚠️ **सबसे उन्नत**: सभी डोमेन में सभी write टूल एक साथ |
| `itsm_developer` | 38 | ~11.3K | ~12.7K | ⚠️ स्वतंत्र ITSM: record का निदान, table automation का नक्शा, catalog/policy/notification config, approval और test order, assignment/approval rule और choice list, portal theme, update set या XML से ship. |
| `asset_manager` | 9 | ~1.2K | ~1.6K | ⚠️ सामग्री, asset और ITOM कार्य के लिए न्यूनतम सतह: query, और इंस्टेंस पर पहले जाँचे गए asset write (`manage_asset`)। Add-on comma से जोड़ें: `scripting`, `office_files`, `debug_window`, `source_sync` (`MCP_TOOL_PACKAGE=asset_manager,office_files`) |

> **अधिकतम टोकन** हर request पर उस package की tool schemas model के context में जोड़ने वाले अनुमानित tokens हैं (tiktoken `cl100k_base` आधार; वास्तविक Claude token संख्या थोड़ी भिन्न हो सकती है)। संकरे package पर बने रहने से context और लागत दोनों बचती हैं। **यह अधिकतम है**, सामान्य लागत नहीं: पूरा खर्च केवल वे clients उठाते हैं जो सारी tool schemas शुरुआत में load करते हैं। Deferred tool loading वाले clients (जैसे Claude Code का tool search) किसी tool का schema तभी load करते हैं जब वह उपयोग हो, इसलिए उनकी वास्तविक per-request लागत काफी कम होती है। Tools की संख्या package के सदस्य गिनती है; हर package में `list_tool_packages` भी होता है, और multi-instance setup में `list_instances`, `compare_instances` और हर tool पर एक `instance` parameter जुड़ता है; दूसरा token column इसे तीन instances के साथ मापता है। आंकड़े tiktoken से मापे गए हैं, अनुमानित नहीं (`uv run --no-sync --with tiktoken python scripts/measure_tool_tokens.py <package>` हर tool का हिस्सा दिखाता है)।

प्रत्येक सर्वर प्रक्रिया सामान्य टूल के लिए एक सक्रिय ServiceNow instance से बंधती है। किसी *भिन्न* कॉन्फ़िगर किए गए instance पर write प्रति-कॉल संभव है, लेकिन केवल एक स्पष्ट, गार्डेड स्वीकृति (नीचे) के माध्यम से, कभी कोई चुपचाप स्विच नहीं।

### Multi-Instance Mode (comparison + guarded single-call writes)

जब आपको dev/test/prod की तुलना करनी हो या किसी चुने हुए instance पर deploy करना हो, तो `SERVICENOW_INSTANCE_CONFIG` के साथ named instances में opt in करें। `SERVICENOW_ACTIVE_INSTANCE` अभी भी आवश्यक है।

दो चीज़ें global हैं, एक प्रति-instance है:

- **Tool surface global है**: `MCP_TOOL_PACKAGE` के साथ एक बार सेट करें। प्रति सर्वर प्रक्रिया केवल एक instance ही कभी सक्रिय होता है, इसलिए कोई प्रति-instance tool पैकेज नहीं है।
- **Write अनुमति प्रति-instance है**: प्रत्येक alias `allow_writes` रखता है। इसे call time पर सक्रिय instance के विरुद्ध लागू किया जाता है: एक write टूल load किया जा सकता है लेकिन फिर भी अस्वीकार किया जा सकता है यदि सक्रिय instance में `allow_writes: false` हो। Writes opt-in हैं: `allow_writes` छोड़ें और instance read-only हो जाता है।
- **क्रेडेंशियल प्रति-instance हैं और global fallback के साथ**: override करने के लिए किसी alias पर `username` / `password` / `api_key` (और `auth_type`) रखें; उन्हें छोड़ें और alias global `SERVICENOW_USERNAME` / `SERVICENOW_PASSWORD` / आदि को inherit करता है। इसलिए यदि हर instance एक लॉगिन साझा करता है, तो इसे एक बार globally सेट करें और alias entries को credential-free छोड़ दें।
- **SSO पेज से लॉगिन वाले instance** के लिए केवल `auth_type: "sso"` और `username` लिखें। विवरण "SSO पेज से लॉगिन" अनुभाग में है।

अन्य नियम:

- **Read टूल एक `instance` argument स्वीकार करते हैं** ताकि किसी non-active instance के विरुद्ध एकल read चलाया जा सके, जैसे `sn_query(instance="test", table="incident", ...)` या `sn_health(instance="test")` जबकि `dev` सक्रिय रहता है। आपके पैकेज में हर read टूल इसे अपने schema में एक्सपोज़ करता है (कॉन्फ़िगर किए गए aliases का enum)। यही तरीका है जिससे आप पुनः आरंभ किए बिना किसी अन्य instance के डेटा में झाँकते हैं।
- **किसी non-active instance पर एक single write भी route की जा सकती है**, लेकिन कभी चुपचाप नहीं। `instance="test" confirm_instance="test" confirm="approve"` पास करें (टार्गेट को दो बार नामित करें: इरादे और स्वीकृति दोनों के रूप में) और टार्गेट के पास `allow_writes=true` होना चाहिए। केवल वही एक write वहाँ जाती है; सक्रिय instance तुरंत बाद बहाल हो जाता है। टार्गेट/confirm बेमेल या read-only टार्गेट को एक स्पष्ट संदेश के साथ अस्वीकार कर दिया जाता है, इसलिए dev/test/prod का घालमेल गलत instance पर नहीं लग सकता। फिर write को टार्गेट पर फिर से पढ़ा जाता है और `landed` (या `WRITE_NOT_LANDED`) के रूप में रिपोर्ट किया जाता है, साथ `target_instance` echo होता है। "success" का अर्थ है कि सामग्री इच्छित instance पर मौजूद होने की पुष्टि हुई, न कि केवल 200 मिला।
- `list_instances` कॉन्फ़िगर किए गए aliases के साथ-साथ सक्रिय वाले और प्रत्येक का write flag रिपोर्ट करता है। `compare_instances` aliases के पार read-only तालिका तुलना करता है।
- *डिफ़ॉल्ट* सक्रिय instance को स्विच करने के लिए MCP क्लाइंट को पुनः आरंभ करने की आवश्यकता होती है, क्योंकि इसे सर्वर स्टार्टअप पर एक बार पढ़ा जाता है, लाइव refresh नहीं किया जाता। (ऊपर दी गई प्रति-कॉल `instance=` routing को पुनः आरंभ की आवश्यकता नहीं।)

उदाहरण (साझा global लॉगिन, प्रति-instance write gating):

```bash
export MCP_TOOL_PACKAGE=standard
export SERVICENOW_USERNAME=svc_account
export SERVICENOW_PASSWORD='...'
export SERVICENOW_ACTIVE_INSTANCE=dev
export SERVICENOW_INSTANCE_CONFIG='{
  "dev":  { "url": "https://acme-dev.service-now.com",  "allow_writes": true },
  "test": { "url": "https://acme-test.service-now.com", "allow_writes": true },
  "prod": { "url": "https://acme-prod.service-now.com", "allow_writes": false }
}'
```

किसी instance को इसके बजाय इसका अपना लॉगिन देने के लिए, उस alias में fields जोड़ें (एक `${ENV}` संदर्भ resolve हो जाता है, इसलिए आप secrets को JSON से बाहर रख सकते हैं):

```json
"prod": { "url": "https://acme.service-now.com", "username": "prod_user", "password": "${SERVICENOW_PROD_PASSWORD}" }
```

Read-only instance (`allow_writes: false`) पर भी डिबग विंडो में वैसे ही click और type किया जा सकता है जैसे कोई व्यक्ति स्क्रीन पर करता है, लेकिन इसके लिए उपयोगकर्ता की तीन बार मंज़ूरी चाहिए: `act_in_debug_window` या `inspect_debug_window` को `confirm_instance=<alias>` के साथ तीन अलग-अलग बार कॉल करें; तीसरी बार से पहले हर कॉल अगले प्रश्न के साथ अस्वीकार होती है। अनुमति उस MCP session के अंत तक रहती है (`/mcp` से दोबारा जुड़ने या terminal बंद होने तक) और हर कॉल में `browser_writes_on` दिखता है। API से write अस्वीकार ही रहते हैं।

dev/test drift जाँच के लिए `compare_instances` का उपयोग करें। **बहुत सारे** रिकॉर्ड्स को promote करने के लिए (विशेषकर Service Portal / scoped तालिकाएँ), प्रति-रिकॉर्ड cross-instance writes के बजाय एक Update Set को प्राथमिकता दें (source पर commit, target UI में retrieve + commit); यह उन per-table/SP ACLs को bypass करता है जिनसे single Table-API writes टकराती हैं।

यदि आपके वर्तमान पैकेज में कोई टूल उपलब्ध नहीं है, तो सर्वर आपको बताता है कि कौन सा पैकेज इसे शामिल करता है।

पूर्ण संदर्भ के लिए (सभी पैकेज, inheritance विवरण, कॉन्फ़िग syntax): [Tool Packages Advanced Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_PACKAGES.md)।

---

## CLI Reference

### Server Options

| Flag | Env Variable | Default | Description |
|------|-------------|---------|-------------|
| `--instance-url` | `SERVICENOW_INSTANCE_URL` | *आवश्यक* | ServiceNow instance URL |
| `--auth-type` | `SERVICENOW_AUTH_TYPE` | `browser` | Auth मोड: `basic`, `oauth`, `api_key`, `browser`, `sso` |
| `--tool-package` | `MCP_TOOL_PACKAGE` | `standard` | Load करने के लिए tool पैकेज |
| `--server-name` | `SERVICENOW_MCP_SERVER_NAME` | `ServiceNow` | क्लाइंट को बताया जाने वाला MCP सर्वर नाम |
| `--transport` | `SERVICENOW_MCP_TRANSPORT` | `stdio` | MCP transport: `stdio` या `http` |
| `--http-host` | `SERVICENOW_MCP_HTTP_HOST` | `127.0.0.1` | `--transport http` के लिए Host |
| `--http-port` | `SERVICENOW_MCP_HTTP_PORT` | `8000` | `--transport http` के लिए Port |
| `--http-path` | `SERVICENOW_MCP_HTTP_PATH` | `/mcp` | Streamable HTTP endpoint path |
| `--http-allowed-hosts` | `SERVICENOW_MCP_HTTP_ALLOWED_HOSTS` | loopback hosts | DNS rebinding सुरक्षा के लिए comma-separated Host allowlist |
| `--http-disable-dns-rebinding-protection` | `SERVICENOW_MCP_HTTP_DISABLE_DNS_REBINDING_PROTECTION` | `false` | विश्वसनीय नेटवर्क नियंत्रणों के पीछे DNS rebinding सुरक्षा अक्षम करें |
| `--http-json-response` | `SERVICENOW_MCP_HTTP_JSON_RESPONSE` | `false` | SSE streams के बजाय JSON responses लौटाएँ |
| `--timeout` | `SERVICENOW_TIMEOUT` | `30` | HTTP request timeout (सेकंड) |
| `--debug` | `SERVICENOW_DEBUG` | `false` | Debug logging सक्षम करें |

HTTP transport उदाहरण:

```bash
servicenow-mcp --transport http --http-host 127.0.0.1 --http-port 8000
```

MCP endpoint `http://127.0.0.1:8000/mcp` है; `/health` एक lightweight health प्रतिक्रिया लौटाता है।

#### कई कनेक्शन में फ़र्क़ करना (`--server-name`)

यदि आप एक ही क्लाइंट में **कई सर्वर entries** पंजीकृत करते हैं (dev / stg / prd अलग-अलग प्रक्रियाओं के रूप में), तो डिफ़ॉल्ट रूप से सबका नाम `ServiceNow` होता है, इसलिए क्लाइंट उन्हें load क्रम से अलग करता है: `mcp_servicenow`, `mcp_servicenow2`, `mcp_servicenow3`। यह क्रमांकन पुनः आरंभ के बीच बदल सकता है, जिससे **यह भरोसे लायक नहीं रहता कि कौन-सा production है।** इसके बजाय हर कनेक्शन को नाम दें:

```bash
servicenow-mcp --server-name snow-prd          # uvx / console script
python -m servicenow_mcp --server-name snow-prd # pip
```

इसके बाद tool namespace `mcp_snow-prd_*` पर fixed हो जाता है। `SERVICENOW_MCP_SERVER_NAME` env var से भी वही काम होता है, और दोनों सेट हों तो फ़्लैग जीतता है। सेट न हो तो नाम `ServiceNow` ही रहता है, इसलिए मौजूदा कॉन्फ़िग वैसे ही चलती रहती हैं।

> **एक ही** सर्वर के अंदर इंस्टेंस स्विच करना चाहते हैं? वह यह नहीं, [Multi-Instance Mode](#multi-instance-mode-comparison--guarded-single-call-writes) है। दोनों का आपस में कोई संबंध नहीं: `--server-name` वह नाम है जो क्लाइंट को दिखता है, जबकि multi-instance alias एक ही प्रक्रिया के भीतर किसी इंस्टेंस का नाम है।

### Basic Auth

| Flag | Env Variable |
|------|-------------|
| `--username` | `SERVICENOW_USERNAME` |
| `--password` | `SERVICENOW_PASSWORD` |

### OAuth

| Flag | Env Variable |
|------|-------------|
| `--client-id` | `SERVICENOW_CLIENT_ID` |
| `--client-secret` | `SERVICENOW_CLIENT_SECRET` |
| `--token-url` | `SERVICENOW_TOKEN_URL` |
| `--username` | `SERVICENOW_USERNAME` |
| `--password` | `SERVICENOW_PASSWORD` |

### API Key

| Flag | Env Variable | Default |
|------|-------------|---------|
| `--api-key` | `SERVICENOW_API_KEY` | - |
| `--api-key-header` | `SERVICENOW_API_KEY_HEADER` | `X-ServiceNow-API-Key` |

### Script Execution

| Flag | Env Variable |
|------|-------------|
| `--script-execution-api-resource-path` | `SCRIPT_EXECUTION_API_RESOURCE_PATH` |

---

## Keeping Up to Date

आपने जिस तरीके से install किया, उसी से मेल खाता कमांड चुनें (यही कमांड [Install सेक्शन](#1-install) में भी हैं):

```bash
# uvx: यह अपने द्वारा डाउनलोड किए गए अंतिम version को cache करता है, इसलिए नया version --refresh से ही आता है
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
uvx --with playwright playwright install chromium
```

```powershell
# pip
pip install --upgrade mfa-servicenow-mcp playwright
python -m playwright install chromium
```

दोनों ही स्थितियों में Chromium साथ-साथ refresh होता है, क्योंकि नया Playwright एक अलग Chromium build माँगता है (नीचे देखें)।

refresh करने के बाद, नए version को load करने के लिए **अपने MCP क्लाइंट को पुनः आरंभ करें** (Claude Code, Cursor, आदि)।

वर्तमान version जाँचें:

```bash
uvx --from mfa-servicenow-mcp servicenow-mcp --version   # uvx
python -m servicenow_mcp --version                       # pip
```

### Chromium को पहले से install क्यों करना पड़ता है

एक नया Playwright release एक अलग Chromium build माँगता है। यूँ ही छोड़ देने पर *पहले* ब्राउज़र टूल कॉल को ~150 MB ब्राउज़र बाइनरी fetch करनी पड़ती है, जो धीमे लिंक पर MCP host के handshake timeout को पार कर जाती है और इस रूप में सामने आती है:

```text
MCP startup failed: handshaking with MCP server failed: connection closed: initialize response
```

इसीलिए ऊपर दिए गए अपग्रेड कमांड हर बार `playwright install chromium` भी चलाते हैं।

> **Chromium न होने पर सर्वर क्या करता है:** सर्वर फिर भी शुरू होता है। Edge या Chrome install हो, तो वही ब्राउज़र इस्तेमाल करता है, डिफ़ॉल्ट वाला पहले। वरना सही build को background में डाउनलोड करता है, इसलिए MCP handshake नहीं रुकता। डाउनलोड पूरा होने तक browser लॉगिन विफल रहता है और कारण बताता है। पहले से install करने पर प्रतीक्षा नहीं करनी पड़ती। इसे बंद करने के लिए `SERVICENOW_AUTO_INSTALL_CHROMIUM=off` सेट करें।

---

## Safety Policy

सभी mutating टूल स्पष्ट पुष्टिकरण द्वारा संरक्षित हैं।

नियम:
1. `create_`, `update_`, `delete_`, `remove_`, `add_`, `move_`, `activate_`, `deactivate_`, `commit_`, `publish_`, `submit_`, `approve_`, `reject_`, `resolve_`, `reorder_`, और `execute_` जैसे उपसर्गों वाले mutating टूल को पुष्टिकरण की आवश्यकता होती है।
2. आपको `confirm='approve'` पास करना होगा।
3. उस parameter के बिना, सर्वर execution से पहले अनुरोध को अस्वीकार कर देता है।

यह नीति चयनित tool पैकेज की परवाह किए बिना लागू होती है।

### Write Guards

confirm गेट से परे, हर write deterministic गार्ड के माध्यम से चलता है जो असुरक्षित writes को ServiceNow तक पहुँचने से *पहले* ब्लॉक करते हैं। concurrent-edit और duplicate-create जाँच confirm गेट के **बाद** चलती हैं, इसलिए एक अपुष्ट write कभी नेटवर्क को नहीं छूता। प्रत्येक गार्ड एक अस्वीकृत/विफल pre-read पर **open** fail होता है: यह कभी किसी वैध write को केवल इसलिए ब्लॉक नहीं करता क्योंकि वह पहले देख नहीं सका। उद्देश्य सरल है: **आपको कभी भी किसी साथी के परिवर्तन को चुपचाप मिटाने में सक्षम नहीं होना चाहिए**: यदि किसी और ने रिकॉर्ड को छुआ है, तो write रुक जाता है और आपको बताता है, बजाय इसके कि overwrite करके आगे बढ़ जाए।

> **जाँच न हो पाने पर:** network error या ACL के कारण पहले से पढ़ना संभव न हो, तो डिफ़ॉल्ट रूप से write जारी रहता है, इसलिए एक साथ हुआ संपादन पकड़ में न आए, यह संभव है। ऐसे write अस्वीकार करने के लिए `SERVICENOW_WRITE_GUARDS_FAIL=closed` सेट करें। `base_mod_count` वाला write जाँच न होने पर हमेशा अस्वीकार होता है, यह setting चाहे जो हो।

| Guard | किससे बचाता है | Override / toggle |
|---|---|---|
| Concurrent edit (G3/G8) | किसी रिकॉर्ड को आँख मूँदकर overwrite करना जिसे एक **भिन्न उपयोगकर्ता** ने पिछले 10 मिनट के भीतर संपादित किया। `sn_write`, `manage_portal_component`, और `manage_*` update टूल को कवर करता है, जिसमें `manage_script_include`, `manage_workflow`, `manage_kb_article`, `manage_portal_layout`, और `manage_widget_dependency` शामिल हैं। `sys_updated_by`/`sys_updated_on` के एक **लाइव remote read** द्वारा निर्णय लिया जाता है, कभी लोकल कॉपी द्वारा नहीं। | `SERVICENOW_CONCURRENT_EDIT_GUARD=off`; window `SERVICENOW_CONCURRENT_EDIT_WINDOW_MIN` के माध्यम से (डिफ़ॉल्ट `10`) |
| Source push drift (लाइव ऐंकर + update-set HOLD) | `update_remote_from_local` के साथ संपादित source को वापस push करना दो जाँच जोड़ता है जिन्हें time-window नहीं पकड़ सकता: remote के वर्तमान `sys_updated_on` की डाउनलोड के समय दर्ज मूल्य के विरुद्ध एक **time-independent** तुलना (घंटों या **दिनों** बाद के overwrite को पकड़ता है), और रिकॉर्ड के किसी अन्य उपयोगकर्ता के अप्रतिबद्ध update set में **रखे जाने** की एक लाइव जाँच। | किसी पहचाने गए drift को पार करके push करने के लिए `force=true` |
| Duplicate create (G9) | ऐसे नाम के साथ चुपचाप एक दूसरा रिकॉर्ड बनाना जो पहले से मौजूद है, उन तालिकाओं पर जिन्हें ServiceNow unique नहीं बनाता (`sys_update_set`, `wf_workflow`, `sys_user_group`, `sys_user`)। | वैसे भी बनाने के लिए `allow_duplicate='true'` पास करें |
| Update set confirmation (G11) | इस सत्र में किसी के न चुने गए update set (`Default`, पिछले काम का set, या किसी अन्य सत्र द्वारा बदला गया) में config लिखना। हर set में पहली write पर **एक बार** रुककर पूछता है: वर्तमान set, आपके खुले sets और हाल के set नाम दिखाता है, और जारी रखें / बदलें / नया बनाएँ विकल्प देता है। केवल browser auth; data-record tools इसे छोड़ते हैं। `manage_session_context(action='set_update_set')` से चुना गया set उत्तर माना जाता है। `update_set` लेने वाले टूल (`update_remote_from_local`, `manage_config_record`, `manage_portal_component`, `manage_portal_action`, `manage_mobile_config`) केवल उसी कॉल को बताए गए set में दर्ज करते हैं और session को पहले वाले app और set पर लौटा देते हैं। | `confirm_update_set='<set नाम>'` (हर set के लिए 12 घंटे याद, दोबारा जुड़ने पर भी; `Default` के लिए कभी नहीं), या write में `update_set='<set>'` |
| Flow Designer raw write (G6) | `sys_hub_*` तालिकाओं पर raw `sn_write` जो flow snapshots को भ्रष्ट करता है; `manage_flow_designer` को बाध्य करता है। | - |
| Publish-class (G7) | आकस्मिक publish/commit/push: एक दूसरे `confirm_publish='approve'` की आवश्यकता है। | - |
| Cross-instance push | instance A से डाउनलोड किए गए लोकल source को instance B में push करना (origin `_settings.json` / `_manifest.json` से पढ़ा गया)। | सही instance से फिर से डाउनलोड करें |

> **बिना प्रतीक्षा के फिर प्रयास करें:** रिकॉर्ड को केवल दोबारा पढ़ने से 10 मिनट की window समाप्त नहीं होती। जिन fields को बदलना है उनके साथ `sys_mod_count` पढ़ें और write में वही पूर्णांक `base_mod_count` के रूप में दें। write से ठीक पहले जाँच होती है: मान वही हो तो write होता है, बदल गया हो या जाँच न हो सके तो अस्वीकार होता है। यह write से पहले की जाँच है, atomic lock नहीं।

पूरी परत को `SERVICENOW_WRITE_GUARDS=off` के साथ अक्षम करें। multi-instance मोड में, हर write प्रतिक्रिया एक `instance_target` field भी रखती है (और कहीं और रूट किए गए reads एक `instance_source`) ताकि कॉल जिस instance को छूता है वह हमेशा दृश्यमान रहे।

### Portal Investigation Safety

Portal investigation टूल डिफ़ॉल्ट रूप से conservative हैं:

- `search_portal_regex_matches` widget-only scanning, linked expansion off, और छोटी डिफ़ॉल्ट सीमाओं के साथ शुरू होता है।
- `trace_portal_route_targets` कॉम्पैक्ट Widget -> Provider -> route target साक्ष्य के लिए पसंदीदा follow-up है।
- `download_portal_sources` स्पष्ट रूप से अनुरोध किए बिना linked Script Includes या Angular Providers नहीं खींचता।
- बड़े portal scans सर्वर-साइड capped हैं और जब अनुरोध सुरक्षित डिफ़ॉल्ट से अधिक होता है तो warnings लौटाते हैं।

Pattern matching मोड:

| Mode | Behavior |
|------|----------|
| `auto` (default) | Plain strings को literally माना जाता है, regex-दिखने वाले patterns regex रहते हैं |
| `literal` | पहले हमेशा pattern को escape करें; route/token strings के लिए सबसे सुरक्षित |
| `regex` | केवल तब उपयोग करें जब आपको जानबूझकर regex operators की आवश्यकता हो |

---

## Performance Optimizations

सर्वर में latency और token उपयोग को कम करने के लिए performance optimization की कई परतें शामिल हैं।

### Serialization

- **orjson backend**: सभी JSON serialization `json_fast` का उपयोग करती है (उपलब्ध होने पर orjson, stdlib fallback)। loads और dumps दोनों के लिए stdlib `json` से 2-4x तेज़।
- **Compact output**: टूल responses को indentation या अतिरिक्त whitespace के बिना serialize किया जाता है, प्रति प्रतिक्रिया 20-30% tokens बचाते हुए।
- **Double-parse avoidance**: `serialize_tool_output` पहले से-compact JSON strings का पता लगाता है और re-serialization को छोड़ देता है।

### Caching

- **OrderedDict LRU cache**: Query परिणाम `OrderedDict.popitem()` का उपयोग करके O(1) eviction के साथ cache किए जाते हैं। 256 अधिकतम entries, 30-सेकंड TTL (स्थिर metadata के लिए 600s: schema/scope/choice तालिकाएँ), thread-safe।
- **Tool schema cache**: Pydantic `model_json_schema()` output को प्रति model प्रकार cache किया जाता है, बार-बार schema generation से बचते हुए।
- **Lazy tool discovery**: स्टार्टअप पर केवल सक्रिय `MCP_TOOL_PACKAGE` द्वारा आवश्यक tool modules import किए जाते हैं। अप्रयुक्त modules को पूरी तरह छोड़ दिया जाता है।

### Network

- **डिफ़ॉल्ट रूप से Browser-grade TLS**: HTTP परत एक Chrome impersonation प्रोफ़ाइल (`chrome120` डिफ़ॉल्ट रूप से) के साथ `curl_cffi` के माध्यम से रूट करती है, इसलिए TLS handshake असली ब्राउज़र की तरह byte-for-byte होता है। Cloudflare/Akamai या JA3 bot-detection के पीछे के instances जो stock Python `requests` को अस्वीकार करते हैं, बिना अतिरिक्त कॉन्फ़िग के काम करते हैं। `SERVICENOW_TLS_IMPERSONATE=off` के साथ opt out करें।
- **Session बनाए रखना (browser auth)**: काम के दौरान हर 5 मिनट में एक हल्का request भेजा जाता है, ताकि ServiceNow निष्क्रियता के कारण session बंद न करे। यह कभी browser नहीं खोलता और 6 घंटे तक वास्तविक काम न होने पर रुक जाता है। `SERVICENOW_SESSION_KEEPALIVE=off` से बंद करें; `SERVICENOW_SESSION_KEEPALIVE_INTERVAL_S` (डिफ़ॉल्ट 300 सेकंड, न्यूनतम 60) और `SERVICENOW_SESSION_KEEPALIVE_MAX_IDLE_S` (डिफ़ॉल्ट 21600 सेकंड) से समायोजित करें।
- **HTTP session pooling**: TCP keep-alive और gzip/deflate compression के साथ persistent session (बड़े JSON पर 60-80% payload कमी)। stock-`requests` opt-out path एक 20-connection `HTTPAdapter` mount करता है।
- **Parallel pagination**: `sn_query_all` कुल गणना के लिए पहले पेज को sequentially fetch करता है, फिर शेष पेजों को `ThreadPoolExecutor` (4 workers तक) के माध्यम से concurrently retrieve करता है।
- **डिबग ब्राउज़र का स्थायी कनेक्शन**: साझा डिबग विंडो अब हर tool call पर driver subprocess और नया websocket बनाने के बजाय एक लंबे समय तक चलने वाले worker thread से चलती है, जो Playwright driver और प्रति-endpoint CDP कनेक्शन रखता है। वास्तविक Chromium पर मापा गया: warm call ~2ms बनाम पुराने मॉडल का ~750ms। कैश्ड कनेक्शन हर पुन: उपयोग से पहले विंडो के अपने DevTools endpoint से सत्यापित होता है। बंद हो चुकी विंडो पुराने handle से उत्तर देने के बजाय फिर से कनेक्ट होती है।
- **डिबग विंडो, संख्या की सीमा नहीं**: हर विंडो की अपनी browser प्रोफ़ाइल और अपना session होता है। terminal पहली बार उपयोग पर एक window number लेता है। एक साथ कई users (जैसे requester और approver) के लिए हर कॉल में `window=<n>` दें। हर विंडो लगभग 550MB लेती है। Window 1 मौजूदा प्रोफ़ाइल और याद रखा गया MFA device रखती है; दूसरी विंडो से badge पर `MCP DEBUG 2` जैसा number दिखता है। terminal समाप्त होने पर बिना लॉगिन वाली विंडो बंद हो जाती है और लॉगिन वाली अगले terminal के लिए खुली रहती है; उपयोग न होने पर वह एक घंटे बाद बंद होती है (बिना लॉगिन वाली 30 मिनट बाद)।
- **Dynamic page sizing**: जब शेष रिकॉर्ड एक ही पेज में fit होते हैं (<=100), तो अतिरिक्त round-trips से बचने के लिए page size को बढ़ा दिया जाता है।
- **Batch API**: `sn_batch` कई REST sub-requests को एक ही `/api/now/batch` POST में जोड़ता है, 150-request सीमा पर स्वचालित chunking के साथ।
- **Parallel chunked M2M queries**: Widget-to-provider M2M lookups जो 100-ID chunks में विभाजित होते हैं, sequentially के बजाय concurrently execute किए जाते हैं।

### Schema & Startup

- **Shallow-copy schema injection**: Confirmation schema (`confirm='approve'`) को `copy.deepcopy` के बजाय lightweight dict copy के माध्यम से inject किया जाता है, `list_tools` overhead को कम करते हुए।
- **No-count optimization**: बाद के pagination पेज server-side कुल गणना computation को छोड़ने के लिए `sysparm_no_count=true` का उपयोग करते हैं।
- **Payload safety**: Heavy तालिकाओं (`sp_widget`, `sys_script`, आदि) में context window overflow को रोकने के लिए स्वचालित field clamping और सीमा प्रतिबंध होते हैं।

## Local Source Audit

अपने पूरे ServiceNow application को locally डाउनलोड और विश्लेषण करें: कोई बार-बार API कॉल नहीं, कोई context बर्बादी नहीं।

```
Step 1: download_app_sources(scope="x_company_app")    → All server-side code + cross-scope deps to disk
Step 2: audit_local_sources(source_root="temp/...")     → Analysis + HTML report
```

Step 1 डिफ़ॉल्ट रूप से `auto_resolve_deps=True` चलाता है: in-scope डाउनलोड के बाद यह हर
`.js/.html/.xml` फ़ाइल को scan करता है और bundle में पहले से नहीं मौजूद किसी भी संदर्भित `sys_script_include`, `sp_widget`,
`sp_angular_provider`, या `sys_ui_macro` रिकॉर्ड को fetch करता है, चाहे वे जिस भी
scope में रहते हों। खींचे गए deps को उसी tree में उनके `_metadata.json` में
`"is_dependency": true` के साथ save किया जाता है, ताकि Step 2 में ऑडिट पूर्ण
call graph देखे। यदि आप केवल in-scope रिकॉर्ड चाहते हैं तो `auto_resolve_deps=False` सेट करें।

> **टिप: `global` सहित पूरा scope खींचें:** हर global-scope रिकॉर्ड को dump करने के लिए `scope="global"`
> पास करें, या अपना ऐप scope रखें और `auto_resolve_deps` को उन रिकॉर्ड के लिए
> `global` में पहुँचने दें जिन्हें आप वास्तव में संदर्भित करते हैं। किसी भी तरह से लोकल bundle
> स्व-निहित है, इसलिए विश्लेषण पूरी तरह से डिस्क के विरुद्ध ऑफ़लाइन चलता है।

### Incremental Sync

हर run पर एक बड़े ऐप को फिर से डाउनलोड करना धीमा है और timeouts का जोखिम रखता है। `incremental=True` पास करें
ताकि **केवल वही fetch हो जो पिछले डाउनलोड के बाद बदला**, एक नए `clone` के बजाय `git pull` की तरह।
`download_app_sources` और `download_portal_sources` दोनों पर काम करता है।

```
download_app_sources(scope="x_company_app")                      # 1st run: full download
download_app_sources(scope="x_company_app", incremental=True)    # later: changed records only
```

- **बदलाव कैसे मिलते हैं:** पहले server से केवल `sys_id`, `sys_updated_on`, `sys_mod_count` वाली हल्की सूची पढ़ी जाती है और हर रिकॉर्ड की तुलना `_sync_meta.json` की प्रविष्टि से होती है। जो अलग हैं, या जिनकी लोकल फ़ाइल नहीं है या बदली गई है, वे फिर से डाउनलोड होते हैं; बाकी वैसे ही रहते हैं।
- **हटाए गए रिकॉर्ड:** सूची पूरी पढ़ी गई है, यह पक्का होने पर ही server से हटाए गए रिकॉर्ड की लोकल प्रति हटाई जाती है; आपकी बदली हुई फ़ाइलें रहती हैं। `reconcile_deletions=True` केवल लोकल में मौजूद रिकॉर्ड को `deletion_candidates` में दिखाता है।
- **पहला run / कोई पूर्व डेटा नहीं:** स्वचालित रूप से एक full डाउनलोड पर वापस आ जाता है।
- पूरी तरह से sync में रहने के लिए समय-समय पर एक full (non-incremental) डाउनलोड चलाएँ।

### Download Safety & Completeness

डाउनलोड ऑफ़लाइन विश्लेषण के लिए सत्य का स्रोत है, इसलिए इसे deterministic होने के लिए और जब यह पूर्ण न हो तब कभी पूर्ण *दिखने* से बचने के लिए बनाया गया है:

- **Scope auto-resolution.** ऐप **namespace** (`x_company_app`), इसका **display name** ("My App"), या एक `sys_scope` sys_id पास करें: सभी canonical namespace में resolve हो जाते हैं, इसलिए लोकल फ़ोल्डर (`temp/<instance>/<namespace>/`) और हर query हर run में समान होती हैं। resolve किया गया मूल्य `scope_resolution` के रूप में echo किया जाता है।
- **कोई silent caps नहीं।** यदि कोई source family `max_records_per_type` से टकराती है, तो इसे ज़ोर से फ़्लैग किया जाता है: `source_types` में एक प्रति-family `capped: true`, `incomplete_types` में family, और एक top-level `complete: false`। एक truncated डाउनलोड कभी एक full के रूप में छद्मवेश नहीं रख सकता।
- **Cross-instance / stale गार्ड।** वापस push करना (`update_remote_from_local`) लोकल tree के दर्ज origin की connected instance के विरुद्ध जाँच करता है; एक resume re-download जो एक stale लोकल कॉपी रखता है, असली sync watermark को संरक्षित करता है और drift को छिपाने के बजाय warn करता है।
- **डाउनलोड समय पर Relationship metadata.** Widget→Angular-Provider edges (`_graph.json`) और widget→CSS/JS-dependency edges (`_dependency_graph.json`) को portal डाउनलोड के दौरान लाइव M2M तालिकाओं से कैप्चर किया जाता है, इसलिए विश्लेषण code से अनुमान लगाने के बजाय असली graph पढ़ता है।
- **Transitive dependency depth.** Cross-scope deps डिफ़ॉल्ट रूप से `2` passes गहरे resolve होते हैं (conservative)। लंबी A→B→C→D chains का पीछा करने के लिए `SERVICENOW_DEP_MAX_DEPTH` (`1–6` तक clamped) के साथ बढ़ाएँ।
- **One-call graph build.** डाउनलोड के तुरंत बाद ऑफ़लाइन relationship ऑडिट चलाने के लिए `download_app_sources` को `build_graph=True` पास करें; कोई अतिरिक्त API लागत नहीं।
- **Create → local sync nudge.** जब आप instance पर एक widget/page बनाते हैं *और* उस scope के लिए एक लोकल tree मौजूद होता है, तो create प्रतिक्रिया नए रिकॉर्ड को local में खींचने के लिए सटीक `download_portal_sources(...)` कमांड के साथ एक `local_out_of_sync` संदेश जोड़ती है। यह कभी आपके लिए लोकल फ़ाइलें नहीं लिखता।

### क्या जनित होता है

| File | Purpose |
|------|---------|
| `_audit_report.html` | स्व-निहित dark-theme HTML रिपोर्ट: ब्राउज़र में खोलें |
| `_cross_references.json` | कौन किसे कॉल करता है: Script Include chains, GlideRecord table refs |
| `_graph.json` | लाइव M2M से आधिकारिक widget→Angular Provider edges (text-अनुमानित नहीं) |
| `_dependency_graph.json` | `m2m_sp_widget_dependency` से आधिकारिक widget→CSS/JS dependency edges |
| `_page_graph.json` | `sp_instance` से locally प्राप्त Page→widget placements (कोई API कॉल नहीं) |
| `_orphans.json` | Dead code उम्मीदवार: असंदर्भित SIs, अप्रयुक्त widgets |
| `_execution_order.json` | order संख्याओं के साथ प्रति-table BR/CS/ACL execution अनुक्रम |
| `_domain_knowledge.md` | स्वतः-जनित ऐप प्रोफ़ाइल: table maps, hub scripts, warnings |
| `_schema/*.json` | हर संदर्भित table के लिए field परिभाषाएँ |
| `_sync_meta.json` | डाउनलोड के समय हर रिकॉर्ड की स्थिति (`sys_updated_on`, `sys_mod_count`, सामग्री का hash); incremental sync और push जाँच इसी से तुलना करते हैं |

### Individual Download Tools

एक full dump के लिए orchestrator का उपयोग करें, या एक targeted single-family refresh के लिए `download_server_sources` का:

| Tool | Sources |
|------|---------|
| `download_app_sources` | पूर्ण ऐप dump (सभी families + portal + schema + cross-scope deps) |
| `download_portal_sources` | Widgets, Angular Providers, linked Script Includes |
| `download_server_sources` (`families=`) | Targeted refresh: `script_includes`, `server_scripts` (BR/Client/Catalog Client), `ui` (Actions/Scripts/Pages/Macros), `api` (Scripted REST/Processors), `security` (ACLs, डिफ़ॉल्ट रूप से script-only), `admin` (Fix Scripts/Scheduled Jobs/Script Actions/Notifications/Transforms) |
| `download_table_schema` | sys_dictionary field परिभाषाएँ |

सभी डाउनलोड पूर्ण source को बिना किसी truncation के डिस्क पर लिखते हैं। LLM context में केवल एक सारांश लौटाया जाता है।

---

## Skills

टूल कच्ची API कॉल हैं। Skills वही हैं जो आपके LLM को वास्तव में उपयोगी बनाती हैं: सुरक्षा गेट, rollback, और context-aware sub-agent डेलिगेशन के साथ सत्यापित पाइपलाइनें। **MCP सर्वर + skills LLM-संचालित ServiceNow automation के लिए पूर्ण सेटअप है।**

आज 5 skills, हर release के साथ और आ रही हैं।

| | केवल Tools | Tools + Skills |
|---|---|---|
| Safety | LLM निर्णय करता है | गेट लागू (diff → preview → confirm → apply) |
| Tokens | context में Source dumps | sub-agent को delegate करें, केवल सारांश |
| Accuracy | LLM tool क्रम का अनुमान लगाता है | सत्यापित पाइपलाइन |
| Rollback | भूल सकता है | सर्वर-साइड version history (ServiceNow Versions टैब / update sets) |

### Install Skills

```bash
# Claude Code
uvx --from mfa-servicenow-mcp servicenow-mcp-skills claude

# OpenAI Codex
uvx --from mfa-servicenow-mcp servicenow-mcp-skills codex

# OpenCode
uvx --from mfa-servicenow-mcp servicenow-mcp-skills opencode

# Antigravity
uvx --from mfa-servicenow-mcp servicenow-mcp-skills antigravity
```

installer इस repository की `skills/` डायरेक्टरी से skill फ़ाइलें डाउनलोड करता है और उन्हें एक project-local LLM डायरेक्टरी में रखता है। कोई प्रमाणीकरण या कॉन्फ़िगरेशन आवश्यक नहीं।

> यदि Windows पर सुरक्षा नीति `servicenow-mcp-skills` को ब्लॉक करती है, तो इसे module के रूप में कॉल करें। व्यवहार वही रहता है:
>
> ```bash
> python -m servicenow_mcp.setup_skills claude
> ```

| Client | Install Path | Auto-Discovery |
|--------|-------------|----------------|
| Claude Code | `.claude/commands/servicenow/` | `/servicenow` slash commands अगले स्टार्टअप पर दिखाई देते हैं |
| OpenAI Codex | `.codex/skills/servicenow/` | अगले agent session पर Skills load होती हैं |
| OpenCode | `.opencode/skills/servicenow/` | अगले session पर Skills load होती हैं |
| Antigravity | `.gemini/antigravity/skills/servicenow/` | अगले session पर Skills सक्रिय होती हैं |

**यह कैसे काम करता है:** प्रत्येक skill YAML frontmatter (metadata) और pipeline निर्देशों के साथ एक standalone Markdown फ़ाइल है। LLM क्लाइंट इन फ़ाइलों को install path से पढ़ता है और उन्हें callable commands या skill triggers के रूप में एक्सपोज़ करता है।

**Update:** वही install कमांड फिर से चलाएँ: यह सभी मौजूदा skill फ़ाइलों को बदल देता है (clean install, कोई merge नहीं)।

**केवल skills हटाएँ:** skill install डायरेक्टरी को मैन्युअल रूप से डिलीट करें (उदाहरण के लिए `rm -rf .claude/commands/servicenow/`)।

### Skill Categories

| Category | Skills | Purpose |
|----------|--------|---------|
| `analyze/` | 3 | **लोकल source audit**, **query शर्तों की जाँच**, **data प्रश्न और bulk बदलाव** |
| `explore/` | 3 | **table बदलने पर क्या चलता है**, **एक रिकॉर्ड का इतिहास**, **asset / CMDB / ITOM table map** |
| `manage/` | 4 | **app source download**, **local sync** (diff, फिर conflict detection के साथ push), **Flow Designer build**, **UI test evidence** |

### Skill Metadata

प्रत्येक skill में metadata शामिल है जो LLMs को execution optimize करने में मदद करता है:

```yaml
context_cost: low|medium|high    # → high = delegate to sub-agent
safety_level: none|confirm|staged # → staged = mandatory diff/preview/apply
delegatable: true|false           # → can run in sub-agent to save context
triggers: ["위젯 분석", "analyze widget"]  # → LLM trigger matching
```

पूर्ण skill संदर्भ के लिए, देखें [skills/SKILL.md](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/skills/SKILL.md)।

### MCP Resources (Built-in Skill Guides)

Skills को सर्वर से सीधे **MCP resources** के रूप में भी एक्सपोज़ किया जाता है, किसी client-side installation की आवश्यकता नहीं। कोई भी MCP-अनुपालक क्लाइंट उन्हें मांग पर खोज और पढ़ सकता है।

```
# List available skill guides
list_resources → skill://manage/local-sync, skill://manage/app-source-download, ...

# Read a specific guide
read_resource("skill://manage/local-sync") → full pipeline with safety gates
```

जिन टूल के पास एक मेल खाता skill guide होता है, वे अपने description में एक `→ skill://...` संकेत दिखाते हैं। guide सामग्री **pull-based** है: जब तक क्लाइंट वास्तव में नहीं पढ़ता तब तक शून्य token लागत।

| Feature | Client-side Skills | MCP Resources |
|---------|-------------------|---------------|
| Availability | install कमांड की आवश्यकता | Built-in, कोई भी क्लाइंट |
| Token cost | क्लाइंट द्वारा loaded | मांग पर pull (पढ़े जाने तक 0) |
| Discovery | Slash commands / triggers | `list_resources` |
| Best for | Power users, slash commands | सार्वभौमिक मार्गदर्शन |

## Docker

केवल API Key auth (MFA browser auth को GUI की आवश्यकता होती है, जो containers में उपलब्ध नहीं है)।

```bash
docker run -it --rm \
  -e SERVICENOW_INSTANCE_URL=https://your-instance.service-now.com \
  -e SERVICENOW_AUTH_TYPE=api_key \
  -e SERVICENOW_API_KEY=your-api-key \
  ghcr.io/jshsakura/mfa-servicenow-mcp:latest
```

local build विकल्पों के लिए [Client Setup Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.md#docker-api-key-only) देखें।

## Developer Setup

यदि आप source को locally संशोधित करना चाहते हैं:

```bash
git clone https://github.com/jshsakura/mfa-servicenow-mcp.git
cd mfa-servicenow-mcp

uv venv
uv pip install -e ".[browser,dev]"
uvx --with playwright playwright install chromium
```

### Running Tests

```bash
uv run pytest
```

### Linting & Formatting

```bash
uv run black src/ tests/
uv run isort src/ tests/
uv run ruff check src/ tests/
uv run mypy src/
```

### Building

```bash
uv build
```

> Windows: देखें [Windows Installation Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/WINDOWS_INSTALL.md)

---

## Documentation

- [LLM Setup Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/llm-setup.md): AI-निर्देशित one-line installation flow
- [Client Setup Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.md): Installer-first सेटअप के साथ-साथ fallback client configs
- [Tool Inventory](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_INVENTORY.md): category और package के अनुसार पूर्ण tool सूची
- [Windows Installation Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/WINDOWS_INSTALL.md)
- [Catalog Guide](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/catalog.hi.md): Service catalog categories, items और variables
- [Change Management](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/change_management.md): Change request lifecycle और approval
- [Workflow Management](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/workflow_management.md): Workflow (wf_workflow engine) और Flow Designer टूल
- [Korean README](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.ko.md)

---

## Related Projects and Acknowledgements

- इस repository में पहले के internal / legacy ServiceNow MCP implementations से समेकित और refactored टूल शामिल हैं। वर्तमान surface bundled `manage_*` टूल के इर्द-गिर्द व्यवस्थित है (देखें [tool_utils.py](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/src/servicenow_mcp/utils/tool_utils.py))।
- यह परियोजना सुरक्षित, diff-first MCP सर्वर उपयोग के मामलों पर केंद्रित है: हर write confirm + write-guards (concurrent-edit, duplicate-create, publish, Flow Designer) के माध्यम से जाता है, और source edits को push किए जाने से पहले लाइव remote के विरुद्ध diff किया जाता है।

---

## License

Apache License 2.0
