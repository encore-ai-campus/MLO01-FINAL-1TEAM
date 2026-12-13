# 업무톡 AD 기본 인프라

도메인 루트 아래 `UpmuTok`을 설치한다. 구성은 `Users`와 부서 코드 OU 9개, `DepartmentGroups`, `RoleGroups`, `ServiceAccounts`, `Retired`를 포함한 OU 15개와 글로벌 보안 그룹 9개다. 역할 그룹, 서비스 계정, 사용자, 권한 위임은 별도 승인 범위다. [GitHub PR #173 — docs: 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173) · [Plane 업무 MLO01FINAL-143 — 업무톡 AD 기본 인프라 구축 — 전용 OU와 부서 보안 그룹](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-143/)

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

## 실행과 검증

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
