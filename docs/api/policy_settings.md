# API 명세 — 정책 설정 (관리 기능)

- **판** v1.27 · 2026-12-31(`dev` 병합 완료)
- **적용 범위** 2경로(`GET /admin/v1/settings/policies`, `PUT /admin/v1/settings/policies/{key}`) 구현 · 검토 · Swagger 검증 및 `dev` 병합 완료(`#205` · `#207`, [APP OpenAPI](schemas/OpenAPI_APP.json)). 3절의 37개 설정 항목과 보관 분기를 넘은 감사 · 신고 · 문서 이력 분리 작업 모두 `dev` 에 반영되어 있습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - `architecture/policy_config.md`(정책 값은 설정으로, 코드로 고정하는 핵심 보호 규칙)
  - 감사 `architecture/audit.md` 2절 `policy_update`, 경계 계약(`boundary_contract.md`) 1.3
- **검토**: 서브기획(화면 4 관리자 콘솔의 설정 화면)

## 1. 개요

- **하는 일**: 누가 문서를 올리고 검수하는지, 신고를 어떻게 처리하는지, 자료를 얼마나 보관하는지처럼 회사마다 다른 값을 관리자가 보고 고칩니다.
- **재시작이 필요 없습니다.** 저장한 서버는 바로, 다른 서버는 설정 다시 읽기 주기(`SETTINGS_REFRESH_S`, 기본 5초) 안에 새 값을 씁니다.
- **받는 앱**: 서버(`rag_api`). 값은 DB `system_setting` 에 설정마다 한 행으로 저장합니다. 행이 없으면 3절의 기본값으로 동작합니다.
- **누가 쓰나**: 전사 관리자(`COMPANY_ADMIN`)와 `feature_permissions` 의 `edit_settings` 를 받은 역할(기본은 시스템 관리자, 3.2). 권한 설정 다섯(`document_permissions` · `upload_review_permissions` · `document_view_permissions` · `account_permissions` · `feature_permissions`)은 `edit_permissions` 가 있는 역할이 고치고(기본은 아무 역할에도 없어 전사 관리자만, 3.16), `roles` 는 전사 관리자만 고칩니다. 권한 설정만 고치는 역할에게는 조회에도 그 다섯과 `roles` 만 나옵니다.
- **바꿀 수 없는 것**: A급 문서 보호 같은 핵심 규칙은 설정에 없습니다. 올리기 · 검수(3.1) · 관리 화면의 일(3.2) · 문서 관리(3.14) · 문서 보기(3.15)의 권한은 넓게 적어도 저장되지만, A급 보호는 판정할 때 늘 함께 걸려 열리지 않습니다.
- **틀린 값**: 이 API 가 거절합니다. DB 도 모양 · 범위 · 빠진 항목 · 모르는 항목 · 겹친 값은 받지 않습니다(증분 `20261223_02`, 요청 한도와 답변 이력은 `20261225_01`, 점검 주기와 문서 용어는 `20261225_02`, 법령 동기화는 `20261225_03`, 올릴 수 있는 형식은 `20261226_01`, 답변 기록은 `20261226_04`, 문서 관리 권한은 `20261227_01`, 올리기 · 검수 권한은 `20261227_02`, 문서 보기는 `20261227_04`, 역할과 역할 바꾸기는 `20261227_05`, 점검하는 문서 종류는 `20261227_06`, 관리 화면의 일은 `20261227_07`, 근거의 기준과 안내 문구는 `20261227_08`, 이상 찾기는 `20261227_09`, 검색 조정과 팩 전환의 기준은 `20261227_10`, 답변의 모델은 `20261228_03`, 모델의 관문은 `20261228_05`, 학습 자료는 `20261228_06`, 퇴사자 폐기는 `20261229_01`, 야간 용어 후보는 `20261230_01`, 계정의 일 `actions` 는 `20261231_02`, 한시 열람의 한계와 계정의 새 일 셋 · `open_extra_a` 는 `20261231_04`, 규정 충돌과 `review_knowledge` · `manage_departments` · `conflict_*` 문구 · `recommend_documents_max` · `recommend_overlap_min` 은 `20261231_05`, 원본이 지워진 문서 · 이관의 자동 분류 · 사규 빌더의 한도는 `20261231_06`, 캡처는 `20261231_08`, 스캔본 읽기는 `20261231_09`, 회사 낱말과 `input_pii_policy` 의 `person_titles` · `questions` 는 `20261231_10`, 쪼개는 숫자는 `20261231_11`, `input_pii_policy` 의 `feedback` · `documents` 는 `20261231_12`).
- **DB 에 직접 접속해 고치지 않습니다.** 다른 표를 봐야 아는 잘못은 이 API 만 막습니다: 없는 부서, 없는 역할, 쓰는 사람이 있는 역할을 빼는 것, 다른 부서 A급이 열리는 역할을 `account_permissions` 에 적는 것, 직원이 있거나 꺼진 보류 부서(3.31), 없거나 관문을 지나지 않은 모델. 예를 들어 DB 에서 금지 줄의 역할을 잘못 적으면 그 금지가 조용히 풀립니다. 직접 고친 일은 감사에도 남지 않습니다.

이 API 로 고치는 설정입니다.

| 키 | 내용 | 읽는 앱 |
|---|---|---|
| `upload_review_permissions` | 올리기 · 검수 없이 게시 · 검수를 누가 어떤 문서에 하는지 | 서버 · 파이프라인 |
| `feature_permissions` | 감사 · 사전 · 신고 · Golden QA 내보내기 · 업무 팩 · 추천 질문 · 규정 충돌 · 부서 관리 · 정책 설정 · 남의 업로드 보기를 누가 어느 부서까지 하는지 | 서버 · 파이프라인 |
| `feedback_policy` | 신고 처리 순서와 Golden QA 내보내기 등급 | 서버 · 정해진 시각 작업(끝나지 않은 신고가 있는 분기를 DB 에 남김) |
| `input_pii_policy` | 입력에서 막거나 가릴 개인정보 종류, 급여를 찾을 때 더하는 직함, 질문과 신고의 개인정보를 가릴지 | 서버 · 파이프라인 |
| `ontology_policy` | 용어 추가 기본값, 부서의 변경 요청, 새 부서에 추천할 문서의 수와 하한 | 서버 |
| `retention_policy` | 지난 판 · 감사 · 신고 · 문서 이력 · 작업 결과의 보관 기간 | 파이프라인 · DB 정리 함수 |
| `request_limits` | 글자 수 · 개수 · 쪽 크기 · 본문 크기의 한도 | 서버 · 파이프라인 |
| `qa_history` | 답변에 앞 대화를 쓰는 방법 | 서버 |
| `document_review_cycle` | 문서 점검 주기와 종료 예정 안내 | 서버 · 정해진 시각 작업 |
| `document_terms` | 문서에서 나온 용어를 다시 켜는 때 | DB(문서 상태가 바뀔 때) |
| `law_sync` | 법령을 법제처와 맞출지, 더할 법과 뺄 법 | 정해진 시각 작업 · 서버(조회의 `future_known`) |
| `upload_formats` | 올릴 수 있는 문서 형식, 변환의 쪽수 · 시간 상한 | 파이프라인 · 서버(`ui/context`) |
| `answer_record` | AI 답변마다 누가 무엇을 근거로 받았는지 남길지 | 서버 · DB 정리 함수 |
| `document_permissions` | 문서 관리에서 누가 무엇을 어느 문서까지 할 수 있는지 | 서버 |
| `document_view_permissions` | 검색 · 답변 · 원문에서 누가 어느 문서를 볼 수 있는지 | 서버 · 파이프라인 |
| `roles` | 회사의 역할, A급이 열리는 부서, A급이 걸린 일 | 서버 · 파이프라인 |
| `account_permissions` | 누가 어느 역할의 계정에 무슨 일(역할 · 이용 종료일 · 되살리기 · 바로 끄기 · 겸직 · 한시 열람)을 할 수 있는지 | 서버 |
| `dept_grants` | 다른 부서를 한시로 열어 주는 가장 긴 기간 | 서버 |
| `answer_evidence` | 근거가 충분한지의 기준값과 회사가 더하는 조건 | 서버 |
| `answer_texts` | 검색 · 답변 · 원문 보기의 안내 문구와 면책 부서 | 서버 |
| `anomaly_rules` | 이상한 일을 찾는 규칙의 켜기 · 시간 · 횟수와 기록의 보관 | DB 정리 함수 · 스트리밍 |
| `search_tuning` | 몇 개를 찾아 어떻게 합치고 얼마나 보여 줄지, 동의어로 넓히기, 찾기의 최소 시간 | 서버 |
| `pack_gate` | 업무 팩을 바꿀 때 평가가 넘어야 하는 기준 셋 | 서버 · 평가를 넣는 명령 |
| `pack_gate_mode` | 기준에 못 미친 팩을 자동으로 막을지 | 서버 · 평가를 넣는 명령 |
| `candidate_extraction` | 밤마다 문서에서 용어 후보를 뽑을지, 얼마나 뽑을지 | 정해진 시각 작업 |
| `model_ranking` | 답변의 후보 차례를 정하는 모델 | 서버 |
| `model_gate` | 새 모델이 등록되려면 넘어야 하는 기준 | 관문 명령 |
| `training_data` | 검수자의 표시로 학습 자료를 만들지 | DB 정리 함수 · 자료 만들기 명령 |
| `offboarding_purge` | 퇴사한 사람의 이메일 · 사번을 문서에서 언제 지울지 | 정해진 시각 작업 |
| `document_conflicts` | 규정끼리 부딪칠 때의 기본 우선순위와, 올릴 때 부딪치는 조항을 찾을지 | 서버 · 문서 처리 워커 |
| `original_reconcile` | 저장소에서 원본이 지워진 문서를 언제 내릴지 | 문서 처리 워커(5분 대조) |
| `auto_classify` | 예전 공유 폴더에서 옮기는 문서의 종류와 부서를 짐작하는 기준, 보류할 부서와 낱말 | 이관 명령 |
| `builder_limits` | 사규 빌더가 받는 글의 길이와 개수 | 파이프라인(발행할 때 근거의 수) |
| `capture` | 캡처로 묻기를 쓸지, 그림의 크기, 오류 코드의 앞글자 | 서버 |
| `scan` | 스캔한 PDF 를 그림에서 읽을지, 쪽수와 시간의 끝 | 문서 처리 워커 · 이관 명령 · 퇴사자 폐기 |
| `question_words` | 질문을 가르는 규칙에 회사가 더하는 낱말 | 서버 |
| `index_profile` | 문서를 쪼개는 숫자. 사내 문서를 넣기 전에만 바뀜 | 파이프라인 |

업무 팩(`active_packs`)과 공개 추천 질문(`public_ojt_questions`)은 [설정 명세](settings.md)의 전용 경로로 고칩니다. 여기에 보내면 `404` 입니다.

## 2. 기능

성공 응답은 `Cache-Control: private, no-store` 입니다.

### 2.1 조회

```
GET /admin/v1/settings/policies
```

```json
{
  "items": [
    {
      "key": "retention_policy",
      "value": {"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 8, "job_result_keep_days": 90},
      "version": 3,
      "is_default": false,
      "is_valid": true,
      "applied_version": 3
    }
  ]
}
```

- 아래 1절 표의 설정을 모두 냅니다(위 예는 하나만 적음). 차례는 1절의 표와 다릅니다. **화면은 차례나 개수가 아니라 `key` 로 고릅니다.** 권한 설정만 고치는 역할에게는 여섯만 나옵니다(1절).

| 필드 | 타입 | 설명 |
|---|---|---|
| `key` | string | 설정 이름 |
| `value` | object | 지금 값. 저장한 적이 없으면 기본값. 이름이 바뀐 설정을 아직 저장하지 않았으면 옛 설정을 바꿔 읽은 값(3.1) |
| `version` | int | 저장할 때마다 1씩 오르는 판. 저장한 적이 없으면 `0`. 고칠 때 그대로 보냅니다 |
| `is_default` | bool | 저장한 적이 없어 기본값을 쓰는 중인지. 옛 설정을 바꿔 읽는 중이면 `version` 이 `0` 이어도 `false` |
| `is_valid` | bool | DB 에 저장된 값이 형식에 맞는지. `false` 면 `value` 는 이 서버가 지금 쓰는 이전 값입니다 |
| `applied_version` | int | 응답한 서버가 지금 쓰는 판. `version` 보다 작으면 아직 반영되지 않았습니다 |

- 한 설정의 저장값이 틀려도 나머지는 그대로 보입니다. 틀린 설정은 `version` 을 그대로 보내 바른 값으로 고칩니다.

### 2.2 고치기

```
PUT /admin/v1/settings/policies/{key}
```

```json
{
  "version": 3,
  "value": {"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 12, "job_result_keep_days": 90},
  "reason": "내부 감사 기준에 맞춰 감사 로그 보관을 3년으로"
}
```

| 필드 | 설명 |
|---|---|
| `version` | 조회한 판. 저장한 적이 없으면 `0`. 그 사이 다른 관리자가 바꿨으면 `409` |
| `value` | 설정 전체. **보낸 값이 통째로 저장됩니다.** 조회한 값에서 바꿀 곳만 고쳐 전부 보냅니다. 항목이 빠지면 `422` 입니다. 안 적어도 되는 것은 아래에 있습니다 |
| `reason` | 필수. `request_limits.reason_max_chars`(기본 200자) 이하. 막는 개인정보가 있으면 `400`, 연락처 등은 가려 저장합니다 |

**안 적어도 되는 항목**: 안 적으면 지금 값이 아니라 **기본값**이 됩니다. 여기 없는 항목은 모두 적습니다.

| 설정 | 안 적어도 되는 항목 |
|---|---|
| `feedback_policy` · `input_pii_policy` · `ontology_policy` · `answer_texts` | 모든 항목 |
| `document_review_cycle` | `doc_types` · `include_packs` |
| `answer_evidence` | `coverage.procedure` |
| `account_permissions` | 규칙의 `actions` |
| `roles` | 역할의 `grade_a` · `can` |
| 규칙이 있는 권한 설정 | `who.depts` · `who.users` · `doc_types` · `security_levels`(그 칸을 받는 설정만) |

응답 `200`:

```json
{
  "key": "retention_policy",
  "value": {"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 12, "job_result_keep_days": 90},
  "version": 4,
  "sync_details": {"app": "synced", "pipe": null}
}
```

- `200` 은 저장됐다는 뜻입니다. 각 앱에 반영됐는지는 `sync_details` 로 봅니다.

| 값 | 뜻 |
|---|---|
| `app: synced` | 응답한 서버가 새 값을 쓰고 있음 |
| `app: stale` | 저장은 됐지만 아직 이전 값을 씀. 다음 주기에 다시 읽습니다 |
| `pipe: synced` · `stale` | 파이프라인이 새 값을 쓰는지 여부 |
| `pipe: unreachable` | 파이프라인에 확인하지 못함. 연결되면 주기마다 스스로 다시 읽습니다 |
| `pipe: null` | 파이프라인 앱이 미리 읽어 두지 않는 설정이라 확인하지 않음. 값이 오는 설정은 아홉입니다: `upload_review_permissions` · `input_pii_policy` · `request_limits` · `upload_formats` · `document_view_permissions` · `document_permissions` · `roles` · `feature_permissions` · `builder_limits`(Swagger `PolicySyncDetails` 설명은 앞의 여섯 `upload_review_permissions` · `input_pii_policy` · `request_limits` · `upload_formats` · `document_view_permissions` · `roles` 만 적고 있습니다) |

- 문서 처리 워커는 다음 작업부터 새 값을 쓰고, 이 확인에 넣지 않습니다.
- 진행 중인 요청은 시작할 때의 값으로 끝까지 처리합니다.

## 3. 설정별 값

각 절의 첫 JSON 이 기본값입니다. 목록에는 같은 값을 두 번 넣을 수 없고, 모르는 항목은 `422` 입니다. 역할은 `roles`(3.16)에 있는 이름입니다. `COMPANY_ADMIN` 는 늘 모두 되므로 규칙에 적지 않습니다(적으면 `422`). 올리기의 금지(`deny`, 3.1)에만 적을 수 있습니다. 없는 역할도 `422` 입니다.

### 3.1 `upload_review_permissions`

문서를 올리는 일, 검수 없이 게시하는 일, 검수하는 일을 누가 어떤 문서에 할 수 있는지입니다.

```json
{
  "rules": [
    {"who": {"roles": ["ADMIN"]}, "scope": "all",
     "actions": ["upload_new", "upload_version", "change_doc_type", "approve", "reject"]},
    {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept",
     "actions": ["upload_new", "upload_version", "approve", "reject"]},
    {"who": {"roles": ["EMPLOYEE", "NEW_HIRE"]}, "scope": "own_dept",
     "doc_types": ["ojt_guide", "standard_template", "benchmark_reference"], "security_levels": ["B", "C"],
     "actions": ["upload_new", "upload_version"]}
  ],
  "deny": [
    {"who": {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "actions": ["approve"], "when": "uploaded_by_me"}
  ],
  "block_overwrite_pending_review": true
}
```

위가 기본값입니다(응답에는 생략한 칸도 채워져 나옵니다). 세 항목을 모두 적어야 합니다.

**검수는 사람마다 켜고 끕니다.** 올린 파일의 형식은 보지 않습니다.

| 누구의 검수 | 켜기 | 끄기 |
|---|---|---|
| 전사 관리자 | `deny` 에 `{"who": {"roles": ["COMPANY_ADMIN"]}, "actions": ["publish_new", "publish_version"], "when": "uploaded_by_me"}` 를 더함 | 그 줄을 뺌(기본) |
| 그 밖의 사람 | 그 사람의 규칙에서 `publish_new` · `publish_version` 을 뺌(기본) | 그 사람의 규칙에 `publish_new` · `publish_version` 을 더함 |

