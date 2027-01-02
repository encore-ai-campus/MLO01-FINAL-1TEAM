# 업무톡 API 명세와 검증 기준 (v1.0)

- **판** v1.7 · 2027-01-02 (`origin/dev` `1efc7e0d8` 기준)
- **기준 커밋**: `dev` (`1efc7e0d8`) — `rag_api` OpenAPI 3.1.0 (**76경로 · 81연산**) · `rag_pipeline` OpenAPI 3.1.0 (**4경로 · 4연산**) · MCP `tools/list` (**2도구**).
- **검증 근거**: OpenAPI 계약 자동 시험(`tests/unit/test_openapi_paths.py`, `test_openapi_responses.py`) 및 실권한 PG 17 통합 검증 `[통과]`, 로컬 전체 리허설(`https://127.0.0.1:8443`) 라이브 Swagger 대조 및 E2E 교차 검증 `[통과]`.
- 요청 · 응답 · 오류 세부 사항은 기능별 명세([docs/api/](api/))와 공통 규칙([공통 규칙](api/common.md))을 따릅니다.

## 1. v1.0 구현 및 Swagger 검증 완료 경로 (총 30개 업무 REST + MCP 2도구)

아래 30개 업무 경로(APP 27 + PIPE 3)는 구현 · 코드 검토 · OpenAPI 3.1.0 Swagger 검증이 모두 완료된 v1.0 정식 계약 범위이며, 2절의 후속 경로까지 포함해 모두 `dev` (`1efc7e0d8`)에 반영돼 있습니다.

