# 사규 빌더 모듈 설계서 — 구조와 API

> v1.9 · 2027-01-02 · 백엔드 작성. 구현하면서 4절의 API 명세는 `docs/api/builder.md` 로 옮긴다(빌더 담당)
>
> **현재 상태 (`dev` `1efc7e0d8` 기준)**
> - 5절의 백엔드 공용 함수 · 설정 · 법령 조회 · PIPE 발행 경로(`builder_upload.py`)는 모두 `dev` 에 병합 완료되었다(2.1).
> - 남은 작업은 빌더 담당의 `apps/rag_api/builder/` · `contracts/builder.py` · `adapters/rest/admin_builder.py` 와, `ports.py` 확정 뒤 백엔드가 연결할 `DocumentSource` · `LawSource` 실제 포트 구현 둘이다(9절).
>
> **관련 문서**: [`api/common.md`](../api/common.md)(공통 응답 · 오류), [`api/ingestion_uploads.md`](../api/ingestion_uploads.md)(업로드 API), [`api/policy_settings.md`](../api/policy_settings.md)(회사 설정), [`api/laws.md`](../api/laws.md)(법령 조회 API).<br>
> 받는 사람: 사규 빌더 모듈을 만드는 팀원<br>
> 이 문서로 정하는 것: 모듈의 자리와 경계, API, 백엔드가 만들어 주는 것, 지켜야 할 규칙, 완료 기준. 프롬프트 문구와 화면 모양은 정하지 않는다

## 1. 무엇을 만드나

사규나 내부 문서를 새로 쓰거나 고칠 때, 표준 양식 · 지금 사규 · 법령을 옆에 두고 초안을 받아 다듬은 뒤 발행하는 기능이다.

**빌더는 하나이고, 쓰는 문서의 종류가 누가 쓸 수 있는지를 정한다.** 회사가 이미 갖고 있는 업로드 정책(`system_setting('upload_review_permissions')`)을 그대로 따른다. 빌더에 권한 목록을 따로 두지 않는다. 따로 두면 "초안은 만들 수 있는데 발행은 거부되는" 문서가 생긴다.

회사가 바꾸지 않았을 때의 값:

| 역할 | 사규 `official_policy` | 내부 문서(업무 가이드 `ojt_guide` · 표준 양식 `standard_template` · 참고 사례 `benchmark_reference`) | 등급 | 소관 부서 |
|---|---|---|---|---|
| 전사 관리자(`COMPANY_ADMIN`) | 발행하면 바로 게시(회사가 검수를 켤 수 있음) | 바로 게시 | A ~ D | 모든 부서 |
| 시스템 관리자 | 발행하면 검수를 기다림 | 검수를 기다림 | A ~ D | 모든 부서 |
| 부서 관리자 | 발행하면 검수를 기다림 | 검수를 기다림 | A ~ D | 자기 부서 |
| 직원 · 신규 입사자 | 쓸 수 없음 | 검수를 기다림 | B · C | 자기 부서 |

이 표는 설명이다. 코드에 옮겨 적지 않고 늘 `evaluate_upload`(4.1)에 묻는다. 회사가 역할을 더 만들 수도 있고, 부서나 사람에게만 열 수도 있다. 전사 관리자는 규칙에 적지 않아도 모두 된다.

예: 인사팀의 부서 관리자가 "연차 휴가 규정"을 만든다. 표준 취업규칙을 양식으로 고르고, 근로기준법 제60조를 대조 법령으로 고른다. 빌더가 조항별 초안과 근거를 만들고 "15일", "80퍼센트" 같은 핵심 수치를 표시한다. 부서 관리자는 수치를 하나씩 확인하고 고친 뒤 발행한다. 기본 설정에서는 검수를 기다린다.

### 흐름

| 단계 | 하는 일 | 누가 답하나 |
|---|---|---|
| ① 시작 | 새로 쓸지 고칠지, 제목 · 문서 종류 · 소관 부서 · 공개 범위 · 시행일 · 요청 사항 입력 | 화면 |
| ② 근거 고르기 | 표준 양식과 기존 사규는 문서 검색으로, 법령은 법령 조회로 찾아 고름 | 있는 검색 API, **법령 API(백엔드)** |
| ③ 목차 | 고른 근거로 조항 목록을 제안하고, 조항마다 볼 근거를 짝지음 | **빌더** |
| ④ 조항별 초안 | 조항 하나씩 본문 · 근거 · 핵심 수치를 만듦 | **빌더** |
| ⑤ 다듬기 | 사람이 고침. 초안은 브라우저에만 임시 저장 | 화면 |
| ⑥ 점검 | 머리말 · 개인정보 · 근거 · 공개 범위 · 핵심 수치를 확인 | **빌더** |
| ⑦ 발행 | 완성본을 문서 올리기 API 로 보냄. 진행 상태 표시 | 있는 업로드 API(발행 표시는 5.2) |

- ③ 과 ④ 를 나누는 이유: 사규 하나를 한 번에 만들면 LLM 시간 제한과 출력 길이를 넘고, 한 조항이 마음에 안 들 때 전부 다시 만들어야 한다.
- 서버는 초안을 저장하지 않는다. 호출마다 필요한 것을 모두 받고 결과를 돌려준다. 그래서 새 표가 필요 없다.

### 이 문서에서 쓰는 말

| 말 | 뜻 |
|---|---|
| 판 | 문서를 고칠 때마다 생기는 한 벌. 지금 쓰는 판이 현행 판이다 |
| 접수 기록 | 업로드 한 번을 적는 DB 줄(`document_intake`) |
| 게시 | 문서가 검색에 나오게 되는 것. 회사 설정에 따라 업로드 뒤 바로 되거나 검수자의 승인을 기다린다 |
| 업무 팩 | 회사가 고른 사규 · 용어 묶음(`knowledge_pack`). 예: `it_service` |
| 등급 | A(극비, 허용 부서만) · B(부서 한정) · C(전 직원) · D(공개) |
| `ctx` | 요청한 사람의 확인된 신분(`AuthContext`): 사용자 · 역할 · 부서 · 업무 팩 |

### 이번 범위가 아닌 것
- 법령이 바뀌면 관련 사규의 담당 부서에 할 일을 여는 것(`law_impact`): 백엔드가 만들었다. 발행한 본문에 법의 이름과 조문이 `「근로기준법」 제61조` 꼴로 남으면 저절로 이어진다. 빌더가 따로 할 일은 없다.
- 초안 스냅샷 백업: 발행한 원본은 업로드 API 가 저장소에 판으로 남긴다. 발행 전 초안은 브라우저에만 둔다.
- 정관도 만들 수 있다. 문서 종류는 `official_policy` 이고 따로 다루지 않는다.

## 2. 누가 무엇을 만드나

| 몫 | 만드는 것 |
|---|---|
| **빌더 담당** | `apps/rag_api/builder/` 전체, `contracts/builder.py`, `adapters/rest/admin_builder.py`, 라우트를 붙이는 `adapters/rest/routes.py` 한 줄, 그 시험 |
| **백엔드** | 5절 전부. 포트의 실제 구현도 백엔드가 만든다 |
| **프론트엔드** | 화면(`apps/ui/`). 들어가는 자리 셋: 지금 "사규 초안 빌더 · 미구현"으로 꺼 둔 버튼 두 곳(`admin_documents.html:20`, `manager.html:20`)과, 전 직원이 쓰는 문서 작성 화면(`compose.html`). 배지 `[AI 생성 초안 — 관리자 검수 필수]`, 7절의 화면 규칙 |

### 2.1 지금 `dev` (`1efc7e0d8`)에 있는 것과 아직 없는 것

백엔드가 준비하는 공용 함수 · 설정 · 법령 조회 · 업로드 발행 경로는 모두 `dev` (`1efc7e0d8`)에 병합되어 있다. `dev` 에서 바로 브랜치를 따서 빌더 모듈을 붙일 수 있다.

| 빌더가 쓰는 것 | 지금 `dev` (`1efc7e0d8`) | 비고 |
|---|---|---|
| 문서 검색, 원문 보기 | 있음 | 바로 사용 |
| `approval_scope_fits`(`rag_shared/policy`), `security_level`(`rag_shared/source_check.py`) | 있음 | 바로 사용 |
| `reason_pii`(`rag_shared/cleanse.py`) | 있음 | `reason_pii(글, policy.block_types, policy.hides)` (`policy` 는 회사 설정 `input_pii_policy`) |
| 개인정보를 찾는 `find_pii`(같은 파일) · `Bars` | 있음 | 4.5 |
| `LLMClient` | 있음 (`rag_shared/llm.py`) | 3.2 · 6.1 |
| 업로드 판정 `evaluate_upload` | 있음 | 4.1 의 모양 |
| 거부 기록 도우미 | 있음 (`rag_api/shared/access_audit.py`, `rag_shared/view_audit.py`) | 5.4 · 6.4 |
| 글 정리 함수 | 있음 (`rag_api/shared/inert.py`) | 5.4 |
| 머리말 변환 `with_header` · `kept_values`, 법령 조회 API(`laws`), 업로드의 발행 표시(`rag_pipeline/builder_upload.py`), 설정 `builder_limits`, 전송 용도 `builder_draft` | 있음 | 5절 |
| `apps/rag_api/builder/` · `contracts/builder.py` · `adapters/rest/admin_builder.py` | **아직 없음(빌더 담당 진행 중)** | 3.1 · 4절 |
| 포트 둘(`DocumentSource` · `LawSource`)의 실제 구현 | **아직 없음(백엔드, `ports.py` 확정 뒤 연결)** | 3.2 |

