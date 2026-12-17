# LOCAL 최초 비밀번호 설정 검토안

기준은 v10 WEB 통합 후보 ef4e97c다. 강한솔의 5278699, f1534fc, 9e2088d에서 LOCAL API, 토큰 검증 및 HR 신청 권한과 시험을 선별 재사용했다. 원본 브랜치와 DB 제안은 유지한다. 이 변경은 운영 계정관리 쓰기를 활성화하지 않는다.

## 계정 상태와 권한

| 단계 | DB와 접근 |
|---|---|
| 부서장 신청 | 기존 user_account 구조상 이 시점에 UUID를 예약하고 pending 행을 만든다. 초기 암호는 발급하지 않는다. |
| 관리자 또는 주부서 HR 부서장 승인 | 직원·신입 권한과 배정 부서를 결정한다. approved_at을 기록하고 해시는 NULL이다. 로그인과 세션 발급은 불가하다. |
| 발급 | 승인된 LOCAL 계정에 한해 담당 부서장 또는 관리자가 24시간 유효한 링크를 발급한다. 재발급은 직전 링크를 무효화한다. |
| 본인 최초 설정 | 토큰 소비와 암호 해시 저장 및 active 전환을 한 트랜잭션으로 처리한다. 중복 완료는 거부한다. 자동 로그인하지 않는다. |
| 정상 이용 | 기존 LOCAL 로그인·세션 폐기와 문서 권한 계약을 유지한다. AD 모드는 대상에서 제외한다. |

전용 인사 원본 테이블로 신청과 물리 계정 생성을 분리하는 변경은 포함하지 않는다. 기존 활성 사용자의 초기 암호 발급 여부는 해시·로그인 시각으로 추정하지 않는다. 발급 감사와 UUID를 대조한 LOCAL 승인 목록에 한해 기존 세션을 폐기하고 별도 재설정을 진행한다. 이 후보는 기존 활성 사용자를 일괄 갱신하지 않는다.

## 운영 전제

- 기존 AUTH_MODE=local과 동일 DB의 rag_auth 및 함수 실행 전용 rag_account_ops를 분리한다. 01 담당 DB 사전검사, HBA와 함수·열별 권한 및 토큰 테이블 직접 접근 금지 확인이 필요하다. 계정관리 쓰기는 기본 false다. 승인된 AUTH_SETUP_PASSWORD_MIN_LENGTH가 필요하며 격리 비품은 12자를 사용했다. 최대 UTF-8 72바이트다.
- 4인자 register와 setup_list, setup_issue, setup_token, setup_limit, approve, review_application이 필요하다. 구형 5인자 register가 남아 있으면 쓰기 기동을 중단한다. 기존 제안 SQL 번호는 v2.4와 충돌하므로 운영에 재생하지 않는다. 역할·조직 변경과 계정관리 롤백은 DBA가 별도 검토한다.
- 로그인 및 로그아웃은 기존 경로를 유지한다. WEB의 /account-registration/password-setup과 발급·재발급 폼, /password-setup과 JSON verify·complete만 LOCAL HTTPS 사이트에 포함한다. infra/reverse-proxy/web01-local-auth.conf.example은 예시이며 기본 웹 사이트에 자동으로 포함되지 않는다. APP 설정 API는 외부에 직접 노출하지 않는다. 페이지는 링크 fragment를 즉시 지우고 익명 POST 본문으로만 전달한다. 응답은 no-store, no-referrer로 제한하고 인증·토큰 요청 본문이나 발급 응답의 로그·추적 수집을 금지한다. 개인 전달 채널과 링크 복사 정책을 승인해야 한다.
- WEB의 password_setup_available 플래그가 누락되면 등록·승인·발급을 차단한다. 전환 시 기존 WEB 인스턴스가 신규 API를 호출하지 않도록 쓰기를 먼저 닫는다. 복구 시 쓰기와 신규 발급을 차단하고 미처리 링크를 폐기한다. 호환성을 검증하지 않은 구형 초기 암호 발급 기능으로 되돌리지 않는다.
- 앱 의존성 bcrypt 5.1.0을 공통 requirements.txt에 고정했다. 이 파일은 PIPE 빌드에도 쓰이므로 각각 별도 CI·이미지 검증이 필요하다. Dockerfile과 배포 정책은 유지한다.

## 검증

PYTHONPATH=apps로 python -m unittest discover -s infra/web/tests 및 python -m pytest tests/unit/test_login.py를 실행한다. tests/integration/test_password_setup.py는 로컬 전용 password_setup_fixture와 UPMUTOK_PASSWORD_SETUP_TEST_DSN이 있어야 실행된다. 외부 접속이 차단된 일회용 PostgreSQL에 기본 v2.4, 미번호 LOCAL, 기존 계정관리, 원본 링크 및 HR 제안 계약을 순서대로 준비한다. DB 준비가 없으면 이 시험은 건너뛴다. 운영 DB나 공유 계정을 사용하지 않는다.