**기본값의 뜻**: 전사 관리자(`COMPANY_ADMIN`, 규칙에 적지 않음)가 올린 문서만 바로 게시됩니다. 나머지는 시스템 관리자까지 모두 검수를 기다리고, 자기가 올린 것은 자기가 승인하지 못합니다. 시스템 관리자가 올린 문서는 소관 부서의 부서 관리자, 다른 시스템 관리자, 전사 관리자가 승인합니다. **처음 설치하면 전사 관리자부터 정합니다.** 시스템 관리자 한 명뿐이면 올린 문서를 승인할 사람이 없습니다.

| 항목 | 뜻 |
|---|---|
| `rules` | 할 수 있는 일의 목록. 하나라도 맞으면 됩니다. `who` · `scope` · `doc_types` · `security_levels` 는 `document_permissions`(3.14)와 같습니다. 목록을 비우면 아무도 올리지도 검수하지도 못합니다 |
| `deny` | 금지. **맞는 규칙이 있어도 막습니다.** `who`(전사 관리자 `COMPANY_ADMIN` 도 적을 수 있음), `actions`(`publish_new` · `publish_version` · `approve` · `reject`), `when` 을 적습니다. 바로 게시를 금지하면 올리기가 막히는 것이 아니라 검수를 기다립니다. `when` 은 `uploaded_by_me`(자기가 올린 판일 때) 하나입니다 |
| `block_overwrite_pending_review` | `true` 면 검수를 기다리는 판이 있는 문서에 또 올릴 때 `409`(검수 없이 게시되는 올리기는 제외) |

| 행위 | 하는 일 |
|---|---|
| `upload_new` · `upload_version` | 새 문서 올리기 · 있는 문서의 새 판 올리기 |
| `change_doc_type` | 새 판을 올리며 문서 종류 바꾸기 |
| `publish_new` · `publish_version` | 올린 새 문서 · 새 판을 검수 없이 게시 |
| `approve` · `reject` | 승인 · 반려. 하나라도 할 수 있으면 그 문서의 변경점을 봅니다 |

- **`publish_new` 는 `upload_new` 와, `publish_version` · `change_doc_type` 은 `upload_version` 과 같은 규칙에 적습니다.** 빠지면 `422` 입니다. 서버가 대신 채우면 적지 않은 올리기 권한이 열리기 때문입니다.
- 새 판은 문서의 **지금** 종류 · 등급과 **새** 종류 · 등급이 모두 맞아야 합니다. 검수 없이 게시되는지도 같습니다. 예: OJT 만 바로 게시하는 회사에서 사규를 OJT 로 바꿔 올리면 검수를 기다립니다.
- 검수도 문서의 지금 값과 대기 판의 값을 둘 다 봅니다. 할 수 없는 검수는 검수 대기 목록에도 나오지 않습니다.
- **설정과 상관없이 검수를 기다리는 것 둘**: 번호나 급여 같은 개인정보가 하나라도 걸린 문서, 그림에서 읽은 글자가 든 문서입니다. 어느 종류가 걸렸는지는 보지 않습니다. 전사 관리자가 올려도 같습니다([업로드](ingestion_uploads.md) 4.3 · 4.4).
- 주 부서가 없는 계정에는 `own_dept` 규칙이 듣지 않습니다. 올리기는 `403`, 검수는 3.14 의 `503` 입니다.
- 검수 규칙을 모두 빼면 검수 대기 판을 처리할 사람이 없어집니다. 이 설정은 `edit_permissions` 가 있는 사람과 전사 관리자가 언제나 되돌릴 수 있습니다.

**회사 예**(기본값에서 바뀌는 규칙만)

| 회사 | 바꾸는 규칙 |
|---|---|
| 검수를 법무팀 직원에게 | 부서 관리자의 규칙에서 `approve` · `reject` 를 빼고 `{"who": {"roles": ["EMPLOYEE"], "depts": ["LGL"]}, "scope": "all", "actions": ["approve", "reject"]}` 를 더함 |
| 서식 · OJT 는 검수 없이 | `{"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "scope": "own_dept", "doc_types": ["ojt_guide", "standard_template"], "security_levels": ["B", "C"], "actions": ["upload_new", "upload_version", "publish_new", "publish_version"]}` 를 더함 |
| 부서 관리자는 자기 부서 B · C급을 검수 없이 | `{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "security_levels": ["B", "C"], "actions": ["upload_new", "upload_version", "publish_new", "publish_version"]}` 를 더함 |
| 시스템 관리자도 검수 없이 | `{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["upload_new", "upload_version", "publish_new", "publish_version"]}` 를 더함 |
| 정한 사람만 검수 | 지금의 `approve` · `reject` 를 모두 빼고 `{"who": {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"], "users": ["<계정 ID>"]}, "scope": ["FIN", "LGL"], "actions": ["approve", "reject"]}` 를 더함 |

**화면이 읽는 칸**: `GET /api/v1/ui/context` 의 `workflow_capabilities.upload_rules`. 이 사람에게 맞는 올리기 규칙만 옵니다.

```json
{"upload_rules": [
  {"actions": ["upload_new", "upload_version"], "dept_owners": ["*"], "doc_types": ["ojt_guide"], "security_levels": ["B", "C"]},
  {"actions": ["upload_new", "upload_version", "publish_new", "publish_version"], "dept_owners": ["HR"], "doc_types": ["official_policy"], "security_levels": ["B", "C"]}
]}
```

- 새 문서는 고른 소관 부서 · 종류 · 등급이 `upload_new` 가 든 줄 가운데 하나에 맞으면 올릴 수 있습니다. `dept_owners` 의 `*` 는 모든 부서입니다.
- 새 판은 `upload_version` 을 문서의 지금 값과 새 값에 각각 견줍니다. 종류가 바뀌면 `change_doc_type` 도 같은 법으로 견줍니다. 저마다 어느 줄에든 맞으면 됩니다.
- 검수 없이 게시되는지는 `publish_new` · `publish_version` 으로 같은 법으로 봅니다.
- 같은 자리의 `allowed_doc_types` · `allowed_security_levels` · `allowed_modes` · `own_dept_only` · `always_requires_review` · `auto_publish_doc_types` 는 규칙들을 합친 값입니다. 규칙이 여럿이면 될 것처럼 보이는 조합이 섞일 수 있고, 그때는 접수가 `403` 으로 막습니다. 전사 관리자의 검수를 켜면 `always_requires_review` 가 `true` 이고 `upload_rules` 의 `actions` 에서 `publish_*` 가 빠집니다.

**규칙을 넓히기 전에 알아 둘 것**

| 여는 것 | 따라 열리는 것 |
|---|---|
| `approve` 나 `reject` | 맡은 문서 가운데 **볼 수 있는 문서**의 대기 판과 지금 판의 본문(변경점). 볼 수 없는 문서는 `404` 입니다. `review_a` 를 받은 역할만 볼 수 없는 문서도 검수합니다(3.16, 기본은 아무 역할에도 없음). 변경점을 열 때마다 감사에 `doc_view` 한 줄이 남습니다 |
| `upload_new` 를 `scope: "all"` 로 | 다른 부서 이름으로 새 문서를 만들 수 있습니다. 등급에 `D` 를 넣고 `publish_new` 까지 주면 검수 없이 회사 밖에 공개됩니다 |
| `publish_version` | 검수 없이 지금 판이 바뀌고, 그 문서에 남이 올려 둔 검수 대기 판이 반려로 바뀝니다 |
| `publish_version` | 검수 없이 게시할지는 **올릴 때** 정하고, 바로 게시할 판이면 **게시하기 바로 전에 그때의 설정 · 올린 사람의 역할과 부서 · 문서의 종류와 등급으로 한 번 더** 봅니다. 한 번이라도 검수 대상이면 검수 대기입니다(접수 뒤에 설정을 켜면 그 판부터 검수로 감. 설정을 끈 것은 이미 검수로 간 판을 바꾸지 않음). 또 접수 때의 올린 사람의 역할, 새 판이면 그때 문서의 종류와 등급이 바뀌었거나 남아 있지 않으면, 바뀐 역할도 바로 게시할 수 있어도 검수 대기입니다. 예: OJT 새 판이 기다리는 동안 그 문서가 사규가 되면, 누가 올렸든 검수 대기로 가고 문서는 사규 그대로입니다. 소관 부서가 바뀌었거나 열람 범위가 넓어졌으면 지금처럼 게시하지 않습니다 |
| `block_overwrite_pending_review: false` | 새 판을 올릴 수 있는 사람이 남의 검수 대기 판을 밀어냅니다. 반려 권한이 없어도 됩니다 |
| `publish_*` 를 주고 `deny` 에는 `approve` 만 | 검수 없이 게시할 수 있는 사람에게는 자기 승인 금지가 뜻이 없습니다. 검수를 켜려면 `publish_*` 를 빼거나 `deny` 에 `publish_*` 를 적습니다 |
| 전사 관리자의 검수만 켜기 | 전사 관리자는 자기가 올린 것을 스스로 승인할 수 있습니다. 다른 사람이 보게 하려면 같은 `deny` 줄에 `approve` 도 적습니다 |
| 문서 관리의 `change_owner`(3.14) | 문서를 자기 부서로 옮기면 `own_dept` 로 받은 올리기 · 게시 · 검수가 그 문서에도 열립니다 |
| 문서 관리의 `update_acl`(3.14) | 열람 부서에 자기 부서를 넣으면 그 문서의 새 판도 올릴 수 있습니다 |

**이 설정으로 할 수 없는 것**

| 원하는 것 | 대신 |
|---|---|
| 변환 경고가 난 것만 검수 | 없음. 개인정보가 걸린 것과 그림에서 읽은 글자가 든 것은 이 설정과 상관없이 늘 검수합니다 |
| "재무팀만 빼고 모두" | 나머지 부서를 적습니다 |
| 파일 형식마다 검수를 다르게 | 없음. 검수는 올린 사람을 보고 켜고 끕니다 |
| 사규 빌더로 만든 것만 검수 | 없음. 빌더의 발행도 올린 사람의 규칙을 따릅니다 |

**이름이 바뀐 설정입니다.** 앞 판의 이름은 `document_workflow_policy` 입니다.

- 앞 판에서 저장해 둔 회사는 이 설정을 처음 저장하기 전까지 옛 설정이 그대로 듣습니다. 조회하면 `value` 는 옛 설정을 이 모양으로 바꾼 값이고 `version` 은 `0`, `is_default` 는 `false` 입니다.
- 옛 이름으로 저장하면 `409`(`SETTING_MOVED`)입니다. 앞 판에서 내려받은 설정 묶음을 그대로 넣어도 같습니다. 이 설정을 조회해 고칩니다.
- **배포**: 서버 · 접수 앱 · 문서 처리 워커를 모두 이 설정을 아는 판으로 바꾼 뒤에 저장합니다. `sync_details` 는 워커를 확인하지 않으므로 워커는 배포 상태로 봅니다.
- **되돌리기**: 이 설정을 한 번이라도 저장한 뒤 앞 판으로 되돌리면 옛 설정의 값으로 돌아가고, 그 뒤에 좁힌 것이 풀립니다. 되돌린 동안 옛 설정을 고쳤다면 이 판을 다시 올린 뒤 여기에 옮겨 적습니다. 옮기지 않으면 되돌리기 전의 규칙이 다시 듣습니다. 옮길 것이 남았으면 서버가 뜰 때 운영 로그에 `settings.moved_key_changed_later` 가 남습니다.

### 3.2 `feature_permissions`

관리 화면의 일을 누가, 어느 부서까지 하는지입니다. 문서 관리 · 올리기와 검수 · 문서 보기 · 역할 바꾸기는 각자의 설정이 있습니다(3.1 · 3.14 · 3.15 · 3.17).

```json
{"rules": [
  {"who": {"roles": ["ADMIN"]}, "scope": "all",
   "actions": ["view_audit", "edit_dictionary", "review_feedback", "export_golden", "manage_packs", "edit_dept_questions", "edit_public_questions", "review_knowledge", "manage_departments", "edit_settings", "view_uploads"]},
  {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["review_feedback", "edit_dept_questions", "review_knowledge"]}]}
```

| `actions` 의 값 | 하는 일 | 부서로 나눌 수 있나 |
|---|---|---|
| `view_audit` | [감사 로그](audit_logs.md) 조회 · CSV | 아니요 |
| `edit_dictionary` | [용어 사전](ontology_concepts.md) 편집, [사전 후보 검수](ontology_candidates.md), [지식 관계](ontology_relations.md) 거두기와 되살리기, 관계 종류, [사전에 없는 용어](ontology_concepts.md) 보기 | 아니요 |
| `review_feedback` | [신고](feedback.md) 목록 · 상세 · 처리. 부서는 신고가 인용한 문서의 소관 부서 | 예 |
| `export_golden` | [Golden QA 후보 내보내기](feedback.md). 전사 신고를 내보냅니다 | 아니요 |
| `manage_packs` | [업무 팩](settings.md) 보기 · 전환 | 아니요 |
| `edit_dept_questions` | [부서 추천 질문](settings.md) 고치기 | 예 |
| `edit_public_questions` | [공개 추천 질문](settings.md) 고치기 | 아니요 |
| `review_knowledge` | [규정 충돌](conflicts.md) 쌍의 등록 · 고치기 · 확인 · 거두기와 충돌 후보에 답하기, 부서에 추천한 문서와 바뀐 법의 [할 일](review_tasks.md)(4절)을 보고 답하기. 부서는 문서의 지금 소관 부서. **추천을 승인하려면** 문서 관리의 `update_acl`(3.14)도 있어야 합니다 | 예 |
| `manage_departments` | [부서와 임시 조직](departments.md)을 보고 만들고 고치고 끄기 | 아니요 |
| `edit_settings` | 정책 설정(이 문서) 보기 · 고치기. 권한 설정 다섯은 `roles` 의 `edit_permissions`(3.16), `roles` 는 전사 관리자만이라 이 일로는 안 됨 | 아니요 |
| `view_uploads` | 남이 올린 [업로드 작업](ingestion_uploads.md)의 처리 여부와 장애 보기. 문서 번호 · 판 · 경고 · 반려 사유는 **그 문서를 볼 수 있을 때만** 나오고 못 보면 가림(시스템 관리자도 같음). 자기가 올린 것은 이 일 없이 봄. 부서는 올린 문서의 소관 부서(소관을 알 수 없는 작업은 부서로 받은 사람에게 안 보임) | 예 |

- `who` 와 `scope`(`all` · `own_dept` · 부서 목록)는 다른 권한 설정과 같습니다. 부서로 나눌 수 없는 일은 `all` 이 아니면 `422` 입니다.
- 여러 줄이 맞으면 합칩니다. 규칙이 0줄이면 전사 관리자만 합니다. 전사 관리자(`COMPANY_ADMIN`)는 적지 않아도 모두 합니다.
- **열어도 못 보는 문서의 것은 가립니다.** 시스템 관리자가 아닌 사람이 `view_audit` 를 받으면 감사 상세의 문서 번호 · 사유 · 앞뒤 값이 가려지고, `edit_dictionary` 를 받으면 볼 수 있는 용어와 관계만 보고 고칩니다. `review_knowledge` 는 두 문서를 모두 볼 수 있는 쌍과 후보에만 듣고, 이것은 시스템 관리자도 같습니다.
- **이미 이 설정을 저장한 회사**에는 새로 생긴 일이 들어 있지 않습니다. `review_knowledge` 를 줄 때까지 규정 충돌과 부서 추천 · 바뀐 법의 할 일은, `manage_departments` 를 줄 때까지 부서 관리는 전사 관리자만 합니다. 후보는 그동안에도 쌓이므로, 규칙에 더하거나 `document_conflicts.on_upload`(3.29)를 `off` 로 둡니다.
- `review_feedback` 을 낮은 역할에 `all` 로 열면, 그 사람이 못 보는 B급을 인용한 답변 글이 보일 수 있습니다. 가리려면 `document_view_permissions.hide_answers_citing_levels`(3.15)에 `B` 를 더합니다.
- **화면이 읽는 칸**: 메뉴는 `GET /api/v1/ui/context` 의 `workflow_capabilities.features`(이 사람이 할 수 있는 일의 목록)로 그립니다. 할 일 목록의 메뉴는 `workflow_capabilities.can_open_review_tasks` 입니다([할 일 목록](review_tasks.md)).
- **옛 이름**: `admin_features` 로 저장된 값은 이 설정을 처음 저장할 때까지 바꿔 읽고, 그 이름으로 저장하면 `409 SETTING_MOVED` 입니다. 옛 설정에 없던 일(`manage_packs` · `edit_dept_questions` · `edit_public_questions` · `review_knowledge` · `manage_departments` · `edit_settings` · `view_uploads`)은 기본값으로 더합니다.
- `edit_settings` · `view_uploads` 는 앞에서 시스템 관리자로 정해 두던 일을 회사 설정으로 옮긴 것입니다(12-30 사용자: 흐름 코드는 역할 이름을 모름). `edit_settings` 의 기본값은 전과 같습니다. **`view_uploads` 는 좁아졌습니다**: 시스템 관리자는 전처럼 모든 업로드의 처리 여부와 장애를 보지만, 못 보는 문서의 문서 번호 · 판 · 경고 · 반려 사유는 가려집니다. 그 칸이 나가면 못 보는 문서가 있다는 것과 내용의 단서가 드러나기 때문입니다(12-30 사용자: "IT팀은 처리 여부, 장애 여부가 중요한 거지").

예: "감사 담당" 역할에 감사 조회를, 재무팀장에게 재무 · 구매 두 부서의 신고를 맡기려면 이렇게 더합니다.

```json
{"who": {"roles": ["AUDIT_LEAD"]}, "scope": "all", "actions": ["view_audit"]},
{"who": {"roles": ["DEPT_MANAGER"], "depts": ["FIN"]}, "scope": ["FIN", "PUR"], "actions": ["review_feedback"]}
```

