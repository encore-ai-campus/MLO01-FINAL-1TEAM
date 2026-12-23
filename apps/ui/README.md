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

### 문서 개정 선행 조건

`WEB_DOCUMENT_REVISION_ENABLED`의 기본값은 `false`입니다. [GitHub PR #145 — [Feature] 문서 관리 API — 조회 · 바로 바꾸는 변경 12개](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145)의 APP 관리 상세 API와 해당 릴리스의 DB 권한이 선행됩니다. 승인된 APP이 같은 세션으로 `GET /admin/v1/documents/{doc_id}`를 제공하고 WEB에서 해당 경로에 접근할 수 있어야 합니다. 허가된 계정의 기존 소관·등급·열람 부서와 권한 밖 문서의 거부 응답, PIPE 접수를 격리 검증한 뒤에만 WEB 릴리스 설정에 `WEB_DOCUMENT_REVISION_ENABLED=true`를 명시합니다.

꺼져 있으면 관리자 문서 목록의 편집 버튼을 비활성화하고 직접 개정 화면과 개정 제출을 차단합니다. 켜져 있어도 화면 진입과 제출 때마다 APP 상세를 재확인합니다. 404·권한 오류·비정상 응답이면 PIPE 접수 없이 종료합니다. 개정에는 기존 부서 집합만 허용하며 권한 변경은 별도 관리 절차를 따릅니다. 신규 등록과 개정은 별개입니다. 개정 지원이 사라지면 설정을 다시 끄고 기존 WEB 배포 절차로 반영합니다.

`WEB_EXTENDED_API_ENABLED=true`는 APP의 문서 권한 응답과 연결된 기능을 검증한 배포에서 사용합니다. 이 모드에서 권한 응답이 누락되면 등록·검수를 허용하지 않습니다. 업무 팩 변경은 HTTPS의 LOCAL 전사 관리자에게만 허용합니다. WEB은 5분 내 1회 사용할 수 있는 폼을 확인하고 APP의 `POST /admin/v1/packs/reauth`로 현재 계정의 비밀번호를 재확인합니다. APP은 같은 사용자·세션·변경 내용에만 유효한 30초 일회용 확인값을 발급합니다. WEB은 이 값을 브라우저에 보내지 않고 `PUT /admin/v1/packs/active` 요청의 X-Pack-Reauth 헤더로만 전달합니다. 두 경로에서 비밀번호와 확인값을 기록하지 마세요. 확인값과 폼은 프로세스 메모리에만 유지됩니다. 현행 단일 워커가 재시작하거나 요청이 다른 워커로 가면 새로고침 후 재인증해야 합니다. 다중 워커 전환 전에는 원자적 소비가 가능한 공유 저장소가 필요합니다.

## 주요 실서비스 라우트

- `/ui`: 비로그인 시 공개 문서 포털(PUBLIC ACL 검색·열람), 로그인 시 Role별 워크스페이스(문서·용어 검색, Tab AI 질문, 이전 자료 아카이브, 오답 신고, 원문 상세 뷰어)
- `/login`: `WEB_LOCAL_LOGIN_ENABLED=true` 환경의 사내 계정 로그인
- `/ui/documents/new`: 새 문서 직접 작성·파일 업로드 (`POST /admin/v1/ingestion/uploads` + 실시간 2초 폴링 상태 카드)
- `/ui/manager`, `/ui/manager/docs`, `/account-registration/team`: 부서 관리(대시보드 · 부서 문서 · 팀원 등록)
- `/ui/admin/documents`: 전사 문서 관리·검수(Diff 비교 · 승인 · 반려 · 열람 권한(ACL) · 문서 내리기)
- `/ui/admin/feedback`, `/account-registration/admin`, `/ui/admin/ojt`: 피드백 검수 · 계정 승인 · OJT 추천 질문 관리
- `/ui/admin/settings`: 관리자 업무 팩 조회(`GET /admin/v1/packs`)
- `/ui/groupware`: 업무톡 내부 플로팅 위젯. 외부 그룹웨어의 iframe 연동은 허용 출처 및 인증 계약 승인 후 활성화할 수 있습니다.
