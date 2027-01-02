# API 명세 — 문서 관리 (검수 승인 · 반려, 내리기, 연장 · 종료, 되돌리기 · 되살리기, 열람 값)

- **판** v1.14 · 2026-12-31(`dev` `1efc7e0d8` 반영 완료)
- **적용 범위** 16개 경로 + 바뀐 글 받기(3.4) 구현 · 검토 · Swagger 검증 완료([APP OpenAPI](schemas/OpenAPI_APP.json)). 원본 형식 · 변환 경고, 회사 설정 기반 권한과 `allowed_actions`, 검수 권한 및 변경점 열람 기록, 되돌리기 · 되살리기 시 열람 값 좁히기와 `access_change`, `RESTORE_ACL_CONFLICT` · `RESTORE_ACL_UNREADABLE`, 점검 주기 설정, 전사 관리자, 이용 종료일 차단, 변경점의 `conflicts` · `is_coarse` · `findings`, 급여 경고 · 승인 사유, 반려 판의 `●` 마스킹까지 모두 `dev` (`1efc7e0d8`)에 반영돼 있습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 서버 설계 `architecture/documents.md` v0.8 §1 검수 대기 · §3 승인 때 확인 · §4 급히 내리기 · 되돌리기 · 되살리기
  - 경계 계약(문서 열 소유권 · 잠금 · `rag_app` 권한 · 버전 상태 · 공유 함수 · 시행일 · 승인 경합 · 청크 보관 · 낡은 문서 관리 · 검토 표시)
  - 관리 권한 `architecture/auth.md` 5절, 감사 `architecture/audit.md` 2절(`doc_*` 액션의 `detail_json`)
  - 기획·설계 합의(청크 복원 작업 · 결과 표, 관리자의 소속 밖 A급, 반려된 새 문서 버림, 열람 값 DB 기준, 소관 부서 변경 `doc_acl_update`, 관리자 사유의 개인정보, 감사 실패 처리, `acl_denied` 사유, 반려 이력 · 이전 열람 값 공개 범위, 3년 치 재처리)
  - 04 설계서 v2.2(2026-12-02) 4.2절 1 · 4번
  - `init_v2.2.sql`: `document.is_abandoned` · `abandoned_at`, `pipeline_job`(`job_type = 'restore'`, `restore_payload`, 유일 색인 `uq_pipeline_job_active_restore`), `pipeline_job_result`, 가드 트리거 `fn_guard_pipeline_job_insert`
- **검토**: 서브기획(화면 4 관리자 콘솔의 검수 · 문서 관리 화면)

## 1. 개요

- **화면**: 화면 4(관리자 콘솔)의 검수 화면(서브기획 U1)과 문서 관리
- **하는 일**: 파이프라인이 넣은 문서의 상태를 관리자가 바꿉니다. 검수 대기 판의 승인 · 반려, 반려된 새 문서 버림, 급히 내리기, 연장 · 종료, 담당자 확인, 되돌리기 · 되살리기, 열람 값 · 소관 부서 변경과 되돌리기, 존재 공개 표시입니다.
- **받는 앱**: 서버(`rag_api`). 서버 계정 `rag_app` 이 문서 · 판의 상태 · 포인터 · 열람 값만 바꿉니다. 판과 청크는 만들지 않습니다(경계 계약 1.6, 파이프라인 전담).
- **바꾸는 방식**(경계 계약 1.4 · 4.2)
  - 모든 변경은 문서 행을 먼저 잠그고, 잠근 뒤 다시 읽은 상태로 판단합니다. 화면이 본 상태를 그대로 믿지 않습니다.
  - 같은 트랜잭션에서 감사 로그를 한 건 남깁니다. 감사를 못 쓰면 바꾸지 않고 함께 되돌립니다. 응답은 9절대로 SQL 오류면 `500`, DB 연결 장애면 `503` 입니다. 선감사 실패 `503` 차단은 감사 조회 · CSV 에만 씁니다.
  - 변경점(3.3)의 `doc_view` 는 열람 기록이라 응답 밖에서 씁니다. 못 쓰면 운영 로그에 `trace_id` 로 남기고 `200` 입니다(원문 보기와 같음).
  - 바뀐 값이 없으면 `200` 이고 감사를 남기지 않습니다.
- **반영 시점**: 현행 판(포인터)이 바뀌면 다음 요청부터 검색 · 답변에 반영됩니다. 현행 판 · 열람 값이 바뀌면 OJT 답변 캐시를 비웁니다(`architecture/qa.md` §5). 그 캐시는 아직 없어, 캐시를 만들 때 함께 넣습니다.
- **누가 쓰나**(`architecture/auth.md` 5절): 아래 표는 **기본값**입니다. 전사 관리자(`COMPANY_ADMIN`)는 표와 상관없이 모두 됩니다. "소관 문서"는 소관이면서 **볼 수 있는** 문서입니다. 회사가 `document_permissions`([정책 설정](policy_settings.md) 3.14)로 바꿉니다. 검수는 `upload_review_permissions`(3.1)에서 `approve` · `reject` 가 든 규칙을 따릅니다.

| 기능 | `ADMIN` | `DEPT_MANAGER` | 감사 |
|---|---|---|---|
| 목록 · 상세(3.1 · 3.2) | 전체. 볼 수 없는 문서는 `doc_id` · 상태 · 소관 · 판 · 처리 결과만(`title` 은 `null`, 제목 `q` 검색 제외, 반려 사유는 볼 수 있는 판만, 12-31 사용자) | 소관 문서 | — |
| 변경점(3.3) | 볼 수 있는 문서(12-31 사용자. `review_a` 를 받으면 전체) | 소관 문서 | `doc_view` |
| 바뀐 글 받기(3.4) | 볼 수 있는 문서(12-31 사용자) | 소관 문서 | `doc_view` |
| 승인 · 반려(4.1 · 4.2) | 볼 수 있는 문서(12-31 사용자. `review_a` 를 받으면 전체) | 소관 문서 | `doc_approve` · `doc_reject` |
| 반려된 새 문서 버림(4.3) | 전체 | 소관 문서 | `doc_abandon` |
| 급히 내리기(5.1) | 전체 | 소관 문서 | `doc_unpublish` |
| 연장 · 종료(5.2 · 5.3) | 전체 | 소관 문서 | `doc_extend` · `doc_expire` |
| 담당자 확인(5.4) | 전체 | 소관 문서 | `doc_verify` |
| 되돌리기 · 되살리기(6.1 · 6.2) | 볼 수 있는 문서(12-31 사용자) | 없음 | `doc_rollback` · `doc_reactivate` |
| 복원 결과(6.3) | 전체 | 소관 문서 | — |
| 열람 값 · 소관 부서 변경, 되돌리기(7.1 · 7.2) | 전체 | 없음 | `doc_acl_update` · `doc_acl_rollback` |
| 존재 공개 표시(7.3) | 전체 | 없음 | `doc_acl_update` |

