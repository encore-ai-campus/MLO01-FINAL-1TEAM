# 배포 실패 및 롤백 정책

배포 시작 전에 복구 책임자, 이전 정상 이미지·설정·스키마, 승인된 사용자 검사, 중단 기준을 지정한다. 장애 발생 시 대상 환경과 변경된 리소스를 먼저 식별한다. 아래에서 APP·DB의 구현된 자동 처리와 그 외 서버의 운영 대응을 구분한다.

```mermaid
flowchart TD
    Start["승인된 SHA·Digest·설정 · 이전 상태 기록"] --> Pre{"사전 검사 통과?"}
    Pre -->|아니오| Hold["현행 상태 유지 · 후속 배포 보류"]
    Pre -->|예| Deploy["대상만 적용"]
    Deploy --> Check{"상태·계약·서비스 스모크 통과?"}
    Check -->|예| Success["배포 영수증과 MON 관측 기록"]
    Check -->|실패 또는 불명| Freeze["후속 중단 · 상태와 이력 보존"]
    Freeze --> Recovery["대상별 롤백 또는 전진 수정 판단"]
    Recovery --> Verify{"복구와 데이터 검증 완료?"}
    Verify -->|아니오| Esc["보류 유지 · 담당자 호출"]
    Verify -->|예| Log["실패·복구 기록 · 승인 후 재개 판단"]
```

## WEB01

사전 점검에서 현재 기록된 Nginx 설정과 UI 릴리스, APP API 호환 여부를 확인한다. 이미지가 적용된 환경에서는 이전 정상 Digest를 기록하고, 기존 방식으로 서비스하는 환경에서는 배포한 UI 파일과 설정의 이전 버전을 보존한다. 실패 시 이전 UI 또는 호환 Digest와 Nginx 설정을 복원한다. 구성 문법을 먼저 검증하고 승인된 방식으로 다시 읽힌 뒤 HTTPS·검색·QA·세션·APP 연결을 실제 사용자 경로에서 확인한다. [WEB 실행 및 전환](../../infra/web/README.md) · [Nginx 구성](../../infra/reverse-proxy/README.md).

## APP01

현재 Pull 도구는 승인 SHA·Digest와 CI 발행 작업·증명 일치, DB 계약을 검증한다. 교체 전 이전 정상 이미지를 로컬에 보존한다. Smoke Test가 실패하면 이전 이미지로 교체해 동일한 검사를 수행한다. 배포 중 중단이 있었다면 저장된 진행 상태를 먼저 복구한다. 실패 Digest는 기록해 자동 재적용을 막는다. 롤백 재검증이 실패하면 진행 기록을 유지하고 담당자가 환경과 현재 이미지를 확인한다. [APP Pull 도구와 이력](../../infra/app/README.md) · [구현](../../infra/app/pull-deploy.py).

```mermaid
flowchart TD
    Start["APP01 Pull 시작"] --> Pending{"미완료 교체 기록 있음?"}
    Pending -->|예| Undo["이전 정상 이미지 복원"]
    Pending -->|아니오| Trust{"승인·증명·태그·DB 계약 유효?"}
    Trust -->|아니오| Skip["현행 이미지 유지"]
    Trust -->|예| Failed{"이전 실패 또는 현재 Digest?"}
    Failed -->|예| Skip
    Failed -->|아니오| Apply["기존 이미지와 진행 상태 저장 · 교체"]
    Apply --> Smoke{"APP Smoke Test 통과?"}
    Smoke -->|예| Accept["성공 이력 기록"]
    Smoke -->|아니오| Undo
    Undo --> Verify{"이전 이미지 재검증 통과?"}
    Verify -->|예| Reject["복구·실패 Digest 이력 유지"]
    Verify -->|아니오| Retain["미완료 기록 유지 · 운영자 확인"]
```

DB 계약이 바뀌는 배포에서는 이전 APP 이미지와 현재 DB의 호환성을 복구 전 확인한다. 재시도 시 기존 타이머·승인·실패 이력의 동시 변경을 피하고, 복구 근거와 재승인 후 저장소 운영 절차를 적용한다.

## PIPE01

아래 작업 보호는 운영 절차 후보다. 승인 전에 신규 접수의 보류 방법, Worker 신규 선점 정지, 진행 중 작업의 종료 또는 안전한 재시도, 접수·큐·버전별 객체의 대조 방법을 검증한다. 작업 처리 중에는 오케스트레이터가 컨테이너 중지와 재시작만으로 작업 결과를 추정할 수 없다.

```mermaid
flowchart TD
    Begin["변경 또는 장애 인지"] --> Pause["신규 접수 보류 · Worker 신규 선점 정지"]
    Pause --> Drain{"진행 중 작업 종료 또는 안전한 재시도 확인?"}
    Drain -->|아니오| Hold["교체 보류 · 큐·객체·게시 상태 보존"]
    Drain -->|예| Verify["큐 상태·객체 버전·게시 결과 대조"]
    Verify --> Restore["DB와 호환되는 이전 Intake·Worker 이미지"]
    Restore --> Smoke{"접수·처리·게시·중복 차단 확인?"}
    Smoke -->|예| Resume["작업 재개 후 적체와 재시도 관찰"]
    Smoke -->|아니오| Hold
```

작업 키, 처리 중 상태, 재시도 가능 여부와 게시 결과를 확인한다. 큐 행이나 객체를 무조건 삭제하거나 전체 재처리를 시작하면 중복 게시나 데이터 손실이 생길 수 있다. 확인된 작업만 정책에 따라 재시도한다. DB·버킷 상태와 서비스 역할, 배포 전 진행 작업과 복구 후 적체를 기록한다. [PIPE 서비스와 검증](../../infra/pipeline/README.md).

