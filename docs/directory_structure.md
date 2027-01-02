# 디렉터리 구조

폴더마다 무엇을 넣는지와 누가 맡는지를 적습니다. 파일 이름은 정하지 않습니다.

- `dev` (`1efc7e0d8`) 기준 디렉터리 구조를 설명합니다.

## 1. 전체

```text
<repo>/
├── apps/
│   ├── ui/             화면 앱(따로 뜸)                            프론트엔드
│   ├── rag_api/        서버 앱                                     백엔드
│   ├── rag_pipeline/   파이프라인 앱(접수 API · 워커 · 정해진 시각 작업)  백엔드
│   ├── rag_shared/     두 앱이 같이 쓰는 함수                       백엔드
│   ├── batch_dags/     Airflow 가 읽는 시각 표                      백엔드
│   ├── rag_stream/     스트리밍(Debezium → Kafka → Flink)           백엔드
│   └── ad_worker/      AD 계정 수명주기 워커                        보안 · 인프라
├── tests/              시험                                        백엔드
├── scripts/            평가 · 팩 만들기 · 모델 등록 명령             백엔드
├── db/                 DB 초기화 스크립트(v2.1 판)                  메인기획
├── infra/              이미지 · Compose · 앞단 · DB 증분 · 모니터링   인프라(증분은 백엔드도)
├── doc/                인프라 운영 문서                             인프라
├── docs/               아키텍처 · API 명세 · 서버 경계 · 배포 · 인증 문서  백엔드 · 인프라 · 보안
└── .github/workflows/  CI                                          인프라
```

- 다른 역할의 폴더는 그 역할이 만들고 고칩니다(팀 저장소 `CONTRIBUTING.md` 1절). 고칠 것이 있으면 요청합니다.
- `apps/` 를 import 경로에 둡니다(예: `from rag_api.knowledge_engine import ...`).
- **저장소에 넣지 않는 것**: 정제본, Golden QA, 데이터 팩(폴더와 이미지), 모델 파일, 평가 결과, `.env`, 그리고 내부 작업 문서(`docs/temp/`, `docs/planning/`, `docs/send/` 등). 아키텍처와 API 명세(`docs/architecture*`, `docs/api*`, `docs/directory_structure.md`)는 저장소 `docs/` 에서 함께 관리합니다.

## 2. 백엔드 (`apps/rag_api/`)

```text
apps/rag_api/
├── contracts/            기능마다의 입력과 출력(Pydantic). REST 와 MCP 가 같이 씀
├── adapters/
│   ├── rest/             REST 라우트
│   ├── mcp/              MCP 도구 둘
│   └── ui/               빈 폴더(화면은 `apps/ui/`)
├── auth/                 AuthContext 접점과 로그인 모듈(세션 · 가입 등록 · 승인. 보안 담당)
├── accounts/             계정 찾기, 역할 · 이용 종료일 바꾸기, 되살리기
├── search/               문서 · 용어 찾기, 이전 자료 검색
├── qa/                   AI 답변
├── laws/                 법령 조회
├── documents/            원문 보기. `admin/` 은 문서 관리와 검수
├── feedback/             신고 접수 · 검수 · 처리
├── settings/             회사 설정, 업무 팩, 용어 사전, 추천 질문
├── ontology_requests/    부서 관리자의 용어 변경 요청
├── knowledge/            규정 충돌, 지식 관계, 부서 관리, 검토 할 일
├── knowledge_engine/     열람 조건, 찾기, 순위 합치기, 그래프
├── rules/                질문을 가르는 낱말과 패턴
├── audit/                감사 조회와 응답 뒤에 쓰기
├── capture/              화면 캡처에서 글자와 오류 코드 뽑기
├── inbox.py              검수 · 신고 · 충돌 · 할 일 통합 목록
└── shared/               환경 변수 설정과 작은 보조 함수
```

- 모듈 하나가 폴더 하나입니다. 하는 일과 경계 규칙은 아키텍처 §2.2·§2.3 을, 자세한 설계는 `docs/architecture/<모듈>.md` 를 봅니다.
- 사규 빌더(`builder/`)는 설계서만 있고 폴더가 없습니다(`architecture/builder.md`).

**`apps/rag_pipeline/`** 에서 폴더로 나뉜 것입니다. 나머지는 `pipeline.md` 의 코드 위치를 봅니다.

| 폴더 | 내용 |
|---|---|
| `storage/` | 파일 저장소를 읽고 쓰는 자리(S3 · 공유 폴더). 준비 방법은 그 안의 `README.md` |
| `jobs/` | 정해진 시각 작업의 본체. 목록은 `registry.py` |
| `convert/` | Word · 한글 · PDF 를 글로 바꾸기. 스캔한 쪽은 `scans.py`, 바꾸는 프로세스와 주고받는 꼴은 `messages.py` |
| `law/` | 법제처와 맞추기 |
| `offboarding/` | 퇴사자 폐기. 운영 방법은 그 안의 `README.md` |
| `embedding_swap/` | 임베딩 모델 교체 명령 |