## 3. 모듈의 자리와 경계

### 3.1 독립 모듈로 둔다
`apps/rag_api/builder/` 를 새 기능 모듈로 둔다. `documents` 모듈 안에 넣지 않는다. 서버의 경계 규칙은 `documents` 가 생성 LLM 을 부르지 못하게 하고 있고(`architecture.md` 2.3), 정적 시험(`tests/security/test_static.py`)이 이를 확인한다. 문서를 관리하는 코드와 글을 만드는 코드를 섞지 않기 위해서다.

```text
apps/rag_api/
├── contracts/builder.py             요청 · 응답 모델
├── adapters/rest/admin_builder.py   라우트 세 개. 권한 확인, 설정 읽기, 호출만
└── builder/
    ├── ports.py      바깥에 묻는 자리 둘과 그 값의 모양(3.2)
    ├── service.py    목차 · 조항 초안의 순서
    ├── prompt.py     프롬프트, LLM 출력 모양, 인용 검증
    ├── figures.py    핵심 수치 뽑기 · 근거와 견주기(순수 함수)
    └── checks.py     발행 전 점검(순수 함수). 점검 항목과 정도는 표 하나로
```

파일은 350줄 안, 함수 매개변수는 5개 안, 중첩은 3단 안으로 나눈다. 순수 함수(`figures.py` · `checks.py`)는 DB 와 LLM 없이 시험할 수 있어야 한다.

### 3.2 바깥에 묻는 자리 (포트)
빌더의 흐름 코드는 DB 와 저장소를 모른다. 아래 둘에만 묻는다. 시험에서는 가짜로 바꿔 끼우고, 실제 구현은 백엔드가 만들어 앱을 시작할 때 넣어 준다.

```python
@dataclass(frozen=True)
class SourceSection:
    path: str       # "제3장 휴가 > 제30조(연차 유급휴가)". 장이 없으면 조항만
    text: str

@dataclass(frozen=True)
class SourceDoc:
    doc_id: str
    version_id: str
    title: str
    doc_type: str
    dept_owner: str
    security_level: str
    allowed_depts: tuple[str, ...]
    knowledge_pack: str
    source_tier: int
    chapter_id: str | None
    chapter_name: str | None
    effective_from: date | None
    effective_to: date | None
    source_org: str | None
    source_url: str | None
    has_pending_review: bool
    sections: tuple[SourceSection, ...]

@dataclass(frozen=True)
class LawArticle:
    article: str    # "제60조"
    heading: str
    text: str

@dataclass(frozen=True)
class LawVersion:
    law_id: str
    title: str
    effective_from: date
    effective_to: date | None
    source_url: str
    articles: tuple[LawArticle, ...]

class DocumentSource(Protocol):
    async def load(self, ctx: AuthContext, doc_ids: Sequence[str]) -> list[SourceDoc]: ...
    async def hidden(self, ctx: AuthContext, doc_ids: Sequence[str]) -> dict[str, str]: ...  # 있지만 볼 수 없는 문서 ID → 등급. 감사에만 씀

class LawSource(Protocol):
    async def load(self, law_id: str, as_of_date: date) -> LawVersion | None: ...
```

- `DocumentSource.load` 는 그 사람이 볼 수 있는 현행 문서만 돌려준다. 못 보는 문서와 없는 문서는 똑같이 빠진다. 원문 보기 API 를 다시 쓰지 않는다. 그 길은 볼 때마다 `doc_view` 를 남기고 등급을 주지 않는다. 외부 참고 사례(`benchmark` 팩)도 고른 것이면 돌려준다.
- `hidden` 은 못 보는 문서와 없는 문서를 가른다. 감사 기록(6.4)에만 쓰고, 그 차이를 응답 · 응답 시간 · 운영 로그에 드러내지 않는다.
- LLM 은 부르는 함수 하나를 인자로 받는다: `ask(messages, schema, grades)` → 답, 또는 실패 코드(`LLM_UNAVAILABLE` 등). 라우트가 `LLMClient.parse` 에 이 요청의 `InputScope`(6.1)를 묶어 만든다. 로컬 · 외부 모델은 `LLMClient` 가 바꿔 끼우므로 포트를 새로 만들지 않는다.
- 회사 설정(한도 · 업로드 정책 · 업로드 형식 · 개인정보 `input_pii_policy`)과 부서 목록은 라우트가 읽어 인자로 넘긴다. 부서는 업로드와 같은 모양(부서 코드 → 활성 여부, **폐지된 부서도 포함**)이다. 활성 부서만 넘기면 허용 부서에 폐지된 부서가 남은 문서를 고칠 때 업로드는 받는데 점검만 막는다. 같은 까닭으로, 고치기의 점검은 `validate_source` 의 `had` 에 **문서의 지금 허용 부서**를 넘긴다. 업로드는 새로 더하는 부서만 켜져 있는지 보기 때문이다. 넘기지 않으면 모두 새로 더하는 것으로 본다.

### 3.3 부르면 안 되는 것
- SQL 을 직접 쓰지 않는다. 문서와 법령은 위 포트로만 읽는다.
- 파이프라인(`rag_pipeline`)을 import 하거나 HTTP 로 부르지 않는다. 발행은 화면이 업로드 API 를 직접 부른다.
- 다른 기능 모듈(`qa` · `search` · `documents`)의 안쪽 함수를 가져다 쓰지 않는다. 공용이 필요하면 백엔드에 말한다.
- 새 외부 라이브러리, LLM 프레임워크를 더하지 않는다.

## 4. 빌더 API (빌더 담당이 만듦)

공통 규칙은 함께 보내는 `api/common.md` 를 따른다: 오류 `{"error": {"code", "message", "trace_id"}}`, 날짜는 한국 시간, `trace_id` 접두사 `adm-`, `status` 는 `{"complete", "is_fallback", "reason_codes"}`.

### 4.1 세 API 가 같이 지키는 것

| 상황 | 응답 |
|---|---|
| 로그인하지 않음 | `401 UNAUTHENTICATED` |
| 그 문서를 발행할 권한이 없음(역할 · 문서 종류 · 소관 부서 · 등급 · 새로 쓰기 또는 고치기) | `403 ROLE_REQUIRED`. 예: 일반 직원이 사규를 고름. 판정은 업로드와 같은 `rag_shared/workflow_policy.py` `evaluate_upload`(아래) |
| 고칠 문서를 볼 수 없거나 없음 | `404 NOT_FOUND`. 업로드와 같음 |
| 고칠 문서에 이미 검수 대기 판이 있어 업로드가 거부될 상황 | `409 CONFLICT`. 위 함수의 `waiting` |
| 고른 근거 가운데 볼 수 없거나 없는 문서가 있음(목차 · 조항) | `404 NOT_FOUND`. 어느 문서인지, 없는지 못 보는지 말하지 않음. 이벤트 로그에 `acl_denied` 한 줄(6.4) |
| 근거를 볼 수 없는 사람에게 공개될 문서를 쓰려 함(6.2, 목차 · 조항) | `422 VALIDATION_FAILED`, `issues` 에 `SCOPE_WIDER_THAN_SOURCE:<문서 ID>`. 다 쓴 뒤가 아니라 목차 단계에서 바로 알린다 |
| 근거가 하나도 없음 | `422`. 근거 없이 지어낸 사규를 만들지 않는다. 고치기에서는 지금 문서가 근거라 다른 근거가 없어도 된다 |
| 요청 사항 · 쓰던 글에 막는 종류의 개인정보가 있음(목차 · 조항) | `400 VALIDATION_FAILED`, `issues` 에 종류. LLM 으로 보내기 전에 있는 함수 `rag_shared/cleanse.py` `reason_pii` 로 본다 |
| 글자 수 · 개수가 회사 한도를 넘음 | `422` |
| 호출 한도 | `429`. 목차와 조항 초안은 AI 답변과 같은 몫(`qa`)에서 센다. 점검은 LLM 을 쓰지 않아 세지 않는다 |

**업로드 판정을 부르는 모양**

