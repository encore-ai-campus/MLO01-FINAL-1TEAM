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

## WEB01 캡처 질문과 법령 영향 검수

두 기능은 기본적으로 꺼져 있습니다. 아래 APP 경로와 추가 응답 필드는 선행 업무의 확인을 기다리는 **모의 시험용 계약**입니다. WEB에는 예시 답변이나 대체 데이터를 넣지 않습니다.

- MLO01FINAL-196은 로그인한 사용자의 AI 질문에서 `WEB_CAPTURE_ENABLED=true`로 시험합니다. PNG·JPEG 1장(최대 960 KiB), 질문, 선택 문서가 있으면 해당 ID만 `POST /ui/qa/capture`로 받습니다. WEB은 원래 파일명을 제거하고 APP `POST /api/v1/qa/capture`에 multipart 필드 `image`, `question`, 선택적 `doc_ids`를 전달합니다. 일반 질문과 PIPE 문서 등록 경로로 우회하지 않습니다.
- MLO01FINAL-189·191과 확인할 응답은 `recognition_failed`, `insufficient_evidence`, `answered`입니다. 답변은 기존 문장·인용 구조를 따르며, 서버가 권한을 확인한 사규 근거에 한해 `allowed: true`를 요구합니다. 미확인 출처나 끊긴 인용이 있으면 전체 답변을 숨깁니다. 실제 활성화 전 WEB·APP 프록시의 본문 제한과 디스크 버퍼링, 판독 실패·중단 시 원본 폐기 및 로그 잔존 여부를 별도 검증합니다. 브라우저의 요청 취소는 서버 처리 중단을 보장하지 않습니다.
- MLO01FINAL-199는 로그인한 검수 권한 보유 관리자에게 `WEB_EXTENDED_API_ENABLED=true`와 `WEB_LAW_IMPACT_ENABLED=true`일 때 표시합니다. 문서 관리 · 검수 → 법령 영향에서 APP `GET /admin/v1/review-tasks?task_type=law_impact`와 `GET /admin/v1/review-tasks/{task_id}`를 조회합니다. 목록과 상세의 대상·상태·판본 및 기존 `GET /admin/v1/documents/{doc_id}`의 현행 판본이 일치할 때만 비교합니다. 생성·승인·반려는 호출하지 않습니다. MLO01FINAL-182·185에서 이전·변경 법령과 대상 사규의 응답 형식 및 열람 범위를 확정해야 합니다.

저장소 루트에서 `PYTHONPATH=apps`로 WEB 시험을 실행합니다. [모의 응답과 회귀 시험](../../infra/web/tests/test_capture_impact.py)은 WEB 단위 시험에 포함됩니다. 별도 시험 환경에 Playwright와 Chrome이 있으면 `python infra/web/tests/browser_capture_impact.py <화면저장폴더>`로 두 화면을 확인할 수 있습니다. 브라우저 요청은 FastAPI TestClient로 전달하고 APP 응답은 MockTransport로 대체합니다. 실제 사용자 자료나 운영 서버를 사용하지 않습니다.