### 3.3 `feedback_policy`

```json
{
  "transitions": {"open": ["in_review", "resolved", "dismissed"], "in_review": ["resolved", "dismissed"]},
  "final_states": ["resolved", "dismissed"],
  "golden_export_levels": ["C", "D"]
}
```

| 항목 | 뜻 |
|---|---|
| `transitions` | 신고 상태를 어디로 바꿀 수 있는지. `open` 은 꼭 있어야 하고, 갈 곳은 이 표나 `final_states` 에 있는 상태여야 합니다 |
| `final_states` | 끝난 상태. 여기서는 더 바꿀 수 없으므로 `transitions` 에 넣지 않습니다 |
| `golden_export_levels` | 내보낼 수 있는 근거의 등급. `C` · `D` 중 하나 이상 |

- 끝난 상태를 바꾸면 이미 끝낸 신고가 다시 "끝나지 않음"이 될 수 있습니다. 그런 신고가 있는 분기는 보관 기간이 지나도 DB 에 남습니다(3.6).

예: 검토를 꼭 거치게 하려면 `open` 에서 `in_review` 로만 갈 수 있게 합니다.

```json
{
  "transitions": {"open": ["in_review"], "in_review": ["resolved", "dismissed"]},
  "final_states": ["resolved", "dismissed"],
  "golden_export_levels": ["C", "D"]
}
```

### 3.4 `input_pii_policy`

```json
{
  "block_types": ["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number"],
  "mask_types": ["phone_number", "salary"]
}
```

| 칸 | 뜻 | 값 | 기본값 | 언제부터 |
|---|---|---|---|---|
| `block_types` | 들어 있으면 입력을 거절할 종류 | 아래 일곱 종류 | 위 예의 다섯 | 다음 요청 |
| `mask_types` | 가려서 저장할 종류 | 아래 일곱 종류 | `phone_number` · `salary` | 다음 요청 |
| `person_titles` | 특정 사람의 급여를 찾을 때 기본 직함에 더하는 회사의 직함. 예: `매니저` | 50개까지, 각각 2 ~ 40자, 겹치지 않게 | 빈 목록 | 새로 처리하는 글. 저장된 글은 다시 보지 않음 |
| `questions` | 질문 · 앞 대화와 캡처에서 읽은 글의 개인정보를 가릴지 | `off`(쓰인 그대로) · `mask`(가림) | `off` | 다음 요청 |
| `feedback` | 신고에 적은 질문 · 답변 · 의견의 개인정보를 볼지 | `off`(쓰인 그대로 저장) · `protect`(막을 종류면 `400`, 나머지는 가림) | `off` | 다음 요청 |
| `documents` | 문서에서 개인정보가 걸렸을 때 하는 일 | `review`(가리지 않고 검수로) 하나 | `review` | 새로 처리하는 문서 |
| `document_score` | 문서의 번호를 몇 점부터 걸린 것으로 볼지 | 0.01 ~ 0.4 | 0.05 | 새로 처리하는 문서 |
| `hide_score` | 저절로 가리거나 막는 곳(사유 · 켰을 때의 질문과 신고 · 내보내기 · LLM 에 보내는 글)의 번호를 몇 점부터 볼지 | 0.05 ~ 0.4 | 0.4 | 다음 요청 |
| `salary_check_score` | 문서의 금액을 몇 점부터 "급여인지 확인 필요"로 볼지 | 0.01 ~ 0.3 | 0.3 | 새로 처리하는 문서 |
| `salary_person_score` | 몇 점부터 특정 사람의 급여로 볼지. 저절로 가리는 곳은 이것만 가리고, 문서는 승인할 때 사유를 물음 | 0.3 ~ 0.7 | 0.7 | 다음 요청, 새로 처리하는 문서 |

- **점수는 낮추기만 됩니다.** 규칙마다 정한 값이지 잰 확률이 아닙니다. 올리면 찾지 않는 것과 같아져 받지 않습니다(`422`). 낮추면 더 넓게 걸립니다.
- **`block_types` · `mask_types` 말고는 기본값이면 조회한 값에 나오지 않습니다.** 없으면 기본값으로 봅니다. 뺀 채로 저장하면 기본값이 됩니다.
- `block_types` · `mask_types` 는 관리 사유와 신고의 처리 메모, 업로드 사유에 늘 듣습니다. 신고 글에는 `feedback` 이 `protect` 일 때만 듣습니다.
- 일곱 종류를 빠짐없이 둘 중 한쪽에만 넣어야 합니다.
- **가린 자리는 글자마다 `●` 입니다.** 빈칸 · 줄바꿈 · `|` · `-` 는 그대로입니다. 사유 · 질문 · 신고 · 내보내기 · 반려한 판이 모두 같습니다.
- **문서에는 `block_types` 가 듣지 않습니다**(본문도 머리말의 글 칸도). 어느 종류든 하나라도 걸리면 가리지 않고 검수로 갑니다(`documents`). 찾는 것을 끄는 값은 없습니다. 법령과 팩은 찾지 않습니다.
- `person_titles` 는 더하기만 합니다. 기본 직함(`과장` · `팀장` 등)을 빼는 칸은 없습니다. 글자 그대로 보고, 더 긴 말의 앞부분은 직함으로 보지 않습니다(`프로` 를 더해도 `프로그램` 은 아님). 표에 직함 이름의 칸이 둘 이상이면 급여 기준표로 보므로, 더한 직함 때문에 특정 사람의 급여로 찾던 표가 기준표로 바뀔 수 있습니다. 기준표는 사람이 없으면 걸리지 않습니다.
- `questions` 가 `mask` 면 문서 검색 · 이전 자료 검색 · AI 답변이 `●` 로 가린 글로 찾고 답하며, 막을 종류가 든 앞 대화는 뺍니다. 거부하지는 않습니다. **`off` 이고 외부 LLM 을 쓰면 질문과 앞 대화의 번호가 전송 정책이 허락한 만큼 그대로 나갑니다.** Golden QA 내보내기의 질문은 이 값과 상관없이 늘 가립니다([신고](feedback.md) 6절).
- **되돌려 옛 앱을 띄우려면** 먼저 `block_types` · `mask_types` 말고는 모두 기본값으로 저장합니다. 옛 앱은 이 칸이 적힌 값을 모르는 값으로 보고 시작하지 않습니다.
- 문맥을 보는 탐지 모델과 개인정보 모니터링은 아직 없습니다. 지금은 글의 모양으로만 찾습니다.
- 기본으로 막는 다섯 종류는 막는 쪽에서 뺄 수 없습니다. 그래서 바꿀 수 있는 것은 연락처와 급여를 막는 쪽으로 옮기는 것입니다.

예: 연락처도 막습니다.

```json
{
  "block_types": ["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number", "phone_number"],
  "mask_types": ["salary"]
}
```

### 3.5 `ontology_policy`

```json
{
  "create_defaults": {"term_type": "jargon", "security_level": "C"},
  "change_requests": {"enabled": true, "roles": ["DEPT_MANAGER"]},
  "recommend_documents_max": 20,
  "recommend_overlap_min": 0.3
}
```

| 항목 | 뜻 |
|---|---|
| `create_defaults.term_type` | 용어를 추가할 때 종류를 보내지 않으면 쓰는 값. `policy` · `form` · `process` · `jargon` |
| `create_defaults.security_level` | 등급을 보내지 않으면 쓰는 값. `C` · `D` |
| `change_requests.enabled` | [부서의 사전 변경 요청](ontology_requests.md)을 받을지. `false` 면 그 경로가 `404` |
| `change_requests.roles` | 변경을 요청할 수 있는 역할 |
| `recommend_documents_max` | [부서](departments.md)의 목적과 핵심 용어에 맞는 문서를 많아야 몇 개 추천할지. 0 ~ 200, `0` 이면 추천하지 않음. 원문이 없어 백엔드가 정한 값입니다 |
| `recommend_overlap_min` | **목적의 글로 찾은** 문서가 얼마나 맞아야 추천할지. 0 초과 1 이하. 문서의 한 조각이 목적에 적은 낱말을 이 몫 이상 담아야 합니다. 드문 낱말일수록 무겁게 칩니다. `1` 이면 모든 낱말을 담은 조각이 있어야 해 거의 추천하지 않습니다. 핵심 용어로 맞은 문서에는 듣지 않습니다. 원문이 없어 재서 정한 값입니다(아래) |

- 바꾼 값은 다음에 부서를 만들거나 목적 · 핵심 용어를 바꿀 때부터 듣습니다. 이미 연 추천은 그대로입니다.
- **`recommend_overlap_min` 을 정할 때**: 시연 문서 56건과 지어낸 목적 열 개로 잰 값입니다. 맞는 문서 24건은 결과를 보기 전에 제목으로 골랐습니다. 회사의 문서로 재면 다를 수 있습니다.

| 값 | 추천한 문서 | 그 가운데 맞은 것 |
|---|---|---|
| 하한 없음 | 200건 | 19건(10%) |
| 0.25 | 74건 | 16건(22%) |
| **0.3**(기본) | 55건 | 13건(24%) |
| 0.4 | 31건 | 11건(35%) |
| 0.5 | 23건 | 10건(43%) |

### 3.6 `retention_policy`

```json
{
  "chunk_keep_versions": 5,
  "chunk_keep_years": 3,
  "audit_db_keep_quarters": 4,
  "job_result_keep_days": 90
}
```

| 항목 | 범위 | 뜻 |
|---|---|---|
| `chunk_keep_versions` | 1 ~ 50 | 현행 판 말고 최근 몇 판의 조각을 DB 에 남길지 |
| `chunk_keep_years` | 1 ~ 10 | 최근 몇 년 안의 판 조각을 남길지. 위 조건과 둘 중 하나만 맞아도 남습니다 |
| `audit_db_keep_quarters` | 2 ~ 20 | 감사 로그 · 신고 · 문서 이력을 DB 에 둘 지난 분기의 수. 이번 분기는 세지 않습니다. 넘은 분기의 감사 로그와 신고는 장기 보관(3년)으로 옮기고, 문서 이력은 옮기지 않고 떼기만 합니다(아래) |
| `job_result_keep_days` | 7 ~ 365 | 업로드 작업 결과를 며칠 동안 조회할 수 있게 둘지 |

- 네 항목 모두 정수로 보냅니다. 하나라도 빠지면 `422` 입니다. 빠진 항목이 기본값으로 바뀌어 자료를 더 많이 지우는 일을 막기 위해서입니다.
- **줄이기 전에 알아야 할 것**: 줄인 값은 다음 새벽 03:00 정리부터 듣습니다. 뒤에 값을 다시 늘려도 이미 지우거나 옮긴 자료는 DB 로 돌아오지 않습니다. 화면에서는 저장하기 전에 확인을 받습니다.

| 줄이는 칸 | 다음 새벽 03:00 에 일어나는 일 | 되돌릴 수 있나 |
|---|---|---|
| `audit_db_keep_quarters` | 넘은 분기의 감사 로그와 신고를 **DB 에서 떼어 장기 보관 파일(Parquet)로 옮깁니다.** 감사 조회 · 신고 검수 · Golden QA 내보내기에서 사라집니다. 문서 이력도 DB 에서 떼어집니다 | 화면으로는 되돌릴 수 없습니다. 감사와 신고의 파일은 장기 보관에, 문서 이력은 레이크에 남습니다 |
| `chunk_keep_versions` · `chunk_keep_years` | 범위 밖 지난 판의 조각을 DB 에서 지웁니다. 이전 자료 검색은 그 판을 원문 글자로만 찾습니다 | 원문과 보관본은 남습니다. 그 판을 되돌리거나 되살릴 때 보관본에서 다시 넣습니다 |
| `job_result_keep_days` | 그보다 오래된 업로드 · 복원 작업의 결과를 지웁니다. 진행 상태 조회가 `404` 가 됩니다 | 되돌릴 수 없습니다 |

- 예: 분기를 4에서 2로 줄이면, 다음 새벽에 이번 분기와 바로 앞 두 분기만 남고 그보다 오래된 감사와 신고가 화면에서 사라집니다.
- **문서 이력**(`doc_lineage_event`)도 같은 분기 수를 씁니다(04 ERD v2.5 428줄 "1년 경과 감사·리니지 파티션 정리"). 스트리밍이 리니지 레이크에 이미 실어 둔 것이라 새로 옮기지 않습니다. 작업 `detach_lineage_quarters` 가 그 분기의 줄이 모두 레이크에 있는 것을 번호로 확인한 뒤에만 떼고, 하나라도 없으면 떼지 않고 실패로 알립니다. **스트리밍을 켜지 않은 회사에서는 확인할 곳이 없어 떼지 않습니다.** 이력은 화면에 나오지 않습니다.
- 분기를 옮기는 작업(`archive_quarters`)은 올린 파일을 다시 읽어 DB 와 같은 것을 확인한 뒤에만 뗍니다.
- 장기 보관 저장소를 정하지 않은 회사에서는 옮기지 않고 작업이 실패로 남습니다.
- 처리가 끝나지 않은 신고가 있는 분기는 신고를 떼지 않고 남깁니다(경계 계약 4.11). 그 분기의 감사 로그는 옮깁니다.

### 3.7 `request_limits`

글자 수, 개수, 한 번에 받는 양, 요청 본문의 크기입니다. 저장하면 다음 요청부터 씁니다.

```json
{
  "max_body_bytes": 65536, "upload_max_bytes": 10485760,
  "search_query_max_chars": 200, "search_dept_filter_max_items": 10, "search_limit_default": 10, "search_limit_max": 30,
  "archive_limit_default": 20, "archive_limit_max": 50,
  "qa_question_max_chars": 500, "qa_previous_query_max_chars": 500, "qa_history_max_turns": 6, "qa_history_item_max_chars": 500, "qa_doc_ids_max_items": 10,
  "feedback_answer_max_chars": 8000, "feedback_comment_max_chars": 1000, "feedback_cited_chunk_ids_max_items": 20,
  "feedback_review_limit_default": 50, "feedback_review_limit_max": 200,
  "ojt_dept_questions_max": 10, "ojt_public_questions_min": 3, "ojt_public_questions_max": 5, "ojt_question_max_chars": 500,
  "reason_max_chars": 200,
  "audit_limit_default": 100, "audit_limit_max": 500, "audit_range_max_days": 366, "audit_export_max_rows": 100000,
  "concept_term_max_chars": 128, "concept_synonyms_max_items": 50, "concept_description_max_chars": 2000,
  "concept_query_max_chars": 100, "concept_candidate_limit_default": 50, "concept_candidate_limit_max": 200,
  "document_query_max_chars": 100
}
```

- `concept_description_max_chars` 는 용어의 설명만이 아니라 관계 종류의 설명과 부서의 목적에도 듣습니다. `concept_candidate_limit_*` 은 사전 후보 · 규정 충돌 · 지식 관계 · 할 일 · 사전에 없는 용어 목록이 함께 씁니다.
- **34칸을 모두 정수로 보냅니다.** 하나라도 빠지거나 모르는 칸이 있으면 `422` 입니다.
- 넣을 수 있는 값은 아래 다섯 말고는 1 ~ 999,999,999 입니다.

| 칸 | 범위 | 까닭 |
|---|---|---|
| `max_body_bytes`(JSON 요청 본문) | 16,384 ~ 1,048,576 | 서버가 본문을 메모리에 다 올립니다. 하한은 이 설정을 고치는 요청이 막히지 않는 크기입니다 |
| `upload_max_bytes`(업로드 본문) | 1 ~ 20,971,520 | 같음 |
| `ojt_public_questions_min` · `ojt_public_questions_max` | 0 ~ 999,999,999 | 공개 추천 질문을 두지 않는 회사 |
| `audit_range_max_days` | 1 ~ 3,652,059 | 달력 전체 |
| `concept_term_max_chars` | 1 ~ 128 | DB 열의 폭 |

**함께 맞아야 하는 칸**: 앞의 값이 뒤의 값보다 크면 `422` 입니다. 어긴 짝은 `error.message` 에 모두 나오고 `error.field` 는 `value` 입니다.

| 앞 | 뒤 | 어기면 생기는 일 |
|---|---|---|
| `search_limit_default` · `archive_limit_default` · `feedback_review_limit_default` · `audit_limit_default` · `concept_candidate_limit_default` | 같은 이름의 `_max` | 쪽 크기를 적지 않은 요청이 스스로 거부됨 |
| `ojt_public_questions_min` | `ojt_public_questions_max` | 어떤 목록도 저장할 수 없음 |
| `ojt_question_max_chars` | `qa_question_max_chars` | 추천 질문을 눌렀을 때 질문이 거부됨 |
| `qa_question_max_chars` | `qa_previous_query_max_chars`, `qa_history_item_max_chars` | 긴 질문의 다음 질문이 거부됨. 질문 길이를 올릴 때는 셋을 함께 올립니다 |

- **글자 한도와 본문 한도**: 한글은 한 글자가 3바이트입니다. 신고 답변 8,000자는 약 24 KB 라, `max_body_bytes` 를 16,384 로 줄이면 글자 수 안의 신고도 `413` 이 됩니다. 저장할 때 막지 않으므로 함께 봅니다.
- **웹 앞단**: 앞단 서버에도 본문 크기 제한이 따로 있습니다. 이 값을 올려도 앞단이 더 작으면 앞단에서 거부됩니다. 올릴 때는 인프라에 함께 요청합니다.
- **화면의 입력칸**: 화면은 지금 한도를 `GET /api/v1/ui/context` 의 `request_limits` 에서 읽습니다. 화면이 쓰는 14칸만 있습니다: `search_query_max_chars` · `qa_question_max_chars` · `feedback_comment_max_chars` · `ojt_question_max_chars` · `ojt_dept_questions_max` · `ojt_public_questions_min` · `ojt_public_questions_max` · `reason_max_chars` · `document_query_max_chars` · `concept_query_max_chars` · `concept_term_max_chars` · `concept_synonyms_max_items` · `concept_description_max_chars` · `upload_max_bytes`.
- Swagger 에는 기본값과 "회사 설정에 따라 다름"이 적혀 있습니다. 실제 검사는 저장된 값으로 합니다.
- 문서 ID · 판 번호 · 부서 코드 · 다음 쪽 표시(`cursor`)의 길이와 문서 종류의 개수는 형식이라 바꿀 수 없습니다.
- 이미 저장된 자료는 한도를 줄여도 그대로입니다. 새 요청에만 적용됩니다.

