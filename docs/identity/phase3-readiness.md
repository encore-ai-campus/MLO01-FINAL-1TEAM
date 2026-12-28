# Phase 3 · AD 프로비저닝 적용 전 검토

2026-12-14 KST. [개발 기준선](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/tree/f3ab444d8acce0549e8b96f6143ac9be2a21428e)과 후보 변경을 대조했다. 이 자료는 검토용이고 운영 반영이나 서비스 계정 생성 승인을 담지 않는다. 실제 계정 식별자, ACL 목록과 호스트별 자료는 내부에 보관한다.

## 기존 계약의 재사용

| 계층 | 관찰 결과 | 개발 경계 |
| --- | --- | --- |
| DB | 기존 user_account의 user_id, login_id, employee_no, auth_provider, external_ad_id, status, approved_by, approved_at 및 부서 FK를 재사용 후보로 둔다. 기본 DDL과 v2.2 증분을 함께 읽는다. v2.4 증분과 팀의 v2.5 설계 사본은 서로 다른 기준이다. | UUID와 문서·감사 참조 유지. external_ad_id의 기존 값, 형식과 중복부터 조사하고 검증된 objectGUID의 유일 연결을 보장한다. 중복 매핑 테이블과 스키마 버전은 확정하지 않는다. |
| 인사 계약 | 팀 검토안에는 등록자, 최초 변경, 시작·종료일과 기간 한정 문서 열람 권한이 있다. 사번은 선택 필드이고 회사별 유일성이 아직 보장되지 않는다. | 접속 허용일과 입·퇴사일을 동일시하지 않는다. 사번 불변성, 휴면·재입사, 영문 이름, 직급 및 관리자 참조의 원본과 회사 키를 합의한다. 한시 열람은 AD 그룹이나 HR 승인권으로 변환하지 않는다. |
| 로그인 | 현재 apps/rag_api/auth/setup.py는 disabled 및 local을 처리하고 login.py의 자격 검증과 세션 재조회에는 local 조건이 있다. | 기존 로그인, 로그아웃, 사용자 조회, 요청 제한, 세션 폐기와 감사 경로를 유지한다. 회사 설정에서 제공자 하나만 선택한다. AD 모드를 별도 구현하고 로컬 암호 대체 시도를 금지한다. |
| 신청·승인 | account_operations.py의 POST 및 GET /api/v1/auth/applications, POST /{user_id}/approve와 로그인 모듈의 신청 상태 조회를 사용한다. 현재 구현은 부서장 등록과 admin 승인이다. | 신청 이력과 user_id를 구분하고 독립 신청 ID와 버전을 승인에 연결한다. HR 주부서 승인 범위 및 관리자 예외를 확정한 뒤 기존 경로 안에서 권한을 판정한다. 승인 전용 DB 함수와 승인 후 처리의 트랜잭션 경계를 합의한다. |
| 화면 및 계약 후보 | HR 검토 후보의 review 경로, 보완·거절, 최초 비밀번호 설정 링크, v10 화면 연결, 공통 AuthContext가 병행 개발 중이다. | 경로를 복제하지 않는다. 서버가 allowed_actions를 제공하는 안과 신청·실행·최초 변경 상태를 협의한다. LOCAL용 비밀번호 링크와 해시를 AD 초기화에 전달하지 않는다. |

### 확인할 GitHub 근거

