# API 명세 — 할 일의 목록과 답 (관리 기능)

- **판** v1.3 · 2026-12-31(`dev` 병합 완료)
- **적용 범위** `/admin/v1/review-tasks` 의 세 경로(목록 · 상세 · 답). v1.0 범위 밖의 후속 경로입니다. 이 경로들 때문에 새로 넣을 DB 증분은 없습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 분류 검수 · 분기 점검 · 지식과 용어 후보 · 오답 신고를 한 작업함에 모음: 서비스 기획서 v2.0 137줄
  - 검수는 볼 수 있는 문서만(시스템 관리자도), 볼 수 없는 문서의 검수 `review_a` 는 기본으로 아무 역할에도 없음. 부서 관리자는 소관이면서 볼 수 있는 문서만 검수
  - 볼 수 없는 A급 문서에서 온 용어는 시스템 관리자에게도 숨김
  - 부서를 새로 만들 때의 문서 추천과 법령 개정의 영향도 할 일로. 추천은 소관 부서장과 관리자에게만, 법령이 바뀌어도 사규의 글은 저절로 고치지 않음: 서비스 기획서 v2.0 54 · 137줄, 시나리오 v2.5 150 · 151줄
  - 바뀐 법을 사내 문서에만 묻는 것: 서비스 기획서 v2.0 55줄. 문서와 법마다 하나만 여는 것은 원문이 없어 백엔드가 정함
  - 오래된 것부터 내는 차례, 제목의 꼴, 한 종류라도 못 읽으면 전체를 오류로 하는 것은 원문이 없어 백엔드가 정함
- **검토**: 서브기획(화면 4 관리자 콘솔)

## 1. 개요

- **하는 일**: 여러 관리 화면에 나뉘어 기다리는 일을 한 목록으로 보여 줍니다. 승인 · 반려 · 확인은 종류마다 이미 있는 API 로 합니다(3절). 제 화면이 없는 두 종류(부서에 추천한 문서, 바뀐 법을 가리키는 사규)는 여기서 보고 답합니다(4절).
- **받는 앱**: 서버(`rag_api`)
- **목록을 누가 쓰나**: 전사 관리자(`COMPANY_ADMIN`)와, 아래 일을 하나라도 맡은 사람. 기본은 시스템 관리자와 부서 관리자입니다. 그 밖(기본값의 사원 · 신입)은 `403 ROLE_REQUIRED` 입니다.
  - 문서 관리(회사 설정 `document_permissions`, [정책 설정](policy_settings.md) 3.14)
  - 문서의 승인이나 반려(`upload_review_permissions`, 3.1)
  - 용어 사전 편집 `edit_dictionary`, 신고 검수 `review_feedback`, 규정 충돌 · 부서에 추천한 문서 · 바뀐 법 `review_knowledge`(`feature_permissions`, 3.2)
- **종류마다의 화면에 나오는 것과 같은 것만 나옵니다.** 누가 무엇을 볼 수 있는지를 이 목록이 따로 정하지 않고, 그 화면이 쓰는 판정을 그대로 부릅니다. 볼 수 없는 할 일은 목록에 없고, 숨은 것이 있다는 말도 하지 않습니다.
- 맡은 일은 있는데 기다리는 것이 없으면 `200` 에 빈 목록입니다.
- **화면이 읽는 칸**: 메뉴는 `GET /api/v1/ui/context` 의 `workflow_capabilities.can_open_review_tasks` 로 보입니다. 이 경로의 문과 같은 판정이라 `false` 면 열어도 `403` 입니다.
- 한시로 열린 부서([계정 명세](accounts.md) 8절)는 이 목록을 넓히지 않습니다.
- 성공 응답은 `Cache-Control: private, no-store` 입니다.

## 2. 목록

```
GET /admin/v1/review-tasks?kind=doc_classify,feedback&limit=50
```

