# 사용자 속성 매핑

대응 컬럼 이름은 기존 코드에서 확인한 값이다. AD 속성과 신규 APP 계약은 현행 구현 상태와 구분해 표기한다. 이름의 구성, 전송 책임, PII 동의 범위는 Phase 1 상세 검토에서 정한다. [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/)

## 확정 정책과 구현 검토 경계

12월 4일 사용자 결정은 회사 환경마다 LOCAL 또는 AD 중 한 가지 모드를 선택한다는 기준이다. 12월 7일 추가 결정과 이번 리뷰에서 재확인한 계약을 아래와 같이 적용한다. [Plane 업무 MLO01FINAL-111 — \[소급\] DB01 사용자 계정 스키마 실측 및 AD 속성 매핑 조사](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-111/) · [Plane 업무 MLO01FINAL-113 — \[소급\] Phase 0 — 인사관리·LOCAL·AD 프로비저닝 현황 조사 및 확정 정책 기록](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-113/)

| 확정 정책 | 상세 구현 검토 |
| --- | --- |
| 사번은 회사 안에서 유일하다. 회사는 설치 시 지정된 값으로 서버가 자동 할당한다. | 회사·사번의 물리 유일 제약 위치, 기존 데이터 백필, 중복·변경·재입사 이관과 설치 설정 검증을 정한다. |
| AD 로그인 ID는 `login_id = sAMAccountName`이며 20자 이내다. AD UPN은 `login_id@AD도메인`이다. LOCAL 계정명은 기존 규격을 유지한다. | AD 이름 생성의 세부 문자·정규화·충돌 처리, 기존 LOCAL ID 이관, 설치 시 승인된 도메인 값 검증과 디렉터리 중복 검사를 정한다. |
| 영문 성과 이름은 필수다. 상급자는 최상위 조직 책임자에게만 지정 예외를 허용한다. | 이름 표기 검증, 공식 조직 책임자 지정과 순환 검사, AD `manager` 연결 시점 및 기존 누락값 이관을 정한다. |
| 주 소속은 한 곳으로 두고 추가 부서는 따로 관리한다. 직급과 업무톡 서비스 역할은 분리한다. | 직급·직책 마스터의 공식 원본과 코드, 겸직의 날짜·사유·회수, 추가 문서 열람의 AD 반영을 정한다. |
| 임시 비밀번호를 발급하고 최초 로그인 때 변경한다. 활성화용 메일 발송은 사용하지 않는다. AD 장애 시 LOCAL로 자동 전환하지 않는다. | 웹 기반 본인 확인·전달·만료·재발급·비밀번호 변경 경로와 실패 응답·세션 처리를 검토한다. 일회용 설정 링크를 채택할지는 별도 검토한다. |

