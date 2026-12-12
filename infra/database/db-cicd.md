# Database CI/CD

## 변경 PR

1. `infra/database/migrations/v2.1/YYYYMMDD_NN_설명.sql`에 새 UTF-8/LF SQL을 추가한다. 파일명의 설명은 영문 소문자, 숫자, 밑줄만 사용하고, 버전은 기존 마지막 버전보다 커야 한다. 날짜와 순번이 겹치면 병합 전에 새 순번을 정한다.
2. SQL은 기존 행의 값과 개수를 보존하는 확장 변경으로 작성한다. 기존 열 삭제·이름 변경, 데이터 보정, `CREATE INDEX CONCURRENTLY`, 트랜잭션 제어, psql 메타 명령, 비트랜잭션 부작용, 클러스터 설정과 역할 변경에는 별도 DBA 작업을 사용한다. 검증 SQL과 함께 `infra/database/tests/contracts/YYYYMMDD_NN.sh`에 백엔드 접수와 실제 워커 게시를 검증하는 통합 테스트를 추가한다. 테스트는 격리 컨테이너 이름과 DB 이름을 인수로 받고 각각의 서비스 계정으로 동작해야 한다. 권한에 맞는 처리가 성공하고 직접 접근과 잘못된 아카이브 증빙이 거부되는지 확인한다.
3. PR 본문에 정확한 Plane 업무 키와 `<!-- plane-database-actions -->`를 적는다. Database CI는 GitHub-hosted runner의 PostgreSQL에서 기존 초기화·백엔드 검증과 신규 마이그레이션 리허설을 실행한다. 이미 병합한 파일은 수정·삭제·이름 변경 없이 새 버전으로 수정한다.

`db/init.sql`은 v2.1 시작 스키마다. 초기화, 1.12 전환, `20261126_01_review_reason.sql`은 기존 독립 절차로 관리한다. v2.1 자동화는 이 파일들을 실행하지 않는다. DB01의 기존 v2.1 개발 DB는 신규 이력의 버전 0이다. 새로운 테스트 DB는 v2.1 초기화 후 동일한 순서로 마이그레이션을 적용한다.

## 검증 시간과 배포 시간 구분

GitHub의 PostgreSQL 리허설은 폐기 가능한 호스팅 러너에서 수행한다. 서버가 꺼져 있어도 진행할 수 있다. DB01의 실제 변경에는 기존 보호 브랜치, 독립 승인, 저널, 서비스 검사 및 복구 절차를 그대로 적용한다. 격리 DB와 실서버 사이에서 백업, 승인, SQL 실행 결과를 공유하지 않는다.

### 변경 범위에 따른 검사

| 입력 | DB 검사 범위 |
| --- | --- |
| DB와 무관한 변경 | 변경 분류 및 필수 결과 확인 |
| PR과 `infra/**` push에서 버전 SQL·계약·전용 픽스처·파이프라인 등 지정한 입력만 변경 | 마이그레이션 계획, 설정·릴리스 정책, 격리 마이그레이션 전체 리허설 |
| 초기 스키마·권한·공유 설정·워크플로 변경, 미분류 DB 입력, DB 변경이 있는 `dev` push 또는 병합 대기열 | 위 검사와 v1.12 복원·v2.1 전환, 커밋이 고정된 백엔드 3개의 통합 시험 |

새 인프라 브랜치의 첫 push는 `origin/dev`와의 공통 조상으로 변경 범위와 계획을 함께 계산한다. 파일 이동은 기존 경로와 새 경로를 모두 검사한다. 같은 PR의 이전 실행은 새 커밋이 올라오면 취소한다. 필수 검사 `Verify versioned DB migrations`는 지정한 조합과 다른 누락, 실패, 취소 또는 예상 밖의 건너뛰기를 거부한다. 보호된 브랜치의 릴리스 증빙에는 PR의 검사 결과를 재사용하지 않는다.

### 격리 리허설