| 쿼리 | 설명 |
|---|---|
| `kind` | 종류로 거르기. 쉼표로 여럿. 없으면 모두(3절) |
| `limit` | 1 ~ 200, 기본 50. 사전 후보 · 규정 충돌 목록과 같은 회사 설정(`concept_candidate_limit_default` · `concept_candidate_limit_max`) |
| `cursor` | 앞 응답의 `next_cursor`. 그대로 넘깁니다. 다른 `kind` 로 받은 것이면 `422` |

- **오래된 것부터** 옵니다. 때가 같으면 `task_id` 차례입니다.
- 고른 종류를 한 시점에 읽습니다. 쪽마다 새로 읽으므로 그사이 답한 할 일은 빠집니다.
- `total` 은 거름에 맞는, **이 사람에게 보이는** 할 일의 수이고 어느 쪽에서나 같습니다. 다음 쪽이 없으면 `next_cursor` 는 `null` 입니다.

```json
{
  "tasks": [
    {
      "kind": "law_impact",
      "task_id": "9b0e4d6c-7a21-4f3d-8e95-c1f2a3b4d5e6",
      "title": "연차 휴가 규정",
      "dept_owner": "HR",
      "reason": "law_changed",
      "doc_id": "HR-3",
      "version_id": null,
      "via": null,
      "conflict_id": null,
      "created_at": "2026-12-26T02:14:07.105933+09:00"
    },
    {
      "kind": "quarterly_overdue",
      "task_id": "2f6a1c0e-8d3b-4c57-a1f4-6e0b9d2c7a31",
      "title": "국내 출장비 정산 지침",
      "dept_owner": "FIN",
      "reason": null,
      "doc_id": "IT-FIN-010",
      "version_id": "a91d06f6-b5c5-45fe-850f-e47a41f4c08c",
      "via": null,
      "conflict_id": null,
      "created_at": "2026-12-27T00:05:41.518203+09:00"
    },
    {
      "kind": "feedback",
      "task_id": "8d5a3582-4f16-4298-91f7-25b4e95123ba",
      "title": "외주 용역 대금은 언제까지 정산하나요?",
      "dept_owner": null,
      "reason": "error_report",
      "doc_id": null,
      "version_id": null,
      "via": null,
      "conflict_id": null,
      "created_at": "2026-12-27T16:02:40.120934+09:00"
    },
    {
      "kind": "doc_classify",
      "task_id": "c4b7e9d2-1a05-4e6f-93d8-7f2c5b8a0e16",
      "title": "지출결의서 작성 및 대금 정산 매뉴얼",
      "dept_owner": "FIN",
      "reason": "manual_review",
      "doc_id": "IT-FIN-008",
      "version_id": "6f1c1470-d7bf-4ec3-ace0-78603614ac51",
      "via": "upload",
      "conflict_id": null,
      "created_at": "2026-12-28T09:14:22.730551+09:00"
    },
    {
      "kind": "knowledge_candidate",
      "task_id": "7d0a5c1e-3f7b-4a52-9d55-0b5f0c1f7a10",
      "title": "식대 지침 ↔ 복리후생 규정",
      "dept_owner": null,
      "reason": "new_version",
      "doc_id": null,
      "version_id": null,
      "via": null,
      "conflict_id": "5b1f0a52-6a0e-4d1c-8b0a-0d5f0c1f7a10",
      "created_at": "2026-12-28T14:05:11.123456+09:00"
    },
    {
      "kind": "dept_recommend",
      "task_id": "1f3b7c2a-5d84-4e0b-9c6f-2a7d8e1b4c50",
      "title": "고객 문의 자동 응답 운영 기준",
      "dept_owner": "CX",
      "reason": "focus",
      "doc_id": "CX-7",
      "version_id": null,
      "via": null,
      "conflict_id": null,
      "created_at": "2026-12-28T15:10:42.318204+09:00"
    }
  ],
  "total": 6,
  "next_cursor": null,
  "trace_id": "adm-5f0c1b7e9a2d4c638e17b0d4a9f3c256"
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `kind` | string | 할 일의 종류. 3절의 여덟 가운데 하나. 종류는 늘 수 있으니 모르는 값은 화면이 건너뜁니다 |
| `task_id` | UUID | 할 일의 번호. **신고면 신고 번호(`feedback_id`)** 입니다. 할 일 기록이 없는 옛 검수 대기 판이면 판 번호가 대신 옵니다. 검수와 점검은 이 번호가 아니라 `doc_id` · `version_id` 로 답합니다 |
| `title` | string | 문서면 제목, 용어 후보면 표준 용어, 신고면 질문의 앞부분(회사 설정 `search_tuning.display.snippet_chars`, 기본 200자), 충돌이면 두 문서의 제목(`A ↔ B`) |
| `dept_owner` | string \| null | 소관 부서의 코드. 신고는 늘 `null`. 충돌은 두 문서의 소관이 같을 때만 값이 있습니다. 용어 후보도 정해지지 않았으면 `null` |
| `reason` | string \| null | 할 일이 생긴 까닭. 값은 3절 |
| `doc_id` · `version_id` | string · UUID \| null | `doc_id` 는 문서 하나의 할 일 네 종류(`doc_classify` · `quarterly_overdue` · `dept_recommend` · `law_impact`)만. `version_id` 는 앞의 둘만이고, 검수면 대기 판, 점검이면 현행 판 |
| `via` | string \| null | `doc_classify` 만. 문서가 들어온 길: `upload` · `builder` · `batch_import` · `reconcile`(내부 경계 계약 1.1). 접수 기록이 없으면 `null` |
| `conflict_id` | UUID \| null | `knowledge_candidate` 만. **값이 있으면 이미 등록한 쌍을 다시 확인하는 일이고, `null` 이면 아직 답하지 않은 후보입니다** |
| `created_at` | string | 할 일이 생긴 때(`+09:00`). 신고면 접수한 때 |

## 3. 종류와 답하는 곳

| `kind` | 무엇 | `reason` | 여는 화면과 답하는 API |
|---|---|---|---|
| `doc_classify` | 검수를 기다리는 판 | `low_confidence` · `sensitive_dept` · `manual_review`([문서 관리](documents_admin.md) 2절) | 검수 화면. 변경점(문서 관리 3.3)을 `doc_id` · `version_id` 로 열고 승인(4.1)이나 반려(4.2) |
| `quarterly_overdue` | 점검 기한이 지난 현행 문서 | `null` | 문서 관리 화면. 담당자 확인(문서 관리 5.4)이나 급히 내리기(5.1) |
| `ontology_candidate` | 새 용어의 후보 | 부서 관리자가 적은 요청 사유. LLM 이 뽑은 것은 `null` | 사전 후보 화면. [사전 후보 검수](ontology_candidates.md)를 `task_id` 로 열고 승인(3.3)이나 반려(3.4) |
| `dict_candidate` | 있는 용어를 고치거나 거두는 후보 | 위와 같음 | 위와 같음 |
| `feedback` | 아직 끝내지 않은 신고 | `error_report`(오답 신고) · `revision_request`(개정 요청) | 신고 검수 화면. [신고](feedback.md) 상세(4절)를 `task_id` 로 열고 처리(5절) |
| `knowledge_candidate`, `conflict_id` 가 `null` | 올릴 때 찾은 규정 충돌의 후보 | `numbers_differ`(두 조항의 숫자가 다름) | 규정 충돌 화면. [후보 상세](conflicts.md)(5.3)를 `task_id` 로 열고 맞음(5.4)이나 아님(5.5) |
| `knowledge_candidate`, `conflict_id` 가 있음 | 등록한 충돌 쌍을 다시 확인 | `new_version`(새 판이 게시됨) · `priority_changed`(우선하는 쪽이 달라짐) · `turned_off`(꺼진 쌍) | 규정 충돌 화면. `conflict_id` 로 확인(3.4) · 고치기(3.3) · 거두기(3.5) |
| `dept_recommend` | 새 부서나 임시 조직에 열어 주면 좋을 문서 | `focus`(핵심 용어가 맞음) · `mission`(목적의 글과 맞음) | 이 명세의 상세(4.1)를 `task_id` 로 열고 답(4.2) |
| `law_impact` | 가리키는 법이 바뀐 사규 | `law_changed`(개정) · `law_ended`(폐지) | 위와 같음 |

- **검수**(`doc_classify`)는 문서 관리 목록의 `view=review` 와 같은 문서입니다.
  - 자기가 올려 승인할 수 없는 판도 나옵니다. 버튼은 문서 관리의 `pending.can_approve` · `can_reject` 로 정합니다.
  - 승인하면 파이프라인이 판을 게시한 뒤에 목록에서 빠집니다. 승인 API 가 `202` 를 준 직후에는 아직 보일 수 있습니다.
- **점검**(`quarterly_overdue`)은 담당자 확인이나 급히 내리기를 할 수 있는 사람에게만 나옵니다. 보기만 맡은 사람에게는 나오지 않습니다. 밤 작업이 여는 할 일이라, 기한이 **이번 분기 첫날보다 앞**인 문서만 있습니다. 문서 관리 목록의 `view=unverified` 는 어제까지 기한이 지난 것을 모두 보이므로 더 많을 수 있습니다.
- **신고**에는 좋아요와 끝난 신고가 없습니다. 어떤 상태가 기다리는 것인지는 회사 설정 `feedback_policy`([정책 설정](policy_settings.md) 3.3)를 따르고, 기본은 `open` 과 `in_review` 입니다.
- **규정 충돌**의 후보는 올린 판이 게시된 뒤에 나옵니다. 검수를 기다리는 판의 후보는 그 문서의 변경점에만 나옵니다.
- **부서에 추천한 문서와 바뀐 법**은 문서의 소관 부서를 맡은 사람에게만 나옵니다. 부서를 만들었다고 추천이 보이는 것은 아닙니다.
- 답한 할 일은 다음 조회부터 없습니다. 권한이나 문서의 등급 · 부서를 바꿔 볼 수 없게 된 것도 같습니다.

## 4. 부서에 추천한 문서와 바뀐 법의 할 일

두 종류는 제 화면이 없어 여기서 보고 답합니다. 쓸 수 있는 사람은 `review_knowledge`(`feature_permissions`, [정책 설정](policy_settings.md) 3.2)를 받은 사람과 전사 관리자입니다. 기본은 시스템 관리자(모든 부서)와 부서 관리자(자기 부서)이고, 부서는 **문서의 지금 소관 부서**입니다. 목록이 열려도 이 일을 받지 않았으면 `403 ROLE_REQUIRED` 입니다.

| 할 일 | 언제 열리나 | 답 |
|---|---|---|
| `dept_recommend` | 부서나 임시 조직을 만들거나 목적 · 핵심 용어를 바꿀 때([부서](departments.md) 1.2) | 승인하면 그 부서가 **문서의 열람 부서에 더해집니다**. 반려하면 아무것도 바뀌지 않습니다 |
| `law_impact` | 사규가 가리키는 법이 바뀔 때. 날마다 새벽에 법령을 받은 뒤 봅니다 | 승인은 "살펴봄", 반려는 "해당 없음"입니다. **어느 쪽이든 문서는 바뀌지 않습니다.** 고칠 것이 있으면 새 판을 올립니다 |

**바뀐 법**은 이렇게 묻습니다.

- 게시 중인 사내 문서(`source_tier = 1`)만 묻습니다. A급은 묻지 않습니다. 문서의 지금 판이 시행된 **뒤에** 바뀌는 것만 묻습니다.
- 새 법령이 들어온 날 바로 엽니다. 시행 전이라 고칠 시간이 있습니다.
- **문서와 법마다 하나만 엽니다.** 이미 시행된 것 가운데 가장 나중 것이고, 그것에 답했으면 다음 시행분입니다. 먼 앞날의 개정은 그 차례가 와야 열립니다.
- 조문은 마지막으로 답한 뒤에 바뀐 것을 모두 적습니다. 답하기 전에 또 바뀌면 옛 할 일은 닫히고, 앞서 바뀐 조문까지 담은 새 할 일이 열립니다.
- 사람이 답한 변경은 다시 묻지 않습니다. 저절로 닫힌 것은 답한 것이 아니라서, A급이 됐다가 내려온 문서는 다시 묻습니다.
- **이 기능을 처음 켠 밤에는 한꺼번에 열립니다**(`architecture/pipeline.md` §11).

### 4.1 상세

```
GET /admin/v1/review-tasks/{task_id}
```

부서에 추천한 문서:

```json
{
  "task_id": "1f3b7c2a-5d84-4e0b-9c6f-2a7d8e1b4c50",
  "kind": "dept_recommend",
  "status": "pending",
  "reason": "focus",
  "doc_id": "CX-7",
  "title": "고객 문의 자동 응답 운영 기준",
  "dept_owner": "CX",
  "dept_name": "고객지원",
  "created_at": "2026-12-28T15:10:42.318204+09:00",
  "recommendation": {
    "dept_code": "TF_AI_SEC",
    "dept_name": "AI 보안 TF",
    "concepts": [{"concept_id": "AI-SEC", "canonical_term": "AI 보안"}]
  },
  "law_change": null,
  "trace_id": "adm-5f0c1b7e9a2d4c638e17b0d4a9f3c256"
}
```

바뀐 법을 가리키는 사규:

```json
{
  "task_id": "9b0e4d6c-7a21-4f3d-8e95-c1f2a3b4d5e6",
  "kind": "law_impact",
  "status": "pending",
  "reason": "law_changed",
  "doc_id": "HR-3",
  "title": "연차 휴가 규정",
  "dept_owner": "HR",
  "dept_name": "인사·노무",
  "created_at": "2026-12-26T02:14:07.105933+09:00",
  "recommendation": null,
  "law_change": {
    "law_id": "001872",
    "title": "근로기준법",
    "effective_from": "2027-01-27",
    "ended": false,
    "articles": ["제61조"],
    "source_url": "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=265959&efYd=20270127"
  },
  "trace_id": "adm-5f0c1b7e9a2d4c638e17b0d4a9f3c256"
}
```

| 필드 | 설명 |
|---|---|
| `status` | `pending` · `approved` · `rejected` · `revoked`(물을 것이 없어져 저절로 닫힘). 답한 뒤에도 문서를 볼 수 있으면 열립니다 |
| `reason` | 3절의 값 |
| `doc_id` · `title` · `dept_owner` · `dept_name` | 문서의 지금 값 |
| `recommendation` | `dept_recommend` 만. 열어 주면 좋을 부서(`dept_code` · `dept_name`)와 맞은 핵심 용어 `concepts`. 용어는 **요청자가 볼 수 있는 것만** 옵니다. 하나도 볼 수 없으면 `reason` 도 `mission` 으로 옵니다. 못 볼 용어가 있다는 것이 드러나지 않게 하려는 것입니다 |
| `law_change` | `law_impact` 만 |
| `.law_id` · `.title` | 법의 번호와 이름. 조문은 [법령 조회](laws.md)로 엽니다 |
| `.effective_from` | 바뀐 글의 시행일. 폐지면 법이 없어지는 첫날 |
| `.ended` | `true` 면 폐지 |
| `.articles` | 문서가 적은 조문 가운데 바뀐 것. 문서가 법 이름만 적었거나 "같은 법" · "동법"처럼 이어 적었으면 바뀐 조문 모두. 폐지면 빈 목록 |
| `.source_url` | 법제처의 그 판 |

- **볼 수 없는 문서의 할 일은 `404`** 입니다. 없는 번호와 답이 같습니다. A급이 된 문서, 내려간 문서, 맡지 않은 부서의 문서도 같습니다.
- 다른 종류의 번호는 여기서 열리지 않습니다. 규정 충돌의 할 일은 `409`(`OTHER_SCREEN`)이고 나머지는 `404` 입니다. 3절의 화면에서 엽니다.
- 이 상세에는 문서의 글이 없습니다. 글은 [원문 보기](documents_view.md)로 봅니다. 그래서 상세를 연 일은 감사에 남기지 않습니다.

### 4.2 답

```
POST /admin/v1/review-tasks/{task_id}/decision
```

```json
{"decision": "approve", "note": "TF 가 함께 씀"}
```

| 필드 | 필수 | 설명 |
|---|---|---|
| `decision` | ○ | `approve` · `reject` |
| `note` | | 메모. 다른 관리 기능의 사유와 같은 길이(기본 200자) · 개인정보 검사를 받습니다(막는 번호는 `400`, 연락처 등은 가려 저장) |

```json
{
  "task_id": "1f3b7c2a-5d84-4e0b-9c6f-2a7d8e1b4c50",
  "status": "approved",
  "warnings": [],
  "audit_log_id": "3c9a1e7d-0b52-4f68-a4d1-7e8f9b0c2d13",
  "trace_id": "adm-5f0c1b7e9a2d4c638e17b0d4a9f3c256"
}
```

- 응답 `200`. `audit_log_id` 는 문서의 열람 부서를 바꿨을 때만 값이 있습니다. 이 번호로 [열람 값 되돌리기](documents_admin.md)(문서 관리 7.2)를 합니다.
- **추천의 승인은 그 문서의 열람 값을 바꿀 수 있는 사람만** 합니다(`document_permissions` 의 `update_acl`, 기본은 전사 관리자와 시스템 관리자). 그 밖은 `403 ROLE_REQUIRED` 입니다. **소관 부서장은 기본값에서 볼 수 있고 반려할 수 있지만 승인은 못 합니다.** 화면은 부서장에게 승인 대신 "관리자에게 요청" 같은 안내를 보입니다. 부서장이 승인하게 하려면 회사가 그 권한을 줍니다.
- 그새 문서가 이미 그 부서에 열렸으면 문서는 그대로 두고 할 일만 닫힙니다. `audit_log_id` 는 `null` 입니다.

| 할 수 없는 때(`409`) | `error.detail.reason` |
|---|---|
| 이미 답했거나 저절로 닫힘 | `TASK_DECIDED` |
| 그새 부서를 끔 | `DEPT_INACTIVE` |
| 규정 충돌의 할 일 | `OTHER_SCREEN` |

## 5. 아직 없는 것

- 할 일의 수만 주는 경로. 수는 `limit=1` 로 불러 `total` 을 봅니다.

## 6. 설정으로도 바꿀 수 없는 것

| 막는 것 | 답 |
|---|---|
| 볼 수 없는 문서 · 용어 · 신고의 할 일을 봄 | 목록에 없음. 숨은 것이 있다는 말도 없음 |
| A급이 든 충돌 후보와 쌍, A급 문서의 추천과 바뀐 법 | 그 문서를 볼 수 있는 사람에게도 나오지 않음 |
| 법이 바뀌었다고 사규의 글을 저절로 고침 | 고치지 않음. 할 일만 엶 |
| 열람 값을 바꿀 권한이 없는 사람이 추천을 승인해 문서를 엶 | `403 ROLE_REQUIRED` |
| 볼 수 없는 A급 문서에서 온 용어 후보 | 시스템 관리자에게도 나오지 않음 |
| 일부 종류가 빠진 목록 | 내지 않음. 한 종류라도 읽지 못하면 전체가 오류. 빠진 목록은 "할 일 없음"으로 읽히기 때문 |

## 7. 감사

목록과 4.1 의 상세를 본 일은 감사에 남기지 않습니다. 다른 관리 목록과 같습니다. 여기에는 문서의 글이 없고, 글을 보는 일은 종류마다의 화면이 남깁니다(검수 변경점의 `doc_view` `via = review_diff` 등). 3절의 다른 종류에 답한 일의 감사도 그 API 가 남깁니다.

| 4절의 일 | 남는 것 |
|---|---|
| 추천을 승인해 열람 부서가 바뀜 | `doc_acl_update`: `doc_id` · `task_id` · `before` · `after`(`allowed_depts`) · `reason`(메모) · `trace_id`. 바꾸는 것과 같은 트랜잭션이고, 남기지 못하면 바꾸지 않습니다 |
| 추천의 반려, 이미 열린 문서의 승인, 바뀐 법의 답 | 감사 없음. 누가 언제 답했는지와 메모는 할 일(`review_task`)에 남습니다 |
| 볼 수 없는 문서의 할 일을 번호로 부름(`404`) | `acl_denied`(`via = knowledge`) 한 줄 |

## 8. 오류

- 목록: 로그인 · 계정 상태 `401` · `403` → 맡은 일이 하나도 없음 `403` → 쿼리 `422` → 주 부서를 모름 `503`
- 상세: 로그인 · 계정 상태 · `review_knowledge` 권한 `401` · `403` → 없는 할 일 `404` → `OTHER_SCREEN`
- 답: 위와 같은 권한 → 입력 모양 `422` → 메모의 막는 개인정보 `400` → 없는 할 일 `404` → `OTHER_SCREEN` → (추천의 승인) 문서의 열람 값을 바꿀 수 없음 `403` → `TASK_DECIDED` → `DEPT_INACTIVE`

| 상태 · 코드 | 언제 |
|---|---|
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` | 승인 전 · 거절 · 꺼진 계정 · 이용 종료일이 지난 계정 |
| `400 VALIDATION_FAILED` | (답) 메모에 막는 개인정보(`error.issues`) |
| `403 ROLE_REQUIRED` | (목록) 1절의 일을 하나도 맡지 않음. (상세 · 답) `review_knowledge` 가 없음. (답) 열람 값을 바꿀 권한 없이 추천을 승인함 |
| `404 NOT_FOUND` | (상세 · 답) 없는 할 일. 볼 수 없거나 A급인 문서의 것, 맡지 않은 것, 다른 화면에서 여는 종류도 같음 |
| `409 CONFLICT` | (상세 · 답) `error.detail.reason`: `OTHER_SCREEN` · `TASK_DECIDED` · `DEPT_INACTIVE` |
| `413` | (답) 본문이 너무 큼 |
| `422 VALIDATION_FAILED` | (목록) 모르는 `kind`, 범위 밖의 `limit`, 다른 거름의 `cursor`, 모르는 쿼리. (답) `decision` 이 없거나 틀림, 모르는 칸 |
| `500 INTERNAL_ERROR` · `503 SERVICE_UNAVAILABLE` | (목록) 한 종류라도 읽지 못함(DB 장애 등). 자기 부서까지만 받은 일이 하나라도 있는데 계정에 주 부서가 없으면 `503` |

## 9. 바뀐 곳

- v1.3(2026-12-31). 근거의 검수 줄: 시스템 관리자도 볼 수 있는 문서만 검수(12-31 사용자, #237 검토 4). 경로와 모양은 그대로.
- v1.2(2026-12-28). 새 부서에 추천한 문서 `dept_recommend` 와 바뀐 법을 가리키는 사규 `law_impact` 가 목록에 나오고, 이 둘의 상세와 답을 더함(4절). 뒤의 절 번호가 하나씩 밀림.
- v1.1(2026-12-28). 종류로 거르기 · 쪽 나누기 · 건수(2절), 메뉴를 보일지의 칸(1절).
- v1.0(2026-12-28). 구현에 맞춰 처음 씀.
