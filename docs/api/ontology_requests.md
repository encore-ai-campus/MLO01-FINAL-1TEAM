# API 명세 — 부서의 사전 변경 요청

- **판** v1.3 · 2026-12-29
- **적용 범위** 3경로 구현 · 검토 완료(`#215`, `dev` 병합 완료, `api.md` 1절).
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - `architecture/auth.md` 5절(부서 관리자는 사전 변경의 "요청 제출만")
  - 경계 계약(`boundary_contract.md`) 1.3 `review_task`
  - 정책 설정화 설계(`architecture/policy_config.md`)
- **검토**: 서브기획(화면 4 관리자 콘솔의 사전 화면)

## 1. 개요

- **하는 일**: 부서 관리자가 용어 사전에 새 용어를 넣거나, 있는 용어를 고치거나 회수해 달라고 요청합니다. 바로 반영되지 않고, 관리자가 사전 후보 검수(`api/ontology_candidates.md`)에서 승인하면 반영됩니다.
- **예**: 재무팀 관리자가 "지결서"를 지출결의서의 동의어로 더해 달라고 요청하면 후보 목록에 뜨고, 관리자가 승인하면 몇 초 안에 찾기 · 용어 카드 · 용어 칩 · 존재 공개 안내에 쓰입니다. 그때부터 "지결서"로도 지출결의서 문서를 찾습니다.
- **회사가 동의어로 넓혀 찾기를 껐으면 찾기 결과는 그대로입니다**(회사 설정 `search_tuning.expansion.mode` 를 `off` 로 둠. 기본은 켜짐, [정책 설정](policy_settings.md) 3.21).
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 설정 `ontology_policy.change_requests.roles`(기본 `DEPT_MANAGER`). 기본값에서는 `ADMIN` 도 `403 ROLE_REQUIRED` 입니다. 관리자는 용어 사전을 직접 고칩니다. 전사 관리자(`COMPANY_ADMIN`)는 설정과 관계없이 됩니다.
- **끄기**: 설정 `ontology_policy.change_requests.enabled` 를 `false` 로 두면 세 경로 모두 `404` 입니다. 재시작이 필요 없습니다. 이미 들어온 요청은 사전 후보 검수에서 그대로 승인 · 반려할 수 있습니다.
- **요청 취소**: 두지 않습니다. 관리자가 반려합니다.

## 2. 요청할 수 있는 범위

- **고치거나 회수할 개념**: 승인된 개념 가운데 C · D급과, 열람 부서에 자기 주 부서가 있는 B급입니다. 다른 부서의 B급과 볼 수 없는 문서에서 나온 개념은 `404` 입니다. 회사가 문서 종류로 보기를 나눴으면 출처 문서의 종류도 봅니다.
- **겸직**: B급은 주 부서만 봅니다. A급 문서에서 나온 개념은 겸직 부서로 그 문서를 볼 수 있으면 요청할 수 있습니다. 승인할 때는 개념과 출처 문서의 열람 범위만 다시 보고, 요청자의 겸직이나 부서가 바뀌었는지는 보지 않습니다.
- **고칠 수 있는 값**: 대표어 · 동의어 · 설명만. 등급 · 열람 부서 · 소관 부서 · 업무 팩 · 관련 문서는 `422` 입니다.
- **새 개념**: 소관 부서는 서버가 요청자의 주 부서로 정합니다(`dept_owner` 를 보내면 `422`). B급이면 열람 부서는 자기 부서 하나여야 합니다. 관련 문서는 받지 않고(`related_doc_ids` 를 보내면 `422`), 승인 뒤 관리자가 붙입니다.
- 세 경로의 응답에는 문서 ID 가 나오지 않습니다. 요청자가 볼 수 없는 문서의 ID 가 드러나지 않게 하기 위해서입니다.

## 3. 기능

성공 응답은 모두 `Cache-Control: private, no-store` 입니다.

### 3.1 제출

```
POST /admin/v1/ontology/requests
```

새 개념:

```json
{
  "op": "create",
  "values": {"concept_id": "CON-FIN-020", "canonical_term": "선급금", "synonyms": ["선급"], "description": "물품이나 용역을 받기 전에 먼저 치른 대금"},
  "reason": "결산 문의에서 자주 쓰는 용어"
}
```

수정 · 회수:

```json
{"op": "update", "concept_id": "CON-FIN-001", "values": {"synonyms": ["지결", "지출결의", "지결서"]}, "reason": "현업에서 쓰는 약어 추가"}
```

```json
{"op": "revoke", "concept_id": "CON-FIN-015", "reason": "부서 통합으로 쓰지 않는 약어"}
```

| 필드 | 설명 |
|---|---|
| `op` | `create` · `update` · `revoke` |
| `concept_id` | `update` · `revoke` 의 대상 |
| `values` | `create` 는 용어 사전 추가 본문(`api/ontology_concepts.md` 3.2)에서 `dept_owner` · `related_doc_ids` 를 뺀 것. `update` 는 `canonical_term` · `synonyms` · `description` 중 하나 이상 |
| `reason` | 필수. 200자 이하(설정 `reason_max_chars`) |

