# API 명세 — 신고 (좋아요 · 오답 신고 · 개정 요청)

- **판** v1.9 · 2026-12-30(`dev` 병합 완료)
- **적용 범위** **5개 경로(접수 · 검수 목록 · 상세 · 처리 · Golden QA 내보내기) 모두 구현 · 검토 · Swagger 검증 및 `dev` 병합 완료**(`#127` · `#212`, [APP OpenAPI](schemas/OpenAPI_APP.json)). 답변과 잇기(`answer_trace_id`), 검수자의 표시(`evidence_label` · `useful_chunk_ids` · `candidates`), `can_finish` 와 `FEEDBACK_ANSWER_HIDDEN`, 목록의 `restricted`, 회사 검수 권한(`feature_permissions`) 모두 `dev` 에 반영되어 있습니다. 구현·검토 세부는 4~6절과 8절 참고.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 서버 설계 `architecture/feedback.md` v0.6(저장 · 검수 · 상태 이름 · 검수 담당 · 신고자 표시 · 기한 없음 · 알림 없음 · 원문 사본 없음)
  - 공통 규칙 2절: 신고는 승인된 계정(`ACTIVE`)만
  - 관리 권한 `architecture/auth.md` 5절(신고 검수: `ADMIN` 전체, `DEPT_MANAGER` 소관 문서 관련 신고)
  - `init_v2.2.sql` `answer_feedback`(분기 파티션, `feedback_type` · `review_status` CHECK, `is_golden_candidate` · `golden_candidate_at`, 부분 색인 `idx_answer_feedback_golden_candidate`), 경계 계약(`boundary_contract.md`) 1.6(서버 계정 `rag_app` 의 `answer_feedback` `SELECT` · `INSERT` · `UPDATE`) · 4.11(PG 4분기 뒤 S3 Parquet)
  - 감사 `architecture/audit.md` 2절(`acl_denied`, `via = feedback`)
  - Golden QA 후보 열(`is_golden_candidate` · `golden_candidate_at`), 볼 수 없는 근거의 등급별 표시, 신고 입력의 개인정보 보호
  - 04 설계서 v2.2 3.2절 11번 · 4.2절 2 · 4번(신고 때만 질문 원문 저장, 신고 입력 보호)
- **검토**: 서브기획(화면 1 답변 아래 버튼, 화면 4 신고 검수)

## 1. 개요

- **화면**: 화면 1 답변 탭의 답변 아래 버튼(좋아요 · 오답 신고 · 개정 요청), 화면 4(관리자 콘솔)의 신고 검수
- **하는 일**: 직원이 AI 답변에 남긴 평가를 저장하고, 관리자가 오답 신고 · 개정 요청을 검수하고, 평가에 쓸 Golden QA 후보를 골라 내보냅니다.
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**
  - 접수(2절): 승인된 계정(`ACTIVE`) 모두. 로그인하지 않았으면 `401 UNAUTHENTICATED`, 승인 전 · 거절 · 막힌 계정과 이용 종료일이 지난 계정은 `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED`
  - 검수 · 후보 표시(3~5절): 전사 관리자(`COMPANY_ADMIN`)와 `ADMIN` 은 모든 신고, `DEPT_MANAGER` 는 인용된 문서 가운데 소관 문서(`dept_owner` = 자기 부서)가 하나라도 있는 신고. 그 밖의 역할은 `403 ROLE_REQUIRED`. 회사 설정 `feature_permissions` 의 `review_feedback` 이 누가 어느 부서까지인지 정하고 이것이 기본값입니다
  - Golden QA 후보 내보내기(6절): 전사 관리자와 `ADMIN`(회사 설정 `feature_permissions` 의 `export_golden`)
- 정한 날까지 한시로 열린 부서([계정 명세](accounts.md) 8절)의 B급 근거도 검수자에게 보이고, 신고 끝내기와 Golden QA 내보내기의 판정도 같이 듣습니다.
- 신고자에게 따로 알리지 않습니다. 처리 기한과 자동 만료는 없습니다.
- 신고 자체는 감사 로그에 남기지 않습니다. 처리한 사람 · 시각 · 메모는 신고 행(`resolved_by` · `resolved_at` · `resolution_note`)에 남습니다. 검수하며 사내 문서를 읽은 일과 내보낸 일은 감사에 남습니다: 검수자에게 근거의 글이나 A급이 근거인 답변을 보여 준 판마다 `doc_view`, 볼 수 없는 근거마다 `acl_denied`(4절), 내보내기마다 `golden_export`(6절). 회사가 피드백이 온 답변만 남기게 했으면(`answer_record.mode = feedback_only`) 신고가 온 때 그 **답변**의 `qa_answer` 가 남습니다.

