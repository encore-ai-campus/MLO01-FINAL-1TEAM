# API 명세 — 용어 사전 편집 (관리 기능)

- **판** v1.5 · 2026-12-31(`dev` 병합 완료)
- **적용 범위** 용어 사전 5경로 구현 · 검토 완료(`#215`, `dev` 병합 완료). 사전에 없는 용어 목록(3.5), `restricted_doc_ids`(2절), 전사 관리자 및 회사 역할 설정 모두 `dev` 에 반영되어 있습니다(`api.md` 1절). 구현이 정한 세부는 7절.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 용어 사전(`ontology_concept`) 편집 API 는 `ADMIN` 기본 권한, 바꿀 때 `dict_update` 감사(대상 ID 와 `before` · `after` 기록)
  - 사전 수정 시 파이프라인 워커가 현행 문서 청크 토큰을 비동기 재태깅
  - `init_v2.1.sql` `ontology_concept`: 보안 등급 B · C · D 만, 등급과 열람 값의 짝(CHECK), 상태 `candidate` · `approved` · `revoked`, A급 문서에서 온 개념의 활성 금지(트리거)
  - 경계 계약(`boundary_contract.md`) 1.6(서버 계정 `rag_app` 의 `ontology_concept` `SELECT` · `INSERT` · `UPDATE`, `DELETE` 없음), 2.6(사전이 바뀌는 길), 2.7(질의 확장 조건)
  - 문서에 적혔는데 사전에 없는 용어를 뽑아 보임: 06 데이터 명세 43 · 71줄. 열 수 없는 B급 관련 문서는 번호와 열람 제한 표시만
  - 설계: `architecture/auth.md` 5절 관리 권한 표, `architecture/audit.md` 2절 `dict_update`, `architecture/settings.md` 2절
- **검토**: 서브기획(화면 4 관리자 콘솔의 사전 화면), 메인기획(입력 값 · 충돌 규칙)

## 1. 개요

- **화면**: 화면 4(관리자 콘솔)의 용어 사전
- **하는 일**: 사내 용어 사전의 개념을 보고, 더하고, 고치고, 회수합니다. 바꾸면 같은 트랜잭션에서 감사 로그 `dict_update` 를 한 줄 남깁니다. 문서에 적혔는데 사전에 없는 용어도 보여 줍니다(3.5).
- **받는 앱**: 서버(`rag_api`). 서버 계정 `rag_app` 이 `ontology_concept` 를 고칩니다(경계 계약 1.6).
- **누가 쓰나**: 전사 관리자와, 회사 설정 `feature_permissions`([정책 설정](policy_settings.md) 3.2)의 `edit_dictionary` 를 받은 사람. 기본은 `ADMIN` 만입니다. 그 밖의 역할(부서 관리자 포함)은 `403 ROLE_REQUIRED`, 로그인하지 않았으면 `401 UNAUTHENTICATED`, 승인 전 · 거절 · 막힌 계정과 이용 종료일이 지난 계정은 `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED`(`api/common.md` 2절)
- **반영 시점**: 서버들은 5초마다 사전 지문을 읽어 바뀌었으면 다시 올립니다(경계 계약 2.6). 그래서 용어 카드 · 용어 칩 · 존재 공개 안내 · 형태소 분석기 사용자 사전에는 몇 초 안에 반영됩니다. 동의어로 넓혀 찾기(질의 확장)는 기본이 켜져 있어, 끈 회사가 아니면 찾기 결과도 함께 달라집니다(회사 설정 `search_tuning.expansion.mode`, [정책 설정](policy_settings.md) 3.21).
- **문서 쪽 반영**: 이 API 는 청크를 고치지 않습니다(권한이 파이프라인 계정에만 있음). 파이프라인의 워커가 바뀐 표기가 든 현행 문서만 새 용어로 맞춥니다. 보통 몇 초이고, 문서가 많거나 흔한 낱말이면 수십 초까지 걸립니다. 그동안은 그 용어로 묻는 답이 "근거 부족"일 수 있습니다. 예를 들어 "법인카드 정산"을 더하면 질문은 곧바로 한 낱말로 읽히고, 문서는 조금 뒤에 따라옵니다. 이전 자료 검색에 쓰는 지난 판은 다음 날 새벽에 맞춰집니다.
- **이 명세 밖**
  - 부서 관리자의 사전 변경 요청 제출(`api/ontology_requests.md`)
  - 사전 후보의 승인 · 반려(`api/ontology_candidates.md`)
  - 회수한 개념을 되살리기
  - 관계 종류의 관리([지식 관계](ontology_relations.md) 4절)