`bash infra/database/tests/rehearse-versioned.sh`는 고정된 이미지가 없을 때 한 번 내려받은 뒤 별도 컨테이너와 상태 디렉터리에서 두 검증을 동시에 실행한다. 하나는 v2.2의 소유권 및 로그인 매핑 거부 8건을 검사한다. 다른 하나는 순차 업그레이드, 권한, 데이터 보존, 재실행, 롤백과 복구 보류를 검사한다. 거부 증거는 해당 시도에서 새로 생성한 로그와 대조한다. 두 검증과 임시 컨테이너 정리까지 성공해야 통과한다. Actions 요약에서 이미지 준비, 각 작업과 전체 경과 시간을 비교할 수 있다. 병렬 작업 시간의 합은 실제 경과 시간을 초과할 수 있다.

메모리가 부족한 격리 환경에서는 `bash infra/database/tests/rehearse-versioned.sh --serial`로 두 검증을 순차 실행할 수 있다. 리허설은 개발 DB가 연결되지 않은 전용 Docker 테스트 환경에서 실행한다.

### 배포 전 검증 대기

- 발행기는 동일한 보호 `dev` 커밋의 Database CI와 Database CD push 실행을 매번 다시 읽고 실행 ID, 시도 번호 및 필수 작업 결과를 대조한다. 진행 중이면 15초 간격으로 최대 15분 동안 상태를 조회한다. 실행 자체가 조회되지 않으면 시작 후 60초까지만 기다린다.
- 실패, 건너뜀, 중복 결과, 커밋 불일치 또는 서명 오류가 확인되면 즉시 중단한다. 재검증이 생략된 커밋은 발행 대상이 될 수 없다. 매니페스트 발행과 서명 확인이 끝난 뒤 실행 승인을 요청한다. 서명 확인이 실패하면 증빙을 점검하고 새 요청으로 시작한다.
- 아래 명령은 GitHub CLI로 같은 커밋의 수동 매니페스트 발행, 실행 승인, 결과 영수증 서명 기록을 순서대로 읽는다. 성공한 첫 실행 3개의 작업 시간과 작업 사이의 간격을 표시한다. 사용한 실행 ID가 같은 릴리스에 속하는지는 별도로 대조한다. 이 도구는 승인이나 서버 상태를 판정하지 않는다.

```bash
python3 -m infra.release.db_timeline 48501144275 48501317122 48505274820
```

2026년 12월 10일 v2.3 사례에서 첫 작업 시작부터 마지막 작업 종료까지 1,767초가 걸렸다. GitHub 작업 수행은 120초, 작업 사이의 간격은 1,647초였다. 후자는 승인, 예약, 현장 작업 및 다른 대기 시간을 포함할 수 있다.

### DB01에서 확인할 시간

검토된 실행기를 별도로 설치한 뒤 실행한 배치부터 기존 비공개 백업 디렉터리의 `deploy.log`에 `DB_TIMING` 행이 추가된다. `elapsed_ms`는 해당 단계의 경과 시간이다. 백업과 체크섬, 격리 PostgreSQL 준비, 복원과 비교, 예행 SQL, 적용 SQL, 커밋 후 검증과 서비스 훅을 구분한다. 로그에는 실패한 단계의 시간도 남을 수 있다. 개별 단계의 성공 여부만으로 배포 완료를 판단할 수 없다. 기존 복구 표식, 이력 및 서명된 결과와 함께 확인한다. 백업이나 로그 원문은 외부에 올리지 않는다.

## 배포 정책과 상태

| 구분 | GitHub Actions | 실제 변경 권한 |
| --- | --- | --- |
| PR | Database CI의 `--rehearsal` 계획 검사와 GitHub-hosted 임시 DB 검증. 저장소 읽기 권한 | 없음 |
| `dev` 변경 | Database CD가 보호 브랜치 push의 추가 SQL과 릴리스 정책을 확인. 정책을 통과한 신규 버전은 격리 리허설 성공 후 릴리스 적격 기록. 문서만 변경되면 CD 검증을 건너뜀 | 관리자가 활성화한 로컬 서비스가 해당 SHA의 성공 작업을 조회한 뒤 `rag_v21_teamdev`에만 적용 |
| 운영 | 운영 배포 트리거 및 자격증명 없음 | DBA가 대상·SHA·백업·복구 책임자를 승인한 유지보수 창에서 수동 실행 |