**`apps/rag_shared/`** 에는 두 앱이 똑같이 해야 하는 것을 둡니다: 낱말 나누기, 조각내기, 해시, 머리말, 입력 검사, 개인정보 찾기와 가리기(`cleanse.py` · 번호의 꼴 `pii_rules.py`), 현행 판 조건, 감사, 로그, 오류 모양, 상태 주소의 답(`server_state.py` · `engine_health.py`), LLM 과 임베딩 클라이언트, 환경 변수를 읽는 도구(`env_config.py`), 글자 읽기 서버를 부르는 자리(`text_reading/`. 모델마다의 꼴은 `wire.py`, 조각을 줄과 표로 세우는 것은 `pieces.py` · `html_table.py`). 권한 판정은 `policy/`, 회사 설정의 모양과 기본값은 `policy_settings/` 입니다. `rag_shared` 는 두 앱을 import 하지 않고, 두 앱도 서로 import 하지 않습니다.

## 3. 프론트엔드 (`apps/ui/`)

```text
apps/ui/
├── main.py         화면 라우트(FastAPI)
├── api_client.py   서버 앱과 접수 API 를 HTTP 로 부르는 자리
├── templates/      화면 템플릿(Jinja2). `partials/` 는 htmx 로 바꿔 끼우는 조각
└── static/         css · js · images · login. 밖의 CDN 을 쓰지 않음
```

- **화면은 따로 뜨는 앱입니다.** 이미지와 배포도 따로입니다(`infra/web/`). `rag_api` 를 import 하지 않고 HTTP 로만 부릅니다.
- 백엔드는 이 폴더를 고치지 않습니다. 화면이 쓸 권한과 메뉴는 서버가 `/api/v1/ui/context` 로 줍니다.

## 4. 테스트 (`tests/`)

```text
tests/
├── unit/          DB 없이 도는 시험. API 경로와 응답의 모양, MCP 도구도 여기
├── security/      소스를 훑는 정적 시험: 열람 조건의 자리, 찾기의 LLM import 금지, 감사 SQL 의 자리
├── integration/   실제 PostgreSQL 로 도는 시험
├── streaming/     스트리밍을 처음부터 끝까지 돌리는 시험. 사람이 부름
├── reference/     시험의 기준 답
└── fixtures/      시험 자료
```

- 무엇을 확인하는지는 아키텍처 §8, 돌리는 법은 `tests/README.md` 입니다.
- 앞 판의 API 와 견주는 시험(`contract/`)은 아직 없습니다.

## 5. 평가 (`eval/`)

- `eval/results/` 는 평가 명령이 결과를 쓰는 기본 자리입니다. `.gitignore` 에 있어 저장소에 올라가지 않습니다.
- 평가 명령은 `scripts/eval_*.py` 입니다. Golden QA 는 저장소 밖에 있고 경로를 환경 변수나 인자로 줍니다.

## 6. DB (`db/`)

- `db/init.sql` 은 **v2.1 판**입니다. 지금 기준은 v2.4(`init_v2.4.sql`)와 그 뒤의 증분입니다.
- **증분**은 `infra/database/migrations/v2.1/` 에 날짜 차례로 쌓습니다. 폴더 이름은 옛것이고 기준 판이 아닙니다. 코드가 새 칸이나 권한을 쓰면 증분을 같은 PR 에 넣습니다. 서버 DB 에 적용하는 것은 DBA 입니다.
- **배포 묶음**은 `infra/database/releases/` 가 정합니다. 묶음마다 어느 증분까지 들어가는지 적습니다. 절차는 `infra/database/db-cicd.md` 입니다.

## 7. 인프라 (`infra/`)

| 폴더 | 내용 |
|---|---|
| `app/` · `pipeline/` · `web/` | 서버 앱 · 파이프라인 · 화면의 이미지와 Compose |
| `reverse-proxy/` · `pki/` · `dns/` | 웹 앞단, 인증서, 이름 |
| `database/` | DB 설치, 증분(6절), 권한, 백업 |
| `monitoring/` | Prometheus · Grafana · Alertmanager · Blackbox |
| `release/` · `rehearsal/` | 배포 확인과 연습 |

- 인프라가 맡습니다. 백엔드가 이 폴더에 더하는 것은 DB 증분, 배포 묶음, 데이터 팩 이미지뿐입니다. 나머지는 수정을 요청합니다.
- Helm, Airflow · 모델 서버 · 파일 저장소 · MLflow 의 설치본은 아직 없습니다.

## 8. 바뀐 곳

- 2027-01-02: `dev` (`1efc7e0d8`) 기준으로 `*` 표기를 정리하고 `apps/ad_worker/`, `apps/rag_api/knowledge/`, `apps/rag_api/inbox.py` 및 `docs/` 추적 범위를 반영했습니다.
- 2026-12-29: `convert/` 의 스캔 읽기, `rag_shared` 의 `pii_rules.py` · `health.py` · `env_config.py` 와 `text_reading/` 의 파일을 더했습니다.
- 2026-12-28: 지금 코드에 맞췄습니다. 화면은 따로 뜨는 앱, `apps/` 에 `batch_dags` 와 `rag_stream`, 서버에 `accounts` · `laws` · `ontology_requests`, 증분의 자리, 없는 폴더(`data_collection/` · `tests/contract/`)를 바로잡았습니다.
