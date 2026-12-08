# 업무톡 2차 통합 검증과 배포 준비

2026-12-04 KST. 원격 [dev](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/6f82f56e9fa0a67edfc6d70897956a370fba0373)는 1차와 같은 `6f82f56e9fa0a67edfc6d70897956a370fba0373`였다. WEB, PIPE, 전체 후보에서 dev 쪽 신규 커밋은 0개였고, 차이는 각각 후보 쪽 12, 103, 118커밋이었다. 1차 후보 세 개를 보존하고 `verify/seven-server-phase2`를 통합 후보 위에 만들었다.

## 검증 환경

Docker Desktop 엔진 소켓이 없었고 백엔드 로그에 정상 종료 기록이 남아 있었다. 종료를 요청한 주체는 확인되지 않았다. 로컬 Ubuntu WSL2의 별도 Docker 28.5.2에서 `/tmp/upmutok-phase2/docker.sock`과 전용 데이터 루트를 사용했다. 검증 데몬의 iptables와 기본 브리지 설정을 끄고 서비스는 루프백에 바인딩했다. 검증 포트는 DB 25432, APP 28000, WEB 28010, PIPE 28021, HTTPS 28443, S3 시험 버킷 29000이다. Windows Docker Desktop, VM 서비스, 운영 방화벽과 운영 DB에는 변경을 적용하지 않았다.

격리 DB는 저장소에 고정된 TimescaleDB HA 이미지와 PostgreSQL 17.12를 사용했다. PIPE 테스트 스키마와 LOCAL 포함 스키마를 각각 만들었다. LOCAL 스키마는 기존 후보가 요구하는 빈 v2.1 DB에 LOCAL DDL을 먼저 적용한 뒤 기존 v2.2 RAG 확장을 적용했다. 운영 v2.2에는 이미 login_id가 있으므로 이 시험 순서를 배포에 그대로 적용할 수 없다. 기존 계정 ID 매핑과 배포 순서, 권한 및 복구를 DBA가 승인해야 한다. 시험 DDL은 자동 마이그레이션 경로 밖에 둔다.

재현 스크립트는 `infra/rehearsal/bootstrap-v22.sh`, `start-local.sh`, `local-smoke.py`, `start-pipe.sh`, `pipe-smoke.py`에 있다. 별도 WSL 소켓과 Docker 루트 검증을 통과해야 실행된다. 재현 시 빈 픽스처와 새 문서 ID를 사용한다. PIPE는 Moto의 HTTP S3 호환 버킷과 결정적 임베딩 응답을 사용한다. 실데이터, 외부 모델 품질, 운영 버킷의 정책은 별도 확인이 필요하다.

## 실행 결과와 출시 조건

| 범위 | 결과 |
|---|---|
| Linux 이미지와 구성 | WEB·APP·PIPE 빌드 및 Compose config 통과. WEB 이미지에 APP·공용 모듈·DB 드라이버가 없고 APP 이미지에 UI·Jinja2·PIPE가 없음을 확인. 격리 Nginx 및 운영 후보 설정의 루프백 치환본은 `nginx -t` 통과. |
| RAG와 Pull | Linux 단위·보안 1,713건 통과, 2건 건너뜀. APP Pull 시험 18건 통과. APP·WEB 재시작 후 200, 잘못된 업스트림으로 후보 readiness 503을 확인한 뒤 이전 로컬 이미지 ID로 복구하여 200. 실서버 Pull 배포 또는 레지스트리 배포 증빙은 아직 없다. |
| PIPE v2.2 | 기존 DB 의존 44건 통과. 복원 작업 가드 시험이 실제 v2.2의 SQLSTATE 42501을 검증하도록 맞췄다. HTTP 시험 버킷과 별도 워커로 접수·버전 저장·임베딩·게시·중복 거부를 확인했다. 워커 컨테이너 재시작 및 테스트의 실패·재시도·고아 작업 인계도 확인했다. |
| PIPE 최소 권한 | 기존 역할은 접수 및 게시에서 SQLSTATE 42501을 반환했다. `pipeline_job.intake_id` UPDATE, 버전 정렬 함수 EXECUTE, 게시에 쓰는 `document`의 다섯 누락 컬럼 UPDATE를 픽스처에만 추가한 뒤 게시가 성공했다. 문서 DELETE 및 allowed_depts 수정은 차단된 상태였다. [DBA 검토용 델타](../infra/rehearsal/fixtures/pipeline-privilege-delta.sql) |
| LOCAL | 격리 HTTPS에서 로그인·로그아웃·세션 만료·잠금·CSRF·Cookie 플래그·신청 상태 조회와 권한별 원문·비로그인 공개 검색·승인 QA 통과. 팀 가입·승인 후보 `5902270`은 별도 브랜치이며 현재 `rag_auth`에는 계정 INSERT 또는 승인 상태 UPDATE가 없다. 두 기능은 승인된 계정 변경 계약이 필요하다. |
| AD | LDAP SRV와 APP의 LDAPS TCP 연결은 확인했다. 서버 인증서·bind 및 애플리케이션 AD 모드 구현은 확인 필요. |