- 글자 정리와 입력 검사는 용어 사전 추가 · 수정과 같습니다. 다른 용어와 표기가 겹치는지와 부서가 있는지는 승인할 때 봅니다.
- 같은 대상에 대기 중인 부서 요청이 있으면 `409`(`REQUEST_PENDING`)입니다. 새 개념은 공백과 대소문자만 다른 대표어도 같은 대상으로 봅니다. B급은 부서마다 따로 봅니다. 다른 부서의 대기 요청은 막지 않고, 있다는 것도 알리지 않습니다.
- 수정 · 회수 요청에는 요청한 때의 개념 등급 · 열람 부서와 출처 문서의 등급 · 열람 부서를 함께 저장합니다. 응답에는 나오지 않고, 승인할 때 달라졌으면 승인되지 않습니다(`api/ontology_candidates.md` 3.3).
- 응답 `201`: 만들어진 후보(`api/ontology_candidates.md` 2절) + `warnings` + `trace_id`.

### 3.2 내 요청

```
GET /admin/v1/ontology/requests/mine?limit=50
```

- 내가 낸 요청을 최근 순으로 봅니다. 결정된 요청은 `status` 와 `decision_note` 로 결과와 사유를 확인합니다.
- 있는 개념의 수정 · 회수 요청은, 그 개념의 출처 문서가 내가 볼 수 없는 A급이 되면 결정 여부와 상관없이 목록에서 빠집니다. 다시 볼 수 있게 되면 다시 나옵니다. 지금 볼 수 없는 용어면 `before`(고치기 전 값)를 뺍니다. 새 개념 요청은 빠지지 않습니다.
- `limit` 은 사전 후보 목록과 같습니다. 다음 쪽은 앞 응답의 `next_cursor` 를 `cursor` 로 보내고, 모양이 다르면 `422` 입니다.
- 응답 `200`: `{"requests": [후보, …], "next_cursor": "…", "trace_id": "…"}`.

### 3.3 고를 개념

```
GET /admin/v1/ontology/requests/concepts
```

- 수정 · 회수를 요청할 수 있는 개념(2절) 가운데 출처 문서까지 볼 수 있는 것을 `concept_id` 순으로 모두 냅니다.
- 응답 `200`: `{"concepts": [{…}], "trace_id": "…"}`. 항목은 `concept_id` · `canonical_term` · `synonyms` · `description` · `term_type` · `dept_owner` · `knowledge_pack` · `security_level` · `allowed_depts` 입니다.

## 4. 저장과 감사

- 요청은 `review_task` 한 행으로 저장합니다. 요청자는 `payload.requested_by`, 요청 부서는 `target_dept_owner` 에 남습니다.
- 제출은 용어 사전을 바꾸지 않으므로 감사 로그를 남기지 않습니다. 승인으로 사전이 바뀔 때 `dict_update` 한 줄이 남고, `task_id` 로 어떤 요청이었는지 찾습니다.
- **개인정보**: `reason` 과 `description` 은 관리자 사유와 같은 두 단계입니다. 막는 번호는 `400`, 연락처 등은 가려 저장하고 `warnings: ["WARN:PII_IN_REASON"]` 을 더합니다.

## 5. 오류

| 상태 · 코드 | 언제 |
|---|---|
| `400 VALIDATION_FAILED` | 사유 · 설명에 막는 개인정보(`error.field` · `issues`) |
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` · `ROLE_REQUIRED` | 승인 전 · 거절 · 막힌 계정, 이용 종료일이 지난 계정, 요청 권한 없음 |
| `404 NOT_FOUND` | 기능을 끔(인증보다 먼저), 요청할 수 없는 개념(2절) |
| `409 CONFLICT` | `error.detail.reason = REQUEST_PENDING` |
| `422 VALIDATION_FAILED` | 2절 범위 밖의 값, 입력 검사. `related_doc_ids` · `allowed_depts` 와 글자 검사는 `error.field` 가 있습니다 |
| `503 SERVICE_UNAVAILABLE` | DB 장애, 요청자의 주 부서를 확인하지 못함 |

## 6. 바뀐 곳

- v1.3(2026-12-29). 동의어로 넓혀 찾기의 기본이 켜져, 승인한 동의어가 찾기에도 쓰임(1절, `dev` 병합 완료).
- v1.2(2026-12-28). 동의어를 승인해도 넓혀 찾기가 꺼져 있으면 찾기 결과는 바뀌지 않음(1절).
- v1.1(2026-12-27). 같은 표기의 B급 요청을 부서마다 따로 받음, 고를 개념은 출처 문서까지 볼 수 있는 것만.
- v1.0(2026-12-23). 구현에 맞춰 처음 씀.
