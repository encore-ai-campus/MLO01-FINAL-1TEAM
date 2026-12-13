# DB01 팀 개발 v2.2 단독 릴리스

대상은 DB01 `rag-postgres` 컨테이너의 `rag_v21_teamdev`다. 대상은 기존 등록의 DB OID 및 PostgreSQL 시스템 식별자와도 일치해야 한다. v2.2 원본 `20261202_01_rag_v22.sql` 한 건만 승인한다.

## 승인 환경 사전 준비

1. 저장소 관리자가 [Settings → Environments](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/settings/environments)에서 `teamdev-db-v22-execution`을 만든다.
2. **Required reviewers**에 기존 실행 승인 권한이 확인된 개인 계정만 등록한다. **Prevent self-review**를 켜고 관리자 우회를 끈다. 배포 브랜치 정책은 **Selected branches and tags** → **Branch** → `dev` 한 건으로 설정한다. 환경을 PR 병합 전에 설정한다.
3. 워크플로는 GitHub-hosted `ubuntu-latest`와 작업별 `GITHUB_TOKEN`, OIDC 서명을 사용한다. 이 환경에 DB 비밀번호, SSH 키, 또는 배포 토큰을 등록할 필요가 없다. DB01의 기존 Pull 런타임은 별도 관리 경로에서 GitHub 아티팩트와 서명의 읽기 접근만 확보한다.

## 서명 발행과 검증

- 후보 PR의 최신 HEAD를 독립 검토하고 필수 CI를 확인한 뒤 보호된 `dev`에 병합한다. 그 커밋에서 Database CI와 Database CD 재검증이 통과하면 **Publish DB01 v2.2 manifest**가 `db01-v22-manifest`를 서명한다. 재검증 증빙은 SQL 두 건의 원본 계약을 확인하고, 단독 매니페스트는 v2.2 한 건만 지정한다.
- 실행 권한자는 **Actions → Approve DB01 v2.2 execution → 해당 dev SHA → Review deployments**에서 매니페스트 SHA, SQL 범위, DB01 백업·복원 검증, 역할/소유권 계획과 서비스 검증 경로를 대조한 뒤 승인한다. 워크플로는 설정과 해당 실행의 실제 리뷰 기록을 모두 확인한 후 매니페스트 해시에 묶인 두 시간짜리 `db01-v22-authorization`을 발행한다.
- 최초 릴리스 체인의 매니페스트·승인 순번은 각각 1이다. 기존 신뢰 원장에 선행 기록이 있으면 초기화하거나 순번을 덮어쓰지 않고 기존 체인을 대조한다. 새 발행의 재실행은 최초 시도에서만 허용한다. 수동 디스패치는 GitHub 기본 브랜치에 워크플로가 등록되고 보호된 `dev`를 선택할 수 있을 때 사용한다.
- 현재 보호된 `dev` 커밋의 서명된 세 파일을 관리자 검증 환경에 받아 기존 릴리스 계약의 서명 검증을 실행한다. 승인 만료, 다른 소스 SHA, 다른 매니페스트 해시, v2.3 포함, 대상 변경, 자체 승인 및 관리자 우회는 발행 또는 검증에서 차단한다.

```bash
python3 -m infra.release.publish_teamdev_v22 verify db01-migration-evidence.json authorization.json \
  --manifest manifest.json --source-sha <protected-dev-sha>
```

## DB 적용과 서비스 검증의 경계

위 명령은 서명 확인까지 수행한다. 실제 적용에는 관리자가 검토·설치한 DB01 Pull 코드, 최신 승인 기록을 전달하는 신뢰 경로, 기존 `Journal`, DB 식별 등록, 전용 역할 및 기존 `service-checks`가 필요하다. DB01 런타임은 쓰기 차단, 최신 백업, 격리 복원 및 다시 적용 검증을 수행한다. 실패·성공에 대한 원장 종결에는 기존 계약의 서명된 DB 이력과 복구·완료 증빙을 사용한다.

현재 APP01 연결 대상 `rag_dev`는 유지한다. 마이그레이션 게이트는 APP·PIPE 서비스 검증 훅을 요구한다. 승인된 APP·PIPE 이미지에 대해 운영 설정을 바꾸지 않는 후보 프로세스에서 팀 DB 전용 접속을 검증하고, LOCAL 로그인 및 문서 접수·게시처럼 쓰기가 필요한 검증은 격리 복원본에서 수행한다. 실제 팀 DB 접속에 추가 HBA 정책이 필요하거나 서비스의 연결 대상 또는 배포를 변경해야 하면 구체적인 대상·계정·출발지와 적용·복구 절차를 포함한 별도 승인을 받는다.
