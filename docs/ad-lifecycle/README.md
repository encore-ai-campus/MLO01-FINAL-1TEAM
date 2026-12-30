# 업무톡 AD 사용자 수명주기 검증

[3차 APP 인증·세션 인계와 발표 흐름](app-handoff.md) · [항목별 승인과 복구](change-runbook.md)

아래 77건 표는 2차 기준이다. 3차에는 [APP 연동 후보 9건](../../tests/unit/test_ad_app_contract.py)을 추가하고 변경된 원장 관련 37건과 함께 검증했다.

2026년 12월 28일 기준. 최종 발표와 현재 릴리스는 LOCAL을 우선한다. 이 후보는 합성 회사와 임시 SQLite 원장을 사용하는 시험 코드다. 운영 큐, LDAP 쓰기 어댑터, 로그인 화면, 공통 인증 모듈에서 이 코드를 호출하지 않는다.

[12월 28일 2차 검증과 운영 승인 목록](release-readiness.md) · [오전 구현 대조와 시험 근거](integration.md) · [APP01 적용 후보와 복구 순서](../../infra/ad-worker/CANDIDATE.md)

![업무톡 인증과 인사 처리 구조](figures/architecture.png)

[인증과 하이브리드 연동 계약](handoff.md) · [권한과 장애 복구](operations.md) · [발표 대본과 시연 순서](briefing.md)

## 기준과 변경 범위