## DB01

- **사전 조건.** 대상 DB와 스키마·마이그레이션 이력, 기존 서비스와 신규 SQL의 호환성, DBA·운영 승인, 서비스 쓰기 보류 능력을 확인한다. 적용 직전 논리 백업과 SHA-256을 보관한다. 같은 버전의 격리 PostgreSQL에 복원해 스키마, 소유권, ACL, 기존 행과 실제 적용할 SQL을 확인한다.
- **커밋 전 실패.** 자동 적용 범위의 SQL·검증·이력은 한 트랜잭션에 있다. 롤백과 기존 행·스키마를 확인한다. 적용 이력이나 역할에 불일치가 있다면 복구 표식과 후속 보류를 유지한다.
- **커밋 후 실패 또는 커밋 응답 유실.** 적용 버전, 파일 해시, 스키마와 행, 서비스 검사를 대조해 실제 커밋 여부를 판정한다. 확인 전 자동 재시도와 다음 서버 배포를 보류한다.
- **전진 수정과 백업 복구.** 커밋한 스키마가 데이터를 보존하고 서비스 호환성을 회복할 수 있으면 검토된 새 마이그레이션으로 수정한다. 스키마·데이터 훼손 또는 가용성 문제로 복원이 필요하면 백업을 격리 복원하고, 백업 이후의 신규·변경 데이터를 식별·보존한 뒤 연결 전환을 DBA가 승인한다. 이미 적용한 SQL 파일이나 이력을 고쳐서 재실행하지 않는다.
- **PITR.** PostgreSQL의 시점 복구에는 검증된 베이스 백업, 연속 WAL 보관·복구, 보존 기간, 지정 시점 복구 리허설이 필요하다. 여기서 확인한 절차는 논리 백업·격리 복원과 트랜잭션 검증이다. DB01의 PITR 구성·운영 리허설은 확인되지 않았다. [DB CI/CD 상세](../../infra/database/db-cicd.md) · [전환·복구 절차](../../infra/database/README.md) · [v2.3 검토](../../infra/database/migrations/v2.3-release-review.md).

```mermaid
flowchart TD
    Backup["백업 체크섬·격리 복원·계약 검증"] --> Tx["DB 마이그레이션 트랜잭션"]
    Tx --> State{"실제 커밋 상태"}
    State -->|미커밋 확인| Undo["롤백과 기존 행·이력 검증"]
    State -->|확인 불가| Hold["복구 표식 유지 · 쓰기·후속 배포 보류"]
    State -->|커밋 확인| Check{"스키마·서비스 확인 통과?"}
    Hold --> Inspect["이력·해시·객체·행을 읽기 전용 대조"]
    Inspect --> State
    Check -->|예| Done["서비스 재개 승인 및 영수증 기록"]
    Check -->|아니오| Pick{"데이터 보존 상태에서 전진 수정 가능?"}
    Pick -->|예| Forward["검토·리허설한 신규 버전 적용"]
    Pick -->|아니오| Restore["격리 복원 · 백업 이후 데이터 보존 · 전환 승인"]
    Forward --> Check
    Restore --> Check
    Undo --> Done
```

## MON01, DC01, FW01

| 서버 | 보존할 상태 | 복구와 검증 |
| --- | --- | --- |
| MON01 | 사이트별 타깃과 경보·마스킹·수신자 정책, 이전 런타임/이미지, 데이터 볼륨 | 승인된 이전 런타임과 Grafana 프로비저닝을 복원한다. Prometheus·Grafana·Blackbox·Alertmanager, 대상 스크레이프, 경보 수신·해제를 확인한다. 기존 영속 볼륨은 보존한다. |
| DC01 | 변경 전 DNS/AD 구성·AD 복구 가능한 백업, 정책·감사 이력, 독립 관리 경로 | 운영자가 지원되는 AD 복구 절차를 사용한다. DNS A/SRV, 클라이언트 조회와 인증, 필요한 경우 인증서·그룹 매핑을 검증한다. |
| FW01 | 승인 전 설정 내보내기, 현재 정책과 라우팅, 관리/VPN 경로, 독립 콘솔 | 승인된 콘솔에서 이전 설정을 복원하고 관리 접속, VPN·라우팅과 허용·차단, 내부 DNS·TLS·앱 종단을 재검증한다. |

[MON01 롤백 상세](../../infra/monitoring/README.md) · [DNS 운영](../../infra/dns/README.md) · [PKI 운영](../../infra/pki/README.md).

## Git Revert와 서버 릴리스 롤백

```mermaid
flowchart LR
    Fault["문제가 확인된 릴리스"] --> Git["Git Revert PR · 보호 브랜치 검토"]
    Git --> Build["새 SHA로 CI·빌드·발행"]
    Build --> Review["새 릴리스 승인과 배포"]
    Fault --> Server["서버의 이전 정상 Digest·설정 확인"]
    Server --> Contract["현재 스키마·권한·작업과 호환성 확인"]
    Contract --> Restore["승인된 릴리스 복구와 종단 확인"]
    Review --> History["소스와 현장 영수증 연결"]
    Restore --> History
```

서비스를 신속히 복귀시킬 수 있고 계약이 호환되면 이전 릴리스를 재배포한다. 향후 빌드에서 문제가 재유입되지 않도록 Revert 또는 수정 PR을 연결한다. DB 마이그레이션의 커밋 이후 판단과 데이터 보존 절차는 서버 이미지 복구와 함께 별도로 확인한다.
