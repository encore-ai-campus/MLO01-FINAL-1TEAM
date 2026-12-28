# 업무톡 7대 서버 CI/CD 아키텍처

> 이 문서는 12월 8일의 구성 기록입니다. 이후 DB01 v2.3 서명 결과와 현재 서비스별 배포 절차는 [12월 12일 팀 배포 가이드](../../doc/README.md)를 참고하세요.

기준일은 2026-12-08 KST다. 개발 통합 기준은 [`dev` `5d48e39`](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/5d48e393ecef08af68c8dbbe2acabe8e47388a04), 안정화 기준은 [`main` `0a5ab26`](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/0a5ab26b4b3efb74409d85de298cf555bb0ac0fd)다. 두 브랜치에 있는 워크플로가 다르다. 아래에서 별도 표기가 없으면 저장소 구현은 `dev` 기준이다.

| 문서 | 운영에서 찾을 내용 |
| --- | --- |
| [CI/CD 통합 검증과 발표 흐름도](ci-validation-20261228.md) | 12월 28일 서비스별 조건과 8개 PR 비용 비교 |
| [PR 변경 범위와 CI 실행 비용](ci-scope.md) | 12월 24일 판정 개선안과 3개 PR의 실행 통계 |
| [7대 서버별 배포 구성](servers.md) | 실측, 격리 검증, 저장소 구현, 개선 방향 |
| [배포 의존 관계 및 실행 정책](deployment.md) | 변경 범위, 배포 순서, 호환성, 배포 보류 |
| [장애 대응 및 롤백 정책](recovery.md) | 이전 릴리스 재배포, 작업 보호, DB 복구 판단 |
| [보안·승인 및 배포 추적](security-observability.md) | 신뢰 경계, 승인 수준, 상태·알림·증빙 |

## 아키텍처와 통신 방향

```mermaid
flowchart LR
    subgraph GH["GitHub"]
        PR["PR · 독립 리뷰"]
        CI["GitHub-hosted Actions"]
        Dev["보호된 dev"]
        Main["안정화 main"]
        PR --> CI
        CI -->|"필수 검사와 승인"| Dev
        Dev -->|"통합 검토 PR"| Main
    end
    Registry["GHCR"]
    subgraph Site["업무톡 내부망"]
        Web["WEB01 · HTTPS / UI"]
        App["APP01 · RAG API / systemd"]
        Pipe["PIPE01 · Intake / Worker"]
        DB["DB01 · PostgreSQL / systemd"]
        Mon["MON01 · Runner / 관측"]
        DC["DC01 · AD / DNS"]
        FW["FW01 · OPNsense"]
    end
    CI -->|"APP 자동 발행·증명"| Registry
    CI -.->|"WEB 수동 발행 · 기본 브랜치 등록 후"| Registry
    App -->|"승인 Digest로 HTTPS Pull"| Registry
    App -->|"GitHub API로 CI·증명 확인"| GH
    DB -->|"보호 dev의 SQL과 CI 확인"| GH
    Mon -->|"아웃바운드 Runner 세션 · main 수동 배포"| GH
    Mon -.->|"승인된 지표·프로브"| Web & App & Pipe & DB & DC & FW
```

화살표는 시작 주체에서 목적지를 향한다. 실선은 저장소에 정의된 릴리스 경로 또는 GitHub 흐름이다. 점선은 WEB의 기본 브랜치 등록 후 발행 경로와 MON01의 사이트별 관측 경로다. 기준 `dev`에 WEB 수동 발행 코드가 있지만 기본 브랜치 `main`에 워크플로 파일이 없어 수동 실행이 막혀 있고, 발행 실행 이력도 확인되지 않았다. DB01 자동 적용과 MON01의 반복 배포에는 [서버별 제약](servers.md)이 있다.

## 목표 배포 흐름

아래 흐름은 후속 설계 후 승인받아야 할 개선 방향이다. 실선은 목표 경로를 나타낸다. 현재 환경의 승인과 보류 조건은 [서버별 배포 구성](servers.md)에 따른다.

