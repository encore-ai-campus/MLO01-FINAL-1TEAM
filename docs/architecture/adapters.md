# contracts · adapters — 입구 (REST · MCP · 웹 UI)

> 아키텍처 모듈 문서 · 초안 v0.8 · 2027-01-02 · 큰 틀은 [`architecture.md`](../architecture.md), 표기는 그 문서 §0

- **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 설명합니다. REST 경로(검색 · 답변 · 원문 · 관리 · 법령 · 계정 · 용어 사전 · 지식 관계 · 캡처), MCP, 화면(WEB 앱)이 모두 `dev` 에 포함되어 있습니다.
- **코드 위치**: `apps/rag_api/contracts/`, `apps/rag_api/adapters/rest/`, `adapters/mcp/`(`mcp_adapter`). 화면은 서버 앱 밖의 따로 뜨는 WEB 앱 `apps/ui/` 입니다. `apps/rag_api/adapters/ui/` 는 빈 폴더입니다.
- **하는 일**: 요청을 받아 계약(Operation)을 확인하고 기능 모듈을 부릅니다. 판정이나 데이터 접근은 하지 않습니다.
- **쓰는 데이터**: 없음
- **부르는 모듈**: 기능 모듈 `search`·`qa`·`documents`·`feedback`·`settings`·`audit`(감사 조회)·`laws`(법령 보기)·`accounts`(계정 찾기와 바꾸기)·`ontology_requests`(사전 변경 요청)·`knowledge`(규정 충돌 · 관계 · 부서)·`capture`(캡처에서 글자 뽑기).
- **앞단**: 인증 모듈(보안 담당)이 요청마다 `AuthContext` 를 만들어 넘깁니다(`auth.md` §1). 오류 본문은 `rag_shared.errors` 의 처리기가 `api/common.md` 4절 모양으로 만듭니다.

---

## 1. 계약 (`contracts`)

- 기능마다 Pydantic 입출력과 Operation 정의를 하나씩 둡니다. REST 와 MCP 가 그 계약에 붙는 어댑터이고, 화면은 REST 를 부릅니다(`architecture.md` §1.2 원칙 1).
- 대표 Operation 은 `search.documents`(검색)와 `qa.answer`(AI 답변)입니다. 두 기능은 지키는 약속(생성 LLM, 속도 목표, 대체 동작, 쓸 수 있는 계정, 호출 한도, 입출력 모양)이 달라 Operation 을 나눕니다. 함께 쓰는 찾기는 `knowledge_engine` 에 있습니다(`knowledge_engine.md` §1.2).
- 입력 한도(기본 질문 500자, `doc_ids` 10개 등, 회사 설정 `request_limits`)는 계약에서 먼저 막고, 넘으면 `422` 입니다.
- Operation 목록·응답 예시·오류 코드는 이 문서에 두지 않고 API 명세([`api.md`](../api.md) · `docs/api/*.md`)에서 관리합니다.

## 2. REST (`adapters/rest`)

- JSON 계약을 그대로 씁니다.
- **로그인은 세션 쿠키 하나입니다.** 로그인 모듈 기준으로 통일합니다. 로그인 모듈은 보안 담당의 것입니다.
  - 로그인하면 뜻이 없는 임의의 세션 번호를 쿠키로 줍니다(`HttpOnly`, `Secure`, `SameSite=Lax`). JWT 가 아니라서 쿠키를 풀어 역할이나 부서를 읽을 수 없습니다. 역할과 부서는 서버가 요청마다 DB 의 세션과 계정에서 읽습니다.
  - 세션은 마지막 일반 활동 요청부터 1시간입니다(환경 값 `AUTH_SESSION_IDLE_S`, 기본 3600초). 일반 활동 요청마다 연장되지만, `GET /api/v1/auth/me` · `GET /api/v1/ui/context` · `GET /admin/v1/packs`에 `X-Upmutok-Session: observe` 헤더를 붙인 자동 상태 조회(관찰 요청)는 유휴 만료 시각을 연장하지 않습니다.
  - 로그인 응답 본문에는 토큰이 없고, `Authorization` 헤더의 토큰은 읽지 않습니다. REST 를 직접 부르는 도구도 로그인해서 받은 쿠키를 보냅니다.
