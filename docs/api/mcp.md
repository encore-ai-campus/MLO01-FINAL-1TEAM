# 업무톡 인바운드 MCP 명세 (v1.0)

- **판** v1.2 · 2026-12-29
- **적용 범위** 로컬 루프백 `POST /internal/mcp` 2개 도구(`search_documents_v1`, `qa_answer_v1`) 구현 · 계약/통합 검증 완료(`#127` · `#149` `from_ojt` 반영 · PR B 6상태 장애 격리 정합, `dev` 병합 완료). [도구 목록 JSON](schemas/MCP_도구목록_로컬.json)

## 1. 연결과 인증

APP 팩토리 `create_app(mcp_auth_resolver=...)`에 인증 콜백을 전달하면 로컬 루프백의 `POST /internal/mcp`를 쓸 수 있습니다. 현재 구현은 APP에서 보는 `request.client.host`와 SDK의 `Host` · `Origin`을 루프백 범위로 검사합니다. SDK 선택 요구사항은 `requirements-mcp.txt`이고, 검증에 사용한 SDK는 `mcp==2.3.0`입니다. 기본 팩토리로 실행한 APP은 SDK 미설치 상태에서도 기동하며 해당 경로는 `404`입니다.

Streamable HTTP의 `2026-07-28` 규격을 사용합니다. 공식 클라이언트에서 `server/discover` → `tools/list` → `tools/call`을 사용합니다. 각 POST는 `MCP-Protocol-Version: 2026-07-28` 헤더를 한 번 보내고, SDK가 RPC 메서드 · 도구 이름의 전송 메타데이터를 구성합니다. 요청은 JSON이며 성공 응답은 세션 ID 없이 단일 JSON 객체로 돌아옵니다. [Streamable HTTP 명세](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)

