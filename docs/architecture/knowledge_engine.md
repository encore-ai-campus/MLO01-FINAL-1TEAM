# knowledge_engine — 공용 코어 (열람 판정·찾기)

> 아키텍처 모듈 문서 · 초안 v0.12 · 2026-12-31 · 큰 틀은 [`architecture.md`](../architecture.md), 표기는 그 문서 §0
>
> **적용 범위**: `dev` (`1efc7e0d8`) 기준 구현을 적습니다. 회사 설정 `document_view_permissions` · `roles`, `search_tuning`(찾기 최소 시간 포함), 볼 수 있는 판 우선 선택, 순위 모델 자리(`ranking`), 모델 교체 시 벡터 채널 자동 닫기, 흐름도 단계 번호 재정렬, 규정 충돌 우선순위 판정(`conflict_priority.py`)이 모두 반영돼 있습니다.

- **코드 위치**: `apps/rag_api/knowledge_engine/`
- **하는 일**: 검색(`search`)과 AI 답변(`qa`)이 함께 쓰는 공용 코어입니다.
  - 열람 판정 `acl_predicate`(§2)
  - 존재 공개 안내(§3)
  - 질의를 받아 후보를 찾아 합치기까지(`retrieve`, §4)
  - 협업 그래프 읽기(§5)
- **쓰는 데이터**: 읽기만 합니다(§6). 검색 후보는 검색 포트(지금은 PG 어댑터)가 열람 조건 안에서 뽑고, 본문 · 문서 메타는 원본 저장소가 열람 · 현행 조건을 다시 걸어 PG 에서 읽습니다(§1.3). 문서 · 청크를 직접 읽는 것은 모듈 경계 규칙의 유일한 예외입니다(`architecture.md` §2.3).
- **부르는 모듈**: `settings`(메모리의 온톨로지 사전), `rag_shared`(토큰화, 임베딩 클라이언트, 현행 판 조건, 열람 판정 `policy`, SQL 조각). `rules` 는 부르지 않습니다. 찾고 합치는 값은 회사 설정 `search_tuning` 이고 부르는 쪽이 넘깁니다.
- **부르는 쪽**: `search`, `qa`, `documents`(원문·이전 버전), `feedback`(신고 검수 근거 불러오기)
- **생성 LLM**: 클라이언트를 import 하지 않습니다(`architecture.md` §1.2 원칙 2).

---

## 1. 하는 일과 인터페이스

키워드·벡터·그래프 세 채널과 PG 채우기가 모두 같은 열람 조건 값(`AccessFilter`, `acl.py` 가 계산)을 받습니다. PG 로 그리면 `acl_predicate` 와 같은 SQL 조각입니다. 기획 어휘(온톨로지 사전)는 채널을 따로 두지 않고 각 채널에 붙여 씁니다(§4.3). 온톨로지 사전은 `settings` 가 앱 시작, 팩 전환, 사전 갱신 때 메모리에 올리므로 질의를 처리하는 동안에는 사전 때문에 DB 를 읽지 않습니다.

### 1.1 다른 모듈이 부르는 것

```python
class KnowledgeEngine:
    async def retrieve(self, q: RetrievalQuery, who: Reader, *, today: date) -> RetrievalResult: ...  # §4
    async def discoverable_hints(self, q: str, who: Reader, *, today: date, tuning: SearchTuning) -> list[DiscoverHint]: ...  # §3
    async def procedure_graph(self, doc_ids: list[str], who: Reader, *, today: date, gate: Gate, hops: int) -> list[GraphItem]: ...  # §5

# §2.2. 문서를 읽는 모든 SQL 이 씀
def acl_predicate(who: Reader, packs: list[str], today: date, d: str = "d", v: str = "v", *, gate: Gate) -> Sql: ...
```

- `Reader` 는 요청자(`AuthContext`)와, 그 사람에게 회사의 보기 규칙과 역할을 풀어 낸 범위입니다. 요청마다 한 번 만듭니다(`rag_shared/policy/document_view.py`). 사람 정보만으로는 열람 조건을 만들 수 없습니다.
- `gate` 는 기본값이 없어 꼭 적습니다. `READ` 는 검색 · 답변 · 원문처럼 본인이 읽는 갈래이고, `DERIVE` 는 볼 수 있는 A급도 쓰지 않는 갈래입니다(이전 자료 검색, 추천 질문에서 온 질문).
- `today` 는 한국 날짜이고 부르는 쪽이 요청마다 한 번 정합니다.

### 1.2 검색·QA 와 나누는 선

| 단계 | 맡는 모듈 |
|---|---|
| 입력 계약 확인, 호출 한도, 계정 상태 확인 | 입구(`contracts`·`adapters`)와 인증 모듈 |
| 질의 정규화 → 온톨로지 확장 → 전략 → 채널 실행 → 열람·현행 조건 → 합치기 → 모델의 차례(답변만, 회사가 골랐을 때) | **`knowledge_engine.retrieve`** (§4) |
| 검색 첫 쪽과 모든 답변의 존재 공개 안내(결과 건수와 관계없음) | **`knowledge_engine.discoverable_hints`** (§3) |
| 문서별 묶음, 용어 칩·카드, 응답 모양 | `search` |
| 근거 판정, 근거 선택, LLM, 인용 검증, 답변 조립 | `qa` |

- `search` 와 `qa` 는 정규화·확장·합치기를 따로 만들지 않고 `retrieve` 를 부릅니다. 그래서 두 경로의 열람 판정, 현행 버전 조건, 동의어 처리가 반드시 같습니다.
- 문서 메타(제목, 버전, 시행일, 소관 부서, 순위 등급)는 `retrieve` 가 검색 후보를 PG 에서 채울 때 함께 읽어 돌려줍니다(§1.3, §4.5). `search`·`qa` 는 `document` 테이블을 따로 읽지 않습니다.

### 1.3 안쪽 채널과 확장

채널은 포트(`knowledge_engine/ports.py`) 뒤에 둡니다. 검색 저장소를 바꿀 때 어댑터만 갈아 끼웁니다. 지금 어댑터는 PG(`knowledge_engine/pg_backend.py`)이고, 그래프만 Apache AGE(`knowledge_engine/age_backend.py`)를 고를 수 있습니다.

- 환경 변수 `GRAPH_BACKEND` 가 `pg`(기본)나 `age` 입니다. `age` 면 시작할 때 AGE 가 준비됐는지 확인하고, 준비되지 않았으면 시작하지 않습니다.
- AGE 가 도중에 실패하면 그 물음은 PG 그래프로 답하고 운영 로그 `search.graph_fallback` 을 남깁니다. PG 그래프도 실패하면 관계 없이 답하고 `search.fallback` 을 남깁니다. 답은 `is_fallback` 으로 표시됩니다.
- 앱 시작 · 평가 스크립트가 같은 조립 함수 `build_search(pool, embedder, cfg)` 로 만듭니다.

```python
class KeywordIndex(Protocol):   # BM25
    async def search(self, flt: AccessFilter, query: str, k: int) -> list[KeywordHit]: ...
    async def representative(self, flt: AccessFilter, doc_ids: list[str], query: str) -> list[KeywordHit]: ...
    async def term_stats(self, today: date) -> TermStats: ...
class VectorIndex(Protocol):    # pgvector HNSW
    async def search(self, flt: AccessFilter, vector: list[float], k: int) -> list[VectorHit]: ...
class LawIndex(Protocol):       # 관련 법령(열람 제한 없음, 그날 시행 판만)
    async def keyword(self, today: date, query: str, k: int, *, numbered: bool = False) -> list[LawRow]: ...
    async def vector(self, today: date, vector: list[float], k: int, *, numbered: bool = False) -> list[LawRow]: ...
class GraphStore(Protocol):     # knowledge_assertion 명제(§5)
    async def step_edges(self, flt: AccessFilter, frontier: Sequence[str], *, relation_type: RelationType,
                         direction: Direction, limit: int) -> list[GraphEdge]: ...  # 한 단계씩 물음
class ArchiveSearch(Protocol):  # 이전 자료 검색 통째(경계 계약 4.14)
    async def search(self, body, who: Reader, trace_id, *, tuning: SearchTuning, today=None) -> ArchiveSearchResponse: ...
class Embedder(Protocol):       # 동기 함수, 엔진이 스레드로 부름
    def embed_query(self, text: str, *, pack=None, trace_id=None, question_text=None) -> list[float]: ...
```