```python
from rag_shared.policy.permission import granted
from rag_shared.policy_settings import request_reader
from rag_shared.workflow_policy import evaluate_upload

who = request_reader(request, ctx)  # 이 사람과, 이 사람이 볼 수 있는 범위. 라우트에서 만들어 넘긴다
answer = evaluate_upload(policy, granted(who, policy.rules), new, now)
```

| 넘기는 것 | 무엇 |
|---|---|
| `policy` | 회사 설정 `upload_review_permissions`. 라우트가 읽어 인자로 넘긴다(3.2) |
| `new` | 쓰려는 문서의 `dept_owner` · `doc_type` · `security_level` · `allowed_depts`. 등급을 비웠으면 먼저 정해서 넘긴다: 고치기면 지금 값, 새로 쓰기면 `rag_shared/source_check.py` `security_level` |
| `now` | 고치기면 지금 문서의 같은 네 칸과 `has_pending_review`. 새로 쓰기면 `None` |

| 답 | 할 일 |
|---|---|
| `hidden` 이 참 | `404 NOT_FOUND`. 볼 수 없는 문서다. 없는 문서와 똑같이 답하고 권한이 없다고 말하지 않는다 |
| `refused` 에 값이 있음 | `403 ROLE_REQUIRED`. 글은 `rag_shared.errors.NOT_ALLOWED` |
| `waiting` 이 참 | `409 CONFLICT` |
| `requires_review` 가 참 | 발행하면 검수를 기다린다고 화면에 알린다. 거짓이어도 본문에 주민번호 · 계좌번호 · 휴대전화 같은 번호나 급여로 보이는 금액이 하나라도 있으면 검수를 기다린다(4.5 `PII_FOUND`) |

- **위에서부터 차례로 본다.** 업로드 API 도 이 차례다. `hidden` 이면 `refused` 에도 값이 들어 있는데 그것은 감사에 적을 까닭이라, `403` 을 먼저 내면 그 문서가 있다는 것이 드러난다.
- 볼 수 있는지까지 이 함수가 판정하므로 빌더가 따로 판정하지 않는다. 고칠 문서가 아예 없으면 부르지 않고 같은 `404` 로 답한다.
- 역할 이름으로 스스로 판단하지 않는다. 회사가 부서나 사람에게만 열 수 있다.

- 점검(4.5)은 공개 범위 · 개인정보 · 볼 수 없는 근거를 오류가 아니라 `200` 응답의 `issues` 로 알려 준다.
- **근거는 ID 만 받는다.** 요청에 근거 문서의 본문을 넣지 않는다. 서버가 호출마다 권한을 다시 확인하고 읽는다.
- LLM 이 답하지 못한 이유 코드는 있는 값을 쓴다: `LLM_UNAVAILABLE` · `LLM_TIMEOUT` · `LLM_SATURATED`.

### 4.2 `document`: 쓸 문서의 머리말 값
세 API 가 같은 모양을 받는다. 이름과 허용 값은 업로드 API 의 화면 입력과 같다(함께 보내는 `api/ingestion_uploads.md` 2절).

| 칸 | 허용 값 |
|---|---|
| `knowledge_pack` | `base`(전사 공통) · `it_service` · `ecommerce` · `benchmark`(외부 참고 사례). 보통은 회사가 켠 업무 팩 |
| `source_tier` | `1` 사내 공식 문서(사규 · 업무 가이드), `2` 공공 양식 · 외부 사례 |
| `allowed_depts` | 부서 코드 목록, 또는 혼자만 쓰는 `ALL_EMP`(전 직원) · `PUBLIC`(공개) |
| `chapter_id` · `chapter_name` | 회사 사규의 장. 예: `ch07` · 휴가와 복지 |

| 칸 | 새 문서 `new` | 고치기 `new_version` |
|---|---|---|
| `mode` | ○ | ○ |
| `doc_id` | 적지 않음. 발행할 때 서버가 매김 | ○ 고칠 문서 |
| `base_version_id` | 적지 않음 | 고치기 시작할 때 본 판. 목차 응답이 채워 준다. 점검이 "그 사이 새 판이 나왔는지"를 이 값으로 안다. 업로드에는 보내지 않는다 |
| `title` · `doc_type` · `knowledge_pack` · `source_tier` · `dept_owner` · `allowed_depts` | ○ | ○. `dept_owner` · `allowed_depts` 는 지금 값과 같아야 함(다르면 업로드가 거부. 바꾸려면 관리 화면에서 먼저) |
| `security_level` | 비우면 허용 부서로 정해짐 | 지금 값과 같거나 비움 |
| `effective_from` | 사규 · 업무 가이드는 ○. 법령을 고르는 기준일이기도 하고, 비면 오늘로 본다 | 같음. 지금 판의 값이 채워져 오므로 새 시행일로 바꾼다 |
| `effective_to` · `chapter_id` · `chapter_name` · `source_org` · `source_url` | 선택. 뒤의 둘은 참고한 양식의 출처 | 선택 |

**고치기에서 지금 값은 서버가 알려 준다.** 목차에는 `mode` 와 `doc_id` 만 보내도 되고, 응답의 `document` 에 지금 값이 채워져 온다. 화면은 이것을 받아 다음 요청과 발행에 그대로 쓴다. 일반 직원은 허용 부서를 볼 수 있는 다른 API 가 없다.

### 4.3 목차 제안 `POST /admin/v1/builder/outline`

```json
{
  "document": {"mode": "new", "title": "연차 휴가 규정", "doc_type": "official_policy", "knowledge_pack": "it_service",
               "source_tier": 1, "dept_owner": "HR", "security_level": "C", "allowed_depts": ["ALL_EMP"],
               "effective_from": "2027-02-01", "chapter_id": "ch07", "chapter_name": "휴가와 복지"},
  "instructions": "수습 기간 직원의 휴가 기준을 따로 적어 주세요.",
  "sources": {
    "templates": [{"doc_id": "STD-HR-001", "version_id": "6b0c…"}],
    "documents": [{"doc_id": "IT-HR-006", "version_id": "91ad…"}],
    "laws": [{"law_id": "001872", "articles": ["제60조", "제61조"]}]
  }
}
```

| 입력 | 필수 | 설명 |
|---|---|---|
| `document` | ○ | 4.2 |
| `instructions` | | 사람이 적는 요청 |
| `sources.templates` | | 표준 양식. 목록인 까닭: 긴 양식은 `(1/3)` · `(2/3)` 처럼 나뉘어 저장돼 있다 |
| `sources.documents` | | 참고할 기존 사규와 외부 참고 사례. 고치기라면 고칠 문서는 서버가 알아서 읽으므로 적지 않는다 |
| `sources.laws` | | 대조할 법령. `articles` 를 비우면 그 법령의 조문 제목을 모두 보여 주고 LLM 이 고른다 |
| `version_id` | | 화면이 고를 때 본 판. 점검이 "고른 뒤 바뀌었는지"를 이 값으로 안다 |

```json
{
  "document": {"mode": "new", "title": "연차 휴가 규정", "…": "요청과 같음. 고치기면 지금 값이 채워짐"},
  "sections": [
    {"key": "s1", "chapter": "제1장 총칙", "heading": "제1조(목적)", "summary": "규정의 목적",
     "basis": [{"kind": "document", "doc_id": "STD-HR-001", "path": "제1장 총칙 > 제1조(목적)"}], "current_text": null},
    {"key": "s2", "chapter": "제2장 휴가", "heading": "제2조(연차 유급휴가)", "summary": "1년 근속자의 휴가 일수",
     "basis": [{"kind": "document", "doc_id": "STD-HR-001", "path": "제5장 휴가 > 제30조(연차유급휴가)"},
               {"kind": "law", "law_id": "001872", "article": "제60조"}], "current_text": null}
  ],
  "available_basis": [
    {"kind": "document", "doc_id": "STD-HR-001", "title": "표준 취업규칙", "paths": ["제1장 총칙 > 제1조(목적)", "…"]},
    {"kind": "law", "law_id": "001872", "title": "근로기준법", "articles": ["제60조", "제61조"]}
  ],
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "adm-…"
}
```

- LLM 에는 근거의 **제목과 조항 제목만** 보낸다. 본문은 보내지 않아 근거가 길어도 된다.
- `basis` 는 이 조항을 쓸 때 볼 근거다. 다음 단계가 이 목록만 본다. 서버는 고른 근거에 실제로 있는 조항만 남긴다. 사람이 화면에서 더하거나 뺄 수 있다.
- `available_basis` 는 고른 근거의 조항 목록이다. 사람이 `basis` 를 더할 때 여기서 고른다.
- `chapter` 는 그 조항이 든 장의 제목이다. 장을 나누지 않으면 `null`.
- 조항의 `key` 는 서버가 매긴다. 사람이 화면에서 더한 조항은 화면이 겹치지 않는 값(`u1`, `u2` …)을 매긴다.
- 고치기면 지금 문서의 조항을 순서대로 돌려주고 `current_text` 에 지금 글을 담는다. 끝에 붙은 `근거 법령` 목록은 조항이 아니므로 뺀다(발행할 때 다시 만든다). LLM 은 더할 조항과 근거 짝만 제안한다.
- LLM 이 답하지 못하면 오류로 끝내지 않고 양식(고치기면 지금 문서)의 조항 목록을 그대로 돌려준다(`is_fallback: true`). 양식도 없으면 `503 SERVICE_UNAVAILABLE`.

