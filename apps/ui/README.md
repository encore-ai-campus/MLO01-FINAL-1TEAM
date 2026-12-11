# 업무톡 UI (Enterprise v10.0 — 실서비스 연동)

저장소 루트에서 WEB 전용 Python 3.14 환경으로 실행합니다. 모든 화면은 목업이 아닌 실제 `rag_api`와 `rag_pipeline` HTTP API를 호출합니다.

## 실행 방법

```sh
pip install -r infra/web/requirements.txt
export APP_API_ORIGIN=http://127.0.0.1:8000
export PIPE_API_ORIGIN=http://127.0.0.1:8021
export WEB_PUBLIC_ORIGIN=http://127.0.0.1:8010
uvicorn --app-dir apps ui.main:app --host 127.0.0.1 --port 8010 --no-access-log --no-proxy-headers
```

## 주요 실서비스 라우트

- `/ui`: 비로그인 시 공개 문서 포털(PUBLIC ACL 검색·열람), 로그인 시 Role별 워크스페이스(문서·용어 검색, Tab AI 질문, 이전 자료 아카이브, 오답 신고, 원문 상세 뷰어)
- `/login`: `WEB_LOCAL_LOGIN_ENABLED=true` 환경의 사내 계정 로그인
- `/ui/documents/new`: 새 문서 직접 작성·파일 업로드 (`POST /admin/v1/ingestion/uploads` + 실시간 2초 폴링 상태 카드)
- `/ui/manager`, `/ui/manager/docs`, `/account-registration/team`: 부서 관리(대시보드 · 부서 문서 · 팀원 등록)
- `/ui/admin/documents`: 전사 문서 관리·검수(Diff 비교 · 승인 · 반려 · 열람 권한(ACL) · 문서 내리기)
- `/ui/admin/feedback`, `/account-registration/admin`, `/ui/admin/ojt`: 피드백 검수 · 계정 승인 · OJT 추천 질문 관리
- `/ui/admin/settings`: 활성 지식 패키지 조회 및 Danger Zone 3단계 전환(`GET /admin/v1/packs`, `PUT /admin/v1/packs/active`)
- `/ui/groupware` & `/ui/static/js/embed-widget.js`: 타 그룹웨어 호버 툴팁 FAB 및 실 API 연동 플로팅 위젯
