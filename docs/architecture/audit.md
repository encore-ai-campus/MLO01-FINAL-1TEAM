# audit — 감사 로그

> 아키텍처 모듈 문서 · 초안 v0.20 · 2027-01-02 · 큰 틀은 [`architecture.md`](../architecture.md)(이벤트 로그 전체는 §7.3), 표기는 그 문서 §0
>
> **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 설명합니다. 아래 항목(`qa_answer` · `offboarding_purge` · `original_mark`, 규정 충돌 · 지식 관계 · 부서 관리 감사, `builder_publish` · `doc_unpublish` · `doc_upload`, 지난 판 비교 `doc_view`, `audit_report`, 이용 종료일 · 되살리기 · 역할 바꾸기 감사, 응답 뒤 쓰기 상한과 `detail_hidden`, `feature_permissions`)이 모두 `dev` 에 반영되어 있습니다.

- **코드 위치**: `apps/rag_shared/audit.py`(쓰기 `record`·`try_record`, 접속 IP `client_ip`). 서버와 파이프라인 앱이 같이 씁니다. 서버가 응답 뒤에 쓰는 틀은 `apps/rag_api/audit/later.py`(§3)
- **하는 일**: "누가 무엇을 했나"를 남기고(§1~§3), 회사가 정한 사람에게 조회를 엽니다(기본값은 시스템 관리자, §4).
- **쓰는 데이터**: `auth_audit_log`(분기 파티션)
- **표기**: **[제안: 백엔드]** 는 백엔드가 정할 구현인데 아직 확정하지 않은 값, **[확인 필요: 메인기획]** 은 감사 범위(정책)라 메인기획에 물을 것입니다.

---

## 1. 이벤트 로그 하나 (`architecture.md` §7.3)

- `auth_audit_log` 는 감사 전용 표가 아니라 **사람이 사내 정보를 보고 · 올리고 · 바꾼 일의 하나뿐인 로그**입니다. 같은 일을 운영 로그 · 상태 표에 다시 쓰지 않습니다.
- 여기서 가져가는 쪽: 감사 조회 화면(§4), S3 Parquet 3년 보관, 지표 · 알림(`rag_audit_events_total` 등), 스트리밍을 켠 회사의 Debezium → Kafka → Flink(확장 경로. 보내는 액션과 칸은 `apps/rag_stream/activate.sql`).
- 운영 로그는 기술 진단만 남기고 `trace_id` 로 이 로그를 가리킵니다. 운영 로그에는 사용자 ID 가 없고, 사람이 필요하면 여기서 찾습니다.
- 정해진 시각 작업이 하는 일(정리 · 이관 · 대조)은 사람의 일이 아니라 상태 표(`pipeline_checkpoint` 등)에 남깁니다.
- 범위는 §2 의 표입니다(기본 28종(`doc_abandon` 포함)에 정책 설정 변경 `policy_update` · OJT 추천 질문 변경 `ojt_update` · Golden QA 후보 내보내기 `golden_export` · AI 답변 `qa_answer` · 사람이 계정을 짚어 폐기한 일 `offboarding_purge` · 원본이 저장소에 없다고/다시 있다고 적은 일 `original_mark` · 관계와 충돌 쌍을 등록/고침/되살린 일 `relation_update` · 부서를 만듦/고침/끈 일 `dept_update` 를 더함). 앞의 셋은 DB 감사 가드 증분 `20261220_02`, `qa_answer` 는 `20261226_04` 뒤에 받습니다. 원문 보기(`doc_view`)는 A~D 전 등급으로 넓혔고, 검색 호출은 남기지 않습니다. AI 답변은 `qa_answer` 한 줄을 남기고 회사가 끌 수 있습니다(`answer_record`). 원문을 열지 않고 답변의 근거로 A급 글을 읽은 일이 어디에도 남지 않던 것을 메웁니다. 질문 원문 · 검색어는 감사 DB 에 넣지 않고, 장애 추적은 운영 로그의 `trace_id` 로 합니다.
- 적용: 표와 감사 트리거의 허용 종류는 증분 `20261202_01`(v2.2)로 들어왔습니다. 그 뒤에 늘어난 종류는 §2 끝의 증분이 더합니다.

## 2. 액션별 규칙