### 4.4 조항 초안 `POST /admin/v1/builder/sections`

입력은 `document` · `instructions` · `sources` 에 아래를 더한다.

| 입력 | 필수 | 설명 |
|---|---|---|
| `section` | ○ | `{"key", "heading", "summary", "basis"}`. `basis` 는 `sources` 나 고칠 문서 안의 것이어야 한다(아니면 `422`) |
| `outline` | ○ | 전체 조항 제목 목록. 다른 조항과 겹치지 않게 하는 데 쓴다 |
| `current_text` | | 이미 쓴 글이 있으면 그 글을 고친 안을 만든다 |

```json
{
  "key": "s2",
  "markdown": "① 회사는 1년간 80퍼센트 이상 출근한 직원에게 15일의 유급휴가를 준다. [s2-1]",
  "citations": [
    {"mark": "s2-1", "kind": "law", "law_id": "001872", "title": "근로기준법", "article": "제60조", "effective_from": "2027-01-01",
     "text": "사용자는 1년간 80퍼센트 이상 출근한 근로자에게 15일의 유급휴가를 주어야 한다."}
  ],
  "key_figures": [
    {"text": "1년", "kind": "period", "supported": true, "mark": "s2-1"},
    {"text": "80퍼센트", "kind": "ratio", "supported": true, "mark": "s2-1"},
    {"text": "15일", "kind": "period", "supported": true, "mark": "s2-1"}
  ],
  "uncited_sentences": [],
  "omitted_basis": [],
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "adm-…"
}
```

- **LLM 에 보내는 근거는 `basis` 의 조항뿐이다.** 글자 수의 합이 회사 한도(5.3 `evidence_max_chars`)를 넘으면 `basis` 순서대로 넣고, 다 들어가지 않는 조항부터 통째로 빼서 `omitted_basis` 로 알린다. 조항 중간에서 자르지 않는다.
- `citations` 에는 실제로 보낸 근거만 들어간다. LLM 이 없는 표시를 달면 서버가 지우고 그 문장을 `uncited_sentences` 에 넣는다. 사규 근거는 `{"mark": "s2-2", "kind": "document", "doc_id", "title", "path", "text"}` 로 온다.
- `omitted_basis` 의 항목은 `basis` 와 같은 모양이다. 근거에 없는 수치의 `mark` 는 `null`.
- 근거 표시는 `[조항 key-번호]` 다. 조항끼리 겹치지 않아 합친 뒤에도 어느 근거인지 안다. 발행할 때의 처리는 7절.
- 핵심 수치는 LLM 에 묻지 않고 규칙으로 뽑는다(4.6). LLM 에 맡기면 빠뜨릴 수 있다. 여기의 `supported` 는 **이 조항이 인용한 근거** 글에 그 수치가 있는지다.
- 실패하면 `basis` 의 양식 조항(고치기면 `current_text`)을 그대로 돌려준다(`is_fallback: true`). 돌려줄 글이 없으면 `503`.

### 4.5 발행 전 점검 `POST /admin/v1/builder/check`

LLM 을 쓰지 않는다. 사람이 고친 완성본을 보내면 문제와 핵심 수치 목록을 돌려준다. **화면에 미리 알려 주는 것이고 발행을 막는 문은 업로드 API 다**(5.2 · 6.3).

입력: `document` · `sources` · `markdown`(근거 표시가 든 완성본 본문).

**완성본은 이 모양으로 합친다.** 문서 처리가 `##` 를 장, `###` 를 조항으로 읽는다. `#` 로 적으면 제목 글이 버려지고, 표시 없이 이어 붙이면 문서 전체가 한 덩어리가 된다. 문서 제목은 넣지 않는다.
```text
## 제2장 휴가

### 제2조(연차 유급휴가)

① 회사는 1년간 … 준다. [s2-1]
```
장이 없는 조항은 `###` 부터 적는다. 점검은 `###` 를 조항의 경계로 본다.

```json
{
  "issues": [
    {"code": "SCOPE_WIDER_THAN_SOURCE", "severity": "block", "message": "근거 문서 IT-HR-012 를 볼 수 없는 부서에 공개하려 합니다.", "target": "IT-HR-012"},
    {"code": "FIGURE_UNSUPPORTED", "severity": "warn", "message": "\"20일\" 은 고른 근거에 없는 수치입니다.", "target": "제2조(연차 유급휴가)"}
  ],
  "key_figures": [{"text": "20일", "kind": "period", "supported": false, "section": "제2조(연차 유급휴가)"}],
  "can_publish": false,
  "status": {"complete": true, "is_fallback": false, "reason_codes": []},
  "trace_id": "adm-…"
}
```

| `code` | 정도 | 언제 |
|---|---|---|
| `HEADER_INVALID` | block | 머리말 값이 업로드 검사에 걸림. 업로드와 같은 함수(5.4)로 봐서 발행 때 새로 걸리는 일이 없게 한다 |
| `PII_FOUND` | warn | 본문이나 제목 같은 머리말의 글에 주민번호 · 계좌번호 · 휴대전화 같은 번호나 급여로 보이는 금액이 있음. 발행은 되지만 **누가 발행해도 검수를 기다린다.** 보는 법은 표 아래에 있다 |
| `SCOPE_WIDER_THAN_SOURCE` | block | 근거를 볼 수 없는 사람에게 공개하려 함(6.2) |
| `SOURCE_UNAVAILABLE` | block | 고른 근거를 더는 볼 수 없거나 없어짐. 발행에서도 거부된다. 점검에서만 `404` 대신 이 코드를 낸다 |
| `BASE_CHANGED` | warn | 고치는 동안 다른 사람이 그 문서의 새 판을 냈음. 그대로 발행하면 그 내용을 덮는다 |
| `SOURCE_CHANGED` | warn | 고른 뒤 근거의 내용이 바뀜 |
| `LAW_NOT_IN_FORCE` | warn | 시행일에 그 법령 조문이 시행 중이 아님 |
| `FIGURE_UNSUPPORTED` | warn | **고른 근거 전체** 어디에도 없는 핵심 수치 |
| `NO_CITATION` | warn | 근거 표시가 하나도 없는 조항 |

- **`PII_FOUND` 를 보는 법**: 업로드와 같은 함수를 부른다. 업로드는 걸린 글을 가리거나 막지 않고 쓰인 그대로 검수로 보낸다.
  ```python
  from rag_shared.cleanse import Bars, cleanse, find_pii, without_format_characters

  bars = Bars(policy.person_titles, policy.document_score, policy.salary_check_score)  # policy 는 회사 설정 input_pii_policy
  found = find_pii(f"{title}\n\n{without_format_characters(cleanse(markdown))}", bars)
  ```
  - 돌려주는 것은 `Finding(kind, start, end, score)` 의 목록이다. 장 이름과 출처 칸(`chapter_name` · `source_org` · `source_url`)도 하나씩 같은 함수로 본다.
  - `kind` 가 `salary` 이고 점수가 `policy.salary_person_score` 이상이면 특정 사람의 급여다. 승인하는 사람이 사유를 적어야 하므로 화면에 따로 알린다. 직급별 연봉표나 경조금 규정처럼 사람이 없는 글은 걸리지 않는다.
  - **직원 명부와 견주는 것은 업로드만 한다.** 그래서 점검에서 안 걸린 글이 업로드에서 검수로 갈 수 있다.
- 고치기에서 **글이 지금 문서와 같은 조항**은 `FIGURE_UNSUPPORTED` 와 `NO_CITATION` 에서 뺀다. 손대지 않은 조항마다 경고가 뜨면 볼 것을 놓친다. 지금 문서도 근거로 센다.

- `can_publish` 는 `block` 이 하나도 없을 때 `true`.
- 항목과 정도는 `checks.py` 의 표 하나에 모은다. 회사마다 정도를 바꾸는 것은 회사별 규칙 조립 작업에서 이 표를 설정으로 옮기면 된다. 흐름 코드에 흩어 적지 않는다.

### 4.6 핵심 수치의 규칙
뽑는 종류: 금액 `amount` · 기간 `period` · 비율 `ratio` · 횟수 `count`.

