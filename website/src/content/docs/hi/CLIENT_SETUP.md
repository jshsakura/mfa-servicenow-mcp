---
title: "MCP क्लाइंट कॉन्फ़िगरेशन"
description: "MCP client configuration for Claude, Cursor, Zed, Codex, OpenCode, and more."
slug: hi/CLIENT_SETUP
---

प्रत्येक MCP क्लाइंट के लिए विस्तृत सेटअप। सभी क्लाइंट एक ही MCP सर्वर का उपयोग करते हैं; केवल कॉन्फ़िग प्रारूप भिन्न होता है।

> **यहाँ से शुरू करें:** हर प्लेटफ़ॉर्म पर डिफ़ॉल्ट इंस्टॉल `uvx` है। यदि `uvx` चल ही न पाए (आमतौर पर इसका कारण Windows Smart App Control होता है), तो `pip` पर fallback करें। इंस्टॉल के रास्ते बस यही दो हैं।

---

## शुरू करने से पहले

डिफ़ॉल्ट रूप से `uvx` का उपयोग करें। यह macOS, Linux और Windows पर इंस्टॉल और क्लाइंट कॉन्फ़िग को एक समान रखता है।

### 1. uv इंस्टॉल करें

**macOS / Linux:**

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**Windows PowerShell:**

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

### 2. सर्वर फ़ेच करें + Chromium इंस्टॉल करें

```bash
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version  # fetch + verify the server
uvx --with playwright playwright install chromium                                   # Chromium for MFA/SSO login
```

पहला कमांड सर्वर को ठीक उसी `--with playwright` एनवायरनमेंट में पहले से फ़ेच और सत्यापित करता है जिसका क्लाइंट उपयोग करता है, ताकि पहली शुरुआत तत्काल हो। दूसरा कमांड Chromium डाउनलोड करता है; `uvx` मानक कैश में पहले से मौजूद किसी मेल खाते Chromium का पुनः उपयोग करता है।

**Edge या Chrome install है, तो Chromium install करने वाली कमांड छोड़ सकते हैं।** सर्वर उसी ब्राउज़र को अलग प्रोफ़ाइल में खोलता है। बाद में Chromium डाउनलोड करने पर सर्वर Chromium इस्तेमाल करेगा और एक बार फिर लॉगिन करना होगा।

#### यदि uvx अवरुद्ध हो: `pip`

Windows Smart App Control `uvx` को चलने ही नहीं देता: uvx हर बार चलने पर एक अहस्ताक्षरित (unsigned) अस्थायी निष्पादन योग्य फ़ाइल unpack करता है, और SAC उसे अवरुद्ध कर देता है। यदि किसी Windows अपडेट के तुरंत बाद uvx ने काम करना बंद कर दिया, तो कारण लगभग निश्चित रूप से यही है। इसके बजाय pip से इंस्टॉल करें:

```powershell
pip install mfa-servicenow-mcp playwright
python -m playwright install chromium
```

