# WEB01 배포와 롤백

## 승인 전 격리 검증

APP01의 승인된 격리 API를 별도 인스턴스로 준비합니다. 개발 DB 또는 시드 DB를 사용하는 시험 인스턴스에는 운영 데이터와 인증 세션을 연결하지 않습니다. WEB 이미지의 실행 의존성은 `infra/web/requirements.txt`에 있습니다.

```sh
pip install -r requirements.txt -r infra/web/requirements.txt
PYTHONPATH=apps python -m unittest discover -s infra/web/tests -v
python -m unittest discover -s .github/scripts -v
python -m unittest discover -s infra/app/tests -v
docker build -f infra/web/Dockerfile -t upmutok-web:review .
docker build -f infra/app/Dockerfile -t rag-api:review .
bash infra/app/verify-image.sh rag-api:review
```

브라우저, 프록시, WEB, APP, 시험 DB를 연결한 뒤 로그인 전 검색, 로그인 후 QA, 원문 버전과 인용, 로그아웃, 만료 세션을 확인합니다. 문서 선택·해제는 QA의 `doc_ids` 전송으로 확인합니다. UI와 API 중지는 격리 인스턴스에서만 수행합니다.

LOCAL 계정 시연은 검증된 APP 내부 TLS와 별도 `rag_account_ops` 연결을 사용합니다. 계정 쓰기를 허용한 시험 환경에서 APP의 `AUTH_ACCOUNT_WRITES_ENABLED=true`를 설정하면, 부서장이 승인 대기 계정을 등록하고 전사관리자가 로그인 가능 상태로 승인할 수 있습니다. 초기 비밀번호는 등록 응답에서만 표시되며 대기 목록과 승인 응답에는 포함되지 않습니다. 최초 로그인 시 비밀번호 교체 상태와 교체 API, 초기 비밀번호 전달 절차는 별도 정책과 구현이 필요합니다.

계정관리 화면은 APP 세션 응답의 가용 여부와 쓰기 상태를 사용합니다. 로그인만 사용하는 구성에서는 계정관리 메뉴가 숨겨집니다. 읽기 전용 구성에서는 대기 목록을 볼 수 있으며 등록·승인 제출은 차단됩니다.

WEB01 Nginx는 외부 전달 헤더를 제거하고 실제 연결 주소만 WEB에 넘깁니다. Docker 구성의 WEB 릴리스 환경에서 `WEB_FORWARDED_ALLOW_IPS`에는 Nginx를 통해 접속했을 때 WEB 컨테이너가 보는 단일 피어 IP를 확인해 지정합니다. 루프백 리허설의 피어는 `127.0.0.1`입니다. WEB은 쓰기 요청에서 이 경로의 사용자 IP를 APP 내부 TLS로 전달하고, APP01은 기존 WEB 피어 제한을 적용합니다.

## 승인 후 적용 순서

보호된 `dev`에서 WEB 이미지 입력이 변경되면 WEB CI가 검증을 마친 뒤 GHCR 다이제스트와 발행 증명을 기록합니다. 수동 발행에는 기본 브랜치 `main`에 WEB CI 워크플로가 필요합니다. 3단계는 선택한 릴리스의 발행과 배포 승인을 확인한 뒤 적용합니다.

