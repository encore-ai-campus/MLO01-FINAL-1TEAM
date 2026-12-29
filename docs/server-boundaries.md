# 업무톡 7대 서버 통합 후보

2026-12-04 KST GitHub 조회 기준 [dev](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/6f82f56e9fa0a67edfc6d70897956a370fba0373)는 `6f82f56e9fa0a67edfc6d70897956a370fba0373`, [main](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/397c34bd5ac0b9894214dbdbdf41a66c94027d9a)은 `397c34bd5ac0b9894214dbdbdf41a66c94027d9a`였다. 이 dev에서 `verify/web-app-boundary`와 `verify/pipe01-runtime`을 만들고, 양쪽을 `verify/seven-server-integration`에서 결합했다.

## 현재 역할과 관측 증빙

| 서버 | 역할 | 저장소 구현 | 12월 4일 실제 관측 | CI/CD와 남은 작업 | 상태 |
|---|---|---|---|---|---|
| FW01 | OPNsense, 라우팅, VPN, 접근 정책 | MON 인벤토리와 SNMP 설정 | 직접 관리 경로·FW01 주소·활성 정책 미확인 | 운영 설정, VPN, 실제 방화벽 룰 대조 | 미확인 |
| WEB01 | HTTPS, Nginx, UI | 기준 `infra/reverse-proxy/web01.conf`는 검색 경로만 프록시. 후보는 `apps/ui`와 `infra/web` | 192.168.0.151/24, 1 CPU, 1.6 GiB RAM, 루트 44%. 443 Nginx, 8080 시연, 8081 CRL, 9100 exporter. 활성 가상 호스트가 루트와 /ui/를 시연으로 전달. Docker 명령 부재 | WEB CI와 Digest pull 후보. 운영 런타임 승인 필요 | 부분 완료 |
| APP01 | FastAPI, RAG, 인증·인가, DB | `rag_api.main:app`, `rag_shared`, APP Pull | 192.168.0.158/24, 2 CPU, 2.5 GiB RAM, 루트 36%. Nginx 8001, FastAPI 루프백 8000, exporter 9100. OpenAPI 200, Pull timer 활성. 현재 Docker Digest 열람은 제한 | APP/RAG CI와 기존 승인 Pull 유지. 실제 인증 및 WEB 연동 필요 | 부분 완료 |
| PIPE01 | 접수, 전처리, 청킹, 임베딩, 게시 | 기준 dev에 공용 코드, 별도 팀 브랜치에 `rag_pipeline` | 192.168.0.157/24, 2 CPU, 1.6 GiB RAM, 루트 31%. Docker와 /opt/pipeline 존재. SSH·exporter 이외 리스너 및 PIPE 타이머 미관측. Docker 목록은 권한 제한 | 별도 이미지·Compose·CI. v2.2 시험 DB, 버킷, 인증, 재시도 검증 필요 | 부분 완료 |
| DB01 | PostgreSQL, 확장, 권한, 백업 | `infra/database`의 배포·권한·마이그레이션·백업 도구 | 192.168.0.159/24, 2 CPU, 3.3 GiB RAM, 루트 18%. 5432·9100·9187, DB 마이그레이션 타이머와 방화벽 서비스. MON PostgreSQL exporter 정상. 12월 2일 기록은 TimescaleDB HA pg17 및 TimescaleDB 2.32.1 | 현재 확장 버전·Digest·HBA·SCRAM·TLS·권한과 복원 상태를 관리자 경로에서 대조 | 부분 완료 |
| DC01 | AD, DNS, 인증 연계 | `infra/dns/README.md`, MON DNS·LDAP 대상 | 192.168.0.161 DNS가 도메인 A 192.168.0.151 및 AD 포리스트 LDAP SRV 389 반환. MON DNS·LDAP·Windows exporter 정상 | Windows 서비스 직접 조사, LDAPS, AD 그룹 매핑·프로비저닝 필요 | 부분 완료 |
| MON01 | Prometheus, Grafana, Alertmanager, Blackbox | 중앙 대시보드·알림·PKI 검증 | 192.168.0.156/24, 호스트명 monitor, 2 CPU, 3.3 GiB RAM, 루트 39%. 네 컨테이너, self-hosted runner, PKI timer 동작. Prometheus readiness·Grafana health 200 | 기존 수동 CD 및 대시보드 유지. WEB liveness/readiness 추가 후보 | 부분 완료 |