- **바뀐 글 받기**는 그 판을 올린 사람도 역할과 관계없이 씁니다(3.4).
- **소관 문서**: `document.dept_owner` 가 요청자의 `dept_code` 인 문서입니다. 겸직 부서는 보지 않습니다.
- 이 일을 어느 문서에도 할 수 없는 사람은 `403 ROLE_REQUIRED` 입니다. 보이는 문서인데 그 일만 할 수 없어도 `403 ROLE_REQUIRED`, 보이지 않는 문서면 `404 NOT_FOUND` 입니다. 권한이 없다는 것만으로는 감사를 남기지 않습니다. **볼 수 없는 문서**를 번호로 열려 한 것은 소관 밖이어도, 역할이 무엇이어도 `acl_denied` 를 남깁니다.
- **검수 규칙**(회사 설정 `upload_review_permissions`, [정책 설정](policy_settings.md) 3.1): 승인 · 반려는 누가 · 어느 소관 부서까지 · 어떤 종류와 등급의 문서에 할 수 있는지를 규칙이 정합니다. 문서의 지금 값과 대기 판의 값을 둘 다 봅니다. 규칙이 없으면 `403 ROLE_REQUIRED`(감사 없음)이고, 본인이 올린 판은 금지(`deny`)에 든 사람(기본은 전사 관리자를 뺀 모두)이면 직접 승인할 수 없습니다(`"본인이 올린 문서는 직접 승인할 수 없습니다."`, 반려도 금지에 넣으면 같은 꼴). 예전 공유 폴더에서 한꺼번에 옮긴 판(`rag_pipeline.batch_import`)은 명령을 돌린 사람의 것으로 보지 않아, 그 사람도 승인할 수 있습니다. 화면은 `pending.can_approve` · `can_reject`(2절)로 버튼을 정합니다. 판정 순서는 검수 권한(`404`) → 판 상태(`409 REVIEW_VERSION_CHANGED`) → 검수 규칙(`403`) → 열람 범위(`409 APPROVAL_ACL_CONFLICT`, 승인만)입니다. 부서 관리자가 소관이 아닌 문서를 부르면 `404 NOT_FOUND` 입니다(다른 부서 문서가 있는지 알리지 않음).
- 로그인 · 계정 상태는 공통 규칙대로입니다. 로그인하지 않았으면 `401 UNAUTHENTICATED`, 승인 전 · 거절 · 막힌 계정과 이용 종료일이 지난 계정은 `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED`(`api/common.md` 2절).
- **볼 수 없는 문서**: 규칙이 닿아도 관리할 수 없습니다. A급만이 아니라 열람 부서 밖의 B급도 같습니다(`architecture/auth.md` 5절). 시스템 관리자도 본문 · 제목은 같습니다: 관리 목록 · 상세에서 `doc_id` · 상태 · 소관 · 판 · 처리 결과를 보고(처리 확인, `title` 은 `null`, 제목 `q` 검색에서도 제외) 이 목록 마지막 줄의 관리 일은 하지만, 본문과 원제목은 사원과 같은 기본 열람 범위(전 직원 문서와 자기 부서 B · C · D급, A급 불가)만 봅니다(12-31 사용자, #237 검토).
  - **검수 화면(변경점 · 승인 · 반려)**: 볼 수 없는 문서는 검수하지 못합니다. 회사가 역할 설정에서 `review_a` 를 준 역할만 예외입니다(기본은 아무 역할에도 없음). 초기 기획안에서는 시스템 관리자가 소속과 관계없이 A급까지 검수하게 했지만, 검수는 본문을 읽는 일이라 12-31 사용자 결정으로 뺐습니다.
  - 그 밖의 검수자는 검수 규칙이 닿는 문서이면서 자기가 볼 수 있는 문서일 때만 변경점을 보고 승인 · 반려합니다. 아니면 `404` 이고 `acl_denied`(`via = review`)를 남깁니다.
  - 검수 화면은 **문서의 지금 열람 값**과 **검수 대기 판 머리말의 열람 값**을 둘 다 봅니다. 어느 한쪽이든 소속 밖 A급이면 위 규칙대로입니다. 대기 판의 등급은 머리말 값이고, 없거나 A~D 밖이면 문서의 지금 등급입니다.
  - 머리말을 읽을 수 없는 대기 판(없음 · 4,096자에서 잘림 · YAML 오류 · 맵이 아님 · 빈 머리말, 등급과 관계없이 `allowed_depts` 가 문자열 목록이 아님)은 소속 밖 A급과 같게 닫힘 쪽으로 다룹니다. 역할 설정에 `review_a` 가 있는 역할(기본은 없음)만 계속 검수할 수 있습니다. 그 밖의 검수자는 `404` 이고 `acl_denied`(`reason = header_unreadable`)를 남깁니다.
  - **되돌리기 · 되살리기**: 볼 수 없는 문서나 되돌릴 판(마지막으로 게시돼 있던 판은 문서의 지금 값으로 봄)은 `ADMIN` 도 `404` 이고(기본값에서 시스템 관리자에게는 다른 부서의 B급 · A급) `acl_denied`(`via = rollback` · `reactivate`)를 남깁니다.
  - 급히 내리기 · 연장 · 종료 · 담당자 확인 · 버림 · 존재 공개 · 열람 값 · 소관 부서 변경은 권한 표대로 합니다. 시스템 관리자는 볼 수 없는 문서에도 이 일을 합니다(처리 확인과 메타 관리, 다만 아래 "못 보던 문서를 자기에게 열기"는 막힘). 그 밖의 사람에게 볼 수 없는 문서는 `404` 이고 `acl_denied`(`via = manage`, 열람 값 · 소관 부서는 `acl`)를 남깁니다.
  - **A급의 열람 값 · 소관 부서**: 앞이나 뒤가 A급이면 전사 관리자와, 역할 설정에 `change_a_access` 가 있는 사람(기본은 시스템 관리자)만 바꿉니다. 시스템 관리자가 아니면 바꾸기 전과 뒤를 모두 볼 수 있어야 합니다. A급이 아닌 문서가 A급이 되는 되돌리기 · 되살리기도 같습니다. 문서가 보이는 사람이 막히면 `403` 이고 `acl_denied`(`reason = grade_a_denied`, `via = acl` · `rollback` · `reactivate`)를 남깁니다.
  - **못 보던 문서를 자기에게 열기**: 지금 볼 수 없는 문서가 바꾼 뒤 자기에게 보이게 되는 바꾸기(열람 부서에 자기 부서를 넣기, 등급을 내려 자기에게 열기 등)는 누구든 막힙니다. 전사 관리자만 예외입니다(12-31 사용자). 자기에게 열리지 않는 열람 값 바꾸기는 지금처럼 됩니다.

## 2. 문서 모양

목록 · 상세 · 상태를 바꾼 응답에 같은 모양이 옵니다.

```json
{
  "doc_id": "IT-FIN-008",
  "title": "지출결의서 작성 및 대금 정산 매뉴얼",
  "doc_type": "official_policy",
  "dept_owner": "FIN",
  "security_level": "C",
  "allowed_depts": ["ALL_EMP"],
  "is_discoverable": false,
  "state": "published",
  "current": {"version_id": "…", "doc_version": "v1.1", "effective_from": "2026-12-01", "effective_to": null},
  "pending": {"version_id": "…", "doc_version": "v1.2", "review_reason": "low_confidence", "recommended_dept_owner": "FIN", "effective_from": "2027-01-01", "uploaded_at": "2026-12-02T15:21:39+09:00", "source_format": "pdf", "warnings": ["WARN:CONVERT_MARGIN_LINE:7"], "can_approve": true, "can_reject": true},
  "review_reason": "low_confidence",
  "last_verified_at": "2026-09-01T10:00:00+09:00",
  "verify_due_on": "2027-03-01",
  "flags": {"expiring": false, "unverified": false},
  "allowed_actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify"],
  "abandoned_at": null,
  "updated_at": "2026-12-02T15:21:40+09:00"
}
```

| 필드 | 타입 | 설명 |
|---|---|---|
| `state` | string | 아래 표 |
| `current` | object \| null | 현행 판. 현행 판 조건(경계 계약 4.1)을 통과한 판만. 종료일이 지나 매일 종료 처리를 기다리는 판도 `null` 입니다 |
| `pending` | object \| null | 검수 대기 판. 문서마다 많아야 하나입니다 |
| `pending.review_reason` | string | `low_confidence`(옮겨 온 문서의 부서를 확신하지 못함) · `sensitive_dept`(옮겨 온 문서가 인사 · 재무처럼 늘 보류할 부서의 것으로 보임). 이 둘은 예전 공유 폴더에서 옮긴 문서에만 나옵니다(`architecture/pipeline.md` §3.5) · `manual_review`(회사 규칙이 이 업로드에 검수를 요구함, `#161`. 번호나 급여가 걸린 판, 그림에서 읽은 글자가 든 판도 이 값이고 `pending.warnings` 로 압니다. 회사가 `document_conflicts.on_upload` 를 `hold` 로 두어, 현행 사규와 숫자가 다른 조항 때문에 검수로 돌린 것도 이 값) |
| `pending.can_approve` · `pending.can_reject` | bool | 요청자가 지금 이 판을 승인 · 반려할 수 있는지(`#161`). 검수 화면 권한(1절 A급 규칙)과 검수 규칙(문서와 대기 판의 종류 · 등급, 본인이 올린 판)을 보고, 승인은 열람 범위(4.1 `APPROVAL_ACL_CONFLICT`)까지 봅니다. 화면 버튼용이고, 접수 때 같은 판정을 다시 합니다 |
| `pending.source_format` | string | 올린 파일의 형식(`md` · `docx` · `hwpx` · `pdf`) |
| `pending.warnings` | string[] | Word · 한글 · PDF 를 글로 바꾸며 달라지거나 빠진 것([문서 올리기](ingestion_uploads.md) 4.3)과 급여의 두 경고 `WARN:SALARY_HIDDEN:{개수}` · `WARN:SALARY_LEFT:{개수}`(같은 명세 4.4). 급여의 것은 `md` 에도 나옵니다. 이관한 문서의 새 판이면 검수로 온 까닭도 나옵니다: `WARN:DEPT_OWNER_DIFF` 는 다시 분류한 부서가 문서의 부서와 다름, `WARN:CHANGED_SINCE_IMPORT` 는 이관한 뒤 사람이 부서 · 등급을 바꿨거나 판을 되돌림. **`SALARY_LEFT` 가 있으면 승인하기 전에 남은 금액이 특정 사람의 급여가 아닌지 봅니다** |
| `pending.recommended_dept_owner` | string | 그 판 버전 머리말의 소관 부서(추천 주관부서, `architecture/documents.md` §1). 옮겨 오며 보류한 문서는 문서의 `dept_owner` 가 보류 부서이고, 짐작한 부서가 여기에 나옵니다(4.1 "옮겨 와 보류한 문서") |
| `review_reason` | string \| null | 문서의 검수 표시 사유(`document.review_reason`). 분기 점검이면 `quarterly_overdue`, 정책 검수면 `manual_review`(`#161`) |
| `verify_due_on` | string \| null | 다음 담당자 확인 기한(한국 날짜). 기준 시각(`last_verified_at` 과 현행 판이 만들어진 시각 `document_version.created_at` 가운데 늦은 쪽의 한국 날짜, 경계 계약 4.11) + 점검 주기(회사 설정 `document_review_cycle`, [정책 설정](policy_settings.md) 3.9). 검수를 오래 기다린 판은 승인한 날이 아니라 올려서 판이 만들어진 날부터 셉니다. 현행이 없으면 `null` |
| `flags.expiring` | bool | 현행 판의 종료일이 오늘부터 회사 설정 `document_review_cycle.expiry_notice_days`(기본 30일) 안 |
| `flags.unverified` | bool | `verify_due_on` 이 오늘보다 앞. 점검하지 않는 문서([정책 설정](policy_settings.md) `document_review_cycle` 의 `doc_types` 밖의 종류, 회사가 올리지 않은 팩 문서)는 `verify_due_on` 이 `null` 이고 늘 `false`. 원문 보기의 `version_badge = "unverified"` 와 같은 판정입니다 |
| `allowed_actions` | string[] | 요청자가 이 문서에 할 수 있는 관리 행위([정책 설정](policy_settings.md) 3.14 의 이름). 화면 버튼용입니다. 위의 예는 부서 관리자가 기본값에서 받는 일곱이고, 시스템 관리자와 전사 관리자는 열둘을 모두 받습니다(시스템 관리자가 볼 수 없는 문서는 처리 확인과 메타 관리의 행위만). 승인 · 반려는 `pending` 의 두 칸이 말합니다. 권한만 말하므로 문서의 상태(내릴 현행 판이 있는지, B급인지)는 `state` · `security_level` 로 봅니다. 되돌릴 판이나 바꿀 값 때문에 막히는 것은 눌러야 압니다. 검수하느라 보이는 문서는 `["browse"]`, 이 요청으로 자기 권한 밖이 된 문서는 `[]` 입니다 |

| `state` | 뜻 | 판정 |
|---|---|---|
| `published` | 게시됨 | 현행 판이 있음 |
| `review_new` | 새 문서가 검수 대기 | 현행 · `archived` 판이 없고 검수 대기 판이 있음 |
| `draft` | 반려된 새 문서, 소관 부서가 다듬는 중 | 판이 모두 `rejected` 이고 버리지 않음(경계 계약 4.5) |
| `abandoned` | 소관 부서가 버림 | `is_abandoned = true` |
| `unpublished` | 현행 없음(급히 내림 · 종료 · 저장소에서 원본이 지워짐) | 현행이 없고 `archived` 판이나 종료일이 지난 `active` 판이 있음(종료일이 지나고 00:05 종료 처리 전인 판) |

- 현행이 없는 문서에도 검수 대기 판이 있을 수 있습니다(`unpublished` + `pending`).
- 시각은 한국 시간(`+09:00`), 날짜는 한국 날짜입니다(`api/common.md` 5절).

## 3. 목록 · 상세 · 변경점

### 3.1 목록

```
GET /admin/v1/documents?view=review&dept_owner=FIN&q=정산
```

| 쿼리 | 설명 |
|---|---|
| `view` | 아래 표 중 하나. 기본 `all` |
| `dept_owner` | 소관 부서 하나. 자기 부서 밖의 문서를 관리하는 사람만 씁니다. 그 밖의 사람이 보내면 무시합니다. 검수만 하는 사람의 검수 대기 목록에는 검수 규칙이 닿는 부서의 문서가 모두 나옵니다 |
| `q` | 문서 ID 에 이 글자가 들었거나, 요청자가 **볼 수 있는 문서**의 제목에 이 글자가 든 문서(대소문자 무시). 열람권 없는 문서의 제목은 대조하지 않습니다. 기본 100자 이하(회사 설정 `document_query_max_chars`). `%` · `_` · `\` 도 글자 그대로 찾습니다 |

| `view` | 무엇 | 순서 |
|---|---|---|
| `review` | 검수 대기 판이 있는 문서(검수 화면 목록) | 올린 시각이 이른 순 |
| `draft` | 다듬는 중(`state = draft`). 마지막 반려 사유와 시각을 함께 줍니다 | 반려 시각이 늦은 순 |
| `expiring` | 종료 예정(`flags.expiring`). 소관 부서 담당자의 확인 목록(경계 계약 4.11) | 종료일이 이른 순 |
| `unverified` | 담당자 확인 기한이 지남(`flags.unverified`, 분기 점검) | 기한이 이른 순 |
| `all` | 모두(버린 문서 포함) | 문서 ID 순 |

- 업무 팩으로 거르지 않습니다(모든 팩의 문서).
- `view=review` 는 요청자가 승인이나 반려를 할 수 있는 문서만 줍니다. 문서의 지금 종류 · 등급과 대기 판의 종류 · 등급을 둘 다 봅니다. 예: 검수 종류를 OJT 로 좁힌 부서 관리자에게는 사규도, 사규로 바꾸려는 OJT 문서도 나오지 않습니다.
- 응답 `200`: `{"documents": [문서, …], "trace_id": "…"}`. `view=draft` 면 문서마다 `last_rejection: {"reason": "…", "rejected_at": "…"}` 이 더해집니다(감사 `doc_reject` 의 사유. 반려 기록이 장기 보관으로 옮겨졌으면 `null`).
- **반려 이력 공개 범위**: `view_rejections` 권한이 있어야 합니다. 전사 관리자는 모든 문서의 반려 이력을 받습니다. 시스템 관리자는 볼 수 있는 문서만 받습니다(역할 설정에서 `review_a` 를 준 역할은 모든 문서, 기본은 없음. 12-31 사용자). 부서 관리자를 비롯한 다른 사람은 그 문서를 볼 수 있을 때만 받고, 아니면 `last_rejection` · `rejection` 이 `null` 입니다. "볼 수 있음"은 검색 · 원문 보기의 열람 판정과 같습니다. 문서 `allowed_depts` 에 자기 부서 · 겸직 부서 · `ALL_EMP` · `PUBLIC` 가운데 하나가 있으면 봅니다(C · D급은 늘 봄). A급은 여기에 더해 그 사람의 역할에 A급이 열려 있어야 합니다(회사 설정 `roles` 의 `grade_a`). 기본값에서 사원과 신입은 자기 부서의 A급도 못 봅니다(서비스 기획서 v2.0 46줄). `ADMIN` 도 기본값에서 사원과 같습니다(12-31 사용자).
- 쪽 나누기는 두지 않습니다. 지금 문서는 375건입니다. 걸리는 시간이 문서 수에 비례하므로(로컬에서 375건에 0.13초, 1,500건에 0.5초쯤), 1,000건에 가까워지면 `cursor` 를 더합니다.

### 3.2 상세

```
GET /admin/v1/documents/{doc_id}
```

- 응답 `200`: 문서 모양에 `versions` · `restore_job` · `replaced_by_doc_id` 가 더해집니다.

```json
{
  "doc_id": "IT-FIN-008",
  "…": "…(2절 문서 모양)",
  "versions": [
    {"version_id": "…", "doc_version": "v1.2", "version_status": "pending_review", "source_format": "pdf", "effective_from": "2027-01-01", "effective_to": null, "created_at": "2026-12-02T15:21:40+09:00", "has_chunks": true, "pii_purged": false, "rejection": null},
    {"version_id": "…", "doc_version": "v1.1", "version_status": "active", "source_format": "md", "effective_from": "2026-12-01", "effective_to": null, "created_at": "…", "has_chunks": true, "pii_purged": false, "rejection": null},
    {"version_id": "…", "doc_version": "v1.0", "version_status": "archived", "source_format": "md", "effective_from": "2026-01-01", "effective_to": "2026-11-30", "created_at": "…", "has_chunks": false, "pii_purged": false, "rejection": null}
  ],
  "restore_job": null,
  "replaced_by_doc_id": null,
  "trace_id": "adm-…"
}
```

| 필드 | 설명 |
|---|---|
| `versions` | 모든 판(반려 판 포함), 번호가 큰 순 |
| `source_format` | 그 판을 올린 파일의 형식. `md` 가 아니고 검수 대기이거나 반려된 판이면 바뀐 글을 받을 수 있습니다(3.4) |
| `has_chunks` | 그 판의 청크가 PG(`chunk` 또는 `chunk_history`)에 있는지. 없으면(보존 범위 밖으로 정리됨) 되돌리기 · 되살리기 때 파이프라인이 보관본에서 되살리므로 조금 더 걸립니다. 응답은 어느 쪽이든 `202`(6절) |
| `pii_purged` | 퇴사자 폐기로 본문이 치환된 판(`pii_purged_at`). 되돌리기 · 되살리기 대상이 아닙니다. 검수 대기 판이면 퇴사자의 개인정보를 지운 글로 승인할 수 있습니다 |
| `rejection` | 검수에서 반려된 판이면 `{"reason": "…", "rejected_by": "…", "rejected_at": "…"}`. `rejected_by` 는 반려한 사람 이름(`user_account.name`). 더 새 판이 게시되어 반려된 판은 `{"reason": null, "superseded": true}`. 오래되어 반려 기록이 장기 보관으로 옮겨진 판은 `{"reason": null, "archived": true}` 이고, 사람이 반려했는지 새 판에 밀렸는지 여기서는 알 수 없습니다(분기 이관). 부서 관리자는 3.1 의 공개 범위대로 |
| `restore_job` | 이 문서의 끝나지 않은 청크 복원 작업 `{"job_id": "…", "state": "queued"}`. 여럿이면 가장 최근 것. 없으면 `null`. 검수 규칙만 받은 사람에게는 승인 작업일 때만 값이 옵니다 |
| `replaced_by_doc_id` | 이 표준 양식을 대신한 자사 사규의 문서 ID(04 ERD v2.5 89줄). 사규 빌더로 발행할 때 정합니다([문서 올리기](ingestion_uploads.md) 2절). 그 사규가 게시돼 있고 요청자가 볼 수 있을 때만 값이 있고, 아니면 `null` 입니다. 사규를 내리면 `null` 이 되고 다시 게시하면 도로 나옵니다 |

### 3.3 검수 변경점

```
GET /admin/v1/documents/{doc_id}/versions/{version_id}/diff
```

- 검수 대기 판만 봅니다. 그 밖의 판이면 `409 REVIEW_VERSION_CHANGED` 입니다.
- 서버가 현행 판과 검수 대기 판의 `raw_markdown`(쓰인 그대로의 본문. 개인정보를 가리지 않음)을 줄 단위로 견줍니다(`architecture/documents.md` §1). 비교할 현행이 없으면 새 문서입니다.

```json
{
  "doc_id": "IT-FIN-008",
  "base": {"version_id": "…", "doc_version": "v1.1"},
  "target": {"version_id": "…", "doc_version": "v1.2"},
  "frontmatter": {"dept_owner": "FIN", "allowed_depts": ["ALL_EMP"], "security_level": "C", "effective_from": "2027-01-01", "review_reason": "low_confidence"},
  "hunks": [
    {"op": "equal", "text": "# 지출결의서 작성 및 대금 정산 매뉴얼\n…"},
    {"op": "delete", "text": "정산은 검수 완료일로부터 30일 이내에 합니다.\n"},
    {"op": "insert", "text": "정산은 검수 완료일로부터 20일 이내에 합니다.\n"}
  ],
  "is_coarse": false,
  "findings": [
    {"kind": "phone_number", "line": 3, "text": "담당자의 연락처는 010-2345-6789 이다.", "start": 10, "end": 23, "score": 0.4}
  ],
  "conflicts": [
    {
      "task_id": "…",
      "documents": [
        {"doc_id": "IT-FIN-008", "title": "지출결의서 작성 및 대금 정산 매뉴얼", "dept_owner": "FIN", "dept_name": "재무회계"},
        {"doc_id": "IT-PUR-003", "title": "외주 대금 지급 규정", "dept_owner": "PUR", "dept_name": "구매"}
      ],
      "kinds": ["기한"],
      "created_at": "2026-12-28T14:05:11.123456+09:00",
      "matches": [
        {"kinds": ["기한"], "lines": [
          {"doc_id": "IT-FIN-008", "section_path": "제2장 정산 > 제6조 (정산 기한)", "text": "정산은 검수 완료일로부터 20일 이내에 합니다.", "table_header": null},
          {"doc_id": "IT-PUR-003", "section_path": "제4조 (대금 정산)", "text": "대금 정산은 검수 완료일로부터 30일 이내에 합니다.", "table_header": null}
        ]}
      ]
    }
  ],
  "conflicts_note": "숫자가 다른 조항만 자동으로 찾습니다. 찾은 것이 없어도 충돌이 없다는 뜻은 아닙니다.",
  "trace_id": "adm-…"
}
```

- `base` 가 `null` 이면 새 문서이고, `hunks` 는 `insert` 하나입니다.
- `is_coarse` 가 `true` 면 줄 단위로 견주지 못한 것입니다. 같은 줄이 많이 되풀이되는 긴 글은 앞뒤로 같은 줄만 덜어 내고 가운데를 지움 · 더함 한 덩어리씩으로 냅니다. 글은 빠지지 않습니다. 화면은 줄마다 가리지 못했다고 알립니다. 새 문서면 늘 `false` 입니다. 지난 판 비교([원문 보기](documents_view.md) 6절)와 같은 셈입니다.
- `findings` 는 대기 판에서 걸린 개인정보입니다. 앞에서부터 한 건에 한 줄이고, 없으면 빈 배열입니다. **가리지 않은 글이라 검수하는 사람이 자리를 보고 그대로 두어도 되는지 정합니다.** 승인하면 쓰인 그대로 게시됩니다.

  | 필드 | 뜻 |
  |---|---|
  | `kind` | `resident_registration_number`(외국인등록번호 포함) · `driver_license_number` · `card_number` · `account_number` · `passport_number` · `phone_number` · `salary` |
  | `line` | 머리말을 뗀 본문의 몇 번째 줄(1부터). 머리말의 글 칸(제목 · 장 이름 · 출처 · 용어)에서 걸렸으면 `null` 이고, `text` 가 `title: …` 처럼 그 칸의 줄 |
  | `text` | 그 줄의 글. 번호가 줄이 바뀌는 곳에서 갈라졌으면 이어진 줄을 모두(줄바꿈이 들어 있음), 아주 긴 줄이면 걸린 자리의 앞뒤 200자만 |
  | `start` · `end` | `text` 안의 자리. 0부터 세고 `end` 의 글자는 들지 않음. **유니코드 글자 수**라, JavaScript 에서는 `Array.from(text)` 로 잘라야 이모지가 있어도 맞음 |
  | `score` | 0.01 ~ 1. 규칙마다 정한 값이지 잰 확률이 아님. 화면은 높은 것을 먼저 보이는 데 씁니다. 이 칸이 생기기 전에 저장된 줄은 `null` |

  - **특정 사람의 급여**(`kind` 가 `salary` 이고 `score` 가 회사 설정 `input_pii_policy.salary_person_score`(기본 0.7) 이상이거나 `null`)가 있으면 승인할 때 사유가 꼭 있어야 합니다(4.1). 화면은 승인 단추를 누르기 전에 사유를 받습니다. 그보다 낮은 `salary` 는 급여인지 확인이 필요한 금액이라 사유 없이 승인됩니다.
  - 이 기능이 생기기 전에 저장된 대기 판은 걸린 것이 있어도 빈 배열입니다.
  - 그림에서 숫자를 글자로 잘못 읽은 번호(`9OO1O1-…`)는 자리를 짚지 못해 여기에 없습니다. `pending.warnings` 의 `WARN:CONVERT_PII_{종류}:{개수}:p3` 처럼 쪽만 나옵니다.
- `frontmatter` 는 검수 대기 판 버전 머리말에서 읽은 값입니다(열람 대상 부서 · 보안 등급).
- `conflicts` 는 이 대기 판을 올릴 때 현행 사규와 견줘 찾은 충돌 후보 가운데 아직 답하지 않은 것입니다. 두 줄을 나란히 보입니다. 모양과 찾는 법은 [규정 충돌](conflicts.md) 5절입니다. 없으면 빈 배열입니다.
  - **상대 문서를 볼 수 없는 검수자에게는 그 후보가 오지 않고, 있다는 말도 하지 않습니다.** 상대가 A급이면 누구에게도 오지 않습니다.
  - 답은 같은 명세의 경로로 하고, 검수 권한과 별개로 `review_knowledge` 권한이 있어야 합니다. 판이 검수를 기다리는 동안에는 "아님"만 되고, "맞음"은 승인된 뒤에 합니다. 후보가 있어도 승인 · 반려는 막히지 않습니다.
- `conflicts_note` 는 후보가 있든 없든, 찾기를 꺼 두었든 못 끝냈든 늘 같은 글입니다. 화면은 빈 `conflicts` 를 "충돌 없음"으로 보이지 않고 이 글을 함께 보입니다.
- **열 때마다 `doc_view`(`via = review_diff`, `doc_id` · `version_id` · `doc_version` · `security_level` · `other_dept`) 한 줄을 남깁니다.** 누가 어떤 등급의 문서를 열었든 같습니다. 등급은 문서와 대기 판 가운데 더 엄한 쪽이고, 대기 판의 머리말을 읽을 수 없으면 `A` 입니다. 막힌 요청에는 남기지 않습니다. `conflicts` 에 상대 문서의 글을 보였으면 그 문서마다 `doc_view`(`via = conflict`)가 한 줄씩 더 남습니다.
- A급 문서 또는 A급 대기 판(1절, 문서의 지금 열람 값과 대기 판 머리말 둘 다로 판정): 역할 설정에서 `review_a` 를 받은 역할은 소속과 관계없이 봅니다(기본은 아무 역할에도 없음, 12-31 사용자). 그 밖의 검수자는 자기 부서가 `allowed_depts` 에 없으면 `404` + `acl_denied`(`via = review`)입니다(1절).

### 3.4 바뀐 글 받기

```
GET /admin/v1/documents/{doc_id}/versions/{version_id}/markdown
```

- **하는 일**: Word · 한글 · PDF 를 바꾼 글을 `.md` 파일로 받습니다. PDF 만 가진 사람이 잘못 바뀐 곳을 고쳐 [문서 올리기](ingestion_uploads.md)로 그대로 다시 올리는 길입니다. 개인정보를 가리지 않은 쓰인 그대로의 글입니다. 다만 반려된 판은 걸린 자리가 `●` 입니다. 반려된 판은 올린 파일 그대로도 받을 수 있습니다([문서 올리기](ingestion_uploads.md) 4.5, 받는 사람이 같음).
- **받는 사람**: 그 판을 올린 사람, 그 판을 검수할 수 있는 사람(3.3 과 같은 판정). 둘 다 문서의 **지금** 열람 값을 지나야 합니다. 부서를 옮긴 사람은 받지 못합니다.
- **소속 밖 A급은 관리자도 받지 못합니다.** 고쳐 다시 올리라고 주는 파일인데, 소속 밖 A급은 관리자도 새 판을 올리지 못합니다. 내용은 3.3 변경점으로 봅니다.
- **받을 수 있는 판**: 바꾼 판(`source_format` 이 `md` 가 아님)이면서 검수 대기이거나 반려된 판.
- 응답 `200`: `text/markdown`, `Content-Disposition: attachment; filename="IT-FIN-001_v1.0.md"`, `Cache-Control: private, no-store`. 머리말은 서버가 다시 쓰고, 소관 부서와 열람 값은 문서의 지금 값입니다. 용어(`glossary_terms`)는 넣지 않습니다. 필요하면 고친 파일의 머리말에 다시 적습니다.
- 받을 때마다 `doc_view`(`via = version_markdown`) 한 줄을 남깁니다. 등급은 3.3 과 같이 문서와 그 판 가운데 더 엄한 쪽입니다. 호출 한도는 원문 보기와 같습니다.

| HTTP | 언제(위에서부터 봄) |
|---|---|
| 429 `RATE_LIMITED` | 원문 보기와 같은 한도. **문서를 찾기 전에 셉니다.** 없는 문서나 볼 수 없는 문서를 불러도 한 건을 씁니다 |
| 404 | 없는 문서 · 판, 올린 사람도 아니고 관리 · 검수 규칙도 없는 사람(기본값의 사원 · 신입), 볼 수 없는 문서(소속 밖 A급 · 부서를 옮긴 사람은 `acl_denied` 를 남김) |
| 403 `ROLE_REQUIRED` | 관리 규칙으로 문서는 보이지만, 올린 사람이 아니고 이 판을 검수할 규칙이 없음 |
| 404 | `.md` 로 올린 판, 퇴사자 폐기로 글을 지운 판 |
| 409 `REVIEW_VERSION_CHANGED` | 게시됐거나 보관된 판 |

## 4. 검수 승인 · 반려 · 버림

### 4.1 승인

```
POST /admin/v1/documents/{doc_id}/versions/{version_id}/approve
```

```json
{"reason": "변경점 확인함"}
```

- `reason` 은 선택입니다(8절). **특정 사람의 급여가 걸린 판은 필수입니다**(3.3 의 `score`). 비었으면 `422 VALIDATION_FAILED`(`error.field = "reason"`)이고 아무것도 바뀌지 않습니다. 쓰인 그대로 게시되므로 두어도 되는 까닭을 감사에 남기려는 것입니다. 위아래의 `404` · `403` · `409` 를 모두 지난 뒤에 봅니다.

```json
{"error": {"code": "VALIDATION_FAILED", "message": "급여로 보이는 금액이 있는 판입니다. 그대로 게시해도 되는 까닭을 사유에 적어 주세요.", "trace_id": "adm-…", "field": "reason"}}
```

- 잠근 뒤 그 판이 아직 `pending_review` 가 아니면 바꾸지 않고 `409 REVIEW_VERSION_CHANGED` 입니다. 파이프라인이 더 새 검수 대기 판으로 덮어썼거나 다른 관리자가 먼저 처리한 경우입니다(경계 계약 4.6). `error.detail` 에 그 판의 지금 `version_status` 가 옵니다.
  - **검수 규칙만 받은 사람**(관리 규칙이 없는 검수자, 예: 검수를 맡은 법무팀 직원)에게는 이때 `409` 가 아니라 `404` 입니다. 이 사람에게는 검수 대기 판이 있는 문서만 보이기 때문입니다. 변경점과 반려도 같습니다. 기본값의 부서 관리자와 시스템 관리자는 볼 수 있는 문서에서 `409` 를 받습니다.
- 문서의 지금 열람 값(`allowed_depts` · `security_level`)이 검수 대기 판 머리말의 열람 값보다 넓으면 바꾸지 않고 `409 CONFLICT`(`error.detail.reason = APPROVAL_ACL_CONFLICT`)입니다. 작업 · 감사를 넣지 않습니다. 승인은 열람 값을 바꾸지 않으므로(아래 3), 그대로 승인하면 새 본문이 대기 판이 허용한 것보다 넓게 열리기 때문입니다.
  - 견주는 법: 부서는 순서와 상관없이 집합으로, 등급은 D > C > B > A 로 봅니다(A 는 허용 부서 안에서도 A급이 열린 역할만 보므로 B 보다 좁음. 기본값은 그 부서의 부서 관리자). C · D 는 전체 범위 값 하나여야 하고, 머리말 값이 없거나 읽을 수 없으면 넓은 것으로 봅니다.
  - 이 사유를 받으면 열람 값을 대기 판 범위로 맞춘 뒤(7.1) 다시 승인하거나, 반려(4.2) 뒤 다시 올립니다(10절).
- **하는 일**(경계 계약 4.3 검수 승인)
  1. 이전 현행 판이 있으면 `archived`, 종료일 = 새 판 시행일 − 1일(경계 계약 4.4)
  2. 검수 대기 판을 `active` 로(그 판의 종료일은 그대로), 포인터를 이 판으로
  3. 문서 메타(`title` · `doc_type` · `source_tier` · `knowledge_pack` · `classification_method` · `sync_quarter`)를 새 판 머리말 값으로, 버림 표시(`is_abandoned`)는 풂. 열람 값(`allowed_depts` · `security_level` · `is_discoverable`)과 소관 부서는 바꾸지 않습니다(경계 계약 1.2)
  4. 규칙 엣지를 새 판으로 다시 만듦(4.9, A급은 엣지 없음)
  5. 검수 표시를 남은 열린 작업으로 다시 계산(4.16)
  6. 사규 빌더가 대신할 양식을 적은 판이면 그 양식에 이 사규를 잇습니다. 그사이 다른 사규가 먼저 대신했으면 잇지 않고 게시합니다
- **옮겨 와 보류한 문서**(`review_reason` 이 `low_confidence` · `sensitive_dept` 이거나, 소관이 보류 부서): **승인한 다음에** 7.1 로 소관 부서와 열람 부서를 바꿉니다. 부서를 먼저 바꾸면 문서가 대기 판보다 넓어져 위의 `409`(`APPROVAL_ACL_CONFLICT`)로 막힙니다. 승인만 하면 보류 부서에만 열려 있어 아직 아무 직원에게도 보이지 않습니다.
- **서버는 요청만 받고 파이프라인이 합니다**(경계 계약 4.3 '판 올리기', 백엔드 결정 2026-12-08). v2.4 에서 검수 대기 판 청크는 `chunk_history` 에 있고 서버 계정은 청크 표에 쓸 수 없기 때문입니다(경계 계약 1.6 · 4.8).
  - 잠근 뒤 위 조건을 보고, 한 트랜잭션에서 작업(`pipeline_job`, `job_type = 'restore'`, `restore_payload.kind = 'approve'`)과 감사 `doc_approve`(`deferred: true`, `job_id`, 대상 `version_id`, 요청 때의 `current_version_id` · 열람 값, `after` 는 비움)를 넣습니다. 요청 때의 현행은 화면의 `current`(종료일이 지나면 `null`)가 아니라 DB 의 `document.current_version_id` 와 그 판 종료일이고, 소관 부서도 함께 넣습니다. 요청 뒤 소관 부서가 바뀌면 `skipped` 입니다.
  - 파이프라인이 위 1~6 을 하고, 이전 현행 판 청크를 `chunk_history` 로, 검수 대기 판 청크를 `chunk` 로 옮깁니다(세 열은 지금 사전 · 열람 값으로 다시 만듦). 요청 뒤 문서 상태가 바뀌었으면 하지 않고 `skipped` 로 끝냅니다(`architecture/pipeline.md` §4.10). 게시 직전에 위 열람 범위를 한 번 더 보고, 넓으면 같은 `skipped`(`SKIP:STATE_CHANGED`)로 끝냅니다(이 확인 전에 접수된 작업 대비).
  - 같은 문서 · 같은 대상 판의 끝나지 않은 작업이 이미 있으면, 요청 내용(종류 · 요청 때 현행 판과 그 종료일 · 열람 값 · 소관 부서 · 되살리기 종료일)이 같을 때만 새 작업 · 감사 없이 그 작업으로 같은 `202` 를 줍니다. 다르면 `409 CONFLICT`(`RESTORE_IN_PROGRESS`, `error.detail.job_id` 에 진행 중 작업 번호)입니다. 사유 · 요청자는 견주지 않습니다(처리되는 것은 첫 요청이라 검수자 기록도 첫 요청자). 견줄 값은 그 작업과 함께 넣은 요청 감사에서 읽고, 요청 감사를 찾지 못하면 같은 요청이라고 단정하지 않고 `409`(`RESTORE_IN_PROGRESS`)입니다.
- 응답 `202`: 6.1 과 같은 모양(`job_id` · `status_url` · `trace_id`, 사유를 가렸으면 `warnings`). 결과는 6.3 으로 봅니다. 부서 관리자도 소관 문서의 작업이면 6.3 을 봅니다.

### 4.2 반려

```
POST /admin/v1/documents/{doc_id}/versions/{version_id}/reject
```

```json
{"reason": "정산 기한 근거 조항이 빠짐"}
```

- `reason` 은 필수입니다. 다듬는 중 목록(3.1 `view=draft`)에 이 사유가 보입니다.
- 판 확인은 승인과 같습니다(`409 REVIEW_VERSION_CHANGED`).
- **하는 일**: 판을 `rejected` 로 바꾸고 검수 표시를 다시 계산합니다. `rejected` 는 다른 상태로 바뀌지 않고 그 번호는 다시 쓰지 않습니다(경계 계약 4.1 · 4.5). 그 판의 청크는 매일 03시 정리가 지웁니다.
- **개인정보가 걸린 판이면 저장된 글의 그 자리가 모두 `●` 로 바뀌고 청크는 바로 지워집니다.** 판은 영구히 남아 값도 함께 남기 때문입니다. 빈칸 · 줄바꿈 · `|` · `-` 는 그대로라 줄과 표의 모양은 남습니다. 더 새 판이 게시되어 반려된 판도 같습니다. 게시된 적이 없는 문서면 목록에 보이는 제목의 그 자리도 `●` 가 되고, 다음 판이 게시되면 그 판의 제목으로 바뀝니다. 되돌릴 수 없고, 올린 원본 파일은 원본 저장소에 남습니다. 자리를 짚지 못한 번호(3.3 의 잘못 읽은 번호)는 바뀌지 않습니다.
- 새 문서였으면 문서 행은 포인터 `NULL` 로 남아 `state = draft` 가 됩니다. 소관 부서가 고쳐서 새 판(`mode=new_version`)으로 다시 올립니다(`api/ingestion_uploads.md`).
- 응답 `200`: 문서 모양.
- 감사 `doc_reject`: `doc_id` · `version_id` · `doc_version`, `before` · `after`(`version_status` 만), `reason`, `content_hash`. 반려는 바로 끝나는 일이라 승인에 있는 `deferred` · `job_id` · 요청 때의 열람 값은 없습니다.

### 4.3 반려된 새 문서 버림

```
POST /admin/v1/documents/{doc_id}/abandon
```

```json
{"reason": "다른 문서로 합침"}
```

- `state = draft` 인 문서만 버립니다. 그 밖이면(이미 버린 문서 포함) `409 CONFLICT`(`error.detail.reason = "NOT_DRAFT"`).
- **하는 일**: `is_abandoned = true`, `abandoned_at` = 지금. 행 · 판은 지우지 않습니다. 다듬는 중 목록에서 빠집니다.
- 되돌리는 API 는 없습니다. 같은 문서 ID 로 새 판을 올려 게시되거나 검수 대기가 되면 파이프라인이 표시를 풉니다(경계 계약 4.5).
- 응답 `200`: 문서 모양. 감사 `doc_abandon`: `doc_id`, `before` · `after`(`is_abandoned`), `reason`.

## 5. 급히 내리기 · 연장 · 종료 · 담당자 확인

### 5.1 급히 내리기

```
POST /admin/v1/documents/{doc_id}/unpublish
```

```json
{"reason": "금액 오기 발견, 수정본 준비 중"}
```

- `reason` 은 필수입니다.
- 현행이 없으면 `409 CONFLICT`(`NO_CURRENT`).
- **하는 일**(경계 계약 4.3 급히 내리기): 현행 판을 `archived`, 종료일 = 오늘, 포인터 `NULL`. 검수 대기 판은 그대로입니다. 열린 분기 점검이 있으면 반려로 닫히고 검수 표시를 다시 계산합니다. **분기 점검에서 "반려"는 이 기능입니다**(서비스 기획서 137줄 "반려 시 비노출 처리"). 그 판의 청크는 파이프라인의 내리기 대조가 5분 안에 `chunk_history` 로 옮깁니다(서버는 청크 표에 쓸 수 없음, 경계 계약 4.8). 그 사이에 되살려도 됩니다(6.2).
- 그 문서에서 나온 용어도 함께 꺼집니다. 다시 열리면(되살리기 · 고쳐 올리기) 승인된 용어가 켜집니다(6.2).
- 다음 요청부터 검색 · 답변에서 빠집니다. 같은 파일을 다시 올려도 내용이 같으면 게시되지 않습니다(경계 계약 4.7). 고친 파일을 올리거나, 관리자가 되살립니다(6.2).
- 응답 `200`: 문서 모양. 감사 `doc_unpublish`: `doc_id`, `version_id`, `doc_version`, `before` · `after`(`version_status` · `effective_to` · `current_version_id`), `reason`.

### 5.2 연장

```
POST /admin/v1/documents/{doc_id}/extend
```

```json
{"effective_to": "2027-06-30", "reason": "개정안 시행 전까지 유지"}
```

- 현행 판의 종료일만 바꿉니다. 포인터는 그대로입니다(경계 계약 4.3 담당자 연장).
- `effective_to` 는 오늘 이후 날짜이거나 `null`(종료일 없음)입니다. 오늘보다 앞이면 `422`.
- 현행이 없으면 `409 CONFLICT`(`NO_CURRENT`). 종료일이 지나 매일 종료 처리로 내려간 문서는 연장하지 못하고, 관리자가 되살립니다(6.2).
- 응답 `200`: 문서 모양. 감사 `doc_extend`: `before` · `after`(`effective_to`), `reason`.

### 5.3 종료

```
POST /admin/v1/documents/{doc_id}/expire
```

```json
{"reason": "제도 폐지"}
```

- 현행 판의 종료일을 오늘로 둡니다(경계 계약 4.2 `expire`). 오늘까지는 현행이고, 다음 날 00:05 매일 종료 처리가 `archived` · 포인터 `NULL` 로 바꿉니다(4.11). 바로 빼야 하면 급히 내리기(5.1)를 씁니다.
- 현행이 없으면 `409 CONFLICT`(`NO_CURRENT`).
- 응답 `200`: 문서 모양. 감사 `doc_expire`(요청자가 `actor_user_id`): `before` · `after`(`effective_to`), `reason`.

### 5.4 담당자 확인

```
POST /admin/v1/documents/{doc_id}/verify
```

- 본문이 없습니다. 소관 부서 담당자가 "지금 내용이 유효함"을 확인합니다(분기 점검, 경계 계약 4.11).
- 현행이 없으면 `409 CONFLICT`(`NO_CURRENT`).
- **하는 일**: `last_verified_at` = 지금, 분기 점검 표시를 닫고 검수 표시를 다시 계산(4.16). 그 문서의 열린 분기 점검 검토 작업(`review_task`, `quarterly_overdue`)도 같은 트랜잭션에서 닫습니다. 남겨 두면 다음 게시 때 파이프라인이 그 작업을 보고 표시를 다시 켭니다. `version_badge = "unverified"` 가 바로 꺼집니다.
- 점검 할 일은 밤 작업(`quarterly_overdue`, 매일 00:05 의 종료 처리가 끝난 뒤)이 엽니다. 지금 기한이 이번 분기 첫날보다 앞인 문서에만 열려 있고, 개정판을 게시했거나 회사가 주기를 늘려 기한이 뒤로 간 문서와 현행이 없는 문서의 할 일은 같은 작업이 닫습니다.
- 응답 `200`: 문서 모양. 감사 `doc_verify`: `before` · `after`(`last_verified_at`).

## 6. 되돌리기 · 되살리기 · 복원 결과

되돌리기 · 되살리기는 기본으로 전사 관리자와 시스템 관리자만 씁니다(`rollback` · `reactivate`). 되돌린 뒤의 문서 종류와 등급도 규칙 안이어야 합니다. A급이 아닌 문서가 A급이 되는 것은 전사 관리자와, 역할 설정에 `change_a_access` 가 있는 사람(기본은 시스템 관리자)만 할 수 있습니다(1절 A급의 열람 값). 복원 결과(6.3)는 부서 관리자도 소관 문서의 작업이면 봅니다. 본문 · 청크 · 규칙 엣지를 그 판으로 돌리고, 열람 값은 아래처럼 맞춥니다(경계 계약 1.2).

| 하는 일 | 그 뒤의 열람 값 |
|---|---|
| 마지막으로 게시돼 있던 판을 되살림 | 문서의 지금 값 그대로 |
| 같은 판이지만 문서를 내려 둔 동안(종료일이 지난 뒤를 포함) 열람 범위를 넓히거나 부서를 옮김(도로 좁혔어도) | 더 좁은 쪽 |
| 더 옛 판을 되살림 · 되돌리기 | 더 좁은 쪽 |

- **더 좁은 쪽**: 문서의 지금 값과 그 판 머리말의 값을 견줘 등급은 더 엄한 쪽, 부서는 겹치는 부서입니다. 예: 지금 B급 `[HR, LGL]` 인 문서를 A급 `[HR]` 이던 판으로 되돌리면 A급 `[HR]` 이 됩니다. 넓어지는 일은 없습니다.
- 겹치는 부서가 없으면 `409 CONFLICT`(`RESTORE_ACL_CONFLICT`)입니다. 문서의 열람 부서를 그 판의 부서로 되돌려 놓고(7.1) 그 판을 게시한 뒤 다시 옮깁니다.
- 그 판의 머리말에서 등급이나 열람 부서를 읽을 수 없으면 `409 CONFLICT`(`RESTORE_ACL_UNREADABLE`)입니다. 마지막으로 게시돼 있던 판은 등급 · 부서가 없어도 되지만, 머리말이 통째로 없거나 깨졌으면 `409` 입니다.
- 한 번 좁아진 값은 다른 판을 되돌리거나 되살려도 넓어지지 않습니다. 잘못 되돌렸으면 7.1 로 먼저 넓힙니다.

### 6.1 되돌리기

```
POST /admin/v1/documents/{doc_id}/rollback
```

```json
{"current_version_id": "…", "reason": "개정안에 금액 오기가 있어 앞 판으로"}
```

- `reason` 은 선택입니다(8절). 되살리기도 같습니다.

- `current_version_id` 는 필수입니다. 화면이 보고 있던 현행 판입니다. 잠근 뒤 현행이 이 값과 다르면 `409 CONFLICT`(`CURRENT_CHANGED`)입니다. 두 번 눌러 두 단계 되돌아가는 일을 막습니다 [백엔드 결정].
- 되돌릴 판(N-1)은 현행보다 번호가 작은 `archived` 판 가운데 번호가 가장 큰 판입니다(경계 계약 4.8). 없으면 `409 CONFLICT`(`NO_PREVIOUS`), 그 판이 퇴사자 폐기로 치환됐으면 `409 CONFLICT`(`PII_PURGED`) [백엔드 결정, 경계 계약 5.5].
- **서버는 포인터를 옮기지 않고 `202` 입니다**(경계 계약 4.3 '판 올리기', 백엔드 결정 2026-12-08). v2.4 에서 지난 판 청크는 `chunk_history` 에 있고 서버 계정은 청크 표에 쓸 수 없습니다(경계 계약 1.6 · 4.8).
  - 같은 트랜잭션에서 감사 `doc_rollback`(`deferred: true`, `job_id`, 대상 `version_id`, `before` 에 요청 때의 `current_version_id` · 열람 값, `after` 에 바뀔 열람 값)과 작업(`pipeline_job`, `job_type = 'restore'`, `restore_payload.kind = 'rollback'`)을 넣습니다.
  - 파이프라인이 현행을 `archived`(종료일 = 오늘) · 그 청크를 `chunk_history` 로, N-1 을 `active`(종료일 비움) · 포인터, 그 청크를 `chunk` 로, 규칙 엣지를 그 판으로 옮깁니다. N-1 청크가 `chunk_history` 에 있으면 그대로 옮기고, 보존 범위 밖으로 정리됐으면 구버전 청크 JSON 에서 되살립니다. 요청 뒤 문서 상태가 바뀌었으면 하지 않고 `skipped` 로 끝냅니다(`architecture/pipeline.md` §4.10).
  - 같은 문서 · 같은 대상 판의 끝나지 않은 복원 작업이 이미 있으면(유일 색인 `uq_pipeline_job_active_restore`), 요청 내용(종류 · 요청 때 현행 판과 그 종료일 · 열람 값 · 바뀔 열람 값 · 소관 부서 · 되살리기 종료일)이 같을 때만 새 작업 · 감사 없이 그 작업으로 같은 `202` 를 줍니다. 다르면 `409 CONFLICT`(`RESTORE_IN_PROGRESS`, `error.detail.job_id` 에 진행 중 작업 번호)입니다. 사유 · 요청자는 견주지 않습니다(처리되는 것은 첫 요청이라 검수자 기록도 첫 요청자). 견줄 값은 그 작업과 함께 넣은 요청 감사에서 읽고, 요청 감사를 찾지 못하면 같은 요청이라고 단정하지 않고 `409`(`RESTORE_IN_PROGRESS`)입니다.

```json
{"job_id": "5b0e…", "status_url": "/admin/v1/documents/restore-jobs/5b0e…",
 "access_change": {"before": {"security_level": "B", "allowed_depts": ["HR", "LGL"], "is_discoverable": false}, "after": {"security_level": "A", "allowed_depts": ["HR"], "is_discoverable": false}},
 "trace_id": "adm-…"}
```

- `access_change` 는 되돌리면 바뀔 열람 값의 앞뒤입니다. 그대로이거나, 이 문서의 열람 값을 바꿀 수 없는 사람(`update_acl` 이 없음)이면 `null` 입니다. 작업이 `done` 이 되어야 실제로 바뀝니다.
- 요청자의 부서가 A급 문서의 `allowed_depts` 에 없으면 `404` + `acl_denied`(`via = rollback`)입니다. 되돌릴 판이 A급이고 요청자의 부서가 그 판의 허용 부서에 없을 때도 같습니다.

### 6.2 되살리기

```
POST /admin/v1/documents/{doc_id}/reactivate
```

```json
{"version_id": "…", "effective_to": null, "reason": "수정 없이 다시 쓰기로 함"}
```

- 현행이 없는 문서(급히 내림 · 종료 · 저장소에서 원본이 지워진 뒤)에서 고른 `archived` 판을 다시 현행으로 둡니다(경계 계약 4.3 관리자 되살리기).
- `effective_to` 는 `null` 이거나 오늘 이후 날짜입니다(`422`).
- 원본이 지워져 내려간 문서도 글은 남아 있어 되살아납니다. 원본이 아직 없어도 다시 내려가지 않습니다. 원본을 다시 넣은 뒤 또 지우면 새로 지운 것으로 봅니다(`architecture/pipeline.md` §5.1).
- **그 문서에서 나온 용어**: 승인된 용어가 다시 켜집니다. 문서보다 넓은 용어는 되살린 뒤의 등급 · 열람 부서로 좁혀 켜고, 문서보다 좁게 정한 용어는 그대로 둡니다. 관리자가 회수한 용어와 A급 문서의 용어는 켜지 않습니다. 내려간 동안 같은 이름의 용어를 새로 만들었으면 둘 다 켜지므로 하나를 회수합니다. 데이터 팩이 승인 상태로 넣되 꺼 둔 용어도 이때 켜지므로, 쓰지 않을 용어는 회수해 둡니다. 켜진 뒤 몇 초 ~ 수십 초 동안은 그 용어로 묻는 답이 "근거 부족"일 수 있습니다.
- 그 문서에 `active` 판이 있으면 `409 CONFLICT`(`HAS_ACTIVE`), 고른 판이 `archived` 가 아니면 `409 CONFLICT`(`NOT_ARCHIVED`), 퇴사자 폐기로 치환된 판이면 `409 CONFLICT`(`PII_PURGED`).
- `202` 이고 규칙은 6.1 과 같습니다(`restore_payload.kind = 'reactivate'`). 끝나지 않은 같은 대상 판 작업이 있으면 6.1 의 같은 요청 규칙을 따르고, 되살리기 종료일만 달라도 `409`(`RESTORE_IN_PROGRESS`)입니다. 감사는 `doc_reactivate` 입니다. 소속 밖 A급은 문서든 되살릴 판이든 `404` + `acl_denied`(`via = reactivate`)입니다. 마지막으로 게시돼 있던 판은 문서의 지금 값만 봅니다. 급히 내린 직후(청크가 아직 `chunk` 에 있을 때)도 됩니다.

### 6.3 복원 결과

```
GET /admin/v1/documents/restore-jobs/{job_id}
```

- 상태는 작업 표를 먼저 읽고, 없으면 작업 결과 표를 읽습니다(경계 계약 1.6). 둘 다 없으면 `404` 입니다. 결과는 회사 설정 `retention_policy.job_result_keep_days`(7 ~ 365, 기본 90일)가 지나면 지워집니다.
- `kind` · `target_version_id` · `requested_at` 은 요청 때 같은 트랜잭션에서 남긴 감사(`doc_approve` · `doc_rollback` · `doc_reactivate` 의 `detail_json.job_id`)에서 읽습니다. 작업이 건너뜀 · 실패로 끝나도 나옵니다.
- 문서 관리 규칙이 닿는 문서의 작업을 봅니다(아니면 `404`). 기본값에서 부서 관리자는 소관 문서의 작업만입니다. 검수 규칙만 받은 사람은 승인 작업만 보고, 되돌리기 · 되살리기 작업은 `404` 입니다. 본문을 보이지 않으므로 `ADMIN` 은 소속 밖 A급 문서의 작업도 봅니다.

```json
{
  "job_id": "5b0e…",
  "doc_id": "IT-FIN-008",
  "kind": "rollback",
  "target_version_id": "…",
  "state": "done",
  "result_code": null,
  "requested_at": "2026-12-02T16:00:00+09:00",
  "finished_at": "2026-12-02T16:00:41+09:00",
  "access_change": {"before": {"security_level": "B", "allowed_depts": ["HR", "LGL"], "is_discoverable": false}, "after": {"security_level": "A", "allowed_depts": ["HR"], "is_discoverable": false}},
  "trace_id": "adm-…"
}
```

- `access_change` 는 요청 때 알린 앞뒤 열람 값입니다. 열람 값이 그대로이거나, 승인이거나, 이 문서의 열람 값을 바꿀 수 없는 사람이면 `null` 입니다. `state` 가 `done` 일 때만 바뀐 것입니다.

| `state` | 뜻 |
|---|---|
| `queued` | 작업 표에서 기다림(`pending`) |
| `processing` | 파이프라인이 처리 중 |
| `done` | 승인 · 되돌리기 · 되살리기를 마침 |
| `skipped` | 요청 뒤 상태나 바뀔 열람 값이 달라져 하지 않음 · 승인 게시 직전에 본 열람 범위가 대기 판보다 넓음(둘 다 `SKIP:STATE_CHANGED`, 4.1) · 치환된 판(`SKIP:PII_PURGED`) · 청크가 정리된 옛 판인데 보관본이 그때의 것인지 확인할 정보가 없음(`SKIP:ARCHIVE_UNPINNED`. 다시 요청해도 같습니다) |
| `failed` | 실패. `result_code` 에 코드(예: `DATA:ARCHIVE_MISSING`) |

- 진행 알림(SSE)은 두지 않습니다. 화면은 몇 초마다 부릅니다.

## 7. 열람 값 · 소관 부서 · 존재 공개 표시

열람 값(`security_level` · `allowed_depts` · `is_discoverable`)과 소관 부서(`dept_owner`)의 기준은 DB 의 문서 값이고, 넓히는 길은 여기 하나입니다(경계 계약 1.2). 되돌리기 · 되살리기(6절)는 좁히기만 합니다.

등급 · 허용 부서를 바꾸려면 `update_acl`, 소관 부서는 `change_owner`, 존재 공개가 켜지는 되돌리기(7.2)는 `set_discoverable` 권한이 필요합니다. 함께 바꾸면 모두 있어야 하고, 하나라도 없으면 아무것도 바꾸지 않고 `403 ROLE_REQUIRED` 입니다. 기본은 전사 관리자와 시스템 관리자만 등급 · 허용 부서 · 소관 부서를 바꿉니다.

### 7.1 열람 값 · 소관 부서 변경

```
PATCH /admin/v1/documents/{doc_id}/acl
```

```json
{"security_level": "B", "allowed_depts": ["HR", "FIN"], "dept_owner": "HR", "reason": "인사 · 재무 공동 관리로 바뀜"}
```

- 시스템 관리자는 본문을 볼 수 없는 문서도 열람 값은 고칠 수 있습니다(메타 관리, `architecture/auth.md` 5절, 04 설계서 v2.2 4.2절 1번). 다만 그 바꾸기로 자기에게 보이게 되면 막힙니다(1절, 12-31 사용자). 그래서 급히 고쳐야 하는 A급 문서의 새 판은 전사 관리자나 그 문서를 볼 수 있는 사람(그 부서의 부서 관리자, 회사가 `roles.ADMIN.grade_a` 를 부여한 경우 자기 부서 시스템 관리자)이 올립니다. 앞에서는 시스템 관리자가 자기 부서를 먼저 더한 뒤 올렸습니다.
- 보낸 값만 바꿉니다. 셋 다 없으면 `422`.
  - `security_level` 과 `allowed_depts` 는 함께 보냅니다. 등급과 열람 값의 짝을 지켜야 합니다(어기면 `422`, `init_v2.2.sql` CHECK).
    - `D` ↔ `["PUBLIC"]`, `C` ↔ `["ALL_EMP"]`
    - `B` · `A` 는 있는 부서 코드만이고 `PUBLIC` · `ALL_EMP` 는 넣을 수 없음. **새로 더하는 부서는 켜져 있어야 함**(`department.is_active`). 이미 문서에 든 꺼진 부서는 그대로 보내도 됨(서비스 기획서 v2.0 136줄: 새 배정만 막고 기존 문서는 그대로)
  - `dept_owner` 는 혼자 보내도 됩니다. 있는 부서 코드만이고, 바꿀 때는 켜진 부서여야 합니다. 지금 소관과 같으면 꺼졌어도 받습니다.
- 등급이 `B` 가 아니게 되면(`A` · `C` · `D`) 같은 트랜잭션에서 `is_discoverable = false` 로 둡니다. A급은 DB 가 막고, C · D 로 넓혔다가 다시 B 로 좁힐 때 옛 공개 표시가 되살아나지 않게 합니다.
- 청크 색인의 개념 목록(`concept_ids`)은 바로 맞추지 않습니다. 지금 검색 · 답변은 이 열을 읽지 않습니다. 야간 재태깅이 열람 값이 바뀐 문서를 맞추고, 이 열을 읽는 기능은 그 뒤에 엽니다. 열람 값 변경과 같은 때 맞추는 방법은 고도화 때 다시 봅니다(백엔드 결정 2026-12-09).
- 그 문서가 출처인 사전 용어 · 지식 엣지의 열람 값은 DB 트리거(`fn_sync_doc_acl_to_semantics`)가 같은 트랜잭션에서 맞춥니다. 문서와 값이 같던 용어는 문서를 따라가고, 문서보다 좁게 정한 용어는 그대로 두되 문서의 새 값을 벗어날 때만 문서 값이 됩니다. A급을 거쳤거나 내려간 동안 문서를 넓혔으면, 문서와 같던 용어도 앞의 좁은 값에 머뭅니다. 야간 LLM 후보에서 온 말이 든 용어는, 그 말을 읽은 판이 이 문서의 지금 판이 아니면 문서를 넓혀도 넓어지지 않습니다. 문서를 다른 부서로 옮기면 겹치는 부서만 남기거나 꺼지고, 문서가 돌아오면 다시 켜집니다. 출처 문서가 있는 용어의 열람 값은 용어 사전에서 고칠 수 없으므로(`422`), 좁게 남은 용어를 넓히려면 용어를 회수하고 새로 추가합니다. A급으로 올리면 그 용어는 꺼집니다. A급에서 내려도 꺼진 채이고, 회사 설정 `document_terms`([정책 설정](policy_settings.md) 3.10)로 켜지게 바꿀 수 있습니다.
- 판 머리말은 바꾸지 않습니다. 현행 판의 등급 판정은 문서 값으로 합니다(`architecture/documents.md` §6).
- **소관 부서를 바꾸면**
  - 그 순간부터 새 소관 부서의 부서 관리자가 이 문서를 관리하고, 옛 소관 부서의 부서 관리자는 관리하지 못합니다(1절 소관 문서).
  - 다음 새 판은 머리말의 소관 부서가 새 값이어야 합니다. 옛 값이면 업로드 입구가 `422 DATA:DEPT_OWNER_CHANGED` 로 받지 않습니다(`api/ingestion_uploads.md`).
- `reason` 은 선택입니다(8절).
- 응답 `200`: 문서 모양. 화면이 되돌리기(7.2)에 쓰도록 `audit_log_id` 가 더해집니다.
- 감사 `doc_acl_update` 한 건: `before` · `after` 에 바뀐 열(`allowed_depts` · `security_level` · `is_discoverable` · `dept_owner`), `reason`. 소관 부서만 바꿔도 같은 액션입니다.

### 7.2 열람 값 · 소관 부서 되돌리기

```
POST /admin/v1/documents/{doc_id}/acl/rollback
```

```json
{"log_id": "…", "reason": "변경 취소"}
```

- 7.1 과 같은 권한이 필요합니다. `log_id` 는 이 문서의 `doc_acl_update` · `doc_acl_rollback` 감사 한 건이고, 그 `before` 에 있는 값(`dept_owner` 포함)으로 돌립니다. 다른 문서 · 다른 액션의 기록이면 `422`, 없으면 `404`.
- 되돌리기 · 되살리기로 좁아진 값은 `doc_rollback` · `doc_reactivate` 기록으로 되돌릴 수 없습니다(`422`). 다시 넓히려면 7.1 을 씁니다. 앞선 `doc_acl_update` 기록으로 부르면 그 기록에 있는 값만 옛 값이 되고 나머지는 지금 값이 남습니다.
- 검사 · 트리거 · 응답은 7.1 과 같습니다. 감사 `doc_acl_rollback` 에 되돌린 기록의 `log_id` 를 더합니다.
- `before` 를 지금 문서 값에 합친 결과가 7.1 의 검사(등급 짝 · 새로 더하는 부서가 켜져 있음)를 넘지 못하면 `409 CONFLICT`(`ROLLBACK_INVALID`)입니다. 예: 존재 공개를 끈 기록(`before = {"is_discoverable": true}`)을 그사이 A급이 된 문서에 되돌림, 문서에서 뺀 뒤 꺼진 부서로 되돌림.

### 7.3 존재 공개 표시

```
PUT /admin/v1/documents/{doc_id}/discoverable
```

```json
{"is_discoverable": true}
```

- 켜면 열람 권한이 없는 직원도 이 문서가 있다는 것과 협조전 안내를 봅니다(`api/common.md` 4.2 `ACL_DENIED`).
- B급 문서만 켭니다. A급은 DB 가 막고(`chk_security_level_discoverable`), C · D급은 모두 볼 수 있어 뜻이 없습니다. B급이 아니면 보낸 값과 관계없이 먼저 `409 CONFLICT`(`NOT_GRADE_B`)입니다.
- 응답 `200`: 문서 모양. 감사 `doc_acl_update`: `before` · `after`(`is_discoverable`).

## 8. 입력

- **사유**(`reason`): 앞뒤 공백을 지우고 NFC 로 맞춘 뒤 1자 이상, 기본 200자 이하입니다(회사 설정 `reason_max_chars`). 반려 · 급히 내리기와 급여가 걸린 판의 승인(4.1)은 필수, 나머지는 선택입니다. 감사 `detail_json.reason` 에만 둡니다(`architecture/audit.md` 2절).
  - **개인정보**는 업로드 사유와 같은 두 단계입니다(04 설계서 v2.2 4.2절 4번). 승인 · 반려 · 버림 · 급히 내리기 · 연장 · 종료 · 되돌리기 · 되살리기 · 열람 값 · 소관 부서 변경의 모든 사유에 씁니다.
    1. 주민등록 · 외국인등록 · 여권 · 운전면허 · 카드 · 계좌번호가 있으면 받지 않고 `400 VALIDATION_FAILED`, `error.issues = ["DATA:PII_IN_REASON:{종류}"]` 입니다(`api/common.md` 4.2).
    2. 연락처 · 특정 사람의 급여는 글자마다 `●` 로 바꿔 남기고(회사가 설정 `input_pii_policy` 에서 막는 쪽으로 옮겼으면 1번과 같이 `400`), 응답(`200` · `202`)에 경고 `warnings: ["WARN:PII_IN_REASON"]` 을 더합니다.
- **날짜**: `YYYY-MM-DD`, 한국 날짜입니다.
- **ID**: `doc_id` 는 64자 이하, `version_id` · `log_id` · `job_id` 는 UUID 입니다. 모양이 틀리면 `422`.
- 알 수 없는 필드를 보내면 `422` 입니다.

## 9. 오류

| HTTP | `code` | 언제 |
|---|---|---|
| 401 · 403 | 공통 | 로그인 · 계정 상태(`api/common.md` 2절) |
| 403 | `ROLE_REQUIRED` | 회사 규칙(1절)이 이 일을 허용하지 않음, 본인이 올린 판의 직접 승인. 감사 없음. 글은 역할 이름 없이 "이 일을 할 권한이 없습니다."이고, 본인이 올린 판, 이 문서에만 안 되는 것, 검수만 하는 사람이 다른 목록을 부른 것("검수 대기 목록(view=review)만 조회할 수 있습니다.")은 따로 알립니다. A급의 열람 값 · 소관 부서 변경과 A급이 되는 되돌리기 · 되살리기가 막힌 것만 `acl_denied` 를 남김 |
| 404 | `NOT_FOUND` | 없는 문서 · 판 · 작업, 회사 규칙이 닿지 않는 문서(기본 설정의 부서 관리자라면 소관 밖 문서), 볼 수 없는 문서(되돌리기 · 되살리기는 되돌릴 판을 볼 수 없어도. 변경점 · 승인 · 반려에서 `review_a` 를 받은 역할은 예외, 기본은 없음). 바뀐 글 받기에서 `.md` 로 올린 판과 폐기한 판 |
| 409 | `REVIEW_VERSION_CHANGED` | 승인 · 반려 · 변경점의 판이 이미 검수 대기가 아님(경계 계약 4.6). 바뀐 글 받기는 검수 대기도 반려도 아님. `error.detail.version_status` |
| 409 | `CONFLICT` | 지금 상태에서 할 수 없음. `error.detail.reason`: `NO_CURRENT` · `CURRENT_CHANGED` · `NO_PREVIOUS` · `HAS_ACTIVE` · `NOT_ARCHIVED` · `PII_PURGED` · `NOT_DRAFT` · `NOT_GRADE_B` · `ROLLBACK_INVALID` · `RESTORE_RACE`(승인 · 되돌리기 · 되살리기에서 작업 넣기를 두 번 다시 해도 넣지 못하고 진행 중 작업도 못 찾은 드문 경합, 다시 요청하면 됨) · `RESTORE_IN_PROGRESS`(같은 대상 판에 내용이 다른 복원 작업이 진행 중, `error.detail.job_id` 로 6.3 을 봄) · `APPROVAL_ACL_CONFLICT`(승인: 문서 열람 값이 검수 대기 판 범위보다 넓음, 4.1) · `RESTORE_ACL_CONFLICT`(되돌리기 · 되살리기: 문서와 판의 열람 부서가 겹치지 않음, 6절) · `RESTORE_ACL_UNREADABLE`(판의 등급 · 열람 부서를 읽을 수 없음, 6절) |
| 400 | `VALIDATION_FAILED` | 사유에 치명 개인정보(8절, `error.issues = ["DATA:PII_IN_REASON:{종류}"]`) |
| 422 | `VALIDATION_FAILED` | 입력 모양 · 날짜 · 등급 짝이 틀림. 급여가 걸린 판을 사유 없이 승인함(4.1, `error.field = "reason"`). `error.field` |
| 500 | `INTERNAL_ERROR` | 감사를 쓰지 못함 등 SQL 오류. 변경은 함께 되돌려짐 |
| 503 | `SERVICE_UNAVAILABLE` | DB 연결 장애. 맞는 규칙이 자기 부서 규칙뿐인데 계정에 주 부서가 없음. 열람 값을 좁히는 DB 함수가 아직 없는 DB(증분 `20261226_03` 전)에서 좁혀야 하는 되돌리기 · 되살리기 |

## 10. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 검수하면서 열람 값 · 소관 부서를 고쳐 승인 | 지금은 승인(4.1)과 열람 값 · 소관 부서 변경(7.1)을 따로 합니다. 화면에서 한 번에 하고 싶으면 화면이 두 API 를 차례로 부릅니다. 승인이 `APPROVAL_ACL_CONFLICT` 로 막혔을 때도 같은 순서(7.1 로 열람 값을 맞춘 뒤 4.1)입니다 |
| 검토 작업(`review_task`) 단위 화면 · 회수(`review_revoke`) | 종류를 모은 목록은 [할 일 목록](review_tasks.md)에 있습니다. 답하는 것은 종류마다의 API 이고, 문서의 검수와 점검은 이 명세의 4절 · 5.4 입니다. 부서에 추천한 문서와 바뀐 법을 가리키는 사규는 그 명세 4절에서 답합니다. 충돌 후보에 답하기와 충돌 쌍 거두기는 [규정 충돌](conflicts.md), 관계 거두기는 [지식 관계](ontology_relations.md)에 있습니다. 그 밖의 회수는 확장 단계입니다 |
| 쪽 나누기 | 3.1 |

## 11. 바뀐 곳

- v1.14(2026-12-31). 시스템 관리자도 볼 수 없는 문서는 검수 · 반려 이력 · 본문을 보지 못함(처리 확인과 메타 관리만, 1절 · 2절 · 7절). 못 보던 문서를 관리 일로 자기에게 열지 못함(1절). 볼 수 없는 문서에 시스템 관리자가 하는 일은 관리 목록의 일(급히 내리기 · 연장 · 종료 · 담당자 확인 · 버림 · 존재 공개 · 열람 값 · 소관 부서)뿐이고, 되돌리기 · 되살리기 · 머리말을 못 읽는 대기 판의 검수는 `404`(1절). 12-31 사용자(#237 검토 4).
- v1.13(2026-12-29). `findings` 에 `score`, 머리말의 글 칸에서 걸린 것도 나옴(3.3). 승인 사유는 특정 사람의 급여(0.7 이상)에만 필수(4.1). 반려된 판의 원본은 [문서 올리기](ingestion_uploads.md) 4.5 로 받음(3.4). 사유를 가린 모양은 `●`(8절). 증분 `20261231_13`.
- v1.12(2026-12-29). 변경점(3.3)에 걸린 개인정보의 자리 `findings`. 대기 판의 글은 가리지 않은 쓰인 그대로이고, 급여가 걸린 판의 승인에는 사유가 필수(4.1 `422`), 반려하면 걸린 자리가 `●` 로 바뀜(4.2). 바뀐 글 받기도 같은 글(3.4).
- v1.11(2026-12-28). 자기 승인 금지의 기본에 시스템 관리자. 한꺼번에 옮긴 판은 명령을 돌린 사람도 승인(1절).
- v1.10(2026-12-28). 열람 부서와 소관을 바꿀 때와 되돌릴 때, 켜져 있어야 하는 것은 새로 더하는 부서만(7.1 · 7.2). 할 일에서 추천을 승인해도 `doc_acl_update` 가 남고 7.2 로 되돌릴 수 있음.
- v1.9(2026-12-28). 변경점(3.3)에 `is_coarse`. 할 일을 모은 목록이 생김(10절).
- v1.8(2026-12-28). 상세에 `replaced_by_doc_id`(3.2), `pending.warnings` 에 급여의 두 경고(2절), 옮겨 와 보류한 문서의 승인 차례와 양식 잇기(4.1), 저장소에서 원본이 지워져 내려간 문서(2절 · 6.2).
- v1.7(2026-12-28). 변경점(3.3)에 `conflicts` · `conflicts_note` 와 상대 문서의 열람 기록.
- v1.6(2026-12-28). 코드와 맞춤: 바뀐 글 받기의 답과 차례(3.4), 검수만 맡은 사람의 `404`(4.1) · 복원 결과(6.3), 확인 기한의 기준 시각(2절), 반려 감사의 값(4.2), 되돌리기 · 되살리기의 `reason`(6절), `SKIP:ARCHIVE_UNPINNED`(6.3), 작업 결과의 보관 기간이 설정인 것, 계정 상태의 `403`.
- v1.5(2026-12-27). 반려 기록이 장기 보관으로 옮겨진 판의 `rejection` 모양 `archived`(3.2).
- v1.4(2026-12-26). 검수 권한이 회사 설정 `upload_review_permissions` 로 바뀌고 대기 판의 등급도 봄(1절). 변경점을 열면 누구든 `doc_view` 한 줄(3.3), 바뀐 글을 받은 기록의 등급도 같은 기준(3.4). `403` 의 글에서 역할 이름을 뺌(9절).
- v1.3(2026-12-26). 권한을 회사 설정으로 바꿈(1절), `allowed_actions`(2절), 할 수 없는 검수를 검수 대기 목록에서 뺌(3.1), A급 값 변경의 거부와 감사(1 · 7절). 계정에 주 부서가 없을 때(9절 `503`).
- v1.2(2026-12-26). 되돌리기 · 되살리기 뒤의 열람 값(6절), 응답의 `access_change`, 409 사유 `RESTORE_ACL_CONFLICT` · `RESTORE_ACL_UNREADABLE`.
- v1.1(2026-12-26). 바뀐 글 받기(3.4), `pending` 의 `source_format` · `warnings`, 판 목록의 `source_format`.
- v1.0.1(2026-12-20). 승인(4.1)에 `409 CONFLICT`(`APPROVAL_ACL_CONFLICT`)를 더함: 문서의 지금 열람 값이 검수 대기 판 범위보다 넓으면 접수하지 않고, 게시 직전에도 다시 봐 `skipped`. 6.3 `skipped` 뜻 · 9절 사유 목록 · 10절 할 일을 맞춤. 응답 모양은 그대로(하위 호환). 문서 작성 · 검수 정책(`#161`)이 더한 것을 적음: `pending.can_approve` · `can_reject`, 검수 사유 `manual_review`, 정책 거부 `403`(본인이 올린 판 직접 승인 등)과 판정 순서.
- v1.0(2026-12-10). 16개 전 경로(`#145` 12 + `#147` 4) 구현 · 코드 검토 `[통과]` 및 `OpenAPI_APP.json` Swagger 검증(`test_openapi_*` 87건 · `/approve 409 CONFLICT RESTORE_RACE` 정합 포함) 완료 기준으로 v1.0 승격했습니다.
- v0.6(2026-12-09). 감사 실패 시 함께 되돌림, `500` · `503` 구분, 변경점 `doc_view` 응답 밖 처리, `ROLE_REQUIRED` 감사 제외, 부서 관리자의 반려 이력 열람 판정 기준 반영. 복원 결과(6.3)를 부서 관리자 소관 문서에 엶(승인 `202` 뒤 결과를 못 보던 문제), 종류 · 요청 시각은 감사의 `job_id` 로 읽음. `unpublished` 에 종료일이 지난 `active` 판 포함. 3.1 `dept_owner` · `q` · 팩 규칙, `rejected_by` 는 이름. 승인은 대상 판 종료일 유지 · 버림 해제 · DB 원본 현행 · 소관 부서를 작업에 넣음. 5.4 가 분기 점검 검토 작업을 닫음. 7.1 등급이 B 가 아니게 되면 공개 표시 끔 · 활성 부서만 · `concept_ids` 는 야간 재태깅(백엔드 결정 2026-12-09). 7.2 `ROLLBACK_INVALID`. 7.3 등급 검사 먼저. 경고는 `202` 에도. OJT 캐시는 아직 없음.
- v0.5(2026-12-08). v2.4 청크 두 표 · 백엔드 결정(2026-12-08): 승인(4.1) · 되돌리기(6.1) · 되살리기(6.2)는 모두 파이프라인 작업 · `202`(`restore_payload.kind` 에 `approve`), 6.3 결과 조회로 끝을 봄. 급히 내리기(5.1)의 청크는 내리기 대조가 옮김. `has_chunks` 는 두 표 기준.
- v0.4(2026-12-05). 검수 대기·복원 워커와 관리자 REST 계약의 연결 범위를 표시했습니다.

- v0.3(2026-12-03): 사유 치명 개인정보 `400` 본문을 `error.issues` 목록으로(공통 규칙 v0.9 4.2).
- v0.2(2026-12-02): 소관 부서 변경을 7.1 에 더함(`dept_owner`, 감사 `doc_acl_update`, 되돌리기 포함). 검수 화면의 A급은 `ADMIN` 허용(`doc_view` `via = review_diff`), 부서 관리자만 `404`. 모든 관리자 사유에 개인정보 두 단계(`400 DATA:PII_IN_REASON:{종류}` · 가림 경고). 10절의 확인 필요 항목을 닫음.
- v0.1(2026-12-02): 처음 씀. `architecture/documents.md` v0.8 과 경계 계약, v2.2 DDL 을 API 로 옮김.