| `action` | 쓰는 곳 · 계정 | 쓰는 방식(§3) | `detail_json`(`trace_id` 는 모두 공통) |
|---|---|---|---|
| `signup`·`approve`·`deactivate`·`reactivate`·`role_dept_change`·`login`·`signup_revision_requested`·`signup_reject` | 인증 모듈(보안 담당) · `rag_app` | 인증 모듈이 정함. 역할 바꾸기 · 이용 종료일 · 바로 끄기 · 되살리기 · 겸직 · 한시 열람(`rag_api`)과 새벽 끄기(`rag_batch` 가 부르는 DB 함수)는 **같은 트랜잭션** | 인증 모듈이 정함. 비밀번호 · 토큰은 넣지 않음. 역할 바꾸기는 `target_user_id` 와 `from_role` · `to_role` · `reason`(가린 값) · `trace_id`. 이용 종료일은 `role_dept_change` 에 `from_access_end_date` · `to_access_end_date`. 겸직은 `from_extra_depts` · `to_extra_depts` · `revoked_grant_ids`, 한시 열람은 `op`(`grant` · `revoke`) · `grant_id` · `dept_code` · `valid_from` · `valid_until`. 되살리기는 `reactivate` 에 `access_end_date`. **사람이 바로 끈 것은 `deactivate` 의 `reason` 에 고른 까닭의 값(`security` · `on_leave` · `resigned`), `note` 에 적은 글**: 퇴사자 폐기가 `reason` 을 값으로 읽음. 꺼진 계정의 까닭을 고친 것도 한 줄. 새벽에 저절로 꺼진 것은 `deactivate` 에 `reason = access_end_date_expired` · `access_end_date` · `source` 이고 `actor_user_id = NULL`, `trace_id` 없음 |
| `acl_denied` | 원문 열기 · 골라 묻기 · 신고 검수 · 문서 관리와 검수에서 볼 수 없는 문서를 부름 · 지식의 화면에서 볼 수 없는 문서를 부름 · 되돌리기 · 되살리기 · 역할 바꾸기(`rag_api`) · `rag_app`, 업로드 입구(`rag_pipeline`) | 따로(서버) · 따로(입구, 접수 전이라 묶을 트랜잭션이 없음) | `doc_id`, `doc_version`(이전 판일 때), `via`(`doc_view`·`direct_view`·`archive_view`·`qa_doc_ids`·`feedback`·`rollback`·`reactivate`·`upload`·`builder_sources`(사규 빌더로 발행하며 근거나 대신할 양식으로 적은 문서가 없거나 볼 수 없거나 게시돼 있지 않음. 막은 문서마다 한 줄)·`version_markdown`(바뀐 글 받기)·`version_original`(반려된 판의 원본 받기, `rag_pipeline`)·`review`(문서 관리의 상세 · 변경점 · 승인 · 반려 · 복원 결과에서 막힘)·`manage`(버림 · 급히 내리기 · 연장 · 종료 · 담당자 확인 · 존재 공개에서 막힘)·`acl`(열람 값 · 소관 부서의 변경과 되돌리기에서 막힘)·`account_role`(역할 바꾸기에서 막힘, `target_user_id` · `from_role` · `to_role`)·`account_end_date` · `account_reactivate`(이용 종료일과 되살리기에서 막힘, `from_role` · `to_access_end_date`)·`account_deactivate` · `account_extra_depts` · `account_dept_grant`(바로 끄기 · 겸직 · 한시 열람에서 막힘, 요청한 값. 겸직으로 다른 부서 A급이 열려 막힌 것은 `opens_extra_a` 에 그 부서들)·`account`(이용 종료일이 지난 사람의 요청, `access_end_date`)·`knowledge`(관계 · 충돌 쌍 · 충돌 후보 · 할 일의 화면. 번호로 부른 것에 든 문서 가운데 막은 문서마다 한 줄, 많아야 둘. A급은 볼 수 있는 사람이 불러도 막고 남김. 볼 수 있지만 맡지 않은 것과 없는 번호는 남기지 않음). `rollback`·`reactivate` 에는 A급이 되는 되돌리기를 그 권한이 없는 사람이 부른 것도 들어감), `reason`(`grade_a_denied`·`dept_forbidden`·`not_found`·`role_required`(업로드 역할 확인에서 막힘)·`header_unreadable`(머리말이 없거나 읽을 수 없는 지난 판)·`account_expired`(이용 종료일 경과, **같은 사람 · 같은 종료일 · 같은 날(한국)에 한 줄만** 남김: 호출 한도보다 앞에서 막혀, 되풀이해 부르면 3년 보관하는 표에 끝없이 쌓임). 신고 검수(`via = feedback`)는 지금 문서 등급과 인용 판 머리말 등급 중 A 가 하나라도 있으면 `grade_a_denied`(가장 엄한 쪽), 계보를 확인할 수 없는 인용은 남기지 않음), `actor_role`(소문자, 역할이 없으면 `null`). 업로드(`upload` · `builder_sources`)는 `mode`·`http_status` 도 남기고, 역할 확인 거부는 본문을 읽기 전이라 `doc_id`·`mode` 가 `null` 입니다. 누구의 거부든 같은 `via`·`reason`·`actor_role` 규칙입니다(볼 수 없는 문서는 A급만이 아니라 B급도, 소관 밖이어도 남김): 원문 보기는 `direct_view`, 있는 지난 판을 지목했을 때만 `archive_view` + `doc_version`(지난 판 비교에서 막힌 것도 원문 보기와 같은 값), 골라 묻기는 `qa_doc_ids`. 없는 판을 지목하면 `direct_view`(판 이름은 남기지 않음)입니다. 시스템 관리자도 같습니다. `grade_a_denied` 는 문서 문 · 골라 묻기에서 막히면(지난 판을 지목했어도) 문서의 현행 등급, 지난 판 머리말에 막히면 그 판 머리말의 등급이 A급일 때입니다. 머리말에 등급이 없거나 A~D 밖이면 현행 문서 등급을 씁니다. 골라 묻기 감사는 승인된 사용자가(시스템 관리자도) 고른 문서 중 현행 · 활성 팩인데 볼 수 없는 것만 한 줄씩 남깁니다(없는 ID · 옛 문서는 거짓 기록이라 남기지 않음). 원문 보기 · 골라 묻기 모두 응답 경로 밖에서 씁니다(§3 "따로") |
| `doc_view` | 원문 보기 · 이전 판 단건 조회(`rag_api`) · `rag_app`, **A~D 전 등급**. 검수 화면에서 변경점을 열 때마다(`via = review_diff`, 누가 어떤 등급을 열었든. 등급은 문서와 대기 판 가운데 엄한 쪽). 글로 바꾼 판을 Markdown 으로 받을 때도(올린 사람 · 검수자, 등급은 변경점과 같은 기준). 반려된 판의 원본을 받을 때도(`via = version_original`, 접수 앱 · `rag_pipeline`, 같은 사람 · 같은 기준). 충돌 후보의 두 줄을 볼 때도(후보 상세는 문서마다 한 줄, 변경점은 상대 문서마다 한 줄 더, `via = conflict`. 글이 바뀌어 보일 줄이 없으면 남기지 않음). 지난 판을 현행 판과 견줄 때도(`via = compare`, 두 판을 봤어도 한 줄. 판은 지난 판, 등급은 둘 가운데 엄한 쪽) | 따로 | `doc_id`, `version_id`, `doc_version`, `security_level`, `via`(`current`·`archive`·`compare`·`review_diff`·`version_markdown`·`version_original`·`feedback`·`conflict`), `compared_with`(`compare` 만, 견준 현행 판의 이름), `other_dept`(소관이 다른 업무 부서인지. 자기 부서 · 겸직 부서와 전사 공통은 `false`, 비로그인과 부서가 없는 계정은 `null`). 신고 검수에서 인용한 글을 보여 준 판마다도 한 줄이고 `feedback_id` 가 더 들어감. 근거의 글이 안 나갔어도 A급이 근거인 답변을 보여 준 때는 그 A급의 판마다 한 줄(`via = feedback`). 비로그인 D급은 `actor_user_id = NULL` 과 접속 IP. 검색 결과의 발췌 노출은 남기지 않음 |
| `qa_answer` | AI 답변(`rag_api`, REST · MCP) · `rag_app`. 회사 설정 `answer_record.mode` 가 `all`(기본)이면 답변마다, `feedback_only` 면 피드백이 온 답변만, `off` 면 남기지 않음 | 응답 전(못 쓰면 `503`, §3) | `answered_at`(답한 때), `result`(`answered` 답함 · `insufficient` 근거 부족 · `fallback` LLM 없이 발췌 · `failed` 근거를 LLM 에 보낸 뒤 오류로 끝나 답을 주지 못함), `llm`(답변을 만드는 LLM 의 자리: `none` 부르지 않음 · `local` 앱 서버 안 · `remote` 앱 서버 밖), `docs`(고른 근거 문서마다 `doc_id`(문서 번호의 모양만) · `version_id` · `security_level` · `shown` 화면에 글이 보였는지 · `sent` LLM 에 보냈는지). DB 가드가 그 밖의 항목과 사람이 없는 줄을 거부함. `remote` 는 **회사 밖이라는 뜻이 아님**: 앱은 같은 서버(루프백)인지만 알아 회사 안의 다른 서버도 `remote`. 전송 정책이 막아 보내지 않은 때도 자리는 적히므로 문서가 나갔는지는 `sent` 로 봄. `embedding`(질문이 앱 서버 밖의 임베딩 서버로 어디까지 나갔는지: `history` 앞 대화까지 · `question` 이번 질문만 · `blocked` 전송 정책이 막음 · `none` 보내려 한 적이 없거나 같은 서버. 여러 번 찾았으면 가장 넓은 것. 증분 `20261231_11` 앞의 줄에는 없음). 질문을 다시 쓰느라 LLM 으로 나간 것은 적지 않음. 관련 법령은 사내 정보가 아니라 `docs` 에 넣지 않음. `failed` 는 `all` 에서만 남고 `shown` 이 모두 거짓. `feedback_only` 에서는 `created_at` 이 피드백이 온 때라 답한 때는 `answered_at` 으로 봄. 계산 과정은 여기가 아니라 `answer_run`(`architecture.md` §7.3) |
| `doc_upload` | 통합 적재 API(단건) · 이관 명령 `batch_import`(행위자는 명령에 적은 사람) · 대조가 끊긴 접수를 확정할 때(행위자는 예약에 적힌 올린 사람) · `rag_pipeline` | 같이(접수 기록 · 작업 확정과 한 트랜잭션, `pipeline.md` §3.2) | `intake_id`, `doc_id`, `mode`, `object_key`, `object_version`, `sha256`, `reason`(앞 200자, 가린 값, 업로드 사유는 여기에만), `warnings` 수, `requires_review`, `source_format`(올린 파일의 형식), `via`(이관은 `batch_import`, 대조가 확정한 것은 `reconcile`. 단건에는 없음). 대조가 확정한 것에는 `reconcile_trace_id` 가 있고 `mode` 가 없으며 `reason` 은 비어 있음. 그것이 이관이면 `intake_via: batch_import` 도. **`requires_review` 는 접수 때의 값**: 본문을 읽은 뒤 걸린 개인정보, 그림에서 읽은 글자, 부딪치는 규정 때문에 검수로 바뀐 것은 여기에 나오지 않고, 판의 상태와 `convert_warnings` 에 있음 |
| `builder_publish` | 통합 적재 API(사규 빌더 발행, `via=builder`) · `rag_pipeline` | 같이(접수 때, `doc_upload` 대신 한 건) | `doc_upload` 의 칸에 더해 `via: builder`, `source_origin: builder`, `source_doc_ids`(근거로 고른 문서), `replaces_doc_id`(대신할 양식, 없으면 `null`), `figures_confirmed: true`. 처리가 나중에 실패해도 남고, 실패는 작업 결과에 남음. 끊긴 발행을 대조가 확정한 줄은 `via: reconcile` · `source_origin: builder` 이고 **뒤의 세 칸이 없음**(예약에 적어 두지 않음) |
| `doc_unpublish`(원본이 지워짐) | 저장소에서 원본이 밖에서 지워진 문서를 내림: 5분 대조가 찾고 문서 처리 워커가 내림(`pipeline.md` §5.1) · `rag_pipeline` | 같이(판 · 포인터 · 청크와 한 트랜잭션) | `trigger: original_removed`, `doc_id`, `version_id`, `intake_id`(지움의 접수 번호), `object_version`(삭제 표시의 판 ID. 흔적이 없으면 `gone@` 으로 시작하는 번호), `marker`(삭제 표시가 있었는지), `originals_gone`(없다고 적은 원본의 수), `before.effective_to`. `actor_user_id = NULL`. DB 가드는 사람과 대상이 비어 있고 `trigger` 와 `doc_id` 가 있을 때만 받음. **누가 저장소에서 지웠는지는 여기에 없음**: 저장소의 접근 기록에서 봄 |
| `doc_expire`(매일 종료) | 정해진 시각 작업 `expire_due`(00:05 KST) · `rag_pipeline` | 같이 | `trigger: scheduled_expire`, `doc_id`, `version_id`, `effective_to`. `actor_user_id = NULL` |
| `doc_expire`(퇴사자 폐기) | 밤 작업 `purge_offboarded` · `rag_pipeline` | 같이 | `trigger: offboarding_pii_redact`, `doc_id`, `version_id`, `reason`(밤 작업이 고른 것인지 사람이 짚은 것인지). 판마다 한 줄이고 `actor_user_id = NULL` |
| `offboarding_purge` | 사람이 계정을 짚은 폐기(`jobs purge_offboarded --account … --by …`) · `rag_pipeline` | 먼저(지우기 앞에. 남기지 못하면 지우지 않음) | 행위자는 시킨 사람, 대상(`target_user_id`)은 지울 계정. `via: cli`, `documents`(지울 것이 있는 문서 수). 이메일 · 사번은 넣지 않음 |
| `original_mark` | 원본이 저장소에 없다고 · 다시 있다고 적는 명령(`store_move gone`, `--accept-missing`) · `rag_pipeline` | 같이(`document_intake.original_gone_at` 과 한 트랜잭션) | `via`(`gone` · `found` · `move`), `doc_id`, `object_version_id`. 문서와 판마다 한 줄 |
| `doc_approve`·`doc_reject`·`doc_unpublish`·`doc_verify`·`doc_extend`·`doc_expire`(관리자 수동 종료)·`doc_reactivate`·`doc_abandon`(반려된 신규 문서 버림) | 관리 화면(`rag_api`) · `rag_app` | 같이 | `doc_id`, `version_id`, `doc_version`, `before`·`after`(바뀐 열만: `version_status`·`effective_to` 등), `reason`(입력했으면) [제안: 백엔드]. 반려는 `content_hash` 도. **승인(`doc_approve`)과 되살리기(`doc_reactivate`)는 판을 바로 바꾸지 않고 작업으로 넘기므로** 다음 줄의 되돌리기와 같은 꼴 |
| `doc_acl_update`·`doc_acl_rollback`·`doc_rollback` | 관리 화면 · `rag_app` | 같이 | `doc_id`, `before`·`after`(`allowed_depts`·`security_level`·`is_discoverable`·`dept_owner`·`current_version_id`), `reason`. 소관 부서 변경도 `doc_acl_update` 입니다. 부서에 추천한 문서를 할 일에서 승인해 열람 부서가 더해진 것도 `doc_acl_update` 이고 `task_id`(할 일의 번호)가 더 있습니다. 추천의 반려와 바뀐 법의 답은 감사가 없고 할 일(`review_task`)의 행에 남습니다. 승인 · 되돌리기 · 되살리기(`doc_approve`·`doc_rollback`·`doc_reactivate`)는 **늘** 파이프라인의 작업으로 넘깁니다(`api/documents_admin.md`). 그래서 늘 `deferred: true` 와 작업 번호 `job_id`, 대상 `version_id`, `before` 에 요청 때의 `current_version_id`·열람 값, `after` 에 바뀔 열람 값(승인은 열람 값을 바꾸지 않아 비어 있음)을 남깁니다. **이 줄은 요청이 접수됐다는 뜻이고 게시됐다는 뜻이 아닙니다.** 적용됐는지는 감사가 아니라 작업 결과로 봅니다. 결과는 작업 결과 표(`pipeline_job_result`)에 남습니다 |
| `review_revoke` | 지식 관계 거두기(회사 설정 `feature_permissions` 의 `edit_dictionary`)와 규정 충돌 쌍 거두기(`review_knowledge`) · `rag_app`. 그 밖의 검토 회수는 **아직 없음** | 같이 | `target_type`(`knowledge_assertion`)·`target_id`(부른 관계의 번호), `relation_type`, `doc_id`(관계를 적은 문서)·`other_doc_id`(상대), `before`·`after`(`status`), `reason`(가린 값). 충돌 쌍은 두 줄이 함께 바뀌어도 감사는 한 줄 |
| `relation_update` | 규정 충돌 쌍의 등록 · 고치기 · 꺼진 쌍을 켠 확인 · 충돌 후보의 "맞음"(`review_knowledge`), 거둔 관계 되살리기(`edit_dictionary`) · `rag_app` | 같이 | `op`(`create`·`update`·`restore`), `relation_type`, `doc_id`·`other_doc_id`, `before`·`after`, `reason`(가린 값). 등록과 고치기는 `assertion_id`(쌍의 번호)와 `clauses`·`priority`·`priority_doc_id`(등록은 `before` 가 `null`, 고치기는 바뀐 칸만이고 `is_active` 도), 후보에서 등록했으면 `task_id`. 되살리기는 `review_revoke` 와 같은 칸. **바뀐 값이 없는 확인과 후보의 "아님"은 감사가 없고** 누가 언제 답했는지와 메모가 할 일(`review_task`)의 행에 남음 |
| `dept_update` | 부서와 임시 조직을 만듦 · 고침 · 끔 · 켬(회사 설정 `feature_permissions` 의 `manage_departments`) · `rag_app` | 같이 | `dept_code`, `op`(`create`·`update`), `before`·`after`. 만들기는 `before` 가 `null` 이고 `after` 에 `default_name`·`layer_group`·`ad_group_name`·`mission_profile`·`focus_concept_ids`, 고치기는 바뀐 칸만(`pack_labels`·`is_active` 도). 사유는 받지 않음. 찾은 추천의 수는 넣지 않음 |
| `pack_switch` | 관리 화면 · `rag_app` | 같이 (`system_setting('active_packs')` 갱신과 한 트랜잭션) | `before` · `after`(활성 팩), `forced`(강제 전환 여부), `reason`(강제 전환 시 `reason_pii` 마스킹 값), `gate`(평가 게이트 요약. `criteria` 는 그때 쓴 기준 셋), `trace_id` |
| `dict_update` | 용어 사전 편집과 후보 승인(회사 설정 `feature_permissions` 의 `edit_dictionary`, 기본값은 시스템 관리자) · `rag_app` | 같이 | `concept_id`, `op`(`create` · `update` · `revoke`), `before`·`after`, 회수면 `reason` |
| `relation_type_update` | 관계의 종류를 더함 · 고침 · 끔(`feature_permissions` 의 `edit_dictionary`) · `rag_app` | 같이 | `relation_type`, `op`(`create`·`update`), `before`·`after`(`description`·`is_symmetric`·`is_active`. 만들기는 `before` 가 `null`, 고치기는 바뀐 칸만) |
| `audit_log_view` | 감사 조회 화면 · `rag_app` | 먼저(§3) | 조회 조건(기간 · 액션 · 대상), 내보내기면 `export: true`. 결과 행은 넣지 않음 [제안: 백엔드] |
| `policy_update` | 정책 설정 고치기(`PUT /admin/v1/settings/policies/{key}`) · `rag_app` | 같이(`system_setting` 갱신과 한 트랜잭션) | `key`, `before_version` · `after_version`, `before` · `after`(설정 값), `reason`(가린 값) |
| `ojt_update` | OJT 추천 질문 수정 두 경로(부서 · 공개) · `rag_app` | 같이 | `scope`(`dept` · `public`), 부서면 `dept_code`, 공개면 `before_version` · `after_version`, `before` · `after`(질문 목록) |
| `golden_export` | Golden QA 후보 내보내기(`GET /admin/v1/feedback/golden-candidates/export`) · `rag_app` | 먼저(§3, 같은 트랜잭션에서 감사 뒤 후보를 읽고 커밋한 다음 결과를 만듦) | `from` · `to`(한국 날짜, 없으면 `null`), `format`(`json` · `csv`), `levels`(내보낸 등급, 설정 `feedback_policy.golden_export_levels` 의 요청 때 값). 결과 행 · 문항 ID · 질문 · 답변 · 건수는 넣지 않음. 0건 내보내기도 한 줄. 신고 처리(상태 · 메모)와 후보 표시는 신고 행에만 남김 |

