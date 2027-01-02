# API 명세 — 부서와 임시 조직 (관리 기능)

- **판** v1.1 · 2026-12-31(`dev` `1efc7e0d8` 반영 완료)
- **적용 범위** `/admin/v1/departments` 아래의 세 경로(목록 · 만들기 · 고치기). v1.0 범위 밖의 후속 경로입니다. DB 증분 `20261231_05` 가 있어야 만들고 고칠 수 있습니다. 부서의 추천 질문을 고치는 경로(`PUT /admin/v1/departments/{dept_code}/ojt-questions`)는 [추천 질문](settings.md) 2.2 에 있습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 부서와 임시 조직(TF)을 새로 만들고 끔, 목적과 핵심 용어에 맞는 문서를 추천: 서비스 기획서 v2.0 54 · 136줄, 시나리오 v2.5 150줄
  - 끄면 새 배정만 막고 있던 문서는 그대로 둠: 서비스 기획서 v2.0 136줄
  - 추천은 그 문서의 소관 부서장과 관리자에게만 보임: 서비스 기획서 v2.0 54줄, 시나리오 v2.5 150줄
  - 부서 코드의 모양, 핵심 용어의 수, 추천의 수와 하한, 끌 수 없는 부서는 원문이 없어 백엔드가 정함
- **검토**: 서브기획(화면 4 관리자 콘솔)

## 1. 개요

- **하는 일**: 부서와 임시 조직을 만들고, 이름과 목적을 고치고, 끄고 켭니다. 목적과 핵심 용어를 적으면 그 부서에 열어 주면 좋을 문서를 찾아 **그 문서의 소관 부서장**에게 물어봅니다.
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 전사 관리자(`COMPANY_ADMIN`)와, 회사 설정 `feature_permissions`([정책 설정](policy_settings.md) 3.2)의 `manage_departments` 를 받은 사람(기본은 시스템 관리자)입니다. 그 밖은 `403 ROLE_REQUIRED` 입니다. 부서로 나눠 맡길 수 없는 일이라, 받은 사람은 모든 부서를 고칩니다.
- **이미 `feature_permissions` 를 저장한 회사**는 저장된 값에 `manage_departments` 가 없어, 더해 줄 때까지 전사 관리자만 씁니다.
- **재시작이 필요 없습니다.** 새 부서는 몇 초 안에 문서의 열람 부서, 문서 올리기, 용어, 겸직과 한시 열람에서 고를 수 있습니다.
- **지우는 경로는 없습니다.** 문서 · 계정 · 권한 규칙이 부서 코드를 가리키므로 끄기만 합니다. 코드도 바꿀 수 없습니다.
- 모든 성공 응답은 `Cache-Control: private, no-store` 입니다.

### 1.1 부서를 끄면

| 무엇 | 끈 뒤 |
|---|---|
| 그 부서 사람 | 계정도 보는 문서도 그대로입니다. 끄기 전에 볼 수 있던 것은 계속 보입니다 |
| 이미 그 부서에 열린 문서와 용어 | 그대로 열려 있습니다. 새 판을 올리거나 다른 부서를 더해도 이 부서가 걸리지 않습니다 |
| 문서 · 용어에 이 부서를 **새로** 더하기 | 막힙니다. 한 번 뺀 뒤 되돌리는 것도 새로 더하는 것입니다 |
| 이 부서가 소관인 문서 | 검색과 답변에 그대로 나옵니다. 다만 **새 판을 올릴 수 없습니다**(`422 DATA:UNKNOWN_DEPT`). 먼저 [문서 관리](documents_admin.md) 7.1 로 소관을 다른 부서로 옮깁니다 |
| 겸직과 한시 열람([계정 명세](accounts.md) 7 · 8절) | 이 부서로는 새로 열 수 없습니다 |
| 이 부서의 추천 질문 고치기([추천 질문](settings.md) 2.2) | `404` 입니다 |
| 이 부서에 추천한 문서의 할 일 | 답하지 않은 것이 모두 닫힙니다 |

- 다시 켜면 모두 되돌아오고, 목적과 핵심 용어로 추천을 다시 찾습니다.
- 끌 수 없는 부서가 둘 있습니다(5절): 전사 공통(`COMMON`)과, 옮겨 오다 보류한 문서를 두는 부서(회사 설정 `auto_classify.hold_dept`, [정책 설정](policy_settings.md) 3.31).