Database CI 성공은 격리 검증 결과를 나타낸다. Database CD는 계획 검사에서 `release_policy.py`를 먼저 적용하므로 현재 v2.2·v2.3 후보는 CD 리허설과 릴리스 적격 판정 전에 보류된다. 이 경우 DB01은 변경되지 않는다. CD가 릴리스 적격을 기록한 버전도 DB01의 별도 Pull 검증을 통과해야 적용된다. 실제 결과는 DB01의 서비스 로그, `db_release.migration_history`의 버전·파일명·SHA-256·커밋·시각으로 확인한다. 로컬 Plane 브리지는 기존 업무의 GitHub 링크와 CI/CD 결과를 내부 댓글로 갱신한다. 운영 전환 완료는 실제 서버 증빙을 확인한 뒤 담당자가 업무 상태에 반영한다.

병합 SHA의 Database CI와 Database CD가 둘 다 성공해야 한다. Pull 서비스는 보호 규칙과 병합된 PR의 승인도 확인한다. `release_policy.py`는 접수·게시 권한과 변경 대상·아카이브 증빙 계약이 해결될 때까지 현재 v2.2/v2.3 후보 버전을 차단한다. 신규 배포에는 APP01과 PIPE01 양쪽의 동작을 확인할 수 있는 설치된 서비스 검사가 필요하다. DB01에서 `journalctl -u db-migrations.service`로 `migration_inventory`, `migration_blocked`, `migration_start`, `migration_success`, `migration_failed`와 복구 표식 상태를 조회한다. 인벤토리에 마지막 성공 시각과 미적용 버전이 포함된다. 이력에는 파일별 실행 시간(`duration_ms`)과 성공 결과도 남긴다. 실패 시도는 롤백되는 이력과 별도로 journal과 비공개 배포 로그에 기록한다.

공개 저장소에서 DB 접근이 가능한 GitHub self-hosted runner를 등록하지 않는다. DB CD는 외부 PR의 코드·아티팩트·이벤트나 GitHub Secrets를 DB01로 전달하지 않는다. DB01은 고정된 HTTPS 저장소와 GitHub API에 아웃바운드로 연결하고, 관리자가 설치한 코드가 Git 객체에서 SQL만 읽는다. `monitoring-cd.yml`의 MON01 self-hosted runner 구성도 공개 저장소 정책 검토 대상이다. 해당 runner의 등록 여부와 runner group 정책을 별도로 확인해 필요한 경우 비공개 배포 경계로 옮긴다. [GitHub Actions 보안 가이드](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)

## 활성화 승인 후 운영자 작업

