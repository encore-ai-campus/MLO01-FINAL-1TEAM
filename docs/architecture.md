# 정보지식플랫폼 아키텍처 설계

*사내 그룹웨어·OJT 지식 검색과 근거 기반 답변*

> 설계 · 초안 v0.12 · 2027-01-02 · #RAG #사내망 #Search #QA #RBAC #MCP

회사 안의 사규와 업무 문서를 찾아 주고, 그 문서만을 근거로 답하는 시스템입니다. 이 문서는 전체 모습을 설명합니다. 모듈마다의 자세한 설계는 [`architecture/`](architecture/) 폴더에 있습니다.

**처음 읽는다면** 아래 차례로 10분이면 됩니다.

| 차례 | 절 | 알게 되는 것 |
|---|---|---|
| 1 | §1.1 | 무엇을 하는 시스템인가 |
| 2 | §2.1 | 서버와 앱이 어떻게 나뉘나 |
| 3 | §3 | 검색 · 답변 · 올리기 요청이 지나는 길 |
| 4 | §2.2 | 서버 앱 안의 모듈 |
| 5 | §5 | 무엇을 어디에 저장하고 어느 계정이 쓰나 |
| 6 | §7.1 | 보안 원칙 |
| 7 | §7.3 | 로그와 지표 |
| 8 | §6.1 · §8 | 배포와 시험 |
| 9 | §9 | **아직 없는 것** |