1. APP API를 먼저 릴리스하고 기존 APP Pull 배포의 사전 검사 및 복구 절차를 적용합니다. WEB01에서 APP의 `/api/v1/ui/context`와 기존 검색 API 연결 상태를 읽기 전용으로 확인합니다. 인증을 켜는 릴리스는 APP 서버 간 인증 전송 경로와 APP의 CSRF 검증을 함께 확인합니다.
2. WEB01의 현재 Nginx 가상 호스트 파일과 심볼릭 링크, 8080 시연 서비스, 8081 CRL 설정, 이전 릴리스의 Compose 파일과 이미지 Digest를 보호된 로컬 경로에 기록합니다. 최초 WEB 배포는 Docker가 관측되지 않은 WEB01에 런타임을 마련하는 별도 승인이 필요합니다.
3. 보호 브랜치의 WEB CI 발행 결과에서 커밋과 SHA-256 Digest를 기록합니다. 검토한 `ghcr.io/encore-ai-campus/mlo01-final-1team/upmutok-web@sha256:…`을 WEB 릴리스 환경 파일의 `WEB_IMAGE`로 지정합니다. `APP_API_ORIGIN`은 검증한 내부 origin을, `WEB_PUBLIC_ORIGIN`은 공식 HTTPS origin을 사용합니다. 배포 관리 경로의 레지스트리 읽기 자격 증명은 서버에서 관리합니다.
4. WEB01에서 대상 호스트와 루프백 주소를 확인합니다. 승인된 릴리스 환경 파일을 명시하여 `docker compose --project-name upmutok-web --env-file RELEASE_ENV -f infra/web/compose.yml config --quiet`, `pull`, `up -d --no-build --wait`를 순서대로 실행합니다. HTTP Host를 공식 도메인으로 맞춰 `127.0.0.1:8010`의 `/healthz`, `/readyz`, `/ui`를 점검하고 설치된 이미지와 Digest를 대조합니다.
5. `web01-ui-candidate.conf`에 `app01.ad.officemanlab.com`과 `8443`을 렌더링합니다. `APP_API_ORIGIN=https://app01.ad.officemanlab.com:8443`, `APP_API_CA_HOST_FILE=/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt`를 사용합니다. Nginx도 같은 OfficeManLab Internal Root CA를 사용하며 기존 WEB 공개 HTTPS 인증서와 CA 설정은 유지합니다. 승인 후 UI 프록시 snippet과 후보 가상 호스트를 설치하고 `nginx -t` 통과 후 reload합니다. 공개 검색 API, 인증서 SAN과 CA 신뢰, 정적 파일, MON01 전용 상태 경로 및 기존·내부 CRL을 확인합니다. 8080 시연 서비스는 기존 운용 절차를 따릅니다.
6. 승인자, 실행 시각, 이전·신규 커밋과 Digest, Compose와 Nginx 변경 파일, 양쪽 HTTP 점검 및 MON01 결과를 기록합니다. 앱 요청 로그의 `request_id`와 `app_trace_id`를 연결해 오류를 확인합니다.

## 실패 시 복구

- 공식 Nginx 경로 전환 전 실패하면 이전 Digest와 환경 파일로 Compose를 복구하거나 최초 후보 인스턴스만 종료합니다.
- 경로 전환 후 실패하면 먼저 백업한 활성 가상 호스트를 되돌려 `nginx -t` 후 reload합니다. 이전 HTTPS 응답, 8080 시연 경로와 CRL을 다시 확인한 다음 후보 Compose를 중지하거나 이전 Digest를 적용합니다. 신규 UI는 신규 APP context API를 사용하므로 APP을 되돌릴 때도 WEB 경로를 먼저 복구합니다.
- MON01의 UI 프로브는 전환 확인 후 기존 `site.json`에 승인된 URL 두 개를 추가합니다. 복구 시 이전 사이트 설정을 복원하고 기존 MON01 배포 절차로 다시 검사합니다.

## WEB 이미지 발행 확인

보호된 dev에 정상 push되고 WEB 이미지 입력이 바뀐 경우에만 자동 발행한다.
API 계약만 바뀐 경우 WEB 검증과 발행 결과를 구분한다. 워크플로 파일 변경만으로 발행하지 않는다.
최초 이미지가 없거나 변경 없는 WEB을 특정 dev 커밋에 맞춰야 할 때는 독립 검토 후 아래 경로를 사용한다.