| 규칙 | 예 |
|---|---|
| 숫자의 앞뒤에 다른 숫자가 붙어 있으면 같은 수치로 보지 않는다 | 초안 "5일"은 근거 "15일"에 있는 것이 아니다 |
| 쉼표를 지우고 만 · 억을 풀어 원으로 견준다 | "100만 원" = "1,000,000원" |
| 비율의 표기를 하나로 본다 | "80%" = "80퍼센트" |
| 단위가 다르면 다른 수치다 | "12개월"과 "1년"은 맞지 않음으로 두고 사람이 본다 |
| 한글로 적은 수는 뽑지 못한다 | "열다섯 날". 화면 안내에 적는다 |

이 표의 예를 그대로 단위 시험으로 둔다.

### 4.7 따로 만들지 않는 것
- **기존 사규 찾기**: 있는 `POST /api/v1/search/documents` 에 `doc_types: ["official_policy"]`. 결과는 `documents` 칸.
- **표준 양식 찾기**: 같은 API 에 `doc_types: ["standard_template"]`. 결과가 `documents` 가 아니라 **`reference_templates` 칸**으로 오고, 가장 가까운 몇 건뿐이며(기본 5건, 회사 설정) 다음 쪽이 없다. 찾는 양식이 안 보이면 검색어를 더 자세히 넣게 안내한다. 외부 참고 사례는 `include_benchmark: true` 를 주면 `reference_cases` 칸으로 온다.
- **문서 전문 보기**: 있는 `GET /api/v1/documents/{doc_id}`.
- **발행과 진행 상태**: 있는 업로드 API(5.2).
- **초안 저장 · 불러오기**: 만들지 않는다. 브라우저 임시 저장만 쓴다.

## 5. 백엔드가 만드는 것

**5.1 ~ 5.4 는 만들었다.** `dev` 에 들어갔는지는 2.1 을 본다. 아직 만들지 않은 것은 포트 둘의 실제 구현이다. 빌더 담당은 기다리지 않고 3.2 의 모양으로 가짜를 만들어 시작한다.

### 5.1 법령 조회 API
승인된 임직원이면 누구나 쓴다(공개 자료). 명세는 `api/laws.md`. 서버 안에서는 `rag_api.laws.service.load(pool, law_id, 날짜) -> LawVersion | None` 을 부르면 되고, 3.2 의 포트 `LawSource` 를 여기에 잇는다.

**찾기** `GET /api/v1/laws?q=연차 유급휴가&as_of_date=2027-02-01&limit=10`
```json
{"laws": [{"law_id": "001872", "title": "근로기준법", "article": "제60조", "heading": "연차 유급휴가",
           "text": "사용자는 …", "effective_from": "2026-10-08", "effective_to": null,
           "source_url": "https://www.law.go.kr/…"}],
 "as_of_date": "2027-02-01", "future_known": true, "source": "법제처 국가법령정보센터",
 "status": {"complete": true, "is_fallback": false, "reason_codes": []}, "trace_id": "…"}
```

**조문 보기** `GET /api/v1/laws/{law_id}?as_of_date=2027-02-01`
```json
{"law_id": "001872", "title": "근로기준법", "effective_from": "2026-10-08", "effective_to": null,
 "articles": [{"article": "제60조", "heading": "연차 유급휴가", "text": "…"}],
 "versions": [{"effective_from": "2026-10-08", "effective_to": null, "state": "in_force"}], "future_known": true,
 "source": "법제처 국가법령정보센터", "source_url": "https://www.law.go.kr/…", "trace_id": "…"}
```

- `law_id` 는 개정돼도 바뀌지 않는 번호다. 법령은 `001872`, 고시 · 예규 같은 행정규칙은 `ADM-…` 꼴이다. 새 법령팩에 들어 있다. 위 예시의 날짜는 모양을 보이려는 것이다.
- `future_known` 이 `false` 면 앞으로 바뀔 판을 알 수 없는 법령이다(행정규칙은 법제처가 시행 예정 판을 주지 않는다). 앞날 기준일에 이 값이 `false` 면 화면이 "시행 전에 바뀌었는지 다시 확인하세요"를 보여 준다.
- 찾기의 `future_known` 은 결과 가운데 하나라도 앞날을 알 수 없으면 `false` 다.
- 조문이 없는 행정규칙은 `article` 에 `Ⅱ`, `heading` 에 `정의` 가 온다. 나눌 수 없으면 `article` 이 `본문` 하나다. `sources.laws.articles` 에는 이 `article` 값을 그대로 보낸다. 이런 장 하나는 2만 5천 자까지 있어 근거 한도(5.3)를 넘으면 `omitted_basis` 로 온다.
- **`as_of_date` 가 앞날이면 그날까지 시행될 개정판도 본다.** 예: 2027-02-01 시행할 규정을 12월에 쓰면, 2027-01-01 에 시행될 개정 법령이 근거가 된다. 지금 시행 중인 판만 보면 곧 바뀔 조문으로 규정을 쓰게 된다.
- `as_of_date` 를 비우면 오늘. 그날 시행 중인 판이 없으면 `404`. 없는 번호 · 아직 시행 전 · 폐지를 가르지 않는다.
- **첫 판보다 앞 날짜로 묻지 않는다.** 근로기준법은 2026-12-10 판부터 있어 그보다 앞이면 보기는 `404`, 찾기는 그 법만 빠지고 **아무 표시가 없다.** 기준일이 오늘보다 앞이면 오늘로 묻는다.
- `text` 는 `제60조(연차 유급휴가)` 로 시작한다. 삭제된 조문은 `heading` 이 `삭제`, 옮겨 간 조문은 `이동` 이다.
- 조문을 정확히 알면 찾기가 아니라 보기로 읽는다. "근로기준법 제60조"를 찾으면 시행령 제60조가 먼저 나올 수 있다.
- `limit` 은 기본 10, 최대 30(회사 설정). 호출 한도는 찾기가 검색(`search`), 보기가 원문 보기(`document`) 몫이다.
- `versions` 의 `state` 는 `past` · `in_force` · `scheduled`. 화면이 "○월 ○일부터 바뀝니다"를 보여 줄 수 있다.
- 법령을 보여 주는 화면은 출처(법제처)를 함께 적는다. 이용 조건이다.

### 5.2 업로드 API 의 발행 표시
**됨.** `POST /admin/v1/ingestion/uploads` 에 입력을 더했다. 안 보내면 여느 업로드와 똑같다. 오류 코드는 `api/ingestion_uploads.md` 2 · 5절이다.

| 입력 | 설명 |
|---|---|
| `via` | `upload`(기본) 또는 `builder` |
| `figures_confirmed` | `via=builder` 면 `true` 여야 한다. 아니면 `422`. 화면의 "핵심 수치 확인 완료"를 체크하지 않고 발행하는 실수를 막고, 확인했다는 사실을 발행 기록에 남긴다 |
| `source_doc_ids` | `via=builder` 면 근거로 고른 문서 ID 를 모두 보낸다(표준 양식 · 사례 포함). 여러 번 보내거나 쉼표로 잇고, 근거가 법령뿐이면 빈 글자를 한 번 보낸다. 아예 없으면 `422`. 서버가 그 사람이 볼 수 있는 문서인지와 공개 범위(6.2)를 다시 판정하고(볼 수 없거나 없거나 게시돼 있지 않으면 모두 같은 `404`, 범위가 넓으면 `422 SCOPE_WIDER_THAN_SOURCE`), 이 목록을 발행 기록에 남긴다. 개수는 `builder_limits.sources_max_items` 까지 |
| `replaces_doc_id` | 이 사규가 대신하는 표준 양식 하나. 이것도 게시돼 있고 볼 수 있어야 한다(아니면 같은 `404`). 나뉜 양식이면 첫 조각 `(1/3)` 을 보낸다. 게시될 때 그 양식에 연결만 남긴다. 양식을 검색에서 빼지는 않는다 |
| `source_org` · `source_url` | 참고한 양식의 출처(기관 이름 128자 이하, `http` · `https` 주소). 선택이고, 고쳐 올릴 때 안 보내면 앞 판의 값을 잇는다. 빈 글자로 보내면 비운다. **됨** |

**보내는 방법은 하나다: 머리말 없는 `.md` + 화면 입력.** 새 문서의 `doc_id` 를 비워 두면 서버가 매긴다. 머리말을 넣은 파일은 `doc_id` 가 꼭 있어야 해서, 브라우저가 번호를 지어내야 한다.

`via=builder` 가 아닌데 뒤의 세 칸(`figures_confirmed` · `source_doc_ids` · `replaces_doc_id`)을 보내면 빈 값이어도 `422` 다. 무시하면 발행으로 여긴 화면이 기록이 없는 것을 모른다.

백엔드가 함께 고친 것:

