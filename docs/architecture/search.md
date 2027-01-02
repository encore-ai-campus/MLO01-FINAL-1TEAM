# search — 문서·용어 바로 찾기

> 아키텍처 모듈 문서 · 초안 v0.8 · 2026-12-28 · 큰 틀은 [`architecture.md`](../architecture.md), 표기는 그 문서 §0
>
> **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 적습니다. 회사 설정 `search_tuning`(보이는 수 · 최소 시간), 회사가 바꾸는 보기 규칙, 이전 자료 검색의 용어 카드가 모두 반영돼 있습니다.

- **코드 위치**: `apps/rag_api/search/`
- **Operation**: `search.documents`
- **하는 일**: `knowledge_engine.retrieve` 로 찾은 후보를 문서 단위로 묶어 관련도순으로 돌려주고, 용어 칩·카드와 안내를 붙입니다.
- **쓰는 데이터**: 없음. 후보와 문서 메타는 `knowledge_engine` 이, 용어 정의는 `settings` 의 메모리 사전이 줍니다.
- **부르는 모듈**: `knowledge_engine`(찾기·존재 공개 안내), `settings`(메모리 사전의 용어 정의)
- **생성 LLM**: 자연어 문장을 넣어도 QA 엔진과 생성 LLM 을 부르지 않습니다. 클라이언트를 import 하지 않고(`architecture.md` §1.2 원칙 2), 실행 중 생성 호출 카운터로 한 번 더 확인합니다.

---

## 1. 흐름

```mermaid
flowchart TB
    IN["웹 검색 · MCP<br/>+ AuthContext"]
    RET["01 knowledge_engine.retrieve<br/>정규화 · 확장 · 채널 · 열람 조건 · 합치기"]
    GROUP["02 Document Grouper<br/>문서별 발췌(기본 2개)"]
    HINT["03 존재 공개 안내<br/>첫 쪽이면 늘 knowledge_engine.discoverable_hints"]
    OUT["04 Result Formatter<br/>documents · total · next_cursor · status<br/>첫 쪽에만: reference_templates · reference_cases · term_cards<br/>concepts · notices · related_laws"]

    IN --> RET --> GROUP --> HINT --> OUT
```

- 찾기 단계의 세부(정규화, 온톨로지 확장, 전략, 키워드(BM25)·벡터 채널, RRF)는 `knowledge_engine.md` §4 입니다. 검색 화면은 그래프 채널을 쓰지 않습니다.
- 결과에는 문서 목록 말고도 표준 양식 · 외부 참고 사례 · 용어 카드 · 용어 칩 · 안내 · 관련 법령이 있습니다. 이 여섯은 첫 쪽에만 옵니다(`api/search_documents.md` 3절).

## 2. 입력

- 입력은 `query`(기본 200자), `dept_filter`, `doc_types`, `limit`(기본 10, 최대 30. 수는 회사 설정), `include_benchmark`, `cursor` 입니다(`api/search_documents.md` 2절). 권한 정보는 `AuthContext` 에서만 가져옵니다.
- 검색 전략은 요청으로 받지 않습니다. 서버가 `hybrid`(키워드 + 벡터)로 찾습니다(`knowledge_engine.md` §4.2).
- 벤치마크 자료는 일반 검색 화면에서 넣지 않습니다(`include_benchmark` 는 명시 요청일 때만, 약속서 회신 §4).

## 3. 결과 묶기 (6-01~6-03·6-05)