Windows에서 도메인 주소를 고정한 HTTPS 첫 응답은 루트와 /ui/ 모두 302였다. 루트의 리디렉션을 따라가면 한 번의 이동 후 200이다. WEB01 자체의 기본 DNS는 도메인을 찾지 못했고 기본 신뢰 저장소는 발급 CA를 신뢰하지 않았다. 공개 인증서의 발급자는 OfficeManLab Root CA, SAN은 upmutok.officemanlab.com, 만료일은 2027-11-26 UTC이며 CRL은 200이었다. 사용자 PC 전체의 신뢰 배포 상태는 별도로 검증한다.

## 목표 토폴로지와 통신 정책

```mermaid
flowchart LR
    PC[사용자 브라우저] -->|HTTPS 443| WEB[WEB01 Nginx와 Jinja2·HTMX]
    PC -->|내부 DNS| DC[DC01 AD·DNS]
    WEB -->|서비스 HTTP API| APP[APP01 FastAPI·인증·RAG]
    APP -->|승인 DB 계정| DB[DB01 PostgreSQL]
    APP -.->|AD 모드 선택 시| DC
    PIPE[PIPE01 접수·워커] -->|접수·처리·게시 계정| DB
    PIPE -->|기존 원본 계약| OBJ[승인된 원본 버킷]
    MON[MON01] -.->|승인한 프로브| WEB & APP & PIPE & DB & DC & FW
    FW[FW01 라우팅·VPN과 구간 정책]
```

| 출발지 | 목적지 | 포트와 정책 |
|---|---|---|
| 내부 사용자/VPN | WEB01 | TCP 443 공식 서비스. 8080 시연과 8081 CRL은 목적별 정책 |
| 내부 사용자 | DC01 | DNS 53, 내부 DNS 대상 |
| WEB01 | APP01 | 내부 Nginx TCP 8001에서 APP 8000 루프백으로 연결. WEB에서 APP OpenAPI 200 확인. 세션을 활성화하기 전 내부 TLS 경로 검토 |
| APP01·PIPE01 | DB01 | TCP 5432. DB별 HBA, SCRAM과 TLS, 역할별 최소 권한. WEB01은 DB 허용 목록에서 제외 |
| APP01 | DC01 | AD 선택 시에만. 관측된 389는 DNS 서비스 광고. 실제 인증은 승인된 LDAPS 또는 보안 방식의 종단 검증 이후 |
| MON01 | 서버 및 서비스 | 승인한 exporter 9100·9187 및 지정 상태 경로. 신규 UI probe는 443에서 MON01 주소를 허용 |
| PIPE01 | 버킷·임베딩 | 코드 의존성이 존재. 주소·포트는 승인된 배포 설정에서 조회 |
| 관리자 | 관리 대상 | 기존 SSH 별칭과 승인된 Windows·OPNsense 관리 경로 |

WEB01이 APP01·DB01로 향하는 경로는 ens33의 같은 서브넷 링크를 사용한다. FW01을 통과한다고 전제할 수 없으므로 호스트 방화벽과 Docker 필터, APP01의 Nginx, DB01의 HBA를 함께 대조한다. WEB→DB 차단은 별도의 연결 증빙이 필요하다.

## WEB과 APP의 계약