### 1.2 문서 추천

새 부서의 목적(`mission_profile`)과 핵심 용어(`focus_concept_ids`)에 맞는 문서를 찾아 할 일로 올립니다. LLM 은 부르지 않습니다.

- **찾는 때**: 부서를 만들 때와, 목적 · 핵심 용어 · 켜짐을 바꿀 때입니다. 저장하는 요청 안에서 끝납니다. 부서를 만든 뒤에 올라온 문서는 저절로 추천되지 않고, 목적이나 핵심 용어를 다시 바꿀 때 함께 찾습니다.
- **찾는 문서**: 게시 중이고, 부서 한정(B급)이고, 아직 이 부서에 열리지 않은 것입니다. 전 직원 공개 문서는 이미 볼 수 있어 빼고, A급은 추천하지 않습니다.
- **차례**: 핵심 용어가 든 문서가 먼저(맞은 용어가 많은 순)이고, 그다음이 목적의 글로 찾은 문서입니다.
- **몇 개까지, 얼마나 맞아야 하나**: 회사 설정 `ontology_policy` 의 `recommend_documents_max`(기본 20)와 `recommend_overlap_min`(기본 0.3)입니다([정책 설정](policy_settings.md) 3.5).
- **누가 보나**: 그 문서의 소관 부서장과 관리자입니다. [할 일 목록](review_tasks.md)에 `dept_recommend` 로 나오고, 보고 답하는 경로는 같은 명세 4절에 있습니다. 승인하면 이 부서가 문서의 열람 부서에 더해집니다.
- **추천한 수는 알리지 않습니다.** 부서를 만든 사람의 응답에 건수도 경고도 없습니다. 볼 수 없는 문서가 몇 건 있는지가 드러나기 때문입니다.
  - 부서 만들기를 시스템 관리자 밖의 역할에 맡길 때 알아 둘 것: 볼 수 없는 문서가 스무 건쯤 맞으면 응답이 1밀리초 남짓 길어집니다(시험 PC 에서 2.98 → 4.16밀리초). 한 건의 차이는 가려낼 수 없습니다.
- 사람이 답한 문서는 승인이든 반려든 같은 부서에 다시 추천하지 않습니다.
- **많이 틀립니다.** 시연 문서 56건과 지어낸 목적 열 개로 재니, 기본값에서 목적의 글로 추천한 55건 가운데 13건이 맞았고, 결과를 보기 전에 제목으로 골라 둔 맞는 문서 24건 가운데 11건은 추천에 없었습니다. 핵심 용어로 맞은 문서는 이 하한을 보지 않고 먼저 나옵니다.

## 2. 부서 모양

목록 · 만들기 · 고치기의 응답에 같은 모양이 옵니다.