- GitHub의 `dev`에 활성 ruleset을 적용한다. PR 승인 최소 1명, 승인 후 변경 재검토, 강제 push와 브랜치 삭제 금지, 필수 검사 `Verify versioned DB migrations`를 설정한다. 가능한 경우 검사를 GitHub Actions 앱으로 고정하고 bypass 권한을 제거한다. DB SQL·워크플로·설치 파일은 DBA 및 인프라 담당자가 검토한다. Pull 서비스는 필수 보호 규칙과 검증 job 결과를 확인한다.
- 기존 개발 DB가 v2.1 기준과 일치하는지 확인한다. 초기 배포 전 대상 DB의 세션·권한·전체 업무 데이터 규모와 백업 용량을 점검한다. 관리자가 `NOLOGIN`이며 멤버십이나 관리자 권한이 없는 `rag_db_migrator`와 대상 DB에서만 필요한 공개 스키마·객체 권한 및 소유권을 구성하고 검증한다. 운영 DB의 객체 소유권과 서비스 설정은 운영 승인 절차로 관리한다.
- 검토한 SHA에서 `migrate_v21.py`, `migration-verify.sql`, `pull-migrations.py`, `release_policy.py`를 root 소유 `/opt/database/db-cd/bin/`에 설치한다. 상위 디렉터리는 root 전용으로 유지한다. `/opt/database/db-cd/repo.git`에 빈 bare 저장소를 만들고 `state/`에 백업 용량을 확보한다. PostgreSQL 17의 검토된 이미지와 Python 3.11 이상을 사용한다. 양쪽 서비스가 준비되면 root 소유 `bin/service-checks`를 설치한다. 첫 인수는 `preflight`, `pause`, `verify`, `resume`이고 다음은 대상 DB와 커밋 SHA다. `pause`는 팀 DB 비검증 쓰기를 정지하고, `verify`는 제한을 유지한 상태로 서비스 계정의 접수 및 게시를 검증한다. `resume`은 중복 실행해도 안전해야 한다. 커밋 상태나 서비스 검사가 불확실하면 복구 표식을 유지하고 기존 백업으로 별도 격리 복원부터 수행한다.
- 같은 설치 SHA의 `deployment_status.py`도 함께 설치한다. v2.1 스키마와 검토된 컨테이너 이미지를 확인한 후, 해당 DB에서 `migrate_v21.TARGET_IDENTITY`를 읽어 `/opt/database/db-cd/target.json`에 root 소유 mode 0600으로 등록한다. 논리 복원이나 DB 재생성으로 식별 값이 달라지면 운영자가 스키마·백업·대상을 확인한 뒤 다시 등록한다. Pull 서비스는 설치된 코드를 실행하고, 보호 브랜치에서는 Git 객체에서 마이그레이션 SQL만 읽는다. 서버가 마지막으로 확인한 `dev`를 조상으로 포함하지 않는 새 참조는 차단한다.
- 배포 역할은 클러스터에서 `NOLOGIN NOINHERIT` 및 관리자 권한 없는 상태로 구성한다. 팀 DB의 `public` 스키마에만 `USAGE, CREATE`를 부여한다. 기존 테이블의 소유권이나 서비스 계정의 권한은 개별 마이그레이션 검토에서 확정한다. 인증 스키마와 다른 DB에 이 역할을 직접 허용하는 권한은 부여하지 않는다. 클러스터의 기존 `PUBLIC` 연결 정책은 각 DB에 그대로 적용되고 이 역할은 직접 로그인할 수 없다.
- 별도 승인 기록과 복구 담당자를 확인한 뒤 systemd 서비스와 타이머를 설치한다. `/opt/database/db-cd/enabled`에 줄바꿈을 포함한 `rag_v21_teamdev` 한 줄을 mode 0600으로 기록하고 타이머를 활성화한다. 설치의 검토 SHA를 보관하고 서비스 코드는 관리자 검토 때만 교체한다. GitHub API가 일시적으로 불가하면 검증 가능한 다음 주기에 다시 조회한다.

## 백업, 검증, 복구

- 백업은 DB01의 root 전용 경로에 `pg_dump -Fc`와 SHA-256을 보관한다. 동일 이미지의 네트워크 없는 임시 PostgreSQL에 복구해 스키마·소유자·ACL을 비교하고, 앱과 인증의 기존 행을 기준으로 실제 적용할 SQL을 먼저 실행한다. 역할은 이름과 로그인 가능 여부만 임시로 재현한다. 실제 비밀번호나 글로벌 역할 백업은 별도 운영 절차로 관리한다. 후보는 현재 v2.1 개발 DB의 확장 집합을 대상으로 하며 TimescaleDB 확장이 활성화된 DB는 차단한다.
- 적용 직전 PostgreSQL advisory lock과 기존 테이블 잠금을 획득한 후 복구본과 현재 행을 재비교한다. 기존 열의 전체 데이터를 해시하므로 기존 행의 값이나 개수가 달라지면 중단한다. 데이터가 많은 환경에서는 활성화 전에 허용 가능한 처리 시간과 자원을 측정한다. 쓰기가 지속되면 쓰기 부하가 낮은 창을 지정한다.
- SQL과 이력 기록, 스키마·권한 검사, 기존 행 대조를 한 트랜잭션으로 처리한다. 연결을 새로 열어 적용 이력과 서비스 권한을 재검증한다. PostgreSQL 세션 잠금, 호스트 락과 GitHub 작업 직렬화를 사용한다. DBA 수동 작업도 타이머를 먼저 일시 정지하고 진행한다.
- 실패 또는 커밋 응답 유실 시 `state/recovery-required`를 유지한다. DBA는 타이머를 일시 정지한 상태로 해당 SHA, 백업 체크섬, 전후 이력, 로그, 적용된 객체를 확인한다. 전체 롤백을 확인하거나 이미 커밋된 상태의 검증을 완료한 뒤에만 표식을 제거한다. 커밋 후 복원이 필요하면 해당 백업을 별도 격리 DB에 먼저 복구하고, 백업 이후 변경분을 보존한 뒤 승인된 연결 전환 또는 선행 보정 SQL을 수행한다.
- 팀 DB 확장·역할·계정·네트워크 변경 및 운영 복원은 각각 승인된 절차를 따른다. 백업·로그는 공개 워크플로에 업로드하지 않는다.

