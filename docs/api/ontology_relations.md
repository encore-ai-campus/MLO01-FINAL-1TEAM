# API 명세 — 지식 관계와 관계 종류 (관리 기능)

- **판** v1.2 · 2026-12-31(`dev` 병합 완료)
- **적용 범위** `/admin/v1/ontology/relations` 아래의 세 경로와 `/admin/v1/ontology/relation-types` 아래의 세 경로. v1.0 범위 밖의 후속 경로입니다. DB 증분 `20261231_05` 가 있어야 거두고 되살리고, 종류를 더하고 고칠 수 있습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 잘못된 관계를 지우지 않고 `revoked` 로 바로 막음: 시나리오 v2.5 148줄
  - 관리 화면에서 열람 권한이 없는 B급 문서는 번호와 열람 제한 표시만(용어의 관련 문서에 대한 규칙을 관계에도 씀)
  - 관계의 종류를 등록하고 관리(기본 여섯 가지와 뜻)
  - 사규가 외부 법령의 조항을 가리키는 관계 `references`
  - 기본 종류는 설명만 고치게 한 것과, 더한 종류로 관계를 만드는 길을 아직 두지 않은 것은 원문이 없어 백엔드가 정함
  - 되살리기는 원문이 없어 백엔드가 정함. 거둔 관계는 새 판에서도 거둔 채라, 되살리기가 없으면 잘못 누른 한 번을 되돌릴 수 없음
- **검토**: 서브기획(화면 4 관리자 콘솔의 사전 화면)

## 1. 개요

- **하는 일**: 문서의 관계(앞뒤 단계 · 필수 서식 · 규정 충돌 · 가리키는 법령)를 보고, 틀린 것을 거두고, 거둔 것을 되살립니다. 관계의 종류를 보고 더하고 고칩니다(4절).
- **관계가 생기는 곳**: 앞뒤 단계(`precedes`)와 필수 서식(`requiresForm`)은 문서를 게시할 때 머리말의 `step_prev` · `step_next` · `required_form_id` 에서 만들어집니다. 규정 충돌(`conflictsWith`)은 사람이 [규정 충돌](conflicts.md) 화면에서 등록합니다. 가리키는 법령(`references`)은 본문에 적힌 법의 이름과 조문을 찾아 만듭니다. 문서를 게시할 때와 날마다 새벽에 법령을 받은 뒤 맞춥니다(`architecture/pipeline.md` §7.1).
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 용어 사전 관리와 같습니다. 전사 관리자(`COMPANY_ADMIN`)와, 회사 설정 `feature_permissions`([정책 설정](policy_settings.md) 3.2)의 `edit_dictionary` 를 받은 사람(기본은 시스템 관리자)입니다. 그 밖은 `403 ROLE_REQUIRED` 입니다.
- **아직 없는 것**: 관계를 손으로 더하기. 규정 충돌만 됩니다. 그래서 새로 더한 종류로는 관계를 만들 수 없습니다(4절).
- 모든 성공 응답은 `Cache-Control: private, no-store` 입니다.

### 1.1 언제부터 듣나

| 일 | 답변 · 흐름도에 |
|---|---|
| 거두기 | **다음 요청부터** 빠집니다. 가리키는 법령을 거두면 원문 화면의 `law_references` 에서 빠지고, 다음 새벽부터 그 조문이 바뀌어도 묻지 않습니다. 그래프 저장소(AGE)를 쓰는 서버도 같습니다. 찾은 관계를 요청마다 DB 원본에서 다시 확인하기 때문입니다 |
| 되살리기 | 다음 요청부터 나옵니다. 다만 **그래프 저장소(AGE)를 쓰는 서버에서는 앞뒤 단계와 필수 서식이 다음 새벽 정리(`prune_graph`)가 끝난 뒤부터** 흐름도에 나옵니다. 규정 충돌과 가리키는 법령은 그래프 저장소에 묻지 않으므로 이때도 다음 요청부터입니다 |