## 2. 개념 모양

목록 · 추가 · 수정 · 회수의 응답에 같은 모양이 옵니다.

```json
{
  "concept_id": "CON-FIN-001",
  "canonical_term": "지출결의서",
  "synonyms": ["지결", "지출결의"],
  "description": "품의 · 검수 후 적격증빙을 첨부해 재무팀에 대금 지급과 경비 정산을 요청하는 회계 결재 문서",
  "term_type": "form",
  "dept_owner": "FIN",
  "related_doc_ids": ["IT-FIN-008"],
  "restricted_doc_ids": [],
  "knowledge_pack": "base",
  "security_level": "C",
  "allowed_depts": ["ALL_EMP"],
  "status": "approved",
  "is_active": true,
  "source_type": "pack",
  "source_doc_id": null,
  "dict_version": "v1.2"
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `concept_id` | string | 개념 ID. 64자 이하 |
| `canonical_term` | string | 대표어. 기본 128자 이하(회사 설정 `concept_term_max_chars`, 128보다 크게는 못 함) |
| `synonyms` | string[] | 동의어 · 약어. 각각 대표어와 같은 길이 이하, 기본 50개 이하(`concept_synonyms_max_items`) |
| `description` | string | 정의. 용어 카드에 보입니다. 기본 2,000자 이하(`concept_description_max_chars`) |
| `term_type` | string | `policy` · `form` · `process` · `jargon` |
| `dept_owner` | string | 해설의 부서(`department.dept_code`). 전사 공통은 `COMMON` 이고 비워 두지 않습니다 |
| `related_doc_ids` | string[] | 대표 사규 후보 문서 ID. 검색 때 열람 조건을 따로 통과해야 결과에 나옵니다 |
| `restricted_doc_ids` | string[] | `related_doc_ids` 가운데 **요청자가 열 수 없는 문서**. 화면은 번호와 "열람 제한"만 보이고 링크를 걸지 않습니다. 기본값에서는 비어 있습니다. 전사 관리자는 모든 문서를 열고, 그 밖의 사람(시스템 관리자 포함, 12-31 사용자)에게는 열 수 없는 B급 문서의 번호를 내지 않기 때문입니다(7절). 전에는 시스템 관리자가 B급 개념을 모두 받아 이 칸이 쓰였습니다. 볼 수 없는 A급은 여기에도 없습니다. 읽기만 하는 칸이라 추가 · 수정에 보내면 `422` 입니다 |
| `knowledge_pack` | string | `base` · `it_service` · `ecommerce` · `benchmark` |
| `security_level` | string | `B` · `C` · `D`. A급은 사전에 넣지 않습니다(`init_v2.1.sql`) |
| `allowed_depts` | string[] | 열람 · 질의 확장 허용 부서. 등급과 짝이 정해져 있습니다(3.2 3번) |
| `status` | string | `candidate` · `approved` · `revoked` |
| `is_active` | bool | 켜짐. 출처 문서가 A급이 되거나 닫히면 DB 가 끄고, 닫혔던 문서가 다시 열리면 `approved` 인 용어를 켭니다(트리거, [문서 관리](documents_admin.md) 6.2) |
| `source_type` | string | `pack`(데이터 팩) · `manual`(이 API) · `llm_approved`(후보 승인) |
| `source_doc_id` | string \| null | 개념이 나온 문서. 등급 · 열람 값은 그 문서보다 넓을 수 없습니다. 문서와 같은 값이면 문서를 따라 바뀌고, 더 좁게 정했으면 그대로 둡니다([문서 관리](documents_admin.md) 7.1) |
| `dict_version` | string | 사전 버전 표시(4절) |

- 질의 확장 · 용어 카드에 쓰이는 개념은 `status = 'approved'` · `is_active` · 요청자 열람 집합과 `allowed_depts` 가 겹치는 것뿐입니다(경계 계약 2.7).

## 3. 기능

### 3.1 목록

```
GET /admin/v1/ontology/concepts?status=approved&knowledge_pack=base&q=지결
```

| 쿼리 | 설명 |
|---|---|
| `status` | `candidate` · `approved` · `revoked` 중 하나. 없으면 모두 |
| `knowledge_pack` | 팩 하나. 없으면 모두 |
| `q` | 대표어 · 동의어에 이 글자가 들어간 개념(대소문자 무시). 기본 100자 이하(회사 설정 `concept_query_max_chars`) |

- 응답 `200`: `{"concepts": [개념, …], "trace_id": "…"}`. `concept_id` 순입니다.
- 전사 관리자는 모든 개념을 봅니다. 시스템 관리자를 비롯해 `edit_dictionary` 를 받은 사람은 볼 수 있는 문서의 개념만 봅니다("숨김"). B급 용어의 권한은 B급 문서와 같아, 시스템 관리자는 기본값에서 다른 부서 B급 문서와 A급 문서의 개념을 보지 않고 전 직원 문서와 자기 부서 B · C · D급 문서의 개념만 봅니다(자기 부서 A급은 `roles.ADMIN.grade_a` 를 부여한 경우에만).
- 쪽 나누기는 두지 않습니다. 사전 v1.2 가 39개념이고, 수천 개가 되면 `cursor` 를 더합니다.

### 3.2 추가

```
POST /admin/v1/ontology/concepts
```

```json
{
  "concept_id": "CON-OPS-010",
  "canonical_term": "구매품의서",
  "synonyms": ["구품"],
  "description": "구매 전에 목적 · 금액 · 업체를 적어 결재받는 문서",
  "term_type": "form",
  "dept_owner": "OPS",
  "related_doc_ids": ["IT-OPS-013"],
  "knowledge_pack": "base",
  "security_level": "C"
}
```

- 필수: `concept_id`, `canonical_term`, `description`. 나머지 기본값: `synonyms` `[]`, `term_type` 은 설정 `ontology_policy.create_defaults.term_type`(처음 값 `jargon`), `dept_owner` `COMMON`(전사 공통), `related_doc_ids` `[]`, `knowledge_pack` `base`, `security_level` 은 설정 `ontology_policy.create_defaults.security_level`(처음 값 `C`).
- 서버가 정하는 값: `status` `approved`, `is_active` `true`, `source_type` `manual`, `source_doc_id` `null`, `dict_version`(4절).
- 응답 `201`: 만든 개념.
- **입력 검사**(어기면 `422 VALIDATION_FAILED`, `error.field` 에 필드 이름)
  1. 글자 값은 앞뒤 공백을 지우고 NFC 로 맞춘 뒤 셉니다. 빈 값, 제어 문자(Cc)나 깨진 글자(짝 없는 서로게이트, Cs)가 든 값은 받지 않습니다.
  2. 동의어는 중복을 빼고, 대표어와 같은 동의어도 뺍니다(오류 아님).
  3. 등급과 열람 값의 짝: `C` → `["ALL_EMP"]`, `D` → `["PUBLIC"]` 이고 서버가 채웁니다(보내면 이 값과 같아야 함). `B` 는 `allowed_depts` 가 필수이고, 있는 부서 코드(`department`)만, `PUBLIC` · `ALL_EMP` 는 넣을 수 없습니다. `A` 는 받지 않습니다.
  4. `dept_owner` · `related_doc_ids` 는 있는 부서 · 문서만. `dept_owner` 에 `null` · 빈 값을 보내면 `422` 입니다(전사 공통은 `COMMON`). `concept_id` 는 `^[A-Z0-9][A-Z0-9-]{0,63}$`.
  5. 만들거나 고친 뒤 **자기가 볼 수 없게 되는 등급 · 열람 값**(`B` 의 `allowed_depts` 에 자기 부서가 없는 등)은 받지 않습니다(`error.field` = `allowed_depts`). 만든 개념이 바로 자기에게 `404` 가 되는 것을 막습니다. 전사 관리자는 해당 없음(12-31 사용자, #237 검토 4). DB 는 바뀌지 않고 감사도 남지 않습니다.
- **충돌**(`409 CONFLICT`)
  - 같은 `concept_id` 가 이미 있음(회수한 개념 포함)
  - 대표어나 동의어 하나가, 승인 · 활성인 다른 개념의 대표어 · 동의어와 같고(공백 · 대소문자 무시), 두 개념의 등급과 열람 값이 같음. 열람 범위가 다르면 같은 표기를 둘 수 있습니다(사전 v1.2 의 `CON-HR-002` C급 · `CON-HR-002B` B급 HR). `error.detail` 에 겹친 표기와 상대 `concept_id`.

### 3.3 수정

```
PATCH /admin/v1/ontology/concepts/{concept_id}
```

```json
{"synonyms": ["지결", "지출결의", "지출결의서 상신"]}
```

- 고칠 수 있는 필드: `canonical_term`, `synonyms`(통째로 바꿈), `description`, `term_type`, `dept_owner`, `related_doc_ids`, `knowledge_pack`, `security_level` · `allowed_depts`. 보낸 필드만 바꿉니다. 그 밖의 필드를 보내면 `422`.
- `source_doc_id` 가 있는 개념은 `security_level` · `allowed_depts` 를 고칠 수 없습니다(`422`). 출처 문서의 열람 값을 따르고, 문서가 바뀌면 DB 가 함께 고칩니다(트리거 `fn_sync_doc_acl_to_semantics`). 야간 LLM 후보에서 온 말이 든 용어는 문서를 넓혀도 좁은 채 남을 수 있습니다([문서 관리](documents_admin.md)의 열람 값 바꾸기). 넓히려면 회수하고 새로 추가합니다. 여기서 넓히면 B급 문서에서 온 용어가 권한 없는 사람의 질의를 넓히게 됩니다(경계 계약 2.7).
- 입력 검사 · 충돌은 3.2 와 같습니다.
- 회수한 개념은 고칠 수 없습니다(`409 CONFLICT`). 없는 개념은 `404 NOT_FOUND`.
- 바뀐 값이 없으면 `200` 이고 감사를 남기지 않습니다.
- 응답 `200`: 고친 개념.

### 3.4 회수

```
POST /admin/v1/ontology/concepts/{concept_id}/revoke
```

```json
{"reason": "부서 통합으로 쓰지 않는 약어"}
```

- `status` 를 `revoked` 로 바꿉니다. `is_active` 는 바꾸지 않습니다(`true` 그대로 — v2.4 에 회수 때 끄는 트리거도 서버 계정의 그 열 권한도 없음). 사전을 쓰는 곳은 모두 `status = 'approved' AND is_active` 로 거르므로 회수 즉시 빠집니다. 화면은 회수 여부를 `status` 로 보입니다. 행은 지우지 않습니다(서버 계정에 `DELETE` 없음, 경계 계약 1.6 · 4.12).
- `reason` 은 선택, 200자 이하(설정 `reason_max_chars`), 개인정보는 관리자 사유와 같은 두 단계(7절). 감사에만 남깁니다. 본문은 생략할 수 있습니다.
- 이미 회수했으면 `409 CONFLICT`(`CONCEPT_REVOKED`), 없거나 숨긴 개념이면 `404 NOT_FOUND`.
- 응답 `200`: 회수한 개념.

### 3.5 사전에 없는 용어

```
GET /admin/v1/ontology/unregistered-terms?limit=50
```

문서의 머리말에 용어(`glossary_terms`)로 적었는데 사전에 없는 말을, 적은 문서가 많은 순으로 보여 줍니다. 읽기만 합니다. 사전에 넣으려면 3.2 로 더합니다. 할 일로 올리지는 않습니다.

```json
{
  "terms": [
    {"term": "안심번호", "documents": 3, "doc_ids": ["CX-2", "CX-7", "HR-4"]},
    {"term": "SKU", "documents": 2, "doc_ids": ["LOG-1", "LOG-5"]}
  ],
  "trace_id": "adm-5f0c1b7e9a2d4c638e17b0d4a9f3c256"
}
```

| 쿼리 · 필드 | 설명 |
|---|---|
| `limit`(쿼리) | 1 ~ 200, 기본 50. 사전 후보 목록과 같은 회사 설정(`concept_candidate_limit_default` · `concept_candidate_limit_max`). 다음 쪽은 없습니다 |
| `terms[].term` | 문서에 적힌 말. 표기가 여럿이면 가장 많이 쓴 것 |
| `terms[].documents` | 이 말을 용어로 적은 현행 문서의 수. **요청자가 볼 수 있는 문서만** 셉니다 |
| `terms[].doc_ids` | 그 문서 가운데 다섯까지 |

- 띄어쓰기와 대소문자만 다른 말은 같은 말로 봅니다.
- 이미 사전의 대표어나 동의어인 말은 빠집니다. **회수한 용어도 빠집니다.** 쓰지 않기로 한 말을 다시 권하지 않으려는 것입니다.
- A급 문서와 외부 참고 사례(벤치마크)의 말은 세지 않습니다.
- **나오지 않는 문서가 있습니다.** 이 칸이 생기기 전에 올린 판, 머리말 없이 올린 Word · PDF 나 화면 입력으로 올린 문서에는 용어가 없습니다. 용어가 아주 많아 머리말이 길어진 문서도 용어 칸이 비어 있습니다. 목록이 비어도 사전이 다 갖춰졌다는 뜻이 아닙니다.
- 누가 쓰는지와 오류(`401` · `403` · `422` · `503`)는 다른 경로와 같습니다. 본 일은 감사에 남기지 않습니다.

## 4. 저장과 감사

- **한 트랜잭션**: 개념 행을 잠그고(`SELECT … FOR UPDATE`) 바꾼 뒤, 같은 트랜잭션에서 감사 로그 `dict_update` 를 한 줄 씁니다. 감사를 못 쓰면 바꾸지 않습니다(`architecture/audit.md` 2절 "같이").
- **감사 `detail_json`**: `concept_id`, `op`(`create` · `update` · `revoke`), `before` · `after`(바뀐 필드만. 추가는 `before` 가 `null`), 회수면 `reason`, 공통 `trace_id`. `actor_user_id` 는 요청자, `ip_address` 는 공통 규칙대로.
- **동시에 고칠 때**: 쓰기 세 경로는 처음에 사전 잠금을 잡아 팩 설치 · 문서 처리 게시와도 줄 서고(기다림만 생김), 행 잠금으로 차례대로 반영되며, 나중 요청이 앞 요청의 결과 위에 덮습니다. 화면이 낡은 값으로 덮지 않게 하는 버전 비교(`If-Match`)는 두지 않습니다.
- **`dict_version`**: 수정 · 회수는 그 행의 값을 그대로 둡니다. 추가는 지금 승인 · 활성 개념의 `dict_version` 중 가장 많이 쓰인 값(같으면 사전 순 뒤)을 씁니다. 행의 값이 그대로여도 답변 기록(`answer_run`)과 평가 결과에는 `<dict_version>@<사전 내용의 지문>` 으로 적어, 화면에서 고친 앞뒤가 다른 버전으로 남습니다.
- **OJT 답변 캐시**: 사전을 바꾸면 비우게 되어 있지만(`architecture/settings.md` 2절), 답변 캐시가 아직 없어 할 일이 없습니다.

## 5. 오류

| 상태 · 코드 | 언제 |
|---|---|
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` | 승인 전 · 거절 · 막힌 계정, 이용 종료일이 지난 계정 |
| `403 ROLE_REQUIRED` | 설정이 허용한 역할이 아님(1절) |
| `404 NOT_FOUND` | 없는 `concept_id`, 숨긴 개념(7절) |
| `409 CONFLICT` | `error.detail.reason`: `CONCEPT_EXISTS`(같은 ID — 회수 · 숨긴 개념 포함, 다른 정보 없음. 입력 검사(`422`)를 모두 지난 뒤에 봄), `TERM_CONFLICT`(`detail.term` = 이쪽 표기, `detail.concept_id` = 상대. 상대를 볼 수 없으면 번호가 없음), `CONCEPT_REVOKED`(회수한 개념 고치기 · 다시 회수) |
| `400 VALIDATION_FAILED` | `description` · 회수 `reason` 에 치명 개인정보(`error.field` · `issues`) |
| `422 VALIDATION_FAILED` | 3.2 입력 검사, 3.3 고칠 수 없는 필드(글자 정리 · 등급 짝 · 부서 · 문서 · ID 모양은 `error.field` 있음, 타입 · 값 목록 · 모르는 필드 · `null` 은 공통 처리기 꼴) |
| `503 SERVICE_UNAVAILABLE` | 내용 열 수정 권한이 서버 DB 에 아직 없음(7절) |