| 앱 | 메서드와 경로 | 요청 · 응답 명세 | 반영 상태 |
| --- | --- | --- | --- |
| APP | `POST /api/v1/search/documents` | [문서·용어 검색](api/search_documents.md) | `dev` + `#125` · `#143` · PR B |
| APP | `POST /api/v1/search/archive` | [이전 자료 검색](api/search_archive.md) | `#127` · `#141` |
| APP | `POST /api/v1/qa/answers` | [AI 답변](api/qa_answer.md) | `dev` + `#127` · `#149` |
| APP | `GET /api/v1/documents/{doc_id}` | [원문 보기](api/documents_view.md) | `dev` + `#127` |
| APP | `GET /api/v1/ojt/questions` | [OJT 추천 질문 보기](api/settings.md#21-보기) | `#149` |
| APP | `POST /api/v1/feedback` | [신고 접수](api/feedback.md#2-접수) | `#127` |
| APP | `GET /admin/v1/feedback` | [신고 검수 목록](api/feedback.md#3-검수-목록) | `#127` |
| APP | `GET /admin/v1/documents` | [문서 관리 — 목록](api/documents_admin.md#31-목록) | `#145` |
| APP | `GET /admin/v1/documents/{doc_id}` | [문서 관리 — 상세](api/documents_admin.md#32-상세) | `#145` |
| APP | `GET /admin/v1/documents/{doc_id}/versions/{version_id}/diff` | [문서 관리 — 변경점](api/documents_admin.md#33-검수-변경점) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/versions/{version_id}/approve` | [문서 관리 — 승인](api/documents_admin.md#41-승인) | `#147` |
| APP | `POST /admin/v1/documents/{doc_id}/versions/{version_id}/reject` | [문서 관리 — 반려](api/documents_admin.md#42-반려) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/abandon` | [문서 관리 — 버림](api/documents_admin.md#43-반려된-새-문서-버림) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/unpublish` | [문서 관리 — 급히 내리기](api/documents_admin.md#51-급히-내리기) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/extend` | [문서 관리 — 효력 연장](api/documents_admin.md#52-연장) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/expire` | [문서 관리 — 효력 종료](api/documents_admin.md#53-종료) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/verify` | [문서 관리 — 담당자 확인](api/documents_admin.md#54-담당자-확인) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/rollback` | [문서 관리 — 되돌리기](api/documents_admin.md#61-되돌리기) | `#147` |
| APP | `POST /admin/v1/documents/{doc_id}/reactivate` | [문서 관리 — 되살리기](api/documents_admin.md#62-되살리기) | `#147` |
| APP | `GET /admin/v1/documents/restore-jobs/{job_id}` | [문서 관리 — 복원 결과](api/documents_admin.md#63-복원-결과) | `#147` |
| APP | `PATCH /admin/v1/documents/{doc_id}/acl` | [문서 관리 — 열람 값 · 소관 부서 변경](api/documents_admin.md#71-열람-값--소관-부서-변경) | `#145` |
| APP | `POST /admin/v1/documents/{doc_id}/acl/rollback` | [문서 관리 — 열람 값 되돌리기](api/documents_admin.md#72-열람-값--소관-부서-되돌리기) | `#145` |
| APP | `PUT /admin/v1/documents/{doc_id}/discoverable` | [문서 관리 — 존재 공개](api/documents_admin.md#73-존재-공개-표시) | `#145` |
| APP | `PUT /admin/v1/departments/{dept_code}/ojt-questions` | [부서 OJT 추천 질문 수정](api/settings.md#22-부서-ojt-추천-질문-고치기) | `#149` |
| APP | `PUT /admin/v1/ojt/public-questions` | [공개 OJT 추천 질문 수정](api/settings.md#23-공개-ojt-추천-질문-고치기) | `#149` |
| APP | `GET /admin/v1/packs` | [업무 팩 조회 · 반영 상태 확인](api/settings.md#31-보기--반영-상태-재확인) | `#127` · `#149` |
| APP | `PUT /admin/v1/packs/active` | [업무 팩 전환](api/settings.md#32-전환) | `#149` |
| PIPE | `POST /admin/v1/ingestion/uploads` | [문서 업로드](api/ingestion_uploads.md#2-올리기-요청) | `dev` + `#125` · `#147` |
| PIPE | `GET /admin/v1/ingestion/uploads/{job_id}` | [진행 상태 조회](api/ingestion_uploads.md#41-조회-폴링) | `dev` + `#125` |
| PIPE | `GET /admin/v1/ingestion/uploads/{job_id}/events` | [진행 상태 이벤트(SSE)](api/ingestion_uploads.md#42-이벤트-sse) | `dev` + `#125` |

### 기계 검증 스키마 (Swagger · MCP)
- 실행 중인 앱의 Swagger UI는 각 앱의 `/docs`, 원본 스키마는 `/openapi.json`입니다. 아래 사본은 `dev` (`1efc7e0d8`) 기준으로 추출한 스키마입니다.
  - [APP OpenAPI 3.1.0 (76경로 · 81연산)](api/schemas/OpenAPI_APP.json)
  - [PIPE OpenAPI 3.1.0 (4경로 · 4연산)](api/schemas/OpenAPI_PIPE.json)
  - [MCP 로컬 도구 목록 JSON (2도구)](api/schemas/MCP_도구목록_로컬.json) · [MCP 명세](api/mcp.md)
- **별도 소관 · 내부 비노출 경로 (OpenAPI 밖)**:
  - **인증 · 계정 운영 (보안 소관)**: `/api/v1/auth/*` (`dev` LOCAL 세션·가입 승인 7경로: 로그인 · 로그아웃 · 내 정보 · 신청 상태 · 신청 등록 · 신청 목록 · 승인). 첫 비밀번호를 정하는 링크와 그 검토의 경로는 아직 없습니다. DB 쪽 제안 SQL 만 있습니다. 보안 인증 모듈을 함께 마운트한 배포(예: 로컬 리허설 APP Swagger)에서는 업무 경로와 함께 노출됩니다.
  - **웹 UI 보조 · 내부 동기화 · 헬스 (`include_in_schema=False`)**: `GET /api/v1/ui/context` (웹 UI `#152` 연계), `POST /internal/v1/settings/sync` (`#149` APP→PIPE 내부 TLS 전용, 외부 Nginx 차단), `GET /health` (APP), `GET /healthz` (PIPE. 둘 다 DB 가 살아 있으면 `200`, 죽었으면 `503` 과 `reason: ["db"]`. 접수 앱은 원본 저장소가 죽어도 `503` 과 `reason: ["original_store"]`. `architecture.md` 7.5절), `GET /metrics` (APP · PIPE. 로그인 없이 요청 수 · 거부 횟수 같은 수치를 내므로 **앞단이 바깥에 열지 않게 막습니다**).

## 2. v1.0 이후 확장 경로 (`dev` 반영 완료)

아래는 v1.0 이후 추가된 확장 경로이며, 모두 구현 · 검토를 마치고 `dev` (`1efc7e0d8`)에 병합 완료되었습니다. 신고 처리와 용어 사전 내용 수정은 서버 DB 에 열 권한 증분 `20261221_01` 이 들어가 있어야 합니다.

| 기능 | 메서드 · 경로 | 상태 |
| --- | --- | --- |
| [용어 사전](api/ontology_concepts.md) (4) | `GET /admin/v1/ontology/concepts`, `POST /admin/v1/ontology/concepts`, `PATCH /admin/v1/ontology/concepts/{concept_id}`, `POST /admin/v1/ontology/concepts/{concept_id}/revoke` | `dev` 병합(`#215`) |
| [사전에 없는 용어](api/ontology_concepts.md#35-사전에-없는-용어) (1) | `GET /admin/v1/ontology/unregistered-terms` | `dev` 병합(`1efc7e0d8`) |
| [사전 후보 검수](api/ontology_candidates.md) (4) | `GET /admin/v1/ontology/candidates`, `GET /admin/v1/ontology/candidates/{task_id}`, `POST /admin/v1/ontology/candidates/{task_id}/approve`, `POST /admin/v1/ontology/candidates/{task_id}/reject` | `dev` 병합(`#215`) |
| [사전 변경 요청](api/ontology_requests.md) (3) | `POST /admin/v1/ontology/requests`, `GET /admin/v1/ontology/requests/mine`, `GET /admin/v1/ontology/requests/concepts` | `dev` 병합(`#215`) |
| [신고 후속](api/feedback.md#4-상세) (3) | `GET /admin/v1/feedback/{feedback_id}`, `PATCH /admin/v1/feedback/{feedback_id}`, `GET /admin/v1/feedback/golden-candidates/export` | `dev` 병합(`#212`) |
| [감사 로그](api/audit_logs.md) (2) | `GET /admin/v1/audit-logs`, `GET /admin/v1/audit-logs/export` | `dev` 병합(`#209`) |
| [정책 설정](api/policy_settings.md) (2) | `GET /admin/v1/settings/policies`, `PUT /admin/v1/settings/policies/{key}` | `dev` 병합(`#205`) |
| [계정의 역할 · 이용 종료일 · 부서 권한](api/accounts.md) (8) | `GET /admin/v1/accounts`, `PUT /admin/v1/accounts/{user_id}/role`, `PUT /admin/v1/accounts/{user_id}/access-end-date`, `POST /admin/v1/accounts/{user_id}/reactivate`, `POST /admin/v1/accounts/{user_id}/deactivate`, `PATCH /admin/v1/accounts/{user_id}/extra-depts`, `POST /admin/v1/accounts/{user_id}/dept-grants`, `POST /admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke` | `dev` 병합(`1efc7e0d8`) |
| [규정 충돌 쌍과 충돌 후보](api/conflicts.md) (9) | `GET /admin/v1/conflicts`, `POST /admin/v1/conflicts`, `PATCH /admin/v1/conflicts/{conflict_id}`, `POST /admin/v1/conflicts/{conflict_id}/confirm`, `POST /admin/v1/conflicts/{conflict_id}/revoke`, `GET /admin/v1/conflicts/candidates`, `GET /admin/v1/conflicts/candidates/{task_id}`, `POST /admin/v1/conflicts/candidates/{task_id}/approve`, `POST /admin/v1/conflicts/candidates/{task_id}/reject` | `dev` 병합(`1efc7e0d8`) |
| [부서와 임시 조직](api/departments.md) (3) | `GET /admin/v1/departments`, `POST /admin/v1/departments`, `PATCH /admin/v1/departments/{dept_code}` | `dev` 병합(`1efc7e0d8`) |
| [반려된 판의 원본 받기](api/ingestion_uploads.md#45-반려된-판의-원본-받기) (1, 접수 앱) | `GET /admin/v1/ingestion/uploads/{doc_id}/versions/{version_id}/original` | `dev` 병합(`1efc7e0d8`) |
| [할 일의 목록과 답](api/review_tasks.md) (3) | `GET /admin/v1/review-tasks`, `GET /admin/v1/review-tasks/{task_id}`, `POST /admin/v1/review-tasks/{task_id}/decision` | `dev` 병합(`1efc7e0d8`) |
| [지난 판 비교](api/documents_view.md#6-지난-판-비교) (1) | `GET /api/v1/documents/{doc_id}/compare` | `dev` 병합(`1efc7e0d8`) |
| [지식 관계](api/ontology_relations.md) (3) | `GET /admin/v1/ontology/relations`, `POST /admin/v1/ontology/relations/{assertion_id}/revoke`, `POST /admin/v1/ontology/relations/{assertion_id}/restore` | `dev` 병합(`1efc7e0d8`) |
| [관계 종류](api/ontology_relations.md#4-관계-종류) (3) | `GET /admin/v1/ontology/relation-types`, `POST /admin/v1/ontology/relation-types`, `PATCH /admin/v1/ontology/relation-types/{relation_type}` | `dev` 병합(`1efc7e0d8`) |
| [법령 조회](api/laws.md) (2) | `GET /api/v1/laws`, `GET /api/v1/laws/{law_id}` | `dev` 병합(`1efc7e0d8`) |
| [캡처에서 글자 뽑기](api/capture_text.md) (1) | `POST /api/v1/capture/text` | `dev` 병합(`1efc7e0d8`). 글자 읽기 서버를 세우기 전에는 켤 수 없음 |
| [바뀐 글 받기](api/documents_admin.md) (1) | `GET /admin/v1/documents/{doc_id}/versions/{version_id}/markdown` | `dev` 병합(`1efc7e0d8`) |
| [고칠 수 있는 추천 질문 조회](api/settings.md#24-고칠-수-있는-추천-질문-보기) (1) | `GET /admin/v1/ojt/questions` | `dev` 병합(`1efc7e0d8`) |

사규 빌더의 발행 버튼은 현재 PIPE 업로드를 사용합니다. 초안 생성 등 확장 경로는 정책과 화면 계약을 정하는 단계입니다. 검토 작업(`review_task`)을 모은 목록은 위의 할 일 목록이고, 답하는 것은 종류마다의 경로입니다. 제 화면이 없는 두 종류(부서에 추천한 문서, 바뀐 법을 가리키는 사규)만 할 일의 경로로 답합니다.

## 3. API 명세 검증 기준

1. 전달 기준 커밋과 설정 프로필을 기록하고, 앱이 생성한 `/openapi.json`과 문서의 메서드 · 경로 · 필드 · 상태 코드 · 오류 계약을 `tests/unit/test_openapi_paths.py` · `test_openapi_responses.py`로 자동 대조합니다.
2. 구현된 경로는 정상 · 권한 · 실패 응답(JSON 스키마, 상태 코드, 응답 헤더, SSE `status` 이벤트와 `JobView` 본문)을 단위 · 실권한 PG 17 통합 시험과 로컬 전체 리허설로 확인합니다.
3. 팀 인증 · 권한, 대상 DB, 프록시와 운영 설정 적용 결과를 인수할 때 같은 요청을 재확인합니다. 대상 DB 는 v2.4 동결선에, 올리는 코드에 든 증분(`infra/database/migrations/v2.1/`)을 번호 차례로 모두 넣은 것입니다.
   - `dev` (`1efc7e0d8`)는 `20261231_13` (`rag-v2.4.45.json`)까지 포함합니다. `20261220_02` 가 없으면 추천 질문과 정책 설정의 저장이 `503` 이며, **`20261231_02` 가 없으면 APP 도 PIPE 도 시작하지 않습니다.** 증분을 먼저 넣고 앱을 올립니다.

## 4. 변경 기록

- **2027-01-02 (v1.7)**: `origin/dev` (`1efc7e0d8`) 병합 결과를 반영해 모든 확장 경로 상태를 갱신하고, OpenAPI 사본 수치를 APP 76경로(81연산) · PIPE 4경로(4연산)로 맞췄습니다.

- **2026-12-29 (v1.6)**: 경로는 늘지 않았습니다. 변경점의 `findings`, 급여가 걸린 판의 승인 사유, 신고 글의 개인정보, 스캔한 PDF, 새 정책 설정 셋이 달라졌습니다. 상태 주소 둘이 DB 까지 봅니다. OpenAPI 사본 둘을 이 코드로 다시 뽑아 캡처에서 글자 뽑기도 들어갔습니다.

- **2026-12-28 (v1.5)**: 후속 경로에 캡처에서 글자 뽑기를 더했습니다. OpenAPI 사본에는 아직 없습니다.

- **2026-12-28 (v1.4)**: 후속 경로에 부서와 임시 조직, 할 일의 상세와 답, 관계 종류, 사전에 없는 용어를 더했습니다. OpenAPI 사본에는 아직 없습니다.

- **2026-12-28 (v1.3)**: 후속 경로에 할 일 목록과 지난 판 비교를 더했습니다. OpenAPI 사본에는 아직 없습니다.

- **2026-12-28 (v1.2)**: 후속 경로에 규정 충돌 쌍과 충돌 후보, 지식 관계를 더했습니다. 경로의 수는 표의 괄호에만 적습니다.

- **2026-12-28 (v1.1)**: 후속 경로의 수(26개), 아직 없는 비밀번호 경로, `/metrics`, 인수할 DB 의 증분, 깨진 제목 링크를 바로잡았습니다. 명세가 `dev` 가 아니라 모두 합친 코드를 적는다는 것을 1절에 밝혔습니다. 기능별 명세를 지금 코드에 맞췄습니다(각 명세의 "바뀐 곳").

- **2026-12-27**: 후속 경로를 26개로 맞추고(계정의 역할과 이용 종료일 · 법령 조회 · 바뀐 글 받기 · 추천 질문 조회), OpenAPI 사본을 모두 합친 코드에서 다시 뽑았습니다.

- **2026-12-23**: 후속 경로의 상태를 `dev` 병합 결과(`#209` · `#212`)에 맞추고, 사전 후보 검수 4경로와 사전 변경 요청 3경로, 정책 설정 2경로의 명세를 더했습니다.

- **2026-12-10 (v1.0)**: API 1.0 전체 30개 업무 REST 경로(APP 27 + PIPE 3)와 MCP 2도구(`from_ojt` 포함)의 구현 · 코드 검토 · Swagger(OpenAPI 3.1.0) 검증 완료를 반영해 v1.0으로 승격했습니다. 최신 기계 검증 스키마 3종을 `api/schemas/`에 배치하고, 미구현 9개 경로만 2절 후속 계약 초안으로 분리했습니다. (이전 0.x 판은 `legacy/docs/api_20261210_v0x/`에 백업 보관)
- 2026-12-06: 검증된 로컬 MCP 검색 · AI 답변의 도구 스키마와 실제 응답을 연결했습니다.
- 2026-12-05: 승인된 관리자용 업무 팩 조회를 후속 검증에 추가하고, 구현 상태와 Swagger 설명을 당시 APP · PIPE 기준으로 갱신했습니다.
- 2026-12-04: 신고 검수 목록 · 신고 접수 · 공용 YAML 한도 · 이전 자료 검색 v0.4의 로컬 구현과 독립 검토 결과를 반영했습니다.
- 2026-12-02: 초기 기획 검토 회신 반영 및 관리 기능 명세 첫 판 작성.
- 2026-12-01: 약속서 00 · 03A · 03B · 03D · 03E를 API 명세로 이관.
