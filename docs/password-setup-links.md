# 업무톡 일회용 비밀번호 설정 링크

## 변경 요구사항

- **적용 범위** — LOCAL 부서장 등록, 전사관리자 또는 HR 부서장 승인, 직원·신입 계정 활성화
- **기존 기준** — `dev@c7e638a`, PR #121 후보 `f507bb6`, DB v2.3 및 LOCAL 계정 운영 계약
- **등록 결과** — 아이디와 승인 대기 안내, 비밀번호 미발급
- **승인 결과** — 비밀번호 설정 대기, 계정 활성화 및 로그인 보류
- 기존 LOCAL 세션·로그아웃·RBAC, AD 정책, 검색·QA·PIPE 계약 유지

## 사용자 플로우

```mermaid
flowchart LR
    A[부서장 계정 등록] --> B[전사관리자 또는 HR 부서장 승인]
    B --> C[비밀번호 설정 대기]
    C --> D[설정 링크 발급]
    D --> E[부서장이 직원에게 링크 전달]
    E --> F{링크 유효}
    F -->|예| G[직원이 새 비밀번호와 확인 입력]
    G --> H[토큰 사용·비밀번호 저장·계정 활성화]
    H --> I[로그인 화면]
    F -->|만료·무효화| J[새 링크 확인 또는 재발급 요청]
    F -->|이미 사용| I
```

## 운영 정책 및 화면

| 화면 | 행동과 상태 |
| --- | --- |
| 부서장 등록 | 아이디·이름 등록, 등록 완료 및 승인 대기 표시 |
| 2차 승인 | 전사관리자 전사 목록 및 배정 부서 선택. 주부서 HR 부서장은 직원·신입 신청의 승인·보완 요청·거절 및 부서 배정. 양쪽 모두 승인 시 직원·신입 역할 선택 |
| 링크 관리 | 승인된 계정, 발급일·만료일·상태 표시, 미발급 시 발급, 발급 이후 재발급 |
| 발급 결과 | HTTPS 설정 링크 1회 표시와 복사, 클립보드 실패 시 수동 복사 |
| 비밀번호 설정 | 검증 후 아이디와 정책 표시, 새 비밀번호·확인, 표시·숨기기, 중복 제출 잠금 |
| 완료 | 로그인 화면 이동, 완료 안내 및 일반 로그인 |
| 실패 | 만료·무효·이미 사용·재발급 무효화 안내, 입력 오류 수정, 연결 오류 재시도 |

- **권한** — 배정된 활성 부서의 부서장 또는 전사관리자 발급·재발급. 부서장은 직원 본인에게 직접 전달.
- **2차 승인 권한** — 전사관리자 전사 범위. 주부서 HR 부서장은 전사 직원·신입의 가입 신청 처리 및 부서 배정만 허용. 상위 역할 처리·부여 시 403과 권한 거부 감사 기록. HR 겸직자·타 부서 부서장의 승인 접근 차단.
- **유효기간** — 발급 시점부터 24시간. 토큰 사용은 1회, 재발급은 이전 미사용 토큰 즉시 취소.
- **요청 제한** — 발급·재발급 성공 건 기준 발급자당 분당 30건. 검증·완료 요청은 주소별 분당 60건, 기존 로그인 제한과 별도 집계. 기존 신뢰 프록시 경로를 통한 주소 전달.
- **보호** — 32바이트 무작위 토큰의 SHA-256 해시 저장. 원본은 발급 응답에서만 표시. 링크 프래그먼트를 확인 후 즉시 제거하고 POST 본문으로만 검증·제출. 화면 자체 호스트 리소스만 사용. 설정 페이지 `no-store`, `no-referrer`, CSP, 프록시 접근 로그 비활성화. 비밀번호는 기존 로그인과 호환되는 bcrypt 2a, cost 12. 원본 토큰·비밀번호의 DB 인자·감사·URL 기록 제외.

## DB 정의

| 업무 상태 | 실제 DB 판정 |
| --- | --- |
| 승인 대기 | `status=pending`, `approved_at IS NULL` |
| 비밀번호 설정 대기 | LOCAL `status=pending`, `approved_at IS NOT NULL`, `password_hash IS NULL` |
| 활성화 | 기존 `status=active` |
| 비활성화 | 기존 `status=inactive` |

