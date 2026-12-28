# 변경 승인과 복구 절차 · 12월 28일

실제 적용은 모두 보류한다. 아래 스크립트는 승인 검토용이다. 명령 인수는 접근 통제와 변경 승인을 대체할 수 없다. 운영에서는 별도 검토자가 대상·해시·변경 시간·복구 경로·실효 권한을 확인한다. 영수증은 관리자만 읽을 수 있는 별도 로컬 디렉터리에 보관하고 저장소에 포함하지 않는다.

## 현황과 실행 순서

| 순서 | 사전 조건과 작업 | 확인 및 되돌리기 |
|---|---|---|
| 1 | 관리자 집계 OU 15, 보호 14, 부서 보안 그룹 9, 역할 그룹 0을 기준으로 시작한다. 운영 직전 도메인과 대상 GUID·DN·ACL·소유권·멤버십을 재확인한다 | 기존 보호 예외 유지. 도메인 ACL, OU와 부서 그룹은 쓰지 않는다 |
| 2 | 비상 RDP 경로 확보 후 5986 원본 주소 범위 정책을 별도 승인한다 | 관리 PC 접속과 다른 시험 원본의 거부를 확인한다. 실패 시 기존 두 규칙 복구 |
| 3 | 역할 그룹을 하나씩 승인하고 빈 그룹을 생성한다. 같은 이름 또는 GUID 충돌 시 중단한다 | 관리 대상 목록을 철회하고 추가한 위임을 회수한다. 비어 있는 새 그룹만 보류 표시하고 삭제하지 않는다 |
| 4 | 최소 권한과 서비스 주체 분리를 독립 검토한다 | 인증 계정 쓰기 거부와 Worker의 비허용 대상 변경 거부를 확인한다. 이번에 추가한 ACE만 복원한다 |
| 5 | 서버 아키텍처 담당이 검증한 공개 신뢰 자료와 관리자 검토를 받은 대상 목록을 버전별로 준비한다 | 이전 유효 버전 또는 미선택 상태로 복귀한다. 기존 CA를 삭제하지 않는다 |
| 6 | APP 담당 승인 후 별도 일회성 사전 검사, 시험자 한 명의 인증, 폐기와 감사 복구를 확인한다 | 후보만 중지한다. 이전 승인 원장과 계정 차단을 보존하고 AD와 DB의 최신 상태를 대조한다 |

## 5986 원본 제한

DC에서 기존 단일 출발지 허용과 나머지 IPv4 차단 규칙이 모두 Enforced였다. 관리 PC의 현재 경로 주소에 명시적으로 바인딩한 5986 시험은 같은 네트워크에서 시간 초과됐고 현재 주소가 명시적 차단 범위에 포함됐다. 이 정책 불일치는 연결 차단 조건이다. 개별 패킷 드롭 로그와 다른 동시 원인은 확인하지 않았다. TLS 또는 암호 오류로 분류하지 않는다. [Windows 방화벽 규칙 우선순위](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/rules)

[Set-ManagementSource.ps1](../../infra/ad-worker/Set-ManagementSource.ps1)은 DC01의 모든 프로필(Any)에서 같은 IPv4와 5986으로 제한된 기존 규칙 두 개가 있어야 한다. 예전 Domain 전용 규칙에서는 중단한다. 이 도구는 프로필을 변경하지 않는다. 관리 콘솔에서 스냅샷과 프로필별 실효 정책을 검토해 별도의 승인을 받은 뒤 기존 정책을 전환한다. 원격 PowerShell과 5986 세션은 종료하고 RDP 또는 로컬 콘솔을 유지한다. 관리 PC 고정 주소, 대상 DC 주소, 기존 허용 주소를 별도 승인한다. 새 주소에서 연결한 RDP를 유지하고 복구용 콘솔도 확보한다. Plan은 오프라인 범위 확인, Apply -WhatIf는 DC의 규칙과 RDP 사전 검사다.

- Server, Old, New에 개별 사설 IPv4를 지정한다. Mode는 Plan, Apply 또는 Rollback이다. 실제 변경은 Receipt와 Approval 값 APPROVED-5986-모드 및 확인이 필요하다. 롤백은 기존 인수와 같은 영수증을 사용한다.
- 변경 전 원본 범위를 저장한다. 허용과 역방향 차단을 함께 바꾸고 PersistentStore와 ActiveStore를 다시 읽는다. 실패 시 원본 쌍 복구를 시도한다. 전원 중단·GPO 갱신 등으로 부분 변경이 남으면 콘솔에서 원본과 현재 조건을 비교한 뒤 별도 복구한다. 새 허용 규칙 하나만 추가하지 않는다.
- FQDN과 인증서·폐기 확인 후 Test-WSMan과 인증된 원격 명령, 종료 후 재접속, 비허용 시험 단말 차단을 검증한다. 5985·리스너·인증 방식과 DNS는 변경하지 않는다.

## 역할과 위임

[Set-RoleCandidate.ps1](../../infra/ad-worker/Set-RoleCandidate.ps1)의 기본 Plan은 변경이 없다. Role 값 employee는 UT_ROLE_EMPLOYEE, dept_manager는 UT_ROLE_DEPT_MANAGER이다. DC의 검증된 RoleGroups OU GUID를 ParentGuid로 지정한다. 변경은 Mode, 독립 Receipt, Approval 값 APPROVED-모드-그룹명 및 확인이 필요하다. 원본 부재를 기록하고 생성 직후 GUID 영수증을 남긴다. 중간에 실패하면 intent와 디렉터리를 대조해 재생성을 막는다. Rollback은 등록과 위임을 철회한 뒤 비어 있는 해당 그룹만 withdrawn으로 표시한다. 표시 자체는 ACL이나 멤버십을 회수하지 않는다. 삭제는 별도 승인 대상이다.

