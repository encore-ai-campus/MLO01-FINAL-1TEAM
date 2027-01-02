# API 명세 — AI OJT 답변 받기 (qa.answer)

- **판** v1.5 · 2026-12-30(`dev` 병합 완료)
- **적용 범위** 구현 · Swagger 검증 완료 (`POST /api/v1/qa/answers`, `from_ojt` 포함, [APP OpenAPI](schemas/OpenAPI_APP.json), `dev` 병합 완료). 근거 기준 · 안내 문구 회사 설정(`answer_evidence` · `answer_texts` · `qa_history`), 답변 감사 `qa_answer`, 사원 · 신입의 자기 부서 A급 제외, 이용 종료일 제한, 충돌 카드 `priority_doc_id` 및 회사 우선순위(3.2) 모두 반영되어 있습니다. OJT 추천 질문 조회 · 설정 API는 [설정 명세](settings.md)를 따릅니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, `status`, 상태 코드, 오류 모양, 공통 값)
- **Plane**: MLO01FINAL-13 `[W1-R2-03B]`
- **검토**: 메인기획·서브기획 (MLO01FINAL-15)

## 1. 개요

| 항목 | 내용 |
|---|---|
| 하는 일 | 볼 수 있는 사내 문서의 조항을 근거로 답하고, 문장마다 근거 조항을 붙입니다 |
| REST | `POST /api/v1/qa/answers` |
| MCP | `qa_answer_v1` (같은 입출력). [로컬 도구 계약과 검증](mcp.md#2-도구-계약) |
| 화면 | 화면 1 답변 탭, OJT 추천 질문 버튼 |
| AI 사용 | 근거를 통과한 경우 설정된 LLM 1회. 근거 목록에 없는 인용이 나오면 한 번 더 부름. **앞 대화(`history`)를 보낸 요청은 근거를 찾기 전에 질문을 다시 쓰느라 LLM 을 한 번 먼저 부름**(2절 `history`). 외부 공급자를 선택한 경우 부를 때마다 전송 정책을 확인하고, 막히면 `fallback_excerpts` 로 답함(3.5) |
| 목표 속도 | p95 ≤ 5초(vLLM 기준) |
| 전송 방식 | 답변을 완성하고 인용을 검증한 뒤 한 번에 보냅니다 |

- **근거 범위**: 요청자가 볼 수 있는 문서의 최신 확정본(`current_version_id`)만 근거로 씁니다. 누가 무엇을 보는지는 검색과 같습니다(회사 설정이며 기본값은 `api/search_documents.md` 1절).
  - 보안 등급(A~D)과 B급 용어의 동의어 확장 제한은 `api/search_documents.md` 1절과 같습니다.
  - 법령(`LAW-API-*`)은 근거(`evidence`)가 되지 않고, AI 에 넘기지 않으며, 근거 부족 판정에도 쓰지 않습니다. 같은 질문으로 따로 찾은 법령은 `related_laws`(관련 법령 참고)로 붙습니다(경계 계약(`boundary_contract.md`) 4.15).
- **누가 쓰나**: 승인된 계정(`ACTIVE`)만 씁니다. 로그인하지 않은 요청은 `401 UNAUTHENTICATED`, 승인 전 계정(`PENDING`·`REVISION_REQ`)은 `403 ACCOUNT_PENDING`, 거절된 계정은 `403 ACCOUNT_REJECTED`, 막힌 계정과 이용 종료일이 지난 계정은 `403 ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` 입니다(`api/common.md` 2절).
  - 이들은 D급(`PUBLIC`) 문서의 검색과 원문 보기만 씁니다. 로그인 없이 사내 LLM 을 부르는 길을 열지 않기 위해서입니다.
  - v0.7 · v0.8 에서는 Golden QA v2 하네스에 맞춰 열었다가 다시 닫았습니다. 하네스의 `GQA-V2-001`·`002` 는 검색 문항으로 바뀌었습니다.
- **인용 검증**: 인용은 근거 목록 안의 청크만 가리킬 수 있고, 서버가 코드로 검증합니다. 근거 목록에 없는 인용이 나오면 답을 한 번 다시 만들고, 그래도 나오면 답변 대신 `fallback_excerpts` 로 바꿉니다(QA 기준서 2026-12-01 1.2절, 기획 위조 인용 0건). 다시 만드는 것은 처음 정한 LLM 시간 안에서만 합니다. 대괄호 · 공백 · 대소문자 · 쉼표처럼 모양만 다른 인용은 맞는 인용으로 읽습니다.
- **답을 만드는 사이의 권한 변화**: 서버는 AI 에 보내기 직전과 답을 내보내기 직전에 근거 문서와 요청자의 계정을 다시 봅니다. 그사이 문서가 내려가거나 요청자가 중지되고 역할 · 부서가 바뀌어 근거를 볼 수 없게 됐으면 아래처럼 답합니다. 새 오류 코드는 없습니다.
  - **보내기 직전**에 근거 하나라도 닫혔으면 AI 에 보내지 않습니다. 남은 근거의 발췌를 `fallback_excerpts` 와 `LLM_UNAVAILABLE` 로 냅니다. 닫힌 문서의 발췌는 뺍니다. 남은 것이 없으면 근거 부족입니다.
  - **내보내기 직전**에 닫혔으면 만든 답을 버리고 근거 부족으로 답합니다.
- **OJT 추천 질문 버튼**: 승인 직원(`audience = "department"`)이 버튼을 누르면 이 API 에 `from_ojt: true` 를 붙여 부릅니다. 붙이지 않아도 질문이 요청자 주 부서의 추천 질문과 글자가 같으면(공백 차이는 무시) 같은 것으로 봅니다. 서버는 그 요청의 검색 · 고른 문서 · 절차 그래프 모두에서 A급 문서를 제외합니다(설정 1부 `cdd3295` 반영). OJT 답변 캐시는 추후 구현합니다.

## 2. 요청

```json
{
  "question": "외주 용역 대금은 언제까지 정산해야 하나요?",
  "doc_ids": ["IT-FIN-008"],
  "previous_query": null,
  "from_ojt": false
}
```

| 필드 | 타입 | 필수 | 설명 | 근거 |
|---|---|---|---|---|
| `question` | string | ○ | 질문. 기본 500자까지(`qa_question_max_chars`)이고, 넘으면 `422` 입니다. 개인정보가 있어도 거부하지 않고 쓰인 그대로 찾고 답합니다. 회사가 `input_pii_policy.questions`([정책 설정](policy_settings.md) 3.4)를 `mask` 로 두면 글자마다 `●` 로 가린 글로 찾고 답합니다 | 약속서 회신 §4 |
| `doc_ids` | string[] | | 검색 결과에서 사용자가 고른 문서. 있으면 이 문서들 안에서만 근거를 찾습니다. 기본 10개까지(`qa_doc_ids_max_items`), ID 는 64자까지입니다 | 5-13 |
| `previous_query` | string | | 직전 질문 하나. 검색어 보충에만 쓰며 기본 500자까지입니다(`qa_previous_query_max_chars`) | 5-14 |
| `history` | object[] | | 앞선 대화 턴(오래된 순). 턴마다 `role`(`user` · `assistant`)과 `content`(앞뒤 공백 지운 1 ~ 500자). 기본 상한 6턴(`qa_history_max_turns` · `qa_history_item_max_chars`, 설정). 서버는 대화를 저장하지 않고 요청마다 받은 것만 씁니다. 후속 질문을 혼자 읽히는 검색어로 다시 쓰는 데와 답변 프롬프트의 대화 맥락에만 쓰고 근거로 쓰지 않습니다. **다시 쓰는 일은 LLM 이 합니다**(회사 설정 `qa_history.rewrite_mode`, 기본 `always`). 외부 LLM 을 쓰는 회사에서는 근거가 없는 질문이라도 이번 질문과 앞 질문이 먼저 밖으로 나갑니다(전송 정책이 허락할 때만). 막으려면 `rewrite_mode` 를 `off` 로 둡니다. LLM 을 부르지 못하면 앞 질문을 이어 붙여 찾습니다. 개인정보는 질문과 같은 설정을 따릅니다. 기본은 쓰인 그대로 쓰고, `mask` 면 가린 글을 쓰며 막는 종류(`block_types`)가 든 턴은 통째로 뺍니다. 비어 있으면 `previous_query` 동작 그대로입니다(`#160`) | 핵심 RAG 고도화 계획(멀티턴 1단계) |
| `from_ojt` | boolean | | OJT 추천 질문(또는 근거 부족 `suggested_questions`) 클릭 여부(`StrictBool`, 기본 `false`). `true` 이거나 질문이 요청자 주 부서의 추천 질문과 같으면 요청자의 검색 · 고른 문서 · 절차 그래프 모두에서 A급 문서를 제외하며, 제외된 A급 문서는 `acl_denied` 감사에 남기지 않습니다 | OJT 정책 |

- `doc_ids` 에 볼 수 없는 문서가 있으면 그 문서는 근거에서 빼고 답합니다. 뺐다는 것은 알리지 않습니다(약속서 회신 §4).
- 이름이 적힌 한도는 회사 설정 `request_limits`([정책 설정](policy_settings.md) 3.7)이고 재시작 없이 바뀝니다. 앞 대화를 몇 턴 쓰고 질문을 다시 쓸지는 `qa_history`(같은 문서 3.8)입니다.

## 3. 응답

`result` 로 세 가지 경우를 나눕니다.

| `result` | 언제 | 채워지는 필드 |
|---|---|---|
| `answered` | 근거가 충분해 AI 답변을 만듦 | `header`, `answer`, `evidence`, `notices`, `conflict_clauses`, `related_laws` |
| `insufficient_evidence` | 근거가 부족함. 회사가 조건을 더했으면(`answer_evidence.checks`) AI 답을 받은 뒤 인용이 모자라 이 결과가 될 수도 있음 | `message`, `notices`, `suggested_questions`, `related_laws` |
| `fallback_excerpts` | 근거는 찾았지만 AI 답을 만들지 못함: AI 서버 장애·시간 초과·대기 한도 초과, 외부 전송을 정책이 막음, AI 서버를 두지 않음 등(3.5) | `excerpts`, `notices`, `related_laws`, `status.is_fallback=true` |

### 3.1 `answered`

```json
{
  "result": "answered",
  "header": null,
  "answer": [
    {"text": "외주 용역 대금은 검수 완료일로부터 30일 이내에 정산합니다.", "citations": ["IT-FIN-008::v1.1::c004"]}
  ],
  "evidence": [
    {
      "chunk_id": "IT-FIN-008::v1.1::c004",
      "doc_id": "IT-FIN-008",
      "title": "지출결의서 작성 및 대금 정산 매뉴얼",
      "dept_owner": "FIN",
      "dept_name": "재무회계",
      "section_path": "제2장 정산 > 제6조 (정산 기한)",
      "clause_label": "[지출결의서 작성 및 대금 정산 매뉴얼 제6조]",
      "text": "외주 대금은 검수 완료일로부터 …",
      "doc_type": "official_policy",
      "source_tier": 1,
      "source_badge": "official",
      "version_id": "6f1c1470-d7bf-4ec3-ace0-78603614ac51",
      "doc_version": "v1.1",
      "effective_from": "2027-01-01",
      "version_badge": "scheduled"
    }
  ],
  "conflict_clauses": [],
  "related_laws": [],
  "notices": [
    {"kind": "scheduled_revision", "doc_id": "IT-FIN-008", "effective_from": "2027-01-01", "text": "[안내] 본 규정은 2027-01-01 시행 예정인 개정판 기준입니다."}
  ],
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "qa-21083c3bfdff47ada298d56d0ca150a9"
}
```

| 필드 | 타입 | 설명 | 근거 |
|---|---|---|---|
| `header` | string \| null | 인용한 근거(`evidence`)에 1순위(자사 공식 사규)가 없고 2순위만 있을 때의 머리말. 회사 설정 `answer_texts.standard_template_header` 의 문구이고 기본은 "현재 본 질문에 직접 해당하는 사내 공식 조항이 없어, 공공 표준 양식([문서명])을 기준으로 안내합니다." 입니다. 답변은 외부 참고 사례를 찾지 않으므로 QA 기준서 44줄의 참고 사례 머리말은 나오지 않습니다. 화면 상단 경고 배너도 같은 문구 | R1 |
| `answer[]` | | 답변 문장(또는 단락) | |
| `.text` | string | 문장 | |
| `.citations` | string[] | 이 문장의 근거 `chunk_id`. 모두 `evidence` 안에 있습니다 | 5-07 |
| `evidence[]` | | 답변에 쓴 근거 조항 | |
| `.clause_label` | string | 화면 표시용 `[문서명 제N조]` | 5-07 |
| `.text` | string | 조항 전문(`chunk.content`) | |
| `.doc_type` | string | 문서 종류. 배지 3단 구분은 검색·원문 보기와 같이 `doc_type`·`source_tier` 로 함: `official_policy`·`ojt_guide`(1순위) 사내 공식 사규, `standard_template`(2순위) 공공 표준 양식·사내 규정 아님, `benchmark_reference`(2순위) 외부 참고 사례·사내 규정 아님 | 문서 유형 구분 |
| `.source_badge` | string \| null | `official`: `[공식 사규]` 배지(1순위 근거). 예전 화면과의 호환용이고, 3단 구분은 `.doc_type` 으로 함 | R1 |
| `.version_badge` | string \| null | `scheduled`: 시행일이 오늘보다 뒤인 개정판. `unverified`: 현행 판인데 소관 부서 확인이 점검 주기(회사 설정 `document_review_cycle`, 기본 6개월, 정관·기본 거버넌스 규정 1년)를 넘김. 회사가 올린 문서에만 붙고, 고쳐 올리지 않은 업무 팩의 문서에는 기본 설정에서 붙지 않습니다(`api/search_documents.md` 3절). 화면 문구 "오래 확인되지 않은 문서". 두 값이 겹치면 `scheduled` | 5-08 |
| 그 밖의 `evidence` 필드 | | `api/search_documents.md` 의 `documents` 와 같은 뜻 | |
| `conflict_clauses[]` | | 등록된 규정 충돌의 병기 카드. 아래 3.2 | R2 |
| `notices[]` | | 답변 위·아래에 붙는 고정 안내. 아래 3.3 | |
| `related_laws[]` | | 관련 법령(참고). 모양·건수·판 고르기는 `api/search_documents.md` 3절과 같습니다. AI 답변의 인용(`citations`)이 가리키지 않고, 화면은 답변과 떨어진 "관련 법령(참고)" 칸에 보입니다. 세 `result` 모두에 오며, 관련도 하한(회사 설정 `answer_evidence.similarity_min`, 기본 0.21)을 넘는 법령이 없거나 법령 찾기만 DB 오류로 실패하면 빈 배열입니다(답변은 그대로, 백엔드 결정 2026-12-02) | 경계 계약(`boundary_contract.md`) 4.15 |

- **근거 조항 번호**: `evidence[].clause_label` 과 `section_path` 로 보입니다.
- **이전 버전 여부**
  - 답변 근거는 항상 최신 확정본이라 이전 버전이 근거가 되는 경우는 없습니다(Q1).
  - 근거 버전의 상태는 `version_badge`(시행 예정, 오래 확인되지 않음)로 알려 줍니다. 종료일이 지난 판은 근거가 되지 않습니다(경계 계약 v1.1 4.1).
  - 이전 버전은 원문 보기의 버전 선택기에서만 봅니다(5-09·5-10).
- **1순위와 2순위**
  - AI 에는 상위 근거 5개 안의 1순위와 2순위를 모두 넘기되, `[주 근거 — 사내 공식 사규]`·`[보조 근거 — 공공 표준 양식 (사내 규정 아님)]` 으로 나눕니다.
  - 주 근거에 질문의 기준·수치가 있으면 주 근거로만 답하고, 보조 근거의 다른 수치로 덮어쓰지 않습니다.
  - 주 근거에 그 기준이 없을 때만 보조 근거를 인용하고, 사내 공식 규정이 아님을 밝힙니다.
  - `evidence` 에는 실제로 인용한 근거만 옵니다. 1순위만으로 답하면 2순위 카드는 붙지 않습니다.

### 3.2 규정 충돌 병기 (`conflict_clauses`)

관리자가 등록한 충돌 쌍([규정 충돌](conflicts.md))만 봅니다. 상위 근거를 보고 충돌을 짐작하지 않습니다(QA 기준서 37줄).

```json
{
  "source_doc_id": "IT-COMMON-002",
  "target_doc_id": "IT-SLS-025",
  "target_title": "B2B 견적·수주 계약 품의 및 할인율 전결 한도 규정",
  "clause_pair": "제3조 ↔ 제2조",
  "priority_rule": "「B2B 견적·수주 계약 품의 및 할인율 전결 한도 규정」(B2B영업·마케팅 소관)의 기준을 우선 적용합니다.",
  "priority_doc_id": "IT-SLS-025"
}
```

| 필드 | 설명 |
|---|---|
| `source_doc_id` | 이 충돌이 걸린 인용 문서(`evidence[].doc_id`). 두 문서를 모두 인용했으면 카드는 한 장이고 전사 규정 쪽입니다. 어느 쪽이 전사 규정인지 가를 수 없으면 문서 번호가 앞인 쪽입니다 |
| `target_doc_id`, `target_title` | 상대 문서 |
| `clause_pair` | 맞부딪히는 조항. `source` 의 조항 ↔ `target` 의 조항. 한쪽만 조항이 있으면 다른 쪽은 `문서 전체`, 둘 다 없으면 빈 글 |
| `priority_rule` | 어느 쪽을 따르는지 안내하는 글. 회사 설정 `answer_texts`([정책 설정](policy_settings.md) 3.19)의 문구입니다 |
| `priority_doc_id` | 우선하는 문서. `null` 이면 정해지지 않았거나, 부서마다 따로 적용되는 쌍입니다. **화면은 이 값으로 우선하는 쪽을 표시하고 `priority_rule` 의 글을 풀어 읽지 않습니다** |

- **어느 쪽을 따르나**: 쌍마다 담당자가 정한 값이 먼저이고, 없으면 회사 설정 `document_conflicts.priority`([정책 설정](policy_settings.md) 3.29)입니다. 기본은 **부서 세칙 우선**입니다(서비스 기획서 v2.0 65줄). 판정의 차례는 [규정 충돌](conflicts.md) 1.2 입니다.

| 경우 | `priority_doc_id` | 기본 문구 |
|---|---|---|
| 우선하는 쪽이 있음 | 그 문서 | 「{문서}」({부서} 소관)의 기준을 우선 적용합니다. |
| 정해지지 않음. 인사팀 규정과 재무팀 규정이 둘 다 전 직원에게 공개된 때 등 | `null` | 어느 쪽을 따를지 정해지지 않았습니다. {부서들}에 확인해 주세요. |
| 부서마다 따로 적용. 서로 다른 부서에만 적용되는 세칙끼리는 충돌이 아니라 저마다의 기준입니다 | `null` | 「{문서}」은(는) {부서}에, 「{상대}」은(는) {상대 부서}에 적용됩니다. |

- 카드는 인용한 문서에 등록된 쌍 가운데 다음 하나에 들 때 붙습니다.
  - 부서 세칙 문서 자체가 인용한 근거(`evidence`)에 있음. 예: 재무 직원이 "영업" 없이 할인율을 물어도 `IT-SLS-025` 가 근거에 있으면 붙음
  - 부서 세칙 쪽 부서가 질문자의 기준 부서임(소속·추가 부서, 또는 질문에 적은 부서). 부서 한정 세칙이면 소관 부서만이 아니라 열람 부서도 봅니다
  - 어느 쪽이 부서 세칙인지 가를 수 없는 쌍임(둘 다 전 직원에게 공개됐고 소관이 전사 공통이 아닌 때 등). 이때는 늘 붙습니다
- **AI 에 주는 지시**: 두 문서가 **모두** 근거에 있을 때만 두 기준을 나란히 적고 `priority_rule` 대로 안내하라고 합니다. 정해지지 않은 쌍이면 어느 쪽이 우선이라고 단정하지 않게 합니다. 그래서 한쪽만 근거에 있으면 카드만 나오고 답변 글은 두 규정을 함께 설명하지 않습니다.
- 볼 수 없는 문서를 가리키는 항목은 뺍니다. 상대가 게시 중이 아니거나 한쪽이 A급이면 카드가 없습니다.
- 상대 조항의 청크 위치는 없습니다. 화면은 `target_doc_id` 로 원문을 엽니다.

### 3.3 고정 안내 (`notices`)

| `kind` | 언제 | `text` | 근거 |
|---|---|---|---|
| `scheduled_revision` | 인용 문서의 시행일이 오늘보다 뒤 | 회사 설정 `answer_texts` 의 문구. 기본은 "[안내] 본 규정은 YYYY-MM-DD 시행 예정인 개정판 기준입니다." (답변 위) | 5-08 |
| `legal_disclaimer` | 회사 설정 `answer_texts.legal_disclaimer.depts`(기본 `HR` · `LGL`)의 문서를 인용 | 회사 설정의 문구. 기본은 "※ 본 답변은 사내 규정 원문에 기반한 안내이며 최종 법적·노무적 유권해석은 인사/법무 담당 부서의 확인이 필요합니다." (답변 아래) | 5-11 |
| `personal_data_guide` | 개인·실시간 정보를 묻는 질문(예: 내 남은 연차, 어제 접수된 환불 건의 처리 상태) | 예: "개인별 잔여 연차 및 휴가 사용 내역은 사내 그룹웨어 [근태/휴가] 메뉴에서 확인해 주세요." 문구는 회사 설정 `answer_texts.personal_guides` 이고 기본은 여섯 범주입니다(프론트엔드 협업 안내 3.1절): 연차 · 휴가 → 그룹웨어 근태/휴가, 급여 · 명세서 → 그룹웨어 급여명세서, 연말정산 → 그룹웨어 급여/연말정산, 법인카드 · 출장비 정산 → 재무 정산 시스템, 신청 승인 · 전자결재 → 그룹웨어 전자결재, 고객 환불 · CS → CS/상담 관리 시스템. 회사만 쓰는 휴가 · 금액 · 신청의 이름은 설정 `question_words`([정책 설정](policy_settings.md) 3.36)로 더합니다 | 5-12 |
| `discoverable` | 제목(동의어 포함)이 맞는 존재 공개 문서가 있음. 답변·근거 부족·대체 응답 모두, 결과 건수와 관계없이 맨 앞. 회사 설정 `search_tuning.display.hidden_notices` 건(기본 3)까지 | `api/search_documents.md` 4절과 같음 | R3·P3 |

### 3.4 `insufficient_evidence`

```json
{
  "result": "insufficient_evidence",
  "message": "질문하신 내용과 일치하는 사내 규정 근거를 찾지 못했습니다.",
  "notices": [],
  "suggested_questions": ["법인카드 사용 한도는 얼마인가요?", "지출결의서는 언제 올리나요?"],
  "related_laws": [],
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "qa-21083c3bfdff47ada298d56d0ca150a9"
}
```

- 근거가 없으면 답을 만드는 AI 를 부르지 않고 이 응답을 돌려줍니다(R3). 앞 대화를 보낸 요청이면 질문을 다시 쓰는 호출은 이미 한 뒤입니다(2절 `history`). 근거가 있는지는 서버가 판정합니다.
- `message` 는 회사 설정 `answer_texts.insufficient` 의 문구입니다(예는 기본값). 볼 수 있는 문서가 없어서 근거가 없을 때도 같은 문구입니다.
- `suggested_questions` 는 요청자 주 부서의 OJT 추천 질문(DB 의 `department.ojt_questions_json`)입니다.
- 특정 건의 처리 현황을 묻는 질문(예: "어제 접수된 VIP 고객 환불 건 처리 진행 상태", "휴가 신청 승인됐어?", "전자결재 진행 현황")은 규정 문서에 답이 없어, 검색·AI 없이 바로 이 응답과 `personal_data_guide` 를 돌려줍니다(QA 기준서(2026-12-01) 3.1 ④, 판정 방식은 백엔드 결정). 방법 · 절차 · 기준 · 규정 · 계산을 묻는 말은 찾아서 답합니다. 한 질문에 규정과 현황이 함께 있고 현황으로 끝나면 안내만 나갑니다(한계).
- **개인 수치 질문(예: "내 남은 연차 며칠이야?")은 따로 가려내지 않습니다 [지금 방식 유지: 추후 보완 예정].** 다른 질문과 같이 찾고 판정해, 근거가 없거나 LLM 이 근거 부족을 내면 이 응답이 됩니다. 이때 질문에 본인 지칭 · 특정인 · 실시간 시점 말이 있으면 `personal_data_guide` 를 붙입니다. 메인기획 확인(2026-12-03): 지금처럼 관련 규정을 안내하는 것으로 충분합니다. 판별 방식(검색 전 분류 호출 등)은 추후 보완할 자리로 남깁니다.
  - 정규식으로 가려내 검색 전에 막았더니(v0.8 · v0.9) "제 남은 연차 수당은 어떻게 계산하나요?" 같은 규정 질문까지 막아 2026-12-02 에 뺐습니다(백엔드 결정).
  - QA 기준서 3.1 ④ 의 "검색·AI 호출 없이" 와 다르게 두는 것은 위의 메인기획 확인(2026-12-03)으로 정해졌습니다. 기다리는 회신은 없습니다.
  - 규정을 묻는 질문은 "내"가 들어가도 그대로 답합니다(예: "내 연차 신청은 며칠 전에 해야 해?").

### 3.5 `fallback_excerpts`

```json
{
  "result": "fallback_excerpts",
  "excerpts": [
    {"chunk_id": "IT-FIN-008::v1.1::c004", "doc_id": "IT-FIN-008", "title": "지출결의서 작성 및 대금 정산 매뉴얼", "doc_type": "official_policy", "section_path": "제2장 정산 > 제6조 (정산 기한)", "text": "외주 대금은 검수 완료일로부터 …", "effective_from": "2027-01-01", "version_badge": "scheduled"}
  ],
  "notices": [],
  "related_laws": [],
  "status": {"complete": true, "is_fallback": true, "reason_codes": ["LLM_TIMEOUT"]},
  "trace_id": "qa-21083c3bfdff47ada298d56d0ca150a9"
}
```

- 근거는 찾았지만 AI 답을 만들지 못하면, 검색으로 찾은 상위 조항 원문을 바로 돌려줍니다(15-02).

| `reason_codes` | 언제 |
|---|---|
| `LLM_TIMEOUT` | AI 서버가 시간 안에 답하지 않음 |
| `LLM_SATURATED` | 요청이 몰려 대기 한도를 넘음 |
| `LLM_UNAVAILABLE` | AI 서버 장애. **외부 전송을 정책이 막음, AI 서버를 두지 않음, 보내기 직전에 근거 문서가 닫힘, 두 번 만들어도 인용이 틀림도 이 값입니다** |

- **외부 LLM 을 붙였는데 모든 답이 `LLM_UNAVAILABLE` 이면 전송 정책부터 봅니다.** 정책의 기본은 모두 막힘이라, 정책을 두지 않은 회사에서는 근거를 찾은 답이 모두 이 응답이 됩니다(`architecture/qa.md`). 어느 까닭인지는 운영 로그의 `qa.fallback` 에 있습니다.
- `excerpts` 의 필드는 `evidence` 와 같은 뜻입니다. 시행 예정 개정판이면 `version_badge` 가 `scheduled`, 오래 확인되지 않은 문서면 `unverified` 입니다.
- `notices` 에는 존재 공개 안내(`discoverable`)만 옵니다. 답변과 같은 모양입니다(백엔드 결정).
- 화면은 원문 발췌와 출처 링크(`doc_id`·`chunk_id` 로 원문 보기)를 보이고, 결과 바로 위에 `reason_codes` 에 맞는 안내 배너를 띄웁니다(서브기획 15-01).

### 3.6 의미 검색 장애

- 의미 검색(임베딩)이 장애이거나 시간을 넘기면 키워드 검색으로 근거를 찾아 답합니다.
- `result` 는 그대로(`answered` 등)이고, `status.is_fallback=true`, `reason_codes` 에 `EMBEDDING_UNAVAILABLE` 이 들어갑니다.
- AI 서버도 장애면 `fallback_excerpts` 이고 `reason_codes` 에 두 코드가 함께 들어갑니다.
- 임베딩 모델을 바꾸는 점검 중에도 같습니다(`api/common.md` 3절).
- 키워드 색인이나 문서 사이의 관계를 읽지 못해도 `status.is_fallback=true` 이고 까닭 코드는 없습니다. 질문을 넓힌 낱말이나 대표 사규만 읽지 못한 때도 같습니다. **관계를 읽지 못한 답에는 규정 충돌 안내(`conflict_clauses`)가 빠질 수 있으니** 화면이 "일부 확인을 하지 못했다"고 알립니다.

### 3.7 호출 한도

승인된 계정의 초기 한도는 계정당 분당 10회, 일일 150회입니다. 현재 `dev` 기본값은 `enabled: false`로 꺼져 있으며, 서버의 열쇠 · 접속 주소 · 면제 계정을 확인한 뒤 기본 활성화할 예정입니다(PR #262 `feature/rate-limit-on` 대기). 운영자가 한도 파일로 켜거나 끌 수 있습니다. 한도에 도달하면 근거 검색과 LLM 호출 전에 `429 RATE_LIMITED`와 `Retry-After`를 반환합니다. 한도를 집계할 수 없을 때는 `503 SERVICE_UNAVAILABLE`입니다. [공통 명세 4.4절](common.md#44-서비스-api-호출-한도)

### 3.8 답변 기록을 남기지 못할 때

- 회사가 답변을 기록하면(`answer_record.mode` 가 `all` 이나 `feedback_only`) 서버는 **기록을 DB 에 커밋한 뒤에** 답변을 돌려줍니다. 그래서 응답의 `trace_id` 로 바로 신고해도 그 답변과 이어집니다.
- 기록을 남기지 못하면(DB 연결을 5초 안에 얻지 못함, 기록의 모양이 DB 검사에 맞지 않음 등) `503 SERVICE_UNAVAILABLE` 이고 답변 본문은 오지 않습니다. 근거는 이미 AI 로 나갔을 수 있으므로 같은 질문을 다시 보내면 AI 를 다시 부릅니다.
- REST 와 MCP 가 같습니다. `off` 인 회사에는 해당하지 않습니다.

## 4. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 신고(좋아요·오답·개정 요청) API | 이 문서 범위 밖. 응답의 `trace_id` 를 신고의 `answer_trace_id` 로, `citations` 를 `cited_chunk_ids` 로 보냅니다(`api/feedback.md` 2절) |
| 이전 판을 근거로 하는 질문 | 답변 근거는 늘 오늘 기준 현행 판입니다. 지난 판은 [이전 자료 검색](search_archive.md)으로 찾고 원문 보기로 엽니다. 이전 판을 AI 근거로 쓰는 길은 두지 않습니다 |

## 5. 바뀐 곳

- v1.5(2026-12-30). 답변 기록을 커밋한 뒤에 응답하고, 남기지 못하면 `503`(3.8, `dev` 병합 완료). 앞에서는 응답 뒤에 따로 써서 못 써도 답변이 나갔음.
- v1.4(2026-12-29). 질문과 앞 대화의 개인정보는 회사 설정 `input_pii_policy.questions` 를 따름(2절. 기본은 쓰인 그대로. 앞에서는 막는 종류가 든 앞 대화를 늘 뺐음). 질문을 가르는 회사 낱말 `question_words`(3.3, `dev` 병합 완료).
- v1.3(2026-12-28). 충돌 카드(3.2): `priority_doc_id` 를 더하고, `priority_rule` 이 쌍에 적힌 글에서 회사 설정의 문구로 바뀜. 우선순위는 쌍마다의 값, 없으면 회사 설정(기본 부서 세칙 우선). 가를 수 없는 쌍도 카드가 나옴(`dev` 병합 완료).
- v1.2(2026-12-28). 키워드 색인이나 관계를 읽지 못해도 답하고 `is_fallback` 으로 알리는 것(3.6, `dev` 병합 완료). 앞에서는 `500` 이었음.
- v1.1(2026-12-28). 지금 코드와 맞춤: 앞 대화를 보내면 근거를 찾기 전에 LLM 을 먼저 부름(1 · 2 · 3.4절), 보내기 직전과 내보내기 직전에 막혔을 때의 답이 다름(1절), `LLM_UNAVAILABLE` 이 오는 까닭(3.5), `unverified` 와 안내의 범위. 개인 수치 질문은 2026-12-03 확인으로 정해져 있음(3.4).
- v1.0.2(2026-12-26). 응답 예의 `trace_id` 를 실제 모양으로, 신고와 잇는 방법. 답변마다 감사 `qa_answer` 가 남는 것(회사 설정 `answer_record`, `api/policy_settings.md` 3.13)은 요청 · 응답의 모양을 바꾸지 않음.
- v1.0.1(2026-12-20). 요청 `history`(앞선 대화 턴, 기본 6턴, 저장하지 않음, `#160`)를 적음.
- v1.0(2026-12-10). `from_ojt`(설정 `#149`) 및 외부 상용 LLM 전송 정책(`TransferPolicy`, A급 외부 전송 차단) · `OpenAPI_APP.json` · MCP `qa_answer_v1` 대조 완료 기준으로 v1.0 승격했습니다.
- v0.15(2026-12-09). OJT 추천 질문 버튼 호출 시 `from_ojt: true`(A급 제외) 입력과 MCP 도구 공유 계약을 반영했습니다.
- v0.14(2026-12-05). 현재 답변 근거와 충돌 읽기 경로, 모델 호출 및 인용 검증 범위를 반영했습니다.

- 2026-12-03(v0.13). AI 답변의 호출 한도와 운영 YAML에서 읽는 입력 제약을 반영했습니다.
- 2026-12-01: 약속서에서 API 명세로 옮김. 내용은 v0.6(2026-11-27) 그대로이고, 문서 이름과 서로 가리키는 곳만 바꿈.
- 2026-12-01(v0.7): 로그인하지 않은 요청 · 승인 전 계정도 `PUBLIC` 문서를 근거로 씀(1절 누가 쓰나, Golden QA v2 하네스 3.1, 백엔드 결정).
- 2026-12-03(v0.12): 3.4 · 3.5 예에 `related_laws` 를 넣음(1절 표 · 서버와 같게. 값이 없으면 빈 배열).
- 2026-12-03(v0.11): 3.4 메인기획 확인 — 개인 수치 질문은 지금처럼 관련 규정 안내로 충분. 지금 방식 유지: 추후 보완 예정(판별 방식은 나중에 다시 볼 자리).
- 2026-12-02(v0.10): 3.4 개인 수치 질문의 정규식 판별(검색 전 막음)을 뺌. 보통 흐름으로 가고, 근거 부족이면 개인 조회 말이 있을 때 안내를 붙임. 판별 방식은 메인기획 확인 요청(보완 예정).
- 2026-12-02(v0.9): 1절 AI 답변은 다시 승인된 계정만(v0.6 동작으로 되돌림, 4절의 같은 줄을 지움). `related_laws` 관련도 하한.
- 2026-12-02(v0.8): 1절 `ADMIN` 의 A급 근거 기준 반영(4절의 같은 줄을 지움). 3.4 개인 수치 질문(내 남은 연차)도 처리 현황 질문처럼 검색 · AI 없이 근거 부족 + 안내(QA 기준서 3.1 ④).
- 2026-12-02(v0.7): `related_laws` 는 법령 찾기만 DB 오류로 실패하면 빈 배열이고 답변은 그대로 감. 법령 묶기 · `title` 모양은 `api/search_documents.md` 3절을 따름(백엔드 결정).
