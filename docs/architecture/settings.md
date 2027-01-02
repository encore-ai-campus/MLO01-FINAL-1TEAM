# settings — 부서·지식 팩·온톨로지 사전·OJT 질문

> 아키텍처 모듈 문서 · 초안 v0.15 · 2026-12-30 · 큰 틀은 [`architecture.md`](../architecture.md), 표기는 그 문서 §0
>
> **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 적습니다. 정책 설정 전체, 용어 사전 편집 API, 고칠 추천 질문 조회, 모르는 권한 설정 기동 차단, 팩 전환 자동 차단(`pack_gate_mode`)과 평가 등록 명령, 부서·임시 조직 관리 API, 사전에 없는 용어 목록이 모두 반영돼 있습니다.

- **코드 위치**: `apps/rag_api/settings/`(APP 스냅샷 · 부서 · 사전 · OJT · 팩 전환 · PIPE 동기화 클라이언트), `apps/rag_shared/packs.py` · `apps/rag_shared/internal_http.py`(공용 파싱 · 내부 HTTPS 검증)
- **하는 일**: 부서 설정, DB 운영 설정(`system_setting`) 스냅샷 · 지식 팩 전환(§4), 온톨로지 사전 적재(§2), OJT 추천 질문 조회 · 수정(§3)
- **쓰는 데이터**: `system_setting`(`active_packs` · `public_ojt_questions` 와 정책 열: `upload_review_permissions`(앞 이름 `document_workflow_policy` 의 줄은 새 줄이 생길 때까지 바꿔 읽기만 함) · `feature_permissions`(앞 이름 `admin_features` 도 같음) · `feedback_policy` · `input_pii_policy` · `ontology_policy` · `retention_policy` · `request_limits` · `qa_history` · `document_review_cycle` · `document_terms` · `law_sync` · `upload_formats` · `answer_record` · `document_permissions` · `document_view_permissions` · `roles` · `account_permissions` · `answer_evidence` · `answer_texts` · `anomaly_rules` · `search_tuning` · `pack_gate` · `pack_gate_mode` · `candidate_extraction` · `model_ranking` · `model_gate` · `training_data` · `offboarding_purge` · `dept_grants` · `document_conflicts` · `builder_limits` · `original_reconcile` · `auto_classify` · `capture` · `scan` · `question_words` · `index_profile`, 등록부 `rag_shared/policy_settings/`), `pack_eval_run`(읽기 전용), `department`, `ontology_concept` 읽기와 편집(§5). 기존 `pack_config.json` 파일과 `.env ACTIVE_PACKS` 는 폐지됨
- **부르는 모듈**: `audit`(`policy_update` · `pack_switch` · `dict_update` · `ojt_update`), `qa`(OJT 답변 캐시 비우기. 캐시가 **아직 없음**, `qa.md` §5), PIPE 내부 동기화 경로(`POST /internal/v1/settings/sync`)
- **부르는 쪽**: 인증 모듈(요청 고정 스냅샷의 활성 팩), `knowledge_engine` · `search` · `qa` · `documents` · `feedback` · `mcp`(스냅샷 · 메모리 사전)

---

## 1. 앱 메모리에 올리는 것

| 무엇 | 원본 · 언제 올리나 | 누가 쓰나 |
|---|---|---|
| APP 설정 스냅샷 (`active_pack` · `settings_version` · `public_ojt_questions` · 부서 설정 · 정책 열) | DB `system_setting` + `department` / 앱 시작, 주기적 다시 읽기(기본 5초), 팩 전환 직후 즉시 교체 | 요청 진입 시 `request.state` 에 고정 → 인증 모듈(`AuthContext.active_pack`), OJT 보기, 검색 · 답변 · 원문 · 신고 · MCP · 화면 부서 목록 |
| PIPE 설정 스냅샷 (`active_pack` · `settings_version` · `department(dept_code, is_active)` · 정책 아홉 `upload_review_permissions` · `input_pii_policy` · `request_limits` · `upload_formats` · `document_view_permissions` · `document_permissions` · `roles` · `feature_permissions` · `builder_limits`) | DB `system_setting` + `department` 2열 / 앱 시작, 주기적 다시 읽기(기본 5초), 내부 동기화 호출(`reload`) 직후 즉시 교체 | PIPE 업로드 앱(`rag_pipeline.main`)의 인증 문맥 · 부서 입력 검사 (`rag_pipeline` 계정의 `department` 열 제한 준수) |
| 온톨로지 사전 | DB `ontology_concept` / 앱 시작, 주기적 지문 확인(기본 5초) | `knowledge_engine`(형태소 · 확장 · 개념), `search`(용어 칩 · 카드), `qa`(질문의 형태소) |