## 6. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 회수한 개념 되살리기 | 이 명세 밖(1절). 화면에서 필요해지면 더함 |

## 7. 구현이 정한 세부 (v1.0)

- **전사 관리자가 아닌 사람**(시스템 관리자 포함, 12-31 사용자): B급 개념과 B급 문서의 번호도 볼 수 있는 것만 나오고, 못 보는 개념의 수정 · 회수는 `404`, 못 볼 값으로 바꾸는 것은 `422` 입니다(B급 용어의 권한은 B급 문서와 같음).
- **숨김**: 요청자가 못 보는 A급 문서(허용 부서에 소속 · 겸직 부서가 없음)에서 나온 개념은 목록에 없고 수정 · 회수는 `404` 입니다. 관련 문서 ID 에서도 그런 문서는 빠집니다. 팩 · 문서 종류로는 거르지 않습니다(다른 팩의 B · C 문서 ID 는 보임). 판정은 문서 관리의 "소속 밖 A급" 판정과 같습니다.
- **관련 문서 ID 고치기**: 입력에 못 보는 A급 문서 ID 가 있으면 없는 문서와 같은 `422` 입니다. 수정은 요청자가 못 보는 저장값을 앞자리에 그대로 두고 보낸 값을 뒤에 붙입니다.
- **개인정보**: `description` 과 회수 `reason` 은 관리자 사유와 같은 두 단계입니다 — 치명 번호는 `400`(`error.field` = `description` · `reason`, `message` 는 공용 문구), 연락처 등은 가려 저장하고 `warnings: ["WARN:PII_IN_REASON"]`. `dict_update` 의 `before` · `after` 가 3년 보관 감사에 남기 때문입니다.
- **응답**: 쓰기 응답에 `warnings` · `trace_id`, 목록은 `{concepts, trace_id}`. 성공 응답 `Cache-Control: private, no-store`.
- **내용 열 수정 권한**: 서버 계정에 `canonical_term` · `synonyms` · `description` · `term_type` · `dept_owner` · `related_doc_ids` · `knowledge_pack` · `security_level` 수정 권한이 들어오기 전에는(메인기획·DBA 도입 요청) 이 열을 바꾸는 수정이 `503`("용어 사전 수정 권한이 아직 서버 DB 에 없습니다")이고 바뀌지 않습니다. `allowed_depts` 만 바꾸는 수정은 그때도 `200` 이고 감사 한 줄을 남깁니다. 바뀐 것이 없는 수정과 빈 본문 `{}` 는 `200` 이고 감사가 없습니다.
- **출처 문서가 있는 개념**: `security_level` · `allowed_depts` 를 보내면 지금과 같은 값이어도 `422`("출처 문서가 있는 개념의 열람 값은 출처 문서를 따릅니다.").
- **부서**: 추가는 켜진 부서(`department.is_active`)만. 수정은 **새로 더하는 부서와 바뀌는 소관만** 켜져 있는지 봅니다. 이미 들어 있는 꺼진 부서는 그대로 두고 다른 것을 고칠 수 있습니다(서비스 기획서 v2.0 136줄). DB 에 소관 부서가 비어 있는 개념은 `COMMON` 으로 보입니다.
- **정리**: 동의어 정리(대표어와 같은 것 · 중복 빼기)는 추가 · 수정 모두 최종 값에 적용합니다. 관련 문서 ID · 허용 부서도 순서를 지켜 중복을 뺍니다.
- **목록 `q`**: 앞뒤 공백 · NFC 정리 뒤 `%` · `_` 를 이스케이프하고 대표어 · 동의어를 대소문자 구분 없이 찾습니다.
- **감사**: 수정의 `before` · `after` 는 저장값(숨긴 A급 ID 포함, 감사 조회 권한으로 봄), 회수는 `{"status": …}` 와 `reason`(가린 값, 없으면 `null`). 사전이 비었으면 추가의 `dict_version` 은 DB 기본값입니다.

