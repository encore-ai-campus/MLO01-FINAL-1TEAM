# 업무톡 UI (Enterprise v10.0 — 실서비스 연동)

저장소 루트에서 WEB 전용 Python 3.14 환경으로 실행합니다. 연결된 화면은 `rag_api`와 `rag_pipeline` HTTP API를 호출합니다. 선행 계약이 필요한 기능은 화면에서 연동 상태를 표시합니다.

## 실행 방법

```sh
pip install -r infra/web/requirements.txt
export APP_API_ORIGIN=http://127.0.0.1:8000
export WEB_PUBLIC_ORIGIN=http://127.0.0.1:8010
uvicorn --app-dir apps ui.main:app --host 127.0.0.1 --port 8010 --no-access-log --no-proxy-headers
```

문서 등록이 필요한 경우 WEB에서 접속 가능한 PIPE 내부 HTTPS origin과 검증된 사설 CA를 지정합니다. 리스너의 포트는 환경에 맞춰 지정합니다.

```sh
export PIPE_API_ORIGIN=https://pipe01.ad.officemanlab.com:8443
export PIPE_API_CA_FILE=/path/to/verified-internal-root-ca.crt
```

Compose에서는 같은 `PIPE_API_ORIGIN`을 릴리스 환경 파일에 지정하고, APP과 PIPE가 같은 사설 CA를 쓰면 `infra/web/compose.yml`과 `infra/web/compose.internal-tls.yml`을 함께 사용합니다. 내부 TLS 설정의 `APP_API_CA_HOST_FILE`을 컨테이너에 읽기 전용으로 마운트하며 PIPE도 그 CA를 사용합니다. [PIPE 내부 프록시 예제](../../infra/reverse-proxy/pipe01-internal-tls.conf.example)는 WEB01에서만 접근 가능한 `GET /healthz`를 포함합니다. PIPE를 비워 두거나 상태 검사에 실패하면 작성 화면에서 등록이 비활성화되고 초안은 계속 저장할 수 있습니다.

`WEB_EXTENDED_API_ENABLED=true`는 APP의 문서 권한 응답과 연결된 기능을 검증한 배포에서 사용합니다. 이 모드에서 권한 응답이 누락되면 등록·검수를 허용하지 않습니다. 업무 팩은 관리자에게 조회만 제공하며 전환에는 APP의 서버 재인증 계약이 필요합니다.

## 주요 실서비스 라우트

- `/ui`: 비로그인 시 공개 문서 포털(PUBLIC ACL 검색·열람), 로그인 시 Role별 워크스페이스(문서·용어 검색, Tab AI 질문, 이전 자료 아카이브, 오답 신고, 원문 상세 뷰어)
- `/login`: `WEB_LOCAL_LOGIN_ENABLED=true` 환경의 사내 계정 로그인
- `/ui/documents/new`: 새 문서 직접 작성·파일 업로드 (`POST /admin/v1/ingestion/uploads` + 실시간 2초 폴링 상태 카드)
- `/ui/manager`, `/ui/manager/docs`, `/account-registration/team`: 부서 관리(대시보드 · 부서 문서 · 팀원 등록)
- `/ui/admin/documents`: 전사 문서 관리·검수(Diff 비교 · 승인 · 반려 · 열람 권한(ACL) · 문서 내리기)
- `/ui/admin/feedback`, `/account-registration/admin`, `/ui/admin/ojt`: 피드백 검수 · 계정 승인 · OJT 추천 질문 관리
- `/ui/admin/settings`: 관리자 업무 팩 조회(`GET /admin/v1/packs`)
- `/ui/groupware`: 업무톡 내부 플로팅 위젯. 외부 그룹웨어의 iframe 연동은 허용 출처 및 인증 계약 승인 후 활성화할 수 있습니다.