- **모르는 권한 설정이 있으면 시작하지 않습니다**(서버 · 접수 앱 · 워커). 누가 무엇을 할 수 있는지 정하는 설정의 이름은 `_permissions` 로 끝내고, 그 이름의 줄이 DB 에 있는데 이 판이 모르면 멈춥니다. 앞 판으로 되돌렸을 때 회사가 좁혀 둔 권한이 기본값대로 다시 열리는 것을 막습니다. 돌고 있는 앱은 멈추지 않습니다.
- 잃어도 되는 불변 스냅샷 캐시만 둡니다. 원본은 PostgreSQL(`system_setting` · `department` · `ontology_concept`)입니다.
- 요청 중간에 스냅샷이 바뀌어 `AuthContext.active_pack` 과 앱 상태가 어긋나며 `503` 이 나는 레이스를 막기 위해, 요청마다 진입 시점의 불변 스냅샷 참조 하나를 고정해 끝까지 씁니다.

### 1.1 정책 설정 고치기

회사가 바꾸는 값은 관리 API `PUT /admin/v1/settings/policies/{key}` 로 고칩니다([정책 설정](../api/policy_settings.md)).

| 설정 | 고치는 사람 |
|---|---|
| `roles` | 전사 관리자만. 다른 부서 A급이 열리는 자리이기 때문 |
| 이름이 `_permissions` 로 끝나는 권한 설정 | 역할에 `edit_permissions` 가 있는 사람. 기본값은 전사 관리자(`COMPANY_ADMIN`)만(시스템 관리자는 회사가 `edit_permissions` 를 부여할 때만) |
| 나머지 | 시스템 관리자 |

- 전사 관리자는 모두 고칠 수 있습니다.
- 설정마다 DB 에 한 줄이고, 고치면 그 줄을 덮어쓰고 판 번호(`version`)를 하나 올립니다. 보낸 판이 지금 판과 다르면 `409 VERSION_MISMATCH` 입니다.
- 고친 일은 이벤트 로그 `policy_update` 한 줄로 같은 트랜잭션에 남습니다. 앞뒤 값과 사유가 들어 있습니다.
- **앞 판으로 되돌리는 기능은 아직 없습니다.** 옛 값은 `policy_update` 의 `before` 에만 있습니다. 되돌리려면 그 값을 다시 저장합니다.
- `active_packs` 와 `public_ojt_questions` 는 이 API 가 아니라 §4 와 §3 의 API 로 고칩니다. 팩 전환의 자동 차단 `pack_gate_mode` 는 이 API 로 고치고, 기본은 꺼짐입니다.
- `index_profile`(문서를 쪼개는 숫자)은 사내 문서의 조각이 생긴 뒤에는 바꾸지 못합니다(`409 REINDEX_REQUIRED`). 저장과 첫 조각 넣기는 같은 잠금으로 줄 섭니다.

## 2. 온톨로지 사전 적재