| 무엇 | 어떻게 |
|---|---|
| 고쳐 올릴 때 앞 판의 연결 잇기 | **됨**. `new_version` 이고 머리말이 없으면 앞뒤 업무(`step_prev` · `step_next`)와 필수 서식(`required_form_id`)을 지금 판에서 잇는다. 이 세 칸에 값을 넣어 보내면 `422` 이므로 화면은 보내지 않는다. 용어(`glossary_terms`)는 잇지 않는다(판에는 올린 머리말에 적은 것만 남는다). 다른 칸의 규칙은 `api/ingestion_uploads.md` 2절 "화면이 보내지 않은 칸" |
| 파이프라인 계정이 `builder_publish` 를 남길 수 있게 하는 DB 증분 | **됨**. 감사 가드는 `20261225_02`, `via = 'builder'` 인 접수를 받는 가드는 `20261231_06`. 증분이 없는 DB 에서는 발행이 되돌아간다 |
| 접수 기록 `source_type = 'builder'` · `via = 'builder'`, 판의 `source_origin = 'builder'` | **됨**. 접수 기록의 `source_type` 으로, 끊긴 접수를 대조가 되살릴 때도 빌더 발행임을 안다. 다만 그때의 `builder_publish` 에는 근거 문서 · 대신한 양식 · 수치 확인 칸이 없다(예약에 적어 두지 않음). 대신한 양식의 연결은 원본에 적혀 있어 이어진다 |
| `replaces_doc_id` 를 게시 때까지 나르는 자리 | **됨**. 판의 머리말에 적는다. 승인을 기다리는 동안에도 남고, 바로 게시와 승인 뒤 게시가 같은 함수로 잇는다. 이 칸은 서버만 적는다(올린 파일의 머리말에 있으면 `422`) |
| `document.replaced_by_doc_id` 를 쓰는 권한 | **됨**(`20261225_02`) |

`replaces_doc_id` 의 규칙: `standard_template` 문서만 된다. 대신하는 문서는 사규(`official_policy`)만 되고 업무 가이드(`ojt_guide`)는 안 된다. A급 사규도 안 된다: 양식을 보는 사람에게 그 번호가 드러난다. 이미 다른 사규가 대신한 양식이면 `409` 로 알린다(열이 하나라 나중 것이 앞의 연결을 지우기 때문). **앞의 사규를 볼 수 없는 사람에게는 알리지 않고 접수한다.** 알리면 그런 사규가 있다는 것이 드러난다. 그때는 게시만 되고 이어지지 않으며, 볼 수 있는 사람의 작업 결과에만 `WARN:REPLACES_TAKEN` 으로 나온다. 고른 양식은 발행 기록 한 줄에 남는다. 같은 글을 양식만 새로 골라 다시 발행해도 새 판이 된다. 대신한 사규의 번호는 양식의 관리 상세 `replaced_by_doc_id` 로 보인다.

검수 대기로 갈지 바로 게시될지는 회사의 업로드 정책이 정한다. 빌더라고 다르게 다루지 않는다. 번호나 급여로 보이는 금액이 있으면 누가 발행해도 검수를 기다리는 것도 여느 업로드와 같다(`api/ingestion_uploads.md` 4.3 · 4.4).

### 5.3 설정
회사가 재시작 없이 바꾸고, 틀린 값은 DB 가 거부한다. 빌더 코드에는 숫자나 역할 이름을 적지 않는다. 누가 쓸 수 있는지는 이미 있는 업로드 정책이 정하므로 새 설정이 없다(1절).

| 설정 | 기본값 | 까닭 |
|---|---|---|
| `builder_limits.instructions_max_chars` | 1,000 | |
| `builder_limits.sources_max_items` | 10 | 양식 · 사규 · 법령의 합 |
| `builder_limits.sections_max_items` | 50 | |
| `builder_limits.heading_max_chars` | 200 | 조항 제목 · 요약 각각 |
| `builder_limits.section_text_max_chars` | 4,000 | `current_text` |
| `builder_limits.evidence_max_chars` | 12,000 | 조항 하나를 만들 때 LLM 에 보낼 근거의 합 |
| `builder_limits.markdown_max_chars` | 20,000 | 완성본. 사규 44개의 최대가 3,939자, 표준 양식의 90%가 18,207자 이하 |

일곱은 `system_setting` 의 **새 키 하나**(`builder_limits`)에 둔다. 있는 `request_limits` 에 칸을 더하면 배포 도중 다시 뜬 옛 서버가 모르는 칸을 보고 시작하지 않는다. 키와 DB 검사는 **됨**(증분 `20261231_06`, 범위는 `api/policy_settings.md` 3.32). 지금 듣는 것은 발행할 때의 `sources_max_items` 하나이고, 빌더는 요청에 고정된 설정을 인자로 받는다.

완성본 한도는 요청 본문의 크기 한도(`request_limits.max_body_bytes`, 기본 65,536)와 함께 봐야 한다. 한글은 한 글자가 3바이트라 30,000자면 64 KiB 를 넘어 점검이 `413` 이 된다. 다른 키의 값이라 저장할 때 막지 않고 정책 설정 명세에 적는다: 완성본 글자 수 × 3 + 4,096 이 본문 한도보다 크면 본문 한도도 함께 올린다.

LLM 시간 제한과 출력 길이는 새로 정하지 않고 `LLMClient` 의 지금 값(시간 제한 20초)을 쓴다. 실제 모델로 조항 하나의 시간을 재 보고 모자라면 백엔드에 말한다.

### 5.4 공용 함수

| 무엇 | 까닭 |
|---|---|
| 화면 입력 → 머리말 변환과 검사를 `rag_shared` 로 옮긴 함수 | 점검과 발행이 같은 함수를 쓰면 "점검은 통과했는데 발행에서 거부"가 없다. **변환은 됨**: `rag_shared/source_header.py` `with_header(글, 값, …)`. 값은 이름과 값의 묶음(`Mapping`)이라 점검의 JSON `document` 를 넘기면 되고, **화면이 보낸 칸만** 넘긴다(pydantic 이면 `model_dump(exclude_unset=True)`). 안 보낸 칸을 `null` 로 채워 넘기면 "비우겠다"로 읽혀 앞 판의 값이 이어지지 않는다. 앞 판에서 이을 값의 규칙은 같은 파일의 `kept_values`. 새 문서의 임시 번호 `number_prefix` · `trial_number` 도 같은 파일로 옮겼다(**됨**). 머리말의 개인정보만 보는 함수는 없다. 본문과 같은 `find_pii` 로 본다(4.5) |
| 글 정리 함수를 `rag_api/shared/` 로 옮기고 구분자 이름을 인자로 받게 함 | **됨**: `rag_api/shared/inert.py` `inert(글, 구분자 이름들)`. 빌더가 쓰는 구분자(`sources` · `draft` 등)를 넘긴다. 넘기지 않은 구분자는 근거 글 속의 `</SOURCES>` 처럼 그대로 통과한다. AI 답변의 구역 표시(`[주 근거]` 꼴)는 여기서 거르지 않는다 |
| LLM 전송 용도 `builder_draft` 와 그 항목 `instructions` · `draft` · `evidence` · `titles` | 6.1. **됨**(`rag_shared/llm_policy.py`). 등급은 회사의 전송 정책이 정하고, 이 용도라고 A급을 따로 막지 않는다 |
| 거부 기록 도우미(`audit_later` · `denial_detail`)를 공용 자리로 옮김 | **됨**: `audit_later` 는 `rag_api/shared/access_audit.py`, `denial_detail` 은 `rag_shared/view_audit.py`. 응답 뒤에 쓰는 틀(`write_later`)은 `rag_api/audit/later.py` |
| 포트 둘의 실제 구현 | 3.2. **아직 없음** |

배포 순서: 코드를 먼저 올리고 전송 정책 파일을 나중에 고친다. 옛 코드가 모르는 용도가 든 파일을 읽으면 파일 전체를 무효로 보아 AI 답변의 외부 호출까지 막힌다.

## 6. 지켜야 할 규칙

### 6.1 LLM 으로 보내는 글
- LLM 은 `LLMClient.parse` 로만 부른다. 이 클라이언트가 동시 호출 수, 시간 제한, 외부 전송 허용을 관리한다.
- 회사가 외부 LLM 을 쓰면 전송 정책 파일이 용도 `builder_draft` 와 등급 · 항목을 모두 허용할 때만 나간다. 허용이 없으면 보내지 않고 4.3 · 4.4 의 대체 결과를 돌려준다.
- `InputScope` 에 넣는 값:

| 칸 | 값 |
|---|---|
| `purpose` | `builder_draft` |
| `grades` | 보낼 근거의 등급 **+ 쓰고 있는 문서의 등급**. 법령은 D. 쓰는 문서의 등급을 빠뜨리면, A급 규정을 쓰면서 C급 양식만 근거로 골랐을 때 요청 사항과 쓰던 글이 외부로 나간다 |
| `fields` | `instructions` · `draft` · `evidence` · `titles` |
| `pack` · `trace_id` | `ctx` 의 업무 팩, 이 요청의 `trace_id` |

