# API 명세 — 사전 후보 검수 (관리 기능)

- **판** v1.4 · 2026-12-31
- **적용 범위** 4경로 구현 · 검토 완료(`#215`, `dev` 병합 완료). 전사 관리자와 회사 역할 설정을 포함한 최신 `dev` 코드 기준입니다(`api.md` 1절).
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 경계 계약(`boundary_contract.md`) 1.3 `review_task`(사전 후보의 작업 종류와 내용 꼴) · 1.6(서버 계정 `rag_app` 의 `review_task` 결정 열 `UPDATE`)
  - 용어 사전 명세 `api/ontology_concepts.md`(입력 검사 · 충돌 · 숨김 · 감사 규칙을 그대로 씀)
  - 정책 설정화 설계(`architecture/policy_config.md`)
- **검토**: 서브기획(화면 4 관리자 콘솔의 사전 화면)

## 1. 개요

- **하는 일**: 용어 사전에 넣을지 정하지 않은 후보를 관리자가 보고, 승인하거나 반려합니다. 승인하면 그때 용어 사전에 들어갑니다.
- **후보가 오는 곳**: 부서 관리자의 변경 요청(`api/ontology_requests.md`)과 LLM 이 뽑은 후보입니다. 두 종류를 한 목록에서 같은 방법으로 처리합니다. LLM 후보는 작업 `llm_candidates` 가 밤마다 회사가 올린 문서에서 뽑습니다(회사 설정 `candidate_extraction`, [정책 설정](policy_settings.md) 3.23).
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 용어 사전 관리와 같습니다. 회사 설정 `feature_permissions` 의 `edit_dictionary`(기본 `ADMIN`)입니다. 시스템 관리자도 전사 관리자도 아닌 사람에게는 출처 문서와 용어를 지금도 볼 수 있고 요청한 때의 열람 값으로도 볼 수 있는 후보만 나옵니다. 인사팀만 보던 뜻이 용어를 전사로 넓힌 뒤에 드러나지 않게 하려는 것입니다.
- **후보가 있는 자리**: 후보는 `review_task` 표에만 있습니다. 승인 전에는 용어 사전 · 검색 · 질의 확장에 쓰이지 않습니다.

## 2. 후보 모양

```json
{
  "task_id": "7d0a5c1e-3f7b-4a52-9d55-0b5f0c1f7a10",
  "task_type": "dict_candidate",
  "target_type": "concept_request",
  "target_id": "CON-FIN-001",
  "target_dept_owner": "FIN",
  "reason": "현업에서 쓰는 약어 추가",
  "payload": {
    "op": "update",
    "origin": "dept_manager",
    "requested_by": "0b6a1c52-8f5e-4f0e-9a37-2f1f6d0c9e11",
    "values": {"synonyms": ["지결", "지출결의", "지결서"]},
    "before": {"synonyms": ["지결", "지출결의"]}
  },
  "status": "pending",
  "decided_by": null,
  "decision_note": null,
  "decided_at": null,
  "created_at": "2026-12-23T14:05:11.123456+09:00"
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `task_id` | UUID | 후보 번호 |
| `task_type` | string | `ontology_candidate`(새 개념) · `dict_candidate`(있는 개념의 수정 · 회수) |
| `target_type` | string | `concept_request`(부서 관리자 요청) · `concept`(LLM 후보) |
| `target_id` | string | 같은 대상인지 가르는 열쇠. 새 개념이면 공백과 대소문자를 없앤 대표어, 있는 개념이면 `concept_id`. B급 새 개념은 앞에 부서 코드와 빈칸이 붙습니다(예: `HR 희망퇴직`). 여러 부서에 열린 문서에서 뽑은 LLM 후보는 부서 코드 대신 `#` 과 해시 여덟 자가 붙습니다(예: `#1a2b3c4d 희망퇴직`). 승인할 수 없는 옛 후보가 남아 있으면 끝에 ` #` 과 판 번호 여덟 자가 더 붙습니다. **화면은 이 값을 잘라 부서나 용어로 보이지 않습니다.** 부서는 `target_dept_owner`, 용어는 `payload.values` 에서 읽습니다 |
| `target_dept_owner` | string \| null | 부서 관리자의 요청이면 요청한 부서. **LLM 후보면 요청한 부서가 아니라 말을 뽑은 문서의 소관 부서**. 둘은 `payload.origin` 으로 가릅니다 |
| `reason` | string \| null | 요청 사유 |
| `payload.op` | string | `create` · `update` · `revoke` |
| `payload.origin` | string | `dept_manager` · `llm` |
| `payload.requested_by` | UUID | 요청자. LLM 후보에는 없습니다 |
| `payload.values` | object | 바꿀 값. `create` 는 개념 추가 본문(`api/ontology_concepts.md` 3.2), `update` 는 `canonical_term` · `synonyms` · `description` 중 바꿀 것 |
| `payload.before` | object | `update` · `revoke` 만. 요청한 때의 개념 값. 승인할 때 지금 값과 다르면 `409`. 요청 때 범위에 출처 문서의 종류를 적기 전에 만든 후보는 종류만 빼고 견줍니다 |
| `payload.source_doc_id` | string | LLM 후보의 출처 문서 |
| `status` | string | `pending` · `approved` · `rejected` |
| `decided_by` · `decision_note` · `decided_at` | | 결정한 사람 · 메모나 사유 · 시각. 결정 전에는 `null` |

