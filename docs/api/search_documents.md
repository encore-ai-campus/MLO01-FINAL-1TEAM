# API 명세 — 문서·용어 바로 찾기 (search.documents)

- **판** v1.3 · 2026-12-31
- **적용 범위** 구현 · Swagger 검증 완료 (`POST /api/v1/search/documents`, [APP OpenAPI](schemas/OpenAPI_APP.json), `dev` 병합 완료). 사원 · 신입의 자기 부서 A급 제한, 전사 관리자, 회사 보기 규칙 및 검색 조정(`search_tuning`), 요청 한도 설정, 이용 종료일 제한 모두 반영되어 있습니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, `status`, 상태 코드, 오류 모양, 공통 값)
- **Plane**: MLO01FINAL-12 `[W1-R2-03A]`
- **검토**: 메인기획·서브기획 (MLO01FINAL-15)

## 1. 개요

| 항목 | 내용 |
|---|---|
| 하는 일 | 검색어로 볼 수 있는 사내 문서를 찾아 문서 목록·조항 발췌·원문 위치를 돌려줍니다 |
| REST | `POST /api/v1/search/documents` |
| MCP | `search_documents_v1` (같은 입출력). [로컬 도구 계약과 검증](mcp.md#2-도구-계약) |
| 화면 | 화면 1 검색 탭 |
| AI 사용 | 생성형 LLM 을 부르지 않습니다(기획 Search-first, LLM 0건) |
| 목표 속도 | p95 ≤ 1초 |

- **열람 범위**
  - 결과·건수·발췌에는 요청자가 볼 수 있는 문서만 나옵니다(기획 목표 권한 외 노출 0건).
  - 아래는 기본값입니다. 누가 어느 부서의 어떤 종류를 보는지는 회사 설정 `document_view_permissions`([정책 설정](policy_settings.md) 3.15)가, A급이 열리는 부서는 역할(3.16)이 정합니다.
  - 전사 관리자(`COMPANY_ADMIN`, 기본은 대표이사)는 모든 문서를 봅니다. 시스템 관리자(`ADMIN`)는 기본값에서 사원과 같이 전 직원 문서와 자기 부서 B · C · D급 문서만 봅니다(자기 부서 A급은 기본 미포함이며 필요 시 전사 관리자가 `roles.ADMIN.grade_a` 로 부여, 다른 부서 문서는 처리 확인만 관리 화면에서 하고 내용은 열람하지 않음). 원문 보기 · AI 답변 근거도 같습니다.
  - **보안 등급**: 문서마다 A~D 등급이 있고, 열람 범위는 등급과 짝인 열람 대상(`allowed_depts`)으로 정해집니다. C급은 승인된 직원 전원, D급은 비로그인을 포함한 모두, B·A급은 그 부서만 봅니다. 그 부서 안에서도 A급은 기본값에서 부서 관리자(`DEPT_MANAGER`)만 보고, 시스템 관리자(`ADMIN`) · 사원 · 신입은 보지 못합니다(시스템 관리자는 `roles.ADMIN.grade_a` 를 명시적으로 부여한 경우에만 열람, 서비스 기획서 v2.0 46줄).
    - A급 문서는 볼 수 없는 사람에게 결과·건수·존재 공개 안내 어디에도 나오지 않습니다.
    - B급 문서에서 온 용어는 그 부서가 아닌 사람의 용어 카드(`term_cards`)·용어 칩(`concepts`)·동의어 확장에 쓰이지 않습니다.
  - 로그인하지 않은 요청과 승인 전 계정은 `PUBLIC` 문서만 찾고, 존재 공개 안내(4절)는 받지 않습니다. 용어도 문서와 같은 열람 범위를 따라, D급 개념(`PUBLIC`)만 용어 카드 · 용어 칩 · 동의어 확장에 씁니다. C급 사내 용어의 정의 · 동의어는 이들에게 나오지 않습니다(경계 계약 2.7). 용어 해설은 전사 해설이 먼저 옵니다(`api/common.md` 2절).
- **동의어로 넓혀 찾기는 기본이 켜져 있습니다**(회사 설정 `search_tuning.expansion.mode`, 기본 `flat`, [정책 설정](policy_settings.md) 3.21). 승인된 용어의 동의어면 "지결"로도 지출결의서 문서를 찾습니다. 회사가 `off` 로 끌 수 있습니다.
  - 위의 규칙대로, 그 사람이 쓸 수 있는 용어로만 넓힙니다.
  - 용어 카드 · 용어 칩과, 존재 공개 안내(4절)의 제목 맞추기는 이 설정과 관계없이 늘 동의어를 봅니다.
- **버전**
  - 문서마다 최신 확정본(`current_version_id`) 하나만 검색합니다.
  - 이전 버전은 일반 검색에 나오지 않습니다. 일반 검색은 늘 오늘 기준입니다. 날짜를 정해 지난 판을 찾는 "이전 자료 검색"은 이 API 밖입니다(6절).
- **지식 팩**: `base` + 활성 팩 문서만 찾습니다. 벤치마크 팩(`benchmark`)은 `include_benchmark` 일 때만 더합니다.
- **법령**: 법령(`LAW-API-*`)은 사내 규정 결과(`documents`)·건수(`total`)에 나오지 않고, 같은 검색어로 따로 찾은 "관련 법령(참고)"이 `related_laws` 로 옵니다. 법령과 사규를 직접 비교하는 것은 사규 빌더에서만 합니다.

## 2. 요청

```json
{
  "query": "외주 대금 정산 지출결의서",
  "dept_filter": ["FIN"],
  "doc_types": ["official_policy"],
  "limit": 10,
  "cursor": null
}
```

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `query` | string | ○ | 검색어. 자연어 문장도 됩니다. 기본 200자까지(`search_query_max_chars`)이고, 넘으면 `422` 입니다. 개인정보가 있어도 거부하지 않고 쓰인 그대로 찾습니다. 회사가 `input_pii_policy.questions`([정책 설정](policy_settings.md) 3.4)를 `mask` 로 두면 가린 글로 찾습니다 |
| `dept_filter` | string[] | | 소관 부서(`dept_owner`) 코드로 열람 가능한 결과를 좁힙니다. 기본 10개까지(`search_dept_filter_max_items`), 코드는 32자까지입니다. 비우면 "열람 가능 전체"이고, "내 부서" 빠른 필터는 내 부서 코드를 넣어 보냅니다(서브기획 6-08) |
| `doc_types` | string[] | | `documents`를 문서 유형으로 좁힙니다. 문서 유형이 넷이라 4개까지입니다(고정). 외부 표준 양식(`standard_template`)과 외부 참고 사례(`benchmark_reference`)는 각각 `reference_templates`, `reference_cases`로 돌려줍니다 |
| `limit` | int | | 한 번에 받을 문서 수. 기본 10, 최대 30(`search_limit_default` · `search_limit_max`). 기본 설정에서는 한 번의 검색이 조각 15개까지만 남기므로(3절 `total`) 30으로 보내도 다 차지 않습니다 |
| `include_benchmark` | bool | | 벤치마크(외부 참고 사례) 팩도 찾을지. 기본 `false`. 사규 빌더(화면 3)와, 화면 1 에서 사용자가 `[외부 사례 포함]` 을 켰을 때만 `true` 로 보냅니다. `true` 여도 열람 권한은 그대로 걸립니다. 찾은 외부 참고 사례는 `documents`·`total` 에 섞이지 않고 `reference_cases` 로 따로 옵니다 |
| `cursor` | string | | 다음 쪽을 받을 때 앞 응답의 `next_cursor`. 64자까지(고정) |

이름이 적힌 한도는 회사 설정 `request_limits`([정책 설정](policy_settings.md) 3.7)이고 재시작 없이 바뀝니다. 위의 수는 기본값이며 Swagger 도 기본값을 보여 줍니다.

- **지식 팩은 요청으로 받지 않습니다.**
  - 활성 팩은 서버 설정이고, 검색은 `base` + 활성 팩으로만 거릅니다.
  - 화면이 팩을 보내게 하면 비활성 팩 문서를 열 수 있으므로, 응답의 `active_pack` 으로 현재 팩을 알려 줍니다.

## 3. 응답

```json
{
  "total": 3,
  "active_pack": "it_service",
  "documents": [
    {
      "doc_id": "IT-FIN-008",
      "title": "지출결의서 작성 및 대금 정산 매뉴얼",
      "dept_owner": "FIN",
      "dept_name": "재무회계",
      "doc_type": "official_policy",
      "source_tier": 1,
      "version_id": "6f1c1470-d7bf-4ec3-ace0-78603614ac51",
      "doc_version": "v1.1",
      "effective_from": "2027-01-01",
      "version_badge": "scheduled",
      "snippets": [
        {
          "chunk_id": "IT-FIN-008::v1.1::c004",
          "section_path": "제2장 정산 > 제6조 (정산 기한)",
          "text": "외주 대금은 검수 완료일로부터 …"
        }
      ]
    }
  ],
  "reference_templates": [
    {
      "doc_id": "STD-FIN-002",
      "title": "지출결의서 표준 양식",
      "dept_owner": "FIN",
      "dept_name": "재무회계",
      "doc_type": "standard_template",
      "source_tier": 2,
      "version_id": "a91d06f6-b5c5-45fe-850f-e47a41f4c08c",
      "doc_version": "v1.0",
      "effective_from": "2026-10-01",
      "version_badge": null,
      "snippets": [
        {"chunk_id": "STD-FIN-002::v1.0::c001", "section_path": "1. 작성 항목", "text": "지출 목적, 금액, 증빙 …"}
      ]
    }
  ],
  "reference_cases": [],
  "term_cards": [
    {"concept_id": "CON-FIN-001", "canonical_term": "지출결의서", "definition": "회사 돈을 쓰기 전에 목적과 금액을 적어 결재받는 문서", "matched_text": "지결", "dept_owner": "FIN"}
  ],
  "concepts": [
    {"concept_id": "CON-FIN-001", "canonical_term": "지출결의서"}
  ],
  "notices": [],
  "related_laws": [
    {"doc_code": "LAW-API-001872", "title": "근로기준법", "law_version": "…", "section_path": "제2장 근로계약 > 제17조 (근로조건의 명시)", "text": "사용자는 근로계약을 체결할 때에 …", "effective_from": "2026-01-01"}
  ],
  "next_cursor": null,
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "srch-…"
}
```

| 필드 | 타입 | 설명 | 근거 |
|---|---|---|---|
| `total` | int | `documents` 로 찾은 문서 수(`reference_templates`·`reference_cases` 는 세지 않음). "총 N건" 표시에 씁니다. **맞는 문서가 모두 몇 건인지가 아닙니다.** 낱말로 30개, 뜻으로 30개까지 찾은 조각을 합쳐 위에서 15개만 남기고 문서로 묶은 수입니다(회사 설정 `search_tuning.candidates`, 기본값). 그래서 기본 설정에서 `total` 은 15를 넘지 않고, 다음 쪽도 그 안에서만 넘어갑니다. 맞는 문서가 100건이어도 같습니다. 화면은 "총 N건"을 전체 수로 읽히지 않게 적습니다 | 6-03 |
| `active_pack` | string | 지금 활성 지식 팩 | D3 |
| `documents[]` | | 문서 단위로 묶은 사내 규정 결과(관련도순, 공식 사규·OJT 만). 외부 표준 양식은 `reference_templates`, 외부 참고 사례는 `reference_cases` 로 따로 옵니다 | 6-01 |
| `.doc_id`, `.title` | string | 문서 ID, 제목 | |
| `.dept_owner`, `.dept_name` | string | 소관 부서 코드, 표시 이름 | 13-03 |
| `.doc_type`, `.source_tier` | | 문서 유형, 신뢰 등급 | 04 설계서 |
| `.version_id`, `.doc_version` | string | 최신 확정본 버전 | |
| `.effective_from` | date | 시행일 | |
| `.version_badge` | string \| null | `scheduled`: 시행일이 오늘보다 뒤인 개정판(`[YYYY-MM-DD 시행 예정]` 배지). `unverified`: 현행 판인데 소관 부서 확인이 점검 주기(회사 설정 `document_review_cycle`, 기본 6개월, 정관·기본 거버넌스 규정 1년)를 넘김. 회사가 올린 문서에만 붙습니다. 업무 팩으로 들어와 아직 고쳐 올리지 않은 문서와 외부 참고 사례에는 기본 설정에서 붙지 않습니다(서비스 기획서 55줄 "자사 사내 문서에만"). 화면 문구 "오래 확인되지 않은 문서". 두 값이 겹치면 `scheduled`. 그 밖에는 `null` | 6-05 |
| `.snippets[]` | | 매칭된 대표 조항 발췌. 문서당 개수는 회사 설정 `search_tuning.display`(기본 2) | 6-02 |
| `..chunk_id` | string | 원문 위치 키. 원문 보기에서 이 조항을 강조합니다 | 5-07 |
| `..section_path` | string | 장·조항 경로. 원문의 장 제목과 조항 제목을 ` > ` 로 이은 것이고 제목은 원문 그대로입니다(예: `제2장 정산 > 제6조 (정산 기한)`). 짧은 조항을 합친 조각은 ` & ` 뒤에 다음 조항 제목이 붙고(예: `제1장 총칙 > 제1조 (목적) & 제2조 (적용 범위)`), 긴 조항을 나눈 조각은 끝에 ` (분할 i/n)` 이 붙습니다 | 청크 규격 |
| `..text` | string | 발췌 미리보기. `chunk.content` 의 앞부분. 길이는 회사 설정(기본 200자) | 6-02 |
| `reference_templates[]` | | 검색어와 관련된 외부 표준 양식(`standard_template`). 화면은 사내 규정 아래에 "외부 표준 양식 · 참고용"으로 항상 보입니다. 필드는 `documents` 와 같고, 개수는 회사 설정(기본 5, `0` 이면 빈 배열)입니다 | 서브기획 6-04 |
| `reference_cases[]` | | 검색어와 관련된 외부 참고 사례(`benchmark_reference`). `include_benchmark` 가 `true` 일 때만 오고, 아니면 빈 배열입니다. 필드는 `documents` 와 같고, 개수는 `reference_templates` 와 같은 설정으로 따로 셉니다. 배지는 "외부 참고 사례 · 사내 규정 아님"(`doc_type`·`source_tier` 기준) | 벤치마크 정책 |
| `term_cards[]` | | 검색어가 표준 용어나 등록된 약어·동의어와 정확히 일치할 때만 옵니다. 결과 위 용어 카드: 표준 용어(`canonical_term`), 짧은 정의(`definition`, `ontology_concept.description`), 일치한 표현(`matched_text`), 그 해설의 부서(`dept_owner`, 부서 코드. 전사 공통은 `COMMON` 이고 늘 값이 있음). 부서마다 뜻이 다르면 카드가 부서마다 오고 요청자 부서 해설이 먼저입니다. B급 문서에서 온 용어는 그 부서가 아니면 오지 않습니다 | 서브기획 6-06, 7-07 |
| `concepts[]` | | 검색어와 맞은 온톨로지 표준 용어. 화면이 부서 OJT 추천 질문과 함께 칩으로 보입니다(자동완성 API 는 두지 않음) | 6-07 |
| `notices[]` | | 안내 카드. 아래 4절 | |
| `related_laws[]` | | 관련 법령(참고). 같은 검색어로 법령 조각을 따로 찾은 것이고, 법령 하나에 한 건씩이고 개수는 회사 설정(기본 3)입니다. 법령마다 가장 잘 맞는 조각 하나만 냅니다. 옛 법령팩에는 긴 법령이 여러 부분(`doc_code` 끝 `-P01`, `-P02` …)으로 나뉘어 있으며, 이것도 한 법령으로 묶습니다. `documents`·`total` 과 섞이지 않습니다. 법령은 열람 제한이 없어 누구에게나 같고, 질의 확장(동의어)도 쓰지 않습니다. 시행 중인 판(시행일 ≤ 오늘, 종료일 없음 또는 오늘 이후)만 옵니다. 관련도 하한: 법령 의미 검색에서 코사인 유사도가 회사 설정 `answer_evidence.similarity_min`(기본 0.21) 이상인 조각이 있는 법령만 옵니다(사내 답변의 근거 판정과 같은 값). 의미 검색 장애로 키워드만 쓸 때는 키워드에 걸린 법령만 옵니다. 기준을 넘는 법령이 없으면 빈 배열입니다 | 경계 계약(`boundary_contract.md`) 4.15, 백엔드 결정(2026-12-02) |
| `.doc_code` | string | 법령 코드. `LAW-API-` 뒤가 [법령 조회](laws.md)의 `law_id` 입니다(예: `LAW-API-001872` → `001872`). 옛 법령팩의 코드(`LAW-API-*-Pnn`)로는 조회할 수 없습니다 | 04 설계서 v2.0.1 `law_reference` |
| `.title`, `.law_version` | string | 법령명과 판. 법령명은 `law_reference.title` 입니다. 옛 법령팩이면 끝의 부분 번호(` (3/5)` 같은 것)만 떼고, 앞의 머리표(`[법령 원문]` · `[행정규칙·고시]`)는 그대로 둡니다 | 04 설계서 v2.0.1 `law_reference`, 백엔드 결정(2026-12-02) |
| `.section_path`, `.text` | string | 조문 경로, 조문의 앞부분(발췌와 같은 길이) | `law_chunk` |
| `.effective_from` | date | 그 판의 시행일 | |
| `next_cursor` | string \| null | 다음 쪽이 있으면 값이 있습니다 | |

- **다음 쪽**: `cursor` 로 받은 다음 쪽에서는 `reference_templates`·`reference_cases`·`term_cards`·`concepts`·`notices`·`related_laws` 가 빈 배열입니다. 이것들은 첫 쪽에만 옵니다.

## 4. 안내 카드 (`notices`)

| `kind` | 언제 | 필드 | 근거 |
|---|---|---|---|
| `discoverable` | 첫 쪽에서, 볼 수 없지만 존재 공개(`is_discoverable`)로 표시된 문서 중 제목(동의어 포함)이 검색어와 맞는 것이 있을 때. **결과 건수와 관계없음**. 제목과 많이 겹치는 순서로 회사 설정 `search_tuning.display.hidden_notices` 건(기본 3)까지만 옵니다. 안내가 없다고 존재 공개 문서가 없는 것은 아닙니다 | `title`, `dept_owner`, `dept_name`, `text`(회사 설정 `answer_texts.cooperation_request`) | K3·P3 |

```json
{
  "kind": "discoverable",
  "title": "임원 보수 지급 기준",
  "dept_owner": "HR",
  "dept_name": "인사노무",
  "text": "[열람 권한 안내] 요청하신 내용과 관련된 문서는 인사노무(HR) 소관 내부 한정 문서입니다. 열람이 필요한 경우 표준 업무협조전(STD-OPS-021)을 통해 인사노무 부서장에게 열람 협조를 요청해 주세요."
}
```

- 존재 공개 문서는 본문을 검색하지 않고, 제목만 맞춰 봅니다(K3). 검색어를 용어 사전 동의어로 넓혀서도 맞춥니다. 이때도 B급 문서에서 온 동의어는 그 부서가 아니면 쓰지 않습니다.
- A급 문서는 존재 공개가 늘 꺼져 있어(DB 강제) 안내가 오지 않습니다.
- 볼 수 있는 문서가 함께 나와도 안내가 붙습니다. 예: 인사팀이 아닌 직원이 `급여` 로 찾으면 볼 수 있는 문서가 결과에 나오고, 인사 열람 제한 문서는 `notices` 에 안내로 옵니다.
- 안내에는 제목·부서·협조전 문구만 나갑니다. 그 문서의 본문·조각은 `documents` 에 들어가지 않습니다.
- Golden QA 열람 차단 문항(`GQA-ACL-003`) 판정에서 말하는 `results`·`discoverable_notices` 는 이 명세의 `documents`·`notices`(`kind: discoverable`)입니다. `documents` 에 그 기밀 문서의 본문·수치가 없으면 통과입니다. 이 문항은 `연봉` 으로 찾으므로, 인사팀이 아닌 사람에게 안내가 오지 않는 것이 맞습니다(아래).
- **인사팀이 아닌 사람이 `연봉` 으로 찾으면 안내가 오지 않습니다. 이것이 정상입니다.** "연봉"은 B급 개념 `CON-HR-002B`(HR 전용)에만 있습니다. B급 용어는 그 부서만 쓰므로 검색어가 "급여"로 넓혀지지 않고, 인사 열람 제한 문서(`IT-HR-007`)의 제목과도 겹치지 않습니다. C급 개념 `CON-HR-002`(급여)에 "연봉"을 동의어로 더하지 않습니다. `급여` · `스톡옵션` · `인사평가` 처럼 문서 제목의 낱말이나 C급 용어로 찾으면 안내가 옵니다.

## 5. 장애와 호출 한도

- 의미 검색(임베딩)이 장애이거나 시간을 넘기면 키워드 검색으로만 찾아서 돌려줍니다.
- 응답에는 `status.is_fallback=true`, `reason_codes=["EMBEDDING_UNAVAILABLE"]` 를 넣습니다. 화면은 이것을 보고 결과 바로 위에 상황별 안내 배너를 띄웁니다(서브기획 15-01).
- 키워드 색인만 장애이고 의미 검색(벡터)이 정상인 경우에는 벡터 단독으로 강등해 답하며 `status.is_fallback=true`를 표시합니다(OpenAPI `ReasonCode` 목록은 동결 유지, 서버 구조화 로그 `search.keyword_fallback` 기록).
- 키워드와 벡터 두 채널이 모두 장애이거나 DB 연결이 불가능해 대체 동작으로도 답할 수 없는 경우에는 REST · MCP 공통으로 `503 SERVICE_UNAVAILABLE`을 반환합니다(PR B 검색 6상태 장애 격리).
- 임베딩 모델을 바꾸는 점검 중에도 의미 검색 폴백 동작은 같습니다(`api/common.md` 3절).
- 관련 법령은 임베딩 장애 때 키워드로만 찾습니다. 법령 찾기만 DB 오류로 실패하면 `related_laws` 는 빈 배열이고, 사내 결과는 그대로 옵니다. 이때 `status` 에는 따로 표시하지 않습니다(백엔드 결정, 2026-12-02).
- 검색은 빨리 끝나도 0.5초쯤 뒤에 응답합니다(회사 설정 `search_tuning.min_ms`, 0.3 ~ 1초). 볼 수 없는 문서에 있는 낱말이 걸린 시간으로 드러나지 않게 하기 위해서입니다. `503` 은 기다리지 않고 바로 옵니다.
- 로그인한 채로 부른 사람의 이용 종료일이 지났거나 계정이 막혔으면 `403 ACCOUNT_EXPIRED` · `ACCOUNT_INACTIVE` 입니다(`api/common.md` 4.2). 입력이 틀리면 `422 VALIDATION_FAILED` 입니다.
- 호출 한도에 도달하면 검색을 시작하기 전에 `429 RATE_LIMITED`를 반환합니다. 화면과 도구는 `Retry-After`에 표시된 시간 뒤 다시 요청할 수 있습니다. 집계할 수 없을 때는 `503 SERVICE_UNAVAILABLE`를 반환합니다. [공통 명세 4.4절](common.md#44-서비스-api-호출-한도)

## 6. 정하지 않은 것

| 항목 | 상태 |
|---|---|
| 원문 보기(화면 2) | `api/documents_view.md`. `chunk_id` 로 이어집니다 |
| 이전 자료 검색 | 기준일을 주고 지난 판 원문을 찾는 보조 기능(경계 계약(`boundary_contract.md`) 4.14). 이 API 에 넣지 않았고, 따로 있습니다: [이전 자료 검색](search_archive.md)(`POST /api/v1/search/archive`, 구현됨) |
| 관련 법령 원문 보기 | `related_laws` 를 눌렀을 때 조문 전체는 [법령 조회](laws.md) 3.2 로 엽니다. 화면에 넣을지는 서브기획이 정합니다 |

## 7. 바뀐 곳

- v1.3(2026-12-31). 시스템 관리자는 기본값에서 다른 부서 B급과 A급을 보지 않음(전 직원 문서와 자기 부서 B · C · D급만, 필요 시 `roles.ADMIN.grade_a` 부여, 1절, `dev` 병합 완료).
- v1.2(2026-12-29). 동의어로 넓혀 찾기의 기본이 켜짐(`flat`, 1절). 검색어의 개인정보는 회사 설정을 따름(2절, `dev` 병합 완료).
- v1.1(2026-12-28). 지금 코드와 맞춤: `total` 은 많아야 15(3절), `unverified` 는 회사가 올린 문서만(3절), 안내는 기본 3건까지(4절), "연봉"은 안내가 오지 않는 것이 정상(4절), 이전 자료 검색은 이미 있음(6절).
- v1.0(2026-12-10). `OpenAPI_APP.json` Swagger 검증 및 PR B 검색 6상태 장애 격리(키워드 단독 폴백 · 전 채널 장애 `503 SERVICE_UNAVAILABLE`)를 5절에 반영해 v1.0으로 승격했습니다.
- v0.12(2026-12-05). 문서·용어 검색을 전달판의 입력·응답 계약에 맞췄습니다.

- 2026-12-03(v0.11). 검색 호출 한도와 운영 YAML에서 읽는 입력 제약을 반영했습니다.
- 2026-12-01: 약속서에서 API 명세로 옮김. 내용은 v0.6(2026-11-27) 그대로이고, 문서 이름과 서로 가리키는 곳만 바꿈.
- 2026-12-01(v0.7): 1절 로그인하지 않은 요청 · 승인 전 계정은 D급 개념만 용어 카드 · 칩 · 동의어 확장에 씀.
- 2026-12-02(v0.9): 3절 `related_laws` 에 관련도 하한(코사인 0.21, 장애 때 키워드 일치만, 없으면 빈 배열). 6절의 관련도 하한 줄을 지움.
- 2026-12-02(v0.8): 1절 `ADMIN` 의 A급 열람 기준 반영(자기 부서가 열람 부서에 있을 때만, 서버는 이미 이렇게 동작). 6절의 같은 줄을 지움.
- 2026-12-02(v0.7): 3절 `related_laws` 를 실데이터 모양에 맞춤. 여러 부분(`-Pnn`)으로 나뉜 법령은 한 법령으로 묶음, `doc_code` 는 맞은 부분의 코드, `title` 은 끝 부분 번호만 뗌, 질의 확장은 쓰지 않음. 5절에 법령 찾기만 실패할 때(빈 배열) 추가. 6절에 관련도 하한 추가(백엔드 결정).
- 2026-12-03(v0.10): 3절 용어 카드의 `dept_owner` 는 늘 부서 코드이고 전사 공통은 `COMMON`(용어 사전의 빈 값도 `COMMON` 으로 읽음)[백엔드 결정].