```mermaid
erDiagram
    USER_ACCOUNT ||--o{ PASSWORD_SETUP_TOKEN : "대상 계정"
    USER_ACCOUNT ||--o{ PASSWORD_SETUP_TOKEN : "발급자"
    PASSWORD_SETUP_TOKEN {
        uuid token_id PK
        uuid user_id FK
        bytea token_hash UK
        uuid issued_by FK
        timestamptz created_at
        timestamptz expires_at
        timestamptz used_at
        timestamptz revoked_at
    }
    PASSWORD_SETUP_RATE {
        inet client PK
        timestamptz window_start
        smallint hits
    }
```

- **토큰** — 미사용·미철회 행의 대상 계정 부분 유니크 인덱스. 계정 행 잠금 이후 토큰 행 잠금으로 발급·사용 경합 직렬화. 최종 상태 재검증, 비밀번호 해시 저장, 활성화, 사용 시각과 감사 이벤트의 단일 트랜잭션.
- **제한 테이블** — 주소별 현재 분과 요청 건수. 로그인 실패 및 세션 테이블과 분리.
- **권한** — `rag_account_owner`의 제한된 컬럼·테이블과 SECURITY DEFINER 함수. `rag_account_ops`의 함수 EXECUTE 전용 권한. `rag_auth` 변경 없음.
- **마이그레이션** — 기존 LOCAL 계정 운영 권한 SQL 적용 후 [01 비밀번호 설정 링크](../infra/database/proposals/v2.3/20261208_01_password_setup_links.sql), [02 HR 2차 승인](../infra/database/proposals/v2.3/20261208_02_hr_account_approval.sql), [03 v2.4 HR 가입 처리](../infra/database/proposals/v2.3/20261208_03_hr_application_review_v24.sql) 순으로 격리 환경에 적용. 각 파일 트랜잭션 적용과 APP 기동 및 권한 점검.

## API 명세

기준 경로 `/api/v1/auth/applications`. 세션 및 Origin 정책은 기존 규격. 성공 응답 JSON, 오류 응답 `error.code`·`error.message`·`error.trace_id`.

| 요청 | 입력 | 성공·예외 |
| --- | --- | --- |
| POST 기준 경로 | 부서장 세션, `identifier`, `name` | 201, 등록 메타데이터와 `pending`. 중복 409 |
| GET 기준 경로 | 전사관리자 또는 주부서 HR 부서장 세션 | 200, 승인 대기 목록. HR 부서장에게는 직원·신입 신청만 반환 |
| POST `/{user_id}/approve` | 전사관리자 또는 주부서 HR 부서장 세션, `dept_code`, `role` | 200, `password_setup_pending`. 범위 외 403, 처리 불가 409 |
| POST `/{user_id}/review` | 전사관리자 또는 주부서 HR 부서장 세션, `decision=request_revision 또는 reject`, `reason` | 200, `revision_requested` 또는 `rejected`. 상위 역할 처리 시 403. 이미 처리된 신청은 409 |
| GET `/password-setup` | 부서장·관리자 세션 | 200, 대상 계정과 발급·만료·사용 상태. 토큰 미포함 |
| POST `/{user_id}/password-setup` | 부서장·관리자 세션 | 201, `token`, `created_at`, `expires_at`. 승인 전·타 부서 403, 상태 불일치 409, 제한 429 |
| POST `/{user_id}/password-setup/reissue` | 동일 | 201, 새 토큰 및 시각. 이전 토큰 무효화 |
| POST `/password-setup/verify` | `token` | 200, `valid`와 `login_id`·`min_length`, 또는 `invalid`·`expired`·`used`·`revoked` |
| POST `/password-setup/complete` | `token`, `password`, `confirmation` | 200, `completed` 또는 링크 상태. 불일치·정책 위반 400, 제한 429 |

## 운영 결정 및 통합

