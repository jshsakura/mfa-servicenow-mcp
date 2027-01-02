# MFA ServiceNow MCP

🌐 [English](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.md) | 🇰🇷 [한국어](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.ko.md) | 🇯🇵 [日本語](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.ja.md) | 🇮🇳 [हिन्दी](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.hi.md) | 🇨🇳 [简体中文](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.zh.md) | 🇪🇸 [Español](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.es.md) | 🚀 [**GitHub Pages**](https://jshsakura.github.io/mfa-servicenow-mcp/)

MFA 환경을 먼저 고려해 만든 ServiceNow MCP 서버입니다. 실제 브라우저(Playwright)로 로그인하므로 Okta, Entra ID, SAML을 비롯한 MFA/SSO 환경에서 그대로 사용할 수 있습니다. 보안 정책 때문에 API Key를 발급받기 어려운 곳에서도 업무를 이어 갈 수 있게 하려고 만들었습니다. 화면이 없는 서버나 Docker 환경을 위해 API Key 인증도 지원합니다.

[![PyPI version](https://img.shields.io/pypi/v/mfa-servicenow-mcp.svg)](https://pypi.org/project/mfa-servicenow-mcp/)
[![Python Version](https://img.shields.io/pypi/pyversions/mfa-servicenow-mcp)](https://pypi.org/project/mfa-servicenow-mcp/)
[![CI](https://github.com/jshsakura/mfa-servicenow-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/jshsakura/mfa-servicenow-mcp/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-mfa--servicenow--mcp-blue?logo=docker)](https://ghcr.io/jshsakura/mfa-servicenow-mcp)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

> [!WARNING]
> **개인용으로 만든 도구이며, 사용에 따른 책임은 사용자에게 있습니다.** 제작자의 작업 방식에 맞추어 만들었습니다. 읽기 전용 기본값, 쓰기 가드, dry-run 미리보기, 모든 쓰기에 필요한 `confirm='approve'` 승인으로 위험을 줄이고 있지만, 변경은 **실제 ServiceNow 인스턴스에 바로 반영**됩니다. 잘못 사용하면 되돌리기 어려운 변경이 생길 수 있으므로, 쓰기를 승인하기 전에 도구가 무엇을 바꾸는지 직접 확인하세요. 어떠한 보증도 없이 "있는 그대로" 제공합니다(Apache-2.0, [LICENSE](LICENSE)).

---

## 목차

- [주요 특징](#주요-특징)
- [설치](#설치)
- [MCP 클라이언트 설정](#mcp-클라이언트-설정)
- [인증 방법](#인증-방법)
- [도구 패키지](#도구-패키지)
- [CLI 옵션](#cli-옵션)
- [최신 버전 유지](#최신-버전-유지)
- [보안 정책](#보안-정책)
- [성능 최적화](#성능-최적화)
- [로컬 소스 검수](#로컬-소스-검수)
- [스킬](#스킬)
- [Docker](#docker)
- [개발용 설치](#개발용-설치)
- [상세 문서](#상세-문서)
- [관련 프로젝트 및 참고](#관련-프로젝트-및-참고)
- [라이선스](#라이선스)

---

## 설치

**설치**한 다음 **MCP 클라이언트 설정 파일에 서버를 추가**하면 됩니다. 별도의 설치 명령이나 클라이언트별 플래그는 필요하지 않습니다.

### 1. 설치

기본 방법은 **`uvx`** 입니다. 따로 설치하지 않아도 바로 실행되며, 대부분은 이 방법이면 충분합니다.

```bash
# macOS/Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version  # 서버를 내려받고 확인
uvx --with playwright playwright install chromium                                   # MFA/SSO 로그인용 Chromium
```

**Edge나 Chrome이 설치되어 있으면 Chromium 설치 명령은 건너뛰어도 됩니다.** 서버가 그 브라우저를 전용 프로필로 엽니다. 나중에 Chromium을 내려받으면 Chromium을 쓰게 되므로 한 번 더 로그인해야 합니다.

**업데이트할 때:** uvx는 마지막으로 받은 버전을 저장해 두고 계속 사용합니다. 새 버전을 받으려면 `--refresh`를 붙여 실행하세요.

```bash
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
uvx --with playwright playwright install chromium     # Playwright 버전이 바뀌면 맞는 Chromium도 다시 받아야 합니다
```

#### uvx를 실행할 수 없다면: `pip`

Windows의 Smart App Control(SAC)이 켜져 있으면 uvx가 실행되지 않습니다. uvx는 실행할 때마다 서명되지 않은 임시 실행 파일을 만드는데, SAC가 이를 차단하기 때문입니다. Windows를 업데이트한 뒤 갑자기 실행되지 않는다면 대부분 이 문제입니다. 이때는 pip으로 설치하세요.

```powershell
pip install mfa-servicenow-mcp playwright
python -m playwright install chromium
```

**업데이트할 때:**

```powershell
pip install --upgrade mfa-servicenow-mcp playwright
python -m playwright install chromium
```

[python.org 설치 프로그램](https://www.python.org/downloads/)으로 설치한 Python(3.10 이상)은 서명되어 있어 SAC에 막히지 않습니다. 실행할 때는 `servicenow-mcp` 대신 `python -m servicenow_mcp`를 사용하세요. `servicenow-mcp`는 pip이 만든 서명되지 않은 `.exe` 파일이라 역시 차단됩니다.

> macOS와 Linux에서는 Homebrew나 배포판의 Python이 [PEP 668](https://peps.python.org/pep-0668/)에 따라 전역 설치를 막습니다(`externally-managed-environment`). python.org 설치 프로그램으로 설치한 Python을 사용하거나 uvx를 그대로 사용하세요.

Chromium은 **미리** 설치해 두는 것이 좋습니다. 약 150 MB를 내려받아야 하므로, 설치하지 않은 상태로 시작하면 다운로드가 끝날 때까지 로그인할 수 없습니다.

> **메뉴를 따라 설치하기.** `servicenow-mcp setup`(pip은 `python -m servicenow_mcp setup`)을 플래그 없이 실행하면 번호를 고르는 메뉴가 나옵니다. 영어와 한국어를 지원하고 시스템 언어에 맞추어 표시하며, `SERVICENOW_MCP_LANG=ko|en`으로 직접 정할 수도 있습니다.

### 2. MCP 클라이언트 설정

사용하는 클라이언트의 설정 파일에 서버를 추가하세요. **`env` 블록은 설치 방법과 관계없이 같고**, `command`와 `args`만 위에서 고른 방법에 맞추면 됩니다.

| 설치 | `command` | `args` |
|---|---|---|
| uvx (기본) | `uvx` | `["--with","playwright","--from","mfa-servicenow-mcp","servicenow-mcp"]` |
| pip | `python` | `["-m","servicenow_mcp"]` |

필수 환경변수는 두 개뿐입니다. `MCP_TOOL_PACKAGE`의 기본값은 `standard`이므로 다른 패키지가 필요할 때만 적으세요.

#### 단일 인스턴스

인스턴스를 하나만 사용한다면 아래 설정으로 충분합니다.

**Claude Code**: `.mcp.json` (프로젝트 루트) / `~/.claude.json` (전역):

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

pip으로 설치했다면 `command`와 `args`만 다음과 같이 바꾸세요. 나머지는 같습니다.

```json
      "command": "python",
      "args": ["-m", "servicenow_mcp"],
```

**Codex**: `.codex/config.toml` (프로젝트) / `~/.codex/config.toml` (전역):

```toml
[mcp_servers.servicenow]
command = "uvx"
args = ["--with", "playwright", "--from", "mfa-servicenow-mcp", "servicenow-mcp"]
# pip: command = "python"  /  args = ["-m", "servicenow_mcp"]

[mcp_servers.servicenow.env]
SERVICENOW_INSTANCE_URL = "https://your-instance.service-now.com"
SERVICENOW_AUTH_TYPE = "browser"
```

**OpenCode**: `opencode.json` (프로젝트 루트):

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

Cursor, VS Code, Antigravity, Zed 등 다른 클라이언트의 설정과 전체 환경변수(인증 방식, 도구 패키지)는 [MCP 클라이언트 설정](#mcp-클라이언트-설정)을 참고하세요.

설정을 마쳤으면 클라이언트를 다시 시작하세요. 브라우저 로그인이 필요한 도구를 처음 호출하면 Okta, Entra ID, SAML, MFA 로그인 창이 열립니다. 세션이 유지되므로 매번 다시 로그인하지 않아도 됩니다.

#### 멀티 인스턴스 (dev / test / prod)

dev / test / prod를 함께 사용하더라도 **서버를 여러 개 실행할 필요가 없습니다.** `env`만 바꾸면 연결 하나로 모두 다룰 수 있습니다.

```json
      "env": {
        "SERVICENOW_ACTIVE_INSTANCE": "dev",
        "SERVICENOW_INSTANCE_CONFIG": "{ \"dev\": { \"url\": \"https://acme-dev.service-now.com\", \"auth_type\": \"browser\", \"allow_writes\": true }, \"prod\": { \"url\": \"https://acme.service-now.com\", \"auth_type\": \"browser\" } }"
      }
```

`SERVICENOW_INSTANCE_URL` 대신 alias 목록을 적는 것만 다르고, `command`와 `args`는 그대로입니다. 이렇게 설정하면 다음과 같은 이점이 있습니다.

- **운영 인스턴스를 기본으로 보호합니다.** `allow_writes`를 적지 않은 alias는 읽기 전용입니다. 위 예시의 `prod`에는 쓸 수 없습니다.
- **다시 시작하지 않고 다른 인스턴스를 조회합니다.** `sn_query(instance="prod", ...)`처럼 읽기 도구에 `instance`를 넘기면 됩니다.
- **인스턴스를 서로 비교합니다.** `compare_instances`로 dev와 prod의 같은 컴포넌트를 나란히 비교할 수 있습니다.

쓰기 대상 지정, 승인 절차, `${ENV}` 참조를 포함한 전체 규칙은 [프로필과 멀티 프로세스](#프로필과-멀티-프로세스)에 있습니다. 클라이언트 화면에서 연결을 따로 보고 싶을 때만 그 절의 **B. 멀티 프로세스**를 사용하세요.

> 설치를 AI에게 맡기려면 Claude Code, Cursor, Codex 등에 아래 문장을 붙여 넣으세요.
> `Install and configure mfa-servicenow-mcp following https://raw.githubusercontent.com/jshsakura/mfa-servicenow-mcp/main/docs/llm-setup.md`

### 사내망에서 설치가 막힌다면

TLS 검사 프록시(Zscaler 등)를 사용하거나 PyPI가 차단된 환경은 [설치 (사내망 / 오프라인)](#설치-사내망--오프라인)을 참고하세요.

---

## 주요 특징

- **브라우저 인증**: Okta, Entra ID, SAML 등 MFA/SSO 환경에서 로그인합니다. "Login with SSO" 페이지를 사용하는 인스턴스도 지원합니다([SSO 페이지로 로그인](#sso-페이지로-로그인-auth_type-sso))
- **4가지 인증 방식**: Browser, Basic, OAuth, API Key
- **등록 도구 83개**: **패키지 프로필 6개**와 도구를 모두 끄는 `none` 가운데 고릅니다. 최소한의 읽기 전용 구성부터 여러 영역의 생성·수정·삭제까지 범위를 정할 수 있습니다
- **10개 워크플로우 스킬**: 승인 절차, 서브에이전트 위임, 검증된 작업 순서를 담고 있습니다
- **Streamable HTTP**: 기본은 stdio이며, HTTP를 지원하는 클라이언트에는 `/mcp` 엔드포인트를 제공합니다
- **로컬 소스 검수**: HTML 리포트와 상호 참조 그래프를 만들고, 사용하지 않는 코드를 찾고, 앱 구조를 문서로 정리합니다
- **관계 그래프 저장**: 위젯과 Angular Provider의 관계(`_graph.json`, 실제 M2M 테이블 기준), 페이지와 위젯의 관계(`_page_graph.json`, `sp_instance` 기준)를 파일로 저장합니다. LLM은 인스턴스를 다시 조회하지 않고 의존성을 확인할 수 있습니다
- **증분 동기화** (`incremental=True`): `git pull`처럼 마지막 동기화 이후 바뀐 레코드만 다시 받습니다
- **다른 스코프의 의존성 포함**: `download_app_sources`는 앱이 참조하는 글로벌 스코프의 Script Include, Widget, Angular Provider, UI Macro도 함께 받습니다. 그래서 내려받은 소스만으로 분석할 수 있습니다
- **첨부파일 다운로드** (`download_attachment`): 첨부파일을 로컬에 저장하고 경로(`saved_path`)를 반환합니다. 작은 파일에는 잠시 동안 유효한 MCP `ResourceLink`도 제공하므로, 파일 시스템을 공유하지 않는 클라이언트도 base64를 대화에 싣지 않고 파일을 받을 수 있습니다
- **엑셀 작업** (`manage_workbook`): 시트 목록을 보고, 행을 읽고, 정규식으로 검색합니다. 데이터만 넘기면 머리글, 테두리, 줄바꿈 서식을 적용해 시트를 만듭니다. 회사 양식은 **사본**에 값과 스크린샷을 채우며 원본은 수정하지 않습니다. 검수 확인서와 인수인계 문서를 만들 때 유용합니다
- **Dry-run 미리보기** (`dry_run=True`): 모든 쓰기 도구에서 실행 전에 필드별 변경 내용, 의존성 개수, 결과의 정확도에 관한 설명을 보여 줍니다. 읽기 API만 사용하므로 모든 인증 방식에서 동작합니다
- **쓰기 승인**: 모든 변경에는 `confirm='approve'`가 필요합니다. 실수를 막기 위한 장치이며 보안 경계는 아닙니다([보안 정책](#보안-정책))
- **응답 크기 제한**: 요청 크기와 필드 길이를 제한하고, 전체 응답은 20만 자를 넘지 않게 합니다
- **자동 재시도**: 일시적인 네트워크 오류가 나면 간격을 늘려 가며 다시 시도합니다
- **역할별 도구 패키지**: core, standard, service desk, 포털 개발자, 플랫폼 개발자용이 있습니다. `full`은 숙련된 사용자를 위한 구성입니다([주의 사항](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_PACKAGES.ko.md))
- **개발 지원 도구**: 작업 이력, 아직 커밋하지 않은 변경, 의존성, 하루 작업 요약을 확인합니다
- **주요 테이블 지원**: ServiceNow의 핵심 개발 테이블을 다룹니다([지원 테이블](#지원하는-servicenow-테이블))
- **자동 배포**: 태그 생성, PyPI 배포, Docker 멀티플랫폼 빌드를 CI/CD로 처리합니다

#### 격리 환경의 첨부파일 전달

`download_attachment`는 항상 파일을 먼저 디스크에 저장합니다. 로컬 에이전트나 볼륨을 공유하는 컨테이너는 `saved_path`를 읽으면 됩니다. 10 MiB 이하의 파일에는 MCP `ResourceLink`도 함께 제공합니다. 원격 클라이언트는 15분 안에 `resources/read`를 호출해 같은 파일을 바이너리로 받을 수 있습니다. 첫 응답에는 파일의 base64가 들어가지 않습니다. 크기 한도는 `SERVICENOW_ATTACHMENT_RESOURCE_MAX_MB`로 바꿀 수 있고 최대 25 MiB입니다. 링크는 발급한 서버 프로세스에서만 유효하며, 서버를 다시 시작하면 만료됩니다. 한도를 넘는 파일도 정상적으로 내려받으며, 응답에는 `saved_path`와 링크를 제공하지 않은 이유가 담깁니다.

### 지원하는 ServiceNow 테이블

| 아티팩트 유형 | 테이블명 | 소스 검색 | 개발자 추적 | 안전 제한 (대형 테이블) |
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

## 설치 (사내망 / 오프라인)

대부분은 위의 [설치](#설치)만으로 충분합니다. 사내망에서는 다음 두 경우를 확인하세요.

가장 흔한 경우는 **PyPI에는 접속되지만 HTTPS 통신을 프록시가 검사하는** 환경입니다(Zscaler, Netskope, 사내 프록시). 바로 아래에서 설명합니다.

PyPI가 완전히 차단되어 있으면 uvx와 pip 모두 패키지를 받을 수 없습니다. IT 부서에 `pypi.org`와 `files.pythonhosted.org`를 허용해 달라고 요청하거나, `pip install --index-url`로 지정할 수 있는 사내 저장소에 패키지를 올려 달라고 요청하세요.

### TLS 검사 프록시 뒤에서 설치 (Zscaler 등)

PyPI에는 접속되지만 프록시가 HTTPS 인증서를 바꾸어 `SSL: CERTIFICATE_VERIFY_FAILED` 오류가 날 때 사용하는 방법입니다. 프록시의 루트 CA를 **운영체제에 등록하는 것만으로는 부족합니다.** Python(`pip`, `requests`, `httpx`), `curl_cffi`, Playwright는 각자 가지고 있는 CA 목록을 사용하므로, 환경변수로 인증서 경로를 알려 주어야 합니다.

**1. 프록시 루트 CA를 PEM 파일로 준비합니다.** IT 부서에 요청하거나 운영체제의 키체인에서 내보냅니다. 여기서는 `/etc/ssl/zscaler-root.pem`에 저장했다고 가정합니다(Windows: `C:\certs\zscaler-root.pem`).

**2. 인증서를 지정해 설치합니다.**

```bash
pip install --cert /etc/ssl/zscaler-root.pem mfa-servicenow-mcp
python -m playwright install chromium     # 이 다운로드에는 3단계의 NODE_EXTRA_CA_CERTS가 필요합니다
```

uvx를 사용한다면 `uv`가 운영체제에 등록된 인증서를 직접 읽게 할 수 있습니다.

```bash
UV_NATIVE_TLS=1 uvx --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
```

**3. MCP 클라이언트의 `env`에 CA 경로를 지정합니다.** 실제 ServiceNow 호출은 **curl_cffi(libcurl)** 를 사용하며, `REQUESTS_CA_BUNDLE`이 아니라 `CURL_CA_BUNDLE`을 읽는다는 점에 주의하세요. 빠지는 곳이 없도록 아래 변수를 모두 지정합니다.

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

| 환경변수 | 적용되는 곳 |
|----------|-----------------|
| `CURL_CA_BUNDLE` | **curl_cffi / libcurl: ServiceNow API 호출과 로그인 확인** |
| `REQUESTS_CA_BUNDLE` | `requests`(OAuth와 API Key 토큰 호출, 대체 HTTP 경로) |
| `SSL_CERT_FILE` | Python 표준 `ssl` / `httpx` / `uv` |
| `NODE_EXTRA_CA_CERTS` | Playwright Chromium 다운로드 |
| `PIP_CERT` (설치할 때만) | `pip`의 PyPI 다운로드(`--cert`와 같음) |

모든 통신을 검사하는 환경이라면 프록시 루트 인증서 하나로 모든 HTTPS 통신을 처리할 수 있습니다. 일부 호스트가 프록시를 **거치지 않는다면**, 프록시 루트와 certifi 인증서(`python -m certifi`로 경로 확인)를 PEM 파일 하나로 합쳐 지정하세요.

> PEM을 끝내 구할 수 없다면 `pip install --trusted-host pypi.org --trusted-host files.pythonhosted.org mfa-servicenow-mcp`로 **설치할 때만** 인증서 검증을 생략할 수 있습니다. 실행 중의 ServiceNow 호출에는 적용되지 않으므로 `CURL_CA_BUNDLE`은 여전히 필요합니다. 보안 검증을 끄는 방법이므로 되도록 인증서를 지정하세요.

## MCP 클라이언트 설정

> 처음 설정한다면 위의 [설치](#설치)를 따르세요. 아래 내용은 설정 파일을 직접 확인하거나 고칠 때 사용합니다.

프로젝트마다 다른 ServiceNow 인스턴스에 연결할 수 있습니다. **프로젝트 폴더**에 설정 파일을 두면 프로젝트별로 인스턴스 주소와 계정이 구분됩니다.

| 클라이언트 | 프로젝트 설정 | 전역 설정 | 형식 |
|-----------|-------------|-----------|------|
| Claude Code | `.mcp.json` | `~/.claude.json` | JSON |
| Cursor | `.cursor/mcp.json` | *프로젝트만* | JSON |
| VS Code (Copilot) | `.vscode/mcp.json` | *프로젝트만* | JSON |
| Zed | *전역만* | `~/.config/zed/settings.json` | JSON |
| OpenAI Codex | `.codex/config.toml` | `~/.codex/config.toml` | TOML |
| OpenCode | `opencode.json` | *프로젝트만* | JSON |
| Windsurf | *전역만* | `~/.codeium/windsurf/mcp_config.json` | JSON |
| Claude Desktop | *전역만* | `claude_desktop_config.json` | JSON |
| AntiGravity | *전역만* | `~/.gemini/antigravity/mcp_config.json` | JSON |
| Docker | *환경변수만* | *환경변수만* | 환경변수 |

클라이언트별 설정 예시: **[클라이언트 설정 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.ko.md)**

> `SERVICENOW_USERNAME`과 `SERVICENOW_PASSWORD`는 선택 사항이며 MFA 로그인 폼을 미리 채우는 데 사용합니다. Windows에서는 시스템 환경변수로 설정하세요.

#### 프로필과 멀티 프로세스

위 예시는 인스턴스가 하나인 기본 구성입니다. 인스턴스가 둘 이상이면 두 가지 방법이 있으므로 **설정하기 전에 하나를 고르세요.**

| | **A. 프로필** (권장) | **B. 멀티 프로세스** |
|---|---|---|
| 서버 프로세스 | 1개 | 인스턴스마다 1개 |
| 클라이언트에 보이는 연결 | 1개 | 3개 |
| 인스턴스 선택 | 호출 시 `instance="test"` | 프로세스에 고정 |
| 인스턴스 간 비교 | **가능** (`compare_instances`) | 불가 (프로세스가 서로 모름) |
| 브라우저 로그인 | 인스턴스마다 로그인 | 인스턴스마다 로그인 |
| 쓰기 제한 | alias별 `allow_writes` | 프로세스별 설정 |

**대부분은 A가 적합합니다.** prod alias에 `allow_writes`를 적지 않으면 읽기 전용이 되고, 기본이 아닌 인스턴스에 쓰려면 `confirm_instance`로 한 번 더 확인해야 합니다. 인스턴스를 서로 비교하는 것도 A에서만 가능합니다.

**B는 클라이언트 화면에서 연결을 따로 표시해야 할 때만** 선택하세요. 도구 이름이 `mcp_snow-prd_*`처럼 표시되므로 바로 구분할 수 있습니다. 대신 인스턴스를 비교할 수 없고, 설정도 세 벌을 관리해야 합니다. 설정 방법은 [여러 연결을 구분하기](#여러-연결을-구분하기---server-name)에 있습니다.

##### A. 프로필

`SERVICENOW_INSTANCE_CONFIG`에 alias별 설정을 적고, `SERVICENOW_ACTIVE_INSTANCE`로 기본 인스턴스를 정합니다. alias마다 **계정**(`username` / `password` / `auth_type` / `api_key`)을 따로 지정할 수 있으며, `${ENV}` 참조를 쓰면 비밀번호를 JSON에 직접 적지 않아도 됩니다. 인스턴스가 하나일 때 쓰던 `SERVICENOW_INSTANCE_URL`도 계속 사용할 수 있습니다.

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

쓰기는 기본적으로 `SERVICENOW_ACTIVE_INSTANCE`에 지정한 인스턴스에 적용됩니다. 읽기 도구는 `instance="test"`로 다른 인스턴스를 조회할 수 있습니다. 다른 인스턴스에 한 번만 쓰려면 `instance="test" confirm_instance="test" confirm="approve"`를 함께 넘기며, 쓴 뒤에는 실제로 반영되었는지 확인합니다. 전체 규칙은 [멀티 인스턴스 모드](#멀티-인스턴스-모드)를 참고하세요.

##### B. 멀티 프로세스

클라이언트 화면에서 연결을 따로 보고 싶을 때만 사용하세요. 항목마다 **인스턴스를 하나씩 지정**하고 `--server-name`으로 이름을 붙입니다.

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

pip으로 설치했다면 `command`는 `python`, `args`는 `["-m", "servicenow_mcp", "--server-name", "snow-dev"]`로 적습니다.

도구 이름은 `mcp_snow-dev_*`와 `mcp_snow-prd_*`로 고정됩니다. `--server-name`을 생략하면 이름이 모두 `ServiceNow`가 되어 클라이언트가 불러온 순서대로 번호를 붙입니다(`mcp_servicenow`, `mcp_servicenow2`). 이 번호는 다시 시작할 때마다 바뀔 수 있으므로 어느 쪽이 운영인지 확신할 수 없습니다.

운영 연결을 읽기 전용으로 유지하려면 `MCP_TOOL_PACKAGE`에 읽기 전용 패키지를 지정하세요. A와 달리 alias별 `allow_writes` 제한이 없으므로 **도구 패키지만이 쓰기를 막습니다.**

> 로그인 창은 프로세스마다 따로 열립니다. 각 프로세스는 자기 인스턴스만 알기 때문에 `compare_instances`처럼 여러 인스턴스를 다루는 도구는 사용할 수 없습니다. 이 기능이 필요하면 A를 선택하세요.

---

## 인증 방법

사용 중인 ServiceNow 환경에 맞는 인증 방식을 선택하세요.

### 브라우저 인증 (MFA/SSO): 기본

[설치](#설치)의 예시는 모두 브라우저 인증을 사용합니다. 다음 옵션을 추가로 지정할 수 있습니다.

| 플래그 | 환경변수 | 기본값 | 설명 |
|------|---------|--------|------|
| `--browser-username` | `SERVICENOW_USERNAME` | - | 로그인 폼에 미리 채울 사용자명 |
| `--browser-password` | `SERVICENOW_PASSWORD` | - | 로그인 폼에 미리 채울 비밀번호 |
| `--browser-headless` | `SERVICENOW_BROWSER_HEADLESS` | `false` | 화면을 표시하지 않고 브라우저 실행 |
| `--browser-timeout` | `SERVICENOW_BROWSER_TIMEOUT` | `90` | 로그인 제한 시간(초) |
| `--browser-session-ttl` | `SERVICENOW_BROWSER_SESSION_TTL` | `30` | 세션 유지 시간(분) |
| `--browser-user-data-dir` | `SERVICENOW_BROWSER_USER_DATA_DIR` | - | 세션과 브라우저 프로필을 저장할 기본 폴더. 거의 필요하지 않으며, 설정하기 전에 아래 설명을 확인하세요. |
| `--browser-probe-path` | `SERVICENOW_BROWSER_PROBE_PATH` | `/api/now/table/sys_user_preference?sysparm_limit=1&sysparm_fields=sys_id` | 세션이 유효한지 확인하는 주소. 관리자가 아닌 계정에서도 401이 나지 않는 값을 기본으로 사용 |
| `--browser-login-url` | `SERVICENOW_BROWSER_LOGIN_URL` | - | 로그인 페이지 주소를 직접 지정 |
| - | `SERVICENOW_BROWSER_CHANNEL` | - | 로그인과 디버그 창에 쓸 브라우저: `msedge`, `chrome`, `chromium`(내장). 지정하지 않으면 이미 내려받은 내장 Chromium을 씁니다. 내장 Chromium이 없으면 PC에 설치된 Edge나 Chrome을 쓰며, 기본 브라우저를 먼저 고릅니다. 둘 다 없으면 Chromium을 내려받습니다. 브라우저마다 프로필이 따로 있어서, 브라우저를 바꾼 뒤 첫 로그인은 다시 해야 합니다. |

#### 로그인을 공유하는 방식

서버는 `~/.mfa_servicenow_mcp/`에 두 가지를 저장합니다. 하나는 SSO 쿠키가 담긴 브라우저 프로필이고, 다른 하나는 다음에 시작할 때 다시 사용할 세션 파일(JSON)입니다. 둘 다 **인스턴스와 사용자명별로 구분**하며, 파일 이름은 `profile_<host>_<user>`와 `session_<host>_<user>.json`입니다.

따로 설정하지 않아도 다음과 같이 동작합니다.

- **같은 PC의 여러 클라이언트가 로그인을 공유합니다.** Claude Code와 Codex는 같은 폴더를 사용합니다. 한쪽에서 로그인하면 다른 쪽도 그 세션을 사용하므로 MFA를 두 번 거치지 않습니다.
- **인스턴스나 계정이 다르면 세션도 나뉩니다.** dev와 test, 또는 서로 다른 계정의 쿠키가 섞이지 않습니다. 인스턴스가 여러 개라면 저장 폴더를 바꾸지 말고 `SERVICENOW_INSTANCE_CONFIG`에 alias를 추가하세요.

**로그인을 공유하려고 `SERVICENOW_BROWSER_USER_DATA_DIR`를 설정할 필요는 없습니다.** 이 값은 위 파일들을 저장할 기본 폴더를 바꿉니다. 샌드박스에서 실행되는 클라이언트(예: macOS의 Claude Desktop)의 `HOME`이 터미널과 달라 세션을 공유하지 못할 때만 실제 홈의 폴더를 지정하세요.

```bash
# 샌드박스 때문에 HOME이 달라진 클라이언트에만 설정
export SERVICENOW_BROWSER_USER_DATA_DIR="/Users/you/.mfa_servicenow_mcp"
```

폴더를 지정해도 그 안에서 인스턴스와 사용자별로 파일이 나뉩니다.

### SSO 페이지로 로그인: `auth_type: "sso"`

인스턴스가 일반 로그인 폼이 아니라 "Login with SSO" 페이지(`login_locate_sso.do`)로 로그인하게 되어 있다면 `sso`를 사용합니다. 로그인 페이지가 Okta나 Entra ID 같은 인증 서비스로 알아서 넘어간다면 `browser`를 그대로 쓰면 됩니다.

```json
"SERVICENOW_INSTANCE_URL": "https://acme-qa.service-now.com",
"SERVICENOW_AUTH_TYPE": "sso",
"SERVICENOW_USERNAME": "alice"
```

멀티 인스턴스 설정에서는 alias에 적습니다: `"qa": { "url": "https://acme-qa.service-now.com", "auth_type": "sso", "username": "alice" }`

1. 로그인 창이 해당 인스턴스의 `login_locate_sso.do`를 엽니다.
2. 서버가 사용자 ID를 입력하고 Submit을 누릅니다. 디버그 브라우저에서도 똑같이 동작합니다.
3. 이어지는 인증 서비스의 로그인(비밀번호, MFA)은 사용자가 직접 마칩니다.

| | `browser` | `sso` |
|---|---|---|
| 여는 페이지 | 인스턴스의 로그인 페이지 | `login_locate_sso.do` |
| 자동으로 입력하는 값 | 사용자명과 비밀번호 (둘 다 설정했을 때) | 사용자명만 |
| `password` | 로그인 폼에 미리 채움 | 무시하며 어디에도 입력하지 않음 |

`sso`는 로그인 시작 페이지만 다른 브라우저 인증입니다. 세션을 유지하고 재사용하는 방식과 사용할 수 있는 도구는 `browser`와 같습니다. 페이지 주소를 바꾸려면 `SERVICENOW_BROWSER_LOGIN_URL`(alias에서는 `login_url`)을 지정합니다. `servicenow-mcp setup` 메뉴에는 `sso`가 없으므로, `browser`를 고른 뒤 생성된 설정의 `SERVICENOW_AUTH_TYPE`을 바꿔 주세요.

### Basic 인증

MFA를 사용하지 않는 개인 개발 인스턴스(PDI)나 테스트 인스턴스에 적합합니다.

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "basic" \
  --username "your_id" \
  --password "your_password"
```

### OAuth 인증

CLI는 사용자명과 비밀번호를 함께 사용하는 OAuth password grant 방식을 지원합니다.

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "oauth" \
  --client-id "your_client_id" \
  --client-secret "your_client_secret" \
  --username "your_id" \
  --password "your_password"
```

`--token-url`을 지정하지 않으면 `https://<instance>/oauth_token.do`를 사용합니다.

### API Key 인증

```bash
python -m servicenow_mcp \
  --instance-url "https://your-instance.service-now.com" \
  --auth-type "api_key" \
  --api-key "your_api_key"
```

API Key는 기본적으로 `X-ServiceNow-API-Key` 헤더로 보냅니다. 헤더 이름은 `--api-key-header`로 바꿀 수 있습니다.

---

## 도구 패키지

서버가 제공할 도구 묶음을 `MCP_TOOL_PACKAGE`로 선택합니다. **기본값은 `standard`** 이며 대부분 그대로 사용하면 됩니다.

> [!WARNING]
> **`standard`보다 넓은 패키지에는 쓰기 권한이 포함됩니다.** `service_desk`, `portal_developer`, `platform_developer`, `full`을 사용하면 AI 에이전트가 레코드를 생성, 수정, 삭제할 수 있습니다. `full`은 모든 영역에 적용됩니다. 평소에는 읽기 전용인 `standard`를 사용하고, 필요할 때만 작업에 맞는 가장 좁은 패키지를 선택하세요.

읽기 전용(기본):

| 패키지명 | 도구 수 | 최대 토큰 | 최대 (인스턴스 3개) | 설명 |
| :--- | :---: | :---: | :---: | :--- |
| `none` | 0 | 0 | 0 | 도구를 모두 끔 |
| `core` | 12 | ~2.2K | ~2.7K | 연결 확인, 스키마, 테이블 탐색, 기본 조회만 담은 최소 구성 |
| `standard` | 31 | ~7.4K | ~8.3K | **(기본값)** 인시던트, 변경, 포털, 로그, 소스 분석을 위한 읽기 전용 구성 |

⚠️ 쓰기 가능(생성, 수정, 삭제 권한 포함):

| 패키지명 | 도구 수 | 최대 토큰 | 최대 (인스턴스 3개) | 설명 |
| :--- | :---: | :---: | :---: | :--- |
| `service_desk` | 34 | ~8.3K | ~9.3K | ⚠️ standard에 인시던트와 변경 요청 쓰기를 추가 |
| `portal_developer` | 54 | ~16.8K | ~18.6K | ⚠️ standard에 포털, 업데이트 세트, Script Include, 로컬 동기화 쓰기를 추가 |
| `platform_developer` | 49 | ~13.7K | ~15.3K | ⚠️ standard에 워크플로우, Flow Designer, UI Policy, 인시던트, 변경 요청, 스크립트 쓰기를 추가 |
| `full` | 79 | ~21.8K | ~24.2K | ⚠️ **가장 넓은 구성**: 모든 영역의 쓰기 도구를 포함 |
| `itsm_developer` | 38 | ~11.3K | ~12.7K | ⚠️ ITSM 개발 전용 구성: 레코드 진단, 테이블에 걸린 자동화 확인, 카탈로그·정책·알림 설정, 승인과 테스트 주문, 배정·승인 규칙, 선택 목록, 포털 테마, 업데이트 세트나 XML 배포 |
| `asset_manager` | 9 | ~1.2K | ~1.6K | ⚠️ 자재·자산·ITOM 업무용 최소 구성: 조회, 그리고 인스턴스에서 먼저 검증한 뒤 쓰는 자산 관리(`manage_asset`). 필요하면 `scripting`, `office_files`, `debug_window`, `source_sync`를 쉼표로 추가 (`MCP_TOOL_PACKAGE=asset_manager,office_files`) |

> **최대 토큰**은 요청마다 도구 스키마가 모델 컨텍스트에서 차지하는 크기입니다. 좁은 패키지를 사용할수록 컨텍스트와 비용을 아낄 수 있습니다. **항상 이만큼 사용하는 것은 아닙니다.** 모든 도구 스키마를 처음부터 불러오는 클라이언트에서만 이 값이 그대로 적용되고, Claude Code의 도구 검색처럼 필요한 도구만 불러오는 클라이언트에서는 훨씬 적게 사용합니다. 도구 수는 패키지에 속한 도구만 센 값입니다. 모든 패키지에는 `list_tool_packages`가 추가되고, 멀티 인스턴스 구성에서는 `list_instances`, `compare_instances`와 각 도구의 `instance` 매개변수가 더해집니다. 두 번째 토큰 열은 인스턴스가 3개일 때의 값입니다. 모두 tiktoken `cl100k_base`로 측정했으며 실제 Claude 토큰 수와는 조금 다릅니다. 도구별 수치는 `uv run --no-sync --with tiktoken python scripts/measure_tool_tokens.py <package>`로 확인할 수 있습니다.

서버 프로세스는 한 번에 하나의 기본 인스턴스에 연결됩니다. 설정해 둔 다른 인스턴스에도 쓸 수 있지만, 호출할 때마다 대상을 명시하고 승인해야 합니다. 대상이 말없이 바뀌는 일은 없습니다.

### 멀티 인스턴스 모드

dev, test, prod를 비교하거나 원하는 곳에 변경을 적용하려면 `SERVICENOW_INSTANCE_CONFIG`에 인스턴스를 등록하고 `SERVICENOW_ACTIVE_INSTANCE`로 기본 인스턴스를 지정합니다.

각 설정이 적용되는 범위는 다음과 같습니다.

- **도구 구성은 서버 전체에 적용됩니다.** `MCP_TOOL_PACKAGE` 하나로 정하며, 인스턴스마다 다르게 지정할 수 없습니다.
- **쓰기 권한은 인스턴스마다 정합니다.** alias의 `allow_writes`를 호출할 때마다 확인합니다. 쓰기 도구가 있더라도 대상 인스턴스가 `allow_writes: false`이면 거부합니다. 생략하면 읽기 전용입니다.
- **계정은 인스턴스마다 지정하고, 없으면 공통 값을 사용합니다.** alias에 `username`, `password`, `api_key`, `auth_type`을 적으면 그 값을 사용하고, 적지 않으면 `SERVICENOW_USERNAME` 등 공통 환경변수를 사용합니다. 모든 인스턴스의 계정이 같다면 공통 값만 적으면 됩니다.
- **SSO 페이지로 로그인하는 인스턴스**에는 `auth_type: "sso"`와 `username`만 적습니다. 자세한 내용은 [SSO 페이지로 로그인](#sso-페이지로-로그인-auth_type-sso)을 참고하세요.

사용 규칙은 다음과 같습니다.

- **다른 인스턴스 조회**: 읽기 도구에 `instance`를 넘깁니다. 예를 들어 기본 인스턴스가 `dev`일 때 `sn_query(instance="test", table="incident", ...)`나 `sn_health(instance="test")`로 test를 조회할 수 있습니다. 서버를 다시 시작하지 않아도 됩니다.
- **다른 인스턴스에 한 번 쓰기**: `instance="test" confirm_instance="test" confirm="approve"`를 함께 넘깁니다. 대상 인스턴스에는 `allow_writes=true`가 있어야 합니다. 그 호출에만 적용되고 바로 기본 인스턴스로 돌아옵니다. 두 값이 다르거나 대상이 읽기 전용이면 거부합니다. 쓴 뒤에는 대상에서 다시 조회해 `landed` 또는 `WRITE_NOT_LANDED`와 `target_instance`를 알려 줍니다. 즉, 응답 코드만 보지 않고 **내용이 실제로 반영되었는지** 확인합니다.
- **목록과 비교**: `list_instances`는 등록된 alias, 기본 인스턴스, 쓰기 허용 여부를 보여 줍니다. `compare_instances`는 인스턴스 사이의 테이블을 읽기 전용으로 비교합니다.
- **기본 인스턴스 변경**: 서버가 시작할 때 읽는 값이므로 MCP 클라이언트를 다시 시작해야 합니다.

다음은 같은 계정을 사용하면서 인스턴스마다 쓰기 권한을 다르게 정한 예시입니다.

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

특정 인스턴스에서 다른 계정을 사용하려면 해당 alias에 계정을 추가하세요. `${ENV}` 참조를 지원하므로 비밀번호를 JSON에 직접 적지 않아도 됩니다.

```json
"prod": { "url": "https://acme.service-now.com", "username": "prod_user", "password": "${SERVICENOW_PROD_PASSWORD}" }
```

읽기 전용 인스턴스(`allow_writes: false`)에서도 디버그 브라우저로는 사람이 화면을 조작하듯 클릭하고 입력할 수 있습니다. 단, 사용자가 세 번 승인해야 합니다. `act_in_debug_window`나 `inspect_debug_window`를 `confirm_instance=<alias>`와 함께 세 번 따로 호출하며, 세 번째 승인 전까지는 거부하고 다음 질문을 보여 줍니다. 한번 허용하면 그 MCP 세션이 끝날 때까지(`/mcp`로 다시 연결하거나 터미널을 닫을 때까지) 유지되고, 호출할 때마다 `browser_writes_on`으로 알려 줍니다. API를 통한 쓰기는 계속 거부합니다.

인스턴스 간 차이는 `compare_instances`로 확인하세요. **여러 레코드**를 옮길 때, 특히 Service Portal이나 scoped 테이블이라면 레코드를 하나씩 쓰는 것보다 업데이트 세트를 권장합니다. 원본에서 완료한 뒤 대상 인스턴스에서 가져와 커밋하면, Table API로 직접 쓸 때 걸리는 테이블별 ACL 문제를 피할 수 있습니다.

현재 패키지에 없는 도구를 호출하면 그 도구가 들어 있는 패키지를 알려 줍니다.

패키지 구성과 상속 구조, 설정 방법은 [도구 패키지 고급 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_PACKAGES.ko.md)에 정리되어 있습니다.

---

## CLI 옵션

### 서버 옵션

| 플래그 | 환경변수 | 기본값 | 설명 |
|------|---------|--------|------|
| `--instance-url` | `SERVICENOW_INSTANCE_URL` | *필수* | ServiceNow 인스턴스 URL |
| `--auth-type` | `SERVICENOW_AUTH_TYPE` | `browser` | 인증 모드: `basic`, `oauth`, `api_key`, `browser`, `sso` |
| `--tool-package` | `MCP_TOOL_PACKAGE` | `standard` | 도구 패키지 |
| `--server-name` | `SERVICENOW_MCP_SERVER_NAME` | `ServiceNow` | 클라이언트에 표시할 MCP 서버 이름 |
| `--transport` | `SERVICENOW_MCP_TRANSPORT` | `stdio` | MCP transport: `stdio` 또는 `http` |
| `--http-host` | `SERVICENOW_MCP_HTTP_HOST` | `127.0.0.1` | `--transport http` 호스트 |
| `--http-port` | `SERVICENOW_MCP_HTTP_PORT` | `8000` | `--transport http` 포트 |
| `--http-path` | `SERVICENOW_MCP_HTTP_PATH` | `/mcp` | Streamable HTTP 엔드포인트 경로 |
| `--http-allowed-hosts` | `SERVICENOW_MCP_HTTP_ALLOWED_HOSTS` | 로컬 주소 | DNS rebinding을 막기 위해 허용할 Host 목록(쉼표로 구분) |
| `--http-disable-dns-rebinding-protection` | `SERVICENOW_MCP_HTTP_DISABLE_DNS_REBINDING_PROTECTION` | `false` | DNS rebinding 보호 해제. 신뢰할 수 있는 네트워크에서만 사용 |
| `--http-json-response` | `SERVICENOW_MCP_HTTP_JSON_RESPONSE` | `false` | SSE 스트림 대신 JSON 응답 반환 |
| `--timeout` | `SERVICENOW_TIMEOUT` | `30` | HTTP 요청 제한 시간(초) |
| `--debug` | `SERVICENOW_DEBUG` | `false` | 디버그 로깅 |

HTTP로 실행하는 예시:

```bash
servicenow-mcp --transport http --http-host 127.0.0.1 --http-port 8000
```

MCP 엔드포인트는 `http://127.0.0.1:8000/mcp`이고, `/health`에서 서버 상태를 확인할 수 있습니다.

#### 여러 연결을 구분하기 (`--server-name`)

dev, stg, prd를 별도 프로세스로 등록하면 이름이 모두 `ServiceNow`가 됩니다. 그러면 클라이언트는 불러온 순서대로 `mcp_servicenow`, `mcp_servicenow2`, `mcp_servicenow3`처럼 번호를 붙입니다. 이 번호는 다시 시작할 때마다 바뀔 수 있어 **어느 쪽이 운영인지 확신할 수 없습니다.** 연결마다 이름을 지정하세요.

```bash
python -m servicenow_mcp --server-name snow-prd
```

그러면 도구 이름이 `mcp_snow-prd_*`로 고정됩니다. 환경변수 `SERVICENOW_MCP_SERVER_NAME`으로도 지정할 수 있으며, 둘 다 있으면 플래그를 우선합니다. 지정하지 않으면 기존과 같이 `ServiceNow`를 사용합니다.

> 서버 **하나**로 여러 인스턴스를 다루려면 [멀티 인스턴스 모드](#멀티-인스턴스-모드)를 사용하세요. `--server-name`은 클라이언트에 표시되는 이름이고, alias는 한 서버 안에서 인스턴스를 고르는 이름입니다.

### Basic 인증

| 플래그 | 환경변수 |
|------|---------|
| `--username` | `SERVICENOW_USERNAME` |
| `--password` | `SERVICENOW_PASSWORD` |

### OAuth

| 플래그 | 환경변수 |
|------|---------|
| `--client-id` | `SERVICENOW_CLIENT_ID` |
| `--client-secret` | `SERVICENOW_CLIENT_SECRET` |
| `--token-url` | `SERVICENOW_TOKEN_URL` |
| `--username` | `SERVICENOW_USERNAME` |
| `--password` | `SERVICENOW_PASSWORD` |

### API Key

| 플래그 | 환경변수 | 기본값 |
|------|---------|--------|
| `--api-key` | `SERVICENOW_API_KEY` | - |
| `--api-key-header` | `SERVICENOW_API_KEY_HEADER` | `X-ServiceNow-API-Key` |

### 스크립트 실행

| 플래그 | 환경변수 |
|------|---------|
| `--script-execution-api-resource-path` | `SCRIPT_EXECUTION_API_RESOURCE_PATH` |

---

## 최신 버전 유지

설치한 방법에 맞는 명령을 실행하세요. [설치](#1-설치)에 있는 명령과 같습니다.

```bash
# uvx: 저장해 둔 버전을 계속 사용하므로 --refresh로 새 버전을 받습니다
uvx --refresh --with playwright --from mfa-servicenow-mcp servicenow-mcp --version
uvx --with playwright playwright install chromium
```

```powershell
# pip
pip install --upgrade mfa-servicenow-mcp playwright
python -m playwright install chromium
```

Playwright의 버전이 바뀌면 필요한 Chromium도 달라지므로 함께 업데이트합니다.

업데이트한 뒤에는 Claude Code, Cursor 등 **MCP 클라이언트를 다시 시작**해야 새 버전이 적용됩니다.

현재 버전 확인:

```bash
uvx --from mfa-servicenow-mcp servicenow-mcp --version   # uvx
python -m servicenow_mcp --version                       # pip
```

### Chromium을 미리 설치하는 이유

Playwright의 새 버전은 다른 Chromium 빌드를 요구합니다. 미리 받아 두지 않으면 로그인하기 전에 약 150 MB를 내려받아야 합니다. 그래서 위의 업데이트 명령에는 항상 `playwright install chromium`이 포함되어 있습니다.

> **Chromium이 없을 때 서버의 동작:** 서버는 그대로 시작합니다. Edge나 Chrome이 설치되어 있으면 그 브라우저를 쓰고, 기본 브라우저를 먼저 고릅니다. 둘 다 없으면 필요한 빌드를 백그라운드에서 내려받습니다. 그래서 MCP 핸드셰이크가 지연되지 않습니다. 다운로드가 끝나기 전에는 브라우저 로그인이 실패하고 그 이유를 알려 줍니다. 미리 설치해 두면 기다릴 필요가 없습니다. 자동 다운로드를 끄려면 `SERVICENOW_AUTO_INSTALL_CHROMIUM=off`로 설정합니다.

---

## 보안 정책

데이터를 바꾸는 도구는 명시적으로 승인해야 실행됩니다.

1. 이름이 `create_`, `update_`, `delete_`, `remove_`, `add_`, `move_`, `activate_`, `deactivate_`, `commit_`, `publish_`, `submit_`, `approve_`, `reject_`, `resolve_`, `reorder_`, `execute_`로 시작하는 도구에는 승인이 필요합니다.
2. 승인하려면 `confirm='approve'`를 함께 전달합니다.
3. 승인 값이 없으면 서버가 실행하기 전에 거부합니다.

어떤 도구 패키지를 사용해도 같은 규칙이 적용됩니다.

> **보호 범위.** 이 승인은 실수나 모호한 요청으로 데이터가 바뀌는 것을 막기 위한 장치입니다. 프롬프트 인젝션에 속은 에이전트는 `confirm='approve'`를 직접 넣을 수 있으므로 보안 경계로 여기면 안 됩니다. 승인하기 전에 내용을 확인하고, ServiceNow 계정에는 **필요한 최소 권한**만 부여하세요. 중요한 자동화에는 별도의 승인 절차를 두는 것이 좋습니다.

### 쓰기 가드

승인을 거친 쓰기도 **ServiceNow로 보내기 전에** 정해진 규칙으로 한 번 더 검사합니다. 목적은 **다른 사람의 변경을 모르고 덮어쓰지 않게 하는 것**입니다. 동시 수정과 중복 생성은 승인한 **다음에** 검사하므로, **승인하지 않은 쓰기는 네트워크 요청을 보내지 않습니다.**

> **검사에 실패하면.** 네트워크 오류나 ACL 때문에 미리 조회하지 못하면 기본적으로 쓰기를 진행합니다. 즉, 확인하지 못한 경우에는 동시 수정을 막지 못할 수 있습니다. 확인하지 못한 쓰기를 거부하려면 `SERVICENOW_WRITE_GUARDS_FAIL=closed`로 설정하세요. `base_mod_count`를 지정한 쓰기는 이 설정과 관계없이 확인하지 못하면 거부합니다.

| 가드 | 막는 문제 | 해제 또는 설정 |
|---|---|---|
| 동시 수정 (G3/G8) | **다른 사용자**가 최근 10분 안에 수정한 레코드를 모르고 덮어쓰는 것. `sn_write`, `manage_portal_component`, `manage_*` 수정 도구에 적용합니다. 로컬 사본이 아니라 **서버의 현재 값**(`sys_updated_by`, `sys_updated_on`)으로 판단합니다. | `SERVICENOW_CONCURRENT_EDIT_GUARD=off`. 시간은 `SERVICENOW_CONCURRENT_EDIT_WINDOW_MIN`(기본 `10`)으로 조정 |
| 소스 푸시 충돌 | `update_remote_from_local`로 수정한 소스를 올릴 때 두 가지를 더 확인합니다. 하나는 내려받은 뒤 서버의 레코드가 바뀌었는지이며, 몇 시간이나 **며칠**이 지났어도 확인합니다. 다른 하나는 레코드가 **다른 사용자의 완료되지 않은 업데이트 세트에 들어 있는지**입니다. | 충돌을 확인하고도 올리려면 `force=true` |
| 중복 생성 (G9) | ServiceNow가 이름 중복을 막지 않는 테이블(`sys_update_set`, `wf_workflow`, `sys_user_group`, `sys_user`)에 같은 이름의 레코드를 또 만드는 것 | 그래도 만들려면 `allow_duplicate='true'` |
| 업데이트 세트 확인 (G11) | 이번 세션에서 고르지 않은 업데이트 세트에 설정을 기록하는 것. 다른 인스턴스로 옮겨지지 않는 `Default`, 이전 작업의 세트, 다른 세션이 바꾸어 놓은 세트가 해당합니다. 세트마다 처음 쓸 때 **한 번** 멈추고 현재 세트, 진행 중인 내 세트, 최근에 사용한 이름을 보여 준 뒤 계속할지, 바꿀지, 새로 만들지 묻습니다. 브라우저 인증에서만 동작하며 incident, user, asset 같은 데이터 레코드에는 적용하지 않습니다. `manage_session_context(action='set_update_set')`로 고른 세트는 다시 묻지 않습니다. `update_set`을 받는 도구(`update_remote_from_local`, `manage_config_record`, `manage_portal_component`, `manage_portal_action`, `manage_mobile_config`)는 그 호출만 지정한 세트에 기록하고 원래의 앱과 세트로 되돌립니다. 그래서 같은 사용자가 여러 세션을 함께 사용해도 기록이 섞이지 않습니다. | `confirm_update_set='<세트 이름>'`(세트별로 12시간 동안 기억하며 다시 연결해도 유지, `Default`는 매번 확인) 또는 쓰기 호출에 `update_set='<세트>'` |
| Flow Designer 직접 쓰기 (G6) | `sn_write`로 `sys_hub_*` 테이블을 직접 고쳐 플로우 스냅샷을 손상시키는 것. `manage_flow_designer`를 사용해야 합니다. | - |
| 게시·커밋 (G7) | 실수로 publish, commit, push를 실행하는 것. `confirm_publish='approve'`가 추가로 필요합니다. | - |
| 다른 인스턴스로 푸시 | 인스턴스 A에서 받은 소스를 B에 올리는 것. 출처는 `_settings.json`과 `_manifest.json`에서 확인합니다. | 올바른 인스턴스에서 다시 다운로드 |

`SERVICENOW_WRITE_GUARDS=off`로 모든 가드를 끌 수 있습니다. 멀티 인스턴스 모드에서는 쓰기 응답에 `instance_target`이, 다른 인스턴스를 조회한 응답에 `instance_source`가 들어가므로 어느 인스턴스에서 처리했는지 확인할 수 있습니다.

#### 기다리지 않고 다시 쓰기

레코드를 다시 읽는 것만으로는 10분 제한이 풀리지 않습니다. 바로 쓰려면 수정할 필드와 함께 레코드의 `sys_mod_count`를 읽고, 그 정수를 `base_mod_count`로 넘기세요. 예: `sn_write(..., base_mod_count=7)`, `manage_incident(..., base_mod_count=7)`

- **값이 같으면** 씁니다. 쓰기 직전에 서버의 값을 다시 확인하며, 다른 사람이 몇 분 전에 수정했더라도 진행합니다.
- **값이 다르면** 거부합니다. 필드를 다시 읽고 현재 내용에 변경을 다시 적용한 뒤, 새 값으로 시도하세요. 예전 내용에 새 값만 붙여 보내면 안 됩니다.
- **확인할 수 없으면** 거부합니다. 조회에 실패했거나, 대상이 기존 레코드 하나로 정해지지 않거나, 가드를 꺼 둔 경우입니다.

다른 승인 절차는 그대로 적용되며, 이 값은 ServiceNow에 필드로 저장되지 않습니다. 쓰기 직전에 확인하는 방식이므로, 확인과 쓰기 사이의 아주 짧은 순간에 생긴 변경은 막지 못합니다.

### 포털 조회 제한

포털을 조사하는 도구는 기본적으로 좁은 범위만 조회합니다.

- `search_portal_regex_matches`는 위젯만 검색합니다. 연결된 소스까지 넓혀 검색하지 않으며, 결과 수도 적게 제한합니다.
- 위젯에서 Provider를 거쳐 이동 대상까지의 근거를 간단히 확인하려면 `trace_portal_route_targets`를 권장합니다.
- `download_portal_sources`는 요청한 경우에만 Script Include와 Angular Provider를 함께 받습니다.
- 범위가 큰 요청은 서버가 상한을 적용하고, 기본 범위를 넘으면 경고를 표시합니다.

패턴을 검색하는 방식은 다음과 같습니다.

| 모드 | 동작 |
|------|------|
| `auto` (기본값) | 일반 문자열은 그대로 검색하고, 정규식으로 보이는 패턴만 정규식으로 처리 |
| `literal` | 모든 문자를 그대로 검색. 경로나 식별자를 찾을 때 적합 |
| `regex` | 정규식 연산자가 정말 필요할 때만 사용 |

---

## 성능 최적화

응답 시간과 토큰 사용량을 줄이기 위해 다음과 같이 처리합니다.

### 직렬화

- **orjson 사용**: 기본 `json` 모듈보다 2~4배 빠릅니다. orjson이 없으면 기본 모듈을 사용합니다.
- **압축된 출력**: 들여쓰기 없이 응답해 토큰을 20~30% 줄입니다.
- **중복 처리 방지**: 이미 압축된 JSON 문자열은 다시 변환하지 않습니다.

### 캐시

- **조회 결과**: 최대 256개를 30초 동안 보관합니다. 스키마, 스코프, 선택 목록처럼 잘 바뀌지 않는 테이블은 600초 동안 보관합니다.
- **도구 스키마**: 모델마다 한 번만 생성해 다시 사용합니다.
- **필요한 모듈만 로딩**: 선택한 `MCP_TOOL_PACKAGE`에 필요한 모듈만 시작할 때 불러옵니다.

### 네트워크

- **브라우저와 같은 TLS**: `curl_cffi`의 Chrome 프로파일(기본 `chrome120`)을 사용하므로 TLS 핸드셰이크가 실제 브라우저와 같습니다. Cloudflare, Akamai, JA3 검사가 Python `requests`를 차단하는 인스턴스에서도 따로 설정하지 않고 사용할 수 있습니다. 끄려면 `SERVICENOW_TLS_IMPERSONATE=off`로 설정합니다.
- **로그인 세션 유지(브라우저 인증)**: 작업하는 동안 5분마다 가벼운 요청을 보내 ServiceNow의 유휴 시간 초과로 세션이 끊기지 않게 합니다. 브라우저를 새로 열지는 않으며, 6시간 동안 실제 작업이 없으면 멈춥니다. `SERVICENOW_SESSION_KEEPALIVE=off`로 끄고, `SERVICENOW_SESSION_KEEPALIVE_INTERVAL_S`(기본 300초, 최소 60초)와 `SERVICENOW_SESSION_KEEPALIVE_MAX_IDLE_S`(기본 21600초)로 조정합니다.
- **연결 재사용**: 연결을 유지하고 응답을 압축해 큰 JSON 응답의 전송량을 60~80% 줄입니다.
- **병렬 조회**: `sn_query_all`은 첫 페이지에서 전체 개수를 확인한 뒤 나머지를 최대 4개씩 동시에 가져옵니다.
- **디버그 브라우저 연결 유지**: 호출할 때마다 연결을 새로 만들지 않습니다. Chromium에서 측정했을 때 호출 준비 시간이 약 750ms에서 2ms로 줄었습니다. 사용하기 전에 창이 살아 있는지 확인하고, 닫혀 있으면 다시 연결합니다.
- **디버그 브라우저, 개수 제한 없음**: 브라우저마다 프로필과 로그인 세션이 따로 있습니다. 터미널은 처음 사용할 때 번호를 하나 배정받습니다. 신청자와 승인자처럼 여러 사용자를 동시에 사용하려면 호출할 때마다 `window=<n>`을 지정하세요. 하나에 약 550MB를 사용합니다. 1번은 기존 프로필과 기억된 MFA 기기를 사용하고, 2번부터는 배지에 `MCP DEBUG 2`처럼 번호가 표시됩니다. 터미널이 끝나면 로그인하지 않은 브라우저는 닫히고, 로그인한 브라우저는 다음 터미널이 이어서 사용할 수 있게 남습니다. 아무도 사용하지 않으면 1시간 뒤(로그인하지 않은 브라우저는 30분 뒤)에 닫힙니다.
- **페이지 크기 조정**: 남은 레코드가 100개 이하이면 한 번에 가져와 요청 횟수를 줄입니다.
- **배치 요청**: `sn_batch`는 여러 요청을 `/api/now/batch` 호출 하나로 묶고, 150건이 넘으면 자동으로 나눕니다.
- **관계 조회 분할**: 위젯과 Provider의 관계를 ID 100개 단위로 나누어 동시에 조회합니다.

### 스키마와 조회 비용

- **가벼운 스키마 처리**: 승인 필드를 추가할 때 전체를 복사하지 않아 `list_tools`의 부담을 줄입니다.
- **개수 계산 생략**: 두 번째 페이지부터는 서버가 전체 개수를 다시 세지 않게 합니다.
- **큰 테이블 보호**: `sp_widget`, `sys_script`처럼 내용이 큰 테이블에는 필드와 건수 제한을 적용해 컨텍스트가 넘치지 않게 합니다.

## 로컬 소스 검수

ServiceNow 앱의 소스를 모두 내려받아 로컬에서 분석합니다. API를 반복해서 호출하지 않고, 소스 전문을 대화에 싣지도 않습니다.

```
Step 1: download_app_sources(scope="x_company_app")    → 서버 코드와 다른 스코프의 의존성까지 저장
Step 2: audit_local_sources(source_root="temp/...")     → 분석하고 HTML 리포트 생성
```

Step 1에서는 `auto_resolve_deps=True`가 기본입니다. 앱 스코프의 소스를 받은 뒤 `.js`, `.html`, `.xml` 파일을 검사해, 아직 받지 않은 `sys_script_include`, `sp_widget`, `sp_angular_provider`, `sys_ui_macro`를 스코프와 관계없이 추가로 받습니다. 이렇게 받은 소스는 같은 폴더에 저장하고 `_metadata.json`에 `"is_dependency": true`로 표시합니다. 그래서 Step 2에서 전체 호출 관계를 분석할 수 있습니다. 앱 스코프만 받으려면 `auto_resolve_deps=False`로 설정하세요.

> **글로벌 스코프 받기:** `scope="global"`을 지정하면 글로벌 스코프의 모든 레코드를 받습니다. 앱 스코프를 그대로 두면 앱이 실제로 참조하는 글로벌 레코드만 받습니다. 어느 쪽이든 내려받은 뒤에는 오프라인으로 분석할 수 있습니다.

### 증분 동기화

큰 앱을 매번 모두 받으면 오래 걸리고 시간 초과가 날 수 있습니다. `incremental=True`를 지정하면 `git pull`처럼 **마지막으로 받은 뒤 바뀐 레코드만** 받습니다. `download_app_sources`와 `download_portal_sources`에서 사용할 수 있습니다.

```
download_app_sources(scope="x_company_app")                      # 처음: 전체 다운로드
download_app_sources(scope="x_company_app", incremental=True)    # 이후: 바뀐 레코드만
```

- **바뀐 레코드를 찾는 방법:** 먼저 서버에서 `sys_id`, `sys_updated_on`, `sys_mod_count`만 담은 가벼운 목록을 읽습니다. 그다음 레코드마다 `_sync_meta.json`의 기록과 비교합니다. 값이 다르거나 로컬 파일이 없거나 수정된 레코드를 받고, 나머지는 그대로 둡니다.
- **삭제된 레코드:** 목록을 빠짐없이 읽었다고 확인된 경우에만, 서버에서 삭제된 레코드의 로컬 사본을 지웁니다. 직접 수정한 파일은 지우지 않습니다. `reconcile_deletions=True`를 지정하면 로컬에만 남은 레코드를 `deletion_candidates`에 표시합니다.
- **처음 실행할 때:** 비교할 기록이 없으면 전체를 받습니다.
- 완전히 맞추려면 가끔 `incremental` 없이 전체를 받으세요.

### 다운로드 결과를 믿을 수 있게 하는 방법

오프라인 분석은 내려받은 소스를 기준으로 합니다. 그래서 실행할 때마다 같은 결과를 내고, **빠진 것이 있으면 반드시 표시합니다.**

- **스코프를 자동으로 찾습니다.** 네임스페이스(`x_company_app`), 표시 이름("My App"), `sys_scope`의 sys_id 가운데 무엇을 넣어도 같은 네임스페이스로 처리합니다. 저장 폴더(`temp/<instance>/<namespace>/`)와 조회 조건도 항상 같습니다. 찾은 값은 `scope_resolution`으로 알려 줍니다.
- **제한에 걸리면 알려 줍니다.** 어떤 종류의 소스가 `max_records_per_type`에 도달하면 `source_types`에 `capped: true`, `incomplete_types`에 그 종류, 전체 결과에 `complete: false`를 표시합니다.
- **출처와 변경 여부를 확인합니다.** `update_remote_from_local`은 소스를 받은 인스턴스와 현재 연결된 인스턴스가 같은지 확인합니다. 다시 받을 때 오래된 로컬 파일이 남으면 그 사실을 경고합니다.
- **관계도 함께 저장합니다.** 포털을 받을 때 실제 M2M 테이블에서 위젯과 Angular Provider(`_graph.json`), 위젯과 CSS/JS 의존성(`_dependency_graph.json`)의 관계를 읽어 저장합니다. 분석할 때 코드만 보고 추측하지 않습니다.
- **의존성을 단계적으로 따라갑니다.** 다른 스코프의 의존성은 기본으로 `2`단계까지 찾습니다. 더 깊은 관계가 필요하면 `SERVICENOW_DEP_MAX_DEPTH`를 `1`부터 `6` 사이로 지정하세요.
- **그래프를 한 번에 만듭니다.** `download_app_sources`에 `build_graph=True`를 지정하면 다운로드가 끝난 뒤 바로 관계를 분석합니다. 추가 API 호출은 없습니다.
- **새로 만든 레코드를 받도록 안내합니다.** 해당 스코프의 소스를 받아 둔 상태에서 위젯이나 페이지를 만들면, 응답의 `local_out_of_sync`에 새 레코드를 받는 `download_portal_sources(...)` 명령이 표시됩니다. 로컬 파일을 대신 바꾸지는 않습니다.

### 생성되는 파일

| 파일 | 용도 |
|------|------|
| `_audit_report.html` | 브라우저에서 바로 여는 HTML 리포트 |
| `_cross_references.json` | Script Include 호출 관계와 GlideRecord가 참조하는 테이블 |
| `_graph.json` | 위젯과 Angular Provider의 관계(실제 M2M 테이블 기준) |
| `_dependency_graph.json` | 위젯과 CSS/JS 의존성의 관계(`m2m_sp_widget_dependency` 기준) |
| `_page_graph.json` | 페이지에 배치된 위젯(`sp_instance` 기준, 추가 API 호출 없음) |
| `_orphans.json` | 사용하지 않는 것으로 보이는 Script Include와 위젯 |
| `_execution_order.json` | 테이블별 Business Rule, Client Script, ACL의 실행 순서 |
| `_domain_knowledge.md` | 앱 개요: 테이블 구성, 중심이 되는 스크립트, 주의할 점 |
| `_schema/*.json` | 참조된 모든 테이블의 필드 정의 |
| `_sync_meta.json` | 내려받을 당시의 레코드 상태(`sys_updated_on`, `sys_mod_count`, 내용 해시). 증분 동기화와 푸시 검사에서 비교 기준으로 사용 |

### 개별 다운로드 도구

`download_app_sources`로 전체를 받거나, 아래 도구로 필요한 부분만 다시 받을 수 있습니다.

| 도구 | 소스 |
|------|------|
| `download_app_sources` | 앱 전체(서버 소스, 포털, 스키마, 다른 스코프의 의존성) |
| `download_portal_sources` | 위젯, Angular Provider, 연결된 Script Include |
| `download_server_sources` (`families=`) | 지정한 종류만: `script_includes`, `server_scripts`(BR/Client/Catalog Client), `ui`(Action/Script/Page/Macro), `api`(Scripted REST/Processor), `security`(ACL, 기본 스크립트 있는 것만), `admin`(Fix Script/Scheduled Job/Script Action/Notification/Transform) |
| `download_table_schema` | sys_dictionary 필드 정의 |

모든 다운로드는 소스 전문을 파일로 저장하고, LLM에는 요약만 반환합니다.

---

## 스킬

스킬은 LLM이 MCP 도구를 어떤 순서로 사용할지 정리한 작업 지침입니다. 승인 절차, 서브에이전트에 맡길 작업, 컨텍스트를 아끼는 방법이 들어 있습니다.

| | 도구만 사용 | 스킬과 함께 사용 |
|---|---|---|
| 안전성 | LLM의 판단에 의존 | 정해진 절차를 따름(비교 → 미리보기 → 승인 → 적용) |
| 토큰 | 소스 전문이 대화에 들어감 | 서브에이전트가 처리하고 요약만 전달 |
| 정확도 | 도구 순서를 추측 | 검증된 순서로 실행 |
| 되돌리기 | 따로 챙겨야 함 | ServiceNow의 버전 기록(Versions 탭, 업데이트 세트) 활용 |

### 스킬 설치

```bash
# Claude Code
servicenow-mcp-skills claude

# OpenAI Codex
servicenow-mcp-skills codex

# OpenCode
servicenow-mcp-skills opencode

# Antigravity
servicenow-mcp-skills antigravity

# 설치 없이 바로 실행 (mac/Linux)
uvx --from mfa-servicenow-mcp servicenow-mcp-skills claude
```

이 저장소의 `skills/` 폴더에서 10개 스킬 파일을 받아 프로젝트 안의 LLM 폴더에 설치합니다. 인증이나 추가 설정은 필요하지 않습니다.

> Windows의 보안 정책이 `servicenow-mcp-skills`를 차단하면 다음 명령을 사용하세요. 동작은 같습니다.
>
> ```bash
> python -m servicenow_mcp.setup_skills claude
> ```

| 클라이언트 | 설치 경로 | 적용 시점 |
|-----------|----------|----------|
| Claude Code | `.claude/commands/servicenow/` | 다음에 시작할 때 `/servicenow` 명령으로 표시 |
| OpenAI Codex | `.codex/skills/servicenow/` | 다음 에이전트 세션부터 |
| OpenCode | `.opencode/skills/servicenow/` | 다음 세션부터 |
| Antigravity | `.gemini/antigravity/skills/servicenow/` | 다음 세션부터 |

**동작 방식:** 스킬은 메타데이터(YAML)와 작업 지침으로 된 Markdown 파일입니다. LLM 클라이언트가 설치 경로에서 파일을 읽어 명령이나 스킬로 제공합니다.

**업데이트:** 설치 명령을 다시 실행하면 기존 파일을 모두 새 파일로 바꿉니다.

**삭제:** 설치된 폴더를 지웁니다(예: `rm -rf .claude/commands/servicenow/`).

### 스킬 종류

| 분류 | 스킬 수 | 내용 |
|----------|---------|------|
| `analyze/` | 3 | **로컬 소스 검수**, **조회 조건 검증**, **데이터 질의와 일괄 변경** |
| `explore/` | 3 | **테이블이 바뀔 때 실행되는 로직 추적**, **레코드 하나의 변경 이력 재구성**, **자산·CMDB·ITOM 테이블 지도** |
| `manage/` | 4 | **앱 소스 다운로드**, **로컬 동기화**(diff와 충돌 확인 후 푸시), **Flow Designer 작성**, **화면 테스트 증적** |

### 스킬 메타데이터

각 스킬에는 LLM이 실행 방법을 정할 때 참고하는 정보가 들어 있습니다.

```yaml
context_cost: low|medium|high    # high면 서브에이전트에 맡김
safety_level: none|confirm|staged # staged면 비교, 미리보기, 적용을 모두 거침
delegatable: true|false           # 서브에이전트가 실행할 수 있는지
triggers: ["위젯 분석", "analyze widget"]  # 스킬을 불러올 표현
```

전체 스킬은 [skills/SKILL.md](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/skills/SKILL.md)에서 확인할 수 있습니다.

### MCP 리소스로 스킬 읽기

서버는 스킬을 **MCP 리소스**로도 제공합니다. 클라이언트에 따로 설치하지 않아도, MCP를 지원하는 클라이언트라면 필요할 때 목록을 보고 읽을 수 있습니다.

```
# 스킬 가이드 목록 조회
list_resources → skill://manage/local-sync, skill://manage/app-source-download, ...

# 특정 가이드 읽기
read_resource("skill://manage/local-sync") → 승인 절차를 포함한 전체 지침
```

관련 스킬이 있는 도구의 설명에는 `→ skill://...` 표시가 붙습니다. 클라이언트가 **직접 읽기 전까지는** 본문이 토큰을 사용하지 않습니다.

| | 설치한 스킬 | MCP 리소스 |
|------|------------------|-----------|
| 준비 | 설치 명령 실행 | 필요 없음 |
| 토큰 사용 | 클라이언트가 불러올 때 | 읽을 때만 |
| 찾는 방법 | 슬래시 명령, 자동 선택 | `list_resources` |
| 적합한 경우 | 명령으로 자주 사용할 때 | 필요할 때 참고할 때 |

## Docker

API Key 인증을 사용합니다. 브라우저 인증은 로그인 화면을 띄워야 하므로 컨테이너에서 사용할 수 없습니다.

```bash
docker run -it --rm \
  -e SERVICENOW_INSTANCE_URL=https://your-instance.service-now.com \
  -e SERVICENOW_AUTH_TYPE=api_key \
  -e SERVICENOW_API_KEY=your-api-key \
  ghcr.io/jshsakura/mfa-servicenow-mcp:latest
```

이미지를 직접 빌드하는 방법은 [클라이언트 설정 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.ko.md)의 Docker 항목을 참고하세요.

## 개발용 설치

소스를 직접 수정하려면 다음과 같이 설치합니다.

```bash
git clone https://github.com/jshsakura/mfa-servicenow-mcp.git
cd mfa-servicenow-mcp

uv venv
uv pip install -e ".[browser,dev]"
uvx --with playwright playwright install chromium
```

### 테스트 실행

```bash
uv run pytest
```

### 코드 검사와 서식 정리

```bash
uv run black src/ tests/
uv run isort src/ tests/
uv run ruff check src/ tests/
uv run mypy src/
```

### 빌드

```bash
uv build
```

> Windows에서는 [Windows 설치 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/WINDOWS_INSTALL.ko.md)를 참고하세요.

---

## 상세 문서

- [LLM 설정 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/llm-setup.md): AI에게 설치를 맡길 때 사용하는 안내
- [클라이언트 설정 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/CLIENT_SETUP.ko.md): 클라이언트별 설치 방법과 설정 예시
- [도구 목록](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/TOOL_INVENTORY.ko.md): 분류와 패키지별 전체 도구
- [Windows 설치 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/WINDOWS_INSTALL.ko.md)
- [서비스 카탈로그 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/catalog.ko.md): 카탈로그 카테고리·항목·변수
- [변경 관리 가이드](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/change_management.ko.md): 변경 요청의 진행 단계와 승인
- [워크플로우 관리](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/docs/workflow_management.ko.md): 기존 워크플로우와 Flow Designer 도구
- [English README](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/README.md)

---

## 관련 프로젝트 및 참고

- 일부 도구는 기존의 ServiceNow MCP 구현을 정리하고 다시 구성한 것입니다. 지금은 여러 동작을 묶은 `manage_*` 도구를 중심으로 제공합니다([tool_utils.py](https://github.com/jshsakura/mfa-servicenow-mcp/blob/main/src/servicenow_mcp/utils/tool_utils.py)).
- 이 프로젝트는 변경 내용을 먼저 확인하고 안전하게 적용하는 데 중점을 둡니다. 모든 쓰기는 승인과 쓰기 가드를 거치고, 소스를 올리기 전에는 서버의 현재 내용과 비교합니다.

---

## 라이선스

Apache License 2.0