APP CI의 기존 배포 리허설은 v1.12 SQL을 로드한다. 이번 후보의 v2.2와 토크나이저 시작 조건을 검증하려면 기존 버전별 배포 검증 후보와 CI 픽스처를 맞춰야 한다. 필수 검사를 우회하거나 운영 Pull을 재사용해 시험하지 않는다.

## 통합 PR 계획

UI PR [#26](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/26), [#34](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/34), [#39](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/39), [#43](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/43), [#102](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/102)의 상태와 base/head를 재조회했다. 다섯 head가 후보의 조상이며, PIPE 팀 후보 `5f90b17`도 포함된다. #34와 #39는 Draft다. 기존 PR의 재리뷰와 CI는 별도 기록에 남는다.

| 전략 | 중복·회귀·리뷰·롤백 |
|---|---|
| UI 순차 병합 후 역할 분리 | 기존 리뷰가 그대로 이어진다. 각 스택 병합마다 dev 호환성과 CI를 확인해야 하고, 일시적으로 APP 이미지에 UI가 들어간다. 역할 분리의 롤백은 별도 PR 단위로 가능하다. |
| 격리 후보를 그대로 한 PR로 제출 | UI와 PIPE 팀 커밋의 계보는 유지된다. dev 대비 약 134개 파일과 여러 계약 변경이 한 리뷰에 몰려, 승인된 DB/인증 작업과 서비스 경계 변경의 복구 단위를 분리하기 어렵다. |

팀 PR은 기존 순서로 리뷰하고, 격리 후보를 검증 증빙으로 사용한다. 검토된 UI 기여와 WEB/APP 실행 경계를 배포 가능한 한 단위로 묶어 제출할 때는 개발자들과 기존 PR 처리 방식을 합의한다. 먼저 병합된 커밋은 다시 복제하지 않고 최신 dev 기준 분리 diff만 제출한다. PIPE의 스키마 브랜치, 서비스 역할 권한, PIPE 배포 및 LOCAL 인증 활성화는 별도 변경으로 리뷰한다. 현재 전체 후보는 초안 리뷰 증빙을 만들 수 있으나 단일 운영 병합 승인에는 적합하지 않다.

## 연결과 방화벽 검증

| 경로 | 실제 확인 |
|---|---|
| WEB01 → APP01 8001 | OpenAPI 200 |
| WEB01 → DB01 5432 | TCP 시도 4초 후 타임아웃 |
| APP01·PIPE01 → DB01 5432 | TCP 성공. 운영 로그인과 SQL 권한은 조회 범위 밖이다. 격리에서 실제 서비스 계정으로 별도 검증했다. |
| APP01 → DC01 636 | TCP 성공. TLS 핸드셰이크에서 서버 인증서 수신 실패. LDAP bind, 도메인 신뢰, 계정·그룹 매핑은 미검증이다. |
| 현재 관리 PC → 내부 서비스 | WEB 443 접속, APP 8000 차단, APP 8001 TCP 연결 후 HTTP 403, DB 5432 TCP 연결. 일반 사용자 PC 결과로 일반화할 수 없다. |
| DB01 호스트·Docker 방화벽 | DB와 exporter 보호 서비스 활성. `sudo -n` 권한이 없어 실제 DOCKER-USER 규칙은 조회하지 못했다. |
| MON01 → 모니터링 대상 | 1차에서 검증한 DB, DC, WEB과 exporter 경로를 유지한다. FW01 직접 관리와 적용 규칙 확인은 남았다. |

DB01의 기존 보호 방식은 [운영 문서](../infra/database/teamdev-readonly.md)를 따른다. 승인 후 변경 전 `sudo iptables-save` 결과와 `/usr/local/sbin/rag-db-firewall`의 보호된 백업을 확보한다. `sudo iptables -L DOCKER-USER -n -v --line-numbers`로 실제 순서를 확인하고, 승인된 출발지만 기존 add_rule 패턴으로 반영한다. `sudo bash -n /usr/local/sbin/rag-db-firewall`을 통과한 뒤 승인된 작업 창에서 서비스 적용과 연결 행렬을 확인한다. 롤백은 스크립트 백업을 복구하고 신규 규칙만 `iptables -D DOCKER-USER <확인한 정확한 규칙>`으로 제거한 뒤 행렬을 다시 테스트한다. 같은 서브넷의 호스트 간 제한은 호스트 ACL에 반영한다. FW01 규칙 명령은 실제 인터페이스와 기존 정책을 관리자가 대조한 뒤 확정한다.

## 운영 배포 순서와 롤백

운영 순서는 **DB 승인 및 백업 → APP API → WEB 렌더링 → 승인된 PIPE 접수·워커 → MON 프로브**다. LOCAL 공개는 인증 스키마와 인증서가 검증된 APP 전송 경로의 승인 이후다. AD는 회사별 선택사항이며 LOCAL 활성화와 독립이다.

| 대상 | 실행 전·실행·스모크 | 실패 시 복구 |
|---|---|---|
| DB01 · 5432 | 승인된 대상 DB 식별과 백업 복원 확인. Pull 승인 기록으로만 검토한 마이그레이션을 적용한다. 서비스별 HBA/SCRAM·TLS·역할을 점검한다. [DB runbook](../infra/database/db-cicd.md) | 되돌림 가능 여부를 migration history와 백업으로 판단한다. 기존 운영 절차에 따라 격리 복원과 관리자 승인 후 전환한다. |
| APP01 · 8000 루프백, 8001 프록시 | `RAG_IMAGE`를 기존 Pull 승인 기록의 레지스트리 Digest로 지정. `DATABASE_URL`, `ACTIVE_PACKS`, 토크나이저 파일과 해시 대조. LOCAL은 `AUTH_MODE=local`, `AUTH_PUBLIC_ORIGIN`, `AUTH_HMAC_KEY`, 전용 `AUTH_DATABASE_URL`과 WEB→APP 내부 TLS를 확인한다. `/openapi.json`, 내부 UI context, 공개 검색, QA·ACL·인증 확인. | 승인 이력의 직전 Digest를 기존 Pull 절차로 복원. DB/인증 스키마와 역호환을 확인하고 필요 시 WEB 라우팅을 먼저 복구한다. [APP runbook](../infra/app/README.md) |
| WEB01 · 443, 8010 루프백 | 검토된 `WEB_IMAGE`, `APP_API_ORIGIN`, `WEB_PUBLIC_ORIGIN` 지정. LOCAL 승인 후에만 `WEB_LOCAL_LOGIN_ENABLED=true`. `docker compose --env-file RELEASE_ENV -f infra/web/compose.yml pull` 및 `up -d --no-build --wait`, `nginx -t` 후 승인된 reload. /ui, 자산, /healthz·/readyz 확인. | 백업한 Nginx 가상 호스트를 복원해 `nginx -t` 후 reload. 이전 환경 파일과 Digest로 Compose 복원. [WEB runbook](../infra/web/README.md) |
| PIPE01 · 8021 루프백 | `PIPE_IMAGE`, `PIPE_RUNTIME_ENV`, `PIPE_TOKENIZER_FILE` 지정. v2.2 DDL, S3 버전 관리, `rag_pipeline`의 승격·정렬 권한, 버킷·임베딩 경로 확인. `docker compose --env-file RELEASE_ENV -f infra/pipeline/compose.yml pull`과 intake 기동 후 /healthz, 승인 시 worker 프로필 시작. 상태·게시·중복 억제 확인. | 새 worker를 먼저 중지. 잠긴 작업과 게시 결과를 대조한 뒤 스키마 호환되는 기존 Digest로 복원. [PIPE runbook](../infra/pipeline/README.md) |
| MON01 · 기존 9090/3000/9093/9115 루프백 | 기존 Compose와 사이트 CA 유지. 운영 WEB 승인 후 사이트 설정에 새 probe 활성화. `render.py` 결과와 기존 MON 배포 검증 확인. | 이전 사이트 설정과 Compose revision으로 복원. [MON runbook](../infra/monitoring/README.md) |
| DC01·FW01 | 기존 Windows·OPNsense 관리 경로와 정책 백업 사용. DC01 LDAPS 인증서, DNS, 그룹 매핑, FW01 인터페이스 및 VPN은 관리자 확인 사항. | 승인된 구성 백업을 이용한 복구. 운영 장비용 명령은 실제 인터페이스와 설정 백업 확인 이후 확정한다. |

승인된 GHCR 배포 Digest는 아직 없다. WSL에서 얻은 이미지 ID는 검증 이미지의 로컬 콘텐츠 식별자다. 후보 발행과 배포 전에 실제 CI, 리뷰, 보호 규칙과 레지스트리 Digest를 대조한다.

| 로컬 검증 이미지 | 이미지 ID |
|---|---|
| WEB LOCAL | `sha256:5e10dcdeab3c3ab887809815c6e11f309bb30f3579781d556949d7b9adf3262f` |
| APP LOCAL | `sha256:886a1beb94fa3a60790621d0b64fcbd8b1ffc916723845743748ce6cb2711ebc` |
| PIPE | `sha256:c45bceff64f67994de99656536465e1c3be4e572f9375973cc56c13c46362c89` |