- 한 대상에 대기 중인 후보는 종류마다 하나입니다. 부서 요청과 LLM 후보는 서로 막지 않습니다.
- **숨김**: 시스템 관리자도 볼 수 있는 것만 봅니다(시스템 관리자는 처리 확인만 하고 내용은 기본값에서 전 직원 문서와 자기 부서 B · C · D급만, 자기 부서 A급은 `roles.ADMIN.grade_a` 를 부여한 경우에만). 개념 자체의 등급 · 열람 부서, 출처 문서(있는 개념의 후보면 그 개념의 출처 문서), 후보를 낸 때의 범위(그때 출처 문서의 종류 포함) 가운데 하나라도 요청자가 볼 수 없으면 목록에 없고, 상세 · 승인 · 반려는 `404` 입니다. 내용의 관련 문서 ID 에서도 그런 문서는 뺍니다. 부서 관리자의 내 요청(`api/ontology_requests.md` 3.2)도 같은 규칙입니다. LLM 후보는 관리 목록을 모두 보는 사람에게도 그 문서를 볼 수 있을 때만 보입니다. 후보의 말이 문서의 본문에서 왔기 때문입니다.

## 3. 기능

성공 응답은 모두 `Cache-Control: private, no-store` 입니다.

### 3.1 목록

```
GET /admin/v1/ontology/candidates?status=pending&limit=50
```

| 쿼리 | 설명 |
|---|---|
| `status` | `pending`(기본) · `approved` · `rejected` |
| `limit` | 1 ~ 200, 기본 50(설정 `concept_candidate_limit_default` · `concept_candidate_limit_max`) |
| `cursor` | 앞 응답의 `next_cursor`. 화면은 풀어 보지 않고 그대로 넘깁니다. 모양이 다르거나 다른 `status` 의 것이면 `422` |

- 응답 `200`: `{"candidates": [후보, …], "next_cursor": "…", "trace_id": "…"}`. 먼저 들어온 순이고, 다음 쪽이 없으면 `next_cursor` 는 `null` 입니다.
- 보던 중에 후보를 승인하거나 반려해도 다음 쪽에서 빠지거나 겹치는 후보가 없습니다.

### 3.2 상세

```
GET /admin/v1/ontology/candidates/{task_id}
```

- 응답 `200`: 후보 하나와 `warnings`(늘 빈 목록) · `trace_id`. 이미 결정한 후보도 볼 수 있습니다.

### 3.3 승인

```
POST /admin/v1/ontology/candidates/{task_id}/approve
```

```json
{"note": "표기 확인함"}
```

- `note` 는 선택이고 200자 이하(설정 `reason_max_chars`)입니다. 본문을 생략할 수 있습니다.
- 용어 사전 반영과 후보 상태 변경은 한 트랜잭션입니다. 하나라도 실패하면 둘 다 바뀌지 않습니다.
- **새 개념**: 용어 사전 추가와 같은 검사 · 충돌 규칙을 거칩니다. 출처 문서가 있으면 후보에 적힌 등급 대신 그 문서의 지금 등급과 열람 부서를 씁니다. 예를 들어 후보가 만들어질 때 C급이던 출처가 지금 B급 재무 문서면, 개념도 B급 재무로 들어갑니다. LLM 후보를 뽑은 뒤 출처 문서를 볼 수 있는 사람이 늘거나 바뀌었으면 `409`(`SOURCE_ACCESS_CHANGED`)입니다. 후보는 대기로 남고 반려할 수 있으며, 그 문서의 새 판에서 다시 나옵니다. 열람 부서 가운데 끈 부서가 있어도 출처 문서에 이미 열려 있는 부서면 승인됩니다. 출처 문서의 소관 부서가 끈 부서면 `422`(`error.field = dept_owner`)입니다.
- **수정 · 회수**: 요청한 뒤 아래 가운데 하나라도 바뀌었으면 `409`(`CONCEPT_CHANGED`)입니다. 용어 사전은 바뀌지 않고 후보는 `pending` 으로 남으며, 반려할 수 있습니다. 무엇이 바뀌었는지는 응답에 적지 않습니다.
  - 고치려는 값(`payload.before`)
  - 개념의 상태 · 등급 · 열람 부서
  - 개념의 출처 문서와 그 문서의 등급 · 열람 부서
- 예를 들어 전사 C급일 때 재무팀이 회수를 요청한 개념이 승인 전에 인사팀 전용 B급이 되면 승인은 `409` 입니다. 등급과 열람 부서가 요청한 때와 똑같이 돌아와 있으면 승인됩니다.
- LLM 후보면 말을 뽑은 문서도 봅니다. 그 문서가 A급이 되었거나 내려갔거나, 볼 수 있는 부서가 용어보다 좁아졌으면 `409`(`SOURCE_UNAVAILABLE`)입니다.
- 넣은 개념의 `source_type` 은 부서 요청이면 `manual`, LLM 후보면 `llm_approved` 입니다. 수정 · 회수는 `source_type` 을 바꾸지 않습니다.
- 응답 `200`: 결정된 후보 + `concept`(반영된 개념) + `warnings` + `trace_id`.