- Kiwi 사용자 사전에 `ontology_concept` 중 승인·활성 개념(`status = 'approved' AND is_active`)의 `canonical_term` 과 `synonyms` 를 넣습니다. 개념의 `allowed_depts` 도 함께 올려, 동의어 확장·용어 카드에서 B급 개념은 그 부서의 B급 문서를 볼 수 있는 사람에게만 씁니다(`knowledge_engine.md` §4.3). 적재·빌더·질의가 같은 `tokenize_ko` 와 같은 사전 버전을 씁니다.
- 사전은 앱 메모리에 올립니다. 짧은 주기(기본 5초)마다 `ontology_concept` 의 지문(쓰는 열 전체의 md5, 열람 값 `security_level`·`allowed_depts` 와 출처 문서의 종류 포함)을 읽고, 올린 사전과 다르면 워커마다 다시 올립니다. 앱을 시작할 때도 읽습니다. 파이프라인이 서버를 부르는 방식(`/admin/reload-dict`)은 쓰지 않습니다. HTTP 호출 한 번은 여러 API 워커 중 하나에만 닿기 때문입니다.
- 개념의 소관 부서(`dept_owner`)가 `NULL` 이면 `COMMON`(전사 공통)으로 읽습니다. DB 열이 빈 값을 허용해서, 앱 안에서는 전사를 `COMMON` 하나로 다룹니다[백엔드 결정, 2026-12-03].
- **사전 편집**: 대표어·동의어의 추가·수정·회수는 회사 설정 `feature_permissions` 의 `edit_dictionary` 가 있는 사람이 하고 `dict_update` 를 남깁니다. 기본값은 시스템 관리자이고 전사 관리자는 늘 됩니다. 변경 요청만 내는 역할은 `ontology_policy.change_requests` 가 정하고 기본값은 부서 관리자입니다. API 는 `docs/api/ontology_concepts.md` · `ontology_candidates.md` · `ontology_requests.md`.
- **사전에 없는 용어**(06 데이터 명세 43 · 71줄): 문서의 머리말에 용어로 적었는데 사전에 없는 말을, 적은 문서가 많은 순으로 보여 줍니다(`unregistered_terms.py`, [용어 사전](../api/ontology_concepts.md) 3.5). 판의 머리말에 남긴 용어 칸을 부를 때마다 읽습니다. 저장하지도 할 일로 올리지도 않습니다. 볼 수 있는 문서만 세고 A급과 외부 참고 사례는 뺍니다.

## 3. OJT 추천 질문

- **보기(`GET /api/v1/ojt/questions`)**:
  - 승인(`ACTIVE`) 직원: 요청자 주 부서의 `department.ojt_questions_json`(`audience = "department"`). 주 부서가 없으면 빈 목록. 질문을 누르면 일반 `qa.answer` 에 `from_ojt: true` 를 붙여 호출하며(붙이지 않아도 주 부서의 추천 질문과 글자가 같으면 같은 것으로 봄), 서버는 읽는 갈래를 `Gate.DERIVE`(`rag_shared/policy/protection.py`)로 바꿔 검색 · 고른 문서 · 절차 그래프 모두에서 A급을 제외합니다. 그 사람이 볼 수 있는 A급도 빠집니다.
  - 비로그인 · `system` 주체 · 승인 전(`PENDING` · `REVISION_REQ`) · 거절(`REJECTED`): `system_setting('public_ojt_questions')` 의 D급(`PUBLIC`) 온보딩 질문 3~5선(`audience = "public"`). 누르면 검색 API(`POST /api/v1/search/documents`)로 보냅니다.
- 신입은 승인 때 정한 역할 `NEW_HIRE` 로만 판정합니다(7-04). 역할별 노출 방식은 화면이 정합니다(P1).
- 초기값은 부서별 시드(`department.ojt_questions_json`)와 공개 추천 질문 4선 시드(`system_setting('public_ojt_questions')`)입니다.
- **누가 고치는지**는 회사 설정 `feature_permissions` 가 정합니다(`edit_dept_questions` · `edit_public_questions`). 기본값은 시스템 관리자가 공개 질문과 모든 활성 부서, 부서 관리자가 자기 주 부서입니다. 전사 관리자는 늘 됩니다.
- **고칠 질문 조회**(`GET /admin/v1/ojt/questions`): 그 사람이 고칠 수 있는 질문만 줍니다. 스냅샷이 아니라 DB 에서 바로 읽습니다.
- **운영 중 수정**:
  - 부서 질문(`PUT /admin/v1/departments/{dept_code}/ojt-questions`): 고칠 수 있는 활성 부서만(폐지 부서와 고칠 수 없는 부서는 `404`). 제안·승인 흐름 없이 바로 반영합니다.
  - 공개 질문(`PUT /admin/v1/ojt/public-questions`): 3~5개.
  - 두 경로 모두 공용 입력 검증(NUL 거부 → NFC·앞뒤 공백 제거 → 빈 항목 거부 → 길이 → 중복 제거 → 개수 범위)을 쓰고 이벤트 로그 `ojt_update` 한 줄을 바꾸기와 같은 트랜잭션에 남깁니다(`audit.md` §2, 사용자 결정 2026-12-20). 운영 로그에 같은 일을 다시 쓰지 않습니다.
- 읽기 단계(`departments.load()` · `public_ojt_questions` 로더)에서 손상된 JSONB 항목을 공용 정제 함수로 걸러 OJT 보기와 QA `suggested_questions` 가 같은 규칙을 씁니다.
- 용어 해설은 `search.md` §4 입니다.