[python.org installer](https://www.python.org/downloads/) से लिया गया Python (हस्ताक्षरित, 3.10+) SAC से ज्यों का त्यों पास हो जाता है। सर्वर को `python -m servicenow_mcp` से शुरू करें, **न कि** `servicenow-mcp` console script से, जो pip द्वारा बनाया गया एक अहस्ताक्षरित `.exe` shim है और जिसे SAC भी अवरुद्ध करता है।

> macOS/Linux पर pip की एकमात्र अड़चन यह है कि Homebrew और distro Python [PEP 668](https://peps.python.org/pep-0668/) के तहत global इंस्टॉल से इनकार कर देते हैं (`externally-managed-environment`)। python.org installer का उपयोग करें, या फिर बस uvx पर ही बने रहें।

यदि **PyPI तक ही पहुँच अवरुद्ध है**, यानी कॉर्पोरेट नेटवर्क पैकेज इंडेक्स को ही ब्लॉक करता है, तो इनमें से कोई भी रास्ता पैकेज नहीं ला सकता। अपनी IT टीम से `pypi.org` और `files.pythonhosted.org` को allowlist कराएँ, या पैकेज को किसी आंतरिक इंडेक्स पर मिरर कराएँ जिसे आप `pip install --index-url` से इस्तेमाल कर सकें।

> Windows उपयोगकर्ता: चरण-दर-चरण विवरण और proxy/antivirus नोट्स के लिए [Windows Installation Guide](../WINDOWS_INSTALL/) देखें।

### 3. अपने MCP क्लाइंट कॉन्फ़िग में सर्वर जोड़ें

अपने क्लाइंट की कॉन्फ़िग फ़ाइल में एक प्रविष्टि जोड़ें (किसी इंस्टॉलर कमांड की आवश्यकता नहीं)। **आपने चाहे जिस भी तरीके से इंस्टॉल किया हो, `env` ब्लॉक एक जैसा ही रहता है**: केवल `command`/`args` उस रास्ते के अनुसार बदलते हैं जो आपने ऊपर चुना:

| इंस्टॉल | `command` | `args` |
|---|---|---|
| uvx (डिफ़ॉल्ट) | `uvx` | `["--with","playwright","--from","mfa-servicenow-mcp","servicenow-mcp"]` |
| pip (uvx अवरुद्ध होने पर) | `python` | `["-m","servicenow_mcp"]` |

नीचे दिए गए सभी प्रति-क्लाइंट उदाहरण uvx वाला रूप दिखाते हैं। pip पर बस इन दो keys को बदल दें और बाकी सब वैसा ही रहने दें।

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

प्रति-क्लाइंट फ़ाइल पथ और प्रारूप (Codex TOML, आदि) नीचे दिए गए हैं; उसके बाद क्लाइंट को पुनः आरंभ करें।

### त्वरित परीक्षण

अपने क्लाइंट को कॉन्फ़िगर करने से पहले सत्यापित करें कि सर्वर शुरू होता है:

```bash
uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "browser" \
  --browser-headless "false"

# pip install: replace the first line with
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "browser" \
  --browser-headless "false"
```

यदि सर्वर शुरू होता है और लॉगिन के लिए एक ब्राउज़र विंडो खुलती है, तो आप नीचे अपने क्लाइंट को कॉन्फ़िगर करने के लिए तैयार हैं।

---

## Configuration Guide

> **`args` केवल पैकेज के लिए है**: instance URL, auth, credentials सब कुछ `env` (या `environment`) में जाता है। यह args को साफ़ रखता है और प्रति प्रोजेक्ट इंस्टेंस बदलना आसान बनाता है।

> **प्रोजेक्ट-लोकल अनुशंसित**: प्रोजेक्ट-स्कोप्ड कॉन्फ़िग का उपयोग करें ताकि प्रत्येक प्रोजेक्ट एक भिन्न ServiceNow इंस्टेंस से कनेक्ट हो सके।

नीचे जो कुछ है वह केवल `env` के भीतर बदलता है। `command`/`args` वैसे ही रहते हैं जैसे आपने [चरण 3](#3-अपने-mcp-क्लाइंट-कॉन्फ़िग-में-सर्वर-जोड़ें) में रखे थे, चाहे आपने कोई भी इंस्टॉल रास्ता चुना हो।

### Profiles: यहीं से शुरू करें

यदि आप एक से अधिक ServiceNow इंस्टेंस के साथ काम करते हैं, तो **हर इंस्टेंस के लिए अलग सर्वर चलाने के बजाय profiles कॉन्फ़िगर करें।** हर एनवायरनमेंट को एक alias दें और उनमें से सक्रिय वाला चुनें:

```json
      "env": {
        "MCP_TOOL_PACKAGE": "standard",
        "SERVICENOW_ACTIVE_INSTANCE": "dev",
        "SERVICENOW_INSTANCE_CONFIG": "{ \"dev\": { \"url\": \"https://acme-dev.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"test\": { \"url\": \"https://acme-test.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"prod\": { \"url\": \"https://acme-prod.service-now.com\", \"auth_type\": \"browser\" } }"
      }
```

यही एक ब्लॉक `SERVICENOW_INSTANCE_URL` की जगह ले लेता है, और इसी पर इस गाइड का बाक़ी हिस्सा टिका है:

- **production की सुरक्षा कुंजी छोड़ देने से होती है।** जिस alias में `allow_writes` नहीं है वह read-only है। ऊपर वाले `prod` में लिखा ही नहीं जा सकता: कोई भूला हुआ flag कभी production write चालू नहीं कर सकता।
- **बिना रीस्टार्ट किए दूसरे इंस्टेंस तक पहुँचें।** पढ़ने वाले टूल `instance` आर्ग्युमेंट लेते हैं: `dev` सक्रिय रहते हुए भी `sn_query(instance="prod", …)`।
- **एनवायरनमेंट की सीधी तुलना।** `compare_instances` एक ही रिकॉर्ड का अंतर दो alias के बीच दिखाता है; `list_instances` हर alias और उसका write flag बताता है।
- **एक ही सर्वर प्रोसेस।** हर इंस्टेंस के लिए अलग सर्वर चलाने की ज़रूरत नहीं। लॉगिन हर इंस्टेंस का अलग रहता है।
- **ग़ैर-सक्रिय इंस्टेंस में write गार्डेड होती है**, कभी चुपचाप नहीं। रूटिंग नियम, `confirm_instance` गेट और `${ENV}` सीक्रेट संदर्भों के लिए [मल्टी-इंस्टेंस मोड](#मल्टी-इंस्टेंस-मोड-तुलना--गार्डेड-सिंगल-कॉल-राइट्स) देखें।

### एकल इंस्टेंस

सिर्फ़ एक ही इंस्टेंस है? तो profiles को पूरी तरह छोड़ दें, क्योंकि दो वेरिएबल ही पूरा कॉन्फ़िगरेशन हैं:

```json
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser"
      }
```

यह रूप अब भी काम करता है और deprecated नहीं है; यह ऊपर वाले profile सेटअप का सबसे सरल रूप भर है।

### एक कनेक्शन या कई?

Profiles सभी इंस्टेंस को **एक ही** क्लाइंट कनेक्शन के पीछे रखते हैं, और लगभग सबको यही चाहिए। इसके बजाय यदि आपको क्लाइंट UI में दिखने में अलग-अलग कनेक्शन चाहिए (जैसे अलग `snow-dev` और `snow-prd` प्रविष्टि), तो [कई सर्वर प्रविष्टियों को नाम देना](#कई-सर्वर-प्रविष्टियों-को-नाम-देना---server-name) देखें। इसमें `compare_instances` और `allow_writes` गेट हाथ से निकल जाते हैं, इसलिए इसे केवल UI के अलगाव के लिए चुनें।

---

## Streamable HTTP

डिफ़ॉल्ट transport `stdio` है। रिमोट MCP क्लाइंट या स्थानीय HTTP ब्रिज के लिए, Streamable HTTP के साथ सर्वर शुरू करें:

```bash
servicenow-mcp --transport http --http-host 127.0.0.1 --http-port 8000
# pip install: python -m servicenow_mcp --transport http --http-host 127.0.0.1 --http-port 8000
```

MCP endpoint `http://127.0.0.1:8000/mcp` है; `/health` एक हल्की स्थिति प्रतिक्रिया लौटाता है। जब तक सर्वर विश्वसनीय नेटवर्क नियंत्रणों के पीछे न हो, डिफ़ॉल्ट loopback host को बनाए रखें।

---

## मल्टी-इंस्टेंस मोड (तुलना + गार्डेड सिंगल-कॉल राइट्स)

`SERVICENOW_INSTANCE_CONFIG` के साथ नामित इंस्टेंस (जैसे `dev` / `test` / `prod` aliases) कॉन्फ़िगर करें ताकि एक ही सत्र में आप वातावरणों के बीच तुलना भी कर सकें और किसी चुने हुए इंस्टेंस पर **deploy** भी, सक्रिय इंस्टेंस बदले या सर्वर पुनः आरंभ किए बिना। किसी एकल कॉल को `instance=<alias>` argument के साथ रूट करें:

- **केवल-पठन** कॉल स्वतंत्र रूप से रूट होती हैं: `instance=test` `test` को पढ़ता है जबकि `dev` सक्रिय रहता है।
- किसी non-active इंस्टेंस पर **writes** की अनुमति है लेकिन कभी चुपचाप नहीं। उस एक कॉल को *टार्गेट को नाम देकर उसे मंज़ूरी देनी* होती है: `instance=test confirm_instance=test confirm=approve`, और टार्गेट के पास `allow_writes=true` होना चाहिए। केवल वही एक write वहाँ रूट होती है; सक्रिय इंस्टेंस तुरंत बाद बहाल हो जाता है। टार्गेट/confirm बेमेल या read-only टार्गेट को एक स्पष्ट संदेश के साथ अस्वीकार कर दिया जाता है, इसलिए dev/test/prod का घालमेल गलत इंस्टेंस पर नहीं लग सकता।
- **write को टार्गेट पर सत्यापित किया जाता है।** परिणाम में `target_instance` और एक `landed` निर्णय echo होता है: टूल push किए गए fields को टार्गेट पर फिर से पढ़ता है और यदि सामग्री टिकी नहीं (जैसे कोई `sp_*` Service Portal field चुपचाप drop हो गया) तो `WRITE_NOT_LANDED` लौटाता है। "Success" का अर्थ है कि सामग्री इच्छित इंस्टेंस पर मौजूद होने की पुष्टि हुई, न कि केवल यह कि अनुरोध ने 200 लौटाया।
- `compare_instances` aliases के पार रिकॉर्ड्स की तुलना (read-only) करता है; `list_instances` कॉन्फ़िगर किए गए aliases और प्रत्येक का write flag रिपोर्ट करता है।
- `prod` को `allow_writes=false` पर रखें जब तक आप जानबूझकर production writes न करना चाहें। तब कोई भूला हुआ flag कभी उसे सक्षम नहीं कर सकता।

> **बहुत सारे** रिकॉर्ड्स को promote करने के लिए (विशेषकर Service Portal / scoped तालिकाएँ), प्रति-रिकॉर्ड cross-instance writes के बजाय एक Update Set को प्राथमिकता दें (source पर commit, target UI में retrieve + commit); यह उन per-table/SP ACLs को bypass करता है जिनसे single Table-API writes टकराती हैं।

```bash
SERVICENOW_ACTIVE_INSTANCE=dev
SERVICENOW_INSTANCE_CONFIG='{
  "dev":  { "url": "https://acme-dev.service-now.com",  "auth_type": "browser", "allow_writes": true },
  "test": { "url": "https://acme-test.service-now.com", "auth_type": "browser", "allow_writes": true },
  "prod": { "url": "https://acme-prod.service-now.com", "auth_type": "browser", "allow_writes": false }
}'
```

प्रति-इंस्टेंस credentials, MCP क्लाइंट `env` ब्लॉक में (प्रत्येक alias अपना स्वयं का `username` / `password` / `auth_type` / `api_key` रख सकता है; `${ENV}` secrets को JSON से बाहर रखता है; एकल-इंस्टेंस `SERVICENOW_INSTANCE_URL` रूप अभी भी एक fallback के रूप में काम करता है):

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

उदाहरण तुलना:

```json
{
  "source": "dev",
  "target": "test",
  "table": "sys_script_include",
  "key_field": "api_name",
  "fields": "api_name,name,active,script",
  "query": "sys_scope.scope=x_company_app"
}
```

किसी non-active इंस्टेंस पर एकल write के लिए, ऊपर दी गई guarded `instance=<alias> confirm_instance=<alias> confirm=approve` routing का उपयोग करें। **कई** records को promote करने के लिए, per-record cross-instance writes के बजाय Update Set को प्राथमिकता दें।

---

## कई सर्वर प्रविष्टियों को नाम देना (`--server-name`)

यह ऊपर बताए गए मल्टी-इंस्टेंस मोड से अलग topology है। मल्टी-इंस्टेंस = **एक** कनेक्शन जो कई इंस्टेंस तक पहुँच सकता है। यह अनुभाग = **कई अलग-अलग** कनेक्शन, प्रति इंस्टेंस एक प्रोसेस, और हर एक अपने ही इंस्टेंस से बंधा हुआ। यह तभी सार्थक है जब आप dev/stg/prd को क्लाइंट UI में स्पष्ट रूप से अलग-अलग देखना चाहते हों।

पेच यह है: हर प्रविष्टि डिफ़ॉल्ट रूप से खुद को `ServiceNow` बताती है, इसलिए क्लाइंट उन्हें load order से अलग करता है: `mcp_servicenow`, `mcp_servicenow2`, `mcp_servicenow3`। यह क्रमांकन पुनः आरंभ के बीच बदल सकता है, जिससे **यह भरोसे लायक नहीं रहता कि कौन-सा कनेक्शन production है।** हर एक को `--server-name` से नाम दें:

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

इसके बाद टूल नाम `mcp_snow-dev_*` / `mcp_snow-prd_*` पर स्थिर हो जाते हैं। `SERVICENOW_MCP_SERVER_NAME` env var के रूप में यही काम करता है, और दोनों सेट होने पर flag जीतता है। सेट न करने पर नाम `ServiceNow` ही रहता है, इसलिए मौजूदा कॉन्फ़िग पहले की तरह काम करते रहते हैं।

**जहाँ संभव हो, profiles को प्राथमिकता दें।** एक ही कनेक्शन के भीतर इंस्टेंस बदलते रहने के लिए [मल्टी-इंस्टेंस मोड](#मल्टी-इंस्टेंस-मोड-तुलना--गार्डेड-सिंगल-कॉल-राइट्स) ही अनुशंसित तरीका है: केवल वही आपको `compare_instances` और प्रति-alias `allow_writes` गेट देता है। अलग-अलग प्रोसेस को इनमें से कुछ नहीं मिलता: हर प्रोसेस केवल अपने इंस्टेंस को जानती है, और आपके तथा किसी production write के बीच केवल tool package ही खड़ा रहता है।

---

## Claude Desktop

| स्कोप | पथ |
|-------|------|
| Global | `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) |
| Global | `%APPDATA%\Claude\claude_desktop_config.json` (Windows) |

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser",
        "SERVICENOW_BROWSER_HEADLESS": "false",
        "SERVICENOW_USERNAME": "your-username",
        "SERVICENOW_PASSWORD": "your-password",
        "MCP_TOOL_PACKAGE": "standard"
      }
    }
  }
}
```

> Claude Desktop प्रोजेक्ट-लोकल कॉन्फ़िग का समर्थन नहीं करता। प्रति-प्रोजेक्ट सेटअप के लिए Claude Code का उपयोग करें।

---

## Claude Code

| स्कोप | पथ |
|-------|------|
| Global | `~/.claude.json` |
| Project | प्रोजेक्ट रूट में `.mcp.json` |

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser",
        "SERVICENOW_BROWSER_HEADLESS": "false",
        "SERVICENOW_USERNAME": "your-username",
        "SERVICENOW_PASSWORD": "your-password",
        "MCP_TOOL_PACKAGE": "standard"
      }
    }
  }
}
```

---

## Zed

| स्कोप | पथ |
|-------|------|
| Global | `~/.config/zed/settings.json` |

Zed में **Settings** > **MCP Servers** के माध्यम से जोड़ें:

```json
{
  "servicenow": {
    "command": "uvx",
    "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
    "env": {
      "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
      "SERVICENOW_AUTH_TYPE": "browser",
      "SERVICENOW_BROWSER_HEADLESS": "false",
      "SERVICENOW_USERNAME": "your-username",
      "SERVICENOW_PASSWORD": "your-password",
      "MCP_TOOL_PACKAGE": "standard"
    }
  }
}
```

---

## OpenAI Codex (CLI & App)

दोनों **Codex CLI** (`codex` कमांड) और **Codex App** (chatgpt.com/codex) एक ही `config.toml` से पढ़ते हैं।

| स्कोप | पथ | टिप्पणी |
|-------|------|------|
| Global | `~/.codex/config.toml` | सभी प्रोजेक्ट्स में साझा |
| Project | `.codex/config.toml` | global को ओवरराइड करता है (केवल विश्वसनीय प्रोजेक्ट्स) |

```toml
[mcp_servers.servicenow]
command = "uvx"
args = ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"]
enabled = true

[mcp_servers.servicenow.env]
SERVICENOW_INSTANCE_URL = "https://your-instance.service-now.com"
SERVICENOW_AUTH_TYPE = "browser"
SERVICENOW_BROWSER_HEADLESS = "false"
SERVICENOW_USERNAME = "your-username"
SERVICENOW_PASSWORD = "your-password"
MCP_TOOL_PACKAGE = "standard"
# लॉगिन अलग-अलग होस्ट के बीच अपने आप साझा होता है (~/.mfa_servicenow_mcp में इंस्टेंस
# और यूज़र के अनुसार अलग)। SERVICENOW_BROWSER_USER_DATA_DIR तभी सेट करें जब किसी
# sandbox वाले होस्ट ने HOME बदल दिया हो। उस फ़ोल्डर में भी हर इंस्टेंस
# और यूज़र की प्रोफ़ाइल अलग रहती है।
```

---

## OpenCode

| स्कोप | पथ |
|-------|------|
| Project | प्रोजेक्ट रूट में `opencode.json` |

> OpenCode `environment` का उपयोग करता है (`env` का नहीं)।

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
        "SERVICENOW_AUTH_TYPE": "browser",
        "SERVICENOW_BROWSER_HEADLESS": "false",
        "SERVICENOW_USERNAME": "your-username",
        "SERVICENOW_PASSWORD": "your-password",
        "MCP_TOOL_PACKAGE": "standard"
      }
    }
  }
}
```

---

## AntiGravity

| स्कोप | पथ |
|-------|------|
| Global | `~/.gemini/antigravity/mcp_config.json` (macOS/Linux) |
| Global | `%USERPROFILE%\.gemini\antigravity\mcp_config.json` (Windows) |

> एजेंट पैनल के माध्यम से संपादित करें: **...** > **Manage MCP Servers** > **View raw config**। सहेजने के बाद **Refresh** पर क्लिक करें।

```json
{
  "mcpServers": {
    "servicenow": {
      "command": "uvx",
      "args": ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"],
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser",
        "SERVICENOW_BROWSER_HEADLESS": "false",
        "SERVICENOW_USERNAME": "your-username",
        "SERVICENOW_PASSWORD": "your-password",
        "MCP_TOOL_PACKAGE": "standard"
      }
    }
  }
}
```

---

## Docker (केवल API Key)

> Browser auth (MFA/SSO) के लिए एक GUI ब्राउज़र की आवश्यकता होती है और यह कंटेनरों के अंदर काम नहीं करता।

```bash
docker run -it --rm \
  -e SERVICENOW_INSTANCE_URL=https://your-instance.service-now.com \
  -e SERVICENOW_AUTH_TYPE=api_key \
  -e SERVICENOW_API_KEY=your-api-key \
  -e MCP_TOOL_PACKAGE=standard \
  ghcr.io/jshsakura/mfa-servicenow-mcp:latest
```
