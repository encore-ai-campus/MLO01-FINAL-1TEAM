# 업무톡 · MLO01-FINAL-1TEAM

## 프로젝트 소개

**AI 기반 사내 문서 검색 및 질의응답 시스템**

업무톡은 사내 규정과 업무 문서를 찾아 원문 근거를 확인하는 검색·질의응답 서비스입니다. 문서 등급과 부서 권한을 검색 및 원문 접근에 적용합니다.

RAG(Retrieval-Augmented Generation, 검색 증강 생성) 기술을 활용하여 문서 검색과 LLM(Large Language Model, 대규모 언어 모델) 기반 답변 생성을 구현합니다.

## 주요 개발 영역

- **Frontend:** 웹 사용자 인터페이스 및 화면 구성
- **Backend:** 서비스 API 및 비즈니스 로직
- **AI / RAG:** 문서 검색, 검색 결과 처리 및 답변 생성
- **Infrastructure:** 서버, 네트워크, 컨테이너 및 배포 환경
- **Authentication:** 사용자 인증 및 접근 관리

### 구현 및 검증 범위

| 범위 | 현재 상태 |
|---|---|
| RAG API | APP01의 기존 서비스와 DB 연결 확인. 키워드 검색과 원문·QA 코드가 있으며 외부 모델 연결은 환경에 따라 달라짐 |
| 검색 데이터 | PostgreSQL의 BM25와 pgvector 기반 검색. 업무 데이터 적재량과 현장 검색 성능은 검증 근거 확보 후 공개 |
| DB v2.1 | 운영 백업을 사용한 격리 복구와 시드 대조 완료. 운영 전환은 승인 대기 |
| 파이프라인·로그인 | 후보 브랜치에서 적재 큐와 역할 정책을 검증. 운영 통합 검증은 별도 진행 |
| 모니터링 | HTTPS·CRL 확인과 Grafana PKI 대시보드 운영 |

[중간발표 기술·검증 자료](docs/midterm/README.md) · [시연 순서 및 예상 질문](docs/midterm/run-of-show.md)

## GitHub 저장소 운영

본 저장소는 프로젝트의 소스코드와 개발 이력을 관리하기 위해 사용합니다.

### 브랜치 운영

| 브랜치 | 용도 |
|---|---|
| `main` | 승인된 최종 릴리스 |
| `dev` | 팀 기능 통합 및 CI 검증 |
| `feature/*` | 신규 기능 개발 |
| `fix/*` | 버그 수정 |
| `infra/*` | 인프라 및 배포 구성 |
| `chore/*` | 설정 및 관리 작업 |

작업 브랜치의 PR은 `dev`에서 검토하고 통합합니다. 검증된 릴리스만 별도 승인 후 `main`에 반영합니다.

### 협업 규칙

브랜치 생성, 커밋 메시지 작성, Pull Request 및 코드 리뷰에 관한 세부 규칙은 [CONTRIBUTING.md](CONTRIBUTING.md)를 참고하세요.

## 프로젝트 관리

프로젝트 문서, 작업 일정, 요구사항 및 진행 현황은 **Plane**에서 관리합니다.

GitHub는 소스코드 버전 관리와 개발 협업을 중심으로 운영합니다.

## 개발 환경 및 실행 방법

Python 3.14 가상환경에서 `requirements.txt`를 설치하고 `pytest -q`로 기본 검증을 실행합니다. DB 통합 시험에는 [격리 PostgreSQL 시험 안내](tests/README.md)를 따릅니다. 운영 DB 연결 문자열은 개발용 설정에 재사용하지 않습니다.

운영 구성과 재현 절차는 [APP01 배포](infra/app/README.md), [DB 구성](infra/database/README.md), [모니터링](infra/monitoring/README.md)에 있습니다.

## 보안 유의사항

- API Key, Password, Token 등 민감정보는 저장소에 등록하지 않습니다.
- 실제 환경 설정값은 별도로 관리합니다.
- 인증정보와 개인정보가 포함된 파일의 업로드를 금지합니다.

---

**SK Networks Family AI Camp · Final Project · Team 1**
