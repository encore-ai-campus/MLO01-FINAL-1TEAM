# OfficeManLab 회사 AD 인프라

회사 관리 OU는 도메인 루트 아래 `OfficeManLab`이다. 업무톡은 이 디렉터리를 사용하는 애플리케이션이다. 구성은 `Users`와 부서 코드 OU 9개, `DepartmentGroups`, `RoleGroups`, `ServiceAccounts`, `Retired`를 포함한 OU 15개와 글로벌 보안 그룹 9개다. 역할 그룹, 서비스 계정, 사용자, 권한 위임은 별도 승인 범위다. [GitHub PR #173 — docs: 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173) · [Plane 업무 MLO01FINAL-143 — 업무톡 AD 기본 인프라 구축 — 전용 OU와 부서 보안 그룹](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-143/)

| Users 하위 OU | 공식 부서명 | DepartmentGroups의 글로벌 보안 그룹 |
| --- | --- | --- |
| HR | 인사·노무 | `AD_GRP_HR` |
| FIN | 재무·회계·세무 | `AD_GRP_FIN` |
| LGL | 법무·컴플라이언스 | `AD_GRP_LGL` |
| OPS | 경영운영·총무 | `AD_GRP_OPS` |
| CX | 고객운영·CS | `AD_GRP_CX` |
| PLN | 기획·전략 | `AD_GRP_PLN` |
| ENG | 제작·개발 | `AD_GRP_ENG` |
| INF | 인프라·보안 | `AD_GRP_INF` |
| SLS | 영업·마케팅 | `AD_GRP_SLS` |

그룹 설명에는 위 공식명을 그대로 사용하고 업무톡 부서 관리 용도를 덧붙인다. `COMMON`, `PUBLIC`, `ALL_EMP`는 승인된 생성 범위에서 제외된다.

## 기존 회사 트리 전환

관리자 전용 디렉터리에서 아래 예시의 DC와 도메인을 실제 승인 값으로 대체한다. 먼저 기존 DN을 사용하는 외부 스크립트, 예약 작업, 그룹 정책, 서버 설정 및 애플리케이션의 검색 기준을 조사하고 사용 중이면 전환을 보류한다. 스크립트와 함께 제공된 DirectoryLayout.ps1, DirectoryProtection.ps1을 같은 폴더에 둔다. 기초 생성 스크립트는 기존 서비스 이름이 남아 있으면 쓰기 전에 중단한다.

```powershell
$p = @{ Server='dc01.example.internal'; ExpectedDomain='example.internal' }
$plan = .\Update-CompanyDirectory.ps1 @p
$plan | Select-Object Rename,ProtectRoot,ParentReviewRequired,DescriptionChanges,Writes
# 승인된 사전 기록의 GUID 및 설명과 비교한 뒤 실행
.\Update-CompanyDirectory.ps1 @p -ExpectedRootGuid $plan.RootGuid -Apply
.\Update-CompanyDirectory.ps1 @p -ExpectedRootGuid $plan.RootGuid -VerifyOnly
.\Initialize-UpmuTokAD.ps1 @p -ExistingOnly -VerifyOnly
.\Initialize-UpmuTokAD.ps1 @p -ExistingOnly -Apply
```

`CompanyOuName`은 회사 OU 이름이며 기본값은 OfficeManLab이다. 경로는 검증한 도메인 DN과 이름으로 조립한다. 변경 모드는 루트 GUID가 일치하고 하위 인벤토리와 현재 설명이 확인된 경우에만 작동한다. 루트 이름을 바꾸고 설명을 정정한 뒤 루트 객체 자체에만 Delete·DeleteTree 거부 규칙을 추가한다. 도메인 부모의 DeleteChild 권한은 수정하지 않는다. 개체 삭제 보호 플래그와 부모에서 허용되는 별도 삭제 경로를 구분한다. 운영 기록에는 실제 DN, GUID, 구성원과 DACL이 포함되므로 공개하지 않는다. 기존 루트의 삭제 보호 해제, 알 수 없는 설명 덮어쓰기, 미기록 과거 ACL 복구는 지원하지 않는다.

중간 실패 시 변경을 중단하고 같은 DC에서 현재 스냅숏과 최초 기록을 비교한다. 재개 시 같은 GUID만 허용한다. 이름을 되돌릴 경우 원래 이름의 충돌과 외부 참조를 확인한 뒤 별도 승인된 변경 창에서 동일 객체의 이름과 변경된 설명만 복원한다. 보호 해제와 DACL 복원에는 별도 검토가 필요하다. 하위 객체를 삭제하거나 재생성하지 않는다.

## 2026-12-14 회사 OU 전환과 삭제 보호 예외

동일 루트의 이름을 변경하고 루트, Users, HR, SLS, DepartmentGroups, RoleGroups, ServiceAccounts 설명을 정정했다. 적용 직후 전체 검증이 실패해 다시 쓰기 전에 기록을 대조했다. 24개 DN이 예상 위치와 일치하고 GUID 24개, 그룹 SID 9개, 직접 및 상위 멤버십과 24개 객체 및 부모의 DACL이 보존됐다. 두 DB의 부서명과 글로벌 보안 그룹 설명 9개가 일치했다.

하위 OU 14개가 보호된다. 루트에는 기존 Delete 및 DeleteTree 거부가 있으나 부모에 해당 Delete Child 거부가 없고 루트 보호 플래그가 거짓이다. 도메인 ACL을 유지하기로 했다. 기존 거부 ACE를 다시 쓰지 않으며 이 경우 ParentReviewRequired가 참이다. 일반 적용은 중단되고 전체 -VerifyOnly는 계속 실패한다. 15개 모두 보호됐다고 판단하거나 위임 승인 근거로 사용하지 않는다.

승인된 예외 재검증은 최초 기록의 루트 GUID를 고정하고 아래와 같이 수행한다. 두 번째 명령은 쓰기가 필요하면 중단한다. 설명·그룹 검증이 통과했고 재실행 두 차례 모두 생성 및 쓰기 0건, 객체 24개의 uSNChanged 차이 0건이었다. 전후 상세 자료는 관리자 전용 경로에서 보관한다.

~~~powershell
.\Initialize-UpmuTokAD.ps1 @p -ExistingOnly -DescriptionOnly -VerifyOnly
.\Update-CompanyDirectory.ps1 @p -ExpectedRootGuid $plan.RootGuid -Apply -RequireNoChange
~~~

## 2026-12-13 적용 기록

승인된 DC01 관리자 RDP에서 Active Directory 사용자 및 컴퓨터로 `UpmuTok` 하위 OU 14개와 부서별 글로벌 보안 그룹 9개를 만들었다. 신규 OU를 만들 때 삭제 방지를 선택했다. 신규 OU 14개의 개체 속성에서 삭제 방지 체크를 각각 다시 확인했다. 새로 고친 목록에서 부서 OU 9개와 그룹의 공식 설명을 확인했다. 도메인 전체의 그룹 이름과 sAMAccountName 접두어 검색은 0건에서 9건으로 바뀌었다. 직접 멤버가 들어 있는 그룹은 0개였다.

기존 `UpmuTok` 루트에는 자체 삭제 방지가 설정돼 있지 않았다. 루트 자체의 보호 체크는 그대로 유지했다. AD 콘솔의 하위 OU 보호 기능을 사용한 후 상위 OU에서도 자식 삭제 보호를 확인했다. 작업 전후 권한의 정확한 대조는 별도 검토로 남겼다. 엄격한 PowerShell `-VerifyOnly`와 실제 `-Apply` 멱등성 확인은 남아 있다. 두 검증은 기존 루트의 삭제 방지를 요구한다. 기존 루트의 보호 설정 변경은 별도 승인 후 진행한다. 새 객체의 최종 경로와 유형을 AD 콘솔에서 재조회했다.

사용자 자동 생성 후보와 위임 범위는 [AD Worker 설계](account-worker.md)에 있다. Windows PowerShell 5.1에서 `tests/Test-DirectoryFoundationIdempotence.ps1`은 빈 인벤토리 계획 24개, 일치 인벤토리 재적용 시 쓰기 0개 및 기존 루트 보호 불일치 중단을 확인한다. 사용자 생성 모의 테스트는 실제 AD 사용자나 서비스 계정을 생성하지 않는다.

## OU 설명 관리

신규 OU는 부서 공식명 또는 지정된 관리 용도를 `Description`에 함께 저장한다. 전체 실행의 사전 점검은 기존 설명 충돌을 보고하고 쓰기를 중단한다. 기존 인벤토리에서 설명만 검토할 때는 `-DescriptionOnly`를 사용한다. 기본 실행은 읽기와 계획이며, `-Apply`를 추가하면 값이 없는 OU의 설명만 채운다. 기존 비공란 설명은 보존하고 예상값과 현재값을 보고한다. `-DescriptionOnly -VerifyOnly`는 비어 있거나 다른 설명이 남아 있으면 실패한다. 설명 모드에서는 객체 생성, ACL 복구 및 보호 변경을 수행할 수 없다.

스크립트는 Windows PowerShell 5.1에서 한글을 읽을 수 있도록 UTF-8 BOM을 유지한다. 운영의 변경 전후는 [DC01 OU 설명 변경 전후 비교](description-audit.md)에 있다.

## 신규 환경 초기화와 검증

ActiveDirectory 모듈을 사용할 수 있는 승인된 DC01 관리자 PowerShell에서 실행한다. 두 매개변수에 운영 인벤토리의 DC01 FQDN과 AD 도메인 DNS 이름을 넣는다. 스크립트는 지정 DC의 정확한 FQDN과 쓰기 가능 여부, 도메인 일치를 검사하고 모든 읽기와 쓰기를 같은 DC에 고정한다.

```powershell
.\Initialize-UpmuTokAD.ps1 -Server 'dc01.example.internal' -ExpectedDomain 'example.internal'
.\Initialize-UpmuTokAD.ps1 -Server 'dc01.example.internal' -ExpectedDomain 'example.internal' -Apply
.\Initialize-UpmuTokAD.ps1 -Server 'dc01.example.internal' -ExpectedDomain 'example.internal' -VerifyOnly
.\Initialize-UpmuTokAD.ps1 -Server 'dc01.example.internal' -ExpectedDomain 'example.internal' -Apply
```

1. 첫 실행은 모의 실행이다. 초기 비어 있는 상태의 예상값은 `Created=0`, `WouldCreate=24`다. 같은 상위 경로의 OU 이름과 개체 유형, 그룹 CN·sAMAccountName의 도메인 전체 충돌, 예상 DN·범위·유형·설명·기존 OU 삭제 방지를 확인한다. 충돌 발견 시 쓰기 전 중단한다. `-Apply -WhatIf`도 모의 실행으로 처리한다.
2. 적용 시 기존 일치 객체는 조회만 한다. 서명·봉인된 LDAP 세션을 사용해 신규 OU의 개체 DACL에만 삭제 및 하위 트리 삭제 방지 ACE를 추가하고 AD의 `ProtectedFromAccidentalDeletion` 속성으로 검증한다. 상위 개체의 Delete Child 권한을 그대로 두므로 기존 ACL을 사용하는 별도 삭제 경로의 권한은 각자 판단한다. 신규 그룹은 설명과 유형, 범위 및 빈 멤버십을 확인한다. [Microsoft AD 개체 삭제 시 권한 평가](https://learn.microsoft.com/en-us/windows/win32/ad/access-control-and-object-deletion)
3. 적용 후 같은 DC를 다시 조회해 OU 15개와 그룹 9개를 검증한다. 별도 `-VerifyOnly`가 성공하고 재실행이 `Created=0`을 보고해야 한다. 기존 일치 객체의 멤버십은 후속 승인 절차에서 관리한다.
4. 각 실행은 고유 JSON Lines 영수증을 기본적으로 실행 계정의 `LOCALAPPDATA\UpmuTok\AD-Foundation`에 남긴다. 계획, 생성이 반환한 GUID, 생성 후 검증, 오류를 기록한다. 내부 운영 경로에서 승인·스크립트 SHA-256·실행 시간·전후 집계와 함께 보관하고, 공유 PR에는 논리 이름과 집계만 기록한다.

## 중간 실패와 롤백 계획

오류 시 후속 생성을 중단한다. 해당 실행의 `Created` 항목으로 생성 호출의 응답을 확인하고, `CreatedVerified`를 비교해 검증을 통과하지 못한 대상을 찾는다. `Creating`만 남은 경우에는 통신이 중간에 끊겼을 수 있으므로 먼저 AD의 생성 감사와 객체를 대조한다. 이전부터 있던 객체 또는 생성 주체가 불명확한 객체는 보호 설정이 달라도 자동 수정하지 않는다. 실패한 실행이 만든 OU 하나에서 삭제 방지가 중단됐다면 `-ResumeRunId <실패한 Apply 실행 ID>`로 먼저 모의 실행한다. 영수증의 DC·도메인·DN·GUID가 승인된 경로와 실제 객체에 모두 일치해야 한다. `WouldRecover=1`이면 그 OU의 삭제 방지가 남아 있고, `WouldCreate`는 아직 존재하지 않는 객체 수다. 결과를 확인한 후 같은 명령에 `-Apply`를 추가한다. 이미 삭제 방지가 확인된 OU는 그대로 검증한다. 이후 `-ResumeRunId` 없이 `-VerifyOnly`와 재실행을 확인한다.

삭제를 포함한 롤백은 별도 승인 후 실시한다. 한 실행의 `Created` 기록에 있는 GUID·DN·개체 유형을 같은 DC에서 재검증하고 승인 목록과 맞춘다. 그룹의 직접·중첩 멤버십과 타 시스템 참조, OU의 자식·GPO 링크·위임이 비어 있는지 먼저 확인한다. 승인된 그룹을 개별로 처리한 뒤 하위 OU부터 역순으로 진행한다. 삭제 방지 해제가 필요하면 롤백 승인에 포함된 신규 OU 자체만 대상으로 한다. 기존 또는 식별 불명 객체를 발견하거나 OU가 비어 있지 않으면 그 분기에서 중단한다. 재귀 삭제와 부모 ACL 수정은 이 롤백 계획의 범위 밖이다.

LDAPS, DNS, 컨테이너 신뢰 및 모니터링은 [후속 실행 계획](ldaps-dns-plan.md)을 따른다.
