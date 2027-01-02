# feedback — 신고·검수

> 아키텍처 모듈 문서 · 초안 v1.0 · 2027-01-02 · 큰 틀은 [`architecture.md`](../architecture.md), 표기는 그 문서 §0
>
> **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 설명합니다. 신고와 답변 잇기, 검수자의 표시, 답변이 가려진 신고를 끝내지 못하게 하는 것, 검수 권한의 회사 설정 `feature_permissions` 가 모두 `dev` 에 반영되어 있습니다.

- **코드 위치**: `apps/rag_api/feedback/`
- **하는 일**: 답변 신고 저장, 검수 큐, Golden QA 내보내기
- **쓰는 데이터**: `answer_feedback`
- **부르는 모듈**: `knowledge_engine`(검수 때 인용 청크를 열람 조건으로 다시 불러옴), `audit`(볼 수 없는 근거를 지목한 검수의 `acl_denied`)
- **쓸 수 있는 계정**: 신고는 `ACTIVE` 만, 검수는 `auth.md` §5 표

---

## 1. 저장

- 답변 하단의 좋아요(`like`)·오답 신고(`error_report`)·개정 요청(`revision_request`)은 `answer_feedback` 에 저장합니다. 4분기가 지난 파티션은 Parquet 으로 S3 장기 보관합니다.
- 함께 저장하는 것: 질문 원문, 답변 스냅샷, 인용 청크 ID, 질문 시점의 부서·팩, 신고한 답변의 번호(`trace_id`)
- **답변의 번호는 그 사람이 받은 답변으로 확인됐을 때만** 적습니다. 확인하는 자리는 기다리는 임시 줄 `answer_pending` 과 이벤트 로그의 `qa_answer` 입니다. 회사가 피드백이 온 답변만 남기면(`answer_record.mode = feedback_only`) 이때 임시 줄을 이벤트 로그와 `answer_run` 으로 옮깁니다. 확인하고 옮기는 일은 신고를 넣는 것과 한 트랜잭션입니다. 1초 안에 못 하거나 실패하면 신고까지 되돌려 `503` 이고(운영 로그 `feedback.link_failed`), 다시 보내면 이어집니다(사용자 결정 2026-12-30, 답변 기록과 같은 규칙: 응답 뒤에 고치는 일이 없음). 그 사람의 답변이 아니거나 기한이 지났거나 기록을 끈 것은 실패가 아니라 번호 없이 받습니다.
- **답변의 기록은 응답 전에 커밋합니다**(사용자 결정 2026-12-30). 그래서 응답의 `trace_id` 로 바로 신고해도 기록이 이미 있어 이어집니다. 기록을 남기지 못하면 답변을 내지 않고 `503` 입니다(`api/qa_answer.md` 3.8). 같은 답변에 신고가 동시에 여럿 오면 임시 줄의 행 잠금으로 한 신고만 옮기고, 다른 신고는 옮겨진 감사 줄을 찾아 이어집니다. 기록은 한 번입니다.
- 근거 원문 사본은 두지 않고, 검수할 때 청크 ID 로 다시 불러옵니다(회신 8-07).

## 2. 검수 (8-03~8-06)