MCP 요청마다 인증 콜백이 시스템 자격 증명을 검증합니다. 콜백에 전달하는 `Request`는 헤더 · 연결 정보와 APP 상태를 읽을 수 있습니다. 본문 수신은 인증 통과 뒤 SDK가 맡습니다. `X-User-Token`이 생략되면 검증된 시스템 주체만 허용하고, 헤더가 한 개 있으면 그 토큰으로 확인한 사용자만 허용합니다. 사용자 토큰의 꼴은 아직 정하지 않았습니다. 웹 로그인은 토큰을 주지 않고 세션 쿠키만 줍니다([공통 규칙](common.md#2-인증)). 누락 · 만료 · 위조 자격 증명, 빈 값 · 중복 사용자 헤더, 헤더와 인증 주체의 불일치는 `401 UNAUTHENTICATED`입니다. 실제 시스템 토큰의 전달 규격과 검증은 보안 · 인프라 연동 계약에서 확인합니다. [공통 인증 규칙](common.md#2-인증)

## 2. 도구 계약

| 도구 | 입출력 | 사용할 수 있는 주체 |
| --- | --- | --- |
| `search_documents_v1` | `SearchRequest` · `SearchResponse`를 공유합니다. `query`와 선택적인 부서 · 문서 유형 · 개수 · 커서는 검색 명세를 따릅니다. | 시스템 단독은 `PUBLIC` · `ALL_EMP`. 승인 전 · 보완 요청 · 거절 사용자는 `PUBLIC`. 승인 사용자는 자기 계정의 열람 범위입니다. [검색 계약](search_documents.md) |
| `qa_answer_v1` | `QARequest` · `QAResponse`를 공유합니다. `question`과 선택적인 `doc_ids`, `previous_query`, `history`(앞 대화. 이어 묻는 질문에 보냅니다. 모양은 [AI 답변](qa_answer.md) 2절), `from_ojt`(엄격 불리언 `StrictBool`, 기본 `false`, 참이면 A급 제외)를 받습니다. 응답의 `result`는 `answered`, `insufficient_evidence`, `fallback_excerpts` 중 하나입니다. | 시스템 자격 증명과 승인된 `ACTIVE` 사용자의 토큰을 모두 검증한 요청. [AI 답변 계약](qa_answer.md) |

성공한 도구 응답의 `result.structuredContent`는 REST 응답과 같은 JSON입니다. `result.content`의 텍스트에도 같은 객체가 담깁니다. `trace_id`는 요청별 값입니다. `tools/list`의 입력 · 출력 스키마는 공용 모델에서 생성하며, QA는 세 가지 `result`에 맞는 출력 스키마를 사용합니다. [검증된 도구 목록 JSON](schemas/MCP_도구목록_로컬.json)

질문 · 검색어 · 앞 대화의 개인정보도 REST와 같습니다. 거부하지 않고 쓰인 그대로 쓰며, 회사가 `input_pii_policy.questions`([정책 설정](policy_settings.md) 3.4)를 `mask`로 두면 가린 글을 씁니다.

호출 한도(D1)는 같은 사용자 UUID를 기능별로 셉니다. 한 직원의 REST 검색과 MCP 검색은 검색 카운터에 합산되고, 같은 직원의 REST QA와 MCP QA는 QA 카운터에 합산됩니다. 시스템 검색은 공용 검색 풀에서 셉니다. 설정은 기존 운영 YAML(`api_limits.yaml`)과 DB 정책을 사용합니다. [공통 D1 명세](common.md#44-서비스-api-호출-한도)

## 3. 오류 응답

| 발생 지점 | 응답 |
| --- | --- |
| 접속한 곳 | 같은 서버(루프백) 밖에서 온 요청은 인증보다 먼저 HTTP `403` 과 `error.code = FORBIDDEN`("로컬 MCP 요청만 허용합니다."). 토큰의 문제가 아닙니다. |
| 인증 관문 | HTTP `401 UNAUTHENTICATED`, 중지 계정 `403 ACCOUNT_INACTIVE`, 이용 종료일이 지난 계정 `403 ACCOUNT_EXPIRED`, 콜백 장애 · 잘못된 결과 `503 SERVICE_UNAVAILABLE`. |
| DB 가 죽은 동안 | 도구에 닿기 전에 서버의 입구에서 HTTP `503 SERVICE_UNAVAILABLE`. `isError` 로 오지 않습니다. |
| 메서드 · 호스트 · 오리진 | GET · DELETE는 HTTP `405`와 `Allow: POST`, 허용되지 않은 호스트는 `421`, 허용되지 않은 오리진은 `403`. |
| 프로토콜 버전 관문 | 누락 · 중복은 HTTP `400` · JSON-RPC `-32020`. 미지원 버전은 `400` · `-32022`와 `error.data.supported`. 본문 수신 전에 끝난 응답은 `id`가 생략됩니다. |
| 요청 본문 상한 | 선언된 길이와 실제 분할 전송의 상한 초과는 HTTP `413`. 상한은 REST 와 같은 회사 설정 `request_limits.max_body_bytes`(기본 64KiB)이고 재시작 없이 바뀝니다. 질문 · 검색어 길이도 REST 와 같습니다. |
| QA 사용 권한 | MCP 연결을 인증한 시스템 단독 요청의 QA 호출은 `isError: true`와 `UNAUTHENTICATED`. 검증된 승인 전 · 보완 요청 사용자에게는 `ACCOUNT_PENDING`, 거절 사용자에게는 `ACCOUNT_REJECTED`를 반환합니다. 이 검사는 도구 인수와 D1 집계에 앞섭니다. |
| 도구 인수 · 실행 | `result.isError: true`와 텍스트 JSON의 `error.code`, `message`, `trace_id`. 유효성 실패는 `VALIDATION_FAILED`, 호출 한도 초과는 `RATE_LIMITED`와 양의 `error.retry_after`(초), D1 저장소 · DB 연결 실패 · 검색 전 채널 장애는 `SERVICE_UNAVAILABLE`, 기타 실행 오류는 `INTERNAL_ERROR`. |

도구 실행 결과는 HTTP `200`으로 오며 업무 오류는 `isError` · `error.code`에서 확인합니다. 예를 들어 D1 한도 초과는 REST에서 HTTP `429`와 `Retry-After` 헤더이고, MCP에서는 `isError: true`와 `error.retry_after`입니다. 근거 부족과 대체 발췌는 성공 도구 응답입니다. 실제 응답과 조기 거부에는 `Cache-Control: no-store`를 확인했습니다.

## 4. 검증 범위와 운영 인수

일회용 PostgreSQL 17과 공식 SDK의 루프백 요청(`scripts/check_mcp.py` `contract` 8/8 · `integration` 5/5)으로 검증했습니다. 검색은 동일 APP · DB에서 REST와 MCP의 열람 범위, 결과 · 순서, 임베딩 대체 응답이 일치했고 생성 LLM 호출이 0건이었습니다. QA도 같은 APP · DB의 REST 응답과 선택 근거 · 인용 · 법령 참고 · 대체 발췌 · `from_ojt` A급 제외가 일치했습니다. 두 앱의 REST OpenAPI 원본은 기준과 바이트 단위로 일치합니다. [APP OpenAPI](schemas/OpenAPI_APP.json) · [PIPE OpenAPI](schemas/OpenAPI_PIPE.json)

운영 활성화는 보안 · 인프라 담당의 실제 시스템 토큰과 사용자 토큰 검증, 내부 URL · TLS · 신뢰 프록시 확인 뒤 진행합니다. 인용 원문은 기존 REST 경로에서 확인합니다. [원문 보기](documents_view.md) · 보안 · 인프라 인계 계약(내부 문서)

## 5. 바뀐 곳

- v1.2(2026-12-29). 질문 · 검색어 · 앞 대화의 개인정보가 REST와 같은 회사 설정을 따르는 것을 적음(2절).
- v1.1(2026-12-28). `qa_answer_v1` 이 앞 대화 `history` 를 받는 것, 루프백 밖에서 온 접속의 `403 FORBIDDEN` 을 적음. 사용자 토큰을 JWT 라고 적은 말을 바로잡음.
- v1.0(2026-12-10). `#149` `from_ojt`가 포함된 최신 `schemas/MCP_도구목록_로컬.json`과 `schemas/OpenAPI_{APP,PIPE}.json`으로 연결하고, PR B 검색 전 채널 장애 `SERVICE_UNAVAILABLE` 정합을 반영하며, 임시 `/private/tmp` 링크를 정리해 v1.0으로 승격했습니다.
- v0.2(2026-12-09). `qa_answer_v1`의 `from_ojt`(A급 제외)를 공용 `QARequest`에 반영했습니다.
- v0.1(2026-12-06). 로컬 인바운드 MCP 2도구 최초 검증판 작성.