- WEB01은 기존 Jinja2·HTMX와 자산을 제공한다. APP01 이미지는 rag_api와 rag_shared만 복사한다. WEB 이미지에는 UI와 WEB 전용 의존성을 설치한다.
- 검색·QA·원문은 기존 HTTP 계약을 사용한다. WEB 전용 GET /api/v1/ui/context는 활성 부서 목록, 인증 상태, 승인 계정의 UUID·역할·부서, 세션 유휴 시간 및 워크플로우 권한을 반환하며 공유 캐시를 금지한다. 공개 OpenAPI 목록은 유지한다.
- 공개 검색과 원문 접근 범위는 APP에서 결정하고 QA는 승인 계정을 요구한다. 연결을 재사용하고, 매 요청의 `__Host-upmutok_session`과 Bearer 자격 증명을 전달한다. 역할·부서·사용자 지정 헤더는 전달 허용 목록에 없다. API 응답 쿠키는 공유 클라이언트에 저장하지 않는다. 웹 폼 POST는 동일 출처 확인을 거친다.
- 연결 3초, 일반 API 전체 95초, readiness 5초, JSON 최대 8 MiB를 적용한다. 요청 ID·APP trace·경과 시간·응답 상태를 연결해 기록한다. 검색 Fallback, 외부 사례, 인용·버전 전환 및 오류 HTML 조각을 보존했다.
- LOCAL은 기존 v2.2 후보의 비밀번호 해시, 세션, 로그인 실패·잠금·IP 제한 및 `rag_auth` DDL을 사용한다. AD는 기업이 선택할 경우에만 DC01 연계와 그룹·부서·계정 매핑을 검증한다. 최신 dev의 APP은 기본 비로그인 모드다. 실제 로그인·가입 승인·관리자 기능과 인증 Cookie의 발급·종료·CSRF 검증은 인증 후보의 후속 통합 범위다. 시연은 격리 플래그로 제공한다.

## UI PR 통합과 Plane