1. dev에 SHA 검증을 먼저 반영하고 기본 브랜치 main에 같은 파일명과 입력으로 수동 실행을 등록한다.
2. Actions에서 `web-ci.yml`의 Run workflow를 선택하고 실행 브랜치를 보호된 dev로 지정한다. 검토한 소문자 16진수 40자리 SHA를 `expected_sha`에 입력한다.
   CLI를 사용하면 `gh workflow run web-ci.yml --ref dev -f expected_sha="$REVIEWED_SHA"`로 요청한다.
   입력값이 실행 SHA와 다르거나 보호된 dev 이외의 브랜치를 선택하면 수동 실행은 오류로 종료된다. 브랜치가 이동했다면 새 SHA를 다시 검토한다.
   요약에는 검증 전용 이벤트, 강제 push, 브랜치 생성 등 미발행 사유가 표시된다. 발행 가능 표시는 발행 성공을 보장하지 않는다.
3. validate와 Publish reviewed WEB image가 모두 성공하고 발행 증빙의 source_sha, image, digest가 일치하는지 확인한다.
   검증된 digest를 별도 배포 승인에 사용한다. 이 워크플로는 서버를 전환하지 않는다.

## WEB01·WEB02 공통 LOCAL 로그인

현재 개발·시연 기준은 **WEB01**이다. 공식 주소는 `https://officemanlab.com`이며,
WEB01에서 APP01로 연결할 때는 승인된 내부 TLS 경로(`8443`)를 사용한다.
**WEB02 전용 경로(`8444`)의 보완과 전환은 보류한다.** 기존 설정은 유지하며,
WEB01에서 확인한 로그인과 QA 전달 결과를 WEB02의 검증 근거로 사용하지 않는다.

같은 이미지에서 `WEB_PUBLIC_ORIGIN`과 `APP_API_ORIGIN`을 호스트별로 지정한다. APP의
`AUTH_PUBLIC_ORIGIN`은 현재 단일 주소만 비교한다. 도메인이 다르면 해당 Origin을
승인한 APP 리스너를 각각 사용한다. WEB02 전용 리스너에 WEB01을 임의로 추가하지 않는다.
브라우저에 DB 연결이나 인증 모드 선택을 제공하지 않는다.

- 공식 `WEB_PUBLIC_ORIGIN=https://officemanlab.com`은 항상 로그인을 요구한다.
  격리 사본에서 다른 주소로 시험할 때만 `WEB_LOGIN_REQUIRED=true`로 같은 정책을 선택할 수 있다.
  Compose는 이 변수를 UI 컨테이너에 전달하며 미설정 또는 빈 값이면 `false`를 사용한다.
  이 값으로 공식 주소의 보호를 해제할 수 없다. 실제 LOCAL 로그인은 별도 변수
  `WEB_LOCAL_LOGIN_ENABLED`를 사용하고 기본값은 `false`다.
  사용자가 보낸 Host나 임의 쿠키로 정책을 선택하지 않는다. 비활성 또는 장애 시 503을 유지한다.
- 공식 HTTPS 서버에서 기존 루트 rewrite 또는 후보의 `302 /ui`를 제거한 후
  `web01-local-auth.conf.example`의 원본 URI 전달을 사용한다. 기존 인증서·망 제한·
  MON01 접근 정책은 유지한다. 구 주소용 후보 파일을 운영 서버에 통째로 적용하지 않는다.
  로그인과 로그아웃은 POST, 세션 확인은 GET만 APP에서 처리한다. Origin과 Cookie를 보존한다.
- `/`와 `/login`은 APP 세션이 없으면 동일한 로그인 HTML을 반환한다. 세션이 유효하면
  `/ui/groupware`로 이동해 세션과 UI context를 재확인한다. 세션이 없는 보호 화면은
  로그인으로 이동하며 보호 요청은 401이다. 장애 시 데모나 그룹웨어로 우회하지 않는다.
  `/readyz`는 APP 세션 조회 계약과 UI context를 함께 검사한다. 성공 여부를 리디렉션으로 판단하지 않는다.