- **요청이 온 화면 확인**(`Origin`): 로그인 모듈의 바꾸기 요청(로그인 · 로그아웃 · 가입 신청 · 가입 승인)과 접수 앱의 바꾸기 요청은 정해 둔 화면 주소에서 온 것이 아니면 `403 INVALID_ORIGIN` 입니다.
  - **보안 · 인프라에 요청할 것**: 서버 앱의 업무 경로(문서 승인 · 내리기, 설정 저장, 역할 바꾸기 등)는 `Origin` 을 보지 않습니다. 공통 명세 2절은 쿠키로 온 바꾸기 요청을 모두 확인한다고 정했습니다. 지금은 앞의 WEB 앱이 확인하고 쿠키가 `SameSite=Lax` 입니다. 서버 앱을 바로 여는 회사에서는 걸러지지 않습니다.
- **정해지지 않은 것**: 만료된 세션으로 온 조회를 `401` 로 할지. 지금은 비로그인으로 낮춰 공개 문서만 보여 줍니다(보안 담당 협의 항목).

## 3. MCP (`adapters/mcp`, `mcp_adapter`)

- MCP 도구 호출을 같은 Operation 으로 바꿉니다. 별도 기능이 아닙니다.
- 도구는 둘입니다: `search_documents_v1`(검색)과 `qa_answer_v1`(AI 답변). 명세는 `docs/api/mcp.md` 입니다.
- 주소는 `POST /internal/mcp` 이고 **같은 컴퓨터에서 온 요청만** 받습니다. 서버 앱을 만들 때 인증 콜백(`create_app(mcp_auth_resolver=…)`)을 넘긴 설치에서만 켜집니다. 넘기지 않으면 이 주소는 없습니다(`404`).
- 요청마다 인증 콜백이 시스템 자격을 확인합니다. 콜백은 인증 모듈이 넘깁니다. 시스템만이면 열람 범위는 `{PUBLIC, ALL_EMP}` 이고 검색만 됩니다. `X-User-Token` 헤더로 사용자를 함께 확인한 요청은 그 사용자의 권한이고, AI 답변은 승인된 사용자만 됩니다(`auth.md` §1·§2).
- REST 와 MCP 가 같은 결과를 내는지 계약 테스트로 확인합니다(`architecture.md` §8).
- 같은 사람의 REST 와 MCP 호출은 한 호출 한도에 함께 셉니다(`docs/api/mcp.md` 2절).

## 4. 웹 UI (`apps/ui`, WEB 앱)

- 화면은 Jinja2 + htmx 로 만든 WEB 앱이고, 서버 앱 · 접수 앱과 따로 띄웁니다. 화면 라우트 · 템플릿 · 정적 파일이 모두 `apps/ui/` 에 있습니다. 프론트엔드 담당의 것입니다.
- WEB 앱은 서버 앱과 접수 앱을 **HTTP 로만** 부릅니다(`apps/ui/api_client.py`). 그래서 WEB → 서버 앱, WEB → 접수 앱의 길(주소 `APP_API_ORIGIN` · `PIPE_API_ORIGIN`, 방화벽, 인증서)이 있어야 합니다. DB 와 저장소에는 붙지 않습니다.
- 화면의 로그인은 2절의 세션 쿠키입니다. WEB 앱이 브라우저의 쿠키를 서버 앱과 접수 앱에 그대로 넘기고, 바꾸기 요청은 자기 주소에서 온 것인지 먼저 봅니다.
- 백엔드는 화면 코드를 고치지 않습니다. 화면에 필요한 것은 API 명세(`docs/api/`)로 넘깁니다.

## 5. 바뀐 곳

- v0.7(2026-12-28): 문서를 지금 코드에 맞춤. 화면은 HTTP 로 부르는 따로 된 WEB 앱, MCP 도구 둘과 켜지는 조건, 로그인은 세션 쿠키(JWT 아님), 부르는 모듈 목록. 서버 앱의 업무 경로가 `Origin` 을 보지 않는 것을 보안 · 인프라에 요청할 것으로 적음.