[Microsoft AD 계정 이름 속성](https://learn.microsoft.com/en-us/windows/win32/ad/naming-properties)

## 현행 저장소 및 디렉터리 속성

| 항목 | 최신 dev WEB·APP | DB01 팀 개발 대상 | AD 속성 및 처리 |
| --- | --- | --- | --- |
| 업무톡 계정 키 | 응답 `user_id`; 현행 승인 경로에서도 UUID 사용 | `user_account.user_id` PK. 기존 문서·감사 FK 보존 | DC가 부여한 `objectGUID`를 별도 디렉터리 연결로 보존한다. 업무톡 UUID는 기존 값을 재사용한다. 동일인 연결 증거·중복 처리 미확정. |
| 상신·승인 키 | `/auth/applications/{user_id}/approve`가 대기 계정을 지칭 | 독립 신청 원장 미확인. 현행 대기 상태는 계정 행 | AD 속성 없음. 후속 신청 키와 실제 계정 UUID를 분리한다. API·DB 물리 키와 전환 계획은 미확정. |
| 로그인 식별자 | 이름 `name`, ID `identifier`; 응답 `login_id`. 등록 형식 `[a-z0-9._-]{1,64}`, LOCAL 자격증명에서 @ 사용 제한 | `login_id` 필수·유일. 기존 서비스 DB는 `users.email` 필수·유일, `login_id` 없음 | `sAMAccountName`, `userPrincipalName`은 확정 규칙에 맞춰 구성한다. 승인된 AD 모드 ID 자체가 sAMAccountName이며 최대 20자다. UPN은 ID와 AD 도메인을 결합한다. 회사 내 사번 유일 제약과 별도로 디렉터리 이름 충돌을 확인한다. |
| 이메일·이름 | 등록 `name`; 현행 등록 요청에 이메일 입력 없음 | `name` 필수, `email` 선택·유일 | `displayName`은 표시명 후보다. 영문 이름·성은 각각 `givenName`·`sn`으로 매핑한다. 이메일 발송 없이 최초 인증 절차를 검토하며 선택 이메일 컬럼의 보존·AD `mail` 매핑 필요성은 별도로 확인한다. |
| 사번·동일인 | 현재 등록 요청에 사번 없음 | `employee_no` 선택. 이 대상에서 유일 제약은 확인되지 않았다 | `employeeID` 후보. 회사 내 사번 유일성을 적용한다. 동일인 증거와 기존 사번 변경·재사용 데이터의 이관 기준은 확인 대상이다. 이름·이메일 일치만으로 계정을 자동 결합하지 않는다. |
| 회사·소속 | 부서 `dept_code`; 등록 부서 결정은 세션 기준, 응답 `requested_dept_code`; WEB 라벨은 `departments` | `requested_dept_code`, `dept_code`는 `department.dept_code` FK. 회사·부서 부모 키는 미확인 | 설치 시 지정된 회사를 자동 할당한다. `company`·`department` 문자열은 표시 후보다. 관리 OU·보안 그룹은 승인된 부서 키 매핑으로 결정한다. 팩별 라벨은 디렉터리 식별자로 사용하지 않는다. |
| 직급·직책·상급자 | 현재 계정 등록·승인 폼에 공식 코드 필드 미확인 | 직급, 직책, 상급자, 재직 이력 테이블·컬럼 미확인 | `title`·`manager`는 속성 후보다. 최상위 조직 책임자의 상급자 지정 예외를 적용한다. `manager`의 대상 계정 연결·DN 해석과 공식 직급·직책 코드의 출처를 확인한다. |
| 추가 부서와 앱 역할 | 세션 `extra_depts`, `role`. DB 소문자 역할을 APP AuthContext에서 대문자로 변환 | 주부서와 추가 배열이 별도다. 역할값은 `admin`, `dept_manager`, `employee`, `new_hire` | 직급과 서비스 역할을 각각 관리한다. 역할은 APP 인가 권한이다. AD 그룹을 통한 앱 역할 상승 규칙은 승인된 근거가 없다. 겸직과 한시 열람 매핑은 미확정. |
| 인증 제공자·연결 | 실행 설정은 `disabled` 또는 `local`. 계정 쓰기 플래그는 기본 꺼짐 | `auth_provider` 제약은 `local/ad` 두 값. `external_ad_id` 선택, 기존 값의 사용 의미는 별도 이관 검토 | 회사의 승인 모드에서 제공자를 결정한다. AD 사용자는 디렉터리에서 인증한다. AD가 실패하면 AD 실패를 처리하며 LOCAL을 자동 호출하지 않는다. 앱은 안정적인 연결과 상태를 판정한다. |
| 자격증명·활성화 | 현행 쓰기 허용 시 등록 응답의 `initial_password` 1회 표시, 승인에서 `active`; 최초 강제 변경 계약 미확인 | `password_hash` 선택, `status` 5상태, `approved_by`, `approved_at`. 대상에 실제 LOCAL 세션·계정 함수 없음 | LOCAL 검증 해시와 AD 비밀번호를 분리한다. AD 초기 상태, 최초 변경, 활성화·잠금 속성의 정확한 연동과 사용자 경로는 격리 검증 과제다. |
| 입사·퇴직과 이용 기간 | 현재 dev 승인 요청에서 입사일·이용 종료일 미확인 | `access_start_date`, `access_end_date`, `user_dept_grant` 미확인 | HR 이력의 효력과 적용 상태를 연결한다. 앱 세션 및 AD 비활성화 선후, 디렉터리 만료 사용 여부는 검토 대상이다. |

[dev 등록·승인 요청 코드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/account_operations.py) · [dev 로그인·세션 HTTP 계약](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/routes.py) · [dev 모드와 쓰기 설정](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/setup.py) · [dev v2.2 계정 증분](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/migrations/v2.1/20261202_01_rag_v22.sql) · [Microsoft objectGUID 바인딩](https://learn.microsoft.com/en-us/windows/win32/ad/using-objectguid-to-bind-to-an-object)

김남동의 초기 `03C 회원가입·로그인·승인` 약속서는 `dept_codes[]` 첫 항목을 주부서, 나머지를 추가 부서로 해석하는 안을 담았다. 최신 dev의 승인 요청은 단일 `dept_code`와 `role`을 받는다. 남동의 현재 인증 접점 후보도 LOCAL 설치 모드를 유지한다. GitHub에서 확인한 HR 상신·승인 후보의 작성자는 강한솔이며 김남동과 협의할 APP 계약은 이 후보와 현재 dev를 대조해 결정한다. [Plane 업무 MLO01FINAL-14 — \[W1-R2-03C\] \[백엔드\] 회원가입·로그인·관리자 승인 요청/응답 약속서 작성](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-14/) · [GitHub PR #127 — \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127) · [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)