- 별도 공개 검색 계약인 `POST /api/v1/search/documents`와 비공식 공개 포털 설정은 유지한다.
  로그인 화면은 업무 API를 호출하지 않는다. 공식 호스트의 `/ui/guest/search`도 세션을 요구한다.
  승인 후 전환 시 모니터링은 비로그인 로그인 폼과 보호 경로의 응답을 구분한다.
- LOCAL DB 권한과 APP 세션 발급을 승인받고 해당 호스트의 TLS 프록시에서 login·logout
  POST와 me GET을 검증한 뒤 `WEB_LOCAL_LOGIN_ENABLED=true`로 설정한다.
- `WEB_APPLICATION_STATUS_ENABLED`는 기본 false다. APP과 두 프록시가
  `POST /api/v1/auth/applications/status`를 제공하도록 승인된 환경에서만 이 경로를
  허용 목록에 추가하고 true로 설정한다. 가입·승인 쓰기는 별도로 비활성 상태를 유지한다.
- 로그인 폼은 `_local_login.html`, 화면 이벤트는 `login.js`, 인증 통신은 `local-auth.js`,
  로그아웃·세션 만료·탭 동기화는 `session.js`에서 관리한다. 쿠키는 APP이 설정한다.
  브라우저는 HttpOnly 값을 읽지 않고 같은 출처의 `/api/v1/auth/me`에서 사용자 UUID를 확인한다.
- 격리 회귀 검증은 WEB·APP 의존성, Playwright, Chrome, OpenSSL이 있는 관리 PC에서
  `PYTHONPATH=apps python infra/web/verify_local_login.py`로 실행한다. 임시 TLS와
  합성 세션을 사용하며 외부 브라우저 요청은 차단한다. 화면은 임시 폴더 또는
  `WEB_SCREEN_DIR`에 저장한다. 별도 포털 회귀 시험에는 `--portal`을 붙인다. 운영 DB, 잠금 횟수, 감사 이력 검증은 별도로 수행한다.

### LOCAL 세션 계약과 격리 점검

- 로그인 필수 환경에서 익명 `/readyz`는 APP의 익명 401과 `/api/v1/ui/context`의 `authenticated=false`, 명시적인 null 필드 `account_user_id`, `account_role`, `account_dept`를 확인한다. 이전 APP의 누락 응답과 서비스 장애는 준비 실패다. 로그인 비활성 공개 포털의 기존 계약은 유지한다.
- 인증된 WEB은 APP이 제공한 네 역할을 그대로 사용한다. `new_hire`에게 별도 관리 권한을 부여하지 않는다. 일반 폼의 세션 만료는 303으로 로그인 화면에 연결한다. API와 HTMX는 401을 유지한다.
- `session_idle_s`는 서버의 유휴 설정이다. 문서 상태 조회, 탭 복귀와 만료 확인은 `X-Upmutok-Session: observe`로 세션을 읽는다. APP은 만료된 세션을 거부하고 유효한 세션에만 남은 시간을 반환한다. 사용자 동작이 있는 경우만 활성 확인으로 만료를 연장한다. 일시적 확인 장애는 현재 탭을 가린 채 입력과 첨부를 보존한다.
- 로컬 시험 명령은 저장소 루트에서 `PYTHONPATH=apps python infra/web/verify_local_login.py`, 같은 명령에 `--portal` 추가, `python infra/web/verify_web01_tls.py`다. 마지막 시험은 종료 상태인 WEB02의 예시도 루프백에서만 검증한다. 실제 운영 전환은 별도 승인 대상이다.

### PC 경로 전환 (MLO01FINAL-154)