- **증분 `20261220_02` 전 DB**: `policy_update` · `ojt_update` · `golden_export` 를 감사 가드가 받지 않아(`42501`) 그 요청만 `503` 이고 트랜잭션을 되돌립니다(값 안 바뀜 · 내보내지 않음). 증분이 있어도 서버 계정에 감사 표 `INSERT` 권한이 없으면 같은 `503` 입니다. 운영 로그 `db.privilege_missing` 이 두 원인을 함께 말합니다. 다른 곳에 대신 남기지 않습니다.
- **증분 `20261225_02` 전 DB**: `rag_pipeline` 의 `doc_expire`(사람 없는 자동 종료)와 `builder_publish` 를 가드가 받지 않습니다. 자동 종료 작업은 문서마다 되돌려지고 실패로 알립니다. 사람 ID 가 든 `doc_expire` 를 `rag_pipeline` 이 남기는 것은 증분 뒤에도 거부합니다.
- **증분 `20261226_04` 전 DB**: `qa_answer` 를 받지 않습니다. 기록을 남기지 못하므로 답변이 모두 `503` 이고 `audit.write_failed` 로 알립니다. 앱이 먼저여야 하면 `answer_record` 를 `off` 로 둡니다. 파이프라인 앱은 옛 가드와 새 가드의 지문을 모두 아는 판이 먼저 떠 있어야 합니다(옛 판은 증분 뒤 다시 뜨지 못함).
- **증분 `20261229_01` 전 DB**: `offboarding_purge` · `original_mark` 를 받지 않습니다. 폐기와 원본 표시의 명령은 아무것도 하지 않고 코드 `2` 와 필요한 증분의 이름을 냅니다.
- **증분 `20261231_05` 전 DB**: `relation_update` · `dept_update` 를 받지 않고, 서버 계정이 관계를 고칠 권한도 없습니다. 충돌 쌍의 등록 · 고치기 · 거두기, 관계 거두기 · 되살리기, 관계 종류와 부서를 바꾸는 것이 `503` 이고 값은 바뀌지 않습니다(운영 로그 `db.privilege_missing`). 앞의 `20261226_04` 처럼, 파이프라인 앱은 새 가드의 지문을 아는 판이 먼저 떠 있어야 합니다(옛 판은 증분 뒤 다시 뜨지 못함).
- **증분 `20261231_06` 전 DB**: `rag_pipeline` 의 `doc_unpublish` 를 받지 않습니다. 5분 대조는 그런 DB 를 알아보고 세기만 하며 문서를 내리지 않습니다. 사규 빌더의 발행은 접수 가드가 받지 않아 되돌아가고, 이관 명령은 시작하지 않고 필요한 증분의 이름을 냅니다. 옛 이미지는 이 증분 뒤에도 다시 뜨지 못합니다.
- **증분 `20261231_11` 전 DB**: `embedding` 이 든 `qa_answer` 를 받지 않습니다. 그 칸을 적는 새 서버 앱이 먼저 뜨면 기록을 남기지 못해 답변이 모두 `503` 입니다(#232 부터, 앞에서는 답변은 나가고 두 줄을 잃었음). 앱이 먼저여야 하면 `answer_record` 를 `off` 로 둡니다.

- **넣지 않는 것**: 검색어 · 질문 원문, 문서 본문, 개인정보, 비밀번호 · 토큰 · 쿠키, S3 서명 주소.
- **`actor_user_id`**: 요청자(`AuthContext.user_id`, 빌더 발행은 올린 사람). 비는 경우는 아래입니다. 빠진 기록이 아닙니다.
  - 사람이 없는 상태 변경: 매일 종료(`doc_expire`), 퇴사자 폐기(`doc_expire`), 이용 종료일이 지나 새벽에 저절로 꺼진 계정(`deactivate`), 저장소에서 원본이 지워져 내려간 문서(`doc_unpublish`)
  - 누구인지 모르는 요청: 비로그인과 시스템 토큰의 원문 보기(`doc_view`)와 거부(`acl_denied`)
- **`ip_address`**: 지금은 **앱에 붙은 상대의 주소**입니다(`client_ip`). 웹 앞단을 거친 요청이면 앞단의 주소가 남을 수 있습니다. 그래서 이 값을 사용자의 실제 IP 로 단정하지 않습니다. 한 주소에 여러 사람이 있어도 이상한 일이 아닙니다. 웹 앞단이 넘긴 접속 IP 를 쓰는 것은 [대기: R4-1]. 밤 작업과 명령이 남긴 줄은 비어 있습니다.
- **계정별 쓸 수 있는 액션**(감사 트리거가 거름)
  - `rag_pipeline`: `doc_upload`·`builder_publish`·`acl_denied`·`doc_view`(사람이 있고 `via = version_original` 일 때만, 증분 `20261231_13`)·`doc_expire`(사람이 없을 때만)·`doc_unpublish`(사람이 없고 `trigger = original_removed` 일 때만)·`offboarding_purge`·`original_mark`
  - `rag_app`: 나머지(관리 · 열람 · 감사 조회 · `doc_abandon` 포함)
  - `rag_batch`: 직접 쓰지 않음(`SECURITY DEFINER` 함수 경로만, 예: 퇴사자 치환)
- **확정된 감사 범위 기준**: 업로드 입구 거부 `acl_denied`, 매일 종료 `doc_expire` · `rag_pipeline`, 빌더 `builder_publish` 한 건, `doc_view` 전 등급 · 검색 미기록(AI 답변은 `qa_answer` 로 기록), `ADMIN` 의 소속 밖 A급 직접 지목 `acl_denied`, `doc_abandon`. 형식 오류(`400`·`422`)는 감사에 남기지 않고 운영 로그만 둡니다.
- **넓힌 `doc_view` 의 보관 부담**: 원문 보기를 모든 등급으로 넓혀 행이 늘어납니다. 보관 부담이 커지면 C · D급을 줄이는 것은 운영 안정화 단계에서 다시 봅니다.

## 3. 쓰는 방식 (구현됨: `record`·`try_record`)

| 방식 | 언제 | 감사를 못 쓰면 |
|---|---|---|
| **같이** (`record`, 부르는 쪽 트랜잭션) | 상태를 바꾸는 행위. 로그인(`login`)도 세션을 만드는 트랜잭션 안에서 DB 함수로 남기므로, 감사를 못 쓰면 로그인도 되지 않음(로그인 모듈은 보안 · 인프라 몫) | 변경도 되돌아가 `500`. "감사 없는 변경"이 생기지 않음 |
| **따로** (서버는 `later.py` 로 응답 뒤, 업로드 입구는 `try_record`) | 상태를 바꾸지 않는 열람(`doc_view`·`acl_denied`) | 응답은 그대로. 운영 로그 `audit.write_failed`(액션 · `trace_id` 만) + 지표 + 알림(§7.6). 현재 `dev` (`1efc7e0d8`)에서는 `doc_view` 도 응답 뒤(`later.py`)로 쓰며, "응답 전"으로 옮기는 작업은 후속 과제로 남아 있음(사내 글을 보여 주는 감사가 비는 위험을 줄이기 위한 결정). `acl_denied` 는 따로 그대로: 거부만 감사를 기다리면 응답 시간으로 문서가 있는지 드러남 |
| **응답 전** (`later.py` 의 `write_now`, 따로 띄운 작업이라 요청이 끊겨도 끝까지 씀) | AI 답변(`qa_answer` · `answer_run`, `feedback_only` 면 임시 줄) | 답변을 내지 않고 `503`, 운영 로그 `audit.write_failed`. 연결을 얻는 시간까지 5초 상한. 요청이 이미 오류로 끝나는 중이면 그 오류 그대로(사용자 결정 2026-12-30, #232). 상한이 COMMIT 의 답을 기다리는 몇 ms 와 겹치면 기록은 남았는데 `503` 일 수 있음(그 줄은 보여 준 것으로 남고, 다시 물으면 한 줄 더). 감사가 비는 쪽은 아님. 같은 답변의 거부 감사(`acl_denied`)는 기록을 저장한 뒤에 띄움: 두 커밋이 겹치면 응답 시간으로 볼 수 없는 문서가 있는지 드러남 |
| **먼저** | `audit_log_view` · `golden_export` | 조회 · 내보내기를 내지 않고 `503` [제안: 백엔드]. 감사 로그를 감사 없이 보거나 사내 문서로 만든 문항을 기록 없이 내보내는 일을 막음 |

**응답 뒤에 쓰기**(`rag_api/audit/later.py`): 한 번에 넷까지 쓰고, 잠긴 표처럼 기다리게 하는 일로 DB 연결을 얻은 뒤 5초를 넘기면 그만두고 `audit.write_failed`(`code: TimeoutError`)로 알립니다. 표 하나 때문에 다른 감사까지 멈추지 않게 하는 상한입니다 [제안: 백엔드]. DB 가 아예 답하지 않으면 이 상한도 듣지 않으며, 그때는 요청도 모두 멈춰 다른 지표로 드러납니다. 앱을 끌 때는 2초까지 기다리고, 못 쓴 것이 있으면 요청 번호(`trace_id`)마다 감사 종류를 적어 `audit.write_failed`(`code: SHUTDOWN`) 한 줄씩 알립니다. 앱이 갑자기 죽으면 아직 쓰지 못한 줄은 잃습니다. AI 답변의 거부 감사는 답변 기록을 저장한 뒤에 띄우므로(#232), LLM 의 답과 저장이 끝나기 전에 앱이 죽으면 그 줄도 잃습니다.

**알려진 한계: 다음 요청의 시간**(`dev` 부터 있던 것, 따로 고침). 앞 요청이 띄운 감사의 커밋이 디스크에 쓰이는 동안 바로 이어 보낸 다음 요청이 1 ~ 3ms 늦습니다. 앞 요청이 거부 감사였다면 볼 수 없는 문서가 있는지 드러나는 길이 됩니다(응답 시간 차이 기준 0.3ms 이하). 원문 보기 → 질문 · 신고 차례에서 재현했고, 20ms 뒤에 보내면 차이가 없습니다. 막는 가장 작은 길은 거부 감사만 비동기 커밋(`synchronous_commit = off`)하는 것이고, 그러면 DB 서버가 갑자기 죽을 때 마지막 0.6초쯤의 거부 감사를 잃습니다. 원문 보기 감사를 응답 전으로 옮기는 작업과 함께 정합니다.

## 4. 조회와 보관

- **조회**: 회사 설정 `feature_permissions` 의 `view_audit` 이 있는 사람. 기본값은 시스템 관리자이고 전사 관리자는 늘 됩니다. 조회 · 내보내기마다 `audit_log_view`.
  - **상세를 받는 사람**: 모든 문서를 다루거나 보는 사람(시스템 관리자 · 전사 관리자, 모든 문서가 열린 역할)만 상세를 그대로 받습니다. 그 밖의 사람에게는 `via` 와 `trace_id` 만 남기고 `detail_hidden: true` 를 줍니다. 오류가 아닙니다. 문서 번호(`doc_id`)와 거부 까닭(`reason`)으로 찾는 것도 `403` 입니다. 찾아지는지로 문서가 있는지 알게 되기 때문입니다(`api/audit_logs.md` 2절). 상세를 받는 사람도 요청자가 볼 수 없는 문서 · 개념의 **내용 글** 칸은 `null` 로 가립니다(시스템 관리자는 처리 확인만 하고 내용은 자기 부서 것만). 가리는 칸은 `dict_update` 의 `before` · `after` 안의 `canonical_term` · `synonyms` · `description` · `related_doc_ids` 와 `reason`, 문서 관리 사건(`doc_reject` · `doc_approve` · `doc_abandon` · `doc_unpublish` · `doc_extend` · `doc_expire` · `doc_rollback` · `doc_reactivate` · `doc_acl_update` · `doc_acl_rollback`)의 `reason` 입니다. 판이 있으면 판 머리말, 앞뒤 열람 값이 있으면 그것까지 보고, 주인을 찾을 수 없으면 가립니다. 처리 정보(번호 · 상태 · 시각 · 등급 · 부서 코드)는 그대로이고, 전사 관리자는 모두 받습니다. 저장된 기록은 바뀌지 않고 CSV 내려받기도 같습니다. 업로드 사유(`doc_upload`)는 올린 사람의 메모라 가리지 않습니다.
  - 조회는 PG 에 남아 있는 기간만 받습니다. 밖의 날짜는 `422` 입니다. 1년이 넘는 보고서는 S3 Parquet 에서 만들기로 했고 명령 `audit_report` 가 만듭니다. 달마다의 건수와 사람 수이고, 이름 · 번호는 없으며, 사람 수가 3보다 적으면 그 칸을 비웁니다(`pipeline.md` §8).
- **보관**: 한국 시각의 분기 파티션. 회사가 정한 보관 분기(`retention_policy.audit_db_keep_quarters`, 기본 4)를 넘은 파티션은 새벽 작업 `archive_quarters` 가 Parquet 으로 장기 감사 공간에 쓰고, 되읽어 모든 줄이 같은 것을 확인한 기록을 `pipeline_checkpoint` 에 남긴 뒤 함수 `fn_detach_archived_partition` 이 파티션을 분리합니다(`rag_batch`). 다음 분기 파티션은 `fn_ensure_next_quarter_partitions` 가 미리 만듭니다. 이관이 실패하면 파티션을 분리하지 않습니다(알림, `architecture.md` §7.6). 문서 이력(`doc_lineage_event`)은 이 로그가 아니지만 같은 보관 분기를 쓰고, 작업 `detach_lineage_quarters` 가 뗍니다(`pipeline.md` §8).
- **보호**: 앱 계정에는 `UPDATE`·`DELETE` 가 없습니다. S3 쪽은 Object Lock 또는 쓰기 · 지우기 권한 분리(인프라).
- 신청자 화면의 보완 요청 · 거절 사유 조회는 인증 모듈 몫입니다. 로그를 정리할 때 승인 전 계정의 `signup_revision_requested`·`signup_reject` 는 지우지 않습니다.

## 5. 데이터

| 테이블 | 쓰는 컬럼 |
|---|---|
| `auth_audit_log` | `action`, `actor_user_id`·`target_user_id`, `detail_json`, `ip_address`, `created_at`(파티션 키) |

## 6. 바뀐 곳 (v0.6 → v0.7, 2026-11-30)

- 감사와 처리 기록 · 운영 로그 · 지표의 경계(§1), 액션별 쓰는 곳 · 계정 · 방식 · `detail_json`(§2), 쓰는 방식 세 가지(§3)를 더함.
- 메인기획에 물을 것 세 가지를 모음(§2 끝).

## 7. 바뀐 곳 (v0.7 → v0.8, 2026-12-01)

- 쓰기 함수를 `rag_shared/audit.py` 로 옮김(통합 적재 API 의 `doc_upload` 가 같은 함수를 씀).
- §1 을 "감사와 다른 기록의 경계(네 곳에 따로 씀)"에서 "이벤트 로그 하나"로 바꿈. 같은 일을 운영 로그에 다시 쓰지 않음.

## 8. 바뀐 곳 (v0.8 → v0.9, 2026-12-02)

- 정책 반영: 28종(`doc_abandon`), `doc_view` 전 등급 · 비로그인 D급, `acl_denied` 의 업로드 · 직접 지목 · 되돌리기 경로, `builder_publish`·`doc_expire`(매일 종료)를 파이프라인이 씀, 계정별 허용 액션, `doc_upload` 의 `raw_id` → `intake_id`, 파티션 분리 함수.

## 9. 바뀐 곳 (v0.9 → v0.10, 2026-12-07)

- `acl_denied`: `reason` 에 `role_required`·`header_unreadable` 을 더함. 일반 사용자 거부도 관리자 거부와 같은 `via`·`reason`·`actor_role` 규칙, 골라 묻기 감사도 응답 경로 밖에서 씀.

## 10. 바뀐 곳 (v0.11 → v0.12, 2026-12-21)

- 31종: §1 범위, §2 에 `policy_update` · `ojt_update` · `golden_export` 줄과 증분 `20261220_02` 전 `503`, §3 "먼저"에 `golden_export`.

## 11. 바뀐 곳 (v0.13 → v0.14, 2026-12-28)

- 마지막 코드와 대조해 고침: 접속 IP 의 뜻, 조회 권한은 회사 설정이고 상세를 가리는 규칙, 승인 · 되돌리기 · 되살리기는 늘 작업으로 넘김, 사람이 비는 줄의 목록, 골라 묻기는 시스템 관리자의 거부도 남김, 로그인 감사는 세션과 같은 트랜잭션.

## 12. 바뀐 곳 (v0.14 → v0.15, 2026-12-28)

- 규정 충돌과 지식 관계(증분 `20261231_05`): 종류 `relation_update` · `dept_update`, `review_revoke` 를 쓰기 시작함, `doc_view` 의 `via = conflict`(§2). 종류의 수는 틀리기 쉬워 적지 않고 §2 의 표로 봄.

## 13. 바뀐 곳 (v0.15 → v0.16, 2026-12-28)

- 원본 대조 · 빌더 발행(증분 `20261231_06`): `builder_publish` 를 쓰기 시작함, 저장소에서 원본이 지워져 내려간 문서의 `doc_unpublish`(사람 없음), `acl_denied` 의 `via = builder_sources`, `doc_upload` 의 `requires_review` 는 접수 때의 값(§2). 감사 종류는 늘지 않음.

## 14. 바뀐 곳 (v0.16 → v0.17, 2026-12-28)

- 할 일 목록 · 지난 판 비교(새 증분과 새 감사 종류 없음): 지난 판 비교의 `doc_view`(`via = compare` · `compared_with`, §2), 1년이 넘는 보고서를 만드는 명령 `audit_report`(§4). 할 일 목록을 본 일은 다른 관리 목록처럼 남기지 않음.

## 15. 바뀐 곳 (v0.17 → v0.18, 2026-12-28)

- 부서 · 지식 관계 연결(새 증분과 새 감사 종류 없음): `dept_update` · `relation_type_update` 를 쓰기 시작함, 추천을 승인한 `doc_acl_update` 에 `task_id`, 지식의 화면에서 볼 수 없는 문서를 부르면 `acl_denied`(`via = knowledge`)(§2). 밤에 여는 법령 할 일과 닫는 일은 사람의 일이 아니라 남기지 않음.

## 16. 바뀐 곳 (v0.18 → v0.19, 2026-12-29)

- 임베딩 전송 기록(증분 `20261231_11`): `qa_answer` 의 `embedding`(§2). 개인정보 검수(새 감사 종류 없음): 개인정보가 걸린 문서의 승인 · 반려도 `doc_approve` · `doc_reject` 한 줄이고, 급여가 걸린 판을 승인한 줄에는 `reason` 이 늘 있음. 걸린 자리나 값은 감사에 넣지 않음.

## 17. 바뀐 곳 (v0.19 → v0.20, 2026-12-31)

- 감사 조회 · 내려받기가 볼 수 없는 문서 · 개념의 내용 글을 읽을 때 가림(§4).