### 3.4 반려

```
POST /admin/v1/ontology/candidates/{task_id}/reject
```

```json
{"reason": "이미 있는 용어와 뜻이 같음"}
```

- `reason` 은 필수이고 기본 200자 이하입니다(회사 설정 `reason_max_chars`). 용어 사전은 바뀌지 않습니다.
- 응답 `200`: 결정된 후보 + `warnings` + `trace_id`.

## 4. 저장과 감사

- **승인**: 용어 사전을 바꾸는 일이라 감사 로그 `dict_update` 한 줄을 같은 트랜잭션에서 남깁니다. 용어 사전 관리의 감사 내용에 `task_id` 와 `origin` 을 더합니다.
- **반려**: 용어 사전을 바꾸지 않으므로 감사 로그를 남기지 않습니다. 누가 언제 어떤 사유로 반려했는지는 후보 행의 `decided_by` · `decided_at` · `decision_note` 에 남습니다.
- **개인정보**: `note` · `reason` 과 후보의 설명은 관리자 사유와 같은 두 단계입니다. 막는 번호는 `400`, 연락처 등은 가려 저장하고 `warnings: ["WARN:PII_IN_REASON"]` 을 더합니다.
- **손상된 후보**: 내용이 사전 형식에 맞지 않거나 수정 · 회수 후보에 요청한 때의 등급 · 열람 부서 기록이 없으면 승인은 `409`(`CANDIDATE_INVALID`)이고, 반려로 닫습니다. 내용이 JSON 객체가 아닌 행은 DB 가 받지 않습니다(증분 `20261223_05`). 응답의 `payload` 에는 2절의 항목과, `values` · `before` 안에서는 용어 추가 본문(`ontology_concepts.md` 3.2)의 필드와 `status` 만 나옵니다. 객체 · 글 목록 · 글의 꼴이 다른 값은 뺍니다. 숨겨야 할 문서 ID 가 엉뚱한 자리에서 보이지 않게 하기 위해서입니다. 값이 정해진 목록 안에 있는지는 응답에서 보지 않으므로, 손상된 후보에는 모르는 `op` 나 등급이 보일 수 있습니다(승인은 `409`).

## 5. 오류

| 상태 · 코드 | 언제 |
|---|---|
| `400 VALIDATION_FAILED` | 메모 · 사유 · 설명에 막는 개인정보(`error.field` · `issues`) |
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` · `ROLE_REQUIRED` | 승인 전 · 거절 · 막힌 계정, 이용 종료일이 지난 계정, 권한 없음 |
| `404 NOT_FOUND` | 없는 후보, 숨긴 후보(2절). 수정 · 회수 후보를 승인할 때 대상 개념이 없음 |
| `409 CONFLICT` | `error.detail.reason`: `CANDIDATE_DECIDED`(이미 결정함) · `CONCEPT_CHANGED`(요청 뒤 개념 값이나 열람 범위가 바뀜) · `SOURCE_UNAVAILABLE`(출처가 A급이거나 현행 판 없음, LLM 후보면 말을 뽑은 문서가 용어보다 좁게 보임) · `SOURCE_ACCESS_CHANGED`(LLM 후보를 뽑은 뒤 출처 문서를 볼 수 있는 사람이 바뀜) · `CANDIDATE_INVALID`(내용이 형식에 맞지 않음) · `CONCEPT_EXISTS` · `TERM_CONFLICT` · `CONCEPT_REVOKED`(용어 사전과 같음) |
| `422 VALIDATION_FAILED` | 쿼리 · 본문 모양, 승인할 때 용어 사전 입력 검사에 걸림 |
| `503 SERVICE_UNAVAILABLE` | DB 장애, 용어 사전 내용 열의 수정 권한이 서버 DB 에 없음(증분 `20261221_01` 전) |

## 6. 바뀐 곳

- v1.4(2026-12-31). 숨김을 개념 자체 · 출처 문서 · 후보를 낸 때의 범위(출처 문서 종류 포함)로, 시스템 관리자도 볼 수 있는 것만. 종류를 모르는 옛 후보는 종류가 제한된 요청자에게 `before` · 요청 사유 · 결정 메모를 가리고, 승인 때는 종류만 빼고 견줌(`dev` 병합 완료).
- v1.3(2026-12-28). `target_id` 앞에 해시가 오는 때, LLM 후보의 `target_dept_owner` 는 문서의 소관 부서, 계정 상태의 `403`.
- v1.2(2026-12-27). 야간 LLM 후보: 보이는 기준과 `SOURCE_ACCESS_CHANGED`.
- v1.1(2026-12-27). 볼 수 있는 후보의 기준(지금 값과 요청 때 값 둘 다), B급 새 개념의 `target_id`.
- v1.0(2026-12-23). 구현에 맞춰 처음 씀.