## 2. 접수

```
POST /api/v1/feedback
```

```json
{
  "feedback_type": "error_report",
  "question": "외주 용역 대금은 언제까지 정산하나요?",
  "answer": "외주 용역 대금은 검수 완료일로부터 30일 이내에 정산합니다.",
  "cited_chunk_ids": ["IT-FIN-008::v1.1::c004"],
  "comment": "개정 뒤 20일로 바뀌었습니다",
  "answer_trace_id": "qa-21083c3bfdff47ada298d56d0ca150a9"
}
```

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `feedback_type` | string | ○ | `like`(좋아요) · `error_report`(오답 신고) · `revision_request`(개정 요청) |
| `question` | string | ○ | 사용자가 한 질문. AI 답변과 같은 한도(`qa_question_max_chars`, 기본 500자, `api/qa_answer.md` 2절) |
| `answer` | string | | 화면에 보였던 답변 글. 기본 8,000자까지(회사 설정 `feedback_answer_max_chars`). 근거 부족 · 대체 응답이면 비워도 됩니다 |
| `cited_chunk_ids` | string[] | | 답변이 인용한 `chunk_id`. 기본 20개까지(`feedback_cited_chunk_ids_max_items`) |
| `comment` | string | | 신고 내용. 기본 1,000자까지(`feedback_comment_max_chars`). `like` 에는 받지 않습니다(`422`) |
| `answer_trace_id` | string | | 어느 답변에 대한 피드백인지. AI 답변 응답의 `trace_id` 를 그대로 보냅니다. 모양(영문 소문자 1 ~ 8자 + `-` + 16진수 32자)이 틀리면 `422` |

- **서버가 채우는 값**: 신고자(`user_id`), 신고 때의 부서(`dept_code`) · 활성 팩(`knowledge_pack`), 인용 조각의 판 ID(`cited_version_ids`, `chunk_id` 의 문서 ID · 판 번호로 찾음), `review_status = 'open'`. 답변이 화면에 보인 근거를 신고에 적지 않았으면 서버가 그 판만 적습니다(조각 번호는 비움). 답변과 이어진 신고만입니다.
- **인용 조각 확인**: 모양(`{doc_id}::{doc_version}::cNNN`)이 틀리면 `422` 입니다. 번호로 적는 것은 요청자가 지금 읽을 수 있거나, 이어진 자기 답변이 보여 준 판뿐입니다. 나머지는 까닭과 관계없이 오류 없이 빈 값(`NULL`)으로 저장합니다. 오류로 알리면 볼 수 없는 문서가 있는지 알 수 있기 때문입니다.
- **답변 글은 화면이 보낸 값입니다.** 서버는 답변의 글을 따로 저장하지 않으므로(답변 기록에도 글은 없음), 검수자는 이 글을 그대로 믿지 않고 인용 조각을 다시 불러 봅니다(4절).
- **답변과 잇기**: `answer_trace_id` 가 요청자 본인이 받은 답변이면 신고에 그 번호를 적습니다. 관리자가 신고에서 그 답변의 기록으로 갈 수 있습니다(4절).
  - 이어지지 않아도 신고는 `201` 이고, 이어졌는지는 응답에 알리지 않습니다. 이어지지 않는 경우: 보내지 않음, 본인이 받은 답변이 아님, 회사가 답변 기록을 끔(`answer_record.mode = off`), `feedback_only` 에서 기한(`pending_hours`, 기본 24시간)이 지남. 답변의 기록은 응답 전에 커밋되므로(`api/qa_answer.md` 3.8) 답변을 받자마자 보내도 이어집니다.
  - 잇는 일은 신고를 넣는 것과 한 번에 합니다. 1초 안에 그 답변을 확인하지 못하거나 DB 오류면 신고를 남기지 않고 `503 SERVICE_UNAVAILABLE`("잠시 뒤 다시 시도해 주세요.")입니다. 다시 보내면 이어집니다. DB 가 바쁘거나 감사 표 전체가 잠긴 드문 때(분기 파티션을 만들거나 뗌, 배포)에 납니다. 신고 표가 잠긴 때는 풀릴 때까지 기다렸다가 받습니다. 서버 DB 에 답변 기록 증분(`20261226_04`)이 없는데 회사가 답변 기록을 끄지 않았으면 `answer_trace_id` 를 보낸 신고는 모두 `503` 입니다.
  - `feedback_only` 인 회사에서 `answer_trace_id` 를 보내지 않으면 그 답변의 기록은 남지 않습니다. 좋아요에도 보냅니다.
  - 오류로 끝난 답변 요청에는 신고할 답변이 없습니다. 오류 응답의 `trace_id` 는 보내지 않습니다(보내면 그 오류의 기록과 이어질 수 있습니다).