- [GitHub PR #173 — docs: 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173)의 [조직 기준](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/5da9cb2e2e4f2cc554a6286d4b8f187380e8e00f/docs/identity/organization-mapping.md)과 [계정 수명주기](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/5da9cb2e2e4f2cc554a6286d4b8f187380e8e00f/docs/identity/account-lifecycle.md)를 참고했다.
- [GitHub PR #188 — feat(ad): 격리 Worker 처리 로직 및 컨테이너 인증서 검증 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/188)의 `463b7fe`에서 분기했다. 기존 `Company`, `Decision`, `access_gate`, `Worker.process`, `Entry`, `Journal`을 재사용한다. 새 인사 속성은 격리 모형에서만 처리한다. 원격 큐 형식과 기존 어댑터는 유지한다.

## 기존 구현 대비 누락과 검증

| 항목 | 기존 구현 | 이번 격리 구현 | 운영 전 남은 조건 |
|---|---|---|---|
| 단일 인증 모드 | 회사에 LOCAL 또는 AD만 허용 | AD 전용 입력이 LOCAL 회사나 다른 공급자를 거부한다 | 설정 권한, 회사 확정 및 전환 시 세션 회수 |
| 회사와 사람 | 회사 일치, 사용자 UUID, 요청과 승인자 검증 | 서버 설치 단위의 단일 회사와 최상위 책임자를 고정한다. 영문 성·이름을 검증하며 상급자 누락·다른 회사·순환을 차단한다 | 설치 회사 자동 주입은 API에서 시행한다. 영문 표기 규칙과 실제 조직 책임자를 확정한다 |
| 사번과 ID | 로그인 20자 상한, 사번, 기존 충돌 확인 | 회사별 대소문자 무시 유일 예약과 AD 쪽 사번·로그인·UPN 충돌 검사. 퇴직 후에도 예약 유지 | 사번 변경·재사용, 기존 중복 데이터 심사 |
| 신규 입사 | 기존 시험용 LDAP는 비활성 GUID를 수령 | 관리자 생성 모형에서 비활성 생성 후 GUID 연결, 최초 암호 변경 요구를 확인하고 활성화한다 | 실제 비밀번호 발급·전달·변경 확인, 별도 생성 주체와 증빙 검토 |
| 조직과 역할 | 부서별 OU와 그룹 한 쌍 | 주 소속 한 개로 OU 결정. 겸직·역할별 관리 그룹의 차이만 적용. 직급과 역할을 구분한다 | 실제 역할 그룹의 SID·GUID와 직급 사전, 승인자 확정 |
| 인사이동 | 이동 대기와 관리자 처리 | 비활성, 기존 관리 그룹 회수, 관리자 이동 모사, 새 속성과 그룹 적용 후 활성 | 운영 승인 흐름과 이동 확인 영수증 |
| 휴직과 비활성화 | 비활성화 분기 | 휴직과 일반 차단을 분리하고 세션 버전 무효화, 관리 그룹 회수, 복직 시 재승인 | 휴직 시 회수 범위와 OU 유지 정책은 제안 |
| 퇴직과 재입사 | 퇴직 예약, 기존 GUID 사용 | 앱 접근을 먼저 차단한다. 퇴직자 OU 이동 후 동일 사용자·사번·검증한 기존 GUID로만 복귀한다 | 별도 본인 확인 증거의 발급자·일회성·만료 검증 |
| 장애와 감사 | 선점, 쓰기 의도, 재시도, 승인 버전 | 응답 유실 시 별도 영수증과 현재 객체 대조. 승인 주체와 이벤트를 분리 기록한다 | 운영 감사 보존 기한, 불변 저장 및 수동 재개 권한 |
| DB와 AD 차이 | 작업 시 디렉터리 재조회 | `inspect`가 GUID·식별자·범위·OU·속성·그룹·활성 상태 차이를 분류한다. 역동기화하지 않는다 | 주기 점검 스케줄과 경보, 별도 정정 승인 |
| 서비스 경계 | 인증과 처리 자격증명 분리, 전용 CA와 CRL 검사 | 가상 디렉터리 외 어댑터를 거부한다. 계정 비밀을 사용하지 않는다 | APP01의 별도 비특권 Worker, 영속 신뢰와 운영 비밀 관리 승인 |

## 조직도와 OU·그룹 연결

설치 회사의 관리 루트 아래 `Users`에는 실부서 9개가 있다. `DepartmentGroups`에는 부서 그룹, `RoleGroups`에는 승인된 업무톡 역할 그룹을 둔다. `ServiceAccounts`는 관리 대상 사용자와 분리한다. `Retired`에는 퇴직자만 이동한다. 표는 연결 계약이다. 운영 객체의 최신 ACL 증명은 별도로 관리한다.

| 조직 분류 | 부서 | 주 부서일 때 상대 OU | 주·추가 부서 그룹 |
|---|---|---|---|
| 행정 | 인사·노무 | Users/HR | AD_GRP_HR |
| 행정 | 재무·회계·세무 | Users/FIN | AD_GRP_FIN |
| 행정 | 법무·컴플라이언스 | Users/LGL | AD_GRP_LGL |
| 행정 | 경영운영·총무 | Users/OPS | AD_GRP_OPS |
| 행정 | 고객운영·CS | Users/CX | AD_GRP_CX |
| 사업 | 기획·전략 | Users/PLN | AD_GRP_PLN |
| 사업 | 제작·개발 | Users/ENG | AD_GRP_ENG |
| 사업 | 인프라·보안 | Users/INF | AD_GRP_INF |
| 사업 | 영업·마케팅 | Users/SLS | AD_GRP_SLS |

분류는 OU 경로에 추가하지 않는다. COMMON은 콘텐츠 분류로만 둔다. 사용자에게 임의의 DN·그룹 이름을 받지 않는다. 실제 배치는 검토한 GUID 목록과 상위 OU를 함께 대조해야 한다. 시험은 `fixture.invalid`와 결정적으로 생성한 시험 전용 UUID를 사용한다. 임의 부서, 잘못 바꾼 OU, 중복 겸직, 주 부서와 같은 겸직을 거부한다.

| 시험 역할 | 대상 후보 | 자동화 범위 |
|---|---|---|
| employee | RoleGroups/employee | 합성 일반 사원 그룹 |
| dept_manager | RoleGroups/dept_manager | 합성 부서장 그룹 |
| admin, NEW_HIRE, 미등록 값 | 없음 | 자동 부여 차단, 승인된 별도 처리 필요 |

역할 경로와 P1~P3 직급은 합성 예시다. 직급 변경으로 관리자 권한을 부여하지 않는다. 상급자를 시험 원장의 사용자 UUID로 확인한다. 실제 AD `manager`는 해당 사용자의 검증된 GUID로 현재 DN을 조회한 뒤 연결해야 한다.

## 실행과 판정

저장소 루트에서 Python 3.11 이상으로 실행한다. 기존 파일을 변경하지 않도록 임시 DB를 각 시험마다 새로 만든다.

```powershell
$env:PYTHONPATH = (Resolve-Path .\apps).Path
python -B -m unittest discover -s tests/unit -p 'test_ad_*.py' -v
```

| 시험 모듈 | 건수 | 주요 확인 사항 |
|---|---:|---|
| [기존 Worker](../../tests/unit/test_ad_worker.py) | 23 | 접근 판정, 승인 경계, 선점, 최초 변경, 부서, 재처리 |
| [기존 시험 큐](../../tests/unit/test_ad_queue.py) | 9 | 철회, 선점과 예약, 승인된 GUID 연결, LDAP 시험 범위 |
| [합성 수명주기](../../tests/unit/test_ad_lifecycle_lab.py) | 37 | 입사일, 동시 처리, 감사 실패, 권한 회수, 작업 재시작, 계정 잠금과 세션 검증 |
| [연결과 배포 후보](../../tests/unit/test_ad_candidate.py) | 8 | 역할 그룹과 승인 목록, 모드 분리, DNS, TLS와 StartTLS 오류 |
| 합계 | 77 | 12월 24일 기준 51건에 오전 21건과 2차 5건 추가 |

[입력 검증](../../apps/ad_worker/lab_policy.py), [승인 원장](../../apps/ad_worker/lab_roster.py), [디렉터리 처리](../../apps/ad_worker/lab_worker.py), [접근 판정](../../apps/ad_worker/lab_access.py)을 분리했다. 시험의 재시작은 SQLite를 다시 열고 독립 합성 디렉터리 객체를 유지하는 방식이다. 실제 프로세스 강제 종료, 외부 LDAP 쓰기, PostgreSQL 변경, 운영 세션 폐기 및 재배포는 이 결과에 포함하지 않는다.
