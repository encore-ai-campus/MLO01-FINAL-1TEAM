# 업무톡 UI

저장소 루트에서 WEB 전용 Python 3.14 환경을 만든 뒤 실행합니다.

```sh
pip install -r infra/web/requirements.txt
export APP_API_ORIGIN=http://127.0.0.1:8000
export WEB_PUBLIC_ORIGIN=http://127.0.0.1:8010
uvicorn --app-dir apps ui.main:app --host 127.0.0.1 --port 8010 --no-access-log --no-proxy-headers
```

- `/ui`에서 문서 검색·AI 질문·원문을 이용합니다. 검색·답변·원문 갱신은 htmx가 같은 서버의 HTML 조각을 요청합니다.
- 격리 시연에서 `WEB_DEMO_ENABLED=true`를 지정하면 `/ui/demo`에서 직원·관리자 로그인, 가입 신청과 관리 화면을 볼 수 있습니다. 시연 상태는 브라우저에서 관리하며 새로고침하면 초기화됩니다.
- 답변 실패 화면은 `/ui/demo?qa=fail`에서 확인합니다. 열람 불가 화면은 직원으로 로그인한 뒤 주소 끝에 `#document/restricted-travel`을 붙여 확인합니다.
- 실제 검색과 원문 열람은 기존 API의 접근 범위를 따릅니다. 실제 AI 답변에는 승인된 사용자 인증이 필요합니다. 운영 로그인과 관리자 기능은 인증·관리 API가 연결되는 시점에 통합합니다.
- 검색과 QA 출처 배지는 API의 `doc_type`을 사용합니다.
- 정적 파일의 htmx는 2.0.11이며 배포 파일과 Zero-Clause BSD 라이선스를 함께 포함합니다.

전체 후보 검증 절차는 [7대 서버 전환 보고서](../../docs/server-boundaries.md)와 [WEB01 배포 절차](../../infra/web/README.md)를 참고하세요.