### 3.8 `qa_history`

이어지는 질문에 앞 대화를 어떻게 쓸지입니다.

```json
{"prompt_turns": 4, "include_assistant": true, "rewrite_mode": "always"}
```

| 항목 | 값 | 뜻 |
|---|---|---|
| `prompt_turns` | 0 ~ 999,999,999 | 답변을 만들 때 넣는 앞 대화의 턴 수. `0` 이면 넣지 않습니다. 화면이 보낼 수 있는 턴 수는 `request_limits.qa_history_max_turns` 입니다 |
| `include_assistant` | `true` · `false` | 앞 답변도 넣을지. 외부 LLM 에는 이 값과 관계없이 사용자의 질문만 보냅니다 |
| `rewrite_mode` | `always` · `heuristic` · `off` | 이어지는 질문을 혼자 읽히는 질문으로 다시 쓸지. `heuristic` 은 앞말을 가리키는 질문만, `off` 는 하지 않고 앞 대화를 다시 쓰기 LLM 에 보내지 않습니다 |

- 세 항목이 모두 있어야 합니다.

### 3.9 `document_review_cycle`

문서를 얼마 만에 다시 점검하는지와, 종료 예정을 며칠 앞에서 알리는지입니다.

```json
{
  "doc_types": ["official_policy", "ojt_guide", "standard_template"],
  "include_packs": false,
  "default_months": 6,
  "rules": [{"doc_types": ["official_policy"], "chapters": ["ch01"], "months": 12}],
  "expiry_notice_days": 30
}
```

| 항목 | 값 | 뜻 |
|---|---|---|
| `doc_types` | 문서 종류 하나 이상. 안 적으면 `official_policy` · `ojt_guide` · `standard_template` | 점검하는 문서 종류. 여기 없는 종류는 점검 할 일도 "오래 확인되지 않은 문서" 표시도 생기지 않습니다 |
| `include_packs` | 참 · 거짓. 안 적으면 거짓 | 점검은 **회사가 올린 문서**만 합니다(서비스 기획서 55줄 "자사 사내 문서에만"). 업무 팩으로 들어온 문서는 회사가 고쳐 올린 뒤부터 점검합니다. 참이면 고치지 않은 팩 문서도 점검합니다 |
| `default_months` | 1 ~ 120 | 맞는 규칙이 없는 문서의 점검 주기(개월) |
| `rules` | 목록. 비워도 됨 | **위에서부터 처음 맞는 규칙**을 씁니다. `doc_types` 는 하나 이상, `chapters`(장 번호)를 비우면 그 문서 종류 전체, `months` 는 1 ~ 120 |
| `expiry_notice_days` | 1 ~ 365 | 종료일이 이 안이면 문서 관리에 종료 예정으로 보입니다 |

예: 외부 참고 사례는 24개월, 인사(`ch03`) 사규는 3개월, 나머지 사규는 12개월, 그 밖은 6개월.

```json
{
  "doc_types": ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"],
  "default_months": 6,
  "rules": [
    {"doc_types": ["benchmark_reference"], "chapters": [], "months": 24},
    {"doc_types": ["official_policy"], "chapters": ["ch03"], "months": 3},
    {"doc_types": ["official_policy"], "chapters": [], "months": 12}
  ],
  "expiry_notice_days": 30
}
```

- `default_months` · `rules` · `expiry_notice_days` 와 규칙의 세 칸은 꼭 있어야 합니다. 같은 값을 두 번 넣거나, 장 번호가 비었거나 앞뒤에 공백이 있으면 `422` 입니다.
- 없는 장 번호나, 앞 규칙에 가려 쓰이지 않는 규칙은 막지 않습니다. 순서를 확인합니다.
- "오래 확인되지 않은 문서" 배지는 다음 요청부터, 점검 할 일은 다음 날 새벽(00:05 의 종료 처리가 끝난 뒤)에 새 주기를 따릅니다. 기한이 뒤로 간 문서의 열린 할 일은 그때 닫힙니다.

### 3.10 `document_terms`

```json
{"turn_on_after_grade_a": false}
```

- 문서가 A급이 되면 그 문서에서 나온 용어가 꺼집니다. 열려 있는 문서를 A급에서 내릴 때 그 용어를 다시 켤지입니다. 기본은 켜지 않습니다.
- `true` 로 바꾸면 그 뒤에 내리는 문서부터 적용됩니다. 이미 내린 문서에는 소급하지 않습니다.
- 닫혔던 문서를 다시 열 때는 이 설정과 관계없이 승인된 용어가 켜집니다([문서 관리](documents_admin.md) 6.2). A급에서 내려 용어가 꺼진 채인 문서도 뒤에 한 번 내렸다 되살리면 켜집니다.

### 3.11 `law_sync`

```json
{"enabled": true, "extra_law_ids": [], "excluded_law_ids": []}
```

| 항목 | 뜻 |
|---|---|
| `enabled` | 날마다 법제처에서 개정된 법령을 받을지. 인터넷이 막혔거나 인증키를 두지 않은 회사는 끕니다. 켜 둔 채 인증키가 없으면 밤마다 작업이 실패로 남습니다 |
| `extra_law_ids` | 지금 들어 있는 법 말고 더 받을 법. `enabled` 가 꺼져 있으면 보지 않습니다 |
| `excluded_law_ids` | 쓰지 않을 법. 관련 법령과 법령 조회에서 빠집니다. **`enabled` 를 꺼도 듣습니다.** 목록에서 지우면 저장된 판으로 다시 나옵니다 |

- 번호는 [법령 조회](laws.md) 2절의 `law_id` 입니다: 숫자 여섯 자리, 또는 `ADM-` 뒤에 0 으로 시작하지 않는 숫자. 꼴이 틀리거나, 겹치거나, 두 목록에 함께 있으면 `422` 입니다.
- **다음 02:00 작업부터** 반영됩니다. 재시작은 필요 없습니다.
- 꼴만 맞고 없는 번호를 `extra_law_ids` 에 넣으면 저장은 되지만, 밤마다 작업이 실패하고 다시 하기까지 세 번 돕니다. 작업 기록에 번호가 나오므로 목록에서 지웁니다.
- 행정규칙이 다시 만들어지면서 번호가 바뀌면 작업이 그날 "없어진 행정규칙"으로 알립니다. 새 번호를 `extra_law_ids` 에 더합니다.
- 옛 법령팩만 있고 새 팩을 넣지 않은 회사에서는 `excluded_law_ids` 가 듣지 않습니다. 옛 자료에는 이 번호가 없습니다.

### 3.12 `upload_formats`

```json
{"allowed": ["md", "docx", "hwpx", "pdf"], "max_pages": 300, "timeout_seconds": 60}
```

| 항목 | 범위 | 뜻 |
|---|---|---|
| `allowed` | `md` · `docx` · `hwpx` · `pdf` | 받는 형식. `md` 는 뺄 수 없습니다 |
| `max_pages` | 1 ~ 600 | PDF 쪽수 상한. 넘으면 `DATA:CONVERT_TOO_MANY_PAGES` |
| `timeout_seconds` | 5 ~ 300 | 문서 하나를 글로 바꾸는 시간 상한. 한 번에 하나씩 바꾸므로 길게 잡으면 다음 문서가 그만큼 기다립니다 |
| `copy_ban_words` | 50개까지, 각각 2 ~ 40자, 겹치지 않게 | 머리글 · 바닥글에 찍혀 있으면 그 문서를 읽지 않는 말. 빈칸은 무시하고 견줍니다. 기본은 `복사 금지` · `복제 금지` 이고, 기본값이면 조회한 값에 나오지 않습니다. 비우면 PDF 의 복사 제한 설정만 봅니다. 걸리면 `DATA:CONVERT_COPY_FORBIDDEN` |

- 받는 형식은 **접수할 때**, 쪽수와 시간은 **처리할 때**의 값을 씁니다.
- 검수할지는 형식이 아니라 올린 사람을 보고 정합니다(3.1). 다만 그림에서 읽은 글자가 든 PDF 는 늘 검수합니다(3.35). 앞 판에 있던 `review` 를 보내면 `422` 입니다.
- 파일 크기의 상한은 여기가 아니라 `request_limits.upload_max_bytes`(3.7, 기본 10MiB)입니다. 전에 요청 한도를 저장한 회사는 저장한 값(2MiB)이 그대로이므로 함께 올립니다. 웹 앞단의 상한도 맞아야 합니다.

### 3.13 `answer_record`

```json
{"mode": "all", "pending_hours": 24, "keep_days": 90}
```

| 항목 | 범위 | 뜻 |
|---|---|---|
| `mode` | `all` · `feedback_only` · `off` | `all` 은 답변마다, `feedback_only` 는 좋아요 · 오답 신고 · 개정 요청이 온 답변만 남기고, `off` 는 남기지 않습니다 |
| `pending_hours` | 1 ~ 168 | `feedback_only` 에서 피드백을 기다리는 시간 |
| `keep_days` | 7 ~ 365 | 답변의 계산 기록(`answer_run`)을 DB 에 두는 날 |

- 남는 것은 답변마다 두 줄입니다. 감사 로그의 `qa_answer`(누가, 어느 문서를 근거로, 화면에 보였는지, LLM 에 보냈는지)와 `answer_run`(후보의 순위 · 점수 · 걸린 시간 · 버전, 답한 LLM 의 이름, 사용자 없음)입니다. **질문과 답변의 글은 어느 쪽에도 남지 않습니다.**
- `mode` 는 다음 답변부터 듣습니다. 이미 남은 감사 줄은 지워지지 않고 감사 보관 기간(`retention_policy`)을 따릅니다.
- **줄이기 전에 알아야 할 것**: `keep_days` 를 줄이면 다음 03:00 에 그보다 오래된 계산 기록이 지워지고 되돌릴 수 없습니다. 그 답변에 대한 신고에서는 근거 후보(`candidates`)가 비어, 답이 있던 조각을 고를 수 없게 됩니다.
- **`all` 이 아니면 A급 문서를 답변의 근거로 읽은 일이 감사에 남지 않을 수 있습니다.** 바꾼 일 자체는 `policy_update` 로 남습니다.
- `pending_hours` 가 지난 답변은 피드백이 와도 기록으로 옮기지 않습니다. 다만 줄을 실제로 지우는 것은 다음 03:00 정리라, **사용자와 접속 IP 가 `pending_hours` 보다 하루까지 더 남을 수 있습니다.** `off` 로 바꿨을 때 기다리던 줄도 다음 03:00 에 지웁니다. 정리 작업이 돌지 않으면 그만큼 더 남습니다.

### 3.14 `document_permissions`

```json
{"rules": [
  {"who": {"roles": ["ADMIN"]}, "scope": "all",
   "actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable", "rollback", "reactivate", "update_acl", "change_owner"]},
  {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept",
   "actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify"]}
]}
```

위가 기본값입니다. 규칙 가운데 하나라도 맞으면 할 수 있습니다. **볼 수 없는 문서는 규칙이 맞아도 관리하지 못합니다**(3.15). 예를 들어 급히 내리기와 연장을 인사팀 직원에게 맡기려면 규칙을 하나 더합니다.

```json
{"who": {"roles": ["EMPLOYEE"], "depts": ["HR"]}, "scope": "all", "actions": ["unpublish", "extend"]}
```

| 항목 | 넣는 것 | 안 적으면 |
|---|---|---|
| `who.roles` | 역할 하나 이상 | `422` |
| `who.depts` | 그 사람의 주 부서 코드 | `["*"]`(모든 부서) |
| `who.users` | 계정 ID(소문자) | `["*"]`(모든 사람) |
| `actions` | 아래 행위 하나 이상 | `422` |
| `scope` | `all` · `own_dept` · 부서 코드 목록. 문서의 소관 부서와 견줌 | `422` |
| `doc_types` · `security_levels` | 문서 종류 · 등급 | 모두 |

| 행위 | 하는 일 |
|---|---|
| `browse` | 목록 · 상세 · 복원 결과 |
| `view_rejections` | 반려 사유와 반려한 사람 |
| `abandon` · `unpublish` · `extend` · `expire` · `verify` | 버림 · 급히 내리기 · 연장 · 종료 · 담당자 확인 |
| `set_discoverable` | 존재 공개 표시 |
| `rollback` · `reactivate` | 되돌리기 · 되살리기 |
| `update_acl` · `change_owner` | 등급과 허용 부서 변경 · 소관 부서 변경 |

- `who` 의 세 칸은 모두 맞아야 합니다. 빈 목록은 거절합니다. 모두를 뜻할 때는 `"*"` 를 적습니다.
- 올리기와 승인 · 반려는 여기가 아니라 `upload_review_permissions`(3.1)에 있습니다.
- 주 부서가 없는 계정에는 `own_dept` 규칙이 듣지 않습니다. 맞는 규칙이 `own_dept` 뿐이면 `503` 입니다. 목록 · 상세 · 검수는 이 설정과 검수 설정(3.1)에서 맞는 규칙을 합쳐 보고, 문서를 바꾸는 요청은 이 설정만 봅니다.
- 화면은 두 칸을 읽습니다. 메뉴는 `GET /api/v1/ui/context` 의 `workflow_capabilities.document_actions`(한 문서라도 할 수 있는 행위), 버튼은 문서의 `allowed_actions`([문서 관리](documents_admin.md) 2절)입니다.

**규칙을 넓히기 전에 알아 둘 것**

- **한 가지라도 할 수 있는 문서는 목록과 상세에 보입니다.** 규칙에 `browse` 가 없으면 저장할 때 더합니다. 내리기만 열어도 그 문서들의 제목 · 소관 부서 · 열람 부서가 보입니다. 본문과 변경점은 보이지 않습니다.
- **`update_acl` 은 본문까지 열 수 있는 권한입니다.** 받은 사람은 B급 문서의 허용 부서에 자기 부서를 넣어 본문을 읽을 수 있고, 등급을 D급으로 낮춰 로그인하지 않은 사람에게도 공개할 수 있습니다. 바꿀 때마다 감사에 남습니다.
- **`change_owner` 를 `scope: "all"` 로 주면 그 사람의 `own_dept` 규칙이 모든 문서로 넓어집니다.** 문서를 자기 부서로 옮긴 뒤 `own_dept` 로 받은 일을 할 수 있기 때문입니다. 여기의 규칙만이 아니라 `upload_review_permissions` 의 `own_dept`(올리기 · 검수)도 함께 넓어집니다. 부서 관리자는 옮긴 문서의 검수 대기 판 본문을 보고 승인할 수 있습니다. 옮긴 일과 그 뒤의 일은 각각 감사에 남습니다.
- **볼 수 없는 문서는 이 설정으로 열리지 않습니다.** 볼 수 없는 A급과 B급은 규칙을 넓혀도 관리할 수 없습니다. A급의 등급 · 허용 부서 · 소관 부서와, A급이 아닌 문서를 A급으로 만드는 일은 전사 관리자와 `change_a_access` 가 있는 역할(기본은 시스템 관리자, 3.16)만 할 수 있습니다. 위의 두 길도 A급에는 해당하지 않습니다.
- 등급은 바꾸기 전과 뒤가 모두 규칙의 `security_levels` 안이어야 합니다. C · D급만 맡은 사람은 C급을 B급으로 올리지 못합니다. 시스템 관리자를 C · D급으로 좁히면 다른 부서의 C급을 올려 닫을 사람이 전사 관리자뿐입니다.

**한 사람을 좁힐 때 함께 고칠 설정.** 권한은 기능마다 다른 설정에 있습니다. 하나만 고치면 나머지는 그대로 열려 있습니다.

| 막으려는 것 | 고칠 설정 |
|---|---|
| 문서 관리의 목록 · 상세, 내리기 · 연장 · 되돌리기 · 열람 값 | `document_permissions` |
| 검수 대기 문서와 그 본문(변경점), 승인 · 반려 | `upload_review_permissions` 에서 `approve` 나 `reject` 가 든 규칙. 여기에 남아 있으면 대기 판이 있는 문서가 문서 관리에서도 보입니다 |
| 문서 올리기, 검수 없이 게시 | `upload_review_permissions` 에서 `upload_*` · `publish_*` 가 든 규칙 |
| 신고와 그 신고가 인용한 문서 | `feature_permissions` 의 `review_feedback` |
| Golden QA 내보내기 | `feature_permissions` 의 `export_golden` |
| 용어 변경 요청 | `ontology_policy.change_requests` |
| 검색 · 답변 · 원문 | `document_view_permissions`(3.15). 좁힐 때 함께 볼 것도 그 절에 있습니다 |
| 역할 바꾸기 · 이용 종료일 · 되살리기 | `account_permissions`(3.17) |

**배포**: 모든 서버를 이 설정을 아는 판으로 바꾼 뒤에 저장합니다. 옛 서버는 이 설정을 읽지 않아, 그 서버로 간 요청에서는 좁힌 권한이 기본값대로 열려 있습니다. 같은 까닭으로 옛 판으로 되돌리면 좁힌 권한이 기본값으로 넓어집니다.

### 3.15 `document_view_permissions`

검색 · AI 답변 · 원문 · 지난 판 · 흐름도 · 용어에서 누가 어느 문서를 볼 수 있는지입니다.

```json
{"rules": [
  {"who": {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "allowed_depts": ["ALL_EMP", "own_dept", "extra_depts"]}
 ],
 "hide_answers_citing_levels": []}
```