```mermaid
flowchart LR
    Dev["보호된 dev · 검증된 머지"] --> Classify["변경 대상과 위험도 판정"]
    Classify --> Artifacts["WEB·APP·PIPE 이미지 발행 / DB 릴리스 검증"]
    Classify --> Approval["고위험 DB · 운영 · MON · DC · FW 승인"]
    Artifacts --> Gates["대상별 승인·보류·선행 검증"]
    Approval --> Gates
    Gates --> Pull["WEB·APP·PIPE·DB 로컬 Pull"]
    Gates --> Manual["MON 사이트 보존 갱신 / DC·FW 직접 관리"]
    Pull --> Evidence["서버 스모크·복구 영수증"]
    Manual --> Evidence
    Evidence --> Observe["MON 관측 · 배포 알림 · Plane 증빙"]
```

## PR에서 서버 배포까지

```mermaid
sequenceDiagram
    actor Dev as 개발자
    participant GH as GitHub
    participant CI as Actions
    participant Repo as GHCR 또는 보호된 Git 참조
    actor Ops as 배포 담당자
    participant Host as 대상 서버
    Dev->>GH: 리뷰용 PR 등록
    GH->>CI: 변경 경로 판정 및 필수 검사
    CI-->>GH: 검사 결과
    Ops->>GH: 리뷰 후 보호 브랜치에 병합
    GH->>CI: 병합으로 생성된 push 이벤트
    opt APP 이미지가 발행 범위에 해당
        CI->>Repo: APP 이미지 발행·증명
    end
    opt 보호 dev에 신규 DB 마이그레이션 추가
        CI->>CI: Database CD의 변경 계획·릴리스 정책 검사
        alt 정책 통과
            CI->>CI: 격리 리허설 후 릴리스 적격 기록
        else 현재 v2.2·v2.3 후보
            CI-->>Ops: 릴리스 차단 · DB01 변경 없음
        end
    end
    Ops->>Host: 적용 환경과 릴리스 승인 또는 기존 보류 유지
    opt APP01 승인 또는 DB01 로컬 적용 조건 충족
        Host->>Repo: SHA 또는 Digest로 검증 및 Pull
        Host->>Host: 사전 검사 → 적용 → 스모크·이력
        Host-->>Ops: 성공, 차단 또는 복구 증빙
    end
```

| 용어 | 이 프로젝트에서 의미하는 단계 |
| --- | --- |
| Continuous Integration (CI) | PR과 보호 브랜치 변경에서 테스트, 이미지 빌드 및 마이그레이션 리허설을 수행해 통합 위험을 낮춘다. |
| Continuous Delivery | 검증된 버전을 언제든 배포할 수 있도록 식별하고 승인 가능한 상태로 준비한다. APP 이미지 발행과 DB 릴리스 검증이 여기에 해당한다. |
| Continuous Deployment | 검사와 기존 정책을 통과한 변경이 릴리스별 수동 승인 없이 대상에 자동 적용된다. 현재 프로젝트 전체의 운영 방식으로 적용됐다는 증빙은 없다. |
| 머지 기반 배포 | 보호 브랜치 병합으로 생긴 `push` 이벤트를 릴리스 준비 또는 배포 자격 판정의 출발점으로 사용한다. 실제 서버 적용 여부는 환경과 기존 승인 조건에 따른다. |
| Push와 Pull | Push는 외부 실행 주체가 대상에 배포 작업을 지시하는 방식이다. Pull은 대상 서버가 허용된 원천에서 릴리스를 직접 가져와 로컬 정책과 상태를 확인한다. 머지 이벤트로 릴리스를 준비하고 서버가 Pull하는 두 방식은 함께 쓸 수 있다. |

## 하이브리드 구성의 선택 근거

CI는 GitHub-hosted Runner에서 실행한다. APP01과 DB01은 릴리스 식별, 승인, 상태 저장, 사전 검사, 복구 판단을 서버 로컬에서 수행한다. GitHub가 내부 DB나 서비스에 접속하도록 배포 경로를 열 필요가 없고, 레지스트리나 GitHub 조회 장애에도 기존 서비스를 유지할 수 있다. 대신 서버 설치 버전, 자격증명, 타이머, 실패 이력 관리가 필요하다.

