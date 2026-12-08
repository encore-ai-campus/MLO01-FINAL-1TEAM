# 업무톡 Phase 3 병합과 운영 전환

2026-12-04 KST. 원격 기준 [dev](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/6f82f56e9fa0a67edfc6d70897956a370fba0373)는 `6f82f56e9fa0a67edfc6d70897956a370fba0373`다. Phase 3 작업은 `verify/seven-server-phase2`의 `cb8e346` 위에 있다. [Phase 2 증빙](phase2-deployment.md)을 재사용했으며 운영 서비스, DB, 인증서, 방화벽, 보호 규칙과 Plane에는 쓰지 않았다.

## 변경 검토와 GitHub 상태

| 순서 | 검토 단위와 경계 |
|---|---|
| 1 | 기존 UI 기여를 #26 → #34 → #39 → #43 → #102 순으로 리뷰한다. WEB·APP 경계와 함께 병합할 수 있도록 `verify/web-app-boundary`의 diff와 후보 UI를 대조한다. |
| 2 | WEB CI/CD, 패키지 경계, 운영 Nginx 변경은 별도 리뷰한다. 운영 인증 경로는 내부 TLS 승인이 선행한다. |
| 3 | [#87](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/87)의 버전별 배포 검증 설계와 Phase 3 수정점을 대조한다. v1.12와 v2.2의 이미지·DB 조합을 별도 CI 실행으로 확인한다. |
| 4 | 기존 PIPE·v2.2 스택과 PIPE 이미지, Compose, CI를 검토한다. DB 권한 델타는 DBA 별도 승인을 받는다. |
| 5 | LOCAL 계정 전용 DB 역할·함수와 APP API, WEB→APP 내부 TLS를 각각 검토한다. 목록, 등록, 승인 권한은 LOCAL 로그인 권한과 분리한다. |
| 6 | 운영 WEB 성공 이후 MON probe와 인증서 만료 관측을 활성화한다. 기존 대시보드를 유지한다. |

다섯 UI PR의 head가 통합 계보에 이미 들어 있다. #26은 dev, #34는 feat;#25, #39는 feat;#33, #43은 feat;#38, #102는 feat;#42를 각각 기준으로 한다. #34와 #39는 Draft다. 선행 head 브랜치를 삭제하면 그 브랜치를 base로 보는 후속 PR의 비교 기준과 리뷰 맥락이 영향을 받는다. 후속 PR 담당자가 base를 변경하고 diff·리뷰·CI를 다시 확인할 때까지 선행 브랜치를 유지한다. 기존 팀 PR을 유지하면서 통합 후보를 사용할 경우 승인된 기여 커밋의 계보를 보존하고, 이미 병합된 작업을 다시 cherry-pick하지 않는다.

**권장**. 팀 리뷰는 기존 PR에서 유지한다. 운영 시점 이전에 #26만 먼저 병합하는 대신 WEB/APP 분리 상태로 검증할 수 있는 UI 통합 변경을 한 릴리스 단위로 정리한다. UI·PIPE·인증·DB를 한 운영 PR에 밀어 넣으면 검토와 롤백 범위가 커진다. 팀이 기존 PR의 순차 병합을 선택하면 각 후속 PR의 base를 팀과 합의해 갱신하고, UI 결합 이미지의 운영 승인을 보류한다.

원격 #26의 APP CI, RAG CI, Database CI는 성공이다. #34·#39·#43·#102에서는 해당 head의 PR 이벤트 실행이 반환되지 않았다. #87의 APP·RAG CI는 성공이다. 현재 dev push의 APP·RAG·Database CI는 성공이다. 이 결과들은 Phase 3 후보의 원격 검사 결과와 구별한다. Phase 3 브랜치는 로컬에서 검증했고 새 원격 PR을 만들지 않았다. 실제 보호 규칙의 required context와 merge-group 매칭은 쓰기 전에 관리자 화면에서 대조한다.

#26 최신 제출 리뷰는 2026-12-04 11:40 KST 승인이다. 인라인 스레드 조회는 빈 결과였다. 나머지 UI 후속 PR과 #87에서 제출 리뷰는 반환되지 않았다.

dev에 #26을 단독 병합하면 UI 변경이 APP 이미지 발행 범위에 들어가며 RAG CI의 발행 job이 실행될 수 있다. APP01의 Pull 도구는 승인 파일의 전체 SHA와 Digest, 성공한 dev 발행, attestation, 이미지 리비전, DB preflight를 요구한다. 이미지 발행만으로 기존 배포가 자동 전환되지는 않는다. 운영 전환 승인 전에는 병합하거나 승인 파일을 갱신하지 않는다. [APP Pull 코드](../infra/app/pull-deploy.py)

GitHub의 dev 적용 규칙에는 승인 리뷰 1건, 리뷰 스레드 해결, push 후 기존 승인 해제, 보호 브랜치 삭제·강제 갱신 금지 및 최신 상태의 `Verify versioned DB migrations` 필수 검사가 있다. 세 CI의 성공은 이번 작업의 별도 병합 기준으로 삼는다. [GitHub 적용 규칙](https://api.github.com/repos/encore-ai-campus/MLO01-FINAL-1TEAM/rules/branches/dev)

Plane에서 할당 업무 45개를 조회했다. 기존 UI -42는 Check, 인증 -65/-75는 Todo, PIPE -76/-77은 Todo, DB -82/-83/-84는 In Progress, CI/CD 문서 -102는 Backlog, DB CI 문서 -106은 Check다. 보고서와 로컬 시험은 증빙으로 연결할 수 있다.

## DB 계약·권한과 LOCAL

- v1.12는 기존 소비자 이미지 리비전 `3f52cf4fca82dd832d0b1628d1298ed5c4e322e6`와 기존 복수형 DDL로 유지한다. 신규 APP은 `APP_IMAGE_DB_CONTRACT=v2.2` 환경 표지를 포함하고 preflight에서 구성의 DB 계약과 일치해야 한다. 기존 v2.1 검증 경로도 보존한다. v2.2는 RAG 컬럼, 인덱스와 PIPE 테이블을 검사하고 선택한 LOCAL 역할을 추가로 검증한다.
- PIPE delta는 기존 접수 확정의 `pipeline_job.intake_id` UPDATE, 워커의 `fn_parse_doc_version_key(text)` EXECUTE, 게시 시 필요한 문서 5개 컬럼 UPDATE만 허용한다. 신규 스키마 CREATE, 시퀀스 권한, 문서 DELETE 및 부서·등급·ACL UPDATE를 추가하지 않는다. 식별자는 UUID 기반이다. 추가 DML을 제한된 함수 호출로 옮길 수 있으며, 다음 개정에서 예약 상태와 작업 소유자 검사를 함수 내에 고정할 수 있다. 게시의 다중 테이블 트랜잭션을 옮길 경우 실패·동시성·재시도를 다시 검증한다. [부여 SQL](../infra/database/proposals/v2.2/pipeline-privileges.sql) · [검증 SQL](../infra/database/proposals/v2.2/pipeline-privileges.verify.sql) · [회수 SQL](../infra/database/proposals/v2.2/pipeline-privileges.rollback.sql)
- LOCAL은 기존 `rag_auth`의 로그인, 세션 및 감사 함수 범위를 유지한다. 별도 `rag_account_ops` 로그인은 데이터 테이블에 직접 쓸 수 없고 3개의 함수만 호출한다. 함수는 `rag_account_owner` NOLOGIN 역할을 사용하며, 고정 search path와 구체적인 DML 권한을 가진다. 등록은 활성 팀장과 자기 부서, 승인은 활성 관리자와 대기 중인 LOCAL 계정, 지정 가능한 역할은 employee/new_hire로 제한한다. SQL은 행 잠금·중복 제약·변경 및 감사 동시 커밋을 사용한다. 계정 운영 도구는 승인 전 임시 자격 증명을 안전하게 인계하는 절차가 필요하다. 감사 이벤트에는 자격 증명이 없다. [LOCAL 부여](../infra/database/proposals/v2.2/local-account-operations.sql) · [LOCAL 회수](../infra/database/proposals/v2.2/local-account-operations.rollback.sql)
- 제안 SQL은 자동 마이그레이션 경로 밖에 있다. DBA는 적용할 현재 스키마·역할 멤버십·상속·기존 권한을 먼저 기록하고 기존 versioned migration에 편입 승인한다. v2.2 DB의 기존 login_id나 계정을 초기화하는 방식은 사용하지 않는다. 전환 전 별도 복원 시험으로 기존 계정과 감사 이력을 확인한다.

계정 DB 접근의 승인된 운영 절차는 `CREATE ROLE rag_account_owner NOLOGIN`, 별도 자격 증명으로 `CREATE ROLE rag_account_ops LOGIN`, 대상 DB에서만 CONNECT 및 APP01 HBA/TLS 승인, 제안 SQL 적용과 APP의 `AUTH_ACCOUNT_DATABASE_URL` 설정 순서다. 롤백 시 먼저 APP에서 계정 관리 DSN을 내리고 `ALTER ROLE rag_account_ops NOLOGIN`으로 신규 접속을 막은 뒤 회수 SQL을 적용한다. 시험에서 회수 후 계정 1개와 감사 이벤트 2개가 그대로 남았다.

## 내부 TLS와 접근 제어

격리 환경에서는 WEB→APP HTTPS에 CA와 SAN을 검증했고, 신뢰하지 않는 CA 및 잘못된 SAN을 거부했다. LOCAL이 켜지면 WEB은 APP HTTP origin으로 시작하지 않는다. HTTP 호환 경로는 인증 Cookie와 Bearer 자격 증명을 전달하지 않는다.

DC01은 `app01.ad.officemanlab.com`을 `192.168.0.158`로 응답한다. APP01 8443 인증서는 이 이름을 SAN에 포함하고 OfficeManLab Internal Root CA로 발급됐다. WEB 공개 HTTPS용 기존 OfficeManLab Root CA와 구분한다. WEB01과 PIPE01은 공개 내부 CA 파일 `/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt`만 사용한다. 개인키는 발급·서비스 호스트에서 보호한다. [APP TLS 예시](../infra/reverse-proxy/app01-internal-tls.conf.example) · [WEB 인증 프록시 예시](../infra/reverse-proxy/web01-local-auth.conf.example) · [WEB CA Compose](../infra/web/compose.internal-tls.yml)

1. APP의 기존 내부 HTTP 8001과 HTTPS 8443 리스너를 병행한다. TLS는 WEB01과 PIPE01을 허용하고, PIPE01은 `GET /api/v1/auth/me`로 제한한다. `openssl s_client -verify_return_error -verify_hostname APP_FQDN -CAfile CA.pem -connect APP_FQDN:TLS_PORT`로 승인된 이름과 체인을 확인한다. PIPE01은 내부 DNS와 LOCAL 세션 경로를 실제 컷오버 전에 검증한다.
2. WEB의 인증 프록시는 클라이언트 Forwarded 헤더를 폐기하고 자신이 관측한 원본 주소를 전달한다. APP의 Nginx는 허용된 WEB 원본에서만 해당 값을 받아 APP loopback에 전달한다. 별도의 실클라이언트/프록시 IP 시험을 승인 창에서 수행한다.
3. 이전 WEB·APP 설정을 백업하고 `nginx -t` 후 reload한다. 인증을 노출하기 전에 TLS, Cookie, CSRF, 공개 검색, 제한 원문, QA를 확인한다. 이상 시 LOCAL 공개 경로를 내리고 이전 WEB 구성을 복원한다. HTTP 경로로 크리덴셜을 내리지 않는다.
4. 내부 CA의 CRL은 `http://pki.officemanlab.com:8081/internal-root-ca.crl`에 배포한다. WEB 공개 인증서의 CRL은 기존 경로를 유지한다. 만료와 CRL 서명을 확인하고, MON01에서 검증된 SAN·CA를 사용하는 기간 알림을 구성한다. 승인 창에서 인증서를 교체할 때 `nginx -t` 후 reload한다.

| 경로 | 확인 상태 |
|---|---|
| WEB01 → APP01 8001 | 재확인 HTTP 200 |
| WEB01 → DB01 5432 | 재확인 TCP 타임아웃 |
| APP01·PIPE01 → DB01 | Phase 2 TCP 연결 확인. 운영 DB 권한 조회는 DBA 대조 필요 |
| MON01 → 승인 대상 | Phase 2 exporter, PostgreSQL 및 DC DNS/LDAP 관측 유지. 새 TLS probe는 운영 배포 후 확인 |
| 관리 PC → WEB01·APP01·DB01 | Phase 2 WEB HTTPS 정상, APP 내부 Nginx 403, DB TCP 연결. DB 인증 및 일반 사용자 단말로부터의 차단은 승인 경로에서 추가 확인 |
| DB01 Docker 및 호스트 방화벽 | 방화벽 두 unit 활성·enabled, DB 보호 unit은 Docker 이후 시작. 유효 DOCKER-USER 규칙 조회는 sudo 필요. 운영 재부팅 시험은 수행하지 않았다. |
| FW01 | 인터페이스·적용 정책 직접 확인 필요 |

AD는 LOCAL 출시와 독립이다. APP→DC01 636/TCP는 도달했고 TLS는 연결 초기 reset으로 인증서를 받지 못했다. DC01 관리자에게 LDAP SSL 리스너와 Schannel/Directory Service 이벤트, LocalMachine/NTDS 저장소의 Server Authentication EKU·SAN·개인키 연결·유효기간과 Root CA 신뢰를 조회하도록 요청한다. 이 증빙 이후 인증용 서비스 계정과 그룹 매핑을 시험한다. [DC 관리 자료](../infra/dns/README.md)

## 운영 변경 순서 및 중단 기준

| 대상 | 사전 검사·실행 및 스모크 | 중단·복원 |
|---|---|---|
| DB01 | DBA가 대상 식별·복원 리허설·이전 권한을 확인한 뒤 versioned migration 승인. `psql -X -v ON_ERROR_STOP=1 --single-transaction -f ...`는 승인된 변경 창과 검토된 SQL에만 사용. 부여/검증 SQL의 기대 값과 APP/PIPE 권한 확인 | 스키마 불일치, 예상 외 권한 또는 복원 실패면 중단. 권한만 변경한 경우 기록된 델타만 회수. 데이터가 바뀐 경우 백업으로 별도 복구하고 DB 재지정 승인 |
| APP01 | 이전 Digest 및 이전 DB 대상의 호환성, 신규 Digest와 CI, `RAG_DB_CONTRACT=v2.2`, 토크나이저 SHA, 필요한 인증 DSN 확인. 기존 승인 파일로 Pull 실행. OpenAPI/검색/익명 QA 401/인증 QA 200 | DB preflight, readiness, 문서 ACL 실패 시 중단. DB 계약이 동일할 때 기존 Pull 도구의 rollback 사용. 계약 변경이면 이전 이미지와 호환 DB 연결을 함께 승인한 후 복구. [APP runbook](../infra/app/README.md) |
| WEB01 | 기존 가상 호스트·릴리스 백업, WEB→APP TLS 검증. 승인 Digest로 `docker compose --env-file RELEASE_ENV -f infra/web/compose.yml -f infra/web/compose.internal-tls.yml pull`, 이어 `up -d --no-build --wait`와 `nginx -t` 후 reload. /ui, 자산, /readyz, LOCAL 전용 경로 스모크 | CA·SAN·CSRF·접근정책 실패 시 인증 공개부터 중단. 백업한 가상 호스트를 복원하고 검사 후 reload, 이전 릴리스 Compose 복구 |
| PIPE01 | v2.2 역할·버전 관리 시험 버킷·모델 경로 확인. 검토 Digest로 intake 시작 후 /healthz. 승인 시 worker 시작, 한 시험 작업의 게시·중복·오류 결과 확인 | 실패율, 큐 또는 권한 오류 시 신규 worker 먼저 정지. 완료된 작업과 버전을 검토하고 호환 Digest로 복원. [PIPE runbook](../infra/pipeline/README.md) |
| MON01 | 기존 사이트 설정 백업. 새 WEB/APP TLS 상태 및 인증서 검증을 render/검사한 뒤 기존 배포 절차 사용. [MON runbook](../infra/monitoring/README.md) | 경보와 인증서 probe 확인 불가 시 이전 site 설정과 release로 복귀 |
| FW01·DC01 | 운영 적용은 별도 승인. DB01은 `iptables-save`와 기존 방화벽 스크립트 백업, `iptables -L DOCKER-USER -n -v --line-numbers`, 기존 부팅 unit 점검 후 승인 규칙만 적용 | 네트워크 ACL 회수는 백업 복원과 신규 규칙만 제거한 뒤 허용/차단 행렬 재시험. 운영 재부팅과 DC 인증서 발급은 별도 승인 |

출시 승인 목록은 GitHub 팀 PR 처리와 보호 검사 확인, DB v2.2 스키마·PIPE 권한·LOCAL 역할 승인, 기존 DB 복원 증빙, 내부 FQDN·CA·갱신 경로, GHCR Digest·attestation, 일반 사용자 단말 차단 확인, 운영 WEB/APP/PIPE/MON 전환 창이다.

APP 전환 시 승인 창에서 `sudo systemctl start app01-rag-deploy.service`를 실행한다. 같은 DB 계약을 유지한 상태에서 복원할 때는 기존 타이머만 승인된 절차로 멈추고 `sudo /usr/bin/python3 /opt/app/cd/pull-deploy.py --rollback`을 사용한다.

## 격리 시험 증빙

- Nginx를 거친 HTTPS 가입 등록, 대기 계정 로그인 거부, 관리자 승인, 중복·CSRF·권한 상승·비인가 승인 차단, 승인 후 로그인·QA·원문 조회를 통과했다. 임시 자격 증명은 관리자 목록과 감사 데이터에 반환되지 않는다.
- 전용 account role에는 계정 직접 SELECT/INSERT/UPDATE 권한이 없었고 승인된 함수의 EXECUTE만 확인됐다. PIPE 권한 적용 전, 적용 후, 회수 후를 대조했고 삭제·ACL 변경은 세 단계 모두 차단됐다.
- APP Pull 단위 18건, 변경 대상 APP/RAG·보안 55건, Database CI 분류 5건, 공용 CI 분류 7건, WEB 7건이 Linux에서 통과했다.
- 실제 Compose와 PostgreSQL로 v1.12 기존 이미지와 신규 v2.2 이미지의 정상 전환, 실패 이미지 롤백 및 스키마 불일치 전환 차단을 모두 확인했다. v1.12 사용 중 v2.2 이미지 배포 요청도 preflight에서 차단됐고 기존 컨테이너와 환경 파일이 유지됐다. 레지스트리 인증·발행을 사용하는 단계는 원격 릴리스 검증으로 남는다.
- 커밋 범위로 Database CI의 마이그레이션 계획 검사를 실행했다. append-only 자동 마이그레이션 0건으로 판정되어 제안 SQL이 기존 자동 배포 입력에 들어가지 않았다.
- WEB→APP 인증서 검증, 잘못된 SAN 및 신뢰하지 않는 인증서 거부와 운영 예시의 Nginx 구문·TLS Compose 렌더링을 통과했다. 운영 CA로 검증할 인증서는 아직 발급하지 않았다.

WSL의 전용 Docker에 남긴 앱 리허설 로그는 `/tmp/upmutok-phase2/phase3-verified-v1.12.log`와 `/tmp/upmutok-phase2/phase3-verified-v2.2.log`다. 권한 회수 시험과 가입·승인 시험은 `infra/rehearsal`에 재현 스크립트가 있다.
