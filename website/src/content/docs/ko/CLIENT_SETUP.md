---
title: "MCP 클라이언트 설정"
description: "MCP client configuration for Claude, Cursor, Zed, Codex, OpenCode, and more."
slug: ko/CLIENT_SETUP
---

각 MCP 클라이언트별 상세 설정 가이드입니다. 모든 클라이언트는 동일한 MCP 서버를 사용하며, 설정 형식만 다릅니다.

> **여기서 시작하세요:** 모든 플랫폼에서 기본 설치는 `uvx`입니다. `uvx`가 아예 실행되지 않는다면 `pip`으로 넘어가세요. 대개 Windows Smart App Control이 원인입니다. 설치 경로는 이 두 가지입니다.

---

## 시작하기 전에

기본 설치 방법은 `uvx`이며, macOS, Linux, Windows에서 설치와 MCP 설정 순서가 모두 같습니다.

### 1. uv 설치

**macOS / Linux:**

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**Windows PowerShell:**

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

### 2. 서버 내려받기 + Chromium 설치

```bash
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version  # 서버 내려받기 + 확인
uvx --with playwright playwright install chromium                                   # MFA/SSO 로그인용 Chromium
```

첫 번째 명령은 클라이언트가 쓰는 것과 같은 `--with playwright` 환경에 서버를 미리 내려받고 정상인지 확인합니다. 그래서 클라이언트에서 처음 시작할 때 기다리지 않아도 됩니다. 두 번째 명령은 Chromium을 내려받습니다. 같은 버전이 이미 있으면 다시 받지 않습니다.

**Edge나 Chrome이 설치되어 있으면 Chromium 설치 명령은 건너뛰어도 됩니다.** 서버가 그 브라우저를 전용 프로필로 엽니다. 나중에 Chromium을 내려받으면 Chromium을 쓰게 되므로 한 번 더 로그인해야 합니다.

#### uvx가 막힐 때: `pip`

Windows Smart App Control은 `uvx` 실행 자체를 막습니다: uvx는 실행할 때마다 서명 없는 임시 실행 파일을 만드는데, SAC가 이 파일을 차단합니다. Windows 업데이트 직후부터 uvx가 실행되지 않는다면 대부분 이 문제입니다. 대신 pip으로 설치하세요:

```powershell
pip install mfa-servicenow-mcp playwright
python -m playwright install chromium
```