- **거둔 관계는 문서의 새 판을 올려도 거둔 채입니다.** 승인 · 되돌리기 · 되살리기로 판이 바뀌어도 같고, 머리말에서 뺐다가 다시 적어도 같습니다. 다시 쓰려면 되살립니다.
- 업무 팩 설치가 끈 관계는 사람이 거둔 것이 아니라, 회사가 그 문서의 새 판을 올리면 켜집니다.

## 2. 관계 모양

```json
{
  "assertion_id": "0f6d2c1a-9f55-4a0b-8c7e-2b1d3e4f5a60",
  "relation_type": "precedes",
  "subject": {"doc_id": "IT-LGL-012", "title": "계약 검토 절차", "restricted": false},
  "object": {"doc_id": "IT-FIN-008", "title": "지출결의서 작성 및 대금 정산 매뉴얼", "restricted": false},
  "source_doc_id": "IT-LGL-012",
  "source_type": "rule",
  "clause": null,
  "object_reference_code": null,
  "status": "approved",
  "is_active": true
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `assertion_id` | UUID | 관계의 번호. **문서의 새 판이 게시되면 머리말에서 온 관계는 번호가 바뀝니다.** 화면은 저장해 둔 번호를 쓰지 않고 목록을 다시 읽습니다 |
| `relation_type` | string | `precedes`(`subject` 다음이 `object`) · `requiresForm`(`subject` 에 `object` 서식이 필요함) · `conflictsWith`(두 규정이 충돌함) · `references`(`subject` 사규가 `object` 법령을 가리킴) |
| `subject` · `object` | object | 양 끝의 문서. `references` 의 `object` 는 법령이라 `doc_id` 가 `LAW-API-001872` 꼴이고 `title` 은 `null`, `restricted` 는 `false` 입니다 |
| `.title` | string \| null | 없는 문서이거나 열 수 없는 문서면 `null`. 머리말이 아직 없는 문서를 가리킬 수 있습니다 |
| `.restricted` | bool | 있지만 요청자가 열 수 없는 문서인지. `true` 면 번호만 보입니다. 기본값에서는 늘 `false` 입니다(3.1 숨김) |
| `source_doc_id` | string | 이 관계를 적은 문서. `step_prev` 에서 온 것은 `object` 쪽입니다 |
| `source_type` | string | `rule`(문서의 머리말이나 본문에서) · `manual`(화면에서 등록) |
| `clause` | string \| null | 규정 충돌에서 `source_doc_id` 문서의 조항. 그 밖은 `null` |
| `object_reference_code` | string \| null | `references` 만. 가리키는 조문의 번호(`LAW-API-001872#제61조`). 법 전체를 가리키면 조문 없이 `LAW-API-001872` 입니다. 그 밖은 `null` |
| `status` | string | `approved` · `revoked`(거둠) |
| `is_active` | bool | 답변과 흐름도에 쓰는지 |

- 규정 충돌은 안에서 두 줄이 한 짝이지만 목록에는 한 줄만 나옵니다. 그 번호는 [규정 충돌](conflicts.md)의 `conflict_id` 와 같습니다. 거두거나 되살리면 짝이 함께 바뀝니다.
- 가리키는 법령은 **조문마다 한 줄**입니다. 법의 이름은 `LAW-API-` 뒤의 번호로 [법령 조회](laws.md)에서 봅니다.

## 3. 기능

### 3.1 목록

```
GET /admin/v1/ontology/relations?doc_id=IT-FIN-008&status=active&limit=50
```

| 쿼리 | 설명 |
|---|---|
| `doc_id` | 어느 쪽 끝이든 이 문서인 것 |
| `relation_type` | 2절의 종류. 없는 종류면 빈 목록입니다 |
| `status` | `active`(기본, 등록되어 켜진 것) · `revoked`(거둔 것) |
| `limit` | 1 ~ 200, 기본 50. 사전 후보 목록과 같은 회사 설정(`concept_candidate_limit_default` · `concept_candidate_limit_max`) |
| `cursor` | 앞 응답의 `next_cursor`. 그대로 넘깁니다. 모양이 다르거나 다른 `status` 의 것이면 `422` |