[최소 권한표](operations.md)에 따라 svc_upmutok_auth는 필요한 사용자 조회 전용, svc_upmutok_prov는 승인된 일반 사용자 속성과 관리 그룹만 대상으로 한다. 인증 서비스에는 프로비저닝 비밀을 주지 않는다. 생성·이동과 소유권 정리는 별도 관리자 경로로 유지한다. 사용자 상태 비트·암호 초기화·일반 인사 속성 쓰기는 실효 권한과 중개 계층 검증 전 일괄 위임하지 않는다. 계정 생성과 암호 발급도 포함하지 않는다.

[Set-RoleMemberAcl.ps1](../../infra/ad-worker/Set-RoleMemberAcl.ps1)은 두 후보 중 한 개의 [member 속성](https://learn.microsoft.com/en-us/windows/win32/adschema/a-member)에만 WriteProperty를 상속 없이 추가하는 후보이다. 기존 서비스 주체와 그룹의 GUID를 검토한다. 그룹의 member 쓰기 자체로는 추가할 구성원을 제한할 수 없다. 중첩·특권·서비스 주체·관리 외 대상 차단과 간접 권한, 소유권, DACL을 검증할 때까지 사용하지 않는다.

- GroupGuid와 ProvisionerGuid로 Plan을 조회하고 검토한 결과를 ReviewedHash로 지정한다. Apply와 Rollback은 각각 현재 해시, 동일 Receipt, Approval 값 APPROVED-MEMBER-모드-그룹명 및 확인이 필요하다.
- 변경 전 DACL과 전후 해시를 보관한다. 그룹 식별자나 원본이 바뀌면 중단한다. 복구는 해당 ACE만 제거한 결과가 변경 전 해시와 같을 때만 허용한다. 다른 변경을 원본 ACL 전체로 덮어쓰지 않는다.

## APP01 신뢰와 대상 GUID 등록

1. 승인된 관리자 조회로 부서 OU와 보안 그룹 각 9개, 역할 그룹 2개, 퇴직 OU 1개를 확인한다. DN, 회사, 객체 종류, 범위, 소유권과 멤버십을 대조한 뒤 [대상 형식](../../infra/ad-worker/CANDIDATE.md)에 맞춰 21개 서로 다른 소문자 GUID를 routes.json에 기록한다. 독립 검토자는 실 객체·역할 일치와 해시를 승인한다. 형식 검사는 실재 여부를 보증하지 않는다.
2. 기본 신뢰의 발급자 오류와 전용 신뢰 8/8 성공은 이전 실측을 사용한다. 서버 담당이 공개 루트 1개와 유효 CRL 1개를 PEM으로 제공한다. 설치·발급·교체 없이 APP 전용 읽기 전용 경로만 준비한다. 서명, nextUpdate, 서버 이름·용도 및 리프 지문은 별도 검사한다.
3. 소유자만 쓸 수 있는 절대 경로 ROOT 아래에 새 버전 폴더를 만든다. 폴더명은 manifest.json 바이트의 SHA-256이다. JSON은 inventory와 bundle 두 키에 각각 inventory/routes.json과 trust/bundle.pem의 소문자 SHA-256을 기록한다. 실제 비밀을 포함하지 않는다.
4. [select_release.py](../../infra/ad-worker/select_release.py)를 Linux 저장소 루트에서 PYTHONPATH=apps로 실행한다. 인수는 ROOT plan OLD NEW이며 최초 OLD는 none이다. 별도 승인 후 apply와 --approved apply:OLD:NEW를 사용한다. 롤백은 ROOT rollback NEW OLD와 --approved rollback:NEW:OLD로 직전 버전만 선택한다. 두 번째 변경 전에 현재 선택 상태와 승인본을 별도 보관한다.
5. 스크립트는 해시·모양·CA와 CRL 로드만 검증하고 selected.json을 원자적으로 바꾼다. Compose를 직접 재기동하지 않는다. APP 담당자는 선택한 버전의 두 하위 디렉터리와 해시를 기존 [격리 Compose](../../infra/ad-worker/compose.candidate.yaml)에 공급한다. 새 컨테이너에서 636·3269 및 StartTLS 389·3268, 이름·폐기·미신뢰 거부를 확인한다. 이전 묶음도 만료 시 선택하지 않는다. 유효 버전이 없으면 소비자를 정지 상태로 유지한다.

## 이번 검증과 미검증 경계

PowerShell 구문과 계획 출력을 확인했다. 별도 모의 명령에서 기존 5986 규칙 두 개의 적용·복구·두 번째 쓰기 실패, 빈 역할 그룹 생성·멤버십 변경 시 중지·철회 표시를 확인했다. ACL은 구문 검증만 수행했다. Linux의 공개 CA·CRL과 합성 목록으로 선택·복구 및 잘못된 지문, 누락 역할, 오래된 승인 거부를 확인했다. 실제 DC 관리 명령과 APP 서비스 전환은 실행하지 않았다.