## 4. 지식 팩 전환

- **활성 팩 정본 (`system_setting`)**
  - 기존 `pack_config.json` 파일 저장을 공식 폐지하고 PostgreSQL `system_setting` 테이블(`setting_key = 'active_packs'`)에 저장합니다.
  - 업무 팩은 하나만 켭니다(13-04 의 `:current_active_pack`). 여러 팩을 함께 켜는 것(13-02)은 메인기획에 묻지 않았고, 필요해지면 확인한 뒤 넓힙니다. 검색 SQL 은 04 §4 처럼 팩 목록(`ANY(:active_packs)`)을 받으므로 넓힐 때 "하나" 검사만 풉니다.
  - `.env` 의 `ACTIVE_PACKS` 는 더 이상 사용하지 않습니다. 초기 시드(`{"active_pack": "it_service", "active_packs": ["base", "it_service"]}`)는 DB 증분/정본 DDL 이 채우며, 기동 시 `system_setting('active_packs')` 키가 없으면 즉시 실패합니다(구 `.env` 에 `ACTIVE_PACKS` 가 남아 있더라도 기동을 막지 않고 무시하며 운영 로그에 1회 안내). 재시작 뒤에도 DB 에 저장된 최신 활성 팩이 유지됩니다.
  - 검색은 `knowledge_pack IN ('base', 활성 팩)` 으로 거릅니다. 비활성 팩 문서는 지우지 않습니다. `benchmark` 팩은 일반 검색에서 뺍니다. 고를 수 있는 업무 팩은 들어 있는 문서에서 나오므로, 도메인 특화팩을 넣어야 목록에 보입니다.
  - **외부 법령 독립 운용**: 외부 법령(`law_reference` · `law_chunk`)은 정기 동기화(`law_sync`)로 자동 갱신되는 전사 공통 보조 채널이므로 팩 전환 동기화 대상이 아닙니다. PIPE 문서 처리 워커(`rag_pipeline.worker`) 역시 문서별 `knowledge_pack` 으로 처리하므로 팩 전환 동기화 대상에서 제외합니다.
