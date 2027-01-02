# API 명세 — 감사 로그 조회 (관리 기능)

- **판** v1.11 · 2026-12-31(`dev` `1efc7e0d8` 반영 완료)
- **적용 범위** 두 경로 구현 · 검토 완료(`dev` `1efc7e0d8` 반영). `trace_id` 로 찾기, 확장 감사 종류(`qa_answer` · `offboarding_purge` · `original_mark` · `relation_update` · `dept_update`), 상대 문서로 찾기, 거부 사유 `account_expired`, 회사가 정하는 조회 권한과 상세의 가림, 가장 오래된 분기의 첫날 받기, 내용 글 가리기까지 모두 반영돼 있습니다. 로그 · 이벤트 파이프라인 재설계 뒤에도 `auth_audit_log` 는 그대로 유지됩니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md`
- **근거**
  - 서버 설계 `architecture/audit.md` §2(`audit_log_view` 의 `detail_json`) · §3(조회 감사는 "먼저", 못 쓰면 `503`) · §4(조회는 `ADMIN` 만, 1년 안은 PG)
  - 감사 보관 정책(감사 로그 조회도 감사, PG 4분기 → S3 Parquet 3년)
  - 관리 권한 `architecture/auth.md` 5절, 경계 계약(서버 계정 `rag_app` 의 `auth_audit_log` `INSERT` · `SELECT`, 보관 정책)
  - `init_v2.2.sql` `auth_audit_log`(분기 파티션, 액션 28종) + 감사 가드 증분 `20261220_02`(`policy_update` · `ojt_update` · `golden_export`) + `20261226_04`(`qa_answer`) + `20261229_01`(`offboarding_purge` · `original_mark`) + `20261231_05`(`relation_update` · `dept_update`)
- **검토**: 서브기획(화면 4 감사 조회 화면)

## 1. 개요

- **화면**: 화면 4(관리자 콘솔)의 감사 조회
- **하는 일**: 감사 로그를 기간 · 액션 · 사람 · 문서로 찾아 보고 CSV 로 내려받습니다.
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 전사 관리자(`COMPANY_ADMIN`)와, 회사 설정 `feature_permissions`([정책 설정](policy_settings.md) 3.2)의 `view_audit` 를 받은 사람. 기본은 `ADMIN` 만입니다. 그 밖은 `403 ROLE_REQUIRED`. 로그인 · 계정 상태는 공통 규칙대로입니다.
- **조회도 감사합니다.** 조회 · 내려받기마다 결과를 내기 전에 `audit_log_view` 를 먼저 남깁니다. 남기지 못하면 결과를 내지 않고 `503 SERVICE_UNAVAILABLE` 입니다(감사 없이 감사 로그를 보는 일을 막음, `architecture/audit.md` §3).
- **볼 수 있는 기간**: PG 의 `auth_audit_log` 에 붙어 있는 분기 파티션 전체입니다. 분기 수를 코드에 적어 두지 않고 요청 때마다 실제 파티션을 읽습니다.
  - PG 에 둘 기간은 설정 `retention_policy.audit_db_keep_quarters`(기본 4분기, 2 ~ 20분기)입니다. 이 기간이 지난 분기도 파티션을 떼어 내기 전까지는 보입니다.
  - 떼어 낸 분기는 이 API 로 볼 수 없습니다. 오래된 기록의 보관과 보고서는 S3 Parquet 몫입니다.
  - 한 번에 조회하는 기간은 366일까지입니다. 더 긴 기간은 나눠서 조회합니다.

## 2. 조회

```
GET /admin/v1/audit-logs?from=2026-12-01&to=2026-12-02&action=doc_approve,doc_reject&doc_id=IT-FIN-008&limit=100
```

| 쿼리 | 필수 | 설명 |
|---|---|---|
| `from` · `to` | ○ | 한국 날짜(`YYYY-MM-DD`), 둘 다 그날을 포함합니다. 기간은 366일까지(설정 `audit_range_max_days`)이고, PG 에 붙어 있는 분기 파티션(한국 시각 1 · 4 · 7 · 10월 1일 00:00 에 시작) 안이어야 합니다 — 아래쪽은 붙어 있는 가장 오래된 분기의 시작, 위쪽은 한국 날짜 오늘. 넘거나 가운데에 떼어 낸 분기가 끼어 있으면 `422`(기록이 없는 기간으로 잘못 읽지 않게 빈 결과로 주지 않음) |
| `action` | | 감사 종류(경계 계약 1.3, `architecture/audit.md` §2) 가운데 하나 이상(쉼표). 모르는 값은 `422`. 관계와 충돌 쌍을 등록 · 고침 · 되살림은 `relation_update`, 거둠은 `review_revoke`, 관계의 종류를 더함 · 고침은 `relation_type_update`, 부서를 만듦 · 고침 · 끔은 `dept_update` 입니다. 부서에 추천한 문서를 승인해 열람 부서가 바뀐 일은 `doc_acl_update` 이고 `detail.task_id` 가 있습니다 |
| `reason` | | `acl_denied` 의 거부 사유 6종(`dept_forbidden` · `grade_a_denied` · `not_found` · `role_required` · `header_unreadable` · `account_expired`) 가운데 하나 이상(쉼표). 주면 `acl_denied` 기록만 나옵니다(`action` 에 다른 액션이 같이 있어도). `action` 을 같이 주었는데 `acl_denied` 가 없으면 `422`(`error.field = reason`). 모르는 값 `422` |
| `actor_user_id` | | 한 사람이 한 일 |
| `target_user_id` | | 한 계정을 대상으로 한 일(인증 모듈의 승인 · 막기 등) |
| `doc_id` | | `detail_json.doc_id` 가 이 문서인 기록, **관계나 충돌 쌍의 상대(`detail_json.other_doc_id`)가 이 문서인 기록**, 근거 목록(`detail_json.docs`)에 이 문서가 있는 AI 답변 `qa_answer`(64자까지). 관계는 두 문서의 일이라 어느 쪽으로 찾아도 같은 줄이 나옵니다. 화면에 보이지 않고 LLM 에만 보낸 답변도 나오므로 `shown` · `sent` 로 가려 봅니다 |
| `trace_id` | | `detail_json.trace_id` 가 이 번호인 기록. 답변이나 신고 상세의 번호로 그 답변의 `qa_answer` 를 찾습니다. 모양(영문 소문자 1 ~ 8자 + `-` + 16진수 32자)이 틀리면 `422`. 기간(`from` · `to`)은 이때도 필요합니다 |
| `limit` | | 기본 100, 최대 500(설정 `audit_limit_default` · `audit_limit_max`) |
| `cursor` | | 앞 응답의 `next_cursor` 를 그대로 보냄(64자까지, 요청 기간 밖 시각이면 `422`). 안의 시각은 한국 시각이고 시간대 표기는 없음 |

```json
{
  "logs": [
    {
      "log_id": "…",
      "created_at": "2026-12-02T16:20:11+09:00",
      "action": "doc_reject",
      "actor": {"user_id": "…", "name": "김민서", "dept_code": "FIN", "role": "admin"},
      "target_user_id": null,
      "ip_address": null,
      "detail": {"doc_id": "IT-FIN-008", "version_id": "…", "doc_version": "v1.2", "reason": "정산 기한 근거 조항이 빠짐", "trace_id": "adm-…"}
    }
  ],
  "next_cursor": "…",
  "trace_id": "adm-…"
}
```

- 응답 머리글 `Cache-Control: private, no-store`.
- 늦은 순(`created_at` · `log_id`)입니다. `next_cursor` 가 `null` 이면 끝입니다. 시각은 `+09:00` 이고 마이크로초가 0 이 아니면 붙습니다.
- 가장 오래된 붙은 분기의 첫날부터 `from` 으로 받습니다. 예: 2026_q4 가 가장 오래된 분기면 `from=2026-10-01` 은 받고 `from=2026-09-30` 은 `422` 입니다.
- `actor` 는 사람이 없는 기록이나 계정이 지워진 기록이면 `null` 입니다. 사람이 없는 기록은 매일 종료 `doc_expire`, 비로그인 D급 `doc_view`, 이용 종료일이 지나 새벽에 꺼진 계정의 `deactivate`, 저장소에서 원본이 지워져 내려간 문서의 `doc_unpublish`(`detail.trigger = original_removed`) 등입니다. 앞의 셋은 오류나 침입이 아닙니다. **마지막 것은 누가 저장소에서 원본을 직접 지웠다는 뜻이라 확인합니다**("운영 보안 경고"). 누가 지웠는지는 이 기록이 아니라 저장소의 접근 기록에 있습니다. 이름 · 부서 · 역할은 조회 때의 계정 값입니다. 역할은 DB 값 그대로(소문자)입니다: `company_admin` · `admin` · `dept_manager` · `employee` · `new_hire` 와 **회사가 만든 역할의 값**. 화면은 모르는 값이 와도 그 값을 그대로 보입니다. 이름은 회사 설정 `roles` 에 있습니다.
- **상세를 받는 사람**: 관리 목록에서 모든 문서를 다루는 사람(시스템 관리자 · 전사 관리자)과 모든 문서를 보는 사람(모든 문서 보기와 A급 `all` 을 받은 역할). 그 밖에 `view_audit` 를 받은 사람은 `detail` 에 `via` · `trace_id` 와 `detail_hidden: true` 만 받습니다. 누가 · 언제 · 무슨 일 · 접속 주소는 보입니다. 이 사람이 `doc_id` 나 `reason` 으로 찾으면 `403 ROLE_REQUIRED`(`error.field`)입니다. 찾아지는지로 문서가 있는지 알 수 있기 때문입니다. CSV 도 같습니다.
- `detail` 은 `detail_json` 그대로이되, 요청자가 볼 수 없는 문서 · 개념의 **내용 글** 칸은 `null` 로 가립니다(12-31 사용자, #237 검토 4: 시스템 관리자는 처리 확인만 하고 내용은 자기 부서 것만). 가리는 칸은 `dict_update` 의 `before` · `after` 안의 `canonical_term` · `synonyms` · `description` · `related_doc_ids` 와 `reason`, 문서 관리 사건(`doc_reject` · `doc_approve` · `doc_abandon` · `doc_unpublish` · `doc_extend` · `doc_expire` · `doc_rollback` · `doc_reactivate` · `doc_acl_update` · `doc_acl_rollback`)의 `reason` 입니다. 판이 있으면 판 머리말, 앞뒤 열람 값이 있으면 그것까지 보고, 주인을 찾을 수 없으면 가립니다. 처리 정보(번호 · 상태 · 시각 · 등급 · 부서 코드)는 그대로이고, 전사 관리자는 모두 받습니다. 저장된 기록은 바뀌지 않고 CSV 내려받기도 같습니다. 업로드 사유(`doc_upload`)는 올린 사람의 메모라 가리지 않습니다. 액션마다 들어 있는 값은 `architecture/audit.md` §2 입니다. 감사에는 질문 원문 · 본문 · 비밀번호를 넣지 않으므로(같은 곳) 여기에도 나오지 않습니다.
- **AI 답변 `qa_answer`** 의 `detail` 은 `answered_at` · `result` · `llm` · `embedding` · `docs[]` 입니다(`embedding` 은 질문이 임베딩 서버로 어디까지 나갔는지. 증분 `20261231_11` 앞의 줄에는 없음. 뜻은 `architecture/audit.md` §2). 질문과 답변의 글은 없습니다. `feedback_only` 인 회사에서는 `created_at` 이 피드백이 온 때라, 답한 날로 좁힌 기간에 나오지 않을 수 있습니다. 답한 때는 `answered_at` 입니다.
- 감사 `audit_log_view`: `detail` 에 `from` · `to` · 준 필터(`action` · `reason` 은 정리한 쉼표 글) · `trace_id`(이 조회 요청의 번호). 쿼리로 준 `trace_id` 는 `searched_trace_id` 로 남습니다. `limit` · `cursor` · 결과 행은 넣지 않습니다. 같은 조건으로 다음 쪽을 넘길 때도 한 건씩 남깁니다. 이번 요청이 남긴 감사 행은 결과에서 뺍니다.

## 3. 내려받기

```
GET /admin/v1/audit-logs/export?from=2026-10-02&to=2026-12-02&action=doc_view
```

- 쿼리는 2절과 같고 `limit` · `cursor` 는 없습니다.
- 응답 `200`, `text/csv; charset=utf-8`(BOM 포함), `Content-Disposition: attachment; filename="audit_<from>_<to>.csv"`, `Cache-Control: private, no-store`. 열: `created_at`(`+09:00`) · `action` · `actor_user_id` · `actor_name` · `actor_dept` · `target_user_id` · `ip_address` · `detail`(PG `jsonb` 글, 키 순서는 PG 정규화). `= + - @ 탭 CR` 로 시작하는 글 칸은 수식으로 열리지 않게 앞에 `'` 를 붙입니다.
- 한 번에 100,000행까지(설정 `audit_export_max_rows`)입니다. 넘으면 내려받지 않고 감사 행도 되돌린 뒤 `422`(`error.field = to`, 기간 · 조건을 좁힘). AI 답변마다 한 줄이 남으므로, 답변이 하루 1,000건이면 조건 없이는 100일쯤에서 이 상한에 닿습니다. 기간이나 `action` 으로 좁히거나 설정을 올립니다.
- 감사 `audit_log_view` 에 `export: true` 를 더합니다.