- 글 값은 앞뒤 공백을 지우고 NFC 로 맞춥니다.
- **개인정보**: 기본으로는 보지 않고 `question` · `answer` · `comment` 를 **쓰인 그대로 저장**합니다. `400` 도 경고도 없습니다. 회사가 설정 `input_pii_policy.feedback`([정책 설정](policy_settings.md) 3.4)을 `protect` 로 두면 업로드 사유와 같은 두 단계입니다. 이때 세 칸에 주민등록 · 외국인등록 · 여권 · 운전면허 · 카드 · 계좌번호가 있으면 받지 않고 `400 VALIDATION_FAILED`(`error.issues = ["DATA:PII_IN_REASON:{종류}"]`, `error.field` 에 필드 이름)입니다. 연락처 · 특정 사람의 급여는 글자마다 `●` 로 바꿔 저장하고 응답에 `warnings: ["WARN:PII_IN_REASON"]` 을 더합니다. 신고는 DB 보관 기간(설정, 기본 4분기) 뒤 장기 보관으로 옮겨져 3년 남으므로, 그대로 남기지 않으려는 회사는 `protect` 로 둡니다.
- 같은 답변에 여러 번 보내도 막지 않습니다(DDL 에 유일 조건이 없음).
- 호출 한도가 켜져 있으면(현재 `dev` 기본값은 꺼짐, 활성화 시) 신고 접수의 계정당 초기값은 `10회/분·50회/일`입니다. 한도에 도달하면 `429 RATE_LIMITED`와 `Retry-After`를 반환합니다. [공통 명세 4.4절](common.md#44-서비스-api-호출-한도)
- 응답 `201`의 예입니다. 여기의 `trace_id` 는 이 신고 요청의 번호이고 답변의 번호가 아닙니다. 답변의 번호는 `qa-` 로, 신고 접수의 번호는 `req-` 로 시작합니다.

```json
{"feedback_id": "8d5a3582-4f16-4298-91f7-25b4e95123ba", "warnings": [], "trace_id": "req-5f0c1b7e9a2d4c638e17b0d4a9f3c256"}
```

## 3. 검수 목록

```
GET /admin/v1/feedback?status=open&type=error_report&sort=oldest&limit=50
```

| 쿼리 | 설명 |
|---|---|
| `status` | `open` · `in_review` · `resolved` · `dismissed` 중 하나 이상(쉼표). 기본 `open,in_review` |
| `type` | `error_report` · `revision_request` · `like` 중 하나 이상. 기본 `error_report,revision_request`(좋아요는 검수 대상이 아님) |
| `sort` | `newest`(기본) · `oldest` |
| `limit` | 1~200, 기본 50(회사 설정 `feedback_review_limit_max` · `feedback_review_limit_default`) |
| `cursor` | 앞 응답의 `next_cursor`. 안의 시각은 한국 시각이고 화면은 풀어 보지 않고 그대로 넘깁니다. 모양이 다르면 `422` |
| `golden` | `true` 면 Golden QA 후보로 표시한 신고만(`type` 기본값을 쓰지 않고 모든 종류) |
| `restricted` | `true` 면 볼 권한이 없어 답변이 가려진 검수자가 있을 수 있는 신고만. 넉넉히 고르므로 보통 검수자도 끝낼 수 있는 신고가 섞입니다. 전사 관리자의 첫 화면에 씁니다 |

```json
{
  "feedback": [
    {
      "feedback_id": "8d5a3582-4f16-4298-91f7-25b4e95123ba",
      "created_at": "2026-12-02T16:10:00+09:00",
      "feedback_type": "error_report",
      "review_status": "open",
      "reporter": {"user_id": "…", "name": "박서연", "dept_code": "FIN"},
      "question": "외주 용역 대금은 언제까지 정산하나요?",
      "comment": "개정 뒤 20일로 바뀌었습니다",
      "cited": [{"chunk_id": "IT-FIN-008::v1.1::c004", "doc_id": "IT-FIN-008", "title": "지출결의서 작성 및 대금 정산 매뉴얼", "dept_owner": "FIN"}],
      "resolved_by": null,
      "resolved_at": null,
      "resolution_note": null,
      "is_golden_candidate": false,
      "golden_candidate_at": null
    }
  ],
  "next_cursor": null,
  "trace_id": "adm-…"
}
```

- 검수 큐에 계정의 표시 이름과 신고 당시 부서를 보입니다. 부서 관리자 소관은 저장된 청크 ID의 문서·판 번호와 실제 판의 일치를 확인한 뒤 현재 문서 소관 부서로 판정합니다.
- 목록에는 답변 글과 조각 본문을 넣지 않습니다. 상세(4절)에서 봅니다.
- `cited`의 제목은 검수자가 현재 문서와 인용 판을 열람할 수 있을 때 채웁니다. ACL에 막힌 B급은 `chunk_id`와 소관 부서만 값이 들어갑니다. ACL에 막힌 A급이 포함되거나 판·계보·활성 범위를 확인할 수 없으면 `doc_id`·`title`·`dept_owner`가 모두 `null`입니다. `chunk_id`는 원래의 문서 ID·판 번호·조각 번호를 포함합니다.
- 목록은 PG 의 `answer_feedback` 에 붙어 있는 분기 파티션의 신고를 모두 읽습니다. 분기 수를 코드에 적어 두지 않고 요청 때마다 실제 파티션을 봅니다. PG 에 둘 기간은 설정 `retention_policy.audit_db_keep_quarters`(기본 4분기, 감사 로그와 같은 값)이고, 지난 분기도 파티션을 떼어 내기 전까지는 보입니다. 맞는 분기 파티션이 없어 기본 파티션에 들어간 신고는 목록 · 상세 · 처리 · 내보내기 어디에도 나오지 않습니다. 시각은 KST로 반환합니다. 더 오래된 신고는 분기 이관 정책을 따릅니다(경계 계약 4.11).

## 4. 상세

```
GET /admin/v1/feedback/{feedback_id}
```

- 목록의 한 건에 `answer` · `can_finish` · `evidence` · `answer_trace_id` 와, 검수자의 표시 `evidence_label` · `useful_chunk_ids` · `labeled_by` · `labeled_at` · `candidates` 가 더해집니다. `can_finish` 가 `false` 면 볼 권한이 없어 답변이 가려진 신고이고, 이 사람은 끝낼 수 없습니다(5절). `answer_trace_id` 는 신고한 답변의 번호이고 이어지지 않은 신고는 `null` 입니다. `ADMIN` 은 이 번호로 감사 로그를 찾아(`api/audit_logs.md` 2절의 `trace_id`) 그 답변이 어느 문서를 근거로 했는지 봅니다. 응답 머리글 `Cache-Control: private, no-store`.
- 없는 신고 · PG 에 붙어 있는 분기(3절) 밖 · 부서 관리자의 소관 밖은 모두 같은 `404 NOT_FOUND` 입니다(있는지 알리지 않음). 같은 신고 번호가 두 분기에 있으면 최근 것 하나를 씁니다.
- `evidence` 는 인용 조각을 지금 검수자의 열람 조건으로 다시 불러온 것입니다(`architecture/feedback.md` §1). 볼 수 있는 조각은 `chunk_id` · `visible: true` · `doc_id` · `doc_version` · `is_current` · `section_path` · `text` 이고, 조각이 03시 정리로 지워졌으면 그 판 원문을 다시 쪼개 찾습니다. 정리할 때 보관한 조각과 같은 것이 확인될 때만 보이고(`chunk_archive_sha256`), 아니면 `section_path` · `text` 가 `null` 입니다(원문 보기와 같음, `api/documents_view.md`).

```json
"evidence": [
  {"chunk_id": "IT-FIN-008::v1.1::c004", "visible": true, "doc_id": "IT-FIN-008", "doc_version": "v1.1", "is_current": false, "section_path": "제2장 정산 > 제6조 (정산 기한)", "text": "외주 대금은 …"},
  {"chunk_id": "IT-HR-007::v1.0::c002", "visible": false, "dept_owner": "HR", "dept_name": "인사·노무"},
  {"chunk_id": "IT-LGL-003::v1.0::c001", "visible": false}
]
```

- **검수자의 표시**: 답변의 근거가 충분했는지(`evidence_label`)와 답이 있던 조각(`useful_chunk_ids`)입니다. 나중에 모델이 배우는 자료가 되고, 비워 두어도 검수는 끝납니다. `candidates` 는 그 답변이 찾은 조각 가운데 이 검수자가 볼 수 있는 것이고, 한 건은 `chunk_id` · `doc_id` · `title` · `section_path` 입니다. 빈 배열이 오는 때는 셋입니다: 답변과 이어지지 않은 신고(`answer_trace_id` 가 `null`), **답변의 계산 기록이 지워진 신고**(회사 설정 `answer_record.keep_days`, 기본 90일이 지남), 볼 수 있는 후보가 없는 검수자. 후보가 비면 조각을 고를 수 없습니다(조각 번호를 보내면 `422`). 그래서 근거의 표시는 기록이 지워지기 전에 합니다. 볼 수 없는 후보가 있다는 것은 알리지 않습니다. 본문은 원문 보기로 엽니다.
- `is_current` 는 그 판이 지금 현행인지입니다. 신고 뒤에 새 판이 게시됐으면 `false` 입니다.
- **번호가 빈 근거**: `cited` · `evidence` 에 넣지 않고, 있다는 것도 알리지 않습니다. 판을 알면(답변에 보였는데 신고에서 빠진 근거) 다른 인용과 똑같이 검수자의 권한으로 판정해 답변을 가릴지와 감사를 정합니다. 판을 모르면(못 읽는 번호를 적음 · 옮겨 온 데이터) 확인할 수 없는 인용으로 봅니다. 확인할 수 없거나 A · B급이면 Golden QA 후보로 표시하거나 내보낼 수 없고, C · D급이면 세지 않습니다. 기대 근거에는 넣지 않습니다.
- **볼 수 없는 근거**: 문서 제목과 조각 본문은 어느 쪽도 주지 않습니다. C급(회사가 문서 보기를 좁혔을 때)은 `chunk_id` · `visible: false` 만 줍니다.
  - **B급**: `chunk_id` · `visible: false` 에 소관 부서(`dept_owner` · `dept_name`)를 더합니다. 검수자가 어느 부서에 확인을 넘길지 알게 하려는 것입니다.
  - **A급**: `chunk_id` · `visible: false` 만 줍니다. 소관 부서도 주지 않습니다.
  - **머리말을 읽을 수 없는 판**(머리말이 없거나 읽을 수 없음, 허용 부서가 비었거나 목록이 아님)과 **계보를 확인할 수 없는 인용**(조각 번호 모양 · 판 불일치, 활성 팩 밖, 현행 · 판 상태 밖)도 A급과 같게 두 키만 줍니다. 앞의 것은 모든 문서를 보는 사람(전사 관리자, 모든 문서 보기와 A급 `all` 을 받은 역할)에게는 보입니다. 등급을 모르므로 Golden QA 후보로 표시하거나 내보낼 수는 없습니다.
  - 등급은 지금 문서 등급과 인용한 판의 머리말 등급을 둘 다 봅니다. 어느 한쪽이든 A 면 A급으로 다룹니다.
- **저장 답변 `answer`**: 못 보는 A급 · 못 보는 판(머리말을 읽을 수 없음) · 계보를 확인할 수 없는 인용이 하나라도 있으면 `null` 입니다(A급 근거가 있으면 답변을 가리고 확인할 수 없는 근거도 닫힌 쪽으로 처리). B급만 못 보는 경우는 답변을 보입니다. 회사가 `document_view_permissions.hide_answers_citing_levels`(`B` · `C`)로 가릴 등급을 더할 수 있고, 신고를 열 때의 값으로 봅니다. 급히 내렸거나 기간이 끝난 문서는 그 까닭만으로 가리지 않습니다. 볼 권한이 없을 때만 가립니다(A급은 늘, 나머지는 회사가 고른 등급). 외부 참고 사례는 사내 근거로 확인하지 않아 `visible: false` 이고, 답변을 가릴지는 같은 기준으로 볼 권한만 봅니다. 업무 팩을 바꾼 뒤에는 옛 팩 문서를 인용한 신고의 답변이 가려집니다.
- `comment` · `resolution_note` 는 검수 권한자에게 보입니다.
- **감사**: 글을 보여 준 판마다 `doc_view`(`via = feedback`, `feedback_id`, 그 판의 등급) 1행을 남깁니다. 상세를 열 때와 처리 응답 모두입니다. 글이 `null` 인 근거는 남기지 않습니다. 다만 A급이 근거인 답변을 보여 준 때는 그 근거의 글이 안 나갔어도 그 판마다 `doc_view` 1행을 남깁니다. 못 보는 문서마다 `acl_denied`(`via = feedback`) 1행을 응답 경로 밖에서 남깁니다(`architecture/audit.md` 2절). 사유는 지금 문서 등급과 인용 판 등급 중 A 가 있으면 `grade_a_denied`, 아니면 `dept_forbidden`, 머리말을 읽을 수 없으면 `header_unreadable`(`doc_version` 포함). 계보를 확인할 수 없는 인용은 남기지 않습니다(없는 ID · 옛 문서는 거짓 기록이 되므로). 한 문서에 인용이 여럿이면 그 문서의 첫 못 보는 인용 기준으로 1행.

## 5. 처리

```
PATCH /admin/v1/feedback/{feedback_id}
```

```json
{"review_status": "resolved", "resolution_note": "IT-FIN-008 v1.2 개정본 게시로 해결", "is_golden_candidate": true}
```

- 보낸 필드만 바꿉니다. 다섯 다 선택이고, 하나도 없으면 `422`. 모르는 필드도 `422`. `review_status` · `is_golden_candidate` 에 `null` 은 보내지 않은 것으로, `resolution_note` 에 `null` · 빈 글은 메모를 지우는 것으로 봅니다.
- 권한 · 없음 · 소관 밖은 4절과 같습니다. 신고 행을 잠근 뒤 판단합니다.
- **상태 전이**: `open` → `in_review` · `resolved` · `dismissed`, `in_review` → `resolved` · `dismissed`. 같은 값을 보내면 바뀌지 않고 `200`(좋아요 · 끝 상태에도).
  - `in_review` → `open`: `409 CONFLICT`(`error.detail.reason = FEEDBACK_TRANSITION_INVALID`)
  - 끝 상태(`resolved` · `dismissed`)에서 상태나 메모를 바꿈: `409 CONFLICT`(`FEEDBACK_CLOSED`)
  - 좋아요의 상태나 메모를 바꿈: `409 CONFLICT`(`LIKE_NOT_REVIEWABLE`)
  - **볼 권한이 없어 답변이 가려진 신고를 끝냄**: `409 CONFLICT`(`FEEDBACK_ANSWER_HIDDEN`). 검토 중으로 바꾸기와 메모는 됩니다. 누구도 확인할 수 없어서만 가려진 신고(지워진 문서 · 읽을 수 없는 머리말)는 끝낼 수 있습니다
- `resolved` · `dismissed` 로 바꾸면 `resolved_by` = 요청자, `resolved_at` = 지금입니다. `resolution_note` 는 1,000자까지(설정 `feedback_comment_max_chars`)이고, 개인정보는 2절의 `protect` 와 같은 두 단계를 **회사 설정과 상관없이 늘** 지납니다(막는 번호는 `400`, `error.field = "resolution_note"` · `error.issues`, 그 밖은 가리고 `warnings`).
- **Golden QA 후보 표시**(`is_golden_candidate`): `true` 면 `golden_candidate_at` = 지금, `false` 면 `NULL`, 다시 `true` 를 보내면 `golden_candidate_at` 은 그대로입니다. 좋아요도 표시할 수 있고, 처리 상태와 관계없이 바꿀 수 있습니다. 인용이 0건이거나 머리말을 읽을 수 없는 판 · 계보를 확인할 수 없는 인용이 있으면 `409 CONFLICT`(`GOLDEN_EVIDENCE_UNVERIFIED`, 근거 불명은 후보 채택 · 내보내기 보류). A · B급 근거가 있는 신고도 표시는 받고, 내보내기(6절)에서만 뺍니다.
- **근거의 표시**(`evidence_label` · `useful_chunk_ids`): 좋아요와 끝난 신고에도 받습니다. 표시한 사람과 때는 `labeled_by` · `labeled_at` 에 남고 감사는 없습니다.
  - `evidence_label`: `sufficient`(충분) · `insufficient`(부족) · `partial`(일부만) · `conflict`(서로 다름). `null` 은 표시를 모두 지웁니다.
  - `useful_chunk_ids`: `candidates` 에서 고른 조각. **`null` 은 "고르지 않음", `[]` 은 "보이는 것 가운데 맞는 것이 없음"** 입니다. 화면은 둘을 갈라 보냅니다. 고른 것은 맞는 예가 되고, 고르지 않은 것은 틀린 예가 아니라 판정하지 않은 것이 됩니다. `[]` 이고 후보가 모두 보였을 때만 모두 틀린 예가 됩니다.
  - 후보에 없는 조각과 볼 수 없는 조각은 같은 `422` 입니다. 조각만 보내면 이미 저장된 `evidence_label` 을 그대로 두고 조각만 바꿉니다. 저장된 표시가 없을 때 조각만 보내면 `422` 입니다. 조각만 고칠 때는 표시를 다시 보내지 않습니다. 다시 보내면 그사이 다른 검수자가 바꾼 표시를 덮습니다.
- **처리 상태 · 메모를 쓸 서버 DB 권한**: 서버 계정에 `review_status` · `resolved_by` · `resolved_at` · `resolution_note` 수정 권한이 들어가기 전에는(메인기획·DBA 도입 요청) 이 값을 바꾸는 요청이 `503 SERVICE_UNAVAILABLE`("신고 처리 수정 권한이 아직 서버 DB 에 없습니다")이고 아무것도 바뀌지 않습니다. 후보 표시만 바꾸는 요청 · 바뀌는 값이 없는 요청은 지금도 `200` 입니다.
- 처리 자체의 감사는 남기지 않습니다(신고 행에 남음). 응답은 상세(4절)와 같은 모양에 `warnings` 를 더한 것이고, 4절과 같은 열람 · 거부 감사를 커밋 뒤에 남깁니다(`503` · `409` 로 끝난 요청에는 남기지 않음).

## 6. Golden QA 후보 내보내기

```
GET /admin/v1/feedback/golden-candidates/export?format=json&from=2026-12-01&to=2026-12-31
```

| 쿼리 | 설명 |
|---|---|
| `format` | `json`(기본) · `csv` |
| `from` · `to` | 후보로 표시한 날짜(`golden_candidate_at`, 한국 날짜) 범위. 둘 다 선택이고 한쪽만 줄 수 있습니다. 없으면 모두. `from > to` 는 `422`(`error.field = to`), 날짜 꼴이 아니면 `422`. 달력의 두 끝 날짜 `0001-01-01` · `9999-12-31` 은 쓸 수 없어 `422`(`error.field` 는 그 날짜를 준 쪽) |

- 전사 관리자와 `ADMIN` 이 씁니다(1절). 활성 업무 팩을 확인하지 못하거나 서버 DB 가 아직 `golden_export` 감사를 받지 못하면(감사 가드 증분 `20261220_02` 전) `503` 이고 내보내지 않습니다. PG 에 붙어 있는 분기(3절)의 신고에서 후보로 표시한 것을 `golden_candidate_at` · `created_at` · `feedback_id` 순으로 냅니다. 빈 결과도 `200`.
- **대상**: 인용이 모두 등급을 아는 근거이고, 지금 문서 등급과 인용한 판의 머리말 등급이 **둘 다 C · D 급**인 신고만 냅니다. 인용이 0건이거나 머리말을 읽을 수 없는 판 · 계보를 확인할 수 없는 인용이 있으면 뺍니다. A · B급 근거가 있는 후보는 수동 평가셋으로 따로 다룹니다.
- 항목 키는 Golden QA v2(`golden_qa_v2.yaml`, `architecture/feedback.md` §3) 모양이고, 답변 · 코멘트 · 처리 메모는 넣지 않습니다.

```json
{
  "cases": [
    {
      "id": "GQA-FB-8d5a3582-4f16-4298-91f7-25b4e95123ba",
      "category": null,
      "mode": "qa",
      "actor_dept": "FIN",
      "pack": "it_service",
      "query": "외주 용역 대금은 언제까지 정산하나요?",
      "expected_doc_ids": ["IT-FIN-008"],
      "expected_behavior": null,
      "expected_answer_points": [],
      "source_feedback_id": "8d5a3582-4f16-4298-91f7-25b4e95123ba"
    }
  ],
  "trace_id": "adm-…"
}
```

| 키 | 채우는 값 |
|---|---|
| `id` | `GQA-FB-{feedback_id}`. 다시 표시하거나 다시 내보내도 같습니다 |
| `category` · `expected_behavior` | `null`. 좋아요면 `expected_behavior = "answer_with_citation"` |
| `mode` | `qa`(신고는 AI 답변에만 남음) |
| `actor_dept` · `pack` · `query` | 신고 때의 부서 · 팩 · 질문. **질문의 개인정보는 회사 설정과 상관없이 늘 가려서 냅니다**(글자마다 `●`, JSON · CSV 모두). 신고에 저장된 글은 그대로입니다 |
| `expected_doc_ids` | 인용한 문서 ID(중복 없음, 인용 순) |
| `expected_answer_points` | 빈 배열(처리 메모를 정답 포인트로 쓰지 않음) |
| `source_feedback_id` | 원래 신고 번호 |

- `csv` 는 같은 키를 열로 두고 배열은 `|` 로 잇습니다. `null` · 빈 배열은 빈 칸, `= + - @ 탭 CR` 로 시작하는 글 칸은 앞에 `'` 를 붙입니다. 파일 이름 `golden_candidates_<from>_<to>.csv`(비어 있는 날짜는 `all`), UTF-8(BOM 포함). JSON · CSV 모두 `Cache-Control: private, no-store`.
- 내보낼 때마다 결과를 돌려주기 전에 이벤트 로그(`auth_audit_log`)에 `golden_export` 한 줄을 같은 트랜잭션으로 남깁니다(경계 계약 1.3, `architecture/audit.md` §2). 내보내기 조건(`from` · `to` · `format` · 내보낸 등급 `levels` · `trace_id`)만 넣고 결과 행 · 질문 · 답변 · 건수는 넣지 않습니다. 0건도 한 줄입니다. `422` · `403` 으로 끝난 요청은 남기지 않습니다. 후보 표시(5절)와 신고 처리(4절)는 지금처럼 신고 행에만 남깁니다.

## 7. 호출 한도 적용 범위

호출 한도(D1)는 신고 접수에 적용합니다. 관리자 검수 목록 · 상세 · 처리 · 내보내기는 제외합니다.

## 8. 바뀐 곳

- v1.9(2026-12-30). 접수(2절): 답변과 잇는 일은 신고를 넣는 것과 한 번에, 잇지 못하면 신고를 남기지 않고 `503`(다시 보내면 이어짐). 번호가 빈 근거(4절)에서 "답변을 잇다 실패"를 뺌.
- v1.8(2026-12-29). 신고 글의 개인정보는 기본으로 보지 않고 쓰인 그대로 저장, `400` 과 가림은 회사가 `input_pii_policy.feedback` 을 `protect` 로 둘 때만(2절). 처리 메모는 늘 봄(5절). Golden QA 로 내보내는 질문은 늘 가림(6절, 증분 `20261231_12`, `dev` 병합 완료).
- v1.7(2026-12-28). 급히 내렸거나 기간이 끝난 문서는 볼 권한이 없을 때만 답변을 가림. A급이 근거인 답변을 보여 준 일도 `doc_view` 로 남김(`dev` 병합 완료).
- v1.6(2026-12-28). 지금 코드와 맞춤: 4 ~ 6절은 `dev` 에 병합됨, 신고 기능이 남기는 감사 셋(1절), 접수 응답의 `trace_id` 는 `req-`(2절), 후보가 비는 때(4절), 조각만 보낼 때(5절).
- v1.5(2026-12-27). 검수자의 표시(4 · 5절): `evidence_label` · `useful_chunk_ids` · `candidates`.
- v1.4(2026-12-26). 접수의 `answer_trace_id`(신고한 답변의 번호, 선택), 상세 · 처리 응답의 `answer_trace_id`, 응답 예의 `trace_id` 를 실제 모양으로.
- v1.3(2026-12-23). 구현에 맞춤: 볼 수 있는 기간을 "최근 4분기"에서 붙어 있는 분기 파티션 전체로(3 · 4 · 6절), 내보내기에 쓸 수 없는 두 끝 날짜의 `422`, `cursor` 의 시각을 한국 시각으로, 기본 파티션의 신고는 보이지 않음, 인용 목록의 빈 값은 확인할 수 없는 인용으로 판정.
- v1.2(2026-12-21). 6절 내보내기가 결과 전에 이벤트 로그 `golden_export` 한 줄(경계 계약 1.3 31종), 감사 가드 증분 전 `503`.
- v1.1(2026-12-20). 4 ~ 6절 3경로 구현에 맞춤: 상세의 404 범위 · 근거 표시 · `answer` 가림 · 감사 사유, 처리의 전이 · 409 사유 4개 · `warnings` · 처리 열 권한 전 `503`, 내보내기 대상(C · D 만) · 키 고정(`GQA-FB-` · `source_feedback_id`, `source` 삭제) · 정렬 · 파일 이름 · 캐시 머리글.
- v1.0(2026-12-10). 2절 접수 · 3절 검수 목록 2경로의 `#127` 구현 · `OpenAPI_APP.json` Swagger 검증 완료 기준으로 v1.0 승격하고, 4~6절 3경로는 v1.x 후속 초안 범위를 명시했습니다.
- v0.6(2026-12-05). 신고 접수·검수 목록의 전달판 계약과 구현 예정 범위를 표시했습니다.

- v0.5(2026-12-04). 검수 목록의 소관 판정, 인용 공개 범위와 UTC 최근 4분기 조회를 구현·독립 검토 결과에 맞췄습니다.
- v0.4(2026-12-03). 신고 접수의 호출 한도와 관리자 조회 제외 정책을 반영했습니다.
- v0.3(2026-12-03): 개인정보 `400` 본문을 `error.issues` 목록으로(공통 규칙 v0.9 4.2).
- v0.2(2026-12-02): Golden QA 후보 표시(5절 `is_golden_candidate`)와 내보내기(6절), 볼 수 없는 근거의 등급별 표시(B급은 소관 부서, A급은 없음), 질문 · 신고 내용 · 처리 메모의 개인정보 두 단계 반영.
- v0.1(2026-12-02): 처음 씀. `architecture/feedback.md` v0.6 과 v2.2 DDL `answer_feedback` 을 API 로 옮김.