## 8. 바뀐 곳

- v1.5(2026-12-31). 볼 수 없게 되는 열람 값으로 만들거나 고치면 `422`(3.2 입력 검사 5). 시스템 관리자도 볼 수 있는 문서의 개념만 봄(3.1 · 7절). 그래서 `restricted_doc_ids` 는 기본값에서 비어 있음(2절).
- v1.4(2026-12-29). 동의어로 넓혀 찾기의 기본이 켜짐(1절, `dev` 병합 완료).
- v1.3(2026-12-28). 문서에 적혔는데 사전에 없는 용어의 목록(3.5), 열 수 없는 관련 문서의 표시 `restricted_doc_ids`(2절), 꺼진 부서가 든 용어도 고칠 수 있음(7절, `dev` 병합 완료).
- v1.2(2026-12-28). 동의어로 넓혀 찾기는 켠 회사에서만 바뀐다는 것(1절), 계정 상태의 `403`.
- v1.1(2026-12-23). 깨진 글자는 `422`, 배열 원소의 NULL 과 다차원 배열은 DB 가 받지 않음(증분 `20261223_05`, 빈 배열은 받음), 권한 · 추가 기본값이 설정을 따르는 것과 감사를 남기는 수정을 바로잡음, 후보 검수와 변경 요청을 각자의 명세로 연결.
- v1.0(2026-12-20). 4경로 구현에 맞춤: 회수는 `status` 만, 409 사유 3개, 숨김 · 숨긴 ID 보존, 개인정보 두 단계 · `warnings`, 내용 열 권한 전 `503`, 사전 잠금, 동기 재태깅 없음. 세부는 7절.
- v0.5(2026-12-05). 용어 사전 관리 API의 검토 범위와 정책 선행 조건을 표시했습니다.

- 2026-12-03: v0.4. 전사 공통 개념의 소관 부서를 `COMMON` 하나로(받은 용어 사전 데이터와 같게). "`null` 이면 전사"를 없애고 기본값 `COMMON`, `null` · 빈 값은 `422`[백엔드 결정].
- 2026-12-02: v0.3. 3.2 표기 충돌 규칙 확정, 6절의 같은 줄을 지움.
- 2026-12-02: v0.2. 재태깅 정책 반영(v2.2 DDL 뒤), 팀 공유판.
- 2026-12-01: v0.1 처음 씀.