- APP 계정 쓰기 기본값 `false` 유지. 승인된 최소 길이를 `AUTH_SETUP_PASSWORD_MIN_LENGTH`로 명시한 환경에서만 활성화. 72 UTF-8 바이트 및 NUL 제한은 기존 로그인 호환 기준.
- **운영 확정 항목** — 비밀번호 최소 길이, 토큰 이력 및 주소별 제한 데이터 보관·정리 기간, 전달 채널과 배포 일정. 시험 최소 길이 12는 합성 검증 설정.
- PR #119 통합 시 WEB 진입점·계정 화면 테스트와 검색·AI 폴백 및 SSE 재조회 차이 대조. PR #123 통합 시 초기 비밀번호 복사 UI·테스트를 설정 링크 복사 계약으로 교체.
- 후속 PR 기준 브랜치 `infra/app-upmutok-auth-web-20261207`. #121 선행 병합 후 대상 브랜치 재검토 및 필수 CI 확인. 운영 서버와 실제 DB 적용은 별도 승인 대상.


## 검증 케이스 및 결과

| ID | 장면과 예상 결과 | 실제 검증 |
| --- | --- | --- |
| TC-001 | 승인 전 발급 차단 | 격리 PostgreSQL 통과 |
| TC-002 | 승인 후 발급과 상태 확인 | 격리 PostgreSQL 통과 |
| TC-003 | 유효 링크로 아이디와 정책 표시 | APP HTTP·WEB 템플릿 통과 |
| TC-004 | 만료 안내 | 만료 상태 반환 통과 |
| TC-005 | 사용 링크 재접속 차단 | APP HTTP 통과 |
| TC-006 | 재발급 전 토큰 차단 | 격리 PostgreSQL 통과 |
| TC-007 | 비밀번호 불일치 안내 | APP 요청 테스트 통과 |
| TC-008 | 설정 전 로그인 차단 | 격리 PostgreSQL 통과 |
| TC-009 | 완료 시 계정 활성화 | APP HTTP와 PostgreSQL 통과 |
| TC-010 | 설정한 비밀번호로 로그인 | APP HTTP와 PostgreSQL 통과 |
| TC-011 | 중복 제출 방지 | JS 실행 테스트 통과 |
| TC-012 | 연결 오류 안내와 재시도 | JS 실행 테스트 통과 |
| TC-013 | 한글·특수문자 허용, 바이트 제한 | bcrypt·PostgreSQL 로그인 통과 |
| TC-014 | 타 부서 발급·목록 접근 차단 | 격리 PostgreSQL 통과 |
| TC-015 | 동시 요청 중 한 건만 성공 | APP HTTP와 PostgreSQL 통과 |
| TC-016 | 토큰·비밀번호 미노출 | WEB 응답 범위, DB 권한, 감사 내용 검사 통과. 외부 로그 수집기 미검증 |
| TC-017 | 로그인·검색·QA·원문·PIPE 권한/설정 회귀 | 해당 로컬 테스트 통과. 컨테이너 통합 및 팀 서버 미검증 |

- 격리 검증은 PostgreSQL 15.19에서 저장소의 계정·인증 스키마와 신규 SQL을 적용한 별도 DB로 실행. 전체 DB v2.3 PostgreSQL 17 배포 환경은 별도 CI 검증 대상.
- APP·WEB·계정 DB 핵심 검증 40건 및 하위 검증 28건 통과. 검색·QA·문서·PIPE 권한·설정 및 DB 변경 분류 포함 선별 회귀 360건 통과와 3건 실패. 동일한 3건은 #121 원본에서 재현된 Windows 경로 구분자 2건 및 `SIGALRM` 미지원 1건.
- JS 문법 확인과 실행 검증에서 토큰의 URL 프래그먼트 제거, 네트워크 장애 후 재시도, 중복 제출 차단 및 로그인 화면 이동 확인. 실제 브라우저와 운영 프록시 전체 체인 미검증.

- 병합 시뮬레이션 — #119는 홈 템플릿과 WEB 화면 테스트에서 충돌. #123은 WEB 진입점·공통 JS·홈 템플릿·WEB/APP 계약 테스트·WEB 화면 테스트에서 충돌. 기존 PR에는 변경 미반영.