## DB01 상태 지표와 알림

- 기존 DB01 node exporter에 `--collector.textfile --collector.textfile.directory=/var/lib/prometheus/node-exporter`를 추가한다. 기존 바인딩과 수집 옵션을 유지한다. MON01 Prometheus에서 `teamdev_db_schema_info`, `teamdev_db_migration_last_success`(Unix 초, 기록 없음은 0), `teamdev_db_migration_pending`, `teamdev_db_migration_failed`, `teamdev_db_migration_blocked`, `teamdev_db_migration_recovery_required`를 조회한다.
- Discord 수신이 승인된 기존 채널의 웹훅을 DB01의 root 전용 파일에 별도로 제공한다. systemd 서비스 drop-in의 `LoadCredential=discord-teamdev:/root-only/path`로 연결한다. Pull 서비스는 성공·실패·차단·복구 필요 이벤트를 해당 채널에 보낼 수 있다. 기존 PR 알림 워크플로는 별도로 동작한다. 웹훅 URL을 저장소나 로그에 적지 않는다.
- 복구를 확인하고 알림을 기록하려면 타이머가 중지된 상태에서 비공개 복구 기록과 마이그레이션 이력을 먼저 대조한다. 복구 표식을 정리한 이후에만 검토된 코드의 `deployment_status.publish`에 `recovery_verified`를 전달한다. 다음 정기 실행에서 DB 버전과 대기 목록이 다시 수집되는지 확인한다.


### 서명 증빙을 사용하는 v2.2 단독 배치 후보

기존 systemd 진입점은 현재 보류를 적용한다. 별도 승인된 릴리스 호출자가 보호된 최신 승인 피드를 검증해 #132 저널과 증빙을 준비하면, `reviewed_teamdev_v22_release`에서 팀 개발 DB의 두 기존 파일을 증빙으로 검증하고 v2.2 한 파일만 선택한다. 배치의 버전·경로·순서·체크섬, 실제 등록 대상, 보호된 dev의 원래 마이그레이션 PR과 현재 증빙 PR의 독립 승인, 동일 SHA에서 성공한 Database CI·#133 재검증 job을 확인한다. #133 JSON 증빙은 지정된 GitHub-hosted workflow, 보호 dev 참조와 소스 SHA의 attestation을 검증한다.

실행 전에 승인 저널의 최신 상태를 확인한다. 승인 검사 이후 기존 실행기의 락과 서비스 검사로 쓰기를 멈춘 뒤 구 큐가 비었는지 읽기 전용으로 확인한다. 백업과 격리 복원에서 동일한 변경을 검증한 후에만 최신 승인 저널에서 DB 배치를 예약한다. 누락, 만료, 취소, 이전 실패 또는 다른 배치는 차단된다. 복구 상태와 적용·서비스 검증은 기존 실행기를 사용한다.

#132·#133이 보호된 dev에 반영되고 서명된 승인 피드 수집·호스트 설치 및 영수증 연결이 독립 승인되기 전에는 이 진입점을 systemd에서 호출하지 않는다. 실제 설치에는 검토한 `infra.release` 모듈, `v23-cutover-readiness.sql`, GitHub CLI 및 기존 root 소유 서비스 검사가 필요하다. 별도 정책 파일, 환경변수, 수동 승인 폴백은 사용하지 않는다.


`reviewed_teamdev_v22_release`는 위 재검증 증빙을 재사용한다. 독립 승인 대상 매니페스트에는 `20261202_01` 한 파일만 허용한다. 보호 dev의 검증된 원본 계획이 기존 두 파일과 동일해야 하며 실행기에는 v2.2만 전달한다. 두 파일 배치의 기존 승인과 다른 DB의 승인은 재사용할 수 없다. 이 경로는 런타임 수집기 연동, 검토 및 별도 운영 승인 전까지 systemd에서 호출하지 않는다.
