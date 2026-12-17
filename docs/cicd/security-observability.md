# CI/CD 보안, 승인 및 배포 추적

## 승인과 실행 권한

| 범위 | 확인할 승인 및 보호 |
| --- | --- |
| PR과 보호 브랜치 | 다른 팀원 최소 1명의 독립 리뷰, 활성 보호 규칙과 요구 검사 결과, 마지막 HEAD의 변경 재검토를 확인한다. `dev`는 통합, `main`은 검토된 안정화 브랜치다. 병합 권한과 서버 적용 권한은 각각 확인한다. |
| 팀 개발 환경 일반 변경 | 현재 APP01은 승인된 SHA·Digest가 필요하다. DB01은 별도의 활성화·대상·지원 버전 정책이 있다. 앞으로 보호 브랜치 머지를 승인 근거로 사용할 범위와 재개 조건을 합의한다. |
| 운영 또는 고위험 변경 | 운영 환경, 비가역 DB 변경, 인증·DNS·방화벽 변경은 담당자의 별도 승인과 유지보수 창, 백업에서 복구 검증까지를 기록한다. |
| 보류·재개 | 검사, 증명·Digest, 승인 범위, 지원 스키마, 현장 영수증 중 하나가 불명확하면 영향받는 적용을 멈춘다. 담당자가 현재 상태와 복구 결과, 재시도 조건을 확인해 재개를 승인한다. |

2026-12-08 KST에 확인한 `dev` 규칙에는 브랜치 삭제 및 비 fast-forward 변경 제한, PR 승인 1명, 새 push 시 기존 승인 해제, GitHub Actions의 `Verify versioned DB migrations` 필수 검사가 있었다. 같은 시점에 GitHub API는 `main`을 보호되지 않은 브랜치로 반환했다. `main` 통합 검토 절차는 협업 규정에 따르며 실제 규칙 적용은 관리자 확인 항목이다.