- 응답 `200`: `{"relations": [관계, …], "next_cursor": "…", "trace_id": "…"}`. 늦게 생긴 차례이고, 다음 쪽이 없으면 `next_cursor` 는 `null` 입니다. 건수는 내지 않습니다.
- **지금 판의 관계만 나옵니다.** 지난 판의 것은 고칠 수 없어 내지 않습니다.
- **숨김**: 관계에 든 문서 가운데 하나라도 요청자에게 숨겨야 할 문서면 그 관계는 목록에 없고 번호로 불러도 `404` 입니다. 사전 화면과 같은 규칙입니다. 전사 관리자에게는 숨길 문서가 없습니다. 시스템 관리자를 비롯해 `edit_dictionary` 를 받은 사람에게는 볼 수 없는 문서가 든 관계를 모두 숨깁니다. B급 용어의 권한은 B급 문서와 같아, 시스템 관리자도 다른 부서 B급 문서가 든 관계를 보지 않습니다(12-31 사용자, #237 검토 4. 전에는 시스템 관리자에게 볼 수 없는 A급만 숨기고 열 수 없는 B급은 `restricted` 로 번호만 보였음).

### 3.2 거두기

```
POST /admin/v1/ontology/relations/{assertion_id}/revoke
```

```json
{"reason": "머리말의 다음 단계가 틀림"}
```

- `reason` 은 필수입니다. 다른 관리 기능의 사유와 같은 길이(기본 200자) · 개인정보 검사를 받습니다(막는 번호는 `400`, 연락처 등은 가려 저장하고 `warnings` 에 `WARN:PII_IN_REASON`).
- 응답 `200`: 거둔 관계(2절)와 `warnings` · `note`(늘 `null`) · `trace_id`.
- 이미 거뒀으면 `409`(`RELATION_REVOKED`), 그 사이 새 판이 게시되어 지난 판의 것이 됐으면 `409`(`RELATION_NOT_CURRENT`)입니다. 목록을 다시 읽습니다.
- 규정 충돌을 거두면 열려 있던 "다시 확인"도 닫힙니다.

### 3.3 되살리기

```
POST /admin/v1/ontology/relations/{assertion_id}/restore
```

```json
{"reason": "다시 보니 맞음"}
```

- 본문은 생략할 수 있습니다. `reason` 의 검사는 3.2 와 같습니다.
- 응답 `200`: 되살린 관계와 `warnings` · `note` · `trace_id`. `note` 는 그래프 저장소(AGE)를 쓰는 서버에서 `precedes` · `requiresForm` 을 되살렸을 때만 "흐름도에는 다음 새벽 정리가 끝난 뒤부터 다시 나옵니다." 이고, 아니면 `null` 입니다. 값이 있으면 화면은 이 글을 보입니다.
- 되살린 뒤에 올리는 새 판에서도 켜진 채입니다.

| 할 수 없는 때(`409`) | `error.detail.reason` |
|---|---|
| 거둔 관계가 아님 | `RELATION_NOT_REVOKED` |
| 지난 판의 관계 | `RELATION_NOT_CURRENT` |
| 문서가 A급이거나, 관계를 적은 문서에 현행 판이 없음 | `SOURCE_UNAVAILABLE` |
| 거둔 뒤에 같은 두 문서의 충돌이 새로 등록됨 | `CONFLICT_EXISTS` |

## 4. 관계 종류

관계의 이름표를 정합니다. 처음부터 여섯 가지가 있고 회사가 더할 수 있습니다. 누가 쓰는지는 1절과 같습니다.

**더한 종류로 관계를 만드는 길은 아직 없습니다.** 답변과 화면에서 어떻게 쓸지 정한 원문이 없기 때문입니다. 지금은 이름과 뜻만 정해 둡니다.

### 4.1 종류 모양

```json
{
  "relation_type": "replaces",
  "description": "앞의 규정을 대체함",
  "is_symmetric": false,
  "is_active": true,
  "built_in": false,
  "relations": 0
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `relation_type` | string | 종류의 이름. 2절의 `relation_type` 과 같은 값입니다 |
| `description` | string | 뜻. 길이는 용어의 설명과 같은 회사 설정(`concept_description_max_chars`, 기본 2,000자) |
| `is_symmetric` | bool | 앞뒤가 없는 관계인지. 기본 종류 가운데서는 `conflictsWith` 만 `true` 입니다 |
| `is_active` | bool | 켜졌는지 |
| `built_in` | bool | 처음부터 있는 여섯인지. `true` 면 설명만 고칠 수 있습니다 |
| `relations` | int | 지금 켜진 관계의 수. **요청자에게 보이는 것만** 셉니다(3.1 의 숨김과 같음). 규정 충돌은 한 쌍이 하나, 가리키는 법령은 조문마다 하나입니다 |

기본 종류 여섯: `belongsTo`(조직 소속) · `responsibleFor`(규정의 책임) · `precedes`(앞뒤 단계) · `requiresForm`(필수 서식) · `conflictsWith`(규정 충돌) · `references`(가리키는 법령). 앞의 둘은 아직 만드는 곳이 없어 늘 0 입니다.

### 4.2 목록

```
GET /admin/v1/ontology/relation-types
```

- 응답 `200`: `{"relation_types": [종류, …], "trace_id": "…"}`. 기본 종류가 먼저이고 그 안에서는 이름 차례입니다. 끈 종류도 나옵니다. 쪽을 나누지 않습니다.

### 4.3 더하기

```
POST /admin/v1/ontology/relation-types
```

```json
{"relation_type": "replaces", "description": "앞의 규정을 대체함", "is_symmetric": false}
```

- `relation_type`(필수): 영문 소문자로 시작하고 영문만, 2 ~ 64자. 더한 뒤에는 바꿀 수 없습니다.
- `description`(필수): 다른 관리 기능의 사유와 같은 개인정보 검사를 받습니다. 막는 번호는 `400`(`error.field = description`), 연락처 등은 가려 저장하고 `warnings` 에 `WARN:PII_IN_REASON` 이 옵니다.
- `is_symmetric`: 기본 `false`.
- 응답 `201`: 더한 종류와 `warnings` · `trace_id`. 이미 있는 이름이면 `409`(`TYPE_EXISTS`)입니다. 끈 종류도 같습니다.

### 4.4 고치기 · 끄기

```
PATCH /admin/v1/ontology/relation-types/{relation_type}
```

```json
{"description": "앞의 규정을 대신함", "is_active": false}
```

- 고칠 수 있는 칸은 `description` · `is_symmetric` · `is_active` 이고 **보낸 칸만 바뀝니다.** `null` 이나 그 밖의 칸을 보내면 `422` 입니다.
- 응답 `200`: 고친 종류. 바뀐 값이 없어도 `200` 이고 감사는 남지 않습니다.

| 할 수 없는 때(`409`) | `error.detail.reason` |
|---|---|
| 기본 종류의 대칭이나 켜짐을 바꿈 | `BUILT_IN_TYPE` |
| 관계가 있는 종류의 대칭을 바꿈(끄는 것은 됨) | `TYPE_IN_USE` |

- 종류를 지우는 경로는 없습니다.

## 5. 설정으로도 바꿀 수 없는 것

| 막는 것 | 답 |
|---|---|
| 볼 수 없는 A급 문서가 든 관계를 보거나 고침 | 목록에 없고 `404` |
| A급 문서의 관계를 되살림(그 문서를 볼 수 있는 사람도) | `409`(`SOURCE_UNAVAILABLE`) |
| 관계의 양 끝 · 출처 · 열람 값을 고침 | 경로가 없고, 서버의 DB 계정에도 권한이 없습니다 |
| 관계나 관계 종류를 지움 | 경로가 없습니다. 거둔 줄은 그대로 남습니다 |
| 기본 종류 여섯을 끄거나 대칭을 바꿈 | `409`(`BUILT_IN_TYPE`). DB 도 막습니다 |

## 6. 감사

바꾸는 것과 같은 트랜잭션에서 한 줄을 남깁니다. 남기지 못하면 바꾸지 않습니다.

| 일 | 남는 것 |
|---|---|
| 거두기 | `review_revoke`: `target_type = knowledge_assertion`, `target_id`(부른 번호) · `relation_type` · `doc_id`(관계를 적은 문서) · `other_doc_id` · `before` · `after`(`status`) · `reason` · `trace_id` |
| 되살리기 | `relation_update`: `op = restore`, 나머지는 위와 같음 |
| 종류를 더함 | `relation_type_update`: `relation_type`, `op = create`, `before = null`, `after`(`description` · `is_symmetric` · `is_active`), `trace_id` |
| 종류를 고침 | `relation_type_update`: `op = update`, `before` · `after` 는 바뀐 칸만, 나머지는 위와 같음 |
| 화면에 보이지 않는 문서가 든 관계를 번호로 부름(`404`) | `acl_denied`(`via = knowledge`): 막은 문서마다 한 줄. `reason` 은 `grade_a_denied` 나 `dept_forbidden`. 번호는 보이는(`restricted`) 문서는 막은 까닭이 아니라 남지 않습니다 |
| 목록을 봄 · 바뀐 값이 없는 고치기 · 그 밖에 막힌 요청 | 감사 없음 |

- 규정 충돌은 두 줄이 바뀌어도 감사는 한 줄입니다.
- 가리키는 법령을 거두거나 되살린 줄의 `other_doc_id` 는 법령의 번호(`LAW-API-001872`)입니다. 어느 조문인지는 `target_id` 의 관계에서 봅니다.

## 7. 오류

판정은 이 차례입니다: 로그인 · 계정 상태 · `edit_dictionary` 권한 `401` · `403` → 입력 모양 `422` → 사유나 설명의 막는 개인정보 `400` → 없는 관계 · 종류 `404` → `409`.
- 거두기: `RELATION_REVOKED` → `RELATION_NOT_CURRENT`
- 되살리기: `RELATION_NOT_REVOKED` → `RELATION_NOT_CURRENT` → `SOURCE_UNAVAILABLE` → `CONFLICT_EXISTS`
- 종류 고치기: `BUILT_IN_TYPE` → `TYPE_IN_USE`

| 상태 · 코드 | 언제 |
|---|---|
| `400 VALIDATION_FAILED` | 사유나 종류의 설명에 막는 개인정보(`error.issues`. 설명이면 `error.field = description`) |
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` · `ROLE_REQUIRED` | 승인 전 · 거절 · 꺼진 계정, 이용 종료일이 지난 계정, 권한 없음 |
| `404 NOT_FOUND` | 없는 관계, 숨긴 관계(3.1), 없는 종류 |
| `409 CONFLICT` | `error.detail.reason` 이 3.2 · 3.3 · 4.3 · 4.4 의 것 |
| `413` | 본문이 너무 큼 |
| `422 VALIDATION_FAILED` | 쿼리 · 본문 모양, 거두기의 사유가 없음, 틀린 `cursor` |
| `503 SERVICE_UNAVAILABLE` | DB 장애, 관계나 종류를 고치거나 감사를 남길 권한이 서버 DB 에 없음(증분 `20261231_05` 전) |

## 8. 바뀐 곳

- v1.2(2026-12-31). 시스템 관리자도 볼 수 없는 문서가 든 관계는 숨김(3.1). 그래서 `restricted` 는 기본값에서 늘 `false`(2절, `dev` 병합 완료).
- v1.1(2026-12-28). 관계 종류의 목록 · 더하기 · 고치기(4절). 사규가 가리키는 법령 `references` 와 칸 `object_reference_code`(2절). 되살리기의 `note` 는 필요할 때만(3.3). 볼 수 없는 문서가 든 관계를 부르면 `acl_denied`(6절).
- v1.0(2026-12-28). 구현에 맞춰 처음 씀.