MON01은 승인된 운영자가 수동 실행하고 기존 로컬 Runner를 사용할 수 있다. 구성과 사이트별 설정을 같은 호스트에서 검증할 수 있어 별도의 원격 관리 경로를 줄일 수 있다. Runner 재사용은 저장소 접근 범위, 실행 주체, 설치 갱신 검증이 확인된 경우에만 검토한다. DC01과 FW01은 잘못된 변경으로 인증·DNS 또는 관리 연결을 잃을 수 있어 담당자 승인과 현장 복구 절차로 관리한다.

| 비교 축 | 선택별 장점과 비용 | 업무톡 적용 판단 |
| --- | --- | --- |
| 머지 자격과 별도 승인 | 머지 기준은 속도와 추적성이 높다. 별도 승인은 대상·시기·고위험 변경을 확인할 수 있고 담당자 대기 시간이 든다. | 팀 개발 환경의 일반 릴리스에는 보호 브랜치 머지를 승인 근거로 검토한다. 운영과 고위험 변경은 별도 승인과 유지보수 창을 둔다. |
| Push와 Pull | Push는 중앙 순서·상태 관리가 쉽지만 대상으로 들어갈 경로와 권한이 필요하다. Pull은 내부망 노출을 줄이고 서버가 실패를 격리하지만 폴링 지연, 설치 상태, 대상별 영수증 관리가 필요하다. | APP01·DB01 Pull의 검증과 복구 장치를 재사용한다. 서버 간 순서는 선행 서버의 실제 결과로 판단한다. |
| GitHub-hosted와 Self-hosted | Hosted는 격리 환경과 일회성 실행에 적합하다. Self-hosted는 내부 자원에 접근할 수 있지만 지속 호스트의 권한·오염·이력 관리 비용이 크다. | 공개 저장소 PR은 Hosted에서 검증한다. MON01의 운영 제어 경로는 내부 자원 접근이 꼭 필요한 검토된 수동 작업으로 제한한다. |
| 수동과 자동 | 수동은 위험·업무 시간·복구 가능성을 확인하기 쉽고 운영자 개입과 편차가 커진다. 자동은 반복 검증과 이력이 일관되며 사전 조건 실패·동시 실행·복구 동작 설계가 필요하다. | APP01·DB01 로컬 장치를 유지한다. WEB01·PIPE01의 첫 적용은 승인과 복구 실측을 거친다. |
| Git Revert와 이전 릴리스 | Revert는 소스 이력을 수정하고 새 CI·아티팩트 생성 시간이 든다. 이전 Digest 재배포는 서비스 복귀가 빠르지만 DB·설정·작업 호환성을 먼저 확인해야 한다. | [복구 정책](recovery.md)에서 서버 상태와 소스 이력을 각각 조치한다. 커밋된 DB는 데이터 보존·전진 수정·복원 판단이 필요하다. |

## 문서와 증빙의 위치

- [7대 서버 경계 및 관측](../server-boundaries.md), [2차 격리 검증](../phase2-deployment.md), [Phase 3 전환](../phase3-cutover.md)은 각 시점의 토폴로지와 시험 원본이다. 이 문서는 최신 브랜치와 증빙을 대조해 배포 조건을 정리한다.
- [GitHub PR #108 — docs: 서버·네트워크·시스템 보안 인수인계 (MLO01FINAL-99~101)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108)은 서버 인벤토리·네트워크·접근 운영을 다루는 검토 중인 문서다.
- [APP Pull](../../infra/app/README.md), [DB CI/CD](../../infra/database/db-cicd.md), [PIPE 격리 실행](../../infra/pipeline/README.md), [WEB 격리·전환](../../infra/web/README.md), [MON 운영](../../infra/monitoring/README.md), [DNS 운영](../../infra/dns/README.md), [PKI 운영](../../infra/pki/README.md)은 상세 운영 절차의 기준이다.
- Plane 업무 MLO01FINAL-102 · [DOC] CI/CD 및 자동 배포, MLO01FINAL-106 · [DOC] DB 마이그레이션 CI·자동 배포에서 검토·연결 정보를 관리한다. 내부 Plane URL과 제한된 현장 증빙은 Plane에 보관한다.