[저장소 협업 규정](../../CONTRIBUTING.md) · [DB 보호 규칙과 승인 요건](../../infra/database/db-cicd.md) · [GitHub PR #107 — ci: run required database verification for every PR](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/107).

### GitHub Actions와 신뢰 경계

- 일반 CI는 기본 읽기 권한을 사용한다. 빌드·발행 중 필요한 작업에만 패키지 쓰기, attestation 쓰기와 OIDC 발급 권한을 준다. 배포·발행 입력은 보호된 참조와 검토된 실행에 연결한다. 외부 PR의 코드, 아티팩트, 사용자 입력을 내부 호스트에서 실행하지 않는다. [RAG 이미지 발행 권한](../../.github/workflows/rag-ci.yml) · [WEB 이미지 발행 권한](../../.github/workflows/web-ci.yml).
- SHA로 소스를, 레지스트리 Digest로 실제 이미지를 식별한다. 변경 가능한 태그는 조회에 사용하고 APP01은 승인, SHA 태그, Digest, 발행 작업, 저장소·워크플로·ref의 증명을 함께 확인한다. WEB·PIPE에 확대할 때 동일 수준의 검증 정책을 후속 설계에서 확정한다.
- DB01은 고정된 보호 브랜치의 SQL 객체만 가져오고 설치된 로컬 도구를 실행한다. 운영 인프라에 접근할 수 있는 Runner를 공개 PR 검증에 할당하지 않는다. MON01 Runner는 `main` 수동 워크플로의 레이블뿐 아니라 허용 저장소·워크플로, Runner 그룹과 호스트 계정·Docker 권한을 확인한다. 라벨은 작업 라우팅에 사용한다.
- APP·PIPE·DB·MON의 서비스 계정과 권한을 역할별로 분리한다. 검증·배포의 레지스트리 및 API 읽기 자격증명, 서버 로컬 설정과 비밀 파일은 해당 호스트 내부에서 관리한다. 공개 문서·액션 로그·배포 영수증에 비밀값, 실제 계정 정보, 민감한 DB 덤프·접속 경로를 포함하지 않는다.
- APP과 DB는 호스트 실행을 직렬화하며, DB 적용은 PostgreSQL 잠금도 사용한다. RAG 발행과 MON 수동 배포에는 워크플로의 동시 실행 제어가 있다. 7대 서버 공통 오케스트레이션과 환경별 직렬화는 설계 항목이다. 담당자가 승인한 조건을 충족하지 못하면 로컬 보류를 유지한다.

### Linux 서버 관리 계정과 sudo

운영 관리자 승인 후 SSH에 이미 사용하는 관리 계정의 현재 sudo 권한과 CI/CD 사용 여부를 확인한다. CI/CD 러너나 배포 서비스가 사용하는 계정은 적용 대상에서 제외한다. 기존 관리자 SSH 세션을 유지한 채 `/etc/sudoers`와 `/etc/sudoers.d/`를 root 전용 경로에 백업한다.

승인된 관리 계정 한 개를 `/etc/sudoers.d/99-upmutok-admin-nopasswd`에서 지정한다. 해당 계정의 기존 전체 sudo 권한에 `ALL=(ALL:ALL) NOPASSWD: ALL`을 적용하고 파일의 소유권과 모드를 `root:root`, `0440`으로 설정한다. `visudo -c`가 성공하면 관리자 PC의 새 SSH 세션에서 `sudo -k`에 이어 `sudo -n id -u`가 `0`을 반환하는지 확인한다. 적용 전후의 배포 서비스·타이머·컨테이너와 해당 호스트의 상태 점검 결과를 대조한다.

검증이 실패하면 유지 중인 관리자 세션에서 이번 작업으로 추가한 파일만 제거한다. 전체 `visudo -c`를 다시 실행하고 새 SSH 세션에서 기존 sudo 정책과 서비스 상태를 확인한다. 백업 위치와 복구 결과는 승인된 내부 업무 기록에 남긴다.

2026-12-13 KST에 PIPE01·APP01·DB01·WEB01에서 파일 소유권과 모드, `visudo -c`, SSH 재접속 후 비대화형 sudo를 확인했다. 조회한 서비스 및 배포 상태는 적용 전후에 일치했다. MON01은 기존 SSH 계정이 활성 CI/CD 러너와 공유되어 적용을 보류했다.

## 배포 상태와 검증 증빙

| 기록 | 의미와 확인 위치 |
| --- | --- |
| CI 결과 | GitHub Actions에서 PR HEAD SHA, 필수 작업명, 성공·실패·건너뜀과 분류 결과를 확인한다. 문서 전용 변경에서 적용 관련 작업의 건너뜀은 릴리스 발행이나 배포 영수증으로 집계하지 않는다. |
| 이미지 발행 | GitHub Actions 발행 요약, GHCR Digest, 소스 SHA, 발행 증명과 실행 링크를 남긴다. |
| 서버 적용 | 환경·서버, 적용일, 실행자, 승인 근거, 이전과 현재 SHA·Digest 또는 구성 버전, 실제 실행 결과를 기록한다. APP01 로컬 상태·이력과 DB01 systemd journal이 증빙 원천이다. |
| DB 이력 | `db_release.migration_history`의 버전·파일·해시·커밋·시간과 배포 journal을 대조한다. 적용 거부, 실행 실패, 복구 필요와 복구 완료를 별도 상태로 기록한다. |
| Health 및 Smoke Test | APP `/health`는 생존 여부다. OpenAPI·인증/검색/QA 스모크, PIPE 접수→큐→게시, WEB 사용자 화면의 주요 기능, DB 데이터와 권한, MON 프로브·경보를 각각 확인한다. |
| 추적성 | GitHub는 기술 문서·리뷰·빌드, Plane은 승인·검증·후속 작업, 서버는 실제 적용 상태를 보관한다. 팀 자료에는 서로 연결할 수 있는 SHA·Digest 또는 구성 식별자와 링크를 남긴다. |

성공·실패·차단·롤백 알림에는 환경과 서버, 배포 결과, 릴리스 식별자, 후속 승인 상태, 접근이 허용된 증빙 링크를 기록한다. 실패한 첫 점검과 복구 후 점검을 둘 다 보존한다.

## MON01과 Discord의 관측 범위

MON01은 기존 Prometheus 스크레이프, Blackbox 점검, Grafana 대시보드와 Alertmanager 경보를 운용한다. `up`은 스크레이프 성공, `probe_success`는 대상 프로브 성공이다. APP01의 로컬 `/health` 대상은 승인된 경로·TLS를 갖춰야 한다. 기존 WEB 경유 OpenAPI 점검은 APP의 웹 경로 도달성을 보여준다. DB01 상태 지표, DB 배포 Discord 전송은 구현 및 운영 옵션이다. 해당 exporter 설정, 수신 승인과 운영 알림 영수증은 환경별로 확인한다. [MON 현황·경보](../../infra/monitoring/README.md) · [DB01 배포 상태 지표와 알림](../../infra/database/db-cicd.md).

`dev`의 Discord 워크플로는 PR 생성, 리뷰 준비·요청, 담당자 배정, 리뷰 제출과 병합 같은 협업 이벤트를 전송한다. `main`에는 일반 PR 댓글 알림 워크플로가 두 개 있다. 두 흐름의 실제 수신 및 중복 여부는 실행 이력에서 확인한다. 이 알림의 이벤트는 서버의 배포 결과와 다르다. 7대 서버 공통의 배포 결과·롤백 알림은 후속 설계 항목이다. [dev PR 알림](../../.github/workflows/discord-notify.yml) · [main의 일반 PR 댓글 알림](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/0a5ab26b4b3efb74409d85de298cf555bb0ac0fd/.github/workflows/discord-comment-notify.yml) · [main의 기존 PR 댓글 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/0a5ab26b4b3efb74409d85de298cf555bb0ac0fd/.github/workflows/discord-pr-comment.yml).

```mermaid
flowchart LR
    GH["GitHub PR·Actions·발행 결과"] -->|"PR 협업 이벤트"| Discord["Discord"]
    GH -->|"PR·SHA·검사 링크"| Plane["Plane · 승인·검증 이력"]
    Host["대상 서버 · SHA·Digest·스키마·배포 로그"] -->|"담당자가 접근 제한 증빙 연결"| Plane
    Host -->|"승인된 프로브와 지표"| MON["MON01 · Prometheus / Grafana"]
    MON --> AM["Alertmanager"]
    AM -->|"수신기가 구성된 환경"| Discord
    Host -.->|"개선 방향 · 공통 배포 및 롤백 영수증"| Discord
```

```mermaid
flowchart TD
    CI["검사 결과 · 정확한 SHA"] --> Publish["이미지 발행 또는 SQL 릴리스 적격"]
    Publish --> Server["대상 서버의 실행·스모크·복구 결과"]
    Server --> Outcome{"관측과 실제 이력이 일치?"}
    Outcome -->|예| Evidence["영수증과 Plane 링크 기록"]
    Outcome -->|아니오| Pending["보류 · 실제 버전과 이력 대조"]
    Evidence -.-> Notify["개선 방향 · 배포 결과 알림과 이력 링크"]
    Pending -.-> Notify
```

### 운영 인수인계 기록 항목

| 필드 | 기록 내용 |
| --- | --- |
| 환경 / 대상 / 작업 | 팀 개발 또는 운영, 서버 및 서비스, 관련 Plane 업무와 승인자 |
| 원천 / 적용 | PR 번호·제목·URL, 검증 커밋 SHA, 발행 런과 Digest, 실제 적용 SHA 또는 구성 버전 |
| 계약 / 확인 | 전후 스키마와 작업 상태, 사전 검사, 스모크, 종단 및 MON 상태, 확인 시각 |
| 실패 / 복구 | 차단된 후속 단계, 복구 결정과 이전 릴리스, 롤백·복구 검증 및 재개 승인 |

[GitHub PR #90 — ci: 변경 경로에 따라 APP·RAG 검증과 이미지 발행 분리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/90) · [GitHub PR #121 — [통합 후보] 업무톡 LOCAL 인증·문서 범위 QA·계정관리 화면 연동](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/121).
