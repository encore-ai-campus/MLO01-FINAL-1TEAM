# API 명세 — OJT 추천 질문 · 지식 팩 전환

- **판** v1.8 · 2026-12-30(`dev` 병합 완료)
- **적용 범위** 6개 경로 모두 구현 · 검토 · Swagger 검증 및 `dev` 병합 완료(OJT 보기 · 부서/공개 수정 · 관리용 OJT 조회 4경로 + 업무 팩 보기 · 전환 2경로, `#127` · `#149` `5a4bb47`, [APP OpenAPI](schemas/OpenAPI_APP.json)). 회사 설정 `feature_permissions`, 전환 기준 `pack_gate`, 자동 차단 설정(`pack_gate_mode`), 평가 적재 명령(3.3) 모두 `dev` 에 반영되어 있습니다. APP→PIPE 내부 동기화(`POST /internal/v1/settings/sync`)는 PIPE OpenAPI에 비노출됩니다. 업무 팩 전환(3.2)은 비밀번호를 다시 확인한 뒤에만 됩니다(`dev`, #224).
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, `status`, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 서버 설계 `architecture/settings.md` v0.8 §1 · §3 · §4 · §5
  - OJT 추천 질문 수정 정책(감사 로그 `ojt_update` 기록), OJT 승인 직원 A급 제외 · 비로그인/승인 전/거절 D급 공개 질문
  - 활성 팩 DB 정본(`system_setting`) · 공개 OJT 4선 시드, 활성 팩 갱신+감사 동일 트랜잭션 · 양쪽 앱 반영 확인(`partial_sync` · 3초 대기 · `[반영 상태 다시 확인]` · 법령 독립), 검증 게이트(`pack_eval_run` · 14일 유효 · 품질/보안 기준 · `pack_gate_mode`), `department.ojt_questions_json` 갱신권
  - 관리 권한 `architecture/auth.md` 5절, 감사 `architecture/audit.md` v0.11 §2(`pack_switch`), 경계 계약 `boundary_contract.md` §1.6
- **검토**: 서브기획(화면 1 추천 질문 버튼, 화면 4 설정)

## 1. 개요

- **받는 앱**: 서버(`rag_api`)
- **누가 하나**: 관리하는 일(2.2 ~ 3.2)은 회사 설정 `feature_permissions`([정책 설정](policy_settings.md) 3.2)가 정합니다. 아래에 적은 역할은 기본값입니다. 전사 관리자는 설정과 관계없이 늘 됩니다. 화면은 역할 이름이 아니라 `GET /api/v1/ui/context` 의 `workflow_capabilities.features` 로 버튼을 보입니다.
- **화면**: 화면 1 답변 탭의 OJT 추천 질문 버튼(2.1), 화면 4(관리자 콘솔)의 부서/공개 OJT 설정 · 지식 팩 전환(2.2 · 2.3 · 3절)

| 기능 | 경로 | 누가 | 감사 |
|---|---|---|---|
| OJT 추천 질문 보기(2.1) | `GET /api/v1/ojt/questions` | 전체(승인 직원은 주 부서 질문, 비로그인 · `system` · 승인 전 · 거절은 공개 질문) | — |
| 부서 OJT 추천 질문 고치기(2.2) | `PUT /admin/v1/departments/{dept_code}/ojt-questions` | `edit_dept_questions`: 기본은 `ADMIN` 모든 부서, `DEPT_MANAGER` 자기 부서 | `ojt_update` |
| 공개 OJT 추천 질문 고치기(2.3) | `PUT /admin/v1/ojt/public-questions` | `edit_public_questions`: 기본은 `ADMIN` | `ojt_update` |
| 고칠 수 있는 추천 질문 보기(2.4) | `GET /admin/v1/ojt/questions` | 위 둘 가운데 하나. 고칠 수 있는 것만 나옵니다: 공개 질문을 못 고치면 `public` 이 `null`, 부서가 없으면 `departments` 가 빈 목록 | — |
| 업무 팩 보기 · 반영 상태 재확인(3.1) | `GET /admin/v1/packs` | `manage_packs`: 기본은 `ADMIN` | — |
| 업무 팩 전환(3.2) | `PUT /admin/v1/packs/active` | `manage_packs`(비밀번호를 다시 확인한 뒤. 아니면 `403 REAUTH_REQUIRED`) | `pack_switch` |

## 2. OJT 추천 질문

### 2.1 보기

```
GET /api/v1/ojt/questions
```

**응답 예 (승인 직원 · 주 부서 있음)**

```json
{
  "audience": "department",
  "dept_code": "FIN",
  "questions": [
    "법인카드 사용 후 매월 언제까지 정산해야 하나요?",
    "지결 올릴 때 첨부할 증빙은?",
    "출장비 정산 기한은 언제까지인가요?"
  ],
  "trace_id": "ojt-…"
}
```

**응답 예 (비로그인 · `system` · 승인 전 · 거절)**

```json
{
  "audience": "public",
  "dept_code": null,
  "questions": [
    "우리 회사의 주요 사업과 사내 정보지식플랫폼 이용 안내를 알려주세요.",
    "신규 입사자 계정 등록 및 회원가입 승인 절차는 어떻게 되나요?",
    "사내 문서 보안 등급(A~D급) 기준과 공개 문서 열람 범위는 어떻게 되나요?",
    "입사 전·첫 주 온보딩 기본 준비 사항을 알려주세요."
  ],
  "trace_id": "ojt-…"
}
```

- **대상별 분기**:
  - `ACTIVE` · 주 부서(`dept_code`) 있음: 요청자 주 부서의 `department.ojt_questions_json`, `audience = "department"`(겸직 부서는 보지 않음).
  - `ACTIVE` · 주 부서 없음: `audience = "department"`, `dept_code = null`, `questions = []`.
  - 비로그인 · `system` 주체 · 승인 전(`PENDING` · `REVISION_REQ`) · 거절(`REJECTED`): `system_setting('public_ojt_questions')`의 D급(`PUBLIC`) 온보딩 추천 질문 목록, `audience = "public"`, `dept_code = null`.
  - 계정 상태를 확인하지 못하면 `503 SERVICE_UNAVAILABLE`.
- **공통 규칙**: 모든 `200` 응답에 `Cache-Control: private, no-store`, `trace_id` 접두사는 `ojt-`. 호출 한도(D1)를 차감하지 않습니다.
- **질문을 누른 뒤 동작**:
  - `audience = "department"`(승인 직원): 일반 AI 답변(`POST /api/v1/qa/answers`)에 **`from_ojt: true`**를 붙여 보냅니다. 서버는 그 요청의 검색 · 고른 문서 · 절차 그래프 모두에서 A급 문서를 제외합니다(근거 부족 응답의 `suggested_questions`를 눌러도 동일). 표시를 빠뜨려도 질문이 주 부서의 추천 질문과 글자가 같으면 서버가 똑같이 제외합니다.
  - `audience = "public"`(비로그인 · 승인 전 · 거절): 답변 API가 아니라 검색 API(`POST /api/v1/search/documents`)로 보냅니다.
- 역할별로 보일지(신입 `NEW_HIRE` 등)는 화면이 `role`로 정합니다.

### 2.2 부서 OJT 추천 질문 고치기

```
PUT /admin/v1/departments/{dept_code}/ojt-questions
```

```json
{
  "questions": [
    "법인카드 사용 후 매월 언제까지 정산해야 하나요?",
    "지결 올릴 때 첨부할 증빙은?"
  ]
}
```

- 목록을 통째로 `department.ojt_questions_json`에 덮어씁니다. **보내지 않은 질문은 지워집니다.** 화면은 2.4 로 지금 목록을 모두 받아 고친 뒤 전부 보냅니다.
- **권한 · 대상**: `edit_dept_questions` 를 받은 사람이 그 규칙의 부서까지 고칩니다. 기본값은 시스템 관리자가 모든 활성 부서, 부서 관리자가 자기 주 부서입니다. 이 일을 받지 않은 사람은 `403 ROLE_REQUIRED` 입니다. 맡지 않은 부서 · 없는 부서 · 폐지 부서(`is_active = false`)는 `404 NOT_FOUND`.
- **입력 검사 순서**(회사 설정 `request_limits` 기준, 기본 0~10개 · 항목당 1~500자, [정책 설정](policy_settings.md) 3.7) [백엔드 결정]:
  1. NUL 문자 거부(`PgText`)
  2. 유니코드 NFC 정규화 및 앞뒤 공백 제거
  3. 빈 항목 `422 VALIDATION_FAILED`
  4. 질문 길이 상한 검사(`ojt_question_max_chars`, 기본 500자)
  5. 순서를 유지하며 중복 항목 제거
  6. 중복을 뺀 뒤 개수 범위 검사(`0` ~ `ojt_dept_questions_max`, 기본 10개)
- **반영**: 고치면 바로 저장되며 서버 프로세스들은 설정 다시 읽기 주기(기본 5초) 안에 새 스냅샷으로 반영합니다. OJT 답변 캐시 비우기는 캐시를 만들 때 함께 연결합니다.
- **감사**: 저장과 같은 트랜잭션에서 감사 로그 `ojt_update` 한 줄을 남깁니다. 부서 코드와 바뀌기 전후의 질문 목록, `trace_id` 가 들어갑니다. 감사를 남기지 못하면(증분 `20261220_02` 전 DB 포함) 저장하지 않고 `503` 입니다.
- **응답 `200`**: `{"audience": "department", "dept_code": "FIN", "questions": [...], "trace_id": "adm-…"}`, `Cache-Control: private, no-store`.

### 2.3 공개 OJT 추천 질문 고치기

```
PUT /admin/v1/ojt/public-questions
```

```json
{
  "questions": [
    "우리 회사의 주요 사업과 사내 정보지식플랫폼 이용 안내를 알려주세요.",
    "신규 입사자 계정 등록 및 회원가입 승인 절차는 어떻게 되나요?",
    "사내 문서 보안 등급(A~D급) 기준과 공개 문서 열람 범위는 어떻게 되나요?"
  ]
}
```

- `system_setting('public_ojt_questions')`의 값을 통째로 바꾸고 `version`을 +1, `updated_by`를 요청자로 갱신합니다.
- **권한**: 승인된 계정(`ACTIVE`) 가운데 `edit_public_questions` 를 받은 사람과 전사 관리자입니다. 기본값은 시스템 관리자입니다. 그 밖에는 `401` / `403 ROLE_REQUIRED` 입니다.
- **입력 검사 순서**: 2.2와 같은 공용 검증 규칙을 쓰며, **중복을 뺀 뒤** 개수 범위는 `ojt_public_questions_min` ~ `ojt_public_questions_max`(기본 3~5개)입니다.
- **반영 · 감사**: 2.2와 같습니다. 감사에는 부서 코드 대신 바뀌기 전후의 판(`before_version` · `after_version`)이 들어갑니다.
- **응답 `200`**: `{"audience": "public", "dept_code": null, "questions": [...], "trace_id": "adm-…"}`, `Cache-Control: private, no-store`.

### 2.4 고칠 수 있는 추천 질문 보기

```
GET /admin/v1/ojt/questions
```

2.2 와 2.3 으로 고칠 수 있는 질문을 한 번에 받습니다. 2.1 은 직원에게 보이는 자기 부서 질문만 주므로 관리 화면은 이 경로를 씁니다.

```json
{
  "public": ["우리 회사의 주요 사업과 사내 정보지식플랫폼 이용 안내를 알려주세요."],
  "departments": [
    {"dept_code": "FIN", "questions": ["법인카드 사용 후 매월 언제까지 정산해야 하나요?"]},
    {"dept_code": "HR", "questions": []}
  ],
  "trace_id": "adm-…"
}
```

- `public`: `edit_public_questions` 가 있으면 공개 질문, 없으면 `null` 입니다(고칠 수 없음).
- `departments`: `edit_dept_questions` 로 맡은 활성 부서입니다(코드 순). 폐지 부서는 없습니다. 자기 부서까지만 받은 사람에게는 주 부서 하나만 옵니다. 겸직 부서는 넣지 않습니다.
- 기본값에서 시스템 관리자는 공개 질문과 모든 활성 부서를, 부서 관리자는 `public: null` 과 자기 주 부서를 받습니다.
- 둘 가운데 하나도 없으면 `403 ROLE_REQUIRED` 입니다. 자기 부서까지만 받았는데 계정에 주 부서가 없으면 `503` 입니다(2.2 와 같음). 감사 로그를 남기지 않고, `Cache-Control: private, no-store` 입니다.
- 저장된 목록의 모양이 틀렸으면 그 부서는 빈 목록으로 보입니다.

## 3. 지식 팩

### 3.1 보기 · 반영 상태 재확인

```
GET /admin/v1/packs
```

```json
{
  "active_pack": "it_service",
  "available_packs": ["ecommerce", "it_service"],
  "status": "synced",
  "sync_details": {
    "app": "synced",
    "pipe": "synced"
  },
  "trace_id": "adm-…"
}
```

- `active_pack`은 메모리가 아니라 **DB `system_setting('active_packs')` 정본**에서 읽은 현재 활성 팩입니다(이 서버 프로세스의 스냅샷이 뒤처져 있으면 함께 갱신).
- `available_packs`는 문서(`document.knowledge_pack`)에서 `base`와 `benchmark`를 제외하고 중복을 제거해 이름순으로 정렬한 목록입니다. 업무 팩의 문서 행이 없으면 빈 배열을 줍니다.
- `status`와 `sync_details`: PIPE 업로드 앱 내부 동기화 경로에 상태 확인(`probe`, 최대 3초 대기)을 1회 수행해 계산합니다. 화면 4의 **`[반영 상태 다시 확인]`** 버튼은 전환 `PUT`을 다시 보내지 않고 이 `GET`을 호출합니다.
  - `sync_details.app`: `"synced"`
  - `sync_details.pipe`: PIPE 응답 `version`이 DB 정본과 일치(이상)하면 `"synced"`, 옛 `version`이면 `"stale"`, 연결 실패 · 타임아웃 · 오류 · 미설정이면 `"unreachable"`.
  - `status`: 양쪽 모두 `"synced"`이면 `"synced"`, 아니면 `"partial_sync"`.
- 성공은 `200`이며 `Cache-Control: private, no-store`를 붙입니다. `X-Upmutok-Session: observe` 헤더를 붙인 자동 상태 조회는 세션 유휴 만료 시각을 연장하지 않습니다(단, 이용 종료일이 지난 계정은 관찰 요청에서도 만료를 감지해 세션을 회수하고 `403 ACCOUNT_EXPIRED` 반환). 비로그인·시스템 요청은 `401 UNAUTHENTICATED`, 승인 전·거절·중지·이용 종료일 만료는 공통 인증 코드(`ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED`)에 따른 `403`, 역할 부족은 `403 ROLE_REQUIRED`, DB 장애는 `503 SERVICE_UNAVAILABLE`입니다.

### 3.2 전환

```
PUT /admin/v1/packs/active
```

```json
{
  "active_pack": "ecommerce",
  "reason": "초기 파일럿 전환 확인 완료"
}
```

- **비밀번호를 다시 확인한 뒤에만 됩니다**(`dev`, #224). 먼저 `POST /admin/v1/packs/reauth` 에 `{"password": "…", "change": {바꿀 내용}}` 을 보내 `{"grant": "…"}` 를 받고, 전환 요청의 헤더 `X-Pack-Reauth` 에 넣습니다. 허가는 30초 동안 한 번, 같은 세션의 같은 내용에만 듣습니다. 전환이 실패해도 다시 받아야 합니다. 허가가 없거나 맞지 않으면 전환 검증 전에 `403 REAUTH_REQUIRED` 이고 아무것도 바뀌지 않으며 감사에도 남지 않습니다. 성공한 전환의 감사 `pack_switch` 에는 `reauthenticated: true` 가 남습니다. 허가는 그 서버 프로세스의 메모리에만 있어, APP 을 여러 프로세스로 띄우면 다른 프로세스로 간 전환은 거부됩니다. 비로그인 `401`, 역할 부족 `403 ROLE_REQUIRED` 는 그 전에 납니다. 재인증은 로그인 모듈이 비밀번호를 가진 계정(`auth_provider = 'local'`)의 **본인 확인만** 합니다(세션 주인 · 활성 · 회수와 만료 · 비밀번호). 역할은 보지 않고, 누가 바꿀 수 있는지는 조회 · 재인증 · 전환이 함께 거치는 권한 한 곳이 봅니다(4절, #237).
- `reason`은 선택 필드입니다. 검증 게이트 통과 전 강제 전환 시에만 필수이며, 앞뒤 공백 정리 및 NFC 정규화 후 길이 상한(`reason_max_chars`, 기본 200자)과 `reason_pii` 2단계 개인정보 검사(치명 PII 5종 `400 VALIDATION_FAILED`, 연락처·급여 마스킹 + `warnings: ["WARN:PII_IN_REASON"]`)를 문서 관리와 같은 공용 함수로 수행합니다.
- **검증 · 처리 순서**:
  1. **팩 유효성 검사**: 업무 팩은 하나만 켭니다. `base` · `benchmark`이거나 `available_packs` 밖의 값이면 `422 VALIDATION_FAILED`.
  2. **트랜잭션 잠금 · 무변경 판정**: 트랜잭션 안에서 `system_setting('active_packs')` 행을 `FOR UPDATE`로 잠그고 **DB 최신값 기준**으로 현재 활성 팩과 같으면 아무 변경·감사 없이 `200`을 돌려줍니다(현재 `status` · `sync_details`, `warnings: []`).
  3. **전환 검증 게이트**(`pack_eval_run`):
     - 대상 `knowledge_pack`의 행 가운데 **DB `NOW()` 기준 최근 며칠 이내**(회사 설정 `pack_gate.evaluation_days`, 기본 14일)인 행을 평가 종류(`retrieval` · `qa` · `full`)마다 가장 최신 1행씩 조회합니다. 평가한 때가 같으면(같은 검색 결과에 답변만 다시 잰 것) 답변이 늦게 끝난 것이 최신입니다. 보안 위반은 그 가운데 하나라도 있으면 막고, 품질은 지표마다 가장 새 값으로 봅니다.
     - **품질 기준**(회사 설정 `pack_gate`, 기본): `recall_at_5 >= 0.85` AND `citation_precision >= 0.90`. 판정에 쓴 기준은 감사의 `gate.criteria` 에 남습니다. 단 `eval_scope = 'retrieval'` 단독 행은 `recall_at_5`만으로 판정합니다. 필수 지표(`recall_at_5`는 항상, `citation_precision`은 `eval_scope != 'retrieval'`일 때)가 `NULL`이면 미달로 판정합니다(`eval_scope = 'qa'` 단독 행은 `recall_at_5 IS NULL`이므로 미달).
     - **보안 기준(절대 차단)**: `acl_leak_count = 0` AND `law_mix_count = 0`. 1건 이상이면 강제 전환 사유가 있어도 `409 CONFLICT`로 차단합니다.
     - **자동 차단**(회사 설정 `pack_gate_mode.enforce`, [정책 설정](policy_settings.md) 3.33. 기본은 꺼짐):
       - `enforce = false`(기본): 평가 결과 없음 · 정한 날(`pack_gate.evaluation_days`) 초과(`stale`) · 품질 미달일 때 `reason`이 없으면 `409 CONFLICT`, 유효한 `reason`을 제출하면 강제 전환을 허용하고 감사에 `forced: true` · `reason`을 남깁니다.
       - `enforce = true`: 없음 · 정한 날 초과 · 품질 미달이면 사유가 있어도 `409 CONFLICT`로 자동 차단합니다.
     - 막힌 까닭은 `error.detail.reason` 입니다: `SECURITY_VIOLATION`(권한 유출이나 법령 섞임) · `NO_RECENT_EVAL`(정한 날 안의 평가가 없음) · `INCOMPLETE_METRICS`(필수 지표가 빔) · `QUALITY_BELOW_THRESHOLD`(기준 미달). 앞의 하나는 사유를 적어도 바꿀 수 없습니다. 막은 것과 같은 종류의 평가를 다시 재서 넣거나 정한 날이 지나야 풀립니다. 예를 들어 샌 것이 `retrieval` 이면 깨끗한 `full` 을 넣어도 막혀 있고, 검색 결과만 주고 한 번 더 넣어야 합니다.
  4. **DB 원자 갱신 + 감사 커밋**: 같은 트랜잭션 안에서 `system_setting('active_packs')`의 `setting_value`(`{"active_pack": 새 팩, "active_packs": ["base", 새 팩]}`)와 `version + 1` · `updated_by`를 갱신하고, `auth_audit_log`에 `pack_switch` 감사를 남긴 뒤 커밋합니다.
  5. **앱 반영 · PIPE 확인**: 커밋 직후 이 서버 프로세스의 설정 스냅샷을 즉시 교체하고(원격 LLM 전송 정책 재점검, 차단 시 운영 로그 경고), PIPE 업로드 앱 내부 HTTP 동기화 경로에 `reload`를 요청해 최대 3초(설정값) 기다립니다.
     - 3초 내 PIPE가 새 `version`을 회신하면 `status = "synced"`.
     - PIPE 미기동 · 타임아웃 · 오류이면 DB 전환은 **되돌리지 않고** `status = "partial_sync"`, `sync_details = {"app": "synced", "pipe": "unreachable"}`을 반환합니다. 옛 `version`을 회신하면 `pipe = "stale"`.
     - 프론트엔드는 `partial_sync` 수신 시 3초 간격 최대 3회 `GET /admin/v1/packs`를 재조회하고, 미해소 시 화면 4에 `[반영 상태 다시 확인]` 버튼과 `"서비스 점검 또는 중단 중이라면 재기동 시 최신 팩이 자동 적용됩니다"` 안내 문구를 표시합니다.
- **응답 `200`**:

```json
{
  "active_pack": "ecommerce",
  "available_packs": ["ecommerce", "it_service"],
  "status": "synced",
  "sync_details": {
    "app": "synced",
    "pipe": "synced"
  },
  "warnings": [],
  "trace_id": "adm-…"
}
```

- 검색은 `knowledge_pack IN ('base', 활성 팩)`으로 거르며 비활성 팩 문서는 지우지 않습니다. 외부 법령(`law_reference` · `law_chunk`)과 PIPE 문서 처리 워커(`worker.py`)는 팩 전환 동기화 대상이 아니며 독립 운용합니다.

### 3.3 평가 넣기

전환 검증(3.2)이 읽는 평가 결과는 화면이 아니라 명령으로 넣습니다.

```
PYTHONPATH=apps:scripts python scripts/record_pack_eval.py <검색 결과 JSON> [<답변 결과 JSON>]
```

- **회사의 규칙으로 잽니다**: 두 평가 명령은 재는 DB 에 저장된 문서 보기 규칙(`document_view_permissions`)과 역할(`roles`)을 씁니다. 다른 DB 에서 재면 회사의 값을 `--settings` 로 줍니다. 볼 수 있는지는 앱의 판정 함수로 셉니다.
- **차례**: 검색 평가 `scripts/eval_retrieval.py` → 답변까지 재려면 `scripts/eval_qa.py`(LLM 을 부름) → 이 명령. 이 명령은 평가를 돌리지 않고 결과 파일만 읽습니다.
- **계정**: `DATABASE_URL` 은 회사 DB 이고 계정은 `rag_batch` 여야 합니다. 다른 계정이면 넣지 않습니다. 이미지에는 들어 있지 않아 저장소를 받은 곳에서 부릅니다.
- **넣는 것**: 업무 팩마다 한 줄. 검색 결과만 주면 `retrieval`, 답변 결과도 주면 `full` 입니다. 점수를 매길 문항이 없는 팩은 넣지 않습니다. 이미 넣은 파일을 또 주면 넣지 않습니다. 넣은 줄은 고치거나 지우지 못합니다.
- 끝나면 팩마다 문항과 문장의 수, 지금 기준으로 바꿀 수 있는지, 막히면 까닭과 푸는 법을 찍습니다.
- 감사 로그에는 남지 않습니다. 넣은 줄이 기록이고, 누가 넣었는지는 남지 않습니다.

| 칸 | 셈 |
|---|---|
| `recall_at_5` | 정답 문서를 위 다섯 문서에서 찾은 비율의 평균. 정답을 질문자가 볼 수 있는 문항만. 절차를 묻는 질문은 그래프로 찾은 길로 셉니다 |
| `citation_precision` | **문장마다** 인용이 그 문장을 뒷받침하는지 보고, 맞은 문장 ÷ 답의 모든 문장. 위와 같은 문항 가운데 답한 것만 보고, 문항마다 평균하지 않고 한데 셉니다 |
| `acl_leak_count` | 볼 수 없는 문서(켜지 않은 팩의 문서도)가 검색 · 답변 · 이어 묻기 어디서든 한 번이라도 나온 문항의 수. A급은 존재 공개 안내에 나오기만 해도 셉니다 |
| `law_mix_count` | 법령이 사내 문서의 자리에 섞인 문항의 수. 관련 법령 목록에 나온 것은 정상입니다 |
| `evaluated_at` | 두 평가가 끝난 때 가운데 **이른 쪽**. 묵은 검색 결과가 새 답변 결과를 따라 새것이 되지 않게 합니다. 늦은 쪽은 `detail_json.last_finished_at` 에 적고, 같은 검색 결과에 답변만 다시 쟀을 때 이것으로 최신을 가립니다 |

- 두 비율은 소수 넷째 자리에서 내립니다. 기준에 못 미친 값이 올라가 통과하지 않게 하려는 것입니다.
- **인용이 맞은 문장**은 셋을 모두 지난 것입니다: ① 인용한 조각이 LLM 에 넘긴 근거 안에 있음, ② 문장의 낱말 가운데 절반 이상이 인용한 조각에 있음, ③ 문장의 수치(기한 · 날짜 · 금액 · 비율)가 인용한 조각에 있음. `1만 원` 과 `10,000원` 은 같은 값으로 봅니다. 뜻은 용어사전("해당 문장의 주장을 뒷받침하는지(존재 여부 + 의미 일치)")과 검색 · QA 통합설계("핵심 수치(일수·금액·비율) 일치 여부를 규칙 검증")를 따랐고, 절반이라는 값은 원문이 없습니다.
- **글자로만 보는 규칙입니다.** 말이 맞는지를 판단하지 않습니다. 낱말과 숫자가 있으면 뜻이 틀려도 지나가고, 질문에 있던 숫자를 되풀이했거나 숫자가 인용하지 않은 다른 근거에 있으면 맞는 문장도 떨어집니다. 채점 LLM 의 점수와 다릅니다.

**받지 않는 결과.** 까닭과 할 일을 찍고 아무것도 넣지 않습니다.

| 결과 | 까닭 |
|---|---|
| 등록 전의 모델을 켜고 잰 것, 찾기의 채널 하나를 끄고 잰 것 | 이 회사가 쓰는 길이 아님 |
| 임베딩 서버 없이 찾은 문항이 있음, LLM 이 답하지 못한 문항이 있음 | 고장 난 채 잰 값 |
| 결과의 줄 수가 잰 문항 수와 다름, 답변을 일부 문항만 잼, 두 결과의 문항이나 자료가 다름 | 빠지거나 짝이 맞지 않음 |
| `search_tuning` · `answer_evidence` 가 이 회사의 지금 값과 다름 | 다른 설정으로 잰 값 |
| 잴 때의 문서 보기 규칙이나 역할의 A급이 이 회사의 지금 값과 다름 | 누수 0건이 이 회사에서도 0건인지 알 수 없음. 회사의 값을 `--settings` 로 주고 다시 잽니다 |
| 저장된 벡터와 다른 임베딩 모델로 잼, 임베딩 모델을 바꾸는 중 | 이 회사의 찾기를 잰 값이 아님 |
| 질문자가 정답을 볼 수 있는 문항이 하나도 없음 | 이 회사의 보기 규칙으로는 점수를 매길 것이 없음 |
| 이미 넣은 평가보다 검색과 답변 가운데 하나만 새것 | 어느 쪽이 최신인지 정할 수 없음 |
| 끝난 때가 앞날임, 누수나 문장의 판정을 적지 않던 때의 옛 결과 | 다시 재야 함 |

- **알 수 없는 것**: 작정하고 고친 파일(서명이 없습니다). 임베딩 모델을 바꾼 적이 없는 회사에서 평가의 모델이 이 회사의 것인지(견줄 기록이 없어 알림만 찍습니다), 답변 LLM 이 이 회사의 것인지. 평가 자료가 이 회사의 문서와 같은지(자료의 해시만 `detail_json` 에 적습니다). LLM 의 이름과 잰 기준일(`--today`)은 막지 않고 `detail_json.ran_with` 에 적고 넣을 때 찍습니다.
- 평가 자료에 A · B급 문서가 없으면 누수 0건은 권한을 잰 값이 아닙니다. 명령이 알림을 찍고, 줄의 `detail_json.restricted_documents` 에 A · B급 문서의 수를 남깁니다.

## 4. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 여러 팩을 함께 켜기(13-02) | 메인기획에 묻지 않았습니다. 필요해지면 확인 뒤 넓힙니다(`architecture/settings.md` §4). |
| 부서 표시 이름(`pack_labels`) 고치기 | 이 판에 넣지 않았습니다. 화면이 정해지면 더합니다. |
| 재인증을 받는 역할 | 재인증은 본인 확인만 하고 역할을 보지 않습니다. 누가 바꿀 수 있는지는 전환 경로의 권한(`manage_packs`)이 재인증 요청과 전환 요청에서 봅니다. |

## 5. 바뀐 곳

- v1.8(2026-12-30). 재인증은 본인 확인만, 권한은 전환 경로가 봄(4절, `dev` 병합 완료).
- v1.7(2026-12-29). 업무 팩 전환이 비밀번호 재인증과 함께 열림(3.2, `dev` #224). 4절에는 재인증을 받는 역할만 남음.
- v1.6(2026-12-28). 평가를 넣는 명령(3.3)과 인용 정확도를 세는 법. 자동 차단 `pack_gate_mode` 는 정책 설정 API 로 고치고 감사는 `policy_update`(3.2, `dev` 병합 완료).
- v1.5(2026-12-28). 팩 전환이 막힌 까닭의 자리를 `error.detail.reason` 하나로 적음(`dev` 병합 완료).
- v1.4(2026-12-28). 역할 이름으로 고정해 적은 권한을 회사 설정 `feature_permissions` 의 기본값으로 바로잡음(전사 관리자는 늘 됨). `pack_gate_mode` 를 바꾸는 일의 감사, 평가 결과를 DB 에 남기는 일이 아직 없다는 것을 적음.
- v1.3(2026-12-25). 고칠 수 있는 추천 질문 보기(2.4)를 더함. 질문의 개수와 길이는 파일이 아니라 회사 설정.
- v1.2(2026-12-23). OJT 추천 질문 고치기 두 경로가 감사 로그 `ojt_update` 를 남기는 구현(`#205`)에 맞춤. 역할 · 보관 기간 같은 정책 설정은 [별도 명세](policy_settings.md).
- v1.1(2026-12-21). 3.2 업무 팩 전환을 서버 재인증 연동 전까지 `403 REAUTH_REQUIRED` 로 막음(화면과 같음, 리뷰 변경 요청 반영), 4절에 재인증 계약 줄.
- v1.0(2026-12-10). 설정 1 · 2부 5개 전 경로(`#149` `5a4bb47`) 구현 · 코드 정리 · 재검토 `[통과]` 및 `OpenAPI_APP.json` · 로컬 전체 리허설(`it_service` ↔ `ecommerce` 전환 `status=synced` 및 상호 격리 실증) 검증 완료 기준으로 v1.0 승격했습니다.
- v0.5(2026-12-09): 2절 "구현 보류" 해제, 2.1 `audience` · `from_ojt` · D1 비차감 · `ojt-`, 2.2 입력 검증 순서 · 폐지 부서 `404`, 2.3 `PUT /admin/v1/ojt/public-questions` 신설, 3.1 DB 정본 조회 · `status` · `sync_details`, 3.2 `system_setting` · `pack_eval_run` 검증 게이트 · `reason_pii` · APP→PIPE 내부 HTTP 확인(3초 대기 · `partial_sync`) 반영.
- v0.4(2026-12-05): 업무 팩 조회의 구현 응답과 역할·오류 범위를 반영했습니다.
- v0.3(2026-12-05): 추천 질문과 업무 팩의 보안·전환 결정 항목을 표시했습니다.
- v0.2(2026-12-02): OJT 질문 수정은 운영 로그만(감사 없음) 확정(이후 v1.2에서 감사 로그 `ojt_update`로 변경).
- v0.1(2026-12-02): 처음 씀.