- LOCAL 기준선은 [GitHub PR #121 — \[통합 후보\] 업무톡 LOCAL 인증·문서 범위 QA·계정관리 화면 연동](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/121)에서 확인했다.
- DB 증분은 [GitHub Issue #138 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/138), [GitHub PR #139 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139) 및 [GitHub PR #176 — fix(db): v2.4 PIPE 가드 보정 증분 20261208_04](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/176)를 대조했다. 개발 브랜치 병합은 서버 적용 여부를 나타내지 않는다.
- 인증 판정 접점은 [GitHub Issue #126 — \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/126) 및 [GitHub PR #127 — \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127)의 install_auth_resolver와 AuthContext 후보를 검토한다.
- [GitHub PR #129 — \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129) 위에 [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)가 쌓여 있다. [GitHub Issue #136 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리 적용](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/136)의 HR 화면과 API·DB 제안을 한 묶음으로 검토한다. [GitHub PR #172 — feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172)는 별도 화면 통합 후보다. 병합 전에는 현재 계약으로 가정하지 않는다.

## 인증과 업무 접근 판정

| 검증 결과 | 앱의 처리 |
| --- | --- |
| 회사 인증 모드 불일치, 디렉터리 TLS 오류, 사용자 인증 실패 | 일반 세션을 발급하지 않는다. 다른 인증 모드로 전환하지 않는다. |
| 조회용 서비스 계정 Bind 성공 | 검색용 연결만 확인했다. 사용자 인증과 앱 승인은 별도다. |
| 사용자 인증 성공, GUID 연결 오류 또는 승인·활성화·개시일·재직 조건 미충족 | 일반 접근과 문서 조회를 거부한다. 기존 세션 재조회에도 같은 조건을 적용한다. |
| 최초 변경 필요 | 정책상 허용된 최초 변경 절차만 허용한다. AD가 비밀번호 변경 필요로 Bind를 거부하는 경우도 일반 인증 성공으로 간주하지 않는다. |
| 사용자 인증과 모든 앱 조건 통과 | 기존 사용자 UUID와 앱 역할·주부서로 AuthContext를 구성한다. 기존 문서 ACL, 문서별 권한과 한시 열람 기간을 다시 평가한다. |

서비스 Bind, 사용자 인증과 접근 허용을 각각 감사한다. AD 그룹이나 인증 성공만으로 앱 권한을 확장하지 않는다. LOCAL 로그인 구현과 PIPE의 AuthContext 계약은 변경하지 않는다. 로그인 후 부서 이동·퇴직·권한 회수 시 이전 세션을 폐기하거나 재평가한다. 독립 신청 ID, 승인 예외와 상태 전이, 재처리 세부 계약은 후속 합의 항목이다.

## Worker 컨테이너와 상태 계약 초안

1. APP의 기존 승인 트랜잭션에서 신청 버전, 승인자, 계정 UUID, 불변 작업 키와 감사 참조를 묶는다. LOCAL 회사에서는 AD 작업이 생기지 않는다. 회사 모드가 AD인 경우에만 실행할 수 있다. 승인 성공이 AD 계정 사용 가능 상태를 의미하지 않는다.
2. 기존 승인 응답과 상태 조회에 application_id, revision, decision, account_status, provisioning_state, first_change_required, retry_allowed를 추가할 수 있는지 확인한다. 작업 조회는 승인된 사용자에게만 노출한다. 오류는 비식별 코드로 표시한다. 전이 후보는 queued → leased → succeeded이며 retry_wait, reconcile, manual_review 및 superseded를 별개로 둔다.
3. Worker는 API와 독립된 비특권 프로세스로 실행한다. 입력은 승인 참조, 회사, 작업 종류, 사용자 UUID, 목표 버전, 추적 ID다. Worker가 DB에서 승인된 최신값을 다시 읽는다. 임의 DN, 그룹 목록, 관리자 자격증명과 비밀번호를 작업 입력으로 받지 않는다.
4. 회사·신청·버전·동작을 묶은 유일 키와 사용자별 직렬화, 만료되는 리스 및 세대 번호를 사용한다. 짧은 트랜잭션에서 작업을 선점하고 외부 호출 전에 DB 잠금을 해제한다. 각 변경 직전 리스와 최신 승인 버전을 확인한다. 리스 만료는 기존 외부 쓰기를 취소하지 못하므로 재선점할 때 항상 실제 AD 상태를 먼저 대조한다.
5. 비활성 생성과 GUID 연결 → 속성 확인 → 관리 그룹 반영 → 초기화와 최초 변경 조건 확인 → 입사·승인 조건 충족 시 활성화 순서로 진행한다. DB 저장 실패, 시간 초과, 연결 유실 후 같은 로그인명만 보고 기존 계정을 인수하지 않는다. GUID나 별도의 신뢰 가능한 생성 근거가 없으면 수동 검토한다. 비밀번호 결과가 불명확하면 자동 재설정하지 않는다.
6. 일시적 연결 장애는 지수 지연과 임의 분산, 재시도 상한을 둔다. 예시 기준은 30초, 2분, 10분 이후 수동 검토다. 신뢰 실패, 권한 거부, 중복 및 정책 충돌은 즉시 중단한다. 감사에는 승인·시도·작업·계정 참조, 처리 단계, 오류 분류와 결과만 남긴다. 작업 지연, 재시도 누적, 리스 만료, 수동 검토 적체를 분리해 감시한다.

API와 Worker는 서로 다른 런타임 비밀을 읽는다. 읽기 전용 파일 시스템, 필요한 임시 메모리, 목적지별 네트워크 제한, 전용 DB 역할과 공개 루트·CRL 읽기 전용 마운트를 검토한다. 호스트 관리자 기능과 컨테이너 관리 소켓은 제공하지 않는다. 신뢰 자료 버전, 이름·체인·유효기간·폐기 검사와 컨테이너 재생성 후 검증은 [공개 신뢰 운영안](service-boundaries.md)을 따른다.

## 위임과 격리 검증

- 조회는 지정된 일반 사용자에 대한 식별·상태 읽기만 요청한다. 기본 도메인 읽기와 명시적 위임을 구분한다. API 검색 제한만으로 디렉터리 권한이 좁아지지 않는다.
- 생성은 부서 말단에만 허용하는 안이다. 사용자 유형에 대한 생성 권한은 속성별 쓰기 목록만으로 만들 때의 모든 값과 소유자 권한을 제한하지 못한다. 생성 객체의 소유자, 유효 DACL, 생성자 권한을 함께 확인한다. 사용자 클래스 상속과 다른 개체 유형의 거부도 시험한다.
- 암호 재설정은 [Reset Password](https://learn.microsoft.com/en-us/windows/win32/adschema/r-user-force-change-password) 확장 권한, 최초 변경은 pwdLastSet, 계정 활성 상태는 userAccountControl에 해당한다. 속성 쓰기 권한은 특정 값이나 비트로 한정되지 않는다. 승인된 연산만 처리할 제한된 실행 경로를 적용하기 전 운영 위임을 보류한다.
- 그룹은 승인된 개별 그룹의 member만 대상으로 삼는다. 중첩 및 특권 경로, 그룹 소유자, 변경할 구성원까지 확인한다. 이동은 삭제 관련 권한을 수반하므로 별도로 분리한다. 회사 루트와 도메인 ACL을 유지한다.
- 별도 시험 트리와 합성 사용자, 독립 시험 그룹으로만 확인한다. 승인 밖 대상의 실제 쓰기 시도는 격리된 거부 시험 객체에서만 수행한다. 기존 업무 그룹·직원·특권 객체는 변경하지 않는다.
- 로그인 ID는 기존 64자 계약과 [sAMAccountName 20자 경계](https://learn.microsoft.com/en-us/windows/win32/adschema/a-samaccountname)를 구분한다. 자동 절단을 금지한다. [employeeID](https://learn.microsoft.com/en-us/windows/win32/adschema/a-employeeid)의 길이와 DB 사번 규격도 다르다. 대상 스키마와 합의된 식별 정책을 확인한다.
- 대표 부서와 9개 부서 라우팅, UPN 생성, 사번·로그인 ID 충돌, 동일 요청 경합, 부분 완료 후 복구, 최초 변경 전 세션 제한, 인증서 검증 실패와 권한 거부를 확인한다. 합성 사용자 첫 변경 요구 상태와 정상 인증용 사용자 성공은 별도 사례로 구분한다.

승인 전에는 기존 디렉터리 조회와 무연결 계약 시험만 허용한다. 생성·위임·시험 인증, 운영 배포와 데이터 변경을 각각 구분해 기록한다. 실효 권한을 확인하지 못했거나 예정과 다른 권한이 발견되면 작업을 중단한다. 롤백은 해당 작업이 추가한 권한만 정확히 제거하고 기존 ACL과 그룹 상태를 대조한다.
