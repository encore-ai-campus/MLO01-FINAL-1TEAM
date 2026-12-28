# AD OU 및 보안 그룹 매핑

## 증거 기준

DB01의 팀 개발·기존 서비스 DB 모두 10개 부서 행의 `ad_group_name`이 dev 시드의 `AD_GRP_<부서 코드>`와 일치했다. DC01의 실제 객체는 2026-12-13 20:35~20:43 KST에 승인된 관리자 세션에서 도메인 전체를 대상으로 조회했다. 아래 최초 조사 후 같은 날 회사 관리 대상 OU 15개와 부서 그룹 9개가 확인됐다. 매핑 표는 기존 객체를 재사용하는 기준이다. [dev 부서 시드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/db/init.sql#L419) · [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/)

## 2026-12-13 구축 전 조사

| 확인 대상 | 2026-12-13 KST 결과 |
| --- | --- |
| 포리스트와 도메인 | 조회한 포리스트에 루트 도메인 1개가 표시됐다. 도메인과 포리스트 기능 수준은 Windows Server 2016이다. |
| OU 전체 | 도메인 범위 조직 단위 검색은 기본 `Domain Controllers` 1개를 반환했다. 업무톡 관리 OU와 실부서 OU는 0개다. 일반 `Users`는 컨테이너로 표시됐다. |
| 그룹 유형·범위 | 도메인 전체 그룹 48개를 확인했다. 보안 그룹 48개는 기본 제공 로컬 28개, 도메인 로컬 5개, 글로벌 11개, 유니버설 4개로 집계됐다. 배포 그룹은 0개다. 그룹의 `name` 또는 `sAMAccountName`이 `AD_GRP_`로 시작하는 검색 결과는 0개다. [Microsoft 그룹 유형과 범위 검색](https://learn.microsoft.com/en-us/windows/win32/ad/searching-for-groups-by-scope-or-type-in-a-domain) |
| 디렉터리 서비스 계정 | MSA·gMSA 0개. 사용자형 계정은 기본 계정 3개였고, SPN이 있는 사용자형 계정은 기본 Kerberos 시스템 계정 1개였다. 업무톡 조회 계정과 Worker 계정의 재사용 후보는 확인되지 않았다. |
| 기존 위임 | 도메인 루트, 기존 `Domain Controllers` OU, 기본 글로벌 보안 그룹 한 개의 고급 보안 속성을 검토했다. 그 범위에서 업무톡 전용 위임을 확인하지 못했다. 기존 그룹 48개 전체의 ACL 원본과 계정별 실효 권한은 이번 검토 범위 밖이다. |
| DC01 내부 ADWS/AD PowerShell | AD 관리 센터에서 로컬 도메인 객체가 조회됐고 PowerShell 기록에서 읽기 작업 `Get-ADObject`를 확인했다. 내부 ADWS 기반 관리 조회가 가능하다. 독립 PowerShell 콘솔의 개별 명령 실행과 애플리케이션 바인드는 별도 검증 항목이다. [Microsoft AD 관리 센터와 ADWS](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/get-started/adac/active-directory-administrative-center) · [Microsoft AD 관리 센터 PowerShell 기록](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/get-started/adac/use-active-directory-administrative-center-powershell-history) |
| DC01 내부 LDAPS·인증서 | DC01 FQDN으로 LDP에서 SSL을 선택해 636·3269에 연결했으며 둘 다 오류 81로 실패했다. Local Computer와 NTDS 서비스의 개인 인증서 저장소는 모두 비어 있었다. 연결 실패로 인증된 조회(bind)에는 도달하지 못했다. [Microsoft LDAPS 인증서 요건과 연결 확인](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates) |
| APP01 → DC01 LDAPS | 20:21 KST에 APP01 기본 리졸버에서 DC01 이름 해석에 실패했다. 20:22 KST에 주소를 지정하고 SNI·서버 이름 검증 조건을 유지했으며 636·3269가 리셋됐다. 636의 TLS 수신은 0바이트였고 피어 인증서는 없었다. |

## 회사 OU 전환과 DN 검증

| 시점 | 실제 결과 |
| --- | --- |
| 12월 13일 구축 전 | 아래 최초 조사에서 전용 부서 그룹이 없었다. |
| 12월 13일 구축 후 | 기존 UpmuTok 루트 아래 14개 OU와 9개 부서 그룹을 구성했다. 전체 OU 15개 중 하위 14개에 삭제 보호가 확인됐다. |
| 12월 14일 회사 OU 전환 후 | 동일 객체를 OfficeManLab으로 변경했다. 설명 7건을 정정하고 GUID 24개, 그룹 SID 9개, 멤버십, 객체·부모 DACL을 보존했다. 24개 경로가 모두 일치했다. 도메인 ACL 유지 결정에 따라 루트 보호 예외를 남겼다. 전체 검증은 실패하며 설명 전용 검증과 무변경 재실행 2회는 통과했다. |

1. 루트 이름을 바꾸면 하위 객체의 DN도 달라진다. APP 검색 기준, Worker 생성·이동 목적지와 그룹 DN, 서비스 계정의 연결 이름 및 큐·캐시의 과거 경로를 점검한다. 인증에 UPN을 사용해도 검색 기준은 검증해야 한다.
2. 승인된 도메인과 회사 루트 GUID를 기준으로 현재 DN을 다시 확인한다. 각 부서 코드의 OU, 퇴직자 OU, 관리 그룹과 서비스 계정 보관 위치를 허용 목록에 대조한다. 과거 DN 문자열을 일괄 치환하거나 이전 경로로 자동 재시도하지 않는다. 작업은 GUID와 목표 버전으로 재해석한다.
3. 실행 전 새 경로별 유일 일치, 이전 루트 부재, 그룹 유형과 SID 및 비특권 상태, 구성원 보존과 검색 경계를 검증한다. 과거 DN이 남거나 대상이 다르면 쓰기를 중단한다. 승인된 시험 트리에서만 생성·비활성화·예외 처리를 검증한다. 실제 이동은 권한 분리 후 검증한다.
4. APP 호스트는 TLS 1.2에서 LDAPS, GC TLS 및 StartTLS의 이름·신뢰·폐기·서버 인증서 대조가 통과했다. 기존 API 컨테이너는 기본 검증에서 신뢰 오류 20이 발생했고, 메모리에 전용 공개 루트를 제공한 636 시험에서 호스트가 검증한 같은 인증서를 확인했다. 컨테이너 영구 신뢰, 별도 폐기 검사와 인증된 조회는 아직 승인·검증 대상이다.
5. 문제가 생기면 Worker 소비를 중지하고 잘못된 연결 풀과 캐시를 비운다. 확인된 경로와 구성 버전을 복원한다. AD 이름의 원복은 별도 승인 후 같은 GUID로만 진행한다. 전환 전 경로에 새 트리를 만들지 않는다.

## 회사 관리 OU 현재 구조

OfficeManLab은 회사이고 UpmuTok은 AD를 사용하는 사내 애플리케이션이다. 2026-12-14 기존 UpmuTok 루트를 OfficeManLab으로 변경하고 OU 설명 7개를 정정했다. 객체 GUID 24개와 그룹 SID 9개, 멤버십과 DACL을 보존했다. 루트의 삭제 보호 예외로 전체 보호는 14/15다. 도메인 ACL을 유지한다. [서비스 계정과 위임 검토안](service-boundaries.md)에 따라 사용자 생성과 실제 위임은 별도 승인 후 진행한다.

```text
OfficeManLab
├─ Users
│  ├─ HR, FIN, LGL, OPS, CX
│  └─ PLN, ENG, INF, SLS
├─ DepartmentGroups
├─ RoleGroups
├─ ServiceAccounts
└─ Retired
```

- **Users.** 부서 코드를 하위 OU의 식별자로 사용한다. 코드 변경·폐기와 조직 개편 때의 이동 기준은 검토 대상이다. COMMON은 공통 콘텐츠 분류이므로 사용자 OU 후보에서 제외한다.
- **DepartmentGroups·RoleGroups.** 부서별 보안 그룹 9개는 단일 도메인의 기존 글로벌 보안 그룹을 유지한다. 실제 권한 대상과 중첩 방식을 검토한 뒤 범위를 승인한다. 역할별 그룹은 별도 OU에 두고 그룹 이름·범위·역할 대응은 별도로 승인한다.
- **ServiceAccounts.** 전용 인증 조회 주체와 프로비저닝 Worker 주체의 신규 제공 방안을 검토한다. 계정 종류, 자격증명 수명주기, 운영 담당, 권한과 실효 위임을 승인한다. Worker에는 승인된 관리 대상의 작업 단위로 권한을 부여한다.
- **Retired.** 승인된 이동 경로·상속·위임과 퇴직 후 접근 차단을 확인한다. 이동 시 기존 연결 식별자와 퇴직 이력을 보존한다.

## 부서별 DC01 매핑

각 행은 [조직 매핑](organization-mapping.md#부서별-연결)의 조직명·상위 코드·UI 표시명과 같은 부서 코드로 연결한다. DB 부서 행을 재사용한다. 사용자 OU의 목표 DN은 `OU=<부서 코드>,OU=Users,OU=OfficeManLab,<도메인 기준 DN>`이다. 기본 Users 컨테이너와 구분한다. 부서별 경로는 다음 표에서 회사 OU 기준으로 표시한다. 업무톡 역할은 별도 승인 결과를 사용하며 승인 응답의 `role`과 DB의 `user_account.role`이 기준이다.

| 부서 코드 | 사용자 OU 논리 경로 | DB 시드의 AD 보안 그룹 | 기존 AD 객체 재사용 | 새 AD 객체 필요 | 업무톡 역할 매핑 |
| --- | --- | --- | --- | --- | --- |
| HR | Users / HR | AD_GRP_HR | OU·그룹 재사용 | 없음 | 별도 승인 |
| FIN | Users / FIN | AD_GRP_FIN | OU·그룹 재사용 | 없음 | 별도 승인 |
| LGL | Users / LGL | AD_GRP_LGL | OU·그룹 재사용 | 없음 | 별도 승인 |
| OPS | Users / OPS | AD_GRP_OPS | OU·그룹 재사용 | 없음 | 별도 승인 |
| CX | Users / CX | AD_GRP_CX | OU·그룹 재사용 | 없음 | 별도 승인 |
| PLN | Users / PLN | AD_GRP_PLN | OU·그룹 재사용 | 없음 | 별도 승인 |
| ENG | Users / ENG | AD_GRP_ENG | OU·그룹 재사용 | 없음 | 별도 승인 |
| INF | Users / INF | AD_GRP_INF | OU·그룹 재사용 | 없음 | 별도 승인 |
| SLS | Users / SLS | AD_GRP_SLS | OU·그룹 재사용 | 없음 | 별도 승인 |
| COMMON | 사용자 OU 후보 제외 | AD_GRP_COMMON (DB 시드) | 기존 그룹 없음 | 사용자 OU 제외, 그룹 필요 여부 미확정 | 공통 콘텐츠 분류 |

과도기·격리 OU의 필요와 위치, 동적 TF의 AD 반영 기준, 공유·중첩 그룹의 회수 범위는 미확정이다. `PUBLIC`·`ALL_EMP`의 접근 범위는 앱 문서 ACL에서 처리한다.

## 운영 검토 조건

1. 구현 승인 직전에 도메인 전체 OU와 그룹을 재조회하고, 이름·어카운트 이름 충돌 및 별도 운영 객체의 재사용 가능성을 다시 확인한다. 재사용 판단에는 유형·범위·소유자·중첩·서비스 의존성과 승인된 내부 DN 및 GUID를 대조한다. [Microsoft Get-ADOrganizationalUnit](https://learn.microsoft.com/en-us/powershell/module/activedirectory/get-adorganizationalunit) · [Microsoft Get-ADGroup](https://learn.microsoft.com/en-us/powershell/module/activedirectory/get-adgroup)
2. 도메인 기본 OU·보안 그룹은 운영 시스템용으로 두고 업무톡의 관리 권한과 분리한다. 전용 관리 OU에서 읽기 주체와 Worker의 권한, 소스·목적지 OU 이동, 그룹 멤버 변경, 권한 상속·거부, 수동 멤버십 보존·회수 및 특권 그룹 제외를 검증한다. 실제 DN·GUID와 ACL 원본의 대조는 승인된 내부 경로에서 수행한다.
3. LDAPS 정상화 업무에서 운영 클라이언트가 쓰는 이름 해석, 인증서 이름·신뢰 체인, TLS 연결과 인증된 조회를 검증한다. [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/)
4. 겸직 및 기간 한정 열람의 AD 범위와 구현 착수는 기존 정책·승인 과제로 검토한다. [정책 충돌](policy-conflicts.md#6-겸직과-기간-한정-열람) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)