## 4. 오류

| HTTP | `code` | 언제 |
|---|---|---|
| 401 · 403 | 공통 | 로그인 · 계정 상태 |
| 403 | `ROLE_REQUIRED` | `view_audit` 가 없음. 상세를 받지 못하는 사람이 `doc_id` · `reason` 으로 찾음(`error.field`) |
| 422 | `VALIDATION_FAILED` | `error.field` 규칙: 날짜 모양 · 빠짐 → 그 날짜, 순서 · 기간 상한 · CSV 행 수 초과 → `to`, 쓸 수 없는 두 끝 날짜(`from=0001-01-01` → `from`, `to=9999-12-31` → `to`)는 분기 판정보다 먼저, 붙어 있는 분기 밖은 시작이 밖이거나 떼어 낸 분기 안이면 `from` · 끝이 밖이거나 가운데 분기가 빠졌으면 `to`, `reason` · `action` 짝 → `reason`, 그 밖 필터 · `limit` · `cursor` → 그 이름. 여러 오류면 첫 오류 |
| 503 | `SERVICE_UNAVAILABLE` | 조회 중 DB 오류(감사 `audit_log_view` 를 남기지 못함 · 결과 읽기 · 커밋, 다른 관리 경로의 일반 DB 오류 `500` 과 다름 — 감사 없이 감사 로그를 보지 않게). 글은 원인과 상관없이 같음. 한도 설정이 빠져서 나는 `503` 은 없습니다: 회사 설정 `request_limits` 를 저장한 적이 없으면 기본값(366일 · 10만 행)으로 조회합니다 |