- 결과는 문서 단위로 묶습니다. 문서마다 대표 조항 발췌를 붙입니다(`section_path` + 본문 앞부분). 개수와 길이는 회사 설정 `search_tuning.display` 이고 기본은 2개 · 200자입니다.
- `total` 은 공용 조건을 통과해 묶은 문서 수입니다. 후보는 채널마다 상한까지만 뽑으므로 "전체 일치 수"가 아니라 "찾은 문서 수"입니다.
- 시행일이 미래인 문서에는 `effective_from` 을 담아 시행 예정 배지를 붙이게 합니다.
- 외부 표준 양식(`standard_template`)은 사내 규정과 따로 묶어, 관련된 것이 있으면 사내 규정 아래 "외부 표준 양식 · 참고용"으로 항상 보입니다(서브기획 6-04).
- 부서 필터 기본값은 "열람 가능 전체"이고, "내 부서" 빠른 필터는 소관 부서를 요청자 부서로 좁힙니다(서브기획 6-08). 조건은 `knowledge_engine` 이 후보 SQL 에 겁니다.
- 첫 쪽에는 결과가 몇 건이든 존재 공개 안내를 찾아 붙입니다(QA 기준서 120줄, `knowledge_engine.md` §3).

## 4. 용어

- **칩**(6-07): 자동완성 API 는 두지 않습니다. 응답에 질의와 맞은 표준 용어(`canonical_term`) 목록을 담고, 화면이 요청자 부서의 `ojt_questions_json` 과 함께 칩으로 보여 줍니다.
- **용어 카드**(서브기획 6-06): 검색어가 표준 용어나 등록된 약어·동의어와 정확히 일치할 때만 결과 위에 카드를 냅니다. 표준 용어, 짧은 정의(`description`), 일치한 표현을 담습니다.
  - 이전 자료 검색(`search/archive.py`)도 같은 함수로 같은 카드를 냅니다. 찾은 판이 언제 것이든 **지금 사전의 뜻**이고, 결과가 0건이어도 옵니다. 이전 자료 검색은 동의어로 넓혀 찾지 않습니다(`api/search_archive.md` 3절).
- **부서별 해설**(7-07)
  - 용어 정의(`description`)와 동의어의 원본은 `ontology_concept` 입니다. B급 개념의 카드는 그 부서의 B급 문서를 볼 수 있는 사람에게만 냅니다(회사가 문서 종류로 보기를 나눴으면 출처 문서의 종류도 봄, 04 v2.1 "B급 비노출"). C급과 D급에도 문서와 같은 조건을 겁니다. 로그인하지 않았거나 승인 전이면 D급 개념의 카드만 나옵니다. 그래서 비로그인 화면에서는 사내 용어의 카드가 비어 있습니다.
  - 같은 용어가 부서마다 뜻이 다르면 요청자 부서(`ontology_concept.dept_owner`)의 해설을 먼저, 다른 부서·전사 해설을 아래에 보입니다.
  - 비로그인·승인 전 계정은 부서가 없으므로 전사 해설을 먼저 둡니다(`auth.md` §2).

## 5. 성능과 측정

- **목표**: 검색 p95 ≤ 1초, 생성 LLM 호출 0건(기획 00 성공 지표)
- **최소 시간**: 찾기 하나는 적어도 0.5초 걸립니다. 회사 설정 `search_tuning.min_ms`(`knowledge_engine.md` §2.2). 목표 p95 1초 안에 듭니다. 평가 스크립트는 이 값을 끄고 잽니다.
- **대체 동작**: 임베딩 장애면 `knowledge_engine` 이 키워드 채널만으로 줄이고 `status.is_fallback` 을 담아 줍니다. 응답에 그대로 넣습니다(`knowledge_engine.md` §4.6).
- **측정 지표**: `Recall@5`(목표 ≥ 85%), `nDCG`, `MRR`, 결과 없음 비율, 검색 p95, 생성 LLM 호출 수(목표 0)

## 6. 바뀐 곳

- 2026-12-28(v0.8). 이전 자료 검색의 용어 카드(§4).
- 2026-12-28(v0.7). 마지막 코드(`547f03e2`)와 대조해 고침: 존재 공개 안내는 결과 건수와 관계없이 첫 쪽마다(§1 · §3), 결과에 오는 것 모두(§1), 용어에도 문서와 같은 보기 조건(§4).