- **전환 · 검증 게이트 (`PUT /admin/v1/packs/active`)**
  - 조회와 전환은 회사 설정 `feature_permissions` 의 `manage_packs` 가 있는 승인된 사람이 합니다. 기본값은 시스템 관리자이고 전사 관리자는 늘 됩니다. 화면은 역할 이름이 아니라 이 권한으로 메뉴를 보입니다.
  - **비밀번호를 다시 확인한 뒤에만 바꿉니다**(`dev`, #224): 로그인 모듈이 지금 세션의 사람에게만 30초짜리 허가를 한 번 주고, 전환 요청이 그 허가를 씁니다. 허가가 없거나 맞지 않으면 전환 검증 전에 `403 REAUTH_REQUIRED` 이고 아무것도 바꾸지 않습니다. **재인증은 본인 확인만 합니다**: 세션의 주인 · 활성 · 로컬 계정 · 비밀번호 · 회수와 만료 · 허가 한 번만. 역할은 보지 않습니다. 누가 팩을 바꿀 수 있는지는 재인증 요청과 전환 요청이 함께 거치는 라우트의 권한 한 곳이 봅니다(회사 설정 `feature_permissions` 의 `manage_packs`). 그래서 재인증 뒤에 권한이 회수되면 전환에서 막힙니다(12-30 사용자: #237 검토 요청 반영).
  - 대상 팩 유효성(`available_packs` 포함, `base` · `benchmark` 금지)을 확인한 뒤, 트랜잭션 안에서 `system_setting('active_packs')` 행을 `FOR UPDATE` 로 잠그고 DB 최신값 기준으로 무변경(`200`) · 전환을 판정합니다.
  - 전환 전 `pack_eval_run` 의 최근 며칠(DB `NOW()` 기준) 평가 종류마다 최신 행 하나씩(평가한 때가 같으면 `detail_json.last_finished_at` 이 늦은 것)으로 품질 기준(날과 기준은 회사 설정 `pack_gate`, 기본 14일 · `Recall@5 ≥ 0.85` AND `Citation Precision ≥ 0.90`, `retrieval` 단독은 `Recall@5` 만, 필수 지표 `NULL` 은 미달)과 보안 기준(`acl_leak_count = 0` AND `law_mix_count = 0`, 위반 시 강제 전환도 차단)을 검사합니다. `system_setting('pack_gate_mode').enforce` 가 `false` 면 미달/없음/만료 시 사유(`reason_pii` 공용 2단계 검사)를 받아 강제 전환을 허용하고, `true` 면 자동 차단합니다. 기준과 `enforce` 는 스냅샷이 아니라 이 트랜잭션에서 DB 를 바로 읽습니다.
  - **평가를 넣는 것**은 명령 `scripts/record_pack_eval.py` 입니다(계정 `rag_batch`). 평가 스크립트 둘의 결과 파일을 읽어 팩마다 한 줄을 넣고, 이 회사에서 뜻이 없는 결과(다른 설정 · 다른 보기 규칙 · 고장 난 채 잰 것)는 거절합니다. 넣은 뒤의 판정은 전환 API 와 같은 SQL 과 같은 함수입니다. 인용 정확도는 문장마다 낱말과 수치를 규칙으로 본 것입니다. 세는 법과 거절하는 목록은 [설정 명세](../api/settings.md) 3.3 입니다.
  - 같은 트랜잭션 안에서 `system_setting('active_packs')` 갱신(`version + 1` · `updated_by`)과 `auth_audit_log` 의 `pack_switch` 감사를 함께 커밋합니다.
- **양쪽 앱 반영 확인 (APP → PIPE 내부 HTTP, 백엔드 결정 2026-12-09)**
  - 커밋 직후 요청을 처리한 APP 프로세스는 자기 스냅샷을 즉시 교체하고 원격 LLM 전송 정책을 재점검합니다(차단 예정 시 운영 로그 경고).
  - 이어서 `rag_pipeline` 업로드 앱의 내부 경로 `POST /internal/v1/settings/sync`(외부 OpenAPI 비노출, 내부 토큰 검증 + 내부 TLS)에 `{"op": "reload"}` 를 최대 3초(설정값) 기다려 호출합니다. PIPE 가 DB 를 다시 읽어 새 `version` 을 회신하면 `synced`, 옛 `version` 이면 `partial_sync`(`pipe = "stale"`), 연결 실패 · 타임아웃 · 오류 · 미설정이면 `partial_sync`(`pipe = "unreachable"`)를 반환하고 DB 전환은 되돌리지 않습니다.
  - 보기(`GET /admin/v1/packs`, 화면 `[반영 상태 다시 확인]`)는 DB `system_setting('active_packs')` 정본을 읽어 APP 스냅샷을 맞춘 뒤 PIPE 에 `{"op": "probe"}` 를 1회 호출해 최신 `status` · `sync_details` 를 반환합니다.
  - 다중 APP/PIPE 인스턴스 수렴과 미기동 복구를 위해 양쪽 앱 모두 5초 주기 DB 폴링을 유지합니다.
- **부서 표시 이름**: `department.pack_labels_json` 으로 이름만 바꿉니다. `dept_code` · `allowed_depts` 는 그대로입니다(13-03).

### 4.1 부서와 임시 조직 (서비스 기획서 v2.0 54 · 136줄, 시나리오 v2.5 150줄)

부서를 만들고 고치고 끄는 API 입니다([부서](../api/departments.md)). 코드는 `apps/rag_api/knowledge/departments.py` · `recommend.py` 입니다. 누가 하는지는 `feature_permissions` 의 `manage_departments` 이고 기본은 시스템 관리자입니다.

- **재시작 없이 퍼집니다.** 서버와 접수 앱이 부서 목록을 5초마다 다시 읽습니다(§1).
- **끄면 새 배정만 막습니다.** 문서 · 용어의 열람 부서는 새로 더하는 것만 봅니다. 판정은 `rag_shared/source_check.py` `added_depts` 한 곳이고, 올리기 · 이관 · 관리 화면 · 용어가 같이 부릅니다. 꺼진 부서의 사람과 문서는 그대로입니다.
- **문서 추천**: 부서를 만들거나 목적 · 핵심 용어 · 켜짐을 바꾸는 트랜잭션 안에서, 맞는 문서를 찾아 그 문서의 소관 부서에 할 일 `dept_recommend` 로 엽니다. LLM 을 부르지 않습니다.
  - 핵심 용어가 붙은 문서가 먼저이고, 모자라면 목적의 글로 키워드 검색한 것입니다. 뒤의 것은 한 조각이 목적의 낱말을 회사가 정한 몫 이상 담아야 합니다. 몫은 근거 부족 판정과 같은 셈이라 드문 낱말이 무겁습니다. 수와 하한은 회사 설정 `ontology_policy` 입니다.
  - 현행이고 부서 한정(B급)이고 아직 그 부서에 안 열린 문서만입니다. A급은 뺍니다.
  - 만든 사람에게는 건수도 알리지 않습니다. 볼 수 없는 문서의 수가 되기 때문입니다.
  - 답하는 쪽은 [할 일](../api/review_tasks.md) 4절입니다. 답한 것은 다시 올리지 않습니다. 맞지 않게 된 것은 목적을 다시 저장할 때와 밤 작업 `knowledge_upkeep` 이 닫습니다.
- **DB 가 막는 것**(증분 `20261231_05`): 전사 공통을 끄는 것, `PUBLIC` · `ALL_EMP` 라는 부서.

## 5. 데이터

| 테이블 | 권한 · 쓰는 컬럼 |
|---|---|
| `system_setting` | `rag_app` `SELECT, INSERT, UPDATE` / `rag_pipeline` · `rag_batch` `SELECT` (`DELETE` 전 계정 회수). 키: `active_packs`, `public_ojt_questions` 와 정책 열(머리의 "쓰는 데이터") (`setting_value`, `version`, `updated_by`, `updated_at`) |
| `pack_eval_run` | `rag_batch` `SELECT, INSERT` / `rag_app` `SELECT` (`DELETE` 전 계정 회수). `knowledge_pack`, `eval_scope`, `recall_at_5`, `citation_precision`, `acl_leak_count`, `law_mix_count`, `passed`, `evaluated_at`, `detail_json`(결과 파일의 해시, 문항과 문장의 수, 늦게 끝난 때, A · B급 문서의 수) |
| `department` | `rag_app`: `SELECT` + `UPDATE`(`ojt_questions_json` · `default_name` · `pack_labels_json` · `ad_group_name` · `mission_profile` · `focus_concept_ids` · `is_active`) + `INSERT`(증분 `20261231_05`). `dept_code` 와 `layer_group` 은 만든 뒤 못 바꾸고, 지우지 못함. `rag_pipeline`: `SELECT (dept_code, is_active, default_name)` 만(`default_name` 은 증분 `20261231_06`, 이관이 폴더 이름과 견줌) |
| `ontology_concept` | `rag_app`: `SELECT, INSERT, UPDATE`. 서버가 사전 편집 API 로 더하고 고치고 거둠. 지우지는 않음(회수는 `status = 'revoked'`). `rag_pipeline`: 팩 설치 때 `INSERT`. 칸: `canonical_term`, `synonyms`, `dept_owner`, `related_doc_ids`, `description`, `dict_version`, `knowledge_pack`, `allowed_depts`, `status` · `is_active` |

- 온톨로지 적재는 파이프라인(데이터 팩 설치·정제 후보)이 하고, 편집은 §2 의 권한이 있는 사람이 합니다.

## 6. 바뀐 곳

- 2026-12-30(v0.15). 업무 팩 재인증은 본인 확인만 하고 권한은 라우트 한 곳이 봄(§4, #237).
- 2026-12-29(v0.14). 업무 팩 전환이 비밀번호 재인증과 함께 열림(§4). `dev` #224.
- 2026-12-29(v0.13). 정책 설정의 이름을 등록부와 맞춤, `index_profile` 의 저장 규칙(§1.1).
- 2026-12-28(v0.12). 부서와 임시 조직의 관리와 문서 추천(§4.1), 사전에 없는 용어의 목록(§2), `department` 의 권한(§5).
- 2026-12-28(v0.11). 자동 차단 `pack_gate_mode` 를 정책 설정 API 로 고침(§1.1), 평가를 넣는 명령과 같은 때의 평가를 가르는 법(§4).
- 2026-12-28(v0.10). 마지막 코드(`547f03e2`)와 대조해 고침: 팩 전환 · 사전 편집 · 추천 질문의 권한은 회사 설정(§2 ~ §4), 정책 설정을 고치는 사람과 기록(§1.1), `ontology_concept` 는 서버가 쓰기도 함(§5), 추천 질문에서 A급을 빼는 자리의 이름(§3). OJT 답변 캐시를 "아직 없음"으로 바로잡음.
- 2026-12-21(v0.9). 업무 팩 전환을 서버 재인증 전까지 막음(§4).
