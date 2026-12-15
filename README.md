# MLO01-FINAL-1TEAM

## 프로젝트 소개

**AI 기반 사내 문서 검색 및 질의응답 시스템**

본 프로젝트는 사내 문서를 활용하여 사용자의 질문에 관련 정보를 제공하는 AI 기반 질의응답 서비스를 개발하는 것을 목표로 합니다.

RAG(Retrieval-Augmented Generation, 검색 증강 생성) 기술을 활용하여 문서 검색과 LLM(Large Language Model, 대규모 언어 모델) 기반 답변 생성을 구현합니다.

## 주요 개발 영역

- **Frontend:** 웹 사용자 인터페이스 및 화면 구성
- **Backend:** 서비스 API 및 비즈니스 로직
- **AI / RAG:** 문서 검색, 검색 결과 처리 및 답변 생성
- **Infrastructure:** 서버, 네트워크, 컨테이너 및 배포 환경
- **Authentication:** 사용자 인증 및 접근 관리

※ 세부 기능과 기술 구성은 프로젝트 진행 상황에 따라 변경될 수 있습니다.

## CI/CD 운영 문서

[팀 배포 가이드](doc/README.md)에서 변경 파일별 검사, 서버별 적용 방법, DB 승인 단계와 배포 완료 기준을 확인합니다.

[7대 서버 CI/CD 아키텍처와 운영 문서](docs/cicd/README.md)에서 서버별 배포, 승인, 장애 복구와 검증 이력을 확인합니다.

## GitHub 저장소 운영

본 저장소는 프로젝트의 소스코드와 개발 이력을 관리하기 위해 사용합니다.

### 브랜치 운영

| 브랜치 | 용도 |
|---|---|
| `main` | 최종 통합 및 안정화 |
| `dev` | 개발 통합 및 검증 |
| `feature/*` | 신규 기능 개발 |
| `fix/*` | 버그 수정 |
| `infra/*` | 인프라 및 배포 구성 |
| `chore/*` | 설정 및 관리 작업 |

개별 작업 브랜치는 Pull Request로 `dev`에 통합합니다. 안정화 변경은 별도 Pull Request로 `main`에 반영합니다.

### 협업 규칙

브랜치 생성, 커밋 메시지 작성, Pull Request 및 코드 리뷰에 관한 세부 규칙은 [CONTRIBUTING.md](CONTRIBUTING.md)를 참고하세요.

## 프로젝트 관리

프로젝트 문서, 작업 일정, 요구사항 및 진행 현황은 **Plane**에서 관리합니다.

GitHub는 소스코드 버전 관리와 개발 협업을 중심으로 운영합니다.

## 개발 환경 및 실행 방법

기술 스택과 실행 환경이 확정되면 설치 및 실행 방법을 추가할 예정입니다.

## 인프라 인수인계

- [서버 및 가상화 인프라](infra/docs/servers-and-virtualization.md)
- [네트워크 및 OPNsense 방화벽](infra/docs/network-and-opnsense.md)
- [시스템 보안 및 접근 제어](infra/docs/system-security-and-access.md)

## 보안 유의사항

- API Key, Password, Token 등 민감정보는 저장소에 등록하지 않습니다.
- 실제 환경 설정값은 별도로 관리합니다.
- 인증정보와 개인정보가 포함된 파일의 업로드를 금지합니다.

---

**SK Networks Family AI Camp · Final Project · Team 1**
