# 7대 서버별 배포 구성

이 문서에서 **저장소 구현**은 기준 SHA에 존재하는 구성이고, **격리 검증**은 시험 환경 결과다. **현장 실측**은 기록된 시각의 서버 관측이다. **개선 방향**은 설계·승인·운영 검증이 남아 있는 항목이다. 브랜치 기준은 [아키텍처 인덱스](README.md)에 기록한다.

[Linux 서버 관리 계정과 sudo](security-observability.md#linux-서버-관리-계정과-sudo)에서 SSH 재접속 검증, sudo 정책 적용과 복구 절차를 확인한다.

| 서버 | 현재 상태와 관측 | 개선 방향 |
| --- | --- | --- |
| WEB01 | Nginx와 시연 경로 관측. `dev`에 WEB CI와 수동 GHCR 발행 코드가 있다. 기본 브랜치 `main`의 워크플로 부재로 수동 실행이 막혀 있고 발행 이력은 확인되지 않았다. 현장 Pull·자동 교체 미검증 | 검토된 변경 자동 발행, 승인된 Digest Pull |
| APP01 | `dev` 변경에 따라 RAG 이미지 자동 발행·증명. 승인 파일 기반 Pull과 롤백 구현. 현장 구버전에서 `/health` 404 기록 | 기존 배포 검증·복구 유지, 최신판과 종단 기능 확인 |
| PIPE01 | PIPE CI와 Intake·Worker 이미지 빌드 검증, DB v2.2/v2.3 격리 종단 시험. 운영 워커 기동과 JWT·감사 종단 검증 미확인 | 이미지 자동 발행과 작업 보호형 Pull |
| DB01 | PR의 Database CI와 개발 DB Pull 구현. 12월 8일 팀 개발 DB v2.1 실측. v2.3 격리 검증과 별개로 Database CD 정책이 v2.2·v2.3 릴리스를 보류 | 소유권·서비스 검사·복구 검증 후 자동 배포 정상화 검토 |
| MON01 | 중앙 스택과 Runner 현장 관측. `main` 수동 CD는 최초 설치용 제약이 있음 | 사이트 보존형 갱신 리허설과 제한된 Runner 재사용 |
| DC01 | MON01 위치에서 DNS·LDAP 및 Exporter 관측. 관리자 변경 | 인증·DNS 변경 승인, 백업과 복구 검증 |
| FW01 | OPNsense 인벤토리와 관측 후보. 실제 정책과 관리 접속 경로 미확인. 관리자 변경 | 정책 변경 승인, 백업 및 관리 경로 복구 검증 |

## WEB01

사용자 HTTPS 종단과 Nginx, UI·정적 자산이 대상이다. 기준 `dev`의 [WEB CI](../../.github/workflows/web-ci.yml)는 PR·push에서 변경 경로를 판정해 UI·APP HTTP 계약, 이미지와 Compose를 검증한다. 워크플로에는 `workflow_dispatch`로 `dev` 또는 `main`을 선택하고, 해당 실행의 검증이 성공하면 이미지를 GHCR에 올려 Digest를 기록하는 작업이 구현돼 있다.

수동 실행에는 워크플로 파일이 기본 브랜치에 있어야 한다. 기준일에 기본 브랜치 `main`에는 `.github/workflows/web-ci.yml`이 없고, GitHub Actions 조회에서도 WEB 수동 이미지 발행 실행 이력이 확인되지 않았다. 수동 발행 절차는 워크플로가 `main`에 반영된 후 사용할 수 있다. WEB01 적용에는 별도 승인과 HTTPS 라우팅·내부 APP 계약 검증이 필요하다. [GitHub의 수동 실행 이벤트 요건](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch).

기존 기록에는 HTTPS 리디렉션과 Nginx 시연 경로, 조사 시점의 Docker 명령 부재가 있다. WEB 컨테이너나 자동 Pull의 실제 운영 적용은 확인되지 않았다. 변경 전 Nginx 설정과 정상 이미지가 있다면 그 Digest를 보존한다. 변경 후 TLS·경로·검색·QA·세션과 APP 오류 시 UI 응답을 확인한다. 실패하면 두 버전의 계약을 대조하고 이전 이미지 및 Nginx 설정을 복원한다. [WEB 배포 준비](../../infra/web/README.md) · [7대 서버 관측](../server-boundaries.md).

```mermaid
flowchart LR
    PR["WEB 변경 PR · dev 기준"] --> CI["UI·APP 계약 / 이미지 검사"]
    Request["WEB 이미지 수동 발행 요청"] --> Main{"기본 브랜치 main에 web-ci.yml 존재?"}
    Main -->|"아니오 · 현재 상태"| Hold["수동 실행 불가 · 발행 실행 이력 없음"]
    Main -->|"예 · 반영 후"| Dispatch["dev 또는 main 선택 · workflow_dispatch"]
    Dispatch --> Verify["선택한 릴리스의 검증"]
    Verify -->|"성공"| GHCR["GHCR 발행 · Digest 기록"]
    Verify -->|"실패"| Stop["발행 중단"]
    GHCR -.-> Goal["개선 방향 · WEB01 승인 Pull"]
    Goal -.-> Smoke["HTTPS와 APP 종단 스모크"]
```

## APP01

RAG API 서비스와 그 이미지가 배포 대상이다. [APP CI](../../.github/workflows/app-ci.yml)와 [RAG CI](../../.github/workflows/rag-ci.yml)는 변경 범위에 맞춰 검증한다. `dev` push의 발행 대상 변경은 테스트된 GHCR SHA 태그와 Digest, 이미지 발행 증명을 남긴다. APP01의 systemd 서비스는 관리자 승인의 SHA·Digest, 발행 작업, 증명과 태그 일치, 데이터베이스 계약을 검사하고 Digest로 Pull한다. 검토된 설치 코드를 로컬에서 실행하는 방식은 내부 APP·DB 접근과 GitHub 발행 권한을 분리한다.

교체 전 기존 이미지와 상태를 저장하고 교체 후 OpenAPI·검색·QA 응답을 확인한다. 인증 모드에 따라 익명 요청의 기대 상태가 바뀐다. `/health`는 프로세스 생존 신호다. 12월 2일 현장 조사에서 기존 이미지의 `/health` 404가 기록됐고 후속 소스에 엔드포인트가 추가됐다. 12월 4일 보류 기록에서는 APP01·DB01 타이머가 중지 상태였다. 12월 8일 소스 고정 APP·PIPE 이미지는 격리 DB v2.2/v2.3에서 LOCAL 세션, 접수·게시, 검색·QA, 로그아웃을 통과했다. 최신판의 APP01 배포, 이후 타이머 상태, JWT와 감사 적재의 현장 검증은 별도 증빙이 필요하다. [APP Pull 절차](../../infra/app/README.md) · [GitHub PR #48 — infra: APP01 승인 기반 GHCR Pull 배포 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/48) · [GitHub PR #81 — [Infra] RAG API /health 기동 확인 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/81).

```mermaid
flowchart LR
    Merge["dev 변경과 RAG 검사 성공"] --> Publish["이미지 발행·증명"]
    Publish --> Approval["운영자가 SHA·Digest 승인"]
    Approval --> Pull["APP01 로컬 Pull"]
    Pull --> Contract["DB 계약 확인"]
    Contract --> Smoke["교체와 스모크"]
    Smoke --> History["성공 또는 이전 이미지 복구 이력"]
```

## PIPE01

한 이미지에서 문서 접수 API와 Worker를 별도 프로세스로 실행한다. Intake는 접수와 상태 조회·SSE를 담당하고 Worker는 객체 원본을 읽어 DB의 작업을 처리하고 결과를 게시한다. [Pipeline CI](../../.github/workflows/pipeline-ci.yml)는 변경 경로에 따라 입구·재조정·패키지 경계, 이미지를 빌드하고 두 진입점의 Compose 구성을 검사한다. 이 워크플로에는 GHCR 발행 작업과 서버 CD가 없다. APP·PIPE 소스 고정 이미지의 격리 시험과 현장 컨테이너·워커 기동은 별도로 확인한다.

자동화 후보의 승인 기준은 DB 큐 계약, 권한, 객체 버전 보존, 신규 접수·작업 선점 처리 방안이다. 배포 후 승인된 테스트 데이터의 접수→처리→게시, 중복 차단, 실패 재시도 및 상태 조회를 확인한다. 실패 시 작업 상태를 대조하고 DB와 호환되는 이전 이미지로 복원한다. [PIPE01 실행 후보](../../infra/pipeline/README.md) · [GitHub PR #116 — fix(app, pipe): validate the v2.3 schema and persist intake warnings](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/116).

```mermaid
flowchart LR
    PR["PIPE·공유 계약 변경"] --> Test["Intake·Worker 검사"]
    Test --> Build["이미지·Compose 빌드 검증"]
    Build -.-> Publish["개선 방향 · 발행 및 승인 Pull"]
    Publish -.-> Gate["큐·객체 사전 검사"]
    Gate -.-> Smoke["접수부터 게시까지 확인"]
```

## DB01

PostgreSQL 팀 개발 DB의 버전 마이그레이션이 Pull 대상이다. [Database CI](../../.github/workflows/database-ci.yml)는 PR과 `dev` push를 분류한다. DB 변경이면 마이그레이션 계획을 `--rehearsal`로 검사하고 격리 검증을 수행한다. 필수 검사 `Verify versioned DB migrations`는 CI 검증 결과를 기록한다.

[Database CD](../../.github/workflows/database-cd.yml)는 보호된 `dev`의 유효한 push에서 `infra/database/migrations/v2.1/`의 추가 버전과 순서를 확인한다. [변경 계획 검사기](../../infra/database/tests/check_migration_plan.py)가 격리 리허설 전에 [릴리스 정책](../../infra/database/release_policy.py)을 적용한다. 현재 v2.2(`20261202_01`)와 v2.3(`20261203_01`)은 이 단계에서 차단된다. 정책을 통과한 신규 버전은 CD 리허설까지 성공해야 릴리스 적격으로 기록된다. 정책 차단 시 CD 리허설과 적격 판정을 진행하지 않으며 DB01 데이터베이스는 변경되지 않는다.

DB01의 로컬 Pull 서비스는 별도로 활성화와 대상 DB 식별, 복구 보류, 로컬 릴리스 정책, 보호 규칙과 병합 PR의 독립 승인, 같은 마이그레이션 SHA의 Database CI·CD 성공, APP01·PIPE01 서비스 검사 구성을 확인한다. 검증 실패나 복구 보류 시 적용을 중단한다. 운영 DB는 대상·백업·복구를 DBA가 승인한 별도 작업이다.

12월 8일 기록에서는 팀 개발 DB가 PostgreSQL 17.12의 v2.1이며 버전 이력은 비어 있다. 같은 환경의 격리 복원본은 원본 소유권 상태에서 사전 조건에 막혔다. 격리본의 필요한 소유권을 조정한 후 v2.2→v2.3 적용, 이력과 `warnings` 계약, 백업 재복원 검증을 통과했다. 이 격리 검증은 CD 정책 통과나 DB01 적용 영수증과 별도로 기록한다. 타이머의 현재 동작과 운영 DB·서비스 설정은 적용 영수증 및 현장 증빙으로 확인한다. [DB CI/CD 상세](../../infra/database/db-cicd.md) · [GitHub PR #83 — infra(db): 버전별 마이그레이션 CI 및 개발 DB 배포 구성](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/83) · [GitHub PR #115 — infra(db): review staged team development v2.2 and v2.3 migrations](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/115).

```mermaid
flowchart LR
    CIInput["PR · dev push"] --> CI["Database CI · 범위 판정 / DB 변경 격리 검증"]
    CI --> Check["필수 검사 결과 기록"]
    CDInput["보호 dev push · 추가 버전 SQL"] --> Plan["Database CD · 마이그레이션 경로와 순서 검사"]
    Plan --> Policy{"릴리스 정책 통과?"}
    Policy -->|"아니오 · 현재 v2.2·v2.3"| CDHold["적격 판정 없음 · DB01 변경 없음"]
    Policy -->|"예"| Rehearse["Database CD 격리 리허설"]
    Rehearse -->|"성공"| Eligible["릴리스 적격 기록"]
    Rehearse -->|"실패"| CDHold
    Check --> Pull["DB01 로컬 Pull 검증"]
    Eligible --> Pull
    Pull --> Allow{"활성화·대상·복구 보류·정책·독립 승인·동일 SHA CI/CD·서비스 검사 충족?"}
    Allow -->|"예"| Apply["백업·격리 복원 후 DB01 트랜잭션 적용"]
    Allow -->|"아니오"| Hold["로컬 보류 · DB01 변경 없음"]
    Apply --> Audit["이력과 서비스 계약 확인"]
```

## MON01

Prometheus, Grafana, Blackbox, Alertmanager, 설치된 exporter·PKI 현황이 대상이다. [Monitoring CI](../../.github/workflows/monitoring-ci.yml)는 설정·Compose·경보를 검증한다. [MON01 수동 CD](../../.github/workflows/monitoring-cd.yml)는 Hosted에서 최초 설치 구성을 검사한 뒤 `main`일 때만 MON01 라벨 Runner에서 배포한다. 사이트별 설정이 이미 존재하면 최초 설치 경로는 중단한다. 기존 MON01 스택·Runner와 중앙 서비스 응답이 관측됐다. 반복 갱신 워크플로의 검증 및 실행 가능 상태는 별도 확인이 필요하다.

승인된 운영자가 런타임과 사이트 설정을 검토한 뒤 장비 로컬에서 검증하면 별도의 인바운드 배포 경로를 줄일 수 있다. 변경 전 사이트 설정·이전 런타임·이미지·경보·볼륨을 보존하고 변경 후 중앙 서비스, 승인한 프로브·스크레이프, 경보 수신과 해제를 확인한다. 실패 시 이전 런타임과 이미지를 같은 영속 데이터에 다시 연결한다. [MON01 운영 문서](../../infra/monitoring/README.md).

```mermaid
flowchart LR
    Manual["main 수동 실행"] --> Hosted["Hosted 설정 검증"]
    Hosted --> Site{"기존 site.json 존재?"}
    Site -->|아니오| Runner["MON01 Runner 최초 배포"]
    Site -->|예| Stop["최초 설치 워크플로 중단"]
    Runner --> Smoke["중앙 서비스 4종 점검"]
    Stop -.-> Goal["개선 방향 · 사이트 보존 갱신"]
```

## DC01

AD·DNS와 내부 인증 의존성을 담당한다. 앱 파이프라인과 별도로 관리자가 레코드, 도메인 정책, 인증·신뢰 설정을 관리한다. MON01에서 보인 DNS·LDAP 응답과 Windows 지표는 연결 증빙이다. 실제 LDAP 바인드, LDAPS, 그룹·부서 매핑, 사용자 종단 인증은 각각 승인된 테스트로 확인한다. LOCAL 인증과 AD 연계는 환경이 선택한 인증 방식에 따라 검증한다.

승인 시 변경 범위와 가용한 백업, 복구 책임자와 별도 관리 접속 경로를 검토한다. 변경 후 DNS A/SRV와 클라이언트 조회, 인증·그룹 매핑, 인증서 정책을 확인한다. 실패하면 영향 범위에 맞춰 이전 DNS·정책 또는 승인된 AD 복구 절차를 적용한다. [DNS 운영](../../infra/dns/README.md) · [PKI 운영](../../infra/pki/README.md).

```mermaid
flowchart LR
    Req["AD·DNS 변경 요청"] --> Review["관리자 승인과 백업"]
    Review --> Change["유지보수 창에서 직접 변경"]
    Change --> Check{"DNS와 실제 인증 검증?"}
    Check -->|성공| Log["설정 이력 기록"]
    Check -->|실패| Restore["승인된 설정·AD 복구"]
```

## FW01

OPNsense의 정책, 라우팅 및 VPN을 관리자 작업으로 관리한다. GitHub Actions는 FW01 설정을 배포하지 않는다. 기존 기록에는 인벤토리와 선택 SNMP 구성 후보가 있으며 실제 활성 규칙과 적용·복구 영수증은 운영자 확인 대상이다. 잘못된 변경으로 도메인·백엔드 연결과 관리 접속을 동시에 잃을 수 있어 다른 서비스 배포와 별도로 승인한다.

변경 전에 설정 백업, 콘솔 또는 독립 관리 접속, 허용되어야 할 흐름과 차단되어야 할 흐름을 확인한다. 변경 후 두 방향 검증과 관리 접속·라우팅·VPN·기존 연결을 확인한다. 관리 접근이 끊기면 확인된 콘솔에서 이전 설정을 복원하고 같은 점검을 반복한다. 같은 서브넷 트래픽의 호스트 방화벽과 서비스 ACL도 별도로 검증한다. [7대 서버 경계 및 관측](../server-boundaries.md).

```mermaid
flowchart LR
    Req["FW 정책 변경 요청"] --> Review["관리자 승인·설정 백업·콘솔 확인"]
    Review --> Change["유지보수 창에서 직접 변경"]
    Change --> Test{"허용·차단과 관리 경로 확인?"}
    Test -->|성공| Log["정책 버전·검증 기록"]
    Test -->|실패| Undo["독립 콘솔에서 이전 설정 복원"]
```