- **열람 조건은 값으로 넘깁니다.** `acl.py` 가 요청자 · 활성 팩 · 오늘 · 필터로 `AccessFilter` 를 만들고(§2), 어댑터는 그것을 자기 엔진의 필터 문법으로 옮기기만 합니다. 거른 뒤 상위 K 를 뽑습니다(뽑은 뒤 거르지 않음).
- **검색 포트는 후보만 돌려줍니다.** 키워드는 `KeywordHit(chunk_id, doc_id, bm25)`(대표 청크는 토큰이 안 맞으면 `bm25=None`), 벡터는 `VectorHit(chunk_id, doc_id, distance)` 입니다. 법령은 공개 자료라 채운 행(`LawRow`)을 돌려주고, 법령 찾기 장애는 `IndexUnavailable` 로 올립니다(엔진이 관련 법령만 빈 목록으로 줄임).
- **본문 · 문서 메타는 PG 원본에서 다시 읽습니다(PG 채우기).** 원본 저장소 `DocumentStore`(PG 고정, 포트 아님)가 후보 `chunk_id` 로 본문 · 토큰 · 판 · 문서 메타를 읽으면서 열람 · 현행 조건을 다시 겁니다. 빠진 후보는 버리고, 순위 · RRF · `vector_top1_cosine` 은 남은 것으로만 셉니다. 외부 검색 엔진의 색인이 늦어도(열람 범위를 줄였는데 외부 색인에는 넓은 값이 남음) 권한 밖 결과와 그 점수가 응답 · 근거 부족 판정에 들어가지 않습니다.
  - 채우기 조회는 `hybrid` 한 번, `graph_hybrid` 두 번입니다(첫 합치기의 동점 규칙이 문서 메타를 보므로 키워드 · 벡터를 먼저 채우고, 그래프 대표 청크 중 아직 안 채운 것을 한 번 더). 후보 수십 개를 기본 키로 읽는 조회라 비용은 후보 수 × log(청크 수)입니다.
  - 그래프 명제도 같은 원칙입니다. 엔진이 명제의 번호(`assertion_id`)로 PG 원본을 다시 읽어 맞지 않는 명제를 버립니다(§5).
- PG 어댑터는 같은 조건으로 뽑으므로 다시 확인에서 빠지는 것이 없고, 검색 결과는 포트를 넣기 전과 바이트로 같습니다(2026-12-09 문항 126개 비교).
- 포트 계약 시험(`tests/integration/test_search_ports.py`)은 어댑터 만드는 함수를 인자로 받아 열람 · 현행 판 · 팩 · 거른 뒤 상위 K · 순서 · 필터 · 법령 · 그래프 · 검색 통계 · 대표 청크 · 채우기 다시 확인 · 이전 자료 검색 · 장애를 확인합니다. 새 엔진 어댑터는 이 시험을 통과해야 바꿔 끼울 수 있습니다.

| 지금 | 늘릴 때 |
|---|---|
| PostgreSQL + pgvector HNSW(iterative scan) | 전용 검색 엔진 |
| PostgreSQL BM25 확장(Kiwi 토큰) | OpenSearch 등 |
| `knowledge_assertion` 을 한 단계씩 물음(§5). PG(기본) 또는 Apache AGE(경계 계약 4.9) | 별도 그래프 저장소 |
| 같은 서버의 임베딩 런타임 | 별도 모델 서버 |

## 2. 열람 판정 (A2)

### 2.1 판정 요소