위가 기본값입니다. 두 칸을 모두 적어야 합니다. 규칙 가운데 하나라도 맞으면 볼 수 있고, 맞는 규칙이 없으면 공개 문서만 봅니다.

| 항목 | 넣는 것 | 안 적으면 |
|---|---|---|
| `who` | `document_permissions`(3.14)와 같음 | `422` |
| `allowed_depts` | `"all"`(모든 부서) 또는 목록: `ALL_EMP`(전 직원 문서) · `own_dept`(주 부서) · `extra_depts`(겸직 부서) · 부서 코드. 문서의 **열람 부서**와 견줌 | `422` |
| `doc_types` | 문서 종류 | 모든 종류 |
| `hide_answers_citing_levels` | 신고를 보는 사람이 못 보는 인용이 이 등급이면 신고의 답변도 가림. `B` · `C`. 못 보는 A급은 적지 않아도 늘 가림 | `422`(빈 목록은 됨) |

- D급(공개)은 규칙과 관계없이 늘 보입니다. **A급은 이 설정으로 열리지 않습니다.** A급이 열리는 부서는 역할(3.16)이 정합니다.
- **시스템 관리자는 기본으로 사원과 같은 열람 범위입니다.** 시스템 점검을 위해 문서가 어떻게 처리되고 있는지는 관리 목록(`doc_id` · 상태 · 소관 · 판 · 처리 결과, 열람권 없는 문서의 `title` 은 `null` 이며 제목 `q` 검색 제외, 3.14)으로 보지만, 문서 내용과 원제목은 전 직원 문서와 자기 부서 B · C · D급만 봅니다. 기본값에서는 `roles.ADMIN` 에 `grade_a` 가 없어 자기 부서 A급도 열리지 않으며, 필요한 회사는 전사 관리자가 `roles` (3.16)에서 `ADMIN` 에 `grade_a: ["own_dept"]` 를 명시적으로 부여합니다.
- 없는 부서 코드는 `422`, 폐지된 부서는 받습니다(그 부서의 문서가 남아 있기 때문입니다).
- 저장하면 다음 요청부터 검색 · 답변 · 올리기가 모두 따릅니다.

**회사 예**

| 회사 | 규칙 |
|---|---|
| 외주 직원은 전 직원 사규만 | 직원 규칙의 역할에서 외주 역할을 빼고 `{"who": {"roles": ["CONTRACTOR"]}, "allowed_depts": ["ALL_EMP"], "doc_types": ["official_policy"]}` 를 더함 |
| 법무팀은 모든 부서 문서를 봄 | `{"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE"], "depts": ["LGL"]}, "allowed_depts": "all"}` 를 더함 |

**좁히기 전에 알아 둘 것**

- `allowed_depts` 는 문서의 열람 부서입니다. 다른 설정의 `scope`(소관 부서)와 다릅니다.
- 종류로 좁히면 출처가 그 종류인 용어도 닫힙니다. 출처가 없는 용어는 부서만 봅니다. 종류를 읽을 수 없는 지난 판은 종류를 가리지 않는 규칙에만 듭니다.
- 가릴 등급은 신고를 **열 때**의 값으로 봅니다. 바꾸면 전에 받은 신고에도 듣고, 답변이 보여 준 근거를 신고에 적지 않았어도 같습니다.

| 좁히는 것 | 함께 고칠 설정 | 안 고치면 |
|---|---|---|
| 시스템 관리자가 관리할 문서 | `document_permissions` · `upload_review_permissions` | 관리 목록 · 상세에서 제목 · 상태 · 처리 결과가 여전히 보임(본문은 이 설정을 따름) |
| 신고를 검수하는 사람의 B급 | 같은 설정의 `hide_answers_citing_levels` 에 `B` | 원문은 못 여는데 신고의 답변 글로 읽음 |
| 전 직원 문서를 종류로 | 같은 칸에 `C` | 위와 같음(C급) |
| 사전과 감사 화면에서 보이는 B급 용어 | `feature_permissions` 에서 `ADMIN` 의 `edit_dictionary` · `view_audit` 를 뺌 | 용어의 뜻과 고친 앞뒤 값이 보임 |

**배포**: 서버와 접수 앱을 모두 이 설정을 아는 판으로 바꾼 뒤에 저장합니다. 옛 판이 섞여 있으면 그 앱에서는 넓게 보입니다. 앞 판으로 되돌리려면 이 설정의 행을 먼저 지웁니다. 남아 있으면 앞 판의 앱이 시작하지 않습니다.

### 3.16 `roles`

회사의 역할과, 역할마다 A급이 열리는 부서입니다. **전사 관리자만 고칩니다.**

```json
{"roles": {
  "COMPANY_ADMIN": {"name": "전사 관리자"},
  "ADMIN":        {"name": "시스템 관리자", "can": ["change_a_access"]},
  "DEPT_MANAGER": {"name": "부서 관리자", "grade_a": ["own_dept", "extra_depts"]},
  "EMPLOYEE":     {"name": "사원"},
  "NEW_HIRE":     {"name": "신입"}}}
```