**적용 범위**: 이 문서는 `dev` (`1efc7e0d8`) 기준 코드를 설명합니다. 정해진 시각 작업(`apps/batch_dags/`), 법령 동기화 · 조회, 퇴사자 폐기, 임베딩 모델 교체, Word · 한글 · PDF · 스캔 PDF 올리기, 개인정보 검수, 공유 폴더 저장, 지식 팩, 회사 역할 · 권한 · 정책 설정, 계정 역할 · 이용 종료일, 답변 기록 · 지표, 문서 이력 · 스트리밍(`apps/rag_stream/`), 순위 모델, 할 일 목록, 지난 판 비교, 업무 팩 평가 · 자동 차단, 감사 추이 보고서, 규정 충돌 · 지식 관계, 부서 · 임시 조직 · 사규-법령 연결, 캡처 질문, 서버 상태 확인이 모두 `dev` 에 반영되어 있습니다. 아직 반영되지 않았거나 진행 중인 항목(서비스 API 호출 한도 기본 활성화 PR #262, 사규 빌더 API `apps/rag_api/builder/`)은 §9 에 따로 적습니다.

| 항목 | 내용 |
|---|---|
| 쓰는 곳 | 소규모 사업장 · 스타트업. 회사 안에 설치합니다 |
| 원칙 | 찾기가 먼저 · 찾기에는 생성 LLM 없음 · 볼 수 있는 문서 안에서만 찾음 · 최신 확정본만 근거 |
| 앱 | 화면 앱 `ui`, 서버 앱 `rag_api`, 파이프라인 앱 `rag_pipeline`(접수 API · 워커 · 정해진 시각 작업), 공용 코드 `rag_shared` |
| 기술 | FastAPI · Pydantic · AsyncPG · PostgreSQL 17(pgvector `HALFVEC(1024)` HNSW, Kiwi 형태소 + `pg_textsearch` BM25, 고르면 Apache AGE) · S3 호환 저장소나 공유 폴더 · Airflow · 임베딩 KURE-v3 · LLM 은 SDK 로 직접 호출(프레임워크 없음) · MLflow · RAGAS |
| 설치 | 회사 환경에 맞춥니다. 앱은 파이썬 프로세스이고, 설치 값은 환경 변수, 로그는 표준 출력입니다. Docker 설치본은 참고용입니다 |

---

## 0. 문서 안내

- **문서 구성**

  | 문서 | 내용 |
  |---|---|
  | `architecture.md`(이 문서) | 전체 모습. 자세한 것은 아래 문서로 넘깁니다 |
  | `architecture/<모듈>.md` | 서버 앱의 모듈마다 하나. 폴더 이름과 같습니다(§2.2) |
  | `architecture/pipeline.md` | 파이프라인 앱 전체: 접수 · 처리 · 게시 · 대조 · 데이터 팩 · 법령 · 정해진 시각 작업 |
  | `architecture/policy_config.md` | 회사 설정과 권한 판정의 원칙. 설정의 값은 `api/policy_settings.md` |
  | `boundary_contract.md`(경계 계약) | 두 앱이 같이 지키는 규칙: 표마다 쓰는 쪽 · 계정 권한 · 판 상태 · 해시 · 잠금 |
  | `api.md` · `api/*.md` | API 명세 |
  | `server-boundaries.md` · `cicd/` | 서버 일곱 대와 배포(인프라) |

- **절 번호**: 이 문서의 절은 "§2.2", 다른 문서의 절은 "`auth.md` §2"처럼 적습니다. 옛 판(v0.4)의 절 번호는 §10 표로 찾습니다.
- **표기**
  - **[대기: ID]**: 다른 역할의 회신을 기다립니다. R4-x 는 인프라 요청서의 항목입니다.
  - **[확인 중: 요청서]**: 확인 요청을 보내고 회신을 기다립니다.
  - **[미정: ID]**: 백엔드가 아직 정하지 않았습니다.
  - **[대기: 소관 확인]**: 어느 역할이 정할지 확인 중입니다(부록 §4).
  - **아직 없음**: 설계나 요구사항에는 있지만 코드가 없습니다. §9 에 모았습니다.

---

## 1. 목적과 원칙

### 1.1 목표와 비목표

직원이 하는 일은 셋입니다.

| 하는 일 | 받는 것 | 목표 |
|---|---|---|
| **문서·용어 바로 찾기** | 문서 목록, 조항 발췌, 원문 위치 | 95% 가 1초 안(`p95 ≤ 1초`). 생성 LLM 을 부르지 않음 |
| **AI 답변 받기** | 근거가 붙은 답변. 근거가 없으면 없다고 답함 | `p95 ≤ 5초` |
| **문서 올리기** | 검사 · 개인정보 찾기 · 조각내기 · 임베딩 · 게시까지 자동. 개인정보가 걸리면 사람이 본 뒤에 게시 | 한 건 10 ~ 15초 |

관리자는 검수, 열람 값, 용어 사전, 회사 설정, 감사 조회를 맡습니다. 찾기를 실제로 잰 값은 `research/문서 바로 찾기 응답 시간 실측.md` 에 있습니다.

**이번에 하지 않는 것**

- 전자결재 · 급여 같은 그룹웨어 본체와 그 데이터 연동
- 협조전으로 임시 열람을 여는 것. 협조전 절차와 담당 부서 안내까지만 합니다.
- 밖의 MCP 서버를 우리가 부르는 것(Outbound MCP)
- 처음부터 서비스마다 나눠 운영하는 것
- 문서를 넣는 길에 이벤트 스트림(Kafka)이나 분산 처리(Spark)를 두는 것

### 1.2 설계 원칙

1. **계약이 원본입니다.** 기능마다 입력과 출력(Pydantic)을 하나씩 두고, REST 와 MCP 가 그것을 같이 씁니다. 화면 앱은 REST 만 부릅니다(`adapters.md`).
2. **찾기는 생성 LLM 을 거치지 않습니다.** 코드에서 import 를 막고(정적 시험), 도는 동안에도 호출 수를 셉니다(지표 `rag_search_llm_calls_total`).
3. **볼 수 있는지는 후보를 뽑는 SQL 안에서 판정합니다.** 뽑은 뒤에 거르지 않습니다. 판정은 `rag_shared/policy` 한 곳이고 모든 읽기가 그것을 씁니다(`knowledge_engine.md` §2.2).
4. **근거는 최신 확정본만입니다.** `document.current_version_id` 가 가리키고 종료일이 지나지 않은 판입니다. 시행일이 미래면 배지를 붙여 씁니다(`documents.md` §2, 경계 계약 4.1).
5. **인용은 코드로 검증합니다.** 넘기지 않은 근거를 가리키는 인용은 답변에 남지 않습니다.
6. **한쪽이 멈춰도 답합니다.** 임베딩이 멈추면 키워드로 찾고, LLM 이 멈추면 원문 발췌로 답합니다. 응답의 `status.is_fallback` 으로 알립니다.
7. **규칙은 기획과 회사가 정하고 코드는 그대로 따릅니다.** 근거가 충분한지, 충돌하는지는 코드가 판정하고 LLM 은 문장만 씁니다(`rules.md` · `qa.md` §2).
8. **안쪽 코드는 `AuthContext` 만 봅니다.** 누가 요청했는지는 인증 모듈(보안 담당)이 알려 줍니다(`auth.md`).
9. **두 앱은 같은 함수를 씁니다.** 조각내기 · 해시 · 머리말 · 개인정보 찾기와 가리기 · 현행 판 조건 · 권한 판정은 `rag_shared` 에 있습니다. 두 앱은 서로 import 하지 않습니다(§2.4).
10. **회사마다 다른 값은 DB 설정입니다.** `system_setting` 을 바꾸면 재시작 없이 5초 안에 반영됩니다. 틀린 값은 DB 가 막습니다. A급 보호처럼 꼭 지킬 것만 코드에 고정합니다(`policy_config.md`).

---

## 2. 구성도

### 2.1 서버와 앱

화살표는 "부른다"입니다. 상자의 묶음은 팀 서버 한 대입니다. 회사가 한 서버에 모아도 됩니다.

```mermaid
flowchart LR
    BR["브라우저<br/>직원 · 관리자"]

    subgraph WEB01["WEB01 · 웹 앞단"]
        NGX["Nginx<br/>HTTPS"]
        UI["화면 앱 ui<br/>:8010"]
    end
    subgraph APP01["APP01 · 서버"]
        API["서버 앱 rag_api<br/>검색 · 답변 · 원문 · 관리 · 로그인<br/>:8000"]
    end
    subgraph PIPE01["PIPE01 · 파이프라인 (rag_pipeline)"]
        ING["접수 API<br/>:8021"]
        WRK["문서 처리 워커"]
        JOB["정해진 시각 작업<br/>Airflow 가 부르는 명령"]
    end
    PG[("DB01<br/>PostgreSQL 17")]
    OBJ[("파일 저장소<br/>S3 호환이나 공유 폴더")]
    EMB["임베딩 서버<br/>KURE-v3"]
    LLM["답변 LLM<br/>사내 서버 · 허용한 외부 API"]

    BR --> NGX --> UI
    UI -->|"화면이 쓰는 모든 API"| API
    UI -->|"문서 올리기"| ING
    NGX -->|"검색 · 로그인"| API
    NGX -->|"올리기 · 진행 상태"| ING
    ING -->|"올리는 사람의 로그인 확인"| API
    API -->|"업무 팩이 바뀐 것을 알림"| ING

    API --> PG
    ING --> PG
    WRK --> PG
    JOB --> PG
    ING -->|"원본 저장"| OBJ
    WRK -->|"원본 읽기 · 지난 판 조각 보관"| OBJ
    JOB -->|"감사 보관 · 법령 원본"| OBJ
    API -->|"질문"| EMB
    WRK -->|"문서 조각"| EMB
    API -->|"답변"| LLM
    JOB -->|"용어 후보 뽑기"| LLM
```

- **화면은 따로 뜨는 앱입니다.** `apps/ui` 가 화면을 그리고, 서버 앱과 접수 API 를 HTTP 로만 부릅니다. 이미지도 따로입니다(`infra/web/Dockerfile`). DB 에는 붙지 않습니다.
- **서버 앱이 멈추면 문서 올리기도 멈춥니다.** 접수 API 가 올리는 사람을 서버 앱의 `/api/v1/auth/me` 에 물어보기 때문입니다. 이때 `503` 을 냅니다.
- **접수 API 와 워커는 다른 프로세스입니다.** 워커가 멈추면 올린 문서와 승인한 문서가 기다립니다. 검색과 답변은 이어집니다.
- **서버 앱은 파일 저장소를 읽지 않습니다.** 원문 보기도 PostgreSQL 만 읽습니다.
- **그리지 않은 것**: 모니터링(MON01), AD · DNS(DC01), 방화벽(FW01)은 `server-boundaries.md`, 스트리밍(Debezium → Kafka → Flink)은 §7.3 에 있습니다. MCP 는 서버 앱 안에 있고, 같은 서버에서 온 요청만 받으며, 기본으로는 꺼져 있습니다(`api/mcp.md`).

### 2.2 모듈 표

서버 앱 `rag_api` 안의 모듈입니다. 모듈 하나가 폴더 하나(`apps/rag_api/<모듈>/`)입니다. 화살표는 "부른다"입니다.

```mermaid
flowchart TB
    subgraph ENTRY["입구"]
        AUTHM["인증 모듈<br/>누가 요청했나 (AuthContext)"]
        REST["adapters/rest<br/>REST"]
        MCP["adapters/mcp<br/>MCP 도구 둘"]
    end
    subgraph FEAT["직원이 쓰는 기능"]
        SEARCH["search<br/>문서 · 용어 찾기"]
        QA["qa<br/>AI 답변"]
        LAWS["laws<br/>법령 조회"]
        DOCS["documents<br/>원문 · 검수 · 문서 관리"]
        FB["feedback<br/>신고 · 검수"]
    end
    subgraph ADMIN["회사가 정하는 것"]
        SET["settings<br/>회사 설정 · 업무 팩 · 용어 사전"]
        ACC["accounts<br/>역할 · 이용 종료일"]
        REQ["ontology_requests<br/>용어 변경 요청"]
        KN["knowledge<br/>규정 충돌 · 관계 · 부서"]
    end
    KE["knowledge_engine<br/>볼 수 있는 문서 안에서 찾기"]

    REST --> AUTHM
    MCP --> AUTHM
    REST --> SEARCH & QA & LAWS & DOCS & FB & SET & ACC & REQ & KN
    MCP --> SEARCH & QA
    SEARCH --> KE
    QA --> KE
    LAWS --> KE
    DOCS --> KE
    FB --> KE
    KN --> KE
```

| 모듈 | 하는 일 | 쓰는(바꾸는) 표 | 문서 |
|---|---|---|---|
| `contracts` · `adapters` | 입력과 출력의 모양, REST · MCP. 판정은 하지 않음 | 없음 | [adapters](architecture/adapters.md) |
| `auth` | `AuthContext` 를 받는 접점과 로그인 모듈(세션 · 가입 등록 · 승인). 로그인 모듈은 보안 담당의 것이고 `AUTH_MODE=local` 로 켬. 켜지 않으면 모두 비로그인 | 로그인 세션, `user_account` | [auth](architecture/auth.md) |
| `accounts` | 계정 찾기, 역할 · 이용 종료일 바꾸기, 바로 끄기와 되살리기, 겸직 부서, 다른 부서를 한시로 열기 | `user_account` 의 그 칸들, `user_dept_grant` | [api/accounts](api/accounts.md) |
| `search` | 찾은 조각을 문서로 묶기, 용어 카드, 참고 자료, 이전 자료 검색 | 없음 | [search](architecture/search.md) |
| `qa` | 근거 판정과 선택, LLM, 인용 검증, 이어 묻기, 답변 기록 | `answer_run` · `answer_pending` | [qa](architecture/qa.md) |
| `laws` | 법령과 조문 조회 | 없음 | [api/laws](api/laws.md) |
| `documents` | 원문 · 지난 판 보기, 지난 판 비교, 검수, 내리기, 연장 · 종료, 되돌리기 요청, 열람 값과 소관 부서 | `document` · `document_version` 의 상태 칸, `pipeline_job`(요청만) | [documents](architecture/documents.md) |
| `feedback` | 신고 접수 · 검수 · 처리, Golden QA 내보내기 | `answer_feedback` | [feedback](architecture/feedback.md) |
| `ontology_requests` | 부서 관리자의 용어 변경 요청 | `review_task` | [api/ontology_requests](api/ontology_requests.md) |
| `knowledge` | 규정 충돌 쌍과 후보, 지식 관계 거두기, 관계 종류, 부서와 임시 조직, 부서에 추천한 문서와 바뀐 법의 할 일에 답하기 | `knowledge_assertion` · `ontology_relation_type` · `department` · `review_task`. 추천의 승인은 `documents` 의 함수로 | [api/conflicts](api/conflicts.md) · [api/ontology_relations](api/ontology_relations.md) · [api/departments](api/departments.md) · [api/review_tasks](api/review_tasks.md) |
| `inbox`(파일 하나 `inbox.py`) | 검수 · 분기 점검 · 용어 후보 · 신고 · 규정 충돌 · 부서에 추천한 문서 · 바뀐 법의 할 일을 한 목록으로. 누가 볼 수 있는지는 그 모듈들의 판정을 부름 | 없음(읽기만) | [api/review_tasks](api/review_tasks.md) |
| `settings` | 회사 설정, 업무 팩, 용어 사전 편집과 후보 검수, 사전에 없는 용어, 추천 질문 | `system_setting` · `account_role` · `ontology_concept` · `department`(추천 질문) | [settings](architecture/settings.md) |
| `knowledge_engine` | 열람 조건, 찾기(키워드 · 벡터 · 그래프 · 법령), 순위 합치기, 존재 공개 안내 | 없음(읽기만) | [knowledge_engine](architecture/knowledge_engine.md) |
| `rules` | 질문을 가르는 낱말과 패턴. 기준값과 문구, 회사가 더하는 낱말은 회사 설정 | 없음 | [rules](architecture/rules.md) |
| `audit` | 감사 쓰기와 조회 | `auth_audit_log` | [audit](architecture/audit.md) |
| `shared` | 서버 앱의 환경 변수 설정과 작은 보조 함수 | 없음 | §2.4 |
| `capture` | 화면 캡처에서 글자와 오류 코드 뽑기. 그림은 저장하지 않음. 글자 읽기 서버가 있어야 켜짐(§9) | `shared` | [capture](architecture/capture.md) |
| `builder` | 사규 초안. **아직 없음**(§9) | — | [builder](architecture/builder.md) |

### 2.3 경계 규칙

- 표는 위에 적은 주인 모듈만 바꿉니다. 다른 모듈은 주인의 함수를 부릅니다.
- 문서와 조각을 찾는 SQL 은 `knowledge_engine` 에 있습니다. `search` 와 `qa` 는 `document` 표를 따로 읽지 않습니다.
- 문서나 조각을 읽는 SQL 에는 열람 조건의 자리가 있어야 합니다. 정적 시험이 확인합니다(`tests/security/test_static.py`).
- **생성 LLM 을 부르는 곳은 둘입니다**: 답변(`qa`)과 밤 작업 `llm_candidates`(문서에서 용어 후보를 뽑음). `search` · `knowledge_engine` · `documents` 는 LLM 을 import 할 수 없습니다. 사규 빌더가 생기면 셋이 됩니다.
- 문서와 판을 새로 만드는 것은 파이프라인뿐입니다. **판을 현행으로 올리는 것도 파이프라인이 합니다**(`pipeline.md` §4.10). 서버는 상태 칸을 바꾸거나 작업을 넣습니다.
- 앱 메모리에는 잃어도 되는 것만 둡니다: 회사 설정의 사본, 용어 사전, 검색 통계.

### 2.4 앱과 공용 패키지 (백엔드 결정 2026-11-30)

| 폴더 | 내용 |
|---|---|
| `apps/ui/` | 화면 앱(프론트엔드). 라우트 `main.py`, 서버를 부르는 `api_client.py`, 템플릿, 정적 파일 |
| `apps/rag_api/` | 서버 앱(§2.2) |
| `apps/rag_pipeline/` | 파이프라인 앱: 접수 API, 문서 처리 워커, 데이터 팩 설치, 정해진 시각 작업, 법령 동기화, 퇴사자 폐기, 임베딩 모델 교체, 저장소 옮기기 |
| `apps/rag_shared/` | 두 앱이 같이 쓰는 것: 문서 처리 함수, 권한 판정(`policy/`), 회사 설정의 모양(`policy_settings/`), 감사, 로그, 지표, 임베딩 · LLM 클라이언트, 오류 모양 |
| `apps/batch_dags/` | Airflow 가 읽는 시각 표. 하는 일은 `rag_pipeline` 의 명령 |
| `apps/rag_stream/` | 스트리밍(Debezium → Kafka → Flink). 켠 회사만 |

- `rag_api` → `rag_shared`, `rag_pipeline` → `rag_shared` 만 됩니다. 반대 방향과 두 앱 사이의 import 는 시험이 막습니다(`tests/unit/test_package_boundary.py`).
- 두 앱의 오류 본문은 같은 처리기가 만들어 모양이 같습니다(`api/common.md` 4절).

---

## 3. 흐름도

### 3.1 진입점과 실행 경로

| 항목 | 찾기 | AI 답변 | 원문 보기 | 관리 | 문서 올리기 |
|---|---|---|---|---|---|
| 앱 · 모듈 | `rag_api` · `search` | `rag_api` · `qa` | `rag_api` · `documents` | `rag_api` · `documents` `settings` `accounts` `feedback` | `rag_pipeline` |
| 쓸 수 있는 사람 | 누구나. 비로그인과 승인 전은 공개 문서만 | 승인된 직원 | 누구나. 볼 수 있는 문서만 | 회사 설정이 정함(`auth.md` §5) | 회사 설정이 정함 |
| 생성 LLM | **0번** | 보통 1번, 많으면 3번 | 0번 | 0번 | 0번 |
| 결과 | 문서 목록 · 발췌 · 안내 | 답변 · 인용 · 안내 | 원문 · 판 목록 | 바뀐 결과. 승인 · 되돌리기 · 되살리기는 `202` | `202` 뒤 진행 상태 |
| 한쪽이 멈추면 | 임베딩 → 키워드만 | LLM → 원문 발췌 | 오류 | 오류 | 원본은 남고 진행 상태가 `failed`. 현행은 그대로 |
| 감사 | 없음 | 답변마다 `qa_answer`(회사가 끌 수 있음), 볼 수 없는 문서를 고르면 `acl_denied` | `doc_view`(모든 등급), 막히면 `acl_denied` | 바꾼 일마다 한 줄 | `doc_upload`, 막히면 `acl_denied` |

찾기와 답변은 직원이 화면에서 직접 고릅니다. 질문처럼 생겼다고 답변으로 보내지 않습니다.

### 3.2 검색·AI 답변 요청 흐름

**찾기**(`POST /api/v1/search/documents`)

```mermaid
sequenceDiagram
    autonumber
    actor U as 직원
    participant W as 화면 앱
    participant A as 서버 앱 입구
    participant S as search
    participant K as knowledge_engine
    participant E as 임베딩 서버
    participant D as PostgreSQL

    U->>W: 검색어
    W->>A: 검색 요청 + 로그인 쿠키
    A->>D: 세션과 계정 확인
    A->>A: 입력 확인, 이 요청이 쓸 회사 설정을 고정
    A->>S: 요청 + 볼 수 있는 범위
    S->>K: 찾기 (키워드 + 벡터)
    par 한꺼번에
        K->>E: 질문 임베딩 (0.5초를 넘으면 키워드만)
    and
        K->>D: 볼 수 있는 현행 판 안에서 후보 뽑기
    and
        K->>D: 관련 법령 (따로 찾음)
    end
    K->>D: 후보의 본문 읽기 (열람 조건을 다시 걺)
    K->>K: 순위 합치기, 적어도 0.5초를 채움
    K-->>S: 조각과 문서 정보
    S-->>U: 문서 목록 · 용어 카드 · 안내 (생성 LLM 0번)
```

**AI 답변**(`POST /api/v1/qa/answers`)

```mermaid
sequenceDiagram
    autonumber
    actor U as 직원
    participant A as 서버 앱 입구
    participant Q as qa
    participant K as knowledge_engine
    participant L as 답변 LLM
    participant D as PostgreSQL

    U->>A: 질문 (화면 앱을 거침)
    A->>D: 세션과 계정 확인 (승인된 직원만)
    A->>Q: 질문 + 볼 수 있는 범위
    opt 이어 묻는 질문
        Q->>L: 앞 대화를 넣어 질문 다시 쓰기
    end
    Q->>K: 찾기 (절차를 묻는 질문이면 그래프도)
    K-->>Q: 근거 후보와 관련 법령
    Q->>Q: 근거가 충분한지 판정
    alt 근거가 모자람
        Q->>D: 기록 커밋 (qa_answer · answer_run)
        Q-->>U: 근거가 없다는 안내 (답변 LLM 을 부르지 않음)
    else 근거가 있음
        Q->>D: 이 사람이 근거를 지금도 볼 수 있는지 다시 확인
        Q->>L: 근거와 질문으로 답 만들기
        opt 넘기지 않은 근거를 인용함
            Q->>L: 한 번만 다시 부름
        end
        Q->>Q: 인용 검증, 인용 없는 문장 빼기
        Q->>D: 내보내기 직전에 한 번 더 확인
        Q->>D: 기록 커밋 (qa_answer · answer_run). 못 쓰면 답변 대신 503
        Q-->>U: 답변 · 인용 · 안내
    end
```

- LLM 이 없거나 멈추거나 자리가 없으면 근거의 원문 발췌로 답합니다. 전송 정책이 막았을 때도 같습니다.
- 두 길이 같은 찾기를 씁니다. 그래서 열람 판정, 현행 판 조건, 용어 처리가 같습니다.
- 찾기는 그래프를 쓰지 않습니다. 그래프는 답변에서 절차를 묻는 질문과 규정 충돌 카드에 씁니다.
- 자세한 것: 찾기 `knowledge_engine.md` §4 · `search.md` §1, 답변 `qa.md` §1, 원문 `documents.md` §6.

### 3.3 문서가 바뀌는 흐름

**올리기**(`POST /admin/v1/ingestion/uploads`)

```mermaid
sequenceDiagram
    autonumber
    actor U as 올리는 사람
    participant I as 접수 API
    participant A as 서버 앱
    participant O as 파일 저장소
    participant D as PostgreSQL
    participant R as 문서 처리 워커
    participant E as 임베딩 서버

    U->>I: 파일 (Markdown · Word · 한글 · PDF)
    I->>A: 이 로그인 쿠키가 누구인지
    I->>I: 올릴 수 있는지, 파일과 머리말이 맞는지
    I->>D: 작업 예약
    I->>O: 원본 저장
    I->>D: 접수 기록 + 작업 + 감사 doc_upload (한 트랜잭션)
    I-->>U: 202, 뒤로는 진행 상태 조회나 SSE
    R->>D: 작업 하나 가져오기 (같은 문서는 차례로)
    R->>O: 접수한 원본 읽기
    R->>R: 글로 바꾸기 (스캔한 쪽은 글자 읽기 서버) → 개인정보 찾기 → 조각내기
    R->>E: 조각 임베딩
    R->>D: 문서 · 판 · 조각 · 관계 + 작업 결과 (한 트랜잭션)
    Note over R,D: 개인정보가 걸렸거나 그림에서 읽었거나 회사 규칙이 요구하면 검수 대기로, 아니면 바로 현행으로
```

**그 밖에 문서가 바뀌는 길**

| 일 | 누가 바꾸나 | 언제 보이나 |
|---|---|---|
| 승인 · 되돌리기 · 되살리기 | 서버가 작업을 넣고 `202`. **워커가** 현행으로 올림 | 워커가 처리한 뒤. 워커가 멈춰 있으면 기다림 |
| 반려 · 급히 내리기 · 연장 · 종료 · 열람 값 | 서버가 바로 | 다음 요청부터 |
| 종료일이 지남 | 새벽 작업 `expire_due` | 찾기에서는 종료일 다음 날부터 이미 빠짐 |
| 데이터 팩 설치 | 명령 `python -m rag_pipeline.install_pack`. 작업 큐를 거치지 않음 | 설치가 끝난 만큼 |
| 법령 | 새벽 작업 `law_sync`. 사내 문서와 다른 표 | 시행일부터 |

**워커가 5분마다 보는 것**은 넷입니다: 끝나지 않은 업로드 예약, 내려간 판의 조각, 빠진 보관본, 저장소의 원본. 저장소에서 원본이 지워진 문서는 검색에서 내리고 경보를 냅니다(회사 설정 `original_reconcile`. 한꺼번에 많이 없으면 내리지 않고 알리기만 함). 저장소에 누가 바로 놓은 파일은 접수하지 않고 수만 알립니다([pipeline](architecture/pipeline.md) §5.1).

자세한 것은 [`pipeline.md`](architecture/pipeline.md)(접수 §3, 워커 §4, 대조 §5, 팩 §6, 법령 §7, 정해진 시각 §8)와 `documents.md` §1 에 있습니다.

---

## 4. 역할별 담당 경계

| 경계 | 백엔드 | 다른 역할 |
|---|---|---|
| 정책 · 규칙 | 규칙 구현, 구현할 수 있는지와 속도에 주는 영향 알리기 | 메인기획: 서비스 정책, 답변 규칙, 머리말 규격, 용어 |
| DB | 증분 SQL 을 PR 에 함께 냄(`infra/database/migrations/v2.1/`), 감사 종류를 정하고 알림 | 메인기획(DBA): 기준 스키마와 권한, 서버 DB 에 적용 |
| 인증 | `AuthContext` 로 판정하는 기능, 역할과 이용 종료일 | 보안 담당: 로그인 · 가입 · 승인 · 계정. 인프라: 웹 앞단 |
| 문서 · 파이프라인 | 접수 · 처리 · 게시 · 팩 · 법령 · 정해진 시각 작업의 본체와 시각 표 | 인프라: 실행 환경, Airflow, 저장소, 앞단 경로. 메인기획: 사규 내용과 정제본 |
| 화면 | API 와 화면이 쓸 권한 정보(`/api/v1/ui/context`) | 프론트엔드: `apps/ui` 전체 |
| 로그 · 지표 | 앱이 내는 로그 · 지표 · 이벤트 로그, 스트리밍의 규칙 | 인프라: 모으는 곳(MON01), 알림을 받는 길, 로그 회전 |

---

## 5. 저장소

### 5.1 DB 의 표

기준은 **v2.4**(`init_v2.4.sql`)와 그 뒤의 증분입니다. 증분은 `infra/database/migrations/v2.1/` 에 있습니다(폴더 이름은 옛것이고 기준 판이 아닙니다). 접수 API 와 워커는 v2.4 의 칸과 권한이 없으면 시작하지 않습니다. 서버 앱도 이용 종료일 칸(증분 `20261231_02`)이 없으면 시작하지 않습니다. 저장소의 `db/init.sql` 은 v2.1 이라 그것만 넣은 DB 에서는 앱이 뜨지 않습니다.

칸과 규칙은 경계 계약 1.3 과 각 모듈 문서의 데이터 절에 있습니다.

| 묶음 | 표 | 바꾸는 쪽 |
|---|---|---|
| 문서 | `document` · `document_version` | 파이프라인(만들기 · 현행으로 올리기), 서버(상태 · 열람 값) |
| 조각 | `chunk`(현행 판) · `chunk_history`(지난 판 · 검수 대기) | 파이프라인 |
| 접수 | `document_intake`(접수 기록, 지우지 않음) · `pipeline_job`(할 일) · `pipeline_job_result`(결과, 90일) | 파이프라인. 서버는 되돌리기 작업만 넣음 |
| 용어와 관계 | `ontology_concept` · `knowledge_assertion` · `ontology_relation_type` | 용어: 팩 · 관리 화면. 관계: 파이프라인(문서의 머리말 · 본문의 법령 · 팩에서), 규정 충돌과 거두기는 관리 화면. 관계의 종류: 처음 넣은 여섯과 관리 화면에서 더한 것 |
| 법령 | `law_reference` · `law_chunk` | 법령팩, `law_sync` |
| 할 일 | `review_task` | 워커(검수 대기 · 규정 충돌의 후보), 정해진 시각 작업(분기 점검 · 용어 후보 · 바뀐 법), 서버(용어 변경 요청 · 부서에 추천한 문서, 처리 결과) |
| 회사 설정 | `system_setting` · `account_role` · `department` | 서버(관리 화면) |
| 사람 | `user_account`, 로그인 세션(`upmutok_auth.*`) | 인증 모듈. 역할 · 이용 종료일 · 되살리기는 서버도, 종료일이 지난 계정 끄기는 새벽 작업 |
| 이벤트 로그 | `auth_audit_log`(분기마다 나뉨) | 서버 · 인증 모듈 · 파이프라인. 넣기만 함 |
| 답변 | `answer_run`(계산 기록, 90일) · `answer_pending` · `answer_feedback`(신고) | 서버 |
| 모델 · 평가 | `model_artifact` · `pack_eval_run` | 운영자의 명령 |
| 작업의 자리 | `pipeline_checkpoint` · `data_sync_log` · `offboarding_purge` | 파이프라인, 정해진 시각 작업 |
| 문서 이력 | `doc_lineage_event` · `doc_lineage_index` · `ops_debug_incident` · `cdc_heartbeat` | 앞의 것은 파이프라인, 나머지는 스트리밍 |
| 호출 한도 | `api_rate.policy` · `api_rate.counter` | 두 앱 |

- **지난 판의 조각은 DB 에 남습니다.** 최근 5판이거나 3년 안인 판은 `chunk_history` 에 두고, 그 밖의 판만 파일로 보관한 뒤 지웁니다. 값은 회사 설정 `retention_policy` 입니다.
- 관계의 원본은 `knowledge_assertion` 입니다. `GRAPH_BACKEND=age` 로 켜면 같은 내용을 Apache AGE 에도 비춥니다. 도입은 정해졌고 기본은 PostgreSQL 표입니다.
- 응답의 칸과 DB 칸: `chunk.content` → `snippets[].text`(앞 200자) · `evidence[].text` · `excerpts[].text`, `ontology_concept.description` → `term_cards[].definition`, `law_chunk.content` → `related_laws[].text`.

### 5.2 DB 계정

계정마다 할 수 있는 일을 좁게 나눕니다. 표마다의 권한은 경계 계약 1.6 이 원본입니다. 정해진 계정이 아니면 로그인 모듈과 정해진 시각 작업은 시작하지 않습니다.

| 계정 | 쓰는 곳 | 지울 수 있는 것 |
|---|---|---|
| `rag_app` | 서버 앱 | 없음. 비밀번호 칸은 읽지도 못함 |
| `rag_pipeline` | 접수 API · 워커 · 팩 설치, 문서의 상태를 바꾸는 정해진 시각 작업 | 끝난 작업(`pipeline_job`), 판을 옮길 때의 조각(`chunk` · `chunk_history`) |
| `rag_batch` | 정리 · 보관 · 유지관리 작업, 이용 종료일이 지난 계정 끄기 | DB 함수로만 |
| `rag_auth` | 로그인 · 세션 | 로그인 실패 기록 |
| `rag_account_ops` | 가입 등록과 승인 | — |
| `rag_db_migrator` | 증분 적용(DBA) | — |
| `rag_monitor` | DB 지표(인프라) | — |
| `rag_cdc` · `rag_ops_writer` | 스트리밍을 켠 회사만: 바뀐 줄 읽기, 결과 쓰기 | 없음 |

### 5.3 파일 저장소

공간마다 S3 호환 버킷이나 공유 폴더(NFS · SMB) 가운데 하나를 고릅니다. 자리가 서로 겹치면 시작하지 않습니다. 준비 방법은 `apps/rag_pipeline/storage/README.md` 에 있습니다.

| 공간 | 환경 변수 | 담는 것 |
|---|---|---|
| 원본 | `ORIGINAL_STORE` | 올린 파일 그대로. 지난 판도 남음. 검수에서 반려해도 남음 |
| 지난 판 조각 | `CHUNK_ARCHIVE_STORE` | DB 에서 지울 판의 조각 |
| 법령 원본 | `LAW_RAW_STORE` | 법제처에서 받은 그대로 |
| 장기 감사 | `AUDIT_ARCHIVE_STORE` | 4분기가 지난 감사와 신고. 3년 동안 지울 수 없게 잠금 |
| 문서 이력 | `LINEAGE_LAKE_URL` | 스트리밍이 쌓는 이력. 켠 회사만. 보관 분기가 지난 이력은 여기에 있는 것을 확인한 뒤 DB 에서 뗌 |
| 학습 자료 | `TRAINING_STORE` | 순위 모델의 학습 자료. 켠 회사만 |
| 모델 교체 백업 | `MODEL_SWAP_STORE` | 임베딩 모델을 바꿀 때 떠 둔 벡터. 3일 |

`RAW_BUCKET` 처럼 버킷 이름만 적는 앞 이름도 원본 · 지난 판 조각 · 법령 · 문서 이력에서는 그대로 받습니다.

### 5.4 설정을 두는 곳

| 어디 | 무엇 | 바꾸면 |
|---|---|---|
| DB `system_setting` | 회사마다 다른 값: 역할과 권한, 근거 기준, 검색 비중, 입력 한도, 보관 기간, 문구, 켜진 업무 팩 | 5초 안에 반영 |
| 환경 변수 | 설치 값: 주소, 비밀번호, 풀 크기, 시간 제한 | 다시 시작 |
| `LLM_TRANSFER_POLICY_FILE` | 밖의 LLM 과 임베딩으로 무엇을 보내도 되는지 | 다시 시작 |
| `apps/rag_shared/api_limits.yaml` | 분 · 일마다의 호출 한도 | 파일을 다시 읽음 |

켜진 업무 팩은 DB 의 `active_packs` 만 봅니다. 옛 `ACTIVE_PACKS` 환경 변수는 무시하고, `pack_config.json` 은 없앴습니다.

---

## 6. 배포와 확장 (A6, A11)

### 6.1 실행 단위

따로 띄우는 프로세스는 아래와 같습니다. 무엇으로 띄울지(systemd · 컨테이너 · k8s)는 회사 환경이 정합니다.

| 실행 단위 | 여럿 띄우기 | 저장소에 있는 설치본 |
|---|---|---|
| 웹 앞단(Nginx) | — | 설정 예시 `infra/reverse-proxy/` |
| 화면 앱 `ui`(8010) | 됨 | `infra/web/`(이미지 · Compose) |
| 서버 앱 `rag_api`(8000) | 됨. 상태는 DB 에 있음 | `infra/app/`(이미지 · Compose) |
| 접수 API(8021) | 됨. 같은 문서의 동시 접수는 DB 잠금이 막음 | `infra/pipeline/`(이미지 · Compose) |
| 문서 처리 워커(지표 9108) | 됨. 같은 문서는 차례로(`pipeline.md` §4.8) | 같은 이미지의 다른 명령 |
| 정해진 시각 작업 | 작업마다 하나만 돎(DB 잠금) | 명령은 같은 이미지. 시각 표 `apps/batch_dags/`. **Airflow 설치본은 없음** |
| PostgreSQL 17 | — | `infra/database/`. 확장은 pgvector, `pg_textsearch` 1.5.1 이상(미리 올림), 고르면 AGE |
| 파일 저장소 | — | 없음 |
| 모델 서버(임베딩 · LLM) | 됨 | 없음 |
| 모니터링 | — | `infra/monitoring/`(Prometheus · Grafana · Alertmanager · Blackbox) |
| 스트리밍 | — | `apps/rag_stream/`(Compose). 켠 회사만 |
| MLflow | — | 없음. 평가와 모델을 기록할 때만 씀 |

- **서버 사이에 열 길은 넷입니다**: 화면 앱 → 서버 앱, 화면 앱 → 접수 API, 접수 API → 서버 앱(로그인 확인), 서버 앱 → 접수 API(업무 팩 알림). 로그인 쿠키나 전용 토큰이 오가므로 모두 내부 TLS 를 씁니다.
- **정해진 시각 작업의 계정은 둘입니다.** Airflow 에 `RAG_JOB_RUNNER_PIPELINE`(`rag_pipeline`)과 `RAG_JOB_RUNNER_BATCH`(`rag_batch`)를 모두 채웁니다. 하나만 채우면 매일 00:05 의 문서 종료나 03:00 의 정리가 실패합니다. 작업 목록은 `pipeline.md` §8 입니다.
- **시작하지 않는 때**: 필요한 DB 칸이 없음(§5.1), 토크나이저가 없거나 다름, 모르는 권한 설정이 있음, 옮겨 간 옛 환경 변수가 남아 있음. 워커는 임베딩 모델이 약속과 다르거나 저장소를 못 읽을 때도 시작하지 않습니다.
- 이미지를 만들고 서버가 받아 가는 절차는 `cicd/deployment.md` 와 `infra/*/README.md` 에 있습니다.

### 6.2 확장 경로

| 늘릴 때 | 하는 일 | 지금 된 것 |
|---|---|---|
| 서버 앱 · 접수 API | 여럿 띄움 | 설정 · 한도 · 잠금이 모두 DB 에 있음 |
| 문서 양 | 워커와 임베딩 서버를 늘림 | 적재가 쓸 임베딩 몫에 상한이 있어 검색이 먼저 씀(`pipeline.md` §4.8) |
| 동시에 찾는 사람 | 임베딩 서버를 늘림 | 0.5초를 넘으면 키워드로 찾고 그 수를 셈 |
| DB 읽기 | 읽기 복제본, 연결 풀러 | 없음 |
| 이상한 일을 실시간으로 찾기 | Debezium → Kafka → Flink 를 켬 | 만들어 둠(`apps/rag_stream/`). 문서를 넣는 길과 따로임 |
| 그래프 | `GRAPH_BACKEND=age` | 읽기 · 쓰기 · 유지관리가 있음. 서버에 켜는 것은 DBA · 인프라 확인 뒤 |
| 순위를 모델로 | 관문을 지난 모델을 등록하고 회사 설정 `model_ranking` 으로 고름 | 학습 · 관문 · 그림자 비교가 있음. 고르지 않으면 규칙대로 |
| 재순위 · 근접성 보정 | — | **켜는 자리가 없음**(`knowledge_engine.md` §4.4) |
| 모듈을 서비스로 떼기 | 함수 호출을 HTTP 로 | §2.3 의 경계 |

---

## 7. 위험과 관측

### 7.1 위험과 통제

**보안 원칙 다섯**

1. **요청마다 누구인지 다시 봅니다.** 꺼진 계정과 이용 종료일이 지난 계정은 바로 막힙니다. 확인하지 못하면 열지 않습니다(`503`).
2. **정보가 없으면 덜 보여 줍니다.** 인증이 없으면 비로그인이고 공개 문서만 봅니다.
3. **누가 볼 수 있는지는 네 가지로 정합니다**: 문서의 열람 부서, 보안 등급(A ~ D), 문서 종류, 그 사람의 역할. 규칙은 회사 설정이고 기본값은 아래와 같습니다.
4. **볼 수 없는 문서는 없는 것처럼 답합니다.** 존재 공개를 켠 문서만 담당 부서를 알려 줍니다.
5. **밖으로 보내는 글은 막힌 것이 기본입니다.** 밖의 LLM 이나 임베딩을 쓰려면 회사가 전송 정책에 등급 · 업무 팩 · 쓰임새 · 보낼 항목을 적어야 합니다(`qa.md` §6).

| 역할(기본값) | 볼 수 있는 문서 |
|---|---|
| 전사 관리자(`COMPANY_ADMIN`) | 모두. 회사가 줄일 수 없음 |
| 시스템 관리자(`ADMIN`) | 전 직원 문서와 자기 부서 B · C · D급(**기본값에서 A급은 못 봄**; 필요한 회사는 `roles.ADMIN.grade_a` 에 `["own_dept"]` 를 명시적으로 부여). 다른 부서 문서는 내용을 보지 않고 어떻게 처리되는지만 관리 목록으로 봄 |
| 부서 관리자(`DEPT_MANAGER`) | 전 직원 문서와 자기 부서(겸직 포함). A급도 |
| 사원 · 신입 | 전 직원 문서와 자기 부서. **A급은 자기 부서 것도 못 봄** |
| 비로그인 · 승인 전 | 공개 문서만 |

역할은 한 사람에 하나이고 회사가 더할 수 있습니다. 근거: 서비스 기획서 v2.0 46줄, 사용자 결정 2026-12-27 · 2026-12-31. 자세한 판정은 `knowledge_engine.md` §2, 관리 권한은 `auth.md` §5 에 있습니다.

| 위험 | 통제 |
|---|---|
| 권한 밖 문서가 결과에 섞임 | 후보를 뽑는 SQL 안의 열람 조건, 본문을 읽을 때 다시 확인, 정적 시험 |
| 건수 · 발췌 · 그래프로 문서의 존재가 드러남 | 볼 수 있는 것만 센 뒤 응답, 그래프는 볼 수 없는 문서 너머로 이어 가지 않음 |
| 찾는 시간으로 존재가 드러남 | 적어도 0.5초를 채움(`search_tuning.min_ms`). 넘은 수를 지표로 셈 |
| 답을 만드는 사이 권한이 바뀜 | LLM 에 보내기 직전과 내보내기 직전에 다시 확인하고, 바뀌었으면 그 답을 버림 |
| 로그인 쿠키를 훔치거나 흉내 냄 | 뜻 없는 세션 번호를 `HttpOnly` · `Secure` · `SameSite=Lax` 쿠키로만 줌. 마지막 요청부터 1시간(일반 활동에서 연장, `X-Upmutok-Session: observe` 자동 상태 조회 제외). 헤더의 토큰은 읽지 않음 |
| 다른 화면에서 보낸 위조 요청(CSRF) | 요청이 온 화면(`Origin`)이 다르면 `403 INVALID_ORIGIN`. 화면 앱, 접수 API, 로그인 · 가입 경로가 확인함 |
| 문서 내용이 밖의 LLM 으로 나감 | 전송 정책(기본은 모두 막힘). 답변, 질문 다시 쓰기, 임베딩, 용어 후보, 평가가 모두 거침 |
| 개인정보가 DB 와 검색에 들어감 | 문서의 본문과 머리말에서 일곱 종류를 찾아 하나라도 있으면 사람이 본 뒤에만 게시함. 특정 사람의 급여는 승인 사유가 있어야 하고, 반려하면 저장된 글의 그 자리를 가림. 관리 사유와 업로드 사유의 치명적인 번호는 입구에서 막음(회사 설정 `input_pii_policy`) |
| 퇴사한 사람의 정보가 남음 | 이용 종료일로 막고, 밤 작업이 이메일과 사번을 지움(`pipeline.md` §8) |
| 급히 내린 문서가 근거가 됨 | 모든 읽기가 같은 현행 판 조건을 씀(`rag_shared/current_version.py`) |
| 다른 부서 문서를 덮어씀 | 올리기 권한은 기존 문서의 소관 부서로 봄. 원본은 판마다 남음 |
| 근거 없는 답 · 위조 인용 | 근거 판정과 인용 검증을 코드가 함 |
| 검색이 LLM 을 부름 | import 금지, 호출 수 0 확인 |
| 임베딩이나 LLM 이 멈춤 | 키워드 · 원문 발췌로 대체. 찾는 길이 모두 멈추면 `503` |
| 임베딩 모델이 약속과 다름 | 워커는 시작하지 않고, 서버는 키워드로만 찾음 |
| 감사 기록을 고침 | 앱 계정에 고치기 · 지우기 권한이 없음. 장기 보관은 3년 잠금 |

- **보안 · 인프라에 요청할 것**: 서버 앱은 문서 승인 · 열람 값 · 역할 · 설정 바꾸기에서 `Origin` 을 스스로 확인하지 않습니다. 지금은 화면 앱이 먼저 확인하고, 앞단이 WEB01 에서 온 연결만 받아 막혀 있습니다. 명세는 상태를 바꾸는 모든 요청에서 확인하도록 정했습니다(`api/common.md` 2절).
- **정할 것**: 만료된 세션으로 조회하면 지금은 비로그인으로 낮춥니다. `401` 로 할지 보안 담당과 정합니다.

### 7.2 관측 지표

| 알고 싶은 것 | 보는 곳 |
|---|---|
| 얼마나 빠른가 | 지표: 찾기 · 답변 시간, 단계별 시간, 올린 문서가 보이기까지 |
| LLM 없이 찾는가 | 지표 `rag_search_llm_calls_total` 이 0 |
| 얼마나 대체로 답했나 | 지표 `*_fallback_total`, 운영 로그 `*.fallback` |
| 문서 처리가 밀렸나 | 지표: 기다리는 작업 수, 가장 오래 기다린 시간, 멈춘 작업 |
| 답 하나가 어떻게 나왔나 | `answer_run`: 후보와 고른 근거, 점수, 판정, 걸린 시간, 판. `trace_id` 로 찾음 |
| 찾기 하나가 어떻게 나왔나 | **요청마다의 기록은 아직 없음.** 단계별 시간 지표만 있음 |
| 문서 하나에 무슨 일이 있었나 | 접수 기록 · 작업 결과 · 판 · 이벤트 로그. 스트리밍을 켜면 한 줄로 이어 봄 |
| 품질 | 평가 스크립트(`scripts/eval_*.py`)와 MLflow. 업무 팩마다의 결과는 `scripts/record_pack_eval.py` 가 `pack_eval_run` 에 넣음 |
| 감사와 신고의 추이 | 명령 `audit_report` 가 만드는 달마다의 표. 1년이 넘은 것도(`pipeline.md` §8) |

지표 이름은 `rag_{구성요소}_{측정}_{단위}` 로 짓습니다(용어집 13장).

### 7.3 이벤트 로그 하나 (2026-12-01)

**일어난 일은 한 곳에 한 번 적습니다.** 사람이 사내 정보를 보고 · 올리고 · 바꾼 일은 `auth_audit_log` 한 줄입니다. 감사 화면, 장기 보관, 이상 찾기가 모두 이 줄을 가져갑니다. 같은 일을 운영 로그나 상태 표에 다시 적지 않습니다.

```mermaid
flowchart LR
    API["서버 앱"] -->|"한 번"| LOG
    ING["파이프라인"] -->|"한 번"| LOG
    AUTHM["인증 모듈"] -->|"한 번"| LOG
    LOG[("이벤트 로그<br/>auth_audit_log<br/>넣기만 · 분기마다 나뉨")]
    LOG --> VIEW["감사 조회 화면<br/>조회한 것도 남음"]
    LOG -->|"Airflow"| PARQ[("장기 감사 공간<br/>Parquet · 3년 잠금")]
    LOG -.-> CDC
    ETC[("접수 · 작업 결과 · 판 ·<br/>신고 · 답변 기록 · 문서 이력")] -.->|"켠 회사만"| CDC["Debezium → Kafka → Flink"]
    CDC -.-> LAKE[("문서 이력 공간<br/>doc_lineage_index")]
    CDC -.-> OPS[("찾은 이상<br/>ops_debug_incident")]
```

- **종류는 36가지**입니다(`audit.md` §2). 원문 보기는 모든 등급에서 남깁니다. 답변은 근거로 쓴 문서를 남기고, 회사가 끌 수 있습니다. 찾기는 남기지 않습니다.
- **사람이 비어 있는 줄은 오류가 아닙니다.** 새벽 작업이 끝낸 문서(`doc_expire`), 퇴사자 폐기가 손댄 판(`doc_expire`), 이용 종료일이 지나 꺼진 계정(`deactivate`), 저장소에서 원본이 지워져 내린 문서(`doc_unpublish`)입니다.
- **스트리밍은 만들어 두었고 켜지 않았습니다.** 표 아홉의 정한 칸만 보냅니다. 제목 · 본문 · 질문은 보내지 않습니다(`apps/rag_stream/README.md`).

| 기록 | 무엇 | 이벤트 로그와 겹치나 |
|---|---|---|
| 상태 표(`pipeline_job` · `review_task` · `pipeline_checkpoint` 등) | 지금 어디까지 됐나 | 아니요. 업로드 감사의 `intake_id` 와 `trace_id` 로 이어짐 |
| `answer_run` | 답을 어떻게 만들었나. 사용자와 글은 없음. 기본 90일 | 아니요. `qa_answer` 와 `trace_id` 로 이어짐 |
| `doc_lineage_event` | 다른 표에 없는 일 둘: 조각을 다시 매김, 퇴사자 폐기를 마침 | 아니요 |
| 운영 로그 | 기술 진단(§7.4) | 아니요. `trace_id` 로 가리킴 |
| 지표 | 위의 것을 센 수(§7.5) | 새 기록이 아님 |

- 상태 표의 오류 칸에는 코드만 적습니다. 원문이나 개인정보는 없습니다.
- 끝난 작업은 바로 지우고 결과를 `pipeline_job_result` 에 남깁니다. 기본 90일입니다(`retention_policy.job_result_keep_days`).

### 7.4 운영 로그 — 기술 진단만 (백엔드 결정 2026-12-01: JSON 한 줄)

- **모양**: 표준 출력에 JSON 한 줄. `ts`(한국 시각 `+09:00`), `level`, `app`, `logger`, `msg`, `event`, `trace_id`, 있으면 `code` 등. `trace_id` 는 요청과 작업마다 저절로 붙습니다.
- **웹 서버의 요청 번호**: 앞단이 `X-Request-Id` 를 보내면 그 요청의 로그에 `proxy_request_id` 로 함께 적습니다(로그 설계 v0.4 151줄). 정한 꼴(16진수 32자, 화면 앱이 붙이는 것은 앞에 `web-`)과 꼭 맞는 것 하나일 때만 적고, 아니면 버립니다. `trace_id` 를 대신하지 않고 감사와 응답에는 넣지 않습니다.
  - 요청마다 한 줄을 남기지는 않습니다. 그래서 느렸지만 성공해 운영 로그가 없는 요청은 웹 서버의 번호로 `trace_id` 를 찾을 수 없습니다.
  - 지금 설치본의 nginx 는 이 번호를 만들지 않습니다. 바깥에서 온 값을 버리고 새 번호를 넣는 것은 인프라에 요청할 것입니다.
- **`app` 이름**: 서버 `rag_api`, 접수 API `rag_pipeline`, 워커 `rag_pipeline_worker`, 정해진 시각 작업 `rag_jobs`. 사람이 부르는 명령은 저마다 이름이 있습니다(`rag_embedding_swap` · `rag_pipeline_store_move` 등).
- **자주 보는 `event`**. 나머지는 코드의 `extra={"event": …}` 에서 찾습니다.

  | `event` | 앱 | 언제 |
  |---|---|---|
  | `request.error` | 두 앱 | `5xx`. 예외의 종류와 자리만. DB 가 죽어 입구에서 막은 요청도 한 줄(앱끼리의 상태 확인은 남기지 않음) |
  | `search.fallback` · `qa.fallback` | 서버 | 임베딩이나 LLM 없이 답함(까닭의 코드) |
  | `qa.citation_invalid` | 서버 | 넘기지 않은 근거를 인용해 다시 부름 |
  | `audit.write_failed` | 두 앱 | 이벤트 로그를 못 씀. 앱을 끌 때 잃은 것은 `code: SHUTDOWN` |
  | `feedback.link_failed` | 서버 | 신고가 가리킨 답변을 확인하지 못해 신고를 받지 않음(`503`, 다시 보내면 이어짐) |
  | `ontology.refresh_failed` · `settings.refresh_failed` | 두 앱(앞의 것은 서버만) | 사전이나 설정을 다시 읽지 못함. 다시 읽은 것은 남기지 않음 |
  | `startup.embed_mismatch` · `startup.embed_unchecked` | 서버 · 워커 | 임베딩 모델이 약속과 다름 · 확인하지 못함 |
  | `ingest.rejected` | 접수 API | 파일이 검사에 걸려 받지 않음(코드만) |
  | `startup.dependency` | 두 앱 · 워커 | 켤 때 기대는 서버마다 한 줄. 살아 있는지 |
  | `dependency.down` · `dependency.up` | 두 앱 · 워커 | 서버의 상태가 바뀜. 서버의 이름과 까닭의 코드만 |
  | `auth.unavailable` | 접수 API | 서버 앱에 로그인을 확인하지 못함(코드만) |
  | `text_reading.refused` | 서버 · 워커 | 글자 읽기 서버가 거절함(상태 번호만) |
  | `worker.retry` | 워커 | 잠깐의 오류로 다시 함 |
  | `archive.json_failed` | 워커 | 지난 판 조각을 보관하지 못함 |
  | `metrics.unavailable` | 워커 | 지표의 수를 못 읽거나 포트를 못 엶. 처리는 이어짐 |
  | `archive.lineage_missing` | 정해진 시각 작업 | 문서 이력의 줄이 레이크에 없어 그 분기를 떼지 않음 |
  | `job.failed` · `job.misconfigured` | 정해진 시각 작업 | 실패 · 설정이 틀림. 처리한 수는 명령의 마지막 줄과 Airflow 에 있음 |

- **남기지 않는 것**: 이벤트 로그와 상태 표에 이미 있는 일, 사용자 번호, 질문, 문서 본문, 개인정보, 비밀번호 · 쿠키, DB 오류에 든 값. 누구인지는 `trace_id` 로 감사 화면에서 찾습니다.
- **보관**: 14일 치가 남아야 합니다. **지금 설치본은 그렇지 않습니다.** 서버 앱은 10MB 세 개로 돌려쓰고, 접수 API 와 워커에는 회전 설정이 없습니다. 인프라에 요청할 것입니다.
- **모으기**: 기준은 `Grafana Alloy → Loki` 입니다. **둘 다 아직 설치되지 않았습니다.** 지금은 서버마다 들어가서 봅니다.

### 7.5 지표 — 원천을 센 수치 [제안: 백엔드 이름]

두 앱은 `/metrics`, 워커는 `:9108/metrics` 를 엽니다. 로그인 없이 열리므로 앞단이 밖으로 내보내지 않아야 하고, 워커는 기본으로 자기 서버 안에서만 열립니다. 라벨에는 사용자 · 부서 · 문서 번호와 글을 넣지 않습니다.

**지금 Prometheus 가 받는 우리 이름은 넷뿐입니다**: `http_requests_total` · `http_request_duration_seconds` · `pipeline_documents_total` · `pipeline_last_success_timestamp_seconds`. `rag_` 로 시작하는 것은 버리고, 워커는 수집 대상에 없고, 앞단도 `/metrics` 를 MON01 에 열지 않았습니다. 수집 규칙과 알림 설정은 보안 · 인프라와 협의 중입니다.

| 이름 | 세는 것 |
|---|---|
| `http_requests_total{status}` · `http_request_duration_seconds` | 두 앱의 요청. 앱끼리의 상태 확인은 세지 않음 |
| `rag_dependency_up{dependency}` | 기대는 서버가 살아 있는지(1 · 0). 두 앱과 워커가 저마다 냄 |
| `rag_search_latency_seconds` · `rag_qa_latency_seconds` · `rag_embed_latency_seconds` · `rag_ke_stage_duration_seconds{stage}` | 찾기 · 답변 · 임베딩 · 찾기 단계의 시간 |
| `rag_search_llm_calls_total` | 찾는 도중 LLM 을 부른 수. 늘 0 이어야 함 |
| `rag_search_over_min_total` | 찾기가 채울 시간(`search_tuning.min_ms`)을 넘긴 수 |
| `rag_search_fallback_total{reason}` · `rag_qa_fallback_total{reason}` | 대체로 답한 수. LLM 을 두지 않은 회사의 답변은 세지 않음. LLM 이 실패한 일을 세므로, 답변 기록을 못 써 `503` 이 된 답변도 듦(알림 식의 분자와 분모가 같이 세어 비율은 그대로) |
| `rag_qa_llm_slot_wait_seconds` | 답변이 LLM 자리를 기다린 시간 |
| `rag_capture_total{outcome}` · `rag_text_reading_latency_seconds` | 캡처에서 글자를 읽은 수와 읽지 못한 까닭 · 글자 읽기 서버를 부른 시간(캡처와 스캔한 PDF) |
| `rag_qa_insufficient_total` · `rag_qa_citations_dropped_total` | 근거가 없다고 답한 수 · 인용이 없어 뺀 문장 수 |
| `rag_model_info{slot}` · `rag_model_shadow_total{slot,agree}` · `rag_model_skipped_total{slot,reason}` | 답하는 모델의 판(규칙이면 0) · 그림자 모델이 같게 골랐는지 · 모델을 못 쓴 까닭 |
| `rag_audit_events_total{action}` · `rag_audit_write_failures_total{action}` · `rag_acl_denied_requests_total{reason}` | 이벤트 로그를 쓴 수 · 못 쓴 수 · 막은 수 |
| `rag_feedback_received_total{type}` · `rag_feedback_link_failures_total` | 받은 신고 · 답변과 잇지 못해 받지 않은 신고 |
| `rag_ingest_queue_items{status}` · `rag_ingest_queue_oldest_pending_seconds` · `rag_ingest_processing_stuck_items` · `rag_ingest_duration_seconds` | 기다리는 작업 · 가장 오래 기다린 시간 · 10분 넘게 처리 중인 것 · 올린 뒤 끝날 때까지 |
| `pipeline_documents_total{outcome}` · `pipeline_last_success_timestamp_seconds` | 끝난 작업의 결과 · 마지막 성공(워커가 냄) |
| `rag_ingest_embed_slot_wait_seconds` | 적재가 임베딩 자리를 기다린 시간 |
| `rag_reconcile_diff_total{kind}` · `rag_pipeline_checkpoint_age_seconds{pipeline}` | 5분 대조가 찾은 수 · 작업의 자리가 오래됐는지 |
| `rag_documents_consistency_errors` · `rag_documents_pending_review_items` · `rag_documents_unverified_items` · `rag_review_tasks_pending_items{type}` | 어긋난 문서 · 검수 대기 · 점검 기한이 지난 문서 · 할 일 |
| `rag_embedding_swap_stopped_seconds` | 모델 교체로 적재가 멈춘 지 몇 초인지 |

- 워커는 DB 의 수를 5분마다 읽습니다. 점검 기한이 지난 문서만 한 시간마다 읽습니다.
- 워커가 둘이면 같은 수를 저마다 냅니다. 알림 식은 `sum` 이 아니라 `max` 로 봅니다.

**상태 주소**: 서버 앱의 `GET /health` 와 접수 앱의 `GET /healthz` 는 앱이 떠 있는지와 기대는 서버가 살아 있는지를 함께 봅니다. 부를 때 묻지 않고, 아래의 뒤에서 확인한 결과를 읽어 바로 답합니다.

| 상태 | 답 |
|---|---|
| 살아 있음. DB 의 연결 자리가 다 찬 것도 살아 있는 것으로 봄 | `200 {"status": "ok"}` |
| DB 가 죽음(두 앱) | `503 {"status": "unavailable", "reason": ["db"]}` |
| 원본 저장소가 죽음(접수 앱) | `503 {"status": "unavailable", "reason": ["original_store"]}` |

**서버의 상태 확인**(`rag_shared/server_state.py`): 두 앱과 워커가 기대는 서버에 뒤에서 계속 묻고 결과를 메모리에 둡니다. 질문과 작업은 서버에 묻지 않고 그 결과만 읽습니다.

| 서버 | 묻는 곳 | 간격 | 죽었을 때 |
|---|---|---|---|
| DB | 붙어 있는 연결 하나로 짧은 질의(`database_gate.py`). 연결이 끊기면 간격을 기다리지 않고 바로 물음 | 2초 | 상태 주소 · 지표 말고는 모든 요청이 입구에서 바로 `503 SERVICE_UNAVAILABLE` |
| 임베딩 | 엔진의 상태 주소. `EMBED_HEALTH_URLS`, 비우면 `<EMBED_BASE_URL>/models` | 2초 | 찾기는 벡터 없이, 적재는 기다림([`pipeline.md`](architecture/pipeline.md) §4.6) |
| 답변 LLM | `LLM_HEALTH_URLS`, 비우면 `<LLM_BASE_URL>/models`. 밖의 유료 LLM 에는 묻지 않음 | 2초 | 부르지 않고 바로 발췌로 답함 |
| 글자 읽기 | `TEXT_READING_HEALTH_URLS`, 비우면 `<TEXT_READING_ORIGIN>/health`. 뒤에 모델 서버를 따로 띄우면 그 주소도 함께 | 2초 | 캡처는 바로 `503`, 스캔한 PDF 는 기다림 |
| 원본 저장소 · 보관본 저장소 | 있는지만 묻는 요청. 물을 때마다 저장소의 요청 값이 들어 덜 자주 물음 | 5초 | 업로드는 파일을 받기 전에 `503`, 적재는 기다림 |
| 상대 앱(서버 앱 ↔ 접수 앱) | 로그인 확인과 설정 동기화의 주소 | 2초 | 로그인 확인은 바로 `503` |

- **누가 어디에 묻나**: 서버 앱은 DB · 임베딩 · 답변 LLM · 글자 읽기 · 접수 앱, 접수 앱은 DB · 원본 저장소 · 서버 앱, 워커는 DB · 원본 저장소 · 보관본 저장소 · 임베딩 · 글자 읽기에 묻습니다. 설정하지 않은 서버에는 묻지 않습니다.
- **모델을 돌려 보지 않습니다.** 엔진이 살아 있다고 답하면 살아 있는 것으로 봅니다. 답이 `5xx` 면 죽은 것이고, `4xx` 는 살아 있는 것입니다.
- **두 번 이어서 답이 없어야 죽은 것입니다.** 한 번 묻는 상한은 2초(저장소는 3초)입니다. DB 를 내리면 바로, 답 없이 멈추면 길어도 6초 안에 알고, 살아난 것은 길어도 4초 안에 압니다. 저장소는 죽은 것을 아는 데 길면 11초입니다.
- 서버를 더할 때는 확인할 목록에 한 줄을 더합니다(`rag_api/server_check.py` · `rag_pipeline/server_check.py`).
- 프로세스마다 DB 연결을 하나씩 더 씁니다. 앱끼리의 확인에는 머리 `X-Server-Check` 를 붙이고, 요청 지표에 세지 않습니다.

### 7.6 알림 (백엔드 결정 2026-12-01: 아래 값으로 시작)

**아직 하나도 걸려 있지 않습니다.** 지금 MON01 의 규칙은 서버 · DNS · DB · 자원 · 인증서 알림뿐입니다. 감사 기록이 빠져도 아무에게도 알리지 않습니다. 아래는 걸려고 하는 기준입니다.

| 조건 | 등급 | 받는 쪽 |
|---|---|---|
| 이벤트 로그를 못 쓴 수 > 0, 분기 보관 실패. 앱을 끌 때 잃은 것은 운영 로그로 봄 | 심각 | 운영 담당 |
| 문서와 검색 자료가 어긋난 수 > 0 | 심각 | 운영 담당 · 백엔드 |
| 가장 오래 기다린 작업 > 10분(경고) / 30분(심각), 멈춘 작업 > 15분 | 경고 · 심각 | 운영 담당 |
| 실패로 끝난 작업이 한 시간에 10건 이상 | 경고 | 운영 담당. 건마다는 올린 사람의 진행 상태에 |
| 끝나지 않은 업로드 예약을 대조가 찾음(`kind="reservation"`) | 경고 | 운영 담당 |
| 임베딩 없이 찾은 비율 5분에 5%(경고) / 20%(심각). LLM 없이 답한 비율도 같음(전송 정책이 LLM 을 막은 회사는 끔) | 경고 · 심각 | 운영 담당 |
| 정해진 작업이 주기의 2배 넘게 안 돎, 세 번 잇달아 실패, 지난 판 보관 실패, 법령 동기화 실패 | 경고 | 운영 담당 |
| 신고를 답변과 잇지 못해 받지 않음 | 경고 | 운영 담당 |

- **보내는 길**(메일 · 메신저)은 인프라가 정합니다 [대기: 인프라].
- **이상한 접근 찾기**(한 사람의 대량 열람 등)의 기준은 회사 설정 `anomaly_rules` 이고, 세는 것은 스트리밍을 켠 뒤입니다.
- 알림을 받은 뒤 무엇을 하는지는 장애 계획에서 정합니다(부록 A26).

---

## 8. 테스트와 인수 기준

| 범주 | 확인 | 기준 |
|---|---|---|
| 계약 | 경로 목록 = 명세, 실제 응답 = OpenAPI, MCP 도구와 REST 의 같은 결과. 앞 판과 견줘 깨지는 변경을 찾는 시험은 아직 없음 | CI 필수 |
| 찾기의 LLM 0번 | import 금지, 도는 동안의 호출 수 | 0 |
| 열람 판정 | 부서 · 공개 범위 · 등급 · 문서 종류 · 역할 · 겸직 · 비로그인 · 계정 상태 · 업무 팩의 조합. 문서를 읽는 SQL 에 열람 조건이 있는지 정적 시험 | 권한 밖 노출 0 |
| 패키지 경계 | §2.4 의 방향 | 0 |
| 관리 권한 | 기본값이 `auth.md` §5 와 같은지, 회사가 바꾼 규칙이 그대로 되는지 | 표와 일치 |
| 현행 판 | 폐기 · 급히 내리기 · 검수 대기 · 시행 예정 · 종료일을 섞은 경우 | 불일치 0 |
| 감사 | 일마다 한 줄, 쓰지 못해도 읽기 응답은 그대로, 바꾸는 일은 함께 되돌아감 | 표와 일치 |
| 적재 | 입력 검사 코드, 개인정보가 걸린 문서의 검수(일곱 종류), 반려한 글에 값이 남지 않는지, 파일 변환과 스캔본 읽기, 다시 처리해도 같음, 끊긴 뒤 이어 하기, 서버가 꺼진 동안 잃지 않기 | 오류 0 |
| 근거 판정 | 답이 있는 질문을 막지 않고 없는 질문을 거르는지(Golden QA) | 지금 기준선보다 나빠지지 않음: 지금 자료(조각 37,677개)에서 29건 가운데 22건 거름, 잘못 막음 0(`research/근거 부족 판정 실측.md` 6절) |
| 관계 | 명제로 만든 그래프가 정제본과 같은지, 볼 수 없는 문서 거르기 | 불일치 0 |
| 인용 | 넘기지 않은 근거를 넣었을 때 빠지는지 | 위조 0 |
| 대체 | 임베딩이나 LLM 이 멈추거나 늦을 때 | 양쪽 모두 |
| 검색 토큰 | 적재와 질문의 토큰이 같은지, `tsv` 왕복(`test_tsv_roundtrip`) | 불일치 0 |
| DB 증분 | 빈 DB 와 옛 DB 에 차례로 적용, 권한 | CI 필수 |
| 품질 | Golden QA 의 Recall@5 ≥ 85%, RAGAS Faithfulness ≥ 0.85, `p95` | 목표. **배포를 막는 단계는 아직 없음** |

- 품질을 실제로 막는 곳은 둘입니다: 업무 팩을 바꿀 때의 평가 기준(회사 설정 `pack_gate`. 자동으로 막을지는 `pack_gate_mode` 이고 기본은 사유를 받고 넘김)과, 순위 모델을 등록할 때의 관문(`scripts/model_gate.py`).
- DB 가 필요한 시험은 일회용 PostgreSQL(`RAG_TEST_DATABASE_URL` · `RAG_INIT_SQL`)에서만 돌립니다. 개발 DB 를 쓰지 않습니다. 돌리는 법은 `tests/README.md` 입니다.

---

## 9. 구현 순서와 아직 없는 것

구현 순서와 시점은 WBS(기획 03)를 따릅니다. 이 문서에는 일정을 적지 않습니다. 아래는 설계나 요구사항에 있지만 지금 없는 것입니다.

**기능**

| 없는 것 | 지금은 |
|---|---|
| 사규 빌더의 초안 만들기(`builder`) | 설계서만 있음(백엔드 공용 함수 · 업로드 발행 경로는 `dev` 반영 완료, `apps/rag_api/builder/` API 는 진행 중). 완성한 글을 발행하는 길(수치 확인 · 근거 문서 · 대신할 양식, 감사 `builder_publish`)은 있음 |
| 서비스 API 호출 한도 기본 활성화 | 한도 검사 코드와 DB 정책 표는 `dev` 에 있음. 기본값 `enabled: false` 를 켜는 작업은 별도 PR(#262)로 진행 중 |
| 글자 읽기 서버(캡처 질문과 스캔한 PDF) | 부르는 쪽은 `dev` 에 반영되어 있음. PP-OCRv5 나 PaddleOCR-VL 을 띄운 서버가 생기고 `TEXT_READING_ORIGIN` 을 넣어야 켜짐. 그 전에는 캡처 질문이 꺼져 있고 스캔본은 `DATA:CONVERT_SCANNED` 로 실패함 |
| 개인정보를 문맥으로 찾는 탐지 모델, 개인정보 모니터링 | 글의 모양으로만 찾음. 걸린 문서는 사람이 봄 |
| 쪼개는 숫자를 바꾼 뒤 모든 문서를 다시 쪼개기 | 사내 문서를 넣기 전에만 바꿀 수 있음(`index_profile`) |
| 추천 질문의 답변 캐시 | 답변마다 새로 만듦 |
| 화면에서 업무 팩 바꾸기 | API 는 비밀번호 재인증을 거쳐 바꿈(`dev` #224, 재인증은 본인 확인만 · 권한은 팩 권한 한 곳 #237). 화면은 아직 시스템 관리자만 들임(웹 담당) |
| 업로드 화면으로 올린 문서의 자동 분류 | 사람이 적은 머리말이나 화면에서 고른 값을 씀. 예전 공유 폴더를 한꺼번에 옮길 때만 자동으로 분류함 |
| 관계를 손으로 더하기, LLM 이 뽑은 관계 후보의 승인 | 규정 충돌만 손으로 등록함. 후보 승인은 용어와 규정 충돌만. 관계의 종류는 더할 수 있지만 그 종류로 관계를 만드는 길이 없음 |
| 부서를 만든 뒤에 올라온 문서의 추천 | 목적이나 핵심 용어를 다시 저장할 때 함께 찾음 |
| 재순위 · 근접성 보정 켜기, 찾기 요청마다의 기록 | §6.2 · §7.2 |
| 사내 AD 로그인, 비밀번호 바꾸기(보안 담당) | 자체 계정만. 처음 비밀번호는 무작위이고 등록한 사람에게 한 번 보임 |

**운영**

| 없는 것 | 지금은 |
|---|---|
| 우리 지표 모으기와 알림 | 앱은 내고 있음. 모으는 쪽과 규칙이 없음(§7.5 · §7.6) |
| 로그 모으기(Grafana Alloy → Loki), 로그 14일 | 서버마다의 표준 출력(§7.4) |
| 스트리밍 | 만들어 둠. 켜지 않음 |
| MCP 를 다른 서버에서 부르기 | 같은 서버 안에서만. 운영 이미지에는 경로가 없음 |
| Airflow · 모델 서버 · 파일 저장소 · MLflow 의 설치본, Helm | 회사가 준비 |
| 품질이 모자라면 배포 막기, OpenAPI 를 앞 판과 견주기 | §8 |

---

## 10. 이전 판(v0.4) 절 번호 대응

v0.4 는 이 문서 한 벌에 모든 내용이 있었습니다(2026-11-20 모듈별 문서로 나눔, 부록 A24). 이전에 보낸 문서와 결정 기록의 절 번호는 이 표로 찾습니다.

| v0.4 | 지금 |
|---|---|
| §0 문서 안내, §1 목적과 원칙 | §0, §1 |
| §2.1 논리 구성 | §2 구성도, §3 흐름도, §6.1 배포도 |
| §2.2 진입점과 실행 경로 | §3.1 |
| §2.3 역할별 담당 경계 | §4 |
| §3.1~§3.4 인증 | `auth.md` §1~§4 |
| §4.1 판정 요소, §4.2 공용 조건, §4.4 권한 밖 노출 | `knowledge_engine.md` §2.1, §2.2, §2.3 |
| §4.3 존재 공개 안내 | `knowledge_engine.md` §3 |
| §4.5 관리 권한 | `auth.md` §5 |
| §5.1~§5.4 게시 경로·현행 버전·확인·급히 내리기 | `documents.md` §1~§4 |
| §5.5 정합 확인과 보관 | `documents.md` §5(정합·보관), §6(이전 버전·과거 인용) |
| §6.1·§6.2 검색 | 정규화·확장·전략·채널·합치기는 `knowledge_engine.md` §4, 입력·묶음·용어는 `search.md` §1~§4 |
| §6.3 대체 동작과 성능 | `knowledge_engine.md` §4.2(벡터 검색)·§4.6(임베딩 장애), `search.md` §5 |
| §7.1~§7.5 QA 엔진 | `qa.md` §1~§5 |
| §8.1 추상화와 확장 | `knowledge_engine.md` §1 |
| §8.2 협업 그래프와 용어 | `knowledge_engine.md` §5(협업 그래프), `search.md` §4(용어) |
| §9.1 사규 빌더 | `builder.md` |
| §9.2 캡처 질문 | `capture.md` |
| §9.3 피드백과 검수 | `feedback.md` |
| §9.4 OJT 추천 질문 | `settings.md` §3 |
| §9.5 지식 팩 전환 | `settings.md` §4 |
| §10 저장소 구성 | §5, 각 모듈 문서의 데이터 절 |
| §11 데이터 파이프라인 경계 계약 | 경계 계약(`[W2-R2-01A]`), §2.4·§3.3 |
| §12.1 모듈 | §2.2, §2.3 |
| §12.2 배포 단위, §12.3 확장 경로 | §6.1, §6.2 |
| §13 위험과 관측 | §7 |
| §14 테스트와 인수 기준 | §8 |
| §15 단계별 구축 | §9 |

## 11. 바뀐 곳

### v0.11 → v0.12 (2027-01-02)

- `dev` (`1efc7e0d8`) 기준으로 적용 범위와 §9(아직 없는 것)를 정리했습니다. 병합이 끝난 기능의 사전 병합 표기를 제거하고, 실제 진행 중인 항목(API 호출 한도 기본 활성화 PR #262, 사규 빌더 API)만 남겼습니다.

### v0.10 → v0.11 (2026-12-31)

- 시스템 관리자는 다른 부서의 B급을 보지 않고, 다른 부서 문서는 어떻게 처리되는지만 관리 목록으로 봄(§7.1 역할 표). 기본값에서 A급도 보지 않음(`roles.ADMIN.grade_a` 미지정).

### v0.9 → v0.10 (2026-12-29)

- 개인정보 검수: 문서의 개인정보는 가리지 않고 사람이 본 뒤에 게시(§1.1 · §3 · §7.1). 스캔 PDF: 스캔한 PDF 를 읽음(§3 · §9). 서버 상태 확인: 기대는 서버의 상태를 뒤에서 계속 확인함(§7.5).

### v0.8 → v0.9 (2026-12-28)

- 규정 충돌 · 지식 관계 연결: 모듈 `knowledge`(§2.2), 관계와 할 일을 바꾸는 쪽(§5.1). 바뀐 법령의 알림과 화면에서 부서 더하기를 "아직 없는 것"에서 뺌(§9).

### v0.7 → v0.8 (2026-12-28)

- 캡처 질문: 캡처에서 글자 뽑기(§2.2), 지표 둘(§7.5), 아직 없는 것(§9).
- 할 일 목록 · 지난 판 비교: 할 일 목록과 지난 판 비교(§2.2), 팩 평가를 넣는 명령과 자동 차단(§7.2 · §8), 감사 추이 보고서(§7.2), 웹 서버의 요청 번호 `proxy_request_id`(§7.4), 문서 이력을 떼는 작업(§5.3).

### v0.6 → v0.7 (2026-12-28)

- 코드와 견줘 틀린 곳이 많아 새로 썼습니다. 절 번호는 그대로입니다.
- 바로잡은 것: DB 기준 v2.1 → v2.4, 화면은 따로 뜨는 앱, 열람 판정에 역할이 듦, 승인은 워커가 게시, DB 계정 셋 → 아홉, 켜진 업무 팩은 DB 설정, 로그인은 세션 쿠키, AI 답변의 LLM 호출은 많으면 세 번, 밤 작업도 LLM 을 부름, 지난 판 조각의 보관 범위.
- "아직 없음"으로 바꾼 것(§9): 저장소 전체 대조, 답변 캐시, 재순위 켜기, 지표 수집과 알림, 로그 모으기, 품질 미달 배포 차단, 사규 빌더, 캡처 질문.
- 더한 것: 서버와 앱의 그림(§2.1), 답변 · 올리기의 흐름 그림(§3), 설정을 두는 곳(§5.4), 보안 원칙(§7.1).

### v0.5 → v0.6 (2026-11-30)

- (2026-12-02) 정책 반영: §3.3 흐름도의 적재 표를 3표로, 저장소 표 · DB 계정 · 감사 범위(28종 · `doc_view` 전 등급 · 파이프라인 감사 4종)를 고침. 처리 세부는 `pipeline.md` v0.6.

- (2026-12-01) 파이프라인 모듈 문서 `architecture/pipeline.md` 를 새로 둠(§0 문서 구성). §3.3 의 처리 세부와 `documents.md` §1 의 유입 분기 · 게시를 그리로 옮김. §2.4 · §5 · §6.1 · §6.2 를 그 문서에 이음.

- (2026-12-01 정정) 설치 형식 · §6.1 · 운영 로그 보관에서 Docker 를 배포 전제로 쓴 것을 고침. 실행 방식은 회사 환경대로, Docker Compose · Helm 은 동작 보장용 참고 설치본.

- 기준선에 v2.1 스키마(`init_v2.1.sql`)와 경계 계약 v2.0.1 을 더함.
- 파이프라인을 인프라 몫에서 백엔드 몫으로(§4), 앱을 `rag_api`·`rag_pipeline`·`rag_shared` 로 나눔(§2.4).
- 인증 모듈을 보안 담당 몫으로(§2.1·§4, `auth.md`).
- 문서가 바뀌는 흐름을 적재 큐·워커로(§3.3), Delta Lake·Kafka·Spark 를 문서 적재에서 뺌(§1.1·§5·§6).
- 테이블 단수형·소문자 값, `ontology_graph_meta` → `knowledge_assertion`, `status.degraded` → `status.is_fallback`.
- 보안 정책: 관리자 A급 차단, `doc_view`, B급 개념 비노출(§1.2·§3·§7·§8).
- 적재 계정 `rag_pipeline`, 계보 키, 입구에서 막는 것, `uploaded_by`(§3.3·§5).
- 감사·운영 이벤트(§7.3~§7.6): 이벤트 로그 하나(`auth_audit_log`)에서 감사 화면·보관·지표·나중의 CDC 를 가져가는 구조, 운영 로그는 기술 진단만, 지표 이름, 알림.
- 저장소·배포·확장·위험·지표·시험 표를 위에 맞춤.