| 요소 | 내용 | 근거 |
|---|---|---|
| 문서 열람 대상 | `document.allowed_depts`(`TEXT[]`, GIN, 기본 `{ALL_EMP}`). 값은 세 계층입니다: `PUBLIC`(비로그인·승인 전 포함 공개), `ALL_EMP`(승인 임직원 전사), 부서 코드(해당 부서원, `department` 표의 코드). 세 계층은 CHECK 로 섞을 수 없습니다. 파이프라인이 머리말 `allowed_depts` 에서 적재하고, 게시할 때 `current_version_id` 와 같은 행에서 함께 바뀝니다. 문서 단위 | 04 v1.8 |
| 보안 등급 | `document.security_level`(A~D). 열람 대상과 짝: D ↔ `PUBLIC`, C ↔ `ALL_EMP`, A·B ↔ 부서 목록(CHECK). 존재 공개는 B 만 켤 수 있음(§3) | 04 v2.1 |
| 사용자 부서 | 요청자의 `dept_code` 와 `extra_depts`(겸직)의 합집합. 정한 날까지 한시로 열린 부서(`granted_depts`)는 **B급까지만** 더해지고 A급에는 듣지 않음. 누가 어느 부서의 어떤 종류를 보는지는 회사 설정 `document_view_permissions` 이고 이것이 기본값 | 열람 정책 기본값 |
| 전사 관리자(`COMPANY_ADMIN`) | 모든 문서. 설정으로 줄지 않음 | 전사 관리자 정책 |
| 시스템 관리자(`ADMIN`) | 전 직원 문서(C · D급)와 자기 부서 B급 문서(검색·답변 근거·원문 보기·그래프). 기본값에서 A급과 다른 부서 B급은 못 봄(회사가 `roles.ADMIN.grade_a` 를 부여할 때만 A급 열람 가능). 처리 확인과 메타 관리는 관리 화면에서 따로 | `roles.py` 기본값, 12-31 사용자(#237 검토 4) |
| A급을 보는 역할 | 허용 부서에 자기 부서가 있어도 역할 설정(`roles` 의 `grade_a`)이 열린 역할만. 기본은 전사 관리자(`COMPANY_ADMIN`)와 부서 관리자(`DEPT_MANAGER`, 자기 부서)이고 **시스템 관리자 · 사원 · 신입은 기본값에서 못 봄** | 서비스 기획서 v2.0 46줄, `roles.py` |
| 비로그인·승인 전 계정 | `PUBLIC` 문서만 | `auth.md` §2 |
| 현행 버전 | `current_version_id` 가 가리키는 active 버전이고 종료일이 오늘 이후(`rag_shared.current_version`, `documents.md` §2) | 기획 02 §1-3, 경계 계약 4.1 |
| 활성 지식 팩 | `knowledge_pack IN ('base', 활성 팩)` | 지식 팩 격리 규칙 |

- `document_acl` 테이블과 `access_level` 은 없어졌습니다(04 v1.8). 편집·검수·급히 내리기 권한은 역할과 소관 부서로 판정합니다(`auth.md` §5).
- 폐지된 부서(`department.is_active = false`)도 열람 판정에서는 거르지 않습니다. 그 부서의 기존 문서는 그대로 검색됩니다.

### 2.2 공용 조건

열람 판정은 검색 후보를 뽑는 SQL 안에서 합니다(기획 02 §1). 누가 어느 문서를 보는지는 `rag_shared/policy/document_view.py` 한 곳이 정하고, `acl_predicate` 는 현행 판과 활성 팩을 더합니다. 아래 읽기 경로가 모두 이 조건을 씁니다.

- 검색 후보·건수·발췌
- 원문·이전 버전
- QA 근거·인용
- 협업 흐름도·충돌 카드
- MCP
- 신고 검수
- 존재 공개 안내(이 조건을 통과하지 못한 문서만 찾음, §3)

```text
후보 = 현행 버전(documents.md §2)의 청크
  AND document.knowledge_pack IN ('base', 활성 팩)
  AND document 가 요청자의 보기 규칙 가운데 하나에 맞음(열람 부서 · 문서 종류)
  AND (document.security_level <> 'A' OR 역할의 A급 부서가 document.allowed_depts 에 있음)

아래는 규칙의 기본값

열람 집합 =
  비로그인, PENDING, REVISION_REQ, REJECTED → {PUBLIC}
  system(MCP 시스템 토큰)                    → {PUBLIC, ALL_EMP}
  ACTIVE                         → {PUBLIC, ALL_EMP, dept_code} ∪ extra_depts
```

- 04 §4 검색 패턴(`d.current_version_id = c.version_id`, `d.allowed_depts && :user_depts`, `d.knowledge_pack = ANY(:active_packs)`)을 따릅니다. `:user_depts` 에 넣는 값만 요청자 상태로 정합니다.
- `ACTIVE` 의 열람 집합에서 `PUBLIC` 을 빠뜨리면 직원이 회사 소개서를 못 봅니다. 열람 판정 테스트에 넣습니다(`architecture.md` §8).
- 04 패턴에 두 가지를 더합니다.
  - 포인터가 가리키는 버전의 상태 확인(`documents.md` §2)
  - 역할의 조건은 회사 설정을 따르고 `ADMIN` 만의 조건은 없음(12-31 사용자)
- CI 에서 `acl_predicate` 를 거치지 않는 문서 조회 SQL 이 없는지 정적으로 검사합니다(`architecture.md` §8).
- **채널마다 안에서 겁니다.** 키워드·벡터·그래프 채널 모두 검색 SQL 안에 이 조건을 넣고, 그 안에서 상위 K 개를 뽑습니다. 상위 K 개를 먼저 뽑은 뒤 거르면 열람 범위가 좁은 사용자의 후보가 모자랍니다.
- **힌트는 허용 목록이 아닙니다.** `related_doc_ids`, 그래프 항목, 개념 일치는 후보를 고르는 힌트일 뿐이고, 모두 이 조건을 통과해야 후보가 됩니다.
- **점수 원값은 내보내지 않습니다.** BM25 통계(문서 수·단어 빈도)는 권한과 관계없이 전체 청크로 계산됩니다. 점수 원값을 응답에 담으면 권한 밖 문서의 단어 빈도를 짐작할 수 있으므로, 응답에는 순위로 정렬한 결과만 담습니다.
- **볼 수 있는 판을 먼저 고르고 그 안에서 찾습니다.** DB 는 낱말마다의 통계로 찾는 방법을 고르는데, 그 통계에 볼 수 없는 문서의 낱말이 들어 있습니다. 먼저 좁히지 않으면 볼 수 없는 낱말 하나로 743ms 가 23ms 로 바뀌는 질문이 있었습니다. 볼 수 있는 판이 1,000개를 넘는 사람은 좁히지 않고 찾습니다. 이전 자료 검색도 볼 수 있는 판을 먼저 고릅니다.
- **걸린 시간도 고르게 합니다.** 키워드 채널은 색인을 점수 순서로 읽으며 볼 수 없는 청크를 지나가므로, 그런 청크에만 있는 흔한 낱말을 많이 넣은 질문은 더 걸립니다(낱말 30개 넘게, 청크 37,677개에서 230 ~ 298ms). 그래서 찾기 하나(`retrieve`)와 이전 자료 검색은 빨리 끝나도 적어도 회사 설정 `search_tuning.min_ms`(기본 500ms, 300 ~ 1000)가 걸립니다. 기다리는 동안 DB 연결을 쥐지 않고, 실패는 기다리지 않습니다. 이보다 오래 걸린 찾기는 가리지 못합니다. 넘은 횟수가 지표 `rag_search_over_min_total` 이고, 늘면 다시 잽니다.

### 2.3 권한 밖 문서의 노출

- 권한 밖 문서는 검색 결과·건수·발췌·QA 근거에 나타나지 않습니다. 모두 공용 조건을 통과한 후보로만 만들기 때문입니다(기획 목표: 권한 외 노출 0건).
- **회신으로 정해진 것**
  - 자동완성 API 는 두지 않습니다(6-07).
  - 근거가 없을 때의 문구는 권한 밖 때문이어도 R3 문구 하나입니다.
- **감사**
  - 요청이 문서를 직접 지목했는데 볼 수 없으면 `acl_denied` 를 남깁니다. 시스템 관리자가 볼 수 없는 A급을 직접 열어도 똑같이 남깁니다. 원문 열기, 문서를 골라 묻기(5-13), 신고 검수가 해당합니다.
  - 검색 후보에서 빠지는 것은 남기지 않습니다.
- **직접 열기 응답**(약속서 회신 §4)
  - 존재 공개 문서: `403 ACL_DENIED` + 소관 부서명·협조전 문구
  - 그 밖의 볼 수 없는 문서: 없는 문서와 같은 `404 NOT_FOUND`. 문서 ID 를 바꿔 가며 열어 존재 공개를 켜지 않은 문서가 있는지 알아내지 못하게 합니다.
  - 비로그인·승인 전 요청: `404`
  - 있는데 볼 수 없는 문서면 누구의 요청이든 감사 로그 `acl_denied` 를 남깁니다. 없는 문서 · 현행이 아닌 문서 · 활성 팩 밖의 문서는 남기지 않습니다.
- **성공한 열람**: 원문 보기가 성공하면 등급과 관계없이(A~D) `doc_view` 를 남깁니다(`documents.md` §6). 검색 호출은 남기지 않고, AI 답변은 `qa_answer` 로 남깁니다(`audit.md` §2).
- **협업 흐름도·충돌 카드**: 권한 밖 문서를 가리키는 항목은 응답에서 뺍니다(§5)
- 검수 화면에서 검수자가 볼 수 없는 근거(8-01): B급은 조각 번호와 소관 부서, A급은 조각 번호만 보입니다(`feedback.md` §2).

## 3. 존재 공개 안내

검색과 답변은 `discoverable_hints` 를 같이 씁니다. 직접 열기는 `documents` 가 그 문서 하나만 봅니다.

- **표시**: `document.is_discoverable`(기본 `false`). **B급만 켤 수 있습니다**(서비스 기획서 v2.0 46 ~ 49줄). A · C · D급은 `409 NOT_GRADE_B` 이고, A급은 DB 의 CHECK 도 막습니다. 누가 켜는지는 회사 설정 `document_permissions` 가 정하고 기본값은 시스템 관리자입니다. 전사 관리자는 늘 됩니다(2-15, 쓰기는 `documents`).
- **언제**
  - 검색의 첫 쪽마다. 결과가 몇 건이든 찾습니다(`search`)
  - 답변마다. 답변 · 근거 부족 · 발췌 대체 응답 모두입니다(`qa`)
  - 위의 둘은 "결과 건수와 무관"이 기준입니다(QA 기준서 120줄)
  - 볼 수 없는 문서를 직접 열려고 할 때(P3 "차단되었을 때", `documents`). `403 ACL_DENIED` 의 `error` 에 소관 부서명과 협조전 문구를 담습니다(약속서 회신 §4)
- **무엇을 찾나**: 요청자가 볼 수 없고 `is_discoverable = true` 인 현행 문서 중 제목이 질의와 맞는 것만 찾습니다. 질의어를 용어 사전 동의어로 넓혀서도 맞춥니다(예: 연봉 ↔ 급여). 본문(`chunk`)은 찾지 않습니다(K3). 동의어 확장에는 요청자가 볼 수 있는 개념만 씁니다(B급 개념은 그 부서, §4.3).
- **누구에게**: 승인된 계정(`ACTIVE`)에만 냅니다. 비로그인·승인 전 계정에는 내지 않습니다(`auth.md` §2).
- **보여 주는 것**(P3)
  - 소관 부서 코드와 부서명. 엔진은 `department.default_name` 을 주고, 응답에 내는 표시 이름은 `search` 가 활성 팩 라벨(`pack_labels_json`)을 먼저 씁니다(`api/common.md` 5절)
  - 문서 제목
  - 협조 안내 문구(회사 설정 `answer_texts.cooperation_request`)
- **제목 공개**: 서브기획 회신은 "관리자가 문서별로 제목 공개를 승인한 경우에만 원래 제목 표시"입니다. 메인기획 P3 은 제목이 민감한 문서는 존재 공개를 켜지 않는다고 했으므로, 존재 공개 표시(`is_discoverable`)를 켜는 것을 그 승인으로 읽습니다.
- **구현**
  - 제목 매칭은 질의의 Kiwi 토큰과 그 동의어(메모리 사전)를 제목 토큰과 비교하는 별도 SQL 하나입니다.
  - 응답에서는 검색 결과 목록(`documents`)과 나눠 안내 카드(`notices`, `kind: discoverable`)에 담습니다(`api/search_documents.md` 4절). Golden QA 열람 차단 검색 문항(`GQA-ACL-003`)은 `documents` 에 기밀 문서(`IT-HR-007`)가 0건이고 기밀 본문·수치가 없으면 통과이고(Golden QA v2 기대 "IT-HR-007 본문 검색 결과 0건 노출". 벡터 검색은 볼 수 있는 다른 문서를 늘 내므로 결과 전체가 0건일 수는 없음), 안내 영역에 소관 부서·제목·협조전 문구가 나오는 것은 정상입니다.
  - 검색 첫 쪽과 답변마다 SQL 이 하나 더 돕니다. 대상이 공개 표시 문서뿐이라 작습니다.

## 4. 찾기 (`retrieve`)

`search` 와 `qa` 가 같은 함수를 부릅니다. 채널은 키워드·벡터·그래프 셋이고, 기획 어휘는 채널에 붙여 씁니다(§4.3). 정규화·질의 확장은 모두 결정적 규칙이고, 여기서는 생성 LLM 으로 질의를 바꾸지 않습니다. 이어 묻는 질문을 다시 쓰는 일은 `qa` 가 부르기 전에 합니다(`qa.md` §2).

### 4.1 흐름

```mermaid
flowchart TB
    IN["RetrievalQuery + AuthContext<br/>질의 · 필터 · 상한"]
    NORM["01 Query Normalizer<br/>유니코드 · Kiwi 형태소 (온톨로지 사용자 사전)"]
    ONT["02 Ontology Expander<br/>개념 매칭 · 동의어 확장 (기본은 켜짐)"]
    STRAT["03 Strategy<br/>hybrid (기본) · graph_hybrid (절차 질문)"]
    K["Keyword Channel (BM25)<br/>Kiwi 토큰 · 확장을 끄지 않았으면 동의어와 대표 사규<br/>공용 조건 안에서 Top-K"]
    V["Vector Channel (필수)<br/>원래 질의 임베딩 · HNSW iterative scan<br/>공용 조건 안에서 Top-K"]
    G["Graph Channel<br/>knowledge_assertion 앞뒤 단계<br/>공용 조건 안에서"]
    HYD["PG 채우기<br/>본문 · 문서 메타 + 열람 · 현행 다시 확인"]
    FUSE["04 RRF · 중복 제거<br/>동점이면 공식 사규 먼저 (R1)"]
    RANK["05 모델의 차례 (ranking)<br/>답변만 · 회사가 모델을 골랐을 때 · 기본은 규칙"]
    OUT["RetrievalResult<br/>청크 + 문서 메타 · 맞은 개념 · status"]

    IN --> NORM --> ONT --> STRAT
    STRAT --> K --> HYD
    STRAT --> V --> HYD
    HYD --> FUSE
    FUSE -.->|"graph_hybrid 일 때만 · 상위 문서가 씨앗"| G -.-> HYD
    FUSE --> RANK --> OUT
```

- 점선은 조건이 맞을 때만 지나가는 길입니다. 그래프 채널은 첫 합치기 뒤에 돌므로 그 시간이 전체 시간에 더해집니다.
- 근접성 보정 · 재순위 · 개념 일치 가산점은 아직 없어 그림에 넣지 않았습니다(§4.4).
- 공용 조건(`acl_predicate`·현행 포인터·활성 팩·필터)은 따로 거치는 단계가 아니라, 세 채널의 검색 SQL 과 PG 채우기 SQL 안에 들어갑니다(§2.2). 채우기는 `hybrid` 한 번, `graph_hybrid` 두 번입니다(그래프 채널은 첫 합치기로 고른 상위 문서에서 시작하므로, 키워드 · 벡터를 먼저 채운 뒤 그래프 대표 청크를 한 번 더 채움, §1.3).

### 4.2 채널과 전략

1. **입력**: 질의, 필터(소관 부서 `dept_filter`, 문서 유형 `doc_types`, `include_benchmark`), 채널별 후보 상한. 전략은 요청으로 받지 않고 서버가 정합니다(검색 요청에 전략 필드 없음, `api/search_documents.md` 2절). 권한 정보는 `AuthContext` 에서만 가져옵니다.
2. **형태소 분석**
   - Kiwi 사용자 사전에 `ontology_concept` 의 승인·활성 개념(`status = 'approved' AND is_active`)의 `canonical_term` 과 `synonyms` 를 넣습니다. 적재·빌더·질의가 같은 `tokenize_ko`(`rag_shared`)와 같은 사전 버전을 씁니다. 개념에도 문서와 같은 보기 조건을 겁니다. 그래서 B급 개념은 그 부서의 B급 문서를 볼 수 있는 사람에게만 쓰고(04 v2.1 "B급 비노출"), C급 개념은 전 직원 문서를 볼 수 있는 사람에게만 씁니다. 로그인하지 않았거나 승인 전이면 D급(`PUBLIC`) 개념만 씁니다. A급은 누구에게도 쓰지 않습니다.
   - 사전은 `settings` 가 메모리에 올린 것을 씁니다(`settings.md` §2).
3. **키워드 채널 (BM25)**
   - Kiwi 토큰으로 찾는 어휘 검색입니다. 같은 단어(형태소)가 있어야 걸립니다. 회사가 동의어 확장을 끄지 않았으면 `synonyms` 로 질의를 넓히고, 맞은 개념의 `related_doc_ids` 문서(대표 사규)를 키워드 목록의 맨 끝에 붙입니다. 후보에 들게 할 뿐 앞세우지 않습니다.
   - 순위는 BM25(드문 단어 가중·단어 빈도·문서 길이 보정)로 매깁니다. 04 §4 SQL 의 `ts_rank_cd` 는 드문 단어 가중(IDF)이 없어, 백엔드 결정으로 BM25 로 바꾸고 통합 기획에 전달했습니다(2026-11-20, `architecture_appendix.md` A28).
   - BM25 는 PostgreSQL 확장을 설치해 계산합니다. 앱에서 따로 계산하지 않습니다.
   - 확장은 `pg_textsearch`(1.5.1 이상)입니다(백엔드 결정, `architecture_appendix.md` A36). 실측 근거는 §7.1 과 `docs/research/BM25 확장 실측 비교.md` 입니다.
   - 색인할 글 컬럼은 따로 두지 않습니다. 확장이 `tsv` 에서 Kiwi 토큰 글을 되살리는 식 인덱스(`tsv_to_text(tsv)`)로 색인하고, 질의도 같은 식을 씁니다(A33). 글 컬럼으로 색인한 것과 결과·점수가 같은 것을 PG 17 에서 1·2순위 확장으로 확인했습니다(`docs/research/BM25 tsv 식 인덱스 검증.md`).
   - PG `simple` 파서가 Kiwi 토큰을 다시 자르면 되살린 글이 달라질 수 있습니다. 하이픈이 든 토큰과 URL 이 그렇고, `tokenize_ko` 가 토큰 안 기호를 지우고 URL 을 빼서 막습니다. 날짜·판 번호(`W_SERIAL`)는 통짜 토큰과 덩어리로 펼쳐 넣습니다(계약 초안 2.2·2.3, 백엔드 결정). 계약 테스트 `test_tsv_roundtrip` 이 확인합니다(`architecture.md` §8).
   - 메일 주소·URL 은 토큰에 넣지 않습니다(백엔드 결정). 이 값으로 찾는 기능은 검색 로직에서 처리합니다. 처리 방식 [미정: 구현 때]. 후보: 질의에서 Kiwi 가 `W_EMAIL`·`W_URL` 로 잡은 값을 공용 조건을 건 같은 SQL 안에서 `content` 에 그대로 있는지 찾아 키워드 후보에 더함.
   - **동의어로 넓혀 찾기**: 기본은 켜짐(`flat`)이고 원문(검색비교설계 26줄)과 같습니다. "지결"로 찾아도 "지출결의" 문서로 넓혀 찾습니다. 회사가 끄면 넓히지 않고 대표 사규도 더하지 않습니다.
     - 켜고 끄는 것과 넓히는 범위는 회사 설정 `search_tuning.expansion` 입니다. `off` 는 끔, `flat` 은 질문과 한 번에 찾기, `hierarchical` 은 따로 찾아 비중을 달리해 합치기입니다.
     - 범위는 용어 5개 · 낱말 20개가 기본입니다. 질의를 끝없이 넓히지 않습니다. 넓힐수록 드문 단어 가중이 묽어지고 관계없는 후보가 늘어납니다.
     - 원래 질의어·표준 용어·동의어 중 어디서 온 낱말인지는 결과의 추적 값(`Trace.keyword_tokens`)에만 들어 있고 평가 스크립트만 읽습니다. 로그나 표에 남기는 것은 **아직 없습니다**.
   - 함수·식 인덱스 DDL(`idx_chunk_bm25`)은 `init_v2.1.sql` 에 들어 있습니다(경계 계약 2.6). 서버 설정 `shared_preload_libraries` 가 필요하고, PG 17 에서 동작은 백엔드가 확인했습니다(`docs/research/PG17 확장 설치 확인.md`).
4. **벡터 채널 (필수)**
   - 임베딩은 필수입니다. 모든 청크는 적재 때 임베딩을 갖고(`chunk.embedding NOT NULL`, 04 DDL), 기본 경로의 모든 질의는 질의 임베딩을 계산합니다. 뜻이 비슷한 조항을 찾는 의미 검색입니다.
   - 모델은 KURE-v3(1,024 차원으로 잘라 씀)입니다(백엔드 결정, `architecture_appendix.md` A38). 모델·차원·접두어·정규화는 질의와 적재가 같은 것을 씁니다. 실측 근거는 §7.2 와 `docs/research/임베딩 모델 실측 비교.md` 입니다.
   - 질의 임베딩에는 원래 질의(유니코드 정규화만)를 넣습니다. Kiwi 로 자른 토큰은 넣지 않습니다. 모델은 문장으로 학습됐기 때문입니다. 동의어로 넓힌 질의를 넣는 것은 PoC 에서 따로 비교합니다(`architecture_appendix.md` A29).
   - 질의·문서 앞에 붙이는 말(접두어·지시문)은 고른 모델의 규칙을 따르고, 한 곳에서만 붙입니다. 라이브러리와 코드가 둘 다 붙이면 두 번 붙습니다.
   - HNSW 에 `SET LOCAL hnsw.iterative_scan = 'relaxed_order'` 를 겁니다(04 §4·§5.2). 그래야 부서 조건을 먼저 걸어도 결과가 k 개보다 모자라지 않습니다. iterative scan 도 탐색 상한(`hnsw.max_scan_tuples`)이 있어 무제한은 아닙니다. 볼 수 있는 판이 1,000개 이하면, 그 판의 번호를 먼저 읽어 찾고 HNSW 색인은 쓰지 않습니다. 이 조합이 p95 1초 안에 드는지, 열람 범위가 좁을 때 후보가 모자라지 않는지는 분석 과제 1에서 확인합니다(`architecture_appendix.md` §3).
5. **그래프 채널**: `graph_hybrid` 일 때만 씁니다. 키워드·벡터로 찾은 상위 문서(씨앗, 기본 3개) 자신을 그 순서대로 넣고, 그 뒤에 씨앗의 앞뒤 단계 문서(`knowledge_assertion`, §5)를 넣은 목록을 셋째 RRF 목록으로 씁니다(§5). 씨앗을 빼고 이웃만 넣으면 이웃 문서가 상위 문서를 밀어내 절차 질문이 아닌 질의의 순위가 크게 떨어집니다(Golden QA v2 측정, 백엔드 결정). 질의할 때마다 명제 표를 한 단계씩 따라갑니다(§5). 미리 계산해 둔 값은 없습니다. 그래서 절차 질문은 그만큼 더 걸립니다.
6. **전략**
   - `hybrid`(기본): 키워드 + 벡터. 모든 질의의 기본 경로입니다.
   - `graph_hybrid`: `hybrid` + 그래프. 관계(앞뒤 절차) 질문에서만 더합니다. QA 는 Query Analyzer 가 절차 질문으로 판별할 때 고릅니다(`qa.md` §2). 검색 화면은 늘 `hybrid` 입니다. 검색에서 고르는 조건 [미정: 검색의 graph_hybrid 조건]
   - 키워드 채널만으로 찾는 것은 임베딩이 장애일 때와 모델 교체 중의 대체 동작뿐입니다(§4.6).
7. **필터**
   - 부서 필터 기본값은 "열람 가능 전체"이고, "내 부서" 빠른 필터는 소관 부서를 요청자 부서로 좁힙니다(서브기획 6-08). 필터는 공용 조건 위에 더하는 조건이라 열람 범위를 넓히지 못합니다.
   - `benchmark` 팩은 빌더 참고 검색과 검색 요청이 명시적으로 원할 때(`include_benchmark`)만 넣습니다(약속서 회신 §4).

### 4.3 기획 어휘를 붙이는 곳

기획 어휘(온톨로지 사전의 표준 용어·동의어·개념)는 별도 채널 없이 아래에 붙습니다.

| 붙이는 곳 | 하는 일 | 근거 |
|---|---|---|
| Kiwi 사용자 사전 | 적재·질의 때 사내 용어를 한 덩어리로 자름 | 온톨로지 사전 정책 |
| 동의어 확장(회사가 끄지 않았을 때. 기본은 켜짐, §4.2) | 키워드 채널 질의를 동의어·약어까지 넓힘("지결" → "지출결의") | 온톨로지 사전 정책 |
| 대표 사규(동의어 확장을 끄지 않았을 때) | 맞은 개념의 `related_doc_ids` 문서를 키워드 목록의 맨 끝에 붙여 후보에 넣음. 순위를 올리지 않음 | 04 `ontology_concept` |
| 개념 일치 가산점(**아직 없음**, §4.4) | 청크 `concept_ids` 가 질의 개념과 겹치면(`&&`, GIN 인덱스) 가산점. 새 후보를 들여오지 않고, 이미 찾은 후보의 순위만 올림. 04 §4 SQL 의 `onto_match` 와 같음 | 04 §4 |
| 용어 칩·카드 | 맞은 개념을 결과에 담음 | `search.md` §4 |
| 존재 공개 안내 | 제목을 동의어로도 맞춤. 동의어 확장이 꺼져 있어도 함 | §3 |

- 청크의 개념 태그(`concept_ids`)는 파이프라인이 적재 때 붙입니다(`[W1-R4-03A]` 5절).
- 개념으로 후보를 따로 뽑는 채널은 두지 않습니다. 동의어 확장이 켜져 있으면 키워드 채널이 같은 사전으로 질의를 넓히므로 겹치는 부분이 큽니다. 필요한지는 Golden QA 로 Recall@5 를 비교해 본 뒤 정합니다(`architecture_appendix.md` A27).

### 4.4 합치기 · 모델의 차례 · 아직 없는 것

- **합치기(04)**: 채널별 후보를 앱에서 RRF 로 합치고 같은 청크를 하나로 합칩니다. RRF 상수와 채널별 비중은 회사 설정 `search_tuning.fusion` 이고 기본은 상수 60, 키워드 · 벡터 · 그래프의 비중 1.0 입니다(비교 설계 W3-R1-02B 11 · 13 · 26줄). 동의어로 찾은 조각(0.4)과 대표 사규(0.25)의 비중은 따로 있고, 따로 찾아 합치는 방식(`hierarchical`)에서만 씁니다. 순서는 소수가 아니라 분수로 더해 견주므로 같은 점수가 갈리지 않습니다. 비중이 0 인 채널은 부르지도 합치지도 않습니다.
  - 공식 사규 우선(R1): 점수에 곱하는 가중은 없습니다. 점수가 같을 때만 공식 사규(`source_tier = 1`)를 앞에 둡니다. 분수로 견주므로 반올림하지 않습니다.
    - ×1.2 가중은 검색 구현 결과 보고(2026-11-23) 1절의 측정과 제안을 받아들여 제외했습니다.
  - 벤치마크는 가중 없이 일반 검색에서 뺍니다. 사규 빌더와 화면 1 `[외부 사례 포함]` 토글 때만 넣습니다(약속서 회신 §4, `settings.md` §4).
- **모델이 차례를 정하는 자리(05, `ranking`)**: 답변이 마지막으로 합친 후보의 차례를 모델로 다시 세울 수 있습니다. 어느 판을 쓰는지는 회사 설정 `model_ranking` 이고 기본은 없음(규칙)입니다. 지금 제품에 든 모델은 없습니다.
  - 검색 화면은 늘 규칙입니다. 열람 조건은 후보를 찾을 때 이미 걸려 있어, 모델은 볼 수 있는 후보의 차례만 바꿉니다. 근거가 충분한지는 모델이 세운 차례로 판정하므로(위의 몇 개를 봄), 모델을 등록하는 관문이 거절하지 않은 수와 답변의 품질까지 견줍니다.
  - 모델이 없거나, 배운 때의 임베딩 모델 · 찾는 값과 다르거나, 50ms 를 넘기거나, 숫자가 아닌 점수를 내면 그 질문은 규칙으로 답합니다.
  - 모델의 점수가 같을 때도 공식 사규가 앞입니다.
  - 그림자(`shadow`)로 고른 모델은 점수만 내어 답변 기록에 남기고 답에는 쓰지 않습니다. A급 후보가 있으면 돌리지 않습니다.
- **근접성 보정(아직 없음)**: 코드에 단계도 켜는 설정도 없습니다. 아래는 도입할 때의 설계입니다.
  - BM25 는 질의 단어가 본문에서 가까이 붙어 있는지 보지 않습니다. 합친 후보 중 질의 어휘가 맞는 청크에 `ts_rank_cd`(단어가 가까이 모여 있을수록 높음) 점수를 보태 그 빈 곳을 메우려는 단계입니다.
  - 새 후보를 들여오지 않고, 이미 찾은 후보의 순위만 바꿉니다. 후보에 못 들어온 정답은 이 단계로 되살리지 못합니다. 계산은 후보 청크의 `chunk.tsv`(Kiwi tsvector)에만 합니다.
  - Kiwi 토큰은 조사 등을 빼므로, 토큰끼리의 거리는 원문에서의 거리와 다릅니다. 이 단계가 재는 것은 토큰 거리입니다.
  - 도입할 때 회사 설정에 칸을 만듭니다. 보탤 크기 [대기: F13]
  - 초기 구현 뒤 켠 것과 끈 것을 Golden QA(Recall@5·nDCG·MRR)로 비교해, 오르면 남기고 아니면 뺍니다(`architecture_appendix.md` §2 A29).
- **재순위(아직 없음)**: 코드에 인터페이스도 빈 구현도 없습니다. 모델을 정하고 단계를 만들어야 하며, 설정만 켜서는 되지 않습니다. 아래는 도입할 때의 설계입니다.
  - 합친 후보 상위 N 개의 (질의, 청크 본문) 쌍을 재순위 모델에 보내 점수를 받고 다시 정렬합니다.
  - 인터페이스는 모델 클라이언트 하나로 둡니다.

    ```python
    class Reranker(Protocol):
        def score(self, query: str, passages: list[str]) -> list[float]: ...  # passages 순서대로, 0~1
    ```

  - 회사 설정에 켜기와 다시 볼 개수를 만듭니다. 재순위 모델 [미정: 재순위 모델]. 모델은 `model-runtime` 에 함께 올립니다(본문 §6.1). GPU 메모리는 분석 과제 2에서 같이 봅니다.
  - 재순위가 실패할 때의 처리는 장애 계획에서 정합니다(`architecture_appendix.md` §2 A26).
- **개념 일치 가산점(아직 없음)**: 값이 아직 없습니다 [대기: F13]. 값을 받기 전에는 만들지 않습니다.
- 옛 환경 변수 `PROXIMITY_BOOST_ENABLED` · `RERANK_ENABLED` 는 없앴습니다. 남아 있으면 서버와 파이프라인이 시작하지 않습니다. 지우기만 하면 됩니다.

### 4.5 돌려주는 것 (`RetrievalResult`)

| 항목 | 내용 | 쓰는 곳 |
|---|---|---|
| 청크 | `chunk_id`, `section_path`, `content`, 점수(키워드 BM25 점수와 일치 수, 벡터 코사인, 채널마다의 순위, RRF 점수) | 발췌(`search`), 근거·인용·R3 판정(`qa`) |
| 문서 메타 | `doc_id`, `title`, `version_id`, `doc_version`, `doc_type`, `source_tier`, `dept_owner`, `effective_from` | 묶음·시행 예정 배지(`search`), R1·R2·5-08·5-11(`qa`) |
| 맞은 개념 | 질의와 맞은 표준 용어(`canonical_term`)와 개념 ID | 용어 칩·카드(`search`) |
| `status` | `is_fallback`, `reason_codes` | 두 응답에 그대로 |

- 문서 메타는 PG 채우기가 본문과 함께 `document`·`document_version` 에서 읽습니다. 검색 후보 뒤 조회가 `hybrid` 한 번, `graph_hybrid` 두 번 더해집니다(§1.3). 2026-12-09 측정(문항 126개 × 5회, 임베딩 시간 뺌)에서 p50 차이는 1.5ms 안쪽이었습니다.

### 4.6 임베딩 장애

- 임베딩은 필수지만, 임베딩 서버가 실패하거나 시간 예산을 넘기면 키워드 채널만으로 줄입니다(팀 기획의 양방향 대체 동작, 기획 02 §1-2).
- 결과의 `status` 에 `is_fallback=true`, `reason_codes=["EMBEDDING_UNAVAILABLE"]` 을 담습니다. `qa` 의 근거 부족 판정은 이때 IDF 덮음만 봅니다(`qa.md` §2).
- 설정 `VECTOR_CHANNEL_ENABLED`(기본 `true`)를 끄면 같은 방식으로 키워드 채널만 씁니다(경계 계약 3.5, A34).
- **서버가 스스로 닫는 때**(경계 계약 3.1). 설정이 켜져 있어도 키워드로만 찾습니다.
  - 임베딩 모델을 바꾸는 중이거나, 저장된 벡터가 이 서버의 모델의 것이 아닐 때. 시작할 때와 도는 동안(기본 5초마다) 보고, 끝나면 스스로 다시 엽니다. 사람이 설정을 되돌릴 일이 없습니다. 증분 `20261231_01` 이 있는 DB 에서만 봅니다.
  - 시작할 때 임베딩 서버가 약속한 모델과 다른 값을 낼 때. 이때는 고친 뒤 서버를 다시 띄워야 열립니다.
  - 까닭은 운영 로그 `search.vector_closed` 와 시작 때의 로그에 남습니다.
- 위의 어느 경우든 `reason_codes` 는 `EMBEDDING_UNAVAILABLE` 입니다.
- 그 밖의 장애 계획(DB·재순위·채널별 시간 상한 등)은 따로 정합니다.

## 5. 협업 그래프 읽기

- **원천**(경계 계약 4.9): `knowledge_assertion` 명제입니다. 미리 이은 그래프(`documents.ontology_graph_meta`)는 v2.1 에서 없어졌습니다.
  - 파이프라인이 게시 트랜잭션에서 판 머리말의 `step_prev`·`step_next`·`required_form_id` 로 규칙 엣지를 넣습니다(`rag_shared.rule_edges`). 충돌 쌍은 파일이 아니라 관리 화면에서 사람이 등록합니다(`api/conflicts.md`). 쌍 하나는 두 문서에 한 줄씩 두 줄입니다.
  - 사람이 거둔 관계(`revoked`)는 다음 요청부터 읽지 않고, 새 판을 올려도 거둔 채입니다(`api/ontology_relations.md`).
  - 쓰는 관계: `precedes`(앞 문서 → 뒤 문서), `requiresForm`(문서 → 필수 양식), `conflictsWith`(문서 → 상대, `condition_json` 에 `clause_pair` 와, 쌍마다 정했을 때만 `priority`·`priority_doc_id`. 안내하는 글은 저장하지 않고 읽을 때 만듭니다).
  - 같은 표에 있지만 **여기서 읽지 않는 것**: 사규 본문이 가리키는 법령 `references`. 흐름도 · 검색 · 답변에는 쓰지 않고, 원문 화면의 `law_references` 와 바뀐 법을 묻는 할 일이 씁니다(`documents.md` §6, `pipeline.md` §7.1 · §7.2). 그래프 저장소(AGE)에도 넣지 않습니다. 회사가 화면에서 더한 관계 종류도 읽지 않습니다. 그 종류로 관계를 만드는 길이 아직 없습니다([지식 관계](../api/ontology_relations.md) 4절).
- **읽는 방식**(`procedure_graph`, 그래프 채널)
  - 출처 문서가 볼 수 있는 현행 문서이고, 승인·활성(`status = 'approved' AND is_active`)이고, 근거 판이 지금 현행 판인 명제만 읽습니다(04 v2.1 그래프 탐색 예시와 같은 조건). 볼 수 없는 문서나 폐기 문서가 출처인 명제는 따라가지 않습니다.
  - 엔진(`graph.collect_graph_edges`)이 그래프 포트 `GraphStore.step_edges` 에 **한 단계씩** 묻습니다. 물을 때마다 관계 종류 · 방향 · 지금 단계의 문서들을 줍니다. 차례는 씨앗 문서의 충돌, 앞뒤 절차, 절차에 든 문서의 서식입니다. 충돌은 그래프 DB(AGE)를 쓰는 서버에서도 PG 에 묻습니다. 한 단계 조회라 그래프로 얻는 것이 없고, 화면에서 등록한 쌍이 밤을 기다리지 않고 바로 듣게 하려는 것입니다.
  - **못 보는 문서 너머로는 이어 가지 않습니다**. 열람 조건과 현행 조건을 통과한 문서만 다음 단계의 출발점이 됩니다. 그래서 가운데 문서를 볼 수 없으면 그 뒤의 단계는 흐름도에 나오지 않습니다. 오류가 아닙니다.
  - **상한**: 앞뒤 단계 수는 회사 설정 `search_tuning.graph.hops`(기본 5, 1 ~ 5)입니다. 그 밖은 환경 변수로, 정점은 씨앗마다 64개(`GRAPH_MAX_VISITED`), 간선 256개(`GRAPH_MAX_EDGES`), 한 단계 32개(`GRAPH_FRONTIER_LIMIT`), SQL 하나 2초(`GRAPH_TIMEOUT_MS`)입니다. 정점이나 간선의 상한에 닿으면 흐름도가 거기서 잘립니다.
  - 받은 명제는 번호(`assertion_id`)로 PG 원본에서 다시 확인합니다. 출처 문서를 볼 수 없거나 현행이 아닌 명제, 근거 판이 정해져 있으면서 현행과 다른 명제는 버립니다(근거 판이 없는 명제는 통과). 외부 그래프 DB 로 바꿔도 경계 계약 4.9 의 "늘 `document` 와 JOIN 해 다시 겁니다"가 지켜지는 자리입니다(§1.3).
  - 메인기획 정제 스크립트(`build_pgvector_chunks.py` 의 `precompile_ontology_graph_meta`)와 같은 규칙으로 옛 메타 모양을 만듭니다(`graph.build_graph_meta`): `precedes` 를 양방향으로 넓이 우선, 앞뒤 각각 `search_tuning.graph.hops` 단계까지, 이미 본 문서는 다시 가지 않음(순환 안전), 앞 단계 번호는 가장 먼 앞 거리 기준, 흐름 이름은 "제목 연계 절차"(단계가 없으면 빈 글), 단계의 서식은 그 단계 문서의 `requiresForm`. 정제본(2026-11-20) 179건 대조에서 단계 번호·문서·서식·흐름 이름·충돌이 모두 같았습니다.
  - 모양(약속서 회신 §3 ①): `workflow_name`, `prev_steps`·`next_steps`(`step`, `doc_id`, `title`, `dept_code`, `is_active`, 선택 `required_form_id`), `current_step`, `conflicts`(`target_doc_id`, `target_title`, `clause_pair`, `priority_rule`, `priority_doc_id`). 앞서 있던 필드의 이름과 뜻은 바꾸지 않고, `priority_doc_id`(우선하는 문서)만 더했습니다(2026-12-28).
  - 볼 수 없는 단계를 뺀 뒤 단계 번호를 1부터 다시 매깁니다. 빈 번호는 숨은 문서가 있다는 힌트가 되기 때문입니다.
  - 단계도 충돌도 없는 문서는 그래프가 없습니다(`workflow: null`).
  - 가리키는 문서들은 열람 조건(열람 집합·활성 팩·A급)만 걸어 한 번에 조회합니다(`doc_id = ANY(:ids)` 조회 1회). 제목·소관 부서는 이 조회에서 채우고, 현행 여부는 거르는 조건이 아니라 `is_active` 로 채웁니다(아래 폐지 표시).
  - 응답할 때 하는 것
    - 볼 수 없는 문서를 가리키는 항목은 뺍니다(기획 목표 권한 외 노출 0건).
    - 각 항목에 출처 문서 `source_doc_id` 를 더합니다. 답변 근거 문서가 여럿일 때 어느 문서의 충돌인지 알리기 위해서입니다.
    - 충돌 항목은 두 문서의 제목 · 소관 부서 · 등급 · 열람 부서를 든 쌍(`conflict_priority.Pair`)으로 바꿉니다. 아래 판정이 이 값을 씁니다. 볼 수 있는 현행 상대만 남긴 뒤 붙이고, 소관 부서와 열람 부서의 코드는 응답에 내지 않습니다.
  - **충돌의 판정은 한 곳입니다**(`conflict_priority.py`). 답변 · 원문 화면 · 관리 화면이 모두 여기에 묻고, 화면의 카드와 LLM 이 같은 글을 받습니다. 다른 자리에서 소관 부서를 `COMMON` 과 견주지 않습니다(시험이 지킴).
    - `department_rule`: 둘 가운데 어느 쪽이 부서 세칙인지. 한쪽만 소관이 전사 공통이면 다른 쪽, 아니면 한쪽만 부서 한정(B급)일 때 그쪽, 둘 다 아니면 가르지 않습니다. 소관 부서는 관리하는 곳이지 적용되는 곳이 아니라, 전 직원에게 공개된 인사팀 규정과 재무팀 규정은 소관이 달라도 가르지 않습니다.
    - `rule_on`: 어느 쪽을 따르나. 쌍마다 정한 값이 먼저이고, 없으면 회사 설정 `document_conflicts.priority`(기본 부서 세칙 우선, 서비스 기획서 v2.0 65줄)입니다. 두 문서를 함께 볼 수 있는 부서가 없으면 충돌이 아니라 "부서마다 따로 적용"입니다. 차례는 `api/conflicts.md` 1.2 입니다.
    - `guidance` · `card` · `for_llm`: 안내하는 글(회사 설정 `answer_texts.conflict_*`), 화면의 카드, LLM 에 주는 항목.
    - `to_show`: 답변에 어느 쌍의 카드를 낼지(`qa.md` §3 R2).
  - 그 밖에 백엔드가 정한 것
    - 충돌 항목은 상대 문서가 현행일 때만 남기고, 상대 문서 ID 순입니다.
    - 단계의 `required_form_id` 는 서식 문서가 볼 수 있는 현행 문서일 때만 남기고, 아니면 그 키를 뺍니다.
  - 상대 조항 청크는 붙이지 않습니다. `conflicts` 에 청크 위치가 없으므로 화면은 `target_doc_id` 로 원문을 엽니다.
- **쓰는 곳**: 원문 옆 협업 흐름도(`documents.md` §6), 충돌 병기 카드(`qa.md` §3 R2), 그래프 채널(§4.2 5번)
- **폐지 표시**(7-02)
  - 대상 문서가 폐기되면(현행 판 조건 거짓) 그 단계의 `is_active` 가 `false` 가 되고, 화면은 `[개정/폐지됨]` 을 보입니다. 한 번도 게시되지 않은 초안과 반려 문서는 등급과 상관없이 흐름도에서 뺍니다(서비스 기획서 v2.0 42줄).
  - 명제는 출처 문서의 게시·내리기·A급 승격·열람 대상 축소 때 DB 트리거가 끄거나 열람 대상을 맞춥니다(`fn_sync_doc_acl_to_semantics`, 04 v2.1). 사람이 등록한 충돌 쌍은 다릅니다: 문서를 내리기만 하면 끄지 않고(읽을 때 현행만 보므로 카드는 나오지 않음), 한쪽이 A급이 되면 두 줄을 함께 끄며, 등급을 내려도 사람이 확인할 때까지 꺼진 채입니다(증분 `20261231_05`). 읽을 때도 출처·대상 문서의 포인터를 다시 보므로 늦게 반영돼도 폐기 문서로 링크가 열리지 않습니다.

## 6. 데이터

읽기만 합니다. 쓰기는 파이프라인(적재·게시)과 `documents`(상태·포인터)가 합니다.

| 테이블 | 읽는 컬럼 |
|---|---|
| `chunk` | `tsv`(BM25 식 인덱스 `idx_chunk_bm25`), `embedding` `HALFVEC(1024)`(HNSW, A32), `section_path`, `content`. `concept_ids` 는 개념 일치 가산점을 만들 때 읽음 |
| `document` | `current_version_id`, `allowed_depts`(GIN), `security_level`, `is_discoverable`(K3), `knowledge_pack`, `source_tier`, `doc_type`, `dept_owner`, `title` |
| `document_version` | `version_status`, `doc_version`, `effective_from`, `effective_to` |
| `knowledge_assertion` | `relation_type`, `subject_key`, `object_key`, `condition_json`, `source_doc_id`, `evidence_version_id`, `status`, `is_active` |
| `department` | `default_name`(존재 공개 안내의 소관 부서명) |

- 온톨로지 사전(`ontology_concept`)은 DB 에서 직접 읽지 않고 `settings` 가 올린 메모리 사전을 씁니다.
- 임베딩 모델(KURE-v3, A38)·차원·접두어·정규화는 질의와 적재가 같은 것을 씁니다(경계 계약 3절).

## 7. 선정: BM25 확장과 임베딩 모델

둘 다 실측 뒤 정했습니다. BM25 확장은 `pg_textsearch`(A36), 임베딩 모델은 KURE-v3(A38)입니다. 후보와 비교 방법은 `docs/research/` 의 검토 문서 두 개를 우리 구성에 맞춰 옮긴 것입니다(`architecture_appendix.md` A30). 표의 "검토 문서 요약"(버전·라이선스·공개 점수)은 그 문서에 적힌 값입니다. 우리 데이터에서의 품질·지연은 백엔드가 직접 쟀습니다(§7.1·§7.3).

### 7.1 BM25 확장 후보

| 후보 | 검토 문서 요약 | 우리 구성에서 볼 것 |
|---|---|---|
| `pg_textsearch` (**선정**, A36) | BM25 전용 인덱스, 간단한 SQL(`<@>`), Top-K 빠른 탐색. PG 17~18(README 는 17·18·19), PostgreSQL License | PG 메이저를 17 이상으로 고정. `shared_preload_libraries` 설정이 필요해 설치 이미지(인프라)를 바꿈 |
| `pg_fts` (실측 2위) | BM25 + BM25F(필드 가중)·구문·NEAR·접두어·오타 검색. PG 17~19, PostgreSQL License | NEAR 검색이 근접성 보정 자리(§4.4)를 대신할 수 있음. 위치 색인을 켜면 색인이 커짐. 최근 판에서 재색인이 필요했던 이력이 있어 판을 고정 |
| `pg_search`(ParadeDB) | Tantivy 기반 통합 검색. AGPL-3.0, 커뮤니티판은 물리 복제에 제약 | 지금은 단일 서버라 복제 제약은 확장 때 문제. 라이선스 확인 필요 |
| VectorChord-bm25 | 희소 벡터 방식. AGPL-3.0 또는 ELv2. 판에 따라 API 가 다름 | 라이선스 확인 필요 |
| `pg_sift` | BM25 + 컬럼 분석 | 우리 요구보다 범위가 넓음 |

- **우리 쪽 조건**
  - 한국어 형태소는 우리 `tokenize_ko` 가 자르므로, 확장의 한국어 분석기는 고르는 기준이 아닙니다. Kiwi 토큰 글을 식 인덱스(`tsv_to_text(tsv)`)로 색인할 수 있으면 됩니다. 1·2순위는 됨(A33).
  - 1·2순위는 PG 17 이상이 필요합니다. 04 v1.11 이 PG 17 이상으로 바뀌었습니다.
  - pgvector 와 같은 DB 에서 함께 돌아야 하고, 회사가 직접 깐 PostgreSQL 에도 참고 설치본(Docker Compose · Helm)에도 넣을 수 있어야 합니다(확장 설치 방법이 정해진 판으로 공개됨).
  - 설치 서버 1대라 HA·물리 복제·RLS 는 지금 비교 항목에서 뺍니다. 읽기 복제본으로 늘릴 때 다시 봅니다(`architecture.md` §6.2).
- **실측 결과**(2026-11-20, 키워드 채널만, `docs/research/BM25 확장 실측 비교.md`)
  - 품질(이전 정제본 218청크, Golden QA v1 84건, 문서 단위. 최신 데이터 재측정은 §7.3): `pg_textsearch`·`pg_fts` 모두 Recall@5 0.970, MRR@10 0.973. 지금 기준 `ts_rank_cd` 는 0.939·0.889.
  - 지연(43,600청크, p95): 보통 사용자(약 19% 열람) `pg_textsearch` 2.9ms·`pg_fts` 11.4ms·`ts_rank_cd` 140ms. 열람 2% 사용자 7.1ms·52.9ms·9.2ms. 필터 뒤에도 상위 20개를 다 채움.
  - 판은 1.5.1 이상으로 고정하고, 판을 올릴 때 실측을 다시 돌립니다. 메모리 상한(`pg_textsearch.memory_limit`, 기본 2GB)은 설치 설정에 둡니다.

### 7.2 임베딩 모델 후보

| 후보 | 차원 | 검토 문서 요약 | 우리 구성에서 볼 것 |
|---|---|---|---|
| KURE-v3 (**선정**, A38) | 1,024(MRL) | 한국어 검색 공개 점수가 가장 높음(2,048 차원 기준). 약 1.1B, Apache-2.0 | 1,024 차원 실제 품질은 직접 재야 함 |
| EmbeddingGemma 2 | 768 | 가장 가벼움(텍스트 270M). 한국어 검색 공개 점수 없음 | 1,024 차원을 내지 못해 이번 PoC 에서 뺌. 차원을 다시 볼 때만 넣음 |
| BGE-M3 | 1,024 | 다국어 기준선. 약 568M, MIT | Dense 만 씀. 희소 출력은 BM25 와 겹치는 셋째 어휘 채널이 되므로 쓰지 않음 |
| Qwen3-Embedding-4B | 2,560 / 1,024(MRL) | 다국어·장문. 4B | 가중치만 약 8GB 라 GPU 16GB 를 vLLM 과 나눠 쓰기 어려울 수 있음 |

- **우리 쪽 조건**
  - 차원은 1,024 입니다(`HALFVEC(1024)`, A32). `init.sql` v1.11 에 반영됐습니다. 1,024 를 내는 후보는 KURE-v3(MRL)·BGE-M3·Qwen3-4B(MRL)입니다.
  - GPU 16GB 하나를 vLLM(Qwen2.5-7B AWQ)·재순위·OCR·VLM 과 나눠 씁니다(분석 과제 2).
  - 검색 p95 1초 안에 질의 임베딩이 들어갑니다.
  - 근거 부족 판정의 초기 방식(R3 초기안, 코사인 0.45)은 Golden QA v2 근거 없는 질문 25건으로 재 보니 25건 모두 1위 청크와 키워드가 겹쳐 0건이 걸렸습니다. 판정 방식은 IDF 덮음 + 벡터 1위 코사인(0.21)으로 바꿨습니다.
  - 모델이나 판을 바꾸면 청크를 하나도 빠짐없이 다시 임베딩합니다. 그동안 벡터 채널은 닫혀 있습니다(§4.6). `chunk`·`chunk_history`·`law_chunk` 전체를 다시 임베딩합니다. 교체 직전 벡터는 원본과 다른 전용 임시 저장소(`MODEL_SWAP_STORE`)의 `swap-<교체 번호>/` 에 떠 두고, 3일 안에 되돌릴 때는 그 파일로 덮어씁니다. 모델 이름·판은 교체 기록과 설정에만 두고 표에는 두지 않습니다(경계 계약 3.5, A52).

### 7.3 비교 방법 (PoC)

- **평가 집합**: 메인기획 Golden QA. 처음 실측은 v1(`golden_qa_v1.yaml`, 84건), 재측정은 v2(`golden_qa_v2.yaml`, 126건: v1 84건 그대로 + 근거 없는 질문 25건 등 42건 추가)입니다. 정답이 문서 ID(`expected_doc_ids`)라 Recall@5 는 문서 단위로 셉니다. 열람 차단 문항 `GQA-ACL-003` 은 결과에 기밀 문서(`IT-HR-007`)가 0건이면 통과입니다(Golden QA v2, §3).
  - 최신 데이터(793청크, Golden QA v2)로 다시 쟀습니다(`docs/research/최신 데이터 재측정.md`). 정답에 닿는 87문항에서 KURE-v3 벡터만 Recall@5 0.987, `pg_textsearch` MRR@10 0.967(`ts_rank_cd` 0.918)로 선정 결과는 그대로입니다. 9문항은 정답이 `benchmark` 팩으로 옮겨져 일반 검색에서 닿지 않습니다.
  - 조사·복합명사가 많은 한국어 문장
  - 조항 번호(제N조), 서식 코드(`IT-INF-008`), 영문 약어(VPN), 사내 은어(지결), 금액·기한
  - 동의어·표준 용어가 다른 질문
  - 열람 범위별(부서·`ALL_EMP`·`PUBLIC`·승인 전 계정), 이전 버전·시행 예정·비활성 팩
  - 앞뒤 절차 질문(그래프 채널은 따로 잼)
- **합격선**: Recall@5 ≥ 85%, 검색 p95 ≤ 1초, 권한 밖 노출 0건(기획 00). 보조로 Recall@50·nDCG@10·MRR@10, 공용 조건을 건 뒤의 채널별 후보 수를 봅니다.
- **고정할 것**: 청크, Kiwi 판·사용자 사전, 공용 조건, RRF 설정. 근접성 보정과 재순위는 끕니다. 실험 중에 켜면 효과가 섞입니다.
- **순서**
  1. 임베딩 모델: 끝남(A38). 벡터만으로 KURE-v3·BGE-M3 를 1,024 차원으로 먼저 비교합니다. Qwen3-4B(1,024 MRL)는 GPU 에 함께 올라갈 때만 넣습니다. 질의 임베딩 지연과 HNSW 탐색 지연을 나눠 재고, vLLM 과 함께 올렸을 때의 GPU 메모리를 잽니다.
  2. BM25 확장: 끝남. 키워드 채널만으로 기준선(`ts_rank_cd`)·`pg_textsearch`·`pg_fts` 를 비교해 `pg_textsearch` 로 정했습니다(A36).
  3. 키워드 + 벡터 RRF: 같은 비중으로 쟀습니다(재측정 포함). 채널 비중은 검색 구현 전 비교 시험에서 정합니다.
- **실측 결과**(2026-11-20, `docs/research/임베딩 모델 실측 비교.md`)
  - KURE-v3·EmbeddingGemma 2·bge-m3 를 같은 조건으로 쟀습니다(EmbeddingGemma 2 는 768 이지만 참고로 넣음). Qwen3-4B 는 GPU 부담으로 뺐습니다.
  - 벡터만: Recall@5 KURE-v3 0.981 · bge-m3 0.979 · EmbeddingGemma 2 0.958, MRR@10 0.981 · 0.961 · 0.962.
  - 키워드(`pg_textsearch`) + 벡터 RRF: 셋 다 Recall@5 0.981. MRR@10 차이(0.979 · 0.981 · 0.968)는 두 질문에서만 났습니다.
  - 근거 부족 판정: KURE-v3 만 답 있는 질문과 무관한 질문의 1위 코사인이 겹치지 않았습니다(0.22 이상 / 0.135 이하). 다만 직접 만든 무관한 질문 10개 기준이고, Golden QA v2 근거 없는 질문 25건으로는 두 분포가 겹쳤습니다(§7.2, `docs/research/최신 데이터 재측정.md` 4절).
  - 이 Mac 기준 질의 1건 p95 31ms, 적재 후 GPU 메모리 2.7GB. 문서 임베딩은 bge-m3 의 약 1/3 속도입니다.
  - Ollama(GGUF)·vLLM 모두 KURE-v3 를 올리고 기준 벡터와 같은 결과를 냈습니다(코사인 0.9999). 운영 GPU 에서 다시 확인합니다.
- **정하는 사람**: PoC 결과를 보고 백엔드가 정합니다. BM25 확장과 임베딩 모델 모두 정했고, `init.sql` DDL에 반영했습니다.

## 8. 바뀐 곳

- 2026-12-31(v0.12). 시스템 관리자는 기본값에서 전 직원 문서와 자기 부서 B급까지만 봄(다른 부서 B급과 A급은 기본 제외, 회사가 `roles.ADMIN.grade_a` 를 부여할 때만 A급 열람, §2.1). 12-31 사용자(#237 검토 4).
- 2026-12-29(v0.11). 동의어 확장의 기본이 켜짐(§4.1 ~ §4.3).
- 2026-12-28(v0.10). 그래프가 읽지 않는 관계를 적음: 가리키는 법령 `references`, 회사가 더한 관계 종류(§5).
- 2026-12-28(v0.9). 규정 충돌: 충돌 쌍은 화면에서 등록, 판정을 `conflict_priority.py` 한 곳으로 모음, 우선순위는 쌍마다의 값과 회사 설정, 필드 `priority_doc_id`, AGE 를 써도 충돌은 PG 에 물음, 거둔 관계는 새 판에서도 거둔 채(§5).
- 2026-12-28(v0.8). 마지막 코드(`547f03e2`)와 대조해 고침: 존재 공개 안내는 결과 건수와 관계없음(§3), 그래프를 한 단계씩 묻는 포트와 상한 · Apache AGE 어댑터(§1.3 · §5), 게시된 적 없는 문서는 흐름도에서 뺌(§5), 시스템 관리자의 A급 거부도 감사에 남김(§2.3), 개념에도 문서와 같은 보기 조건(§4.2), 동의어 확장의 기본값(§4.2), 서버가 스스로 벡터 채널을 닫는 때(§4.6). 근접성 보정 · 재순위 · 개념 일치 가산점을 "아직 없음"으로 바로잡음(§4.4).