| PR | base → head, 확인 SHA | 범위와 상태 |
|---|---|---|
| [#26](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/26) | dev → feat;#25, 4717030 | 열림, 30파일. fallback·시연 비밀번호 수정 포함. 변경 요청 재리뷰 필요. 해당 SHA APP/RAG/Database CI 성공 |
| [#34](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/34) | feat;#25 → feat;#33, c707898 | 초안, CSS 1파일. 현재 head 리뷰·PR 워크플로 없음 |
| [#39](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/39) | feat;#33 → feat;#38, 7417c57 | 초안, 시연 흐름 7파일. 현재 head 리뷰·PR 워크플로 없음 |
| [#43](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/43) | feat;#38 → feat;#42, ad42ca2 | 열림, 가입 메뉴 등 7파일. 현재 head 리뷰·PR 워크플로 없음 |
| [#77](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/77) | dev → feature/chatbot-ui, 64f9d5d | 열림, 정적 시안 4파일. RAG CI 성공 및 자격증명 폼 변경 요청. 후보에서 제외 |
| [#85](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/85) | dev → feature/upmutok-login-v21, bbcd37a | 종료·미병합, 92파일. APP CI 실패, RAG/Database CI 성공. 기존 v2.2 LOCAL 후보를 재사용 |
| [#102](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/102) | feat;#42 → feature/upmutok-main-search, 92818a9 | 열림, 운영 검색·원문·인용 8파일. 현재 head 리뷰·PR 워크플로 없음 |

dev와 최신 #26은 fast-forward 가능했다. #102는 초기 #26과 #34·#39·#43을 포함한다. 최신 #26과 #102 사이 7개 파일의 실제 충돌을 해결했다. #102의 화면과 #26의 검토 수정을 합쳤고, #102의 로그인 제한을 APP의 기존 공개 검색·원문 정책에 맞췄다. 선행 PR을 먼저 운영에 반영하면 APP에 UI가 한 차례 배포되므로 이번에는 격리 분리 후보를 검증했다.

기존 변경 검토 순서는 #26 → #34 → #39 → #43 → #102다. 팀 변경이 먼저 병합되면 남은 역할 분리 diff만 후속 검토한다. PIPE는 기존 [#64](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/64) 계열 스키마·접수·워커 코드와 별도 운영 설정을 검토한다.

Plane에서 본인 할당 45개를 조회했다. 기존 MLO01FINAL-42 UI, -65/-75 인증, -76/-77 파이프라인, -82/-83/-84 DB 접근·복구, -94 파이프라인 문서, -96 인증 설계, -97 운영 문서, -99/-100/-101 운영·보안, -102 CI/CD, -104 모니터링, -105/-106 DB 운영과 마이그레이션에 증빙을 연결할 수 있다. -88은 #85 검토 Done이다. Plane 신규 생성이나 상태 변경은 없었다.

## 배포와 후속 검증

- WEB은 GitHub-hosted CI에서 변경 범위를 판정한다. 검토한 dev/main의 수동 발행 결과를 Digest로 지정해 pull한다. [WEB 배포·복구](../infra/web/README.md)
- APP과 DB는 기존 Pull 타이머와 승인 기록, Linux 검사, 스모크 및 백업·롤백 절차를 유지한다. [APP 운영](../infra/app/README.md) · [DB CI/CD](../infra/database/db-cicd.md)
- PIPE는 별도 브랜치에서 intake와 opt-in worker를 구성한다. 실제 적재, 재시도·재시작·중복 억제와 v2.2 최소 권한을 일회용 DB·버킷에서 검증한 뒤 승인한 Digest를 pull한다.
- MON은 기존 수동 main CD와 runner를 유지한다. 현재 CD는 최초 설치용 site.json 부재 조건이 있다. 기존 사이트 업데이트는 운영 Runbook을 따르고 WEB용 probe 두 개만 승인된 환경에서 추가한다. RAG 지연·오류율, PIPE 큐 및 배포 지표는 실제 exporter 연결이 남았다. [MON 운영](../infra/monitoring/README.md)
- FW01과 DC01의 설정 백업·오프라인 검증 및 실제 ruleset 대조는 관리자 경로에서 진행한다. 기존 필수 검사의 운영 branch protection 목록은 관리자 조회가 필요하다. 새 PR 검사는 GitHub-hosted runner를 사용한다.
- 남은 최종 리허설은 Linux 이미지 실행·Nginx, 서비스 공식 도메인 브라우저, 실DB·LLM·LOCAL/AD 로그인·로그아웃·가입·승인, 운영 방화벽 차단, v2.1/v2.2 호환 및 복구다. 전환·방화벽·DB·인증서 변경은 각 운영자 승인을 받는다.

## 실행한 시험

| 시험 | 결과 |
|---|---|
| WEB 화면과 HTTP 경계 | 7건 통과. 별도 TCP 리스너로 WEB과 APP을 실행하여 HTTP 연결 재사용과 실제 APP 라우터·오류 처리기를 검증했다. DB와 모델 결과는 고정 시험 데이터 사용 |
| 독립 실행과 통합 계약 | APP 소스·공용 모듈·DB 드라이버가 없는 WEB 전용 환경에서 6건 통과. 합동 후보에서 공개 OpenAPI·패키지 경계 6건 및 WEB 7건 통과 |
| Chrome 격리 시나리오 | 기존 자산, HTMX 검색·Fallback·인용 이동·QA 인증 안내 통과. JavaScript 없이 겹치던 검색/QA 폼을 수정했고, 기본 검색 폼 제출과 시연 로그인 입력의 URL·요청 본문 제외를 재검증했다 |
| WEB 기능·장애 | 위 시험에 공개 검색·외부 사례·Fallback·페이지 방식 폼·권한 없는 원문·인용·QA 로그인 제한·Cookie 분리/변조·헤더 무시·CSRF·타임아웃·업스트림 중단·DB 오류 응답·잘못된 JSON·8 MiB 제한 포함 |
| APP 백엔드 회귀 | 기준 dev와 WEB 후보 각각 1,100 통과, 339 건너뜀, 동일한 3 실패. 기존 Windows 경로 구분자 2건과 감사 쓰기 종료 시험 1건 |
| APP Pull 배포 시험 | Windows에서 독립 스모크 3건 통과. Linux 전용 fcntl을 쓰는 시나리오 2개는 Windows에서 모듈을 불러오지 못했다 |
| PIPE 검사 | 88건 통과, 시험 DB/DDL이 필요한 44건 건너뜀. intake·worker Compose 렌더링 통과 |
| CI 분류 및 정적 검사 | 변경 분류 7건, WEB Compose config, JavaScript 문법 검사 통과 |
| MON 렌더링 | 기존 OfficeManLab CA 검증 설정과 신규 WEB의 200 전용 probe 렌더링 통과. HTTP URL 등록 거부 확인. 실제 MON01에서 PostgreSQL exporter의 pg_up이 1임을 조회 |
| Linux 이미지·운영 전환 | Docker Desktop 엔진이 응답하지 않아 Linux 이미지 실행, Promtool/Blackbox 실행, Nginx syntax 및 실제 롤백 리허설은 남아 있음 |