- 누가 검수하는지는 회사 설정 `feature_permissions` 의 `review_feedback` 이 정합니다. 기본값은 시스템 관리자가 모든 신고, 부서 관리자가 자기 부서 소관 문서를 인용한 신고입니다. 전사 관리자는 늘 됩니다. 화면은 역할 이름이 아니라 이 권한으로 메뉴를 보입니다.
- 검수 큐에 신고자 이름·부서를 보입니다.
- 처리 기한과 자동 만료는 없습니다. 미처리 건을 최신순·오래된순으로 정렬합니다.
- 신고자에게 따로 알리지 않습니다. 상태를 `resolved` 로 바꾸고 조치 메모를 남기면 끝납니다.
- **상태 이름**: `review_status`(`open` → `in_review` → `resolved`·`dismissed`), `resolved_by`·`resolved_at`·`resolution_note` 를 씁니다. 초기 명세의 `OPEN`·`RESOLVED`·`admin_note` 는 이 이름으로 읽습니다.
- 검수자가 볼 수 없는 근거는 등급에 따라 다르게 보입니다. B급은 조각 ID 와 소관 부서(`dept_owner`·`dept_name`), A급은 조각 ID 만. 제목 · 본문은 둘 다 보이지 않고, 문서마다 `acl_denied`(`via = feedback`)를 남깁니다.
- **답변이 가려진 검수자는 신고를 끝내지 못합니다**: 볼 수 없는 A급을 인용했거나, 회사가 가리기로 한 등급(`document_view_permissions.hide_answers_citing_levels`)을 인용하면 저장된 답변도 가려집니다. 그 사람이 상태를 끝내려 하면 `409`(`FEEDBACK_ANSWER_HIDDEN`)입니다. 볼 수 있는 사람이 끝냅니다. 지워진 문서처럼 누구도 확인할 수 없어서 가려진 신고는 끝낼 수 있습니다(`api/feedback.md` 5절).
- **근거의 표시**: 검수자가 넘긴 근거가 충분했는지(`evidence_label`)와 후보 가운데 어느 조각에 답이 있었는지(`useful_chunk_ids`)를 적습니다. 나중에 순위 모델이 배우는 자료입니다(`api/feedback.md` 4 · 5절). 좋아요와 끝난 신고에도 적을 수 있습니다. 검수자가 열 수 있는 조각만 보이고 고를 수 있습니다.
- 신고에 적은 질문 · 답변 · 의견은 기본으로 쓰인 그대로 저장합니다. 회사가 설정 `input_pii_policy.feedback` 을 `protect` 로 두면 업로드 사유와 같은 개인정보 두 단계를 거칩니다(치명 개인정보 `400`, 연락처 · 급여 가림). 처리 메모는 설정과 상관없이 늘 두 단계를 거칩니다. Golden QA 로 내보내는 질문은 늘 가립니다.

## 3. Golden QA 반영 (8-09)

- 검수 큐에서 후보로 등록한 건을 내보내(JSON·CSV, `golden_qa.json`) 평가에 씁니다. 후보 표시는 `answer_feedback.is_golden_candidate`·`golden_candidate_at` 입니다(`init_v2.2.sql`). API 는 `api/feedback.md` 5 · 6절.
- 메인기획 Golden QA 는 `golden_qa_v2.yaml` 이므로, 내보내는 항목은 그 문항 키(`id`·`query`·`actor_dept`·`mode`·`pack`·`category`·`expected_doc_ids`·`expected_behavior`·`expected_answer_points`)에 맞춥니다.

## 4. 데이터

| 테이블 | 쓰는 컬럼 |
|---|---|
| `answer_feedback` | `feedback_type`, `review_status`, `cited_chunk_ids`, `cited_version_ids`, `answer_snapshot`, `resolved_by`·`resolved_at`·`resolution_note`, `is_golden_candidate`·`golden_candidate_at`, `trace_id`(증분 `20261226_04`), `evidence_label`·`useful_chunk_ids`·`labeled_by`·`labeled_at`(증분 `20261228_04`) |

## 5. 바뀐 곳

- 2026-12-30(v1.0). 답변의 기록은 응답 전에 커밋하고, 신고와 답변 잇기는 한 트랜잭션이라 잇지 못하면 신고를 받지 않고 `503`(§1, 사용자 결정).
- 2026-12-29(v0.9). 신고 글의 개인정보는 회사가 켰을 때만 봄(기본은 쓰인 그대로), 내보내는 질문은 늘 가림.
- 2026-12-28(v0.8). 마지막 코드(`547f03e2`)와 대조해 고침: 검수 권한은 회사 설정(§2), 답변이 가려진 신고는 끝내지 못함(§2), 근거의 표시와 그 칸(§2 · §4).
- 2026-12-26(v0.7). 신고와 답변을 이음(§1).
