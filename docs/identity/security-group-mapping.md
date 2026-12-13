# AD OU 및 보안 그룹 매핑

## 증거 기준

DB01의 팀 개발·기존 서비스 DB 모두 `ad_group_name`이 10개 부서에서 공개 dev 시드의 `AD_GRP_<부서 코드>`와 일치했다. 이 문자열은 디렉터리 후보를 찾는 데 사용할 수 있다. 기존 DC01 진단에서 RootDSE를 확인했고 익명 OU·그룹 검색은 인증을 요구했다. 아래 표는 이번 재조회에서 추가 확인한 접근 및 TLS 증거를 기록한다. **실제 DC01 OU, 그룹 객체·유형·범위·소유자·GUID·DN은 미확정이다.** [공개 dev 부서 시드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/db/init.sql#L419) · [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/)


## DC01 최신 읽기 전용 증거

| 확인 경로 | 2026-12-13 KST 결과 |
| --- | --- |
| APP01 → DC01 이름 해석 | 20:21 KST에 APP01의 기본 리졸버에서 DC01 이름 해석이 실패했다. |
| APP01 → DC01 LDAPS | 20:22 KST에 기존 승인 주소로 연결하고 SNI 및 서버 이름 검증 조건을 유지했다. 636과 3269에서 연결이 리셋됐고 636은 TLS 수신 0바이트 및 피어 인증서 미수신을 확인했다. 인증서 신뢰 판정 단계까지 도달하지 않았다. |
| DC01 인증서 저장소 | 기존 Phase 2는 LDAPS 서버 인증서 미구성을 관찰했다. 현재 DC01의 Local Computer·NTDS 저장소, 적격 피어 인증서 및 인증된 bind는 내부 승인 세션에서 재검증해야 한다. |
| AD 관리 경로 | ADWS TCP 9389와 WinRM HTTP 응답을 관찰했다. 조사 단말은 도메인에 가입하지 않았고 승인된 관리자 세션과 기존 WinRM 신뢰 경로를 확보하지 못했다. 내부 `Get-ADRootDSE`·`Get-ADOrganizationalUnit`·`Get-ADGroup` 실행 결과는 미확인이다. AD PowerShell의 ADWS 경로와 앱의 LDAPS 경로는 별도로 판정한다. |
| OU·서비스 계정·위임 | 전체 OU, 실제 `AD_GRP_*` 그룹 유형·범위, 인증·Worker 계정, 기존 ACL과 실효 위임은 승인된 DC01 세션에서 읽을 항목이다. 결과 확인 전 재사용·신규 생성 판정은 보류한다. |

[Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) · [Microsoft AD PowerShell의 ADWS 연결 방식](https://learn.microsoft.com/en-us/troubleshoot/windows-server/active-directory/specify-server-port-active-directory-powershell-cmdlet)

## 업무톡 관리 OU 구조 후보

아래 이름은 비교용 논리 이름이다. 실제 DN·상위 OU·기존 운영 객체의 이동 여부는 승인된 인벤토리 대조 후 결정한다.

```text
업무톡 전용 관리 OU
├─ Users
│  ├─ HR, FIN, LGL, OPS, CX
│  └─ PLN, ENG, INF, SLS
├─ DepartmentGroups
├─ RoleGroups
├─ ServiceAccounts
└─ Retired
```

- **Users.** 부서 코드가 안정적인 식별자인지 확인하고 부서별 하위 OU 이름으로 우선 검토한다. 표시명과 조직 UI 분류는 코드와 별도로 관리한다. COMMON은 공통 콘텐츠 분류이므로 사용자 OU 후보에서 제외한다.
- **DepartmentGroups·RoleGroups.** 부서와 업무 역할용 보안 그룹을 별도 경계로 둔다. 기존 그룹의 유형·범위·소유자를 확인한다. 업무톡 서비스 역할과 AD 그룹 부여의 관계는 별도 승인 대상이며 HR 승인·시스템 관리자 권한을 이름 일치로 부여하지 않는다.
- **ServiceAccounts.** 인증 조회 주체와 프로비저닝 Worker 주체의 소유권과 위임을 별도 확인한다. 관리 계정 OU에 속한다는 이유로 서비스 계정이나 그룹 자체의 생성·권한 변경을 Worker에 위임하지 않는다.
- **Retired.** 승인된 이동 경로·상속·위임과 퇴직 후 접근 차단을 확인한다. 이동 시 기존 연결 식별자와 퇴직 이력을 보존한다.

## 부서별 DC01 매핑 후보

각 행은 [조직 매핑](organization-mapping.md#부서별-연결)의 조직명·상위 코드·UI 표시명과 같은 부서 코드로 연결한다. DB 부서 행은 확인된 대상을 재사용한다. 아래 AD 재사용·생성 열은 디렉터리 판정이다. 업무톡 역할은 별도 승인 결과를 사용하며 승인 응답의 `role`과 DB의 `user_account.role`이 기준이다.

| 부서 코드 | DB 시드의 보안 그룹 후보 | DC01 실제 OU DN | DC01 실제 보안 그룹명 및 GUID | 기존 AD 객체 재사용 | 새 AD 객체 필요 | 업무톡 역할 매핑 |
| --- | --- | --- | --- | --- | --- | --- |
| HR | AD_GRP_HR | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| FIN | AD_GRP_FIN | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| LGL | AD_GRP_LGL | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| OPS | AD_GRP_OPS | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| CX | AD_GRP_CX | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| PLN | AD_GRP_PLN | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| ENG | AD_GRP_ENG | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| INF | AD_GRP_INF | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| SLS | AD_GRP_SLS | 미확정 | 미확정 | 미확정 | 미확정 | 별도 승인 |
| COMMON | AD_GRP_COMMON | 사용자 OU 후보 제외 | 미확정 | 기존 그룹은 용도 확인 | 사용자 OU 후보 제외 | 공통 콘텐츠 분류 |

관리 OU의 상위 경로, 퇴직 OU, 과도기·격리 OU 필요 여부와 실제 위치, 동적 TF의 AD 반영 기준, 공유·중첩 그룹의 회수 범위는 모두 미확정이다. `PUBLIC`·`ALL_EMP`의 접근 범위는 앱 문서 ACL에서 처리한다. 실제 내부 DN·GUID와 ACL 원본은 승인된 내부 증거 보관 경로에서 대조한다.

## 재사용과 신규 필요 판정

1. 승인된 읽기 세션에서 대상 도메인과 검색 범위를 기록한다. OU 이름·DN·부모 DN·objectGUID와 보안 그룹의 Name·sAMAccountName·DN·objectGUID·GroupScope·관리 책임자·중첩 여부를 수집한다. 사람 목록, 자격증명, 전체 ACL 원문은 이 설계 자료에 복제하지 않는다. OU·그룹의 정확한 메타데이터 확인에 공식 ActiveDirectory 조회를 사용한다. [Microsoft Get-ADOrganizationalUnit](https://learn.microsoft.com/en-us/powershell/module/activedirectory/get-adorganizationalunit) · [Microsoft Get-ADGroup](https://learn.microsoft.com/en-us/powershell/module/activedirectory/get-adgroup)
2. 부서 코드를 기준으로 후보를 하나씩 대조한다. 이름만 일치하면 다른 도메인, 동명 객체, 잘못된 범위·유형, 다른 서비스 의존성을 구분한다. 재사용에는 승인된 객체 GUID, 범위, 소유자, 유효 위임 권한과 충돌 없는 멤버십 관리 근거가 필요하다.
3. 인증된 조회 범위 안에서 적합한 기존 객체가 없다는 근거가 있을 때만 신규 필요 후보로 표시한다. 접근 실패나 매핑 모호는 미확정으로 남긴다. 별도 요청에서만 생성·위임을 승인한다.
4. 서비스 인증 주체에는 인증·조회에 필요한 권한, Worker 주체에는 승인된 관리 OU와 보안 그룹에서 필요한 작업만 위임한다. 소스·목적지 OU의 이동 권한, 그룹 멤버 변경 권한, 상속·거부, 특권 그룹 제외, 수동 멤버십의 보존·회수 기준을 별도로 검증한다.

겸직 및 기간 한정 문서 열람의 AD 연동 범위는 [정책 충돌](policy-conflicts.md#6-겸직과-기간-한정-열람)에 남겨 둔다. 정상화와 착수의 승인 기록은 기존 Phase 2 업무를 따른다. [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)