| 칸 | 뜻 |
|---|---|
| 역할의 키 | 영문 대문자로 시작, 대문자 · 숫자 · `_`, 2 ~ 32자. 위의 다섯은 뺄 수 없습니다 |
| `name` | 화면에 보이는 이름. 역할끼리 달라야 합니다 |
| `grade_a` | A급이 열리는 부서: `own_dept` · `extra_depts` · 부서 코드의 목록, 또는 `"all"`. 안 적으면 A급을 못 봅니다. 위의 다섯에는 `own_dept` · `extra_depts` 만(`ADMIN` 은 `own_dept` 만) 적습니다. `ADMIN` 의 기본값에는 `grade_a` 를 생략해 사원과 같이 A급을 열지 않으며, 회사가 필요하면 `["own_dept"]` 를 명시적으로 넣습니다(12-31 #237 검토 반영) |
| `can` | 아래 넷 가운데. `COMPANY_ADMIN` 에는 적지 않습니다(늘 다 됩니다) |

| `can` 의 값 | 하는 일 | 적을 수 있는 역할 |
|---|---|---|
| `change_a_access` | 앞이나 뒤가 A급인 열람 값 · 소관 바꾸기. `ADMIN` 이 아니면 문서 관리 규칙이 닿고, 바꾸기 전과 뒤를 모두 볼 수 있는 문서만. **못 보던 문서가 바꾼 뒤 자기에게 보이게 되는 바꾸기는 누구든 막힙니다**(열람 부서에 자기 부서를 넣기, 등급을 내려 자기에게 열기 등. 전사 관리자 빼고, 12-31 사용자) | 모두 |
| `review_a` | 볼 수 없는 문서의 검수. 기본은 아무 역할에도 없습니다(검수는 본문을 읽는 일) | `ADMIN` 만 |
| `edit_permissions` | 권한 설정 다섯(`document_permissions` · `upload_review_permissions` · `document_view_permissions` · `account_permissions` · `feature_permissions`)을 고침. 기본은 아무 역할에도 없어 전사 관리자만 고칩니다 | 모두 |
| `open_extra_a` | 겸직으로 다른 부서 A급이 새로 열리거나 더 오래 열리는 바꾸기(겸직 주기 · 역할 올리기 · 되살리기 · 종료일 늦추기). 기본은 아무 역할에도 없어 전사 관리자만 합니다. 시스템 관리자에게 맡기려면 `ADMIN` 에 더합니다 | 모두 |

- **한 사람에 역할 하나입니다.** 새 역할은 다른 설정에 적기 전까지 공개 문서만 봅니다.
- `COMPANY_ADMIN` 는 전사 관리자입니다. 규칙에 적지 않아도 모든 문서를 보고 모든 일을 합니다. 그래서 다른 설정의 규칙에 `COMPANY_ADMIN` 를 적으면 `422` 입니다.
- 역할의 이름은 지워지지 않습니다. 그 역할을 쓰는 계정이나 설정이 있으면 뺄 수 없습니다(`409 ROLE_IN_USE`, `error.detail.roles` 에 사람 수와 설정 이름).
- **저장하면 겸직 부서의 A급이 새로 열리는 사람이 있을 때**(예: 사원의 `grade_a` 에 `extra_depts` 를 더함) 응답의 `warnings` 에 `WARN:EXTRA_A_OPENED:<사람 수>` 가 나옵니다. 화면은 이 수를 보이고 확인을 받습니다.
- 다른 서버는 저장한 뒤 5초(`SETTINGS_REFRESH_S`)까지 옛 규칙으로 답할 수 있습니다.
- `edit_permissions` 를 가진 사람은 자기 권한도 넓힐 수 있습니다. 그래서 기본값에서는 전사 관리자만 가집니다(시스템 관리자가 문서 보기 · 계정 권한을 스스로 되돌리지 못하게, 12-31 사용자). 회사가 다른 역할에 주어도 **다른 부서 A급은 열리지 않습니다.** 동료를 부서 관리자로 올리면 그 동료는 자기 부서 A급을 봅니다.

### 3.17 `account_permissions`

누가 어느 역할의 계정에 무슨 일을 할 수 있는지입니다. 하는 API 는 [계정의 역할과 이용 종료일](accounts.md)입니다.

```json
{"rules": [
  {"who": {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"],
   "actions": ["change_role", "set_extra_depts"]},
  {"who": {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}, "roles": ["EMPLOYEE", "NEW_HIRE"],
   "actions": ["set_end_date", "grant_dept"]}
]}
```

| `actions` | 하는 일 |
|---|---|
| `change_role` | 역할 바꾸기 |
| `set_end_date` | 승인된 계정의 이용 종료일을 정하고 늦추고 비우기 |
| `reactivate` | 꺼진 계정 되살리기 |
| `deactivate` | 계정을 바로 끄기, 꺼진 계정의 까닭 고치기 |
| `set_extra_depts` | 겸직 부서 더하고 빼기 |
| `grant_dept` | 다른 부서의 B급을 정한 날까지 열기, 거두기 |

- **`actions` 를 안 적으면 `["change_role"]` 입니다.** 이 설정을 저장한 적이 있는 회사에서는 뒤에 생긴 일(이용 종료일 · 되살리기 · 바로 끄기 · 겸직 · 한시 열람)을 전사 관리자만 합니다. 다른 사람에게 맡기려면 줄을 더합니다.
- **기본값은 위 두 줄입니다.** 인사팀장은 사원 · 신입 · 부서 관리자의 역할 바꾸기(`change_role`) · 겸직(`set_extra_depts`)과 사원 · 신입의 이용 종료일(`set_end_date`) · 한시 열람(`grant_dept`)을 맡습니다. 되살리기(`reactivate`) · 바로 끄기(`deactivate`)와 부서 관리자의 이용 종료일 · 한시 열람은 기본값에서 전사 관리자만 하며, 시스템 관리자에게는 기본값으로 계정 일이 없습니다. 다만 겸직으로 다른 부서 A급이 열리는 쪽(부서 관리자에게 겸직 주기 등)은 여기서 허락해도 전사 관리자만 합니다(3.16 `open_extra_a`).
- **별도 권한 부여 예시(기본값 아님)**: 회사가 인사팀장에게 되살리기(`reactivate`) · 바로 끄기(`deactivate`)나 부서 관리자의 이용 종료일 · 한시 열람을 추가로 맡기거나, 시스템 관리자(`ADMIN`)에게 계정 일을 맡기려면 해당 역할과 `actions`를 넣은 규칙 줄을 직접 추가합니다. 시스템 관리자와 전사 관리자의 계정은 인사팀장의 일(`can`)이 모자라 규칙에 넣어도 전사 관리자만 다룹니다.

- `roles` 는 그 일을 할 수 있는 계정의 역할입니다. 역할을 바꿀 때는 **앞의 역할과 뒤의 역할이 모두** 들어 있어야 합니다.
- `*` 는 그 사람이 다룰 수 있는 역할 모두입니다. A급이 걸린 일(3.16 의 `can`)이 든 역할은 그 일이 모두 자기에게도 있는 사람만 다룹니다. 이 문은 모든 일이 같습니다. 남에게 준 뒤 그 사람을 거쳐 A급을 읽지 못하게 하려는 것이고, 이름으로 적어도 저장은 되지만 듣지 않습니다.
- 다른 부서 A급이 열리는 역할은 `COMPANY_ADMIN` 와, `grade_a` 에 부서 코드나 `"all"` 이 있는 역할입니다. 전사 관리자만 다루며, 여기에 이름으로 적으면 `422` 입니다.
- 겸직으로 다른 부서 A급이 열리는 바꾸기는 여기에 적어도 `open_extra_a`(3.16)가 있는 역할만 합니다.
- 규칙이 없으면 모든 일을 전사 관리자만 합니다. 전사 관리자 계정이 하나도 없을 때(잠기거나 꺼진 계정도 셈)는 이 설정과 관계없이 시스템 관리자가 한 명을 정합니다([계정](accounts.md)).
- **화면이 읽는 칸**: 계정 메뉴는 `GET /api/v1/ui/context` 의 `workflow_capabilities.can_change_roles` 로 보입니다. 이름은 그대로이고, 이 일들 가운데 하나라도 할 수 있으면 `true` 입니다. 시스템 관리자는 기본값에서 계정 일이 없어, 전사 관리자 계정이 하나라도 있으면(잠기거나 꺼진 계정도 셈) `false` 이고 하나도 없을 때만 첫 전사 관리자를 정하려고 `true` 입니다. 역할 목록과 같은 셈입니다. 단추는 계정마다의 `can`([계정](accounts.md) 2절)으로 보입니다.

### 3.18 `answer_evidence`

찾은 근거가 답하기에 충분한지의 기준입니다. 모자라면 "근거 부족"으로 답합니다. 다음 질문부터 반영됩니다.

```json
{"evidence_chunks": 5, "similarity_min": 0.21, "followup_min": 0.25,
 "coverage": {"chunks": 10, "min": 0.40}, "checks": []}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `evidence_chunks` | AI 에 넘기는 조각의 수 | 1 ~ 5 |
| `similarity_min` | 의미 검색 1위의 유사도 하한. 검색 · 답변의 관련 법령과 조문 찾기의 하한도 같은 값입니다 | 0 초과 1 이하 |
| `coverage.chunks` · `coverage.min` | 위에서 몇 조각까지 보고, 그 가운데 하나가 질문의 낱말을 얼마나 담아야 하는지 | 1 ~ 20 · 0 초과 1 이하 |
| `followup_min` | 이어 묻는 질문에서, 이번에 새로 나온 낱말을 근거가 담아야 하는 몫 | 0 초과 1 이하 |
| `coverage.procedure` | 안 적어도 됩니다. 절차를 묻는 질문은 조각 하나로 모자라도 `one`(가장 많이 담은 조각)과 `joined`(넘기는 근거를 합쳐)를 넘으면 답합니다 | 각각 0 초과 1 이하 |
| `checks` | 회사가 더하는 조건. 기본은 없음 | 아래 |

| `checks` 의 `piece` | 조건 | `min` |
|---|---|---|
| `official_documents` | 공식 문서(사규 · OJT 안내서)가 몇 건 이상 | 1 ~ 5 |
| `distinct_documents` | 서로 다른 문서가 몇 건 이상 | 2 ~ 5 |

- **끌 수 없는 것**: 근거 0건이면 늘 답하지 않습니다. 유사도 · 낱말 두 조건도 늘 보고, 기준값만 바꿉니다. `0` 은 끄는 것과 같아 `422` 입니다(02 아키텍처 v2.0 28줄).
- `checks` 는 두 번 셉니다. AI 에 넘기기 전에는 넘길 근거로, 응답을 내기 전에는 **답이 실제로 인용한 문서**로(AI 가 답하지 못해 발췌만 낼 때는 남은 발췌로) 셉니다. 질문하는 사람이 문서를 골랐으면 고른 수까지만 요구합니다.
- `min` 이 `evidence_chunks` 보다 크면 늘 답하지 않게 되므로 `422` 입니다.
- 회사가 더한 조건으로 막힌 답도 다른 근거 부족과 똑같이 나갑니다.

**바꾸기 전에 볼 숫자**(가상 회사 자료로 잰 것)

| 바꾸는 것 | 그때 생긴 일 |
|---|---|
| 기본값 | 답이 있는 96문항 가운데 3개가 막힘(12-26 검색 평가) |
| `coverage.min` 0.55 | 13개가 막힘(같은 평가) |
| `similarity_min` 0.55 | 52개가 막힘(같은 평가). 관련 법령과 조문 찾기의 결과도 줄어듦 |
| `distinct_documents` 2 | 지금 나가는 답의 33 ~ 39% 가 근거 부족으로 바뀜(12-10 · 12-11 답변 평가). 답 셋 가운데 하나는 문서 하나만 인용하기 때문 |

예: 공식 문서가 하나도 없으면 답하지 않게 하려면 이렇게 더합니다. 이 조건은 모든 질문에 걸립니다.

```json
"checks": [{"piece": "official_documents", "min": 1}]
```

### 3.19 `answer_texts`

검색 · 답변 · 원문 보기가 화면에 내는 안내 문구입니다. 안 적은 칸은 기본값입니다. 다음 요청부터 반영됩니다.

| 칸 | 언제 나오나 | 꼭 넣을 이름 칸 |
|---|---|---|
| `insufficient` | 근거 부족 | - |
| `cooperation_request` | 볼 권한이 없는 다른 부서 문서가 있음을 알릴 때(존재를 공개한 문서만) | `{dept_name}`. `{dept_owner}`(부서 코드)도 쓸 수 있음 |
| `standard_template_header` | 공식 문서가 아니라 표준 양식만 인용했을 때의 머리말 | `{title}` |
| `scheduled_revision` | 시행 예정인 판을 인용했을 때 | `{effective_from}` |
| `conflict_priority` | [규정 충돌](conflicts.md)에서 우선하는 쪽이 있을 때 | `{title}`(우선하는 문서). `{dept_name}`(그 소관 부서)도 쓸 수 있음 |
| `conflict_ask_owner` | 어느 쪽을 따를지 정해지지 않았을 때 | `{dept_names}`(물어볼 부서들) |
| `conflict_each_own` | 부서마다 따로 적용되는 두 규정일 때 | `{title}` · `{dept_name}` · `{other_title}` · `{other_dept_name}` 넷 모두 |
| `legal_disclaimer.text` · `legal_disclaimer.depts` | 이 부서들이 소관인 문서를 인용했을 때의 면책 문구. 기본은 `HR` · `LGL`, 비우면 붙이지 않음 | - |
| `personal_guides.approval` · `corporate_card` · `customer_case` · `year_end_tax` · `payroll` · `attendance` · `default` | 개인 · 실시간 정보를 물었을 때 알려 주는 회사의 메뉴 | - |

- 한 줄, 1 ~ 500자이고 앞뒤 공백 · 줄바꿈은 `422` 입니다. 중괄호는 그 칸에 정해진 이름만 쓸 수 있습니다. 화면은 HTML 이 아니라 글로 그립니다.
- 없는 부서를 `depts` 에 적으면 `422` 입니다.
- **`insufficient` 에 "볼 수 없는 문서가 있다"는 뜻을 적지 마세요.** 근거가 정말 없을 때와 볼 권한이 없을 때 같은 문구가 나가야 합니다(QA 기준서 3.1). 글의 뜻이라 서버가 막지 못합니다.
- 기본 문구의 원문은 QA 기준서 v2.1 과 협업안내 v2.4 3.1절입니다. `personal_guides.default` 와 `conflict_*` 셋은 원문이 없어 백엔드가 정했습니다.
- `conflict_*` 의 기본 문구는 차례대로 "「{title}」({dept_name} 소관)의 기준을 우선 적용합니다.", "어느 쪽을 따를지 정해지지 않았습니다. {dept_names}에 확인해 주세요.", "「{title}」은(는) {dept_name}에, 「{other_title}」은(는) {other_dept_name}에 적용됩니다." 입니다. 이 문구는 충돌 카드 · 원문 화면 · 관리 화면에 나오고 LLM 에도 그대로 갑니다.
- 어떤 낱말이 있으면 개인 정보를 묻는 질문으로 보는지는 이 설정에 없습니다.

### 3.20 `anomaly_rules`

이상한 일을 찾는 규칙입니다. 찾으면 운영 표에 한 줄을 적고 알리기만 합니다. 계정을 막지 않습니다. **세는 것은 스트리밍(Kafka · Flink)이 켜진 뒤**이고, 그 전에는 `keep_days` 만 듣습니다.

```json
{"keep_days": 90,
 "ingestion_stuck":    {"enabled": true, "seconds": {"markdown": 300, "converted": 360, "batch": 1800}},
 "restore_stuck":      {"enabled": true, "seconds": 300},
 "grade_a_probe":      {"enabled": true, "minutes": 5,    "count": 5},
 "mass_document_view": {"enabled": true, "minutes": 10,   "count": 30, "levels": ["A", "B"], "other_depts": true},
 "mass_answer_view":   {"enabled": true, "minutes": 10,   "count": 30, "levels": ["A", "B"]},
 "feedback_spike":     {"enabled": true, "minutes": 1440, "count": 10}}
```

| 규칙 | 알리는 때 |
|---|---|
| `ingestion_stuck` | 올린 문서의 처리가 이 시간 안에 끝나지 않음. `markdown` · `converted`(Word · 한글 · PDF) · `batch`(한꺼번에 올린 것) |
| `restore_stuck` | 승인 · 되돌리기 · 되살리기의 처리가 끝나지 않음 |
| `grade_a_probe` | 한 사람이 볼 수 없는 A급이나 없는 문서를 거듭 부름. **서로 다른 요청**의 수 |
| `mass_document_view` | 한 사람이 `levels` 의 등급이나 다른 부서의 문서를 많이 엶. **서로 다른 문서**의 수. 전사 공통 문서는 다른 부서로 세지 않음 |
| `mass_answer_view` | 한 사람이 AI 답변의 근거로 `levels` 의 문서를 많이 봄. 화면에 보인 서로 다른 문서의 수. `answer_record.mode` 가 `all` 이 아니면 돌지 않음 |
| `feedback_spike` | 오답 신고나 개정 요청이 갑자기 늚(좋아요는 빼고 종류마다) |

- **줄이기 전에 알아야 할 것**: `keep_days` 를 줄이면 다음 03:00 에 그보다 오래된 찾은 기록이 지워지고 되돌릴 수 없습니다.
- 모든 항목이 있어야 합니다. 범위는 `seconds` 30 ~ 86400, `minutes` 1 ~ 10080, `count` 1 ~ 100000, `keep_days` 7 ~ 365 입니다.
- **켠 규칙에 셀 것이 없으면 `422`** 입니다: `mass_answer_view` 의 빈 `levels`, `mass_document_view` 의 빈 `levels` 와 `other_depts: false`. 화면에는 켜진 것으로 보이는데 절대 알리지 않기 때문입니다. 끈 규칙은 됩니다.
- 찾은 기록에는 규칙 이름 · 센 수 · 때 · `trace_id` 만 있습니다. 누가 했는지는 그 `trace_id` 로 감사 조회에서 찾습니다.
- 원문이 없어 백엔드가 정한 기본값: `converted` 360초, `mass_answer_view` 전부, `feedback_spike.count` 10.

### 3.21 `search_tuning`

문서 찾기와 답변의 근거 찾기가 쓰는 값입니다. 다음 요청부터 반영됩니다.

```json
{"candidates": {"keyword": 30, "vector": 30, "results": 15},
 "fusion": {"rrf_k": 60, "keyword": 1.0, "vector": 1.0, "graph": 1.0, "expansion": 0.4, "related_documents": 0.25},
 "expansion": {"mode": "flat", "concepts": 5, "tokens": 20},
 "graph": {"seed_documents": 3, "hops": 5},
 "display": {"snippet_chars": 200, "snippets_per_document": 2, "references": 5, "related_laws": 3, "hidden_notices": 3},
 "min_ms": 500}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `candidates.keyword` · `vector` | 낱말로 찾는 조각과 뜻으로 찾는 조각을 몇 개까지 가져올지 | 각각 5 ~ 100 |
| `candidates.results` | 둘을 합친 뒤 남기는 조각의 수 | 10 ~ 100 |
| `fusion.rrf_k` | 순위를 합칠 때의 상수 | 1 ~ 1000 |
| `fusion.keyword` · `vector` | 두 찾기의 비중 | 0.01 ~ 10 |
| `fusion.graph` · `expansion` · `related_documents` | 앞뒤 단계 문서 · 동의어로 찾은 조각 · 맞은 용어의 대표 사규의 비중. `0` 이면 찾지도 합치지도 않습니다 | 0, 또는 0.01 ~ 10 |
| `expansion.mode` | 동의어로 넓혀 찾기. `off` · `flat`(질문과 한 번에) · `hierarchical`(따로 찾아 비중을 달리해 합침) | - |
| `expansion.concepts` · `tokens` | 넓히는 데 쓰는 용어의 수 · 더하는 낱말의 수 | 1 ~ 20 · 1 ~ 20 |
| `graph.seed_documents` · `hops` | 절차를 묻는 질문에서 앞뒤 단계를 볼 위쪽 문서의 수 · 몇 단계까지. 원문 보기의 흐름도와 답변의 충돌 안내도 같은 단계 수를 씁니다 | 1 ~ 10 · 1 ~ 5 |
| `display.snippet_chars` · `snippets_per_document` | 발췌의 글자 수 · 문서마다 발췌의 수 | 50 ~ 1000 · 1 ~ 5 |
| `display.references` | 외부 표준 양식의 수. 외부 참고 사례도 같은 수로 따로 셉니다 | 0 ~ 20 |
| `display.related_laws` · `hidden_notices` | 관련 법령의 수 · 협조 안내(존재를 공개한 문서)의 수 | 0 ~ 10 · 0 ~ 10 |
| `min_ms` | 찾기 하나가 적어도 걸리는 시간(ms) | 300 ~ 1000 |

- 모든 칸이 있어야 합니다. `display` 의 수가 `0` 이면 그 자리가 빈 배열로 옵니다.
- **`min_ms` 는 볼 수 없는 문서를 지키는 값입니다.** 볼 수 없는 문서에 그 낱말이 있는지가 걸린 시간으로 드러나지 않게, 빨리 끝난 찾기도 이만큼 채웁니다. 이전 자료 검색도 같습니다. 조각 37,677개에서 가장 오래 걸린 찾기가 298ms 라 여유를 두고 500 으로 정했습니다. 걸리는 시간은 볼 수 없는 조각의 수에 비례해 늡니다. 이보다 오래 걸린 횟수는 지표 `rag_search_over_min_total` 에 나오고, 이 값이 0 에 가까울 때만 300 까지 내립니다. 후보를 늘리면 찾기가 길어지므로, 서버에서 이 지표를 보며 `min_ms` 를 함께 올립니다.
- 기본값의 원문: 후보 30 · 30 과 결과 15 는 ERD v2.1 584 · 598 · 610줄, 상수 60 과 비중 1.0 은 비교 설계 W3-R1-02B 11 · 13 · 26줄입니다. 비중을 1.0 이 아닌 값으로 바꾸면 원문과 달라집니다.
- `expansion` 과 `related_documents` 의 비중은 `hierarchical` 에서만 쓰입니다. `flat` 에서는 `0` 이어도 넓힌 낱말로 찾습니다.
- **동의어로 넓히기는 원문대로 기본이 켜져 있습니다**(`flat`). 끄려면 `off` 로 저장합니다. 지금 가진 질문 126개로 재면 맞는 문서를 위 다섯에서 찾는 비율이 끔 0.987 · `flat` 0.977 · `hierarchical` 0.987 이라 우연과 구별되지 않고, 넓혀야 찾을 수 있는 질문이 둘뿐입니다. 근거 부족의 기준값(3.18)은 켠 채로 다시 재어도 판정이 달라진 질문이 없어 그대로입니다.
- `candidates.results` 가 `answer_evidence.coverage.chunks`(3.18)보다 적으면 근거 판정도 결과의 수만큼만 봅니다. 결과를 100까지 올리면 답변마다 남기는 계산 기록(3.13)도 그만큼 커집니다.

### 3.22 `pack_gate`

업무 팩을 바꿀 때 평가 결과가 넘어야 하는 기준입니다([설정 명세](settings.md) 3.2 의 전환 검증). 기준을 못 넘었을 때 막을지 사유를 받고 넘길지는 `pack_gate_mode`(3.33)가 정합니다.

```json
{"recall_at_5": 0.85, "citation_precision": 0.90, "evaluation_days": 14}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `recall_at_5` | 맞는 문서를 위 다섯에서 찾은 비율의 아래 끝 | 0 초과 1 이하 |
| `citation_precision` | 답변의 문장 가운데 인용이 그 문장을 뒷받침하는 비율의 아래 끝. 세는 법은 [설정 명세](settings.md) 3.3 | 0 초과 1 이하 |
| `evaluation_days` | 며칠 안의 평가만 인정할지 | 1 ~ 90 |

- **설정으로 풀 수 없는 것**: 볼 수 없는 문서가 나왔거나 법령이 사내 문서에 섞인 평가가 하나라도 있으면 늘 막습니다.
- 팩을 바꾼 감사(`pack_switch`)의 `gate.criteria` 에 그때의 기준 셋이 남습니다. 기준을 낮춰 통과한 전환을 나중에 가릴 수 있습니다.

### 3.23 `candidate_extraction`

밤마다 회사가 올린 문서에서 용어 후보를 LLM 으로 뽑는 작업(`llm_candidates`)의 값입니다. 다음 밤부터 반영됩니다. 후보는 [용어 후보](ontology_candidates.md)의 목록에 나오고, 승인하기 전에는 어디에도 쓰이지 않습니다.

```json
{"enabled": true, "open_limit": 500, "docs_per_night": 50, "retry_days": 90}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `enabled` | 뽑을지 | `true` · `false` |
| `open_limit` | 대기 중인 검토 할 일이 이만큼이면 그날은 멈춤. 사람이 낸 용어 요청은 세지 않습니다 | 1 ~ 100000 |
| `docs_per_night` | 하룻밤에 보는 문서의 수 | 1 ~ 1000 |
| `retry_days` | 반려한 후보를 다시 내지 않는 날 | 0 ~ 3650 |

- 모든 칸이 있어야 합니다. 기본값 500 은 04 ERD v2.5 464줄이고, 나머지 둘은 백엔드가 정한 값입니다.
- **켜 두어도 외부로 나가는 것은 없습니다.** 파이프라인 서버에 LLM 주소가 없거나 전송 정책이 이 쓰임새(`candidate_extraction`)를 열지 않았으면 아무것도 보내지 않습니다. A급 문서와 법령은 정책과 상관없이 보내지 않습니다.

### 3.24 `model_ranking`

답변이 찾은 후보의 차례를 정하는 자리에 어느 모델을 쓸지입니다. 다음 요청부터 반영됩니다. 검색 화면은 늘 규칙(3.21 의 합치기)을 씁니다.

```json
{"champion": null, "shadow": null}
```

| 칸 | 뜻 |
|---|---|
| `champion` | 실제로 쓰는 모델. `null` 이면 규칙 |
| `shadow` | 점수만 내어 답변 기록에 남기고 답에는 쓰지 않는 모델 |

- 모델은 `{"version": 3, "sha256": "…"}` 로 적습니다. MLflow 에 등록된 판의 번호와 모델 파일의 해시입니다.
- **저장할 때 `422`**: 표에 없는 판, 해시가 다른 판, 관문을 지나지 않은 판, 보는 숫자가 이 서버의 코드와 다른 판. 지금 제품에는 모델이 없고 볼 숫자도 정하지 않아, 어떤 판도 저장되지 않습니다.
- **저장은 됐지만 쓰이지 않으면** 응답에 `warnings` 가 더해집니다: `WARN:MODEL_NOT_USED:model_ranking:champion:tuning`(설정 · 자리 · 까닭). 임베딩 모델이나 `search_tuning` 이 배운 때와 다르면 이렇게 되고 규칙이 답합니다. `search_tuning` 을 저장한 응답에도 나옵니다. 없으면 이 칸이 없습니다.
- 앞 판으로 되돌리려면 앞의 값을 다시 저장합니다. 감사는 `policy_update` 한 줄입니다.

### 3.25 `model_gate`

새 모델이 등록되려면 지금 것보다 얼마나 나빠도 되는지입니다. 관문(`scripts/model_gate.py`)이 부를 때마다 읽습니다.

```json
{"not_refused_may_rise": 0, "may_drop": {"recall": 0.0, "answer_points": 0.0, "faithfulness": 0.0}, "compute_ms_p95": 10}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `not_refused_may_rise` | 근거가 없는 질문에 거절하지 않은 수가 늘어도 되는 만큼 | 0 ~ 100 |
| `may_drop.recall` · `answer_points` · `faithfulness` | 찾은 비율 · 요점 포함률 · 충실도가 내려가도 되는 폭 | 0 ~ 1 |
| `compute_ms_p95` | 모델의 계산 시간(ms, 느린 쪽 5%) | 1 ~ 50 |

- 기본값의 원문은 MLOps 설계초안 v0.2 295 · 296 · 300줄입니다. 찾은 비율과 충실도는 원문이 없어 같은 뜻으로 0 입니다.
- **설정으로 풀 수 없는 것**: 볼 수 없는 문서, 섞인 법령, 지난 판, 학습 자료의 A급이 하나라도 있으면 늘 막습니다.

### 3.26 `training_data`

검수자가 표시한 답변([신고](feedback.md) 5절)으로 학습 자료를 만들지입니다.

```json
{"enabled": false}
```

- 켜면 표시된 답변의 계산 기록이 `answer_record.keep_days`(3.13)가 지나도 남습니다. 길어도 그 신고의 분기가 DB 를 떠날 때(`retention_policy.audit_db_keep_quarters`)까지입니다. **끄면 `keep_days` 가 지난 표시 답변의 계산 기록을 다음 밤에 지우고, 되돌릴 수 없습니다.**
- 자료에는 순위와 점수, 표시만 있고 질문 · 답변 · 문서 번호 · 사용자는 없습니다. A급이나 B급이 하나라도 있는 답변과, Golden QA 후보와 같거나 비슷한 질문은 뺍니다.
- **알아 둘 것**: 자료를 만드는 프로그램의 DB 계정은 표시된 질문의 글을 읽습니다. 번호와 차례로는 누가 물었는지 이어지지 않지만, 그 글로 다시 찾아 감사 기록과 맞춰 보면 이어질 수 있습니다.

### 3.27 `offboarding_purge`

퇴사한 사람의 이메일 · 사번을 문서에서 지우는 밤 작업(`purge_offboarded`)의 값입니다. **지운 것은 되돌릴 수 없습니다.** 사람의 이름은 지우지 않습니다. 다음 밤부터 반영됩니다.

```json
{"enabled": true, "reasons": ["access_end_date_expired", "resigned"], "wait_days": 30, "min_digits": 8, "max_documents": 20}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `enabled` | 지울지. 끄면 폐기하지 않습니다 | `true` · `false` |
| `reasons` | 계정을 막은 기록의 사유 가운데 퇴사로 볼 것. 여기 없는 사유의 계정은 지우지 않고 건수로 알립니다(휴직일 수 있음) | 1개 이상, 각각 100자까지, 겹치지 않게 |
| `wait_days` | 계정이 꺼진 날과 지우는 날 사이에 온전히 두는 날의 수. 30 이면 12월 1일에 꺼진 사람은 1월 1일 밤에 지웁니다. **0 이면 꺼진 다음 날 밤에 지웁니다** | 0 ~ 365 |
| `min_digits` | 숫자뿐인 사번은 이 자릿수부터 찾습니다. 짧으면 금액 · 전화번호와 겹칩니다 | 7 ~ 20 |
| `max_documents` | 한 사람의 값이 든 문서가 이보다 많으면 하나도 지우지 않고 알립니다. 공용 메일함일 수 있습니다 | 1 ~ 100000 |

- **줄이거나 더하기 전에 알아야 할 것**: `wait_days` 를 줄이거나 `reasons` 를 더하면 이미 꺼져 기다리던 사람에게도 바로 듣습니다. 새 날수가 지난 사람의 값은 다음 새벽 묶음(기본 03:00)에서 지워지고 되돌릴 수 없습니다. 저장하기 전에 꺼진 계정 가운데 되살릴 사람이 없는지 봅니다.
- 모든 칸이 있어야 합니다. `reasons` 의 기본값은 이용 종료일이 지나 꺼진 것(`access_end_date_expired`)과 사람이 퇴사로 끈 것(`resigned`)이고, 나머지 셋은 백엔드가 정한 기본값입니다.
- **이 설정을 저장한 적이 있는 회사**에서는 `resigned` 가 들어 있지 않아, 퇴사로 꺼도 지우지 않습니다. 지우려면 `reasons` 에 더합니다.
- 바로 끌 때 고르는 까닭은 `security`(계정이 샘) · `on_leave`(휴직) · `resigned`(퇴사) 셋입니다([계정 명세](accounts.md) 5절). 까닭을 퇴사로 고치면 고친 날부터 기다리고, 퇴사에서 휴직으로 고치면 아직 지우지 않은 값은 지우지 않습니다.
- 기본 사유 `access_end_date_expired` 는 이용 종료일이 지난 계정을 새벽에 끄는 작업(`deactivate_expired`)이 남깁니다. **휴직이나 재계약 사이의 빈 기간에 종료일을 쓴 사람도 이 사유**라 되살리지 않으면 지웁니다. 지워지는 날은 계정 화면의 `personal_data_removal_on` 에 나옵니다([계정의 역할과 이용 종료일](accounts.md) 2절).
- **처음 켠 밤에는 그 앞에 나간 사람을 고르지 않습니다.** 그런 사람과 관리자가 바로 막은 사람은 운영자가 확인하고 짚습니다(`apps/rag_pipeline/offboarding/README.md`).
- 껐다 켜면 전에 고른 사람은 지금 설정에 맞을 때 이어서 하고, 꺼 둔 동안의 퇴사자는 고르지 않습니다. 사유를 빼면 이미 고른 사람도 멈춥니다.
- 활성인 사람도 쓰는 값, 흔한 값, 문서 번호와 같은 값은 설정과 상관없이 지우지 않고 알립니다.

### 3.28 `dept_grants`

다른 부서를 한시로 열어 주는 일([계정 명세](accounts.md) 8절)의 한계입니다. 저장한 뒤에 새로 여는 것부터 듣고, 이미 열린 것은 그대로입니다.

```json
{"max_days": 366}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `max_days` | 여는 첫날과 끝날을 모두 세어 며칠까지 열 수 있는지. 1 이면 그날 하루 | 1 ~ 3660 |

- 끝날은 꼭 있어야 하지만 먼 날을 적으면 늘 열린 것과 같아져 영구 권한 누적을 차단하기 위해 상한(기본 366일)을 둡니다.

### 3.29 `document_conflicts`

같은 일을 다르게 정한 두 규정([규정 충돌](conflicts.md))의 기본 우선순위와, 문서를 올릴 때 그런 조항을 찾을지입니다.

```json
{"priority": "department", "on_upload": "notify", "chunk_similarity_min": 0.35, "line_similarity_min": 0.3}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `priority` | 쌍마다 정한 값이 없을 때 어느 쪽을 따르나. `department` 부서 세칙 · `company_wide` 전사 규정 · `ask_owner` 정하지 않고 소관 부서에 확인하라고 안내 | 셋 가운데 하나 |
| `on_upload` | 올린 사규에서 현행 사규와 숫자가 다른 조항을 찾을지. `off` 찾지 않음 · `notify` 올리기는 그대로 하고 담당자의 후보로 알림 · `hold` 게시하지 않고 검수로 돌림 | 셋 가운데 하나 |
| `chunk_similarity_min` | 견줄 조각을 고르는 하한(임베딩의 닮음) | 0 초과 1 이하 |
| `line_similarity_min` | 두 줄이 같은 일을 말한다고 볼 하한(숫자를 뺀 글자의 겹침) | 0 초과 1 이하 |

- 모든 칸이 있어야 합니다. `priority` 는 다음 요청부터, 나머지는 워커가 처리하는 다음 문서부터 듣습니다.
- **`priority` 의 기본은 부서 세칙 우선입니다**(서비스 기획서 v2.0 65줄, 시나리오 v2.5 104줄, QA 기준서 65줄). 쌍마다 정한 값이 이 값을 이깁니다. 이 값은 어느 쪽이 부서 세칙인지 가를 수 있는 쌍에만 듣습니다. 인사팀 규정과 재무팀 규정처럼 둘 다 전 직원에게 공개됐고 소관이 전사 공통이 아니면 가를 수 없어, 어느 값이든 "정해지지 않음"입니다. 바꿔도 담당자에게 다시 묻지 않습니다.
- **서로 다른 부서에만 적용되는 세칙끼리는 충돌이 아닙니다**(사용자 결정 2026-12-28). 올릴 때 견주지 않고, 등록한 쌍은 `priority` 와 상관없이 "부서마다 따로 적용"으로 안내합니다.
- `on_upload` 의 기본이 `hold` 가 아니라 `notify` 인 것은 헛짚는 후보가 적지 않기 때문입니다. `hold` 로 두기 전에 [규정 충돌](conflicts.md) 6절을 봅니다. 사규를 처음 한꺼번에 올리는 동안에는 `off` 로 둡니다.
- 두 하한은 사규 46건에서 재서 고른 값입니다. **`chunk_similarity_min` 은 지금의 임베딩 모델과 문서 쪼개기에 묶여 있어, 둘 가운데 하나를 바꾸면 다시 재야 합니다.** 낮추면 헛짚는 후보가 늘고, 높이면 놓치는 것이 늡니다.
- `on_upload` 와 두 하한은 원문이 없어 백엔드가 정한 값입니다.

### 3.30 `original_reconcile`

저장소에서 원본이 밖에서 지워진 문서를 5분 대조가 언제 내릴지입니다. 무엇을 견주고 어떻게 내리는지는 `architecture/pipeline.md` §5.1 입니다. 다음 대조(5분 안)부터 듣습니다.

```json
{"close_removed": true, "confirm_minutes": 30, "max_removed": 5}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `close_removed` | 원본이 지워진 문서를 내릴지. 끄면 세고 알리기만 합니다 | `true` · `false` |
| `confirm_minutes` | 지운 흔적이 남지 않는 저장소(폴더)에서 이만큼 계속 없을 때 지운 것으로 봅니다. 삭제 표시가 있는 S3 는 기다리지 않습니다 | 10 ~ 1440 |
| `max_removed` | 24시간에 저절로 내리는 문서의 수. 이미 내린 것과 지금 없는 것을 합쳐 이보다 많으면 **한 건도 내리지 않고** 알립니다 | 1 ~ 1000 |

- 모든 칸이 있어야 합니다. 밖에서 지운 원본의 문서를 자동으로 내리는 정책이며, `confirm_minutes` 와 `max_removed` 는 백엔드가 정한 기본값입니다.
- **설정으로 끌 수 없는 것**: 견준 문서의 절반 이상이 없으면 내리지 않습니다. 저장소의 가장 새 파일보다 나중에 접수된 원본이 흔적 없이 없어도 내리지 않습니다. 지운 것보다 저장소의 자리가 틀렸거나 옛것일 때가 많습니다.
- **저장소를 백업으로 되돌리기 전에 `close_removed` 를 `false` 로 저장합니다.** 백업 뒤에 고친 문서가 지워진 것으로 보입니다.
- 이 기능이 든 워커를 처음 띄울 때도 먼저 `false` 로 저장하고, `python -m rag_pipeline.original_reconcile` 이 보여 주는 수가 설명되면 켭니다.

### 3.31 `auto_classify`

예전 공유 폴더의 문서를 한꺼번에 옮길 때(`python -m rag_pipeline.batch_import`, `architecture/pipeline.md` §3.5) 종류와 부서를 짐작하는 기준입니다. 이관 명령이 부를 때마다 읽습니다. 업로드 화면으로 올린 문서에는 듣지 않습니다.

```json
{
  "min_confidence": 0.6, "sensitive_depts": ["HR", "FIN"], "sensitive_share": 0.2, "publish_clear": true, "hold_dept": "COMMON",
  "hold_words": ["정리해고", "기밀", "대외비", "비공개"],
  "rule_title_words": ["규정", "규칙", "세칙", "내규", "지침"], "form_title_words": ["양식", "서식", "신청서"]
}
```

| 칸 | 뜻 | 범위 | 기본값의 원문 |
|---|---|---|---|
| `min_confidence` | 부서의 신뢰도가 이보다 낮으면 보류 | 0.5 ~ 1 | 04 ERD v2.1 64 · 65줄 |
| `sensitive_depts` | 이 부서의 문서로 보이면 늘 보류 | 부서 코드 0 ~ 50개 | 04 ERD v2.1 64 · 701줄 |
| `sensitive_share` | 다른 부서 문서라도 위 부서들의 말이 이 몫 이상 섞였으면 보류 | 0 ~ 1 | 원문 없음 |
| `publish_clear` | 분명한 문서를 바로 게시할지. 끄면 분명해도 검수를 기다립니다. 파일 형식은 가리지 않습니다 | `true` · `false` | 04 ERD v2.1 65줄 |
| `hold_dept` | 보류한 문서를 두는 부서 | 부서 코드 하나 | 원문 없음 |
| `hold_words` | 폴더 · 파일 이름, 제목, 본문, 머리글 가운데 어디든 있으면 보류할 말 | 0 ~ 50개, 각각 2 ~ 40자 | 원문 없음 |
| `rule_title_words` | 제목이 이 말로 끝나면 사규 | 같음 | 원문 없음 |
| `form_title_words` | 제목에 이 말이 있으면 표준 양식. 사규보다 먼저 봅니다 | 같음 | 원문 없음 |

- 모든 칸이 있어야 합니다. 목록에는 같은 값을 두 번 넣지 못하고, 낱말의 앞뒤에 빈칸이 있으면 `422` 입니다. 낱말은 띄어쓰기를 무시하고 찾습니다. 그래서 `대외비` 가 "대외 비용"에도 걸려 보류될 수 있습니다.
- **`hold_dept` 에는 직원이 없어야 합니다.** 보류한 문서는 사람이 부서를 정할 때까지 이 부서에만 열리기 때문입니다. 소속이나 겸직이 그 부서이고 꺼지지 않은 계정이 있으면 `422`(`error.field = value.hold_dept`)입니다. 없는 부서 코드도 `422`, `PUBLIC` · `ALL_EMP` · `*` 도 `422` 입니다. **끈 부서도 `422`** 입니다. 이관이 멈추기 때문입니다. 그래서 이 부서는 [부서 관리](departments.md)에서 끌 수도 없습니다(`409 HOLD_DEPT`).
  - **저장한 뒤 그 부서로 사람을 발령하는 것은 막지 못합니다.** 보류한 문서를 모두 정리할 때까지 발령하지 않습니다.
- **이 설정을 저장한 회사에서만 이관 명령이 실제로 넣습니다.** 저장한 적이 없으면 기본값으로 확인만 되고, `--apply` 는 거부됩니다. 기본 보류 부서 `COMMON` 에 직원이 있는지 회사가 보고 정하게 하려는 것입니다. 기본값 그대로여도 한 번 저장합니다.
- 설정에 없는 것: `극비` 로 보이는 파일은 넣지 않습니다. 옮겨 온 문서의 등급은 `B` 하나입니다(A급은 짐작하지 않음, 경계 계약 1.2). 바꿀 수 없습니다.

### 3.32 `builder_limits`

사규 빌더가 받는 글의 길이와 개수입니다. 다음 요청부터 듣습니다. 기본값과 까닭은 `architecture/builder.md` 5.3 입니다.

```json
{
  "instructions_max_chars": 1000, "sources_max_items": 10, "sections_max_items": 50, "heading_max_chars": 200,
  "section_text_max_chars": 4000, "evidence_max_chars": 12000, "markdown_max_chars": 20000
}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `instructions_max_chars` | 요청 사항의 글자 수 | 100 ~ 200,000 |
| `sources_max_items` | 고르는 근거의 수(양식 · 사규 · 법령의 합). 발행할 때는 그 가운데 문서의 수 | 1 ~ 200 |
| `sections_max_items` | 조항의 수 | 1 ~ 200 |
| `heading_max_chars` | 조항 제목 · 요약 각각의 글자 수 | 100 ~ 200,000 |
| `section_text_max_chars` | 조항 하나의 글자 수 | 100 ~ 200,000 |
| `evidence_max_chars` | 조항 하나를 만들 때 LLM 에 보낼 근거의 합 | 100 ~ 200,000 |
| `markdown_max_chars` | 완성본의 글자 수 | 100 ~ 200,000 |

- 모든 칸을 정수로 보냅니다. 범위는 원문이 없어 백엔드가 정한 값입니다.
- **지금 듣는 것은 `sources_max_items` 하나입니다.** 사규 빌더로 발행할 때([문서 올리기](ingestion_uploads.md) 2절) 봅니다. 나머지 여섯은 초안을 만드는 빌더 API 가 생기면 듣습니다.
- `markdown_max_chars` × 3 + 4,096 이 `request_limits.max_body_bytes`(3.7)보다 크면 그것도 함께 올립니다. 한글은 한 글자가 3바이트라, 올리지 않으면 글자 수 안의 완성본도 점검에서 `413` 이 됩니다. 저장할 때 막지 않습니다.

### 3.33 `pack_gate_mode`

업무 팩을 바꿀 때 `pack_gate`(3.22)의 기준에 못 미친 팩을 자동으로 막을지입니다. 다음 전환부터 듣습니다.

```json
{"enforce": false}
```

| `enforce` | 평가가 없거나, 정한 날이 지났거나, 기준에 못 미치면 |
|---|---|
| `false`(기본) | 사유를 적어야 바꿀 수 있습니다. 감사에 `forced: true` 와 사유가 남습니다 |
| `true` | 사유를 적어도 바꿀 수 없습니다(`409`) |

- 기본값은 `false` 입니다. 켜는 것은 운영 승인 뒤에 시스템 관리자가 합니다. 서버는 승인 여부를 별도로 묻지 않습니다.
- 볼 수 없는 문서가 나왔거나 법령이 섞인 평가는 이 값과 상관없이 늘 막습니다(3.22).
- **켜기 전에 팩마다의 결과를 봅니다.** 지금 셈으로 켜면 기준에 못 미치는 팩이 막힐 수 있습니다. 평가를 한 번도 넣지 않은 회사에서 켜면 어느 팩으로도 바꿀 수 없고, 넣은 평가도 `pack_gate.evaluation_days` 가 지나면 다시 막힙니다. 평가를 넣는 법과 인용 정확도를 세는 법은 [설정 명세](settings.md) 3.3 입니다.
- 막히면 이 값을 다시 `false` 로 두고 사유를 적어 바꾸거나, 평가를 다시 재서 넣습니다.
- 업무 팩 전환은 서버 재인증을 거칩니다([설정 명세](settings.md) 3.2). 재인증은 `dev` 에 들어 있습니다(#224).
- 설치할 때 넣은 줄이 있어 저장한 적이 없어도 `version` 이 `0` 이 아닐 수 있습니다. 조회한 `version` 을 그대로 보냅니다.

### 3.34 `capture`

화면 캡처에서 글자를 뽑는 기능([명세](capture_text.md))입니다. 다음 요청부터 듣습니다.

```json
{"enabled": true, "max_bytes": 5242880, "code_prefixes": ["ERR-"]}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `enabled` | 이 기능을 쓸지. 켜도 글자 읽기 서버가 없으면 꺼져 있습니다 | `true` · `false` |
| `max_bytes` | 그림 한 장의 크기 | 1 ~ 10,485,760(10MiB) |
| `code_prefixes` | 오류 코드로 볼 앞글자. 비우면 코드를 찾지 않고 글만 돌려줍니다 | 20개까지. 영문자로 시작하고 영문 · 숫자 · `-` · `_` 로 20자까지, 겹치지 않게 |

- 기본값 `ERR-` 는 시나리오 115줄이고, 크기와 범위는 원문이 없어 백엔드가 정한 값입니다.
- **앞글자는 회사의 시스템이 쓰는 대로 적습니다.** 예: 그룹웨어가 `ERR-9417`, 회계 시스템이 `E1023` 을 쓰면 `["ERR-", "E"]`. 대소문자를 가립니다. `-` · `_` 로 끝나지 않는 앞글자는 바로 뒤에 숫자가 올 때만 코드로 봅니다(`E` 가 `Employee` 를 잡지 않음). 한글 앞글자는 되지 않습니다.
- `max_bytes` 를 올리면 앞단(nginx)의 본문 상한도 그만큼 되어야 합니다. 앞단이 작으면 앞단이 먼저 `413` 을 냅니다.
- 설정에 없는 것: 그림을 저장하지 않는 것, 회사 밖으로 보내지 않는 것, 승인된 계정만 쓰는 것. 바꿀 수 없습니다. 뽑은 글의 개인정보를 가릴지는 질문과 같이 `input_pii_policy.questions`(3.4)를 따릅니다.
- 모든 칸이 있어야 합니다. 범위를 벗어나거나 모르는 칸이 있으면 `422` 입니다.

### 3.35 `scan`

스캔한 PDF 의 글자를 그림에서 읽을지입니다. 문서 처리 워커 · 이관 명령 · 퇴사자 폐기가 일할 때마다 읽으므로 다음 문서부터 듣습니다.

```json
{"enabled": true, "max_pages": 100, "timeout_seconds": 600}
```

| 칸 | 뜻 | 범위 |
|---|---|---|
| `enabled` | 그림에서 읽을지. 켜도 글자 읽기 서버가 없으면 꺼져 있습니다 | `true` · `false` |
| `max_pages` | 문서 하나에서 그림으로 읽는 쪽수. 넘으면 `DATA:CONVERT_SCAN_TOO_MANY_PAGES` | 1 ~ 600 |
| `timeout_seconds` | 문서 하나의 그림을 읽는 시간의 합(초). 넘으면 `DATA:CONVERT_SCAN_TIMEOUT` | 10 ~ 3600 |

- 기본값과 범위는 원문이 없어 백엔드가 정한 값입니다.
- 끄거나 글자 읽기 서버가 없으면, 글자가 하나도 없는 PDF 는 `DATA:CONVERT_SCANNED` 로 실패하고 글자가 있는 쪽과 섞인 PDF 는 읽지 못한 쪽을 `WARN:CONVERT_UNREAD_PAGE` 로 알립니다.
- `upload_formats.max_pages` · `timeout_seconds`(3.12)와 따로 셉니다. 그림을 읽는 시간은 글로 바꾸는 시간에 들지 않습니다.
- **`timeout_seconds` 를 길게 잡으면 뒤에 올린 Word · 한글 · PDF 와 밤의 퇴사자 폐기가 그만큼 기다립니다.** 한 번에 문서 하나만 바꾸기 때문입니다.
- 설정에 없는 것: 그림에서 읽은 문서를 늘 사람이 본 뒤에 게시하는 것, 그림을 저장하지 않는 것, 회사 밖으로 보내지 않는 것. 바꿀 수 없습니다.
- 모든 칸이 있어야 합니다. 범위를 벗어나거나 모르는 칸이 있으면 `422` 입니다.

### 3.36 `question_words`

AI 답변이 질문을 가르는 규칙(개인 조회 · 처리 현황 · 절차, `architecture/rules.md`)에 회사가 쓰는 말을 더합니다. 다음 질문부터 듣습니다.

```json
{"leave": [], "money": [], "case": [], "procedure": []}
```

| 칸 | 뜻 | 예 | 그 말로 물으면 |
|---|---|---|---|
| `leave` | 휴가의 이름 | `안식월` | "남은 안식월 며칠이야?"의 근거가 없으면 근태 메뉴를 안내함. "안식월 신청 승인됐어?"는 규정에서 찾지 않고 바로 전자결재를 안내함 |
| `money` | 내 금액 · 내역의 이름 | `복지포인트` | "복지포인트 얼마 남았어?"의 근거가 없으면 기본 안내 문구를 붙임 |
| `case` | 처리 현황을 묻는 대상 | `워크숍 신청서` | "워크숍 신청서 승인됐어?"를 규정에서 찾지 않고 바로 안내함 |
| `procedure` | 절차를 묻는 말 | `진행 절차` | 앞뒤 단계의 문서를 함께 찾음. 영문은 대소문자를 가리지 않음 |

- 기본값은 네 칸 모두 빈 목록입니다. 칸마다 50개까지, 낱말은 2 ~ 40자이고 앞뒤에 빈칸이 없어야 하며 같은 낱말을 두 번 넣지 못합니다. 길이와 개수는 원문이 없어 `auto_classify` 의 낱말(3.31)과 같게 두었습니다.
- **더하기만 합니다.** 기본 낱말을 빼는 칸은 없습니다. 기본 낱말은 서버의 규칙 파일에 있습니다.
- 글자 그대로 봅니다. 정규식으로 읽지 않습니다. 띄어 쓴 낱말은 붙여 써도 맞습니다.
- 네 칸이 모두 있어야 합니다. 빠지거나 모르는 칸이 있으면 `422` 입니다.

### 3.37 `index_profile`

사내 문서를 검색용 조각으로 쪼개는 숫자입니다. **사내 문서의 조각이 하나도 없을 때만 바꿀 수 있습니다.** 기본값은 메인기획의 조각 규격(경계 계약 5.3)이고 그대로 두면 결과가 규격과 같습니다.

```json
{
  "chunking": {
    "target_min_chars": 280, "target_max_chars": 880, "short_unit_chars": 220, "orphan_tail_chars": 150, "tail_merge_max_chars": 1050,
    "table_max_chars": 1100, "heading_extra_chars": 250, "tiny_chars": 40, "body_min_tokens": 250,
    "law_lead_max_chars": 120, "law_lead_min_chars": 12, "lead_repeat_max_chars": 40, "lead_repeat_prefix_chars": 15
  }
}
```

| 칸 | 뜻 |
|---|---|
| `target_min_chars` · `target_max_chars` | 앞 조각이 앞의 글자 수보다 짧으면 다음 단위와 합침. 합쳐도 뒤의 글자 수까지 |
| `short_unit_chars` | 지금 단위가 이보다 짧아도 합침 |
| `orphan_tail_chars` · `tail_merge_max_chars` | 앞의 글자 수보다 짧은 끝 조각은 뒤의 글자 수까지 이웃에 붙임 |
| `table_max_chars` | 표는 여기까지 한 조각에 담고, 넘으면 행 단위로 나눔 |
| `heading_extra_chars` · `tiny_chars` | 제목 줄이나 `tiny_chars` 보다 짧은 조각을 이웃에 붙일 때 `table_max_chars` 에 더하는 여유 |
| `body_min_tokens` | 머리가 길어도 본문이 갖는 가장 적은 토큰 |
| `law_lead_max_chars` · `law_lead_min_chars` | 법령의 나뉜 조문에 붙이는 첫 줄의 길이. 첫 줄이 뒤의 글자 수보다 짧으면 붙이지 않음 |
| `lead_repeat_max_chars` · `lead_repeat_prefix_chars` | 첫 조각이 첫 줄을 되풀이할 뿐인지 보는 길이 |

- 열세 칸이 모두 있어야 하고 각각 1 ~ 10000 입니다(위 끝은 원문 없음). `target_min_chars` < `target_max_chars` ≤ `tail_merge_max_chars` ≤ `table_max_chars` 여야 합니다. 어기면 `422` 입니다.
- **조각이 생긴 뒤에 다른 값을 저장하면 `409`(`error.detail.reason = REINDEX_REQUIRED`)입니다.** 값 그대로의 저장은 됩니다. 모든 문서를 다시 쪼개는 작업은 아직 없습니다.
- **지식 팩을 넣기 전에 저장합니다.** 팩의 문서도 사내 문서 조각이라, 첫 팩을 넣는 순간 숫자가 굳습니다. 회사의 숫자가 규격과 다르면 팩의 문서도 그 숫자로 다시 쪼개고 벡터를 이 서버에서 계산합니다. 임베딩 서버가 있어야 합니다. 법령은 조각이 생긴 것으로 세지 않습니다.
- 임베딩 입력의 토큰 상한은 여기에 없습니다. 모델마다 달라 `EMBED_MAX_TOKENS` 와 모델 교체가 정합니다(경계 계약 3.5).

## 4. 저장과 감사

- 저장과 감사 로그 `policy_update` 한 줄은 한 트랜잭션입니다. 감사를 남기지 못하면 저장하지 않습니다(`503`).
- 감사에는 `key`, 바뀌기 전후의 판과 값 전체, 가린 사유, `trace_id` 가 남습니다. 저장한 적이 없던 설정의 "바뀌기 전" 은 기본값입니다. 옛 설정을 바꿔 읽던 중이면 그 바꾼 값이고, 옛 값이 틀려 바꿀 수 없었으면 저장돼 있던 글 그대로입니다.
- 같은 판으로 두 사람이 동시에 저장하면 한 사람만 성공하고 다른 사람은 `409` 입니다.
- `422` · `409` · `400` 으로 끝난 요청은 값도 감사도 남기지 않습니다. 같은 값을 다시 저장하면 판이 오르고 감사도 한 줄 남습니다.

## 5. 오류

| 상태 · 코드 | 언제 |
|---|---|
| `400 VALIDATION_FAILED` | 사유에 막는 개인정보 |
| `401 UNAUTHENTICATED` | 로그인하지 않음 |
| `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` · `ROLE_REQUIRED` | 승인 전 · 거절 · 막힌 계정, 이용 종료일이 지난 계정, 그 설정을 고칠 권한이 없음(1절) |
| `404 NOT_FOUND` | 1절 표에 없는 키 |
| `409 CONFLICT` | `error.detail.reason = VERSION_MISMATCH`. 다시 조회해 새 판으로 보냅니다 |
| `409 CONFLICT` | `error.detail.reason = SETTING_MOVED`. 이름이 바뀐 설정입니다. `error.detail.moved_to` 의 설정을 조회해 고칩니다(3.1) |
| `409 CONFLICT` | `error.detail.reason = ROLE_IN_USE`. 빼려는 역할을 계정이나 다른 설정이 씁니다(3.16) |
| `409 CONFLICT` | `error.detail.reason = REINDEX_REQUIRED`. 이미 쪼갠 사내 문서가 있어 `index_profile` 을 바꿀 수 없습니다(3.37) |
| `422 VALIDATION_FAILED` | 넣을 수 없는 값. `error.field` 에 틀린 자리가 나옵니다(예: `value.rules.0.who.roles`). 두 칸의 크기가 맞지 않는 것처럼 값 전체의 잘못이면 `value` 이고 까닭은 `error.message` 에 있습니다 |
| `503 SERVICE_UNAVAILABLE` | DB 장애, 감사를 남길 수 없음(증분 `20261220_02` 전 DB) |

## 6. 바뀐 곳

- v1.27(2026-12-31). 계정 메뉴(`can_change_roles`)가 역할 목록과 같은 셈(3.17). 시스템 관리자는 처리 확인과 관리만, 문서 내용은 사원과 같이 전 직원 문서와 자기 부서 B · C · D급만(기본값에서 `document_view_permissions` 의 `all` 과 `roles.ADMIN.grade_a`, `review_a`, `edit_permissions` 를 모두 뺌; 회사가 필요하면 `grade_a: ["own_dept"]` 나 `all` 을 명시적으로 부여). 못 보던 문서를 관리 일로 자기에게 열지 못함(3.16 `change_a_access`). 기본값에서 시스템 관리자의 계정 일을 빼고 인사팀장(역할 · 겸직은 부서 관리자까지, 이용 종료일 · 한시 열람은 사원 · 신입)과 전사 관리자(되살리기 · 바로 끄기 등)로 정리(3.17, `dev` 병합 완료).

- v1.26(2026-12-30). `feature_permissions`(3.2)에 `edit_settings`(정책 설정) · `view_uploads`(남의 업로드 작업의 처리 여부와 장애, 부서로 나눔, 못 보는 문서의 칸은 가림). 시스템 관리자로 정해 두던 일을 회사 설정으로(`dev` 병합 완료).
- v1.25(2026-12-30). `publish_version`(3.1 의 영향 표): 접수 때의 역할 · 문서 종류 · 등급이 바뀌었거나 없으면 검수 대기(증분 `20261227_06` 안, `dev` 병합 완료).
- v1.24(2026-12-29). `input_pii_policy`(3.4)에 점수 넷(`document_score` · `hide_score` · `salary_check_score` · `salary_person_score`). 가린 모양은 `●`, 머리말의 급여는 `400` 이 아니라 검수로. `upload_formats`(3.12)에 `copy_ban_words`(증분 `20261231_13`, `dev` 병합 완료).
- v1.23(2026-12-29). 새 설정 `scan`(3.35) · `question_words`(3.36) · `index_profile`(3.37)과 `409 REINDEX_REQUIRED`(5절). `input_pii_policy`(3.4)에 `person_titles` · `questions` · `feedback` · `documents`. 신고 글은 기본으로 보지 않고, 문서는 가리지 않고 검수로 보냄. 캡처에서 읽은 글도 `questions` 를 따름(3.34). 동의어로 넓히기의 기본이 `flat`(3.21). `sync_details.pipe` 가 오는 설정에 `builder_limits`(2.2, 증분 `20261231_09` ~ `20261231_12`, `dev` 병합 완료).
- v1.22(2026-12-29). 검수를 사람마다 켜고 끔: 금지(`deny`)에 바로 게시와 전사 관리자를 적을 수 있음(3.1). `upload_formats` 의 `review` 를 없앰(3.12). 기본값에서 시스템 관리자가 올린 문서도 검수를 기다리고 자기 것은 승인하지 못함(3.1). 역할 바꾸기와 겸직의 기본을 시스템 관리자에서 인사팀장으로(3.17). 전사 관리자 역할의 값이 `COMPANY_ADMIN` 로 정해짐(3.16, `dev` 병합 완료).
- v1.21(2026-12-28). 캡처로 묻기 `capture`(3.34, 증분 `20261231_08`, `dev` 병합 완료).
- v1.20(2026-12-28). `ontology_policy` 에 추천의 하한 `recommend_overlap_min`(3.5). `manage_departments` 와 `recommend_documents_max` 가 쓰이기 시작함(3.2 · 3.5). 꺼진 부서는 `auto_classify.hold_dept` 로 저장할 수 없음(3.31, `dev` 병합 완료).
- v1.19(2026-12-28). 팩 전환의 자동 차단 `pack_gate_mode`(3.33)를 이 API 로 고침. 보관 분기가 문서 이력에도 들음(3.6, `dev` 병합 완료).
- v1.18(2026-12-28). 저장소에서 원본이 지워진 문서 `original_reconcile`(3.30), 옮겨 오는 문서의 자동 분류 `auto_classify`(3.31), 사규 빌더의 한도 `builder_limits`(3.32). 머리말의 급여는 `input_pii_policy` 와 상관없이 막음(3.4, 증분 `20261231_06`, `dev` 병합 완료).
- v1.17(2026-12-28). 규정 충돌 `document_conflicts`(3.29), 관리 화면의 새 일 `review_knowledge` · `manage_departments`(3.2), 충돌 안내 문구 셋(3.19), `recommend_documents_max`(3.5, `dev` 병합 완료).
- v1.16(2026-12-28). 계정의 새 일 셋(3.17), 역할의 일 `open_extra_a` 와 저장할 때의 경고(3.16), 퇴사로 끈 사람도 지움(3.27), 한시 열람의 한계 `dept_grants`(3.28, `dev` 병합 완료).
- v1.15(2026-12-28). 지금 코드와 맞춤: 보관 분기를 줄이면 다음 새벽에 DB 에서 떼는 것(3.6), DB 에 직접 고치면 안 막히는 것과 증분 목록(1절), 조회의 개수와 차례(2.1), 안 적어도 되는 항목(2.2). 줄이면 되돌릴 수 없는 값에 미리 알릴 것을 적음(3.6 · 3.13 · 3.20 · 3.26 · 3.27).
- v1.14(2026-12-27). `account_permissions`(3.17)에 `actions`. `offboarding_purge` 의 `wait_days` 를 날짜로 셈.
- v1.13(2026-12-27). 야간 용어 후보(3.23), 모델을 붙이는 자리 · 관문 · 학습 자료(3.24 ~ 3.26), 퇴사자 폐기(3.27). 저장 응답의 `warnings`.
- v1.12(2026-12-27). 분기 점검을 회사가 올린 문서만 하게 하고 `include_packs`(3.9)를 더함. `doc_types` 의 기본에 `standard_template` 을 더함(회사가 만든 양식도 사내 문서).
- v1.11(2026-12-27). 검색 조정 `search_tuning`(3.21)과 팩 전환의 기준 `pack_gate`(3.22). 앞에서는 서버의 환경 변수라 재시작해야 바뀌었음. 후보와 결과의 수를 원문(30 · 30 · 15)에 맞춤.
- v1.10(2026-12-27). 이상한 일을 찾는 규칙 `anomaly_rules`(3.20).
- v1.9(2026-12-27). 근거의 기준 `answer_evidence`(3.18)와 안내 문구 `answer_texts`(3.19). 앞에서는 서버의 환경 변수와 규칙 파일이었음.
- v1.8(2026-12-27). 관리 화면의 일 `feature_permissions`(3.2)이 `admin_features` 를 대신함. 감사 조회 · 사전 편집 · 내보내기 · 업무 팩 · 추천 질문을 회사가 다른 역할에도 열 수 있고, 못 보는 문서의 것은 가림. 점검하는 문서 종류 `doc_types`(3.9).
- v1.7(2026-12-27). 문서 보기(3.15), 역할(3.16), 역할 바꾸기(3.17)를 더함. 역할은 네 값이 아니라 회사가 정함. 권한 설정을 고치는 사람을 역할로 나눔. 볼 수 없는 문서는 관리하지 못함. 부서 관리자의 기본값에서 존재 공개 표시를 뺌.
- v1.6(2026-12-26). `document_workflow_policy` 를 `upload_review_permissions`(3.1)로 바꿈: 부서 · 사람 · 등급으로도 나누고, 옛 이름은 `409 SETTING_MOVED`. 화면용 `upload_rules`.
- v1.5(2026-12-26). 문서 관리 권한(3.14)을 더하고, 검수 역할의 범위를 바꾸지 못하던 제한을 없앰.
- v1.4(2026-12-26). 답변 기록(3.13)을 더함.
- v1.3(2026-12-26). 올릴 수 있는 형식(3.12)을 더함. 업로드 크기 기본값 10MiB.
- v1.2(2026-12-26). 법령 동기화(3.11)를 더함.
- v1.1(2026-12-25). 요청 한도(3.7), 답변 이력(3.8), 점검 주기(3.9), 문서 용어(3.10)를 더함. 앞의 셋은 전에 서버의 파일과 환경 변수라 재시작해야 바뀌었음.
- v1.0(2026-12-23). 구현에 맞춰 처음 씀.