기본값은 기존 주소다. 격리 검증을 마친 WEB 이미지, 같은 버전의 화면과 정적 파일,
계정 중계기, 프록시를 함께 준비한 뒤 WEB_CANONICAL_PATHS=true를 전달한다.
공식 도메인에서는 세션 검증을 유지한다. 별도 시험 도메인은 WEB_LOGIN_REQUIRED=true로 보호한다.
LOCAL 활성화에는 별도로 WEB_LOCAL_LOGIN_ENABLED=true와 인증 APP 및 DB가 필요하다.
세 플래그는 소문자 true로 구분한다.

- 기존 보호 설정에 infra/reverse-proxy/web01-canonical.conf.example의 위치를 대조한다.
  기존 /ui 경로도 WEB으로 전달한다. 루트 rewrite와 데모 경로를 열지 않는다.
  /api/v1/auth/login, logout, me 외에 내부 APP 및 /admin/v1 경로를 Nginx에 추가하지 않는다.
- GET 북마크는 /home, /search, /chat, /documents, /manager 및 /admin 하위로 이동한다.
  허용된 조회 인자만 유지한다. POST, HTMX, 작업 조회 및 정적 파일은 리디렉션 없이 처리한다.
  /erp와 공개 포털은 기존 세션 정책을 따른다. 작업 조회와 계정 API는 HTML 로그인 이동을 사용하지 않는다.
- 프로필과 비밀번호 변경은 PC 화면의 profile_open 및 #change-password 지원을 전제로 한다.
  /manager/members, /admin/users는 계정 목록을 공유하며 부서장과 관리자 역할을 구분한다.
  계정 목록과 비밀번호 변경은 별도 계정 중계 모듈이 없는 빌드에서 404로 닫힌다.
  /password/setup은 최초 설정 중계가 설치된 환경에 한정한다.
- 적용 전 Nginx 검사와 WEB 회귀 시험, 두 포털 정책, 요청 출처, 세션 만료, 권한별
  접근, 업로드와 조회를 확인한다. 구주소 308을 영구 캐시한 브라우저도 고려해 복귀 시
  새 주소의 보호 경로를 함께 유지하거나 정적 대기 화면으로 차단한다.
  이전 인증 이미지와 프록시, 정적 파일을 같은 세대로 복원한다. 익명 시연 화면으로 복귀하지 않는다.

### 주소 전환 검수와 비상 차단

- 끈 환경은 기존 주소 검사를 유지한다. 켠 환경은 /ui의 첫 응답이 308이고
  Location이 /search인지 리디렉션을 따라가기 전에 확인한다. 이어서 공식 도메인의
  익명 /search는 303 /login, /login은 200이어야 한다. /password-setup은 인자 없이
  GET으로만 임시 이동한다. 최초 설정 경로에는 접근 로그를 남기지 않는다.
- 부서장·관리자 다섯 주소에서는 역할을 먼저 확인한다. 계정 중계와 디렉터리 화면이
  함께 설치된 경우에만 /home?workspace=accounts로 이동하고 실제 people-center가
  표시돼야 한다. 일반 직원·신입은 403이다. 계정 UI가 없으면 신규 목록은 404이며
  기존 신청과 심사 폼은 자체 권한 검사를 유지한다.
- 인사 심사는 지정된 심사 정책을 연결한 경우에만 노출한다. 표시 조건만으로 권한을
  부여하지 않는다. 프로필과 질문 모드, 비밀번호 창의 실제 인수는 대응 템플릿과
  세션 모듈을 함께 검증한다. 설정 팩 상태 GET의 세션 만료는 401, 일반 변경 폼은
  303 /login이다. HTMX·JSON에는 로그인 HTML을 보내지 않는다.
- 장애 시 보호된 정적 대기 설정의 / 및 /login만 노출하고 /home, /search, /chat,
  /admin/documents를 포함한 업무·인증 경로를 503 또는 기존 차단 응답으로 닫는다.
  생존 및 준비 검사를 별도로 보존한다. nginx -t 통과 후 승인된 reload를 수행한다.
  이전 WEB 플래그만 끄지 않는다. 대기 화면에서 이름과 암호 전송이 불가능한지 확인한다.