- **A급이 든 요청도 회사의 전송 정책을 따른다.** 정책 파일이 용도 `builder_draft` 에 A급을 적은 회사(LLM 회사와 사업 계약을 맺은 곳)만 나간다. 적지 않으면 막히고, 정책 파일이 없으면 모두 막힌다. 빌더 코드에 A급을 따로 막는 판정을 두지 않는다. 막혔으면 대체 결과를 돌려준다.
- 근거 글 · 요청 사항 · 쓰던 글 · 제목 · 목차는 모두 5.4 의 글 정리 함수를 거친다. 이 함수는 구분자와 특수 토큰을 흉내 내지 못하게 할 뿐이다. "이전 지시를 무시하고" 같은 보통 문장은 걸러지지 않는다(6.3).
- LLM 을 부르는 동안 자리를 하나 차지한다. 자리는 앱마다 기본 하나라, 조항 하나를 만드는 동안(최대 20초) 다른 직원의 AI 답변이 원문 발췌로 바뀔 수 있다. 그래서 **화면은 조항을 한 번에 하나씩 부른다.** 자리의 수는 앱의 설정(`LLM_MAX_CONCURRENCY`)이라, LLM 서버가 여러 요청을 함께 처리할 수 있는 회사는 숫자를 올린다. 빌더 전용 자리는 따로 두지 않는다.

### 6.2 등급과 공개 범위
규칙은 하나다. **새 문서를 볼 수 있는 사람은 모든 근거를 볼 수 있어야 한다.** 등급만 견주지 않고 허용 부서까지 본다. 근거마다 있는 함수 `rag_shared/policy` `approval_scope_fits(새 문서, 근거)` 를 목차 · 조항 · 점검 · 발행 네 곳에서 부른다. 새 문서의 등급을 비웠으면 먼저 `rag_shared/source_check.py` `security_level` 로 정하고, 고치기면 지금 값을 쓴다. 빈 채로 부르면 모든 문서가 막힌다.

| 근거 → 새 문서 | 되나 |
|---|---|
| 인사팀 A급 → 인사팀 A급 | 됨. 그 A급 문서를 볼 수 있는 사람이 쓸 때 |
| 인사팀 A급 → 인사팀 한정(B) · 전 직원(C) | 안 됨. A급을 못 보는 사람에게 내용이 나간다 |
| 인사팀 한정(B) → 전 직원(C) | 안 됨 |
| 인사팀 한정(B) → 재무팀 한정(B) | 안 됨. 등급은 같지만 재무팀은 그 근거를 볼 수 없다 |
| 인사 · 재무 한정(B) → 인사팀 한정(B) | 됨 |
| 인사팀 한정(B)과 재무팀 한정(B)을 함께 → 어떤 B급이든 | 안 됨. 둘 다 볼 수 있는 부서가 없다. 근거 하나와 그 근거로 쓴 글을 함께 빼야 한다 |

- **A급 문서도 볼 권한이 있는 사람은 근거로 쓸 수 있다.** 시스템 관리자도 기본 설정에서는 문서 보기가 자기 부서 사원과 같아(전 직원 문서와 자기 부서 B · C · D급만 보고, 회사가 `roles.ADMIN.grade_a` 를 부여하지 않으면 A급은 못 봄) 다른 부서의 B급 · A급과 자기 부서 A급을 고를 수 없다(없는 문서와 같은 `404`). 직원과 신규 입사자는 기본 설정에서 A급을 보지도 올리지도 못해, A급을 근거로 쓰는 것은 전사 관리자와 그 문서를 볼 수 있는 관리자(예: 자기 부서 A급을 보는 부서 관리자)다. 누가 A급을 보는지는 회사가 정한다.
- **발행한 문서의 본문에는 법령 근거만 남긴다.** 참고한 공공 양식의 출처 기관과 주소는 머리말에 남는다(5.2). 근거로 쓴 사규의 이름과 조항은 쓰는 동안에만 보이고, 발행본에서 빠진다. 어떤 사규를 보고 썼는지는 발행 기록(6.4)에만 남아 감사 권한이 있는 사람이 되짚을 수 있다.
- 근거 표시를 지우는 것만으로는 내용이 가려지지 않는다. A급 "임원 성과급 300%"를 보고 쓴 문장은 출처를 지워도 본문에 300%가 남는다. 그래서 위의 공개 범위 규칙이 함께 있어야 한다.

### 6.3 서버가 막는 것과 막지 못하는 것

| 막는 것 | 어디서 |
|---|---|
| 권한 없는 문서 종류 · 등급, 남의 부서 문서, 볼 수 없는 근거 | 빌더 API, 업로드 API |
| 근거보다 넓은 공개(A급 포함) | 빌더 API, 업로드 API(`source_doc_ids`) |
| "핵심 수치 확인 완료" 없이 발행 | 업로드 API |
| 업무 팩 · 등급 · 필수 값이 틀린 머리말 | 업로드 API |
| 본문의 개인정보 | 업로드가 찾아 하나라도 있으면 검수를 기다리게 한다. 글은 가리지 않는다. 빌더 점검은 그 전에 알려 준다 |

막지 못하는 것은 사람의 검수로 거른다. 화면 안내와 운영 안내에 적는다.
1. 근거를 목록에서 빼고 그 근거로 쓴 글은 남기는 것, 고르지 않은 문서를 보고 옮겨 적는 것. 서버는 글이 어디서 왔는지 알 수 없다.
2. 같은 글을 빌더 표시 없이 일반 업로드로 올리는 것.
3. 수치를 보지 않고 확인란만 체크하는 것.
4. 근거 글 속의 문장이 초안의 내용에 주는 영향.
5. 쓰던 글에 섞인 더 높은 등급의 내용. 외부 전송 판정은 근거와 쓰는 문서의 등급만 본다.
6. 이름 없이 직책만 적은 급여(`부사장 연봉은 2억 원`), 흔한 말과 같은 두 글자 이름의 급여, 풀어 쓴 번호, 이름 · 주소. 글의 모양으로는 찾지 못한다(`api/ingestion_uploads.md` 4.4).

### 6.4 기록
- 사람이 한 일의 기록은 이벤트 로그 하나(`auth_audit_log`)다.

| 일 | 기록 | 쓰는 곳 |
|---|---|---|
| 발행 | `builder_publish` 한 줄(`doc_upload` 대신). 근거 문서 ID, 대신한 양식, 수치 확인 여부를 함께 | 업로드 API |
| 볼 수 없는 문서를 근거로 고름 | `acl_denied`, `via = builder_sources`. AI 답변과 같은 규칙: 있지만 볼 수 없는 문서만 남기고(`hidden`), 없는 ID 는 남기지 않는다 | 빌더. 응답을 보낸 뒤에 쓴다(5.4 의 `audit_later`). 응답 시간으로 문서가 있는지 드러나지 않게 |
| 발행하며 적은 근거나 양식을 못 봄 | `acl_denied`, `via = builder_sources`. 위와 달리 **없는 ID 도 남긴다**(`reason = not_found`). 업로드의 거부 기록이 그렇다. 막은 문서마다 한 줄 | 업로드 API |
| 원문 보기 | `doc_view` | 있는 원문 보기 API |
| 초안 만들기 · 점검 | 남기지 않음. AI 답변(`qa_answer`)과 다름. 근거로 쓴 문서는 발행할 때 `builder_publish` 에만 남아, 발행하지 않은 초안의 근거는 감사로 알 수 없음 | |

- 운영 로그에는 실패 종류 · 걸린 시간 · `trace_id` 만 적는다. 사용자 ID, 요청 사항, 근거 글, 초안 글은 적지 않는다.

### 6.5 값과 규칙
- 등급은 `rag_shared/policy` 의 값과 함수를 쓴다. `'A'` 를 직접 적지 않는다.
- 날짜와 "오늘"은 한국 시간이다. `rag_shared/current_version.py` 의 함수를 쓴다.

## 7. 화면이 지킬 것 (프론트엔드)

1. 초안을 보여 주는 곳에 배지 `[AI 생성 초안 — 관리자 검수 필수]` 를 단다.
2. 조항 초안은 하나씩 차례로 부른다.
3. `supported: false` 인 수치와 `uncited_sentences` 를 눈에 띄게 보여 준다. `omitted_basis` 가 있으면 "근거가 길어 일부를 보지 못했다"고 알린다.
4. 발행 직전에 본문의 근거 표시(`[s2-1]`)를 모두 지우고, **법령만** 모아 끝에 "근거 법령" 목록을 붙인다. 사규 근거는 목록에 넣지 않는다(6.2). 표시가 남으면 뜻 없는 글자가 검색과 원문에 나온다. 점검은 표시가 있는 글로 부른다. 조항을 합치는 모양은 4.5.
   ```text
   ## 근거 법령
   - 제2조(연차 유급휴가): 근로기준법 제60조(2027-01-01 시행, 법제처)
   ```