```json
{
  "dept_code": "TF_AI_SEC",
  "dept_name": "AI 보안 TF",
  "default_name": "AI 보안 TF",
  "pack_labels": {},
  "layer_group": "tf",
  "ad_group_name": "grp-ai-sec",
  "mission_profile": "생성형 인공지능 도구의 접근 통제와 취약점을 점검함",
  "focus_concept_ids": ["AI-SEC"],
  "is_active": true,
  "people": 0,
  "owned_documents": 0
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `dept_code` | string | 부서 코드. 만든 뒤에는 바뀌지 않습니다 |
| `dept_name` | string | **지금 화면에 보이는 이름**. 켜진 업무 팩의 이름표(`pack_labels`)가 있으면 그것, 없으면 `default_name` |
| `default_name` | string | 기본 이름. 64자 이하, 한 줄 |
| `pack_labels` | object | 업무 팩마다 보일 이름. 열쇠는 `base` · `it_service` · `ecommerce` · `benchmark` |
| `layer_group` | string | 부서의 묶음. `common` · `admin` · `business` · `tf`. 만들 때만 정합니다 |
| `ad_group_name` | string \| null | 사내 AD 그룹의 이름. 128자 이하. 지금은 적어 두기만 하고 권한에는 쓰지 않습니다 |
| `mission_profile` | string \| null | 부서의 목적. 여러 줄을 적을 수 있습니다. 길이는 용어의 설명과 같은 회사 설정(`concept_description_max_chars`, 기본 2,000자) |
| `focus_concept_ids` | string[] | 핵심 용어의 번호. **요청자가 볼 수 있고 쓰는 중인 것만** 옵니다 |
| `is_active` | bool | 켜졌는지 |
| `people` | int | 이 부서가 주 부서이거나 겸직 부서인, 켜진 계정의 수. 한시로 연 사람은 세지 않습니다 |
| `owned_documents` | int | 소관이 이 부서인 게시 중인 문서의 수. **요청자가 볼 수 있는 것만** 셉니다. 시스템 관리자도 볼 수 없는 문서(기본값에서 다른 부서의 B급 · A급)가 빠진 수입니다(12-31 사용자, #237 검토 4) |

- 화면은 끈 부서의 `owned_documents` 가 0 이 아니면 "소관을 옮겨야 새 판을 올릴 수 있습니다"를 보입니다.

## 3. 기능

### 3.1 목록

```
GET /admin/v1/departments
```

- 응답 `200`: `{"departments": [부서, …], "trace_id": "…"}`. 부서 코드 차례이고 **끈 부서도 나옵니다.** 쪽을 나누지 않습니다.

### 3.2 만들기

```
POST /admin/v1/departments
```

```json
{
  "dept_code": "TF_AI_SEC",
  "default_name": "AI 보안 TF",
  "ad_group_name": "grp-ai-sec",
  "mission_profile": "생성형 인공지능 도구의 접근 통제와 취약점을 점검함",
  "focus_concept_ids": ["AI-SEC"]
}
```

| 필드 | 필수 | 설명 |
|---|---|---|
| `dept_code` | ○ | 영문 대문자로 시작하고 대문자 · 숫자 · 밑줄만, 32자 이하. `PUBLIC` · `ALL_EMP` 는 `422`(`error.field = dept_code`)입니다. 문서의 열람 범위를 뜻하는 말이기 때문입니다 |
| `default_name` | ○ | 64자 이하. 줄바꿈을 넣을 수 없습니다. 답변의 안내 글과 화면의 고르는 칸에 그대로 나옵니다 |
| `layer_group` | | 기본 `tf` |
| `ad_group_name` | | 128자 이하 |
| `mission_profile` | | 안 적으면 핵심 용어로만 추천합니다 |
| `focus_concept_ids` | | 0 ~ 30개. 볼 수 있고 쓰는 중인(`approved`) 용어만. 아니면 까닭을 가르지 않고 `422`(`error.field = focus_concept_ids`). 겹친 것은 하나로 합칩니다 |

- 이름과 목적은 다른 관리 기능의 사유와 같은 개인정보 검사를 받습니다. 막는 번호가 있으면 `400` 이고 `error.field` 에 칸의 이름이 옵니다. 연락처 등은 가려 저장하고 `warnings` 에 `WARN:PII_IN_REASON` 이 옵니다.
- 응답 `201`: 만든 부서(2절)와 `warnings` · `trace_id`.
- 같은 코드가 이미 있으면 `409`(`DEPT_EXISTS`)입니다. 끈 부서의 코드도 같습니다. 다시 쓰려면 그 부서를 켭니다.

### 3.3 고치기 · 끄기

```
PATCH /admin/v1/departments/{dept_code}
```

```json
{"default_name": "AI 보안 특별팀", "pack_labels": {"it_service": "보안 TF"}, "is_active": true}
```

- 고칠 수 있는 칸: `default_name` · `pack_labels` · `ad_group_name` · `mission_profile` · `focus_concept_ids` · `is_active`. **보낸 칸만 바뀝니다.** 그 밖의 칸(`dept_code` · `layer_group`)을 보내면 `422` 입니다.
- `pack_labels` 는 보내면 통째로 바뀝니다. 한 팩의 이름만 바꿀 때도 나머지를 함께 보냅니다.
- `ad_group_name` 과 `mission_profile` 은 `null` 로 비웁니다. 나머지에 `null` 을 보내면 `422` 입니다.
- `focus_concept_ids` 도 통째로 바뀝니다. 다만 요청자가 볼 수 없는 용어가 이미 들어 있으면 그것은 그대로 남습니다. 응답에는 나오지 않습니다.
- 응답 `200`: 고친 부서. 바뀐 값이 없어도 `200` 이고 감사는 남지 않습니다.
- 목적 · 핵심 용어 · 켜짐이 바뀌면 추천을 다시 찾습니다. 더는 맞지 않는 추천은 닫히고 새로 맞는 것이 열립니다. 이미 답한 것은 그대로입니다.

| 할 수 없는 때(`409`) | `error.detail.reason` |
|---|---|
| 전사 공통(`COMMON`)을 끔 | `COMMON_DEPT` |
| 보류한 문서를 두는 부서를 끔. `auto_classify.hold_dept` 를 다른 부서로 바꾼 뒤에 끕니다 | `HOLD_DEPT` |

## 4. 추천에 답하기

`GET /admin/v1/review-tasks/{task_id}` 로 보고 `POST /admin/v1/review-tasks/{task_id}/decision` 으로 답합니다. 모양 · 권한 · 오류는 [할 일 목록](review_tasks.md) 4절에 있습니다. 이 화면을 쓰는 사람(`manage_departments`)과 답하는 사람(`review_knowledge`)은 다릅니다.

## 5. 설정으로도 바꿀 수 없는 것

| 막는 것 | 답 |
|---|---|
| A급 문서를 추천함 | 추천에 나오지 않음 |
| 추천한 문서의 이름이나 수를 부서를 만든 사람에게 알림 | 응답에 칸이 없음 |
| `PUBLIC` · `ALL_EMP` 라는 부서 | `422`(`dept_code`). DB 도 막음 |
| 전사 공통을 끔 | `409`(`COMMON_DEPT`). DB 도 막음 |
| 볼 수 없는 용어를 핵심 용어로 적어 있는지 알아냄 | 없는 용어와 같은 `422` |
| 부서를 지우거나 코드를 바꿈 | 경로가 없고, 서버의 DB 계정에도 권한이 없음 |

## 6. 감사

바꾸는 것과 같은 트랜잭션에서 한 줄을 남깁니다. 남기지 못하면 바꾸지 않습니다.

| 일 | 남는 것 |
|---|---|
| 만들기 | `dept_update`: `op = create`, `dept_code`, `before = null`, `after`(`default_name` · `layer_group` · `ad_group_name` · `mission_profile` · `focus_concept_ids`), `trace_id` |
| 고치기 · 끄기 · 켜기 | `dept_update`: `op = update`, `before` · `after` 는 바뀐 칸만, 나머지는 위와 같음 |
| 목록을 봄 · 바뀐 값이 없는 고치기 · 막힌 요청 | 감사 없음 |

- 추천을 만든 것은 따로 남기지 않습니다. 승인해서 문서의 열람 부서가 바뀐 일은 `doc_acl_update` 로 남습니다([할 일 목록](review_tasks.md) 7절).

## 7. 오류

판정은 이 차례입니다: 로그인 · 계정 상태 · `manage_departments` 권한 `401` · `403` → 입력 모양 `422` → 아래.

- 만들기: 쓸 수 없는 코드 `422`(`dept_code`) → 이름과 목적의 막는 개인정보 `400` → 핵심 용어 `422`(`focus_concept_ids`) → `DEPT_EXISTS`
- 고치기: 막는 개인정보 `400` → `COMMON_DEPT` · `HOLD_DEPT` → 없는 부서 `404` → 핵심 용어 `422`

| 상태 · 코드 | 언제 |
|---|---|
| `400 VALIDATION_FAILED` | 이름 · 이름표 · 목적에 막는 개인정보(`error.field` · `error.issues`) |
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` · `ROLE_REQUIRED` | 승인 전 · 거절 · 꺼진 계정, 이용 종료일이 지난 계정, 권한 없음 |
| `404 NOT_FOUND` | 없는 부서 |
| `409 CONFLICT` | `error.detail.reason`: `DEPT_EXISTS` · `COMMON_DEPT` · `HOLD_DEPT` |
| `413` | 본문이 너무 큼 |
| `422 VALIDATION_FAILED` | 입력 모양, 모르는 칸, 쓸 수 없는 코드, 볼 수 없거나 없는 핵심 용어 |
| `503 SERVICE_UNAVAILABLE` | DB 장애, 부서를 고치거나 감사를 남길 권한이 서버 DB 에 없음(증분 `20261231_05` 전) |

## 8. 바뀐 곳

- v1.1(2026-12-31). `owned_documents` 에서 시스템 관리자에게 빠지는 문서를 볼 수 없는 문서 전부로 고쳐 적음(2절). 12-31 사용자(#237 검토 4). 경로와 모양은 그대로.
- v1.0(2026-12-28). 구현에 맞춰 처음 씀.
