# 일반 신규 입사와 AD 격리 Worker

신규 일반 직원과 신입사원은 주 소속 부서장의 등록 확정으로 처리한다. HR·IT는 등록과 처리 결과를 통보받는다. 관리 권한, 부서장 지정, 추가 소속, 재입사는 별도 검증을 유지한다. LOCAL은 기존 구현만 사용하고 AD 장애 시 LOCAL 세션을 발급하지 않는다.

## 경계와 실행 순서

1. APP에서 현재 부서장, 재인증과 조직 버전을 검증한다. 영문 성명 기반 후보는 `login_id.candidates`로 생성한다. 회사별 사번·로그인 ID 예약, 인사 원본, 대기 계정, 등록 통보와 감사는 APP의 한 트랜잭션이다. 퇴직자의 ID는 계속 예약한다. 새 경로는 인간 승인자를 생성하지 않는다.
2. 등록 커밋 후 신뢰된 내부 소비자가 요청 UUID와 양의 정수 버전만 전달한다. `onboarding.HIRE_SQL`은 별도 신규 등록 DB 제안에 대한 **읽기 계약**이다. APP 트랜잭션에서 회사·사용자·버전·계정 상태를 대조하고 현재 조직 버전과 등록자의 범위를 다시 읽는다. 확정한 상급자 UUID에 연결된 별도 GUID를 확인한다. 클라이언트가 그룹·DN·인증 모드를 지정할 수 없다.
3. `accept_hire`에 서버 조회 콜백을 넘긴다. 콜백은 `RegisteredHire`와 `DepartmentScope`를 반환한다. 외부 DB와 격리 원장이 한 트랜잭션을 공유하지 않으므로 재전송 시 같은 요청·버전·본문을 유지한다. 원장에 `policy:direct-hire`로 구분하고 감사에는 `registered_join`만 남긴다. 승인 경로의 `Event`는 이 접수기로 처리하지 않는다.
4. `run_hire`는 격리 Worker만 허용한다. 입사일 전 대기하고 당일 비활성 생성, 그룹 배치, 최초 변경 요구, 활성화, 재조회를 순서대로 모의 실행한다. 실제 생성 권한은 포함하지 않는다. 역할·부서 그룹은 애플리케이션 권한 판정에 사용하지 않는다.
5. 결과 소비자는 job·사용자 UUID·인사 버전과 최신 재직 상태를 대조한 뒤 같은 트랜잭션에서 GUID 연결과 결과 통보를 한 번만 처리해야 한다. AD 생성 성공만으로 앱 세션을 발급하지 않는다. 퇴직·비활성화가 먼저 확정되면 이전 성공을 반영하지 않는다.

| 내부 응답 또는 결과 | 처리 |
|---|---|
| 202 accepted / 200 already_accepted | 동일 작업 키 유지. 생성 완료와 구분 |
| 400 / 403 / 409 | 입력, 권한, 조직·동일인 충돌 확인 |
| 503 / unavailable | 원장과 DB 결과 대조 후 제한 재시도 |
| waiting_hire_date / waiting_unlock | 조건 충족까지 대기 |
| retry_wait / busy | 기존 임대와 재시도 기한 유지 |
| manual_review | 불확실한 쓰기 중지. 생성 영수증 또는 그룹 변경 거부 및 원래 상태를 검증한 뒤 재개 |
| succeeded | 사용자·GUID·인사 버전 대조 후 APP 소비 |
| 기타 상태 | 성공 처리 금지. 최신 인사 상태와 원장 확인 |

## 속성 및 한계

| 인사 원본 | 디렉터리 모형 |
|---|---|
| employee, first_name, last_name, name | employeeID, givenName, sn, displayName |
| login | sAMAccountName 및 설치 도메인 기반 userPrincipalName |
| department, job_title | department, title |
| manager | 현재 부서장의 내부 UUID → 연결 GUID → 합성 DN |
| department, role | 주 부서 OU, 부서 그룹과 일반 직원 또는 신입사원 역할 그룹 |

실제 연동 시 manager에는 해당 GUID로 디렉터리에서 읽은 현재 DN을 사용한다. 모형의 계산된 DN과 그룹 GUID를 사용하지 않는다. 실제 배치에는 조직 변경과 쓰기 사이의 버전 재검사, 권한이 분리된 자격 보관, 검증된 체인 및 폐기 목록, 별도 운영 승인과 롤백 시험이 필요하다. 공개 등록 라우트, 운영 DB 소비자, 인증서 설치 및 실 LDAP 쓰기는 포함하지 않는다.

`PYTHONPATH=apps python -B -m unittest discover -s tests/unit -p 'test_ad_*.py'`로 격리 시험을 실행한다.