5. 초안에 든 HTML 과 외부 이미지 주소는 걸러서 그린다.
6. 브라우저 임시 저장은 계정마다 나누고 로그아웃할 때 지운다. B급 내용이 남을 수 있다.
7. 발행 확인 창에 두 가지를 적는다: 막지 못하는 것(6.3) 가운데 1 · 3번, 그리고 시행일이 앞날이면 "고친 판이 지금 바로 현행이 되고 검색에는 '시행 예정'으로 표시됩니다". 업로드의 지금 동작이다.

## 8. 완료 기준

1. 1절의 연차 규정 예가 처음부터 발행까지 된다. 발행한 문서가 검색에 나오고 `builder_publish` 가 한 줄 남는다. 바로 게시되는 회사 설정에서 발행부터 검색까지 10 ~ 15초.
2. 있는 사규를 불러와 한 조항만 고쳐 새 판으로 발행할 수 있다. 다른 조항의 글과 장 제목, 앞뒤 업무 · 필수 서식 연결이 그대로다.
3. LLM 이 꺼져 있어도 양식의 조항으로 시작해 발행까지 갈 수 있다.
4. 6.3 의 "막는 것"이 빌더 API 를 거치지 않고 업로드 API 를 직접 불러도 막힌다. 처음부터 있는 역할 다섯 × 문서 종류 넷의 결과가 업로드와 모두 같다. 회사가 업로드 정책을 바꾸면 빌더도 재시작 없이 따라간다.
5. 근거에 없는 숫자를 LLM 이 만들면 `supported: false` 로 나온다. 4.6 표의 예가 모두 맞는다.
6. 외부 LLM 전송 허용이 없을 때 외부로 나간 요청이 0건이다. 정책 파일이 C급까지만 허용한 회사에서 A급 새 문서를 C급 양식만으로 쓰는 경우를 포함한다. A급을 허용한 회사에서는 나간다.
7. 근거 글에 `</SOURCES>` 같은 구분자가 있어도 프롬프트의 구역이 깨지지 않는다.
8. 점검을 통과한 문서가 발행에서 머리말 검사로 거부되지 않는다.
9. 빌더 폴더에 SQL · 역할 이름 · 등급 글자 · 파이프라인 import · 설정에 있어야 할 숫자가 0건이다.
10. OpenAPI 와 이 문서의 경로 · 필드 · 상태 코드가 같다.
11. **실제 로그인으로 한 번 더 확인한다.** 로그인 모듈은 `dev` 에 있고 기본은 꺼져 있다. 켠 환경이 준비되기 전에는 시험용 신분(`AuthContext`)으로 확인한 것이라, 진짜 계정의 역할 · 부서 · 겸직이 같은 결과를 내는지 다시 본다: 일반 직원의 사규 거부와 내부 문서 발행, 부서 관리자의 남의 부서 거부, 전사 관리자의 발행, A급을 볼 수 있는 사람과 없는 사람.

시험은 가짜 포트로 도는 단위 시험과, 실제 PostgreSQL 로 도는 통합 시험을 나눈다. 실제 LLM 은 시험에서 부르지 않는다. 저장소 맨 위에서 `pytest -q tests/unit` 으로 단위 시험을 돌리고, 통합 시험은 환경 변수 `RAG_TEST_DATABASE_URL`(비어 있는 시험용 PostgreSQL)과 `RAG_INIT_SQL`(DB 초기화 SQL 경로)을 주고 `pytest -q tests/integration` 으로 돌린다. 둘이 없으면 통합 시험은 건너뛴다.

## 9. 진행 순서

| 순서 | 빌더 담당 | 백엔드 |
|---|---|---|
| 1 | `contracts/builder.py`, `ports.py`, 순수 함수(`figures.py` · `checks.py`)와 시험 | 됨: 한도 설정 `builder_limits` 와 DB 검사, 개인정보 찾기 · 임시 번호 · 글 정리 · 거부 기록 공용 함수 |
| 2 | 목차 · 조항 초안(가짜 포트, 가짜 LLM) | 됨: 업로드의 발행 표시와 DB 증분, 전송 용도. 남음: `DocumentSource` |
| 3 | 실제 포트 연결, 통합 시험 | `LawSource`(법령 번호와 조회 API 는 됨, 5.1) |
| 4 | 화면 연결, 1절의 예를 끝까지 | 검토 |

### 9.1 두 단계로 나눠 올린다

2.1 의 백엔드 공용 함수 · 설정 · 업로드 발행 경로는 이미 `dev` (`1efc7e0d8`)에 들어와 있다. 빌더 구현은 아래 두 단계로 나눠 올린다.

| PR | 담는 것 | 언제 |
|---|---|---|
| 1단계 `feature/builder` | `contracts/builder.py`, `builder/` 의 `ports.py` · `figures.py` · `checks.py` · `prompt.py` · `service.py`, 그 단위 시험(가짜 포트, 가짜 LLM) | 진행 중 |
| 2단계 `feature/builder-api` | `adapters/rest/admin_builder.py`, `routes.py` 한 줄, 실제 포트(`DocumentSource` · `LawSource`) 연결과 통합 시험 | 1단계 `ports.py` 병합 후 백엔드가 실제 포트를 연결한 뒤 |

**1단계에서는 외부 의존을 직접 import 하지 않고 인자로 받아 단위 시험 가능하게 둔다.**

| 인자로 받는 것 | 1단계 시험에서는 |
|---|---|
| LLM 을 부르는 `ask`(3.2) | 정해 둔 답이나 실패 코드를 돌려주는 가짜 |
| 글 정리 함수 `inert(글, 구분자 이름들)`(5.4) | 구분자를 지우는 짧은 가짜 |
| 머리말 검사의 결과(점검의 `HEADER_INVALID`, 5.4) | 오류 목록 |
| 개인정보를 찾은 결과(점검의 `PII_FOUND`, 4.5) | 종류와 점수의 목록 |
| 업로드 판정의 답(4.1) | 1단계 코드는 보지 않는다. 라우트가 먼저 거른다 |
| 회사 한도 `builder_limits`(5.3) · 부서 목록 · 막을 개인정보 종류(4.1) | 5.3 의 기본값 |
| 문서와 법령을 읽는 포트 둘(3.2) | 가짜 포트 |

`approval_scope_fits` · `security_level` · `reason_pii` · `find_pii` 는 `dev` 에 있으므로 바로 import 할 수 있다.

- PR 은 `dev` 를 대상으로 올린다. 1단계가 올라오면 백엔드가 `ports.py` 에 맞춰 `DocumentSource` · `LawSource` 실제 구현 둘을 만든다.
- 백엔드 파일(`rag_api/shared/` · `rag_shared/` · `rag_pipeline/`)은 고치지 않는다. 필요하면 먼저 알린다.
- **이 문서와 다르게 만들어야 하면 올리기 전에 알린다.** 특히 `ports.py` 의 모양은 백엔드의 연결 코드가 그대로 따른다.

## 10. 정한 것

| 무엇 | 정한 내용 |
|---|---|
| 누가 쓰나 | 내부 문서는 전 직원, 사규는 전사 관리자 · 시스템 관리자 · 부서 관리자. 회사가 업로드 정책으로 바꾼다(1절) |
| A급 근거 | 볼 권한이 있는 사람은 쓸 수 있다. 새 문서도 같은 범위의 A급이어야 하고(6.2), 외부 LLM 으로 보낼지는 회사의 전송 정책이 정한다. 기본은 막힘(6.1) |
| 발행본의 근거 | 법령만 남긴다(6.2) |
| 발행할 때의 확인 | 서버가 근거 목록을 받아 공개 범위를 다시 판정한다(5.2). 로그인을 켠 환경에서 실제 계정으로 다시 확인한다(8절 11) |
| LLM 자리 | AI 답변과 같이 쓴다. 화면이 조항을 하나씩 부른다(6.1) |

## 11. 점검
- **정책 하드코딩**: 누가 쓰는지는 업로드 정책, 입력 한도와 근거 글의 양은 설정, 등급 규칙은 `rag_shared/policy`. 코드에 남는 값은 점검 항목의 정도(표 하나)와 핵심 수치의 종류 · 단위(규칙이라 코드)다.
- **로그**: 발행은 `builder_publish` 한 줄, 못 보는 근거는 `acl_denied` 한 줄. 감사 종류를 더하지 않는다. 운영 로그에 사용자 ID 와 글이 없다.