## 5. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 부서마다 나눈 감사 조회 | 없습니다. 감사 줄에는 부서가 없어, 열면 전사 기록이 보입니다(상세는 가림) |
| 신청자의 보완 요청 · 거절 사유 조회 | 인증 모듈 몫입니다(`architecture/audit.md` §4) |
| `doc_id` 조건의 속도 | `detail_json` 에 색인이 없어 기간 안의 줄을 모두 읽습니다(50만 줄에서 90일 약 0.15초). 느리면 `qa_answer` 만의 색인을 더합니다 |

## 6. 바뀐 곳

- v1.11(2026-12-31). 볼 수 없는 문서 · 개념의 내용 글을 읽을 때 가림(2절). 경로와 모양은 그대로. 12-31 사용자(#237 검토 4).
- v1.10(2026-12-29). `qa_answer` 의 상세에 `embedding`(2절). 경로와 모양은 그대로. 증분 `20261231_11`.
- v1.9(2026-12-28). `relation_type_update` 와 `dept_update` 가 남기 시작함. 지식의 화면(관계 · 충돌 쌍 · 후보 · 할 일)에서 볼 수 없는 문서를 부르면 `acl_denied`(`via = knowledge`). 경로와 모양은 그대로.
- v1.8(2026-12-28). 사람이 없는 기록에 원본이 지워져 내려간 문서의 `doc_unpublish`. 사규 빌더의 발행이 `builder_publish` 로 남기 시작함(`doc_upload` 와 겹치지 않음). 경로와 모양은 그대로.
- v1.7(2026-12-28). 감사 종류 `relation_update` · `dept_update`, `doc_id` 로 찾으면 관계의 상대 문서인 것도 나옴.
- v1.6(2026-12-28). 지금 코드와 맞춤: `dev` 병합(`#209`), `actor.role` 에 전사 관리자와 회사가 만든 역할의 값도 옴, 사람이 없는 기록의 종류, 한도 설정이 없어도 `503` 이 아님.
- v1.4(2026-12-27). 분기가 한국 시각 00:00 에 시작하도록 바뀜(증분 `20261228_01`). 가장 오래된 분기의 첫날도 `from` 으로 받음. 앞 판은 그날이 `422` 였음.
- v1.5(2026-12-27). `action` 34종(`offboarding_purge` · `original_mark`).
- v1.3(2026-12-26). `action` 32종(`qa_answer`), `trace_id` 쿼리, `doc_id` 가 답변의 근거 목록도 봄.
- v1.2(2026-12-23). 구현에 맞춤: 볼 수 있는 기간을 "최근 4분기"에서 붙어 있는 분기 파티션 전체로, 가운데 분기가 빠지면 `422`, 쓸 수 없는 두 끝 날짜의 `422`, `cursor` 의 시각을 한국 시각으로, 설정으로 기능 끄기.
- v1.1(2026-12-21). `action` 31종(경계 계약 1.3 — `policy_update` · `ojt_update` · `golden_export`).
- v1.0(2026-12-20). 두 경로 구현에 맞춤: `reason` 쿼리(`acl_denied` 사유 5종), 기간의 위 · 아래 끝과 가장 오래된 분기 첫날 `422`, `error.field` 규칙, 상한 설정 키, 응답 머리글(`Cache-Control: private, no-store`), CSV 수식 방어, 감사 `detail` 내용, 503 범위.
- v0.3(2026-12-05). 관리자 감사 조회와 CSV의 보류 범위를 전달판에 명시했습니다.

- v0.2(2026-12-02): 원안 확정. 내용은 그대로.
- v0.1(2026-12-02): 처음 씀.