[python.org 인스톨러](https://www.python.org/downloads/)로 설치한 Python(3.10 이상)은 서명되어 있어 SAC가 차단하지 않습니다. 서버는 `python -m servicenow_mcp`로 실행하세요. `servicenow-mcp` 콘솔 스크립트는 **쓰지 마세요**. pip이 만드는 서명 없는 `.exe` 파일이라서 이것도 SAC가 차단합니다.

> macOS나 Linux에서 pip을 쓸 때 주의할 점은 하나입니다. Homebrew나 배포판 기본 Python은 [PEP 668](https://peps.python.org/pep-0668/) 때문에 전역 설치를 거부합니다(`externally-managed-environment`). python.org 설치 프로그램으로 Python을 설치하거나 uvx를 그대로 사용하세요.

**PyPI 자체가 막혀 있다면**(사내망이 패키지 인덱스를 차단하는 경우) uvx든 pip이든 패키지를 받아올 방법이 없습니다. IT 부서에 `pypi.org`와 `files.pythonhosted.org` 허용을 요청하거나, 사내 인덱스에 미러링한 뒤 `pip install --index-url`로 설치하세요.

> Windows의 단계별 설치 방법과 주의할 점은 [Windows 설치 가이드](../WINDOWS_INSTALL/)를 참고하세요.

### 3. MCP 클라이언트 설정에 서버 추가

클라이언트 설정 파일에 서버 항목을 추가하세요. **어떤 방식으로 설치했든 `env` 블록은 동일합니다.** 설치 방식에 따라 `command`와 `args`만 달라집니다:

| 설치 방식 | `command` | `args` |
|---|---|---|
| uvx (기본) | `uvx` | `["--with","playwright","--from","mfa-servicenow-mcp","servicenow-mcp"]` |
| pip (uvx 차단 시) | `python` | `["-m","servicenow_mcp"]` |

아래 클라이언트별 예시는 전부 uvx 형태입니다. pip으로 설치했다면 이 두 키만 바꾸고 나머지는 그대로 두세요.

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

클라이언트별 경로·형식(Codex TOML 등)은 아래에 있습니다. 추가 후 클라이언트를 재시작하세요.

### 동작 확인

클라이언트 설정 전에 서버가 정상 작동하는지 먼저 확인하세요:

```bash
uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "browser" \
  --browser-headless "false"

# pip 설치: 첫 줄을 아래로 교체
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "browser" \
  --browser-headless "false"
```

서버가 시작되고 로그인용 브라우저 창이 열리면, 아래 클라이언트 설정으로 넘어갈 준비가 된 것입니다.

---

## 설정 가이드

> **`args`는 패키지 실행에만 사용합니다**. 인스턴스 URL, 인증 방식, 자격 증명은 모두 `env`(또는 `environment`)에 넣으세요. 이렇게 하면 프로젝트별로 다른 인스턴스에 쉽게 연결할 수 있습니다.

> **프로젝트 로컬 설정을 권장합니다**: 프로젝트 단위로 설정하면 각 프로젝트가 서로 다른 ServiceNow 인스턴스에 연결할 수 있습니다.

아래에서 설명하는 설정은 모두 `env` 안에 넣습니다. `command`/`args`는 [3단계](#3-mcp-클라이언트-설정에-서버-추가)에서 넣은 그대로 두면 됩니다. 어떤 설치 경로를 택했든 마찬가지입니다.

### 프로파일: 여기서 시작하세요

ServiceNow 인스턴스를 두 개 이상 다룬다면, **인스턴스마다 서버를 따로 띄우지 말고 프로파일을 설정하세요.** 환경마다 별칭(alias)을 붙이고, 평소에 쓸 인스턴스 하나를 활성(active) 인스턴스로 지정하면 됩니다:

```json
      "env": {
        "MCP_TOOL_PACKAGE": "standard",
        "SERVICENOW_ACTIVE_INSTANCE": "dev",
        "SERVICENOW_INSTANCE_CONFIG": "{ \"dev\": { \"url\": \"https://acme-dev.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"test\": { \"url\": \"https://acme-test.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"prod\": { \"url\": \"https://acme-prod.service-now.com\", \"auth_type\": \"browser\" } }"
      }
```

이 설정은 `SERVICENOW_INSTANCE_URL`을 대신하며, 다음과 같은 장점이 있습니다:

- **`allow_writes`를 적지 않으면 읽기 전용입니다.** 위의 `prod`에는 기본적으로 쓸 수 없습니다. 그래서 설정을 빠뜨려도 운영 인스턴스에 쓰기 권한이 생기지 않습니다.
- **재시작 없이 다른 인스턴스에 접근합니다.** 읽기 도구는 `instance` 인자를 받습니다: `dev`를 active로 둔 채 `sn_query(instance="prod", …)`.
- **환경 간 차이를 바로 비교합니다.** `compare_instances`는 같은 레코드를 두 alias에서 비교하고, `list_instances`는 모든 alias와 쓰기 허용 여부를 보여 줍니다.
- **서버 프로세스를 하나만 띄웁니다.** 인스턴스마다 서버를 따로 실행하지 않아도 됩니다. 로그인은 인스턴스마다 따로 합니다.
- **활성 인스턴스가 아닌 곳에 쓰려면 따로 승인해야 합니다.** 호출 대상을 정하는 규칙, `confirm_instance` 승인, 비밀번호를 `${ENV}`로 참조하는 방법은 [멀티 인스턴스 모드](#멀티-인스턴스-모드-비교--가드된-단일-호출-쓰기)를 참고하세요.

### 단일 인스턴스

인스턴스가 하나뿐이라면 프로파일은 건너뛰세요. 변수 두 개가 설정의 전부입니다:

```json
      "env": {
        "SERVICENOW_INSTANCE_URL": "https://your-instance.service-now.com",
        "SERVICENOW_AUTH_TYPE": "browser"
      }
```

이 방식도 계속 지원합니다.

### 연결을 하나로 쓸지, 여러 개로 나눌지

프로파일을 쓰면 클라이언트 연결 **하나로** 모든 인스턴스를 사용합니다. 대부분은 이 방식이 편합니다. 클라이언트 화면에서 `snow-dev`와 `snow-prd`처럼 연결을 따로 보고 싶다면 [서버 엔트리 여러 개에 이름 붙이기](#서버-엔트리-여러-개에-이름-붙이기---server-name)를 보세요. 이 방식에서는 `compare_instances`와 인스턴스별 `allow_writes` 설정을 쓸 수 없으므로, 화면에서 꼭 구분해야 할 때만 선택하세요.

---

## Streamable HTTP

기본 전송 방식은 `stdio`입니다. 원격 MCP 클라이언트나 로컬 HTTP 브리지를 쓴다면 Streamable HTTP로 실행할 수 있습니다.

```bash
servicenow-mcp --transport http --http-host 127.0.0.1 --http-port 8000
# pip 설치: python -m servicenow_mcp --transport http --http-host 127.0.0.1 --http-port 8000
```

MCP 엔드포인트는 `http://127.0.0.1:8000/mcp`이고, `/health`는 가벼운 상태 응답을 반환합니다. 신뢰할 수 있는 네트워크 안에서 접근을 통제하는 경우가 아니라면 기본 호스트(`127.0.0.1`)를 그대로 두세요.

---

## 멀티 인스턴스 모드 (비교 + 가드된 단일 호출 쓰기)

`SERVICENOW_INSTANCE_CONFIG`로 named instance(예: `dev` / `test` / `prod` alias)를 설정하면, 한 세션에서 환경 간 비교도 하고 **원하는 인스턴스로 배포**도 할 수 있습니다. active 인스턴스를 바꾸거나 서버를 재시작할 필요가 없습니다. 단일 호출에 `instance=<alias>` 인자를 넘겨 라우팅합니다.

- **읽기 전용** 호출은 자유롭게 라우팅됩니다: `instance=test`면 active가 `dev`여도 `test`를 읽습니다.
- **활성 인스턴스가 아닌 곳에 쓰려면** 호출할 때마다 *대상을 지정하고 승인*해야 합니다(`instance=test confirm_instance=test confirm=approve`). 대상 인스턴스에도 `allow_writes=true`가 설정되어 있어야 합니다. 그 호출 한 번만 대상 인스턴스로 가고, 활성 인스턴스는 바뀌지 않습니다. 대상과 `confirm_instance`가 다르거나 대상이 읽기 전용이면 이유를 알리고 거부합니다.
- **쓴 내용을 대상 인스턴스에서 다시 확인합니다.** 결과에 `target_instance`와 `landed`가 함께 나옵니다. 쓴 필드를 다시 읽었을 때 내용이 반영되어 있지 않으면 `WRITE_NOT_LANDED`를 반환합니다. 예를 들어 Service Portal의 `sp_*` 필드는 오류 없이 저장되지 않는 경우가 있습니다.
- `compare_instances`는 여러 인스턴스의 레코드를 읽기 전용으로 비교하고, `list_instances`는 설정된 alias와 쓰기 허용 여부를 보여 줍니다.
- 운영 인스턴스에 꼭 써야 하는 경우가 아니라면 `prod`는 `allow_writes=false`로 두세요.

> **여러** 레코드를 다른 인스턴스로 옮길 때는 한 건씩 쓰지 말고 Update Set을 사용하세요. 특히 Service Portal이나 스코프 앱 테이블은 Table API로 한 건씩 쓰면 테이블별 ACL에 막힐 수 있습니다. 원본 인스턴스에서 Update Set을 완료하고, 대상 인스턴스 화면에서 가져와(retrieve) 커밋하면 됩니다.

```bash
SERVICENOW_ACTIVE_INSTANCE=dev
SERVICENOW_INSTANCE_CONFIG='{
  "dev":  { "url": "https://acme-dev.service-now.com",  "auth_type": "browser", "allow_writes": true },
  "test": { "url": "https://acme-test.service-now.com", "auth_type": "browser", "allow_writes": true },
  "prod": { "url": "https://acme-prod.service-now.com", "auth_type": "browser", "allow_writes": false }
}'
```

로그인 정보는 MCP 클라이언트의 `env` 블록에서 인스턴스마다 따로 지정할 수 있습니다. alias마다 `username`, `password`, `auth_type`, `api_key`를 적으면 됩니다. 비밀번호를 JSON에 직접 적지 않으려면 `${ENV}`로 환경변수를 참조하세요:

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

비교 예시:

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

활성 인스턴스가 아닌 곳에 한 건을 쓸 때는 위에서 설명한 대로 `instance=<alias> confirm_instance=<alias> confirm=approve`를 지정하세요. **여러** 레코드를 옮길 때는 Update Set을 권장합니다.

---

## 서버 엔트리 여러 개에 이름 붙이기 (`--server-name`)

멀티 인스턴스 모드는 연결 **하나로** 여러 인스턴스를 사용하지만, 이 방식은 **연결을 여러 개** 만듭니다. 인스턴스마다 서버 프로세스를 하나씩 실행하고, 각 프로세스는 자기 인스턴스만 사용합니다. 클라이언트 화면에서 dev, stg, prd를 확실히 구분하고 싶을 때 사용하세요.

이름을 지정하지 않으면 모든 서버가 `ServiceNow`라는 같은 이름을 쓰므로, 클라이언트가 불러온 순서대로 번호를 붙입니다: `mcp_servicenow`, `mcp_servicenow2`, `mcp_servicenow3`. 이 번호는 재시작할 때마다 바뀔 수 있으므로 **번호만 보고 어느 연결이 운영인지 판단하면 안 됩니다.** `--server-name`으로 각각 이름을 지정하세요:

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

그러면 도구 이름이 `mcp_snow-dev_*` / `mcp_snow-prd_*`로 고정됩니다. 환경변수 `SERVICENOW_MCP_SERVER_NAME`도 같은 역할을 하며, 둘 다 설정되면 플래그가 우선합니다. 아무것도 지정하지 않으면 이름은 `ServiceNow` 그대로라 기존 설정은 계속 동작합니다.

**가능하면 프로파일 방식을 쓰세요.** 여러 인스턴스를 함께 쓴다면 [멀티 인스턴스 모드](#멀티-인스턴스-모드-비교--가드된-단일-호출-쓰기)를 권장합니다. `compare_instances`와 alias별 `allow_writes` 설정은 이 모드에서만 쓸 수 있습니다. 프로세스를 나누면 각 프로세스는 자기 인스턴스만 알기 때문에, 운영 인스턴스 쓰기는 도구 패키지를 읽기 전용으로 골라서 막아야 합니다.

---

## Claude Desktop

| 범위 | 경로 |
|------|------|
| 전역 | `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) |
| 전역 | `%APPDATA%\Claude\claude_desktop_config.json` (Windows) |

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

> Claude Desktop은 프로젝트 로컬 설정을 지원하지 않습니다. 프로젝트별 설정이 필요하면 Claude Code를 사용하세요.

---

## Claude Code

| 범위 | 경로 |
|------|------|
| 전역 | `~/.claude.json` |
| 프로젝트 | 프로젝트 루트의 `.mcp.json` |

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

| 범위 | 경로 |
|------|------|
| 전역 | `~/.config/zed/settings.json` |

Zed에서 **Settings** > **MCP Servers**로 추가하세요:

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

**Codex CLI**(`codex` 명령어)와 **Codex App**(chatgpt.com/codex) 모두 동일한 `config.toml`을 사용합니다.

| 범위 | 경로 | 비고 |
|------|------|------|
| 전역 | `~/.codex/config.toml` | 모든 프로젝트에 공통 적용 |
| 프로젝트 | `.codex/config.toml` | 전역 설정을 덮어씀 (신뢰하는 프로젝트만) |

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
# 로그인은 여러 호스트가 자동으로 공유합니다(~/.mfa_servicenow_mcp 아래에 인스턴스와 사용자별로 저장).
# 샌드박스 호스트가 HOME을 바꾼 경우에만 SERVICENOW_BROWSER_USER_DATA_DIR을 설정하세요.
# 이 폴더 안에서도 프로필은 인스턴스와 사용자별로 나뉩니다.
```

---

## OpenCode

| 범위 | 경로 |
|------|------|
| 프로젝트 | 프로젝트 루트의 `opencode.json` |

> OpenCode는 `env` 대신 `environment`를 사용합니다.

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

| 범위 | 경로 |
|------|------|
| 전역 | `~/.gemini/antigravity/mcp_config.json` (macOS/Linux) |
| 전역 | `%USERPROFILE%\.gemini\antigravity\mcp_config.json` (Windows) |

> 에이전트 패널에서도 수정할 수 있습니다: **...** > **Manage MCP Servers** > **View raw config**. 저장 후 **Refresh**를 클릭하세요.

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

## Docker (API Key만 지원)

> 브라우저 인증(MFA/SSO)은 GUI 브라우저가 필요하여 컨테이너 환경에서는 동작하지 않습니다.

```bash
docker run -it --rm \
  -e SERVICENOW_INSTANCE_URL=https://your-instance.service-now.com \
  -e SERVICENOW_AUTH_TYPE=api_key \
  -e SERVICENOW_API_KEY=your-api-key \
  -e MCP_TOOL_PACKAGE=standard \
  ghcr.io/jshsakura/mfa-servicenow-mcp:latest
```
