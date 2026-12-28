# 도메인 컨트롤러 인증서와 원격 관리 운영 절차

이 문서는 작업 절차다. 서버별 적용 기록과 원본 증빙은 접근이 제한된 업무 시스템에서 관리한다. 실제 이름, 주소, 인증서, 키, 지문, 계정과 점검 덤프는 저장소에 넣지 않는다.

## 작업 전 확인

- 기존 관리자 콘솔과 비상 접근 경로를 유지한다. Windows PowerShell 5.1 관리자 창에서 아래 명령을 실행한다. 예시 변수에는 별도 승인된 값을 사용한다.
- 서비스, DNS A 및 LDAP SRV, GC 여부, 5985/5986 리스너와 GPO, 실제 관리 PC 원본 IPv4를 대조한다. 대상 주소는 DC에 바인딩된 주소 하나로 한정한다. 동적 주소가 바뀌면 승인을 다시 확인한다.
- 백업은 SYSTEM과 관리자만 읽는 새 로컬 폴더에 만든다. 방화벽 정책, WinRM 구성과 리스너, 컴퓨터 공개 인증서, NTDS 개인 저장소 식별자, 관련 AD 설정과 DNS 상태를 담는다. SHA-256 목록으로 재검증한다. 개인 키, AD 데이터베이스와 시스템 상태 전체 백업은 포함하지 않는다. 실패 시 적용을 중단한다.

```powershell
$before = .\infra\winrm\Save-DcTransportState.ps1 -ServerFqdn $fqdn
$before
.\infra\winrm\Initialize-DcWinRmRequest.ps1 -ServerFqdn $fqdn
```

## 인증서 발급과 수락

1. 발급 CA의 공개 지문, 키 사용 권한, 백업 복구 가능성, 서명된 CRL과 nextUpdate, 배포 경로의 응답을 대조한다. 기존 앱과 다른 발급자라면 별도 신뢰 범위를 확인한다. 다른 발급자의 키나 CRL 경로를 재사용하지 않는다.
2. NTDS 개인 저장소가 우선한다. 다른 후보가 있으면 사용 중인 지문과 의존성을 먼저 확인한다. 기존 머신 요청 및 발급 기록의 공개키가 일치하면 재발급을 생략한다. 새 요청이 필요할 때만 아래 명령을 사용한다.

```powershell
.\infra\winrm\Initialize-DcWinRmRequest.ps1 -ServerFqdn $fqdn -Action RequestCertificate -OutputDirectory $newFolder
```

3. 서버에 내보낼 수 없는 RSA 3072 머신 키를 유지한다. 공개 CSR만 전달하고 별도 경로에서 수신한 SHA-256, 자체 서명, 단일 CN과 DNS SAN, Server Authentication 용도를 대조한다. 서명 PC에서만 CA의 승인된 발급 프로필을 사용한다. 서명은 SHA-256, CA:FALSE, digitalSignature와 keyEncipherment, serverAuth 단일 EKU, 검증된 CRL 주소, 최대 365일과 CA 잔여 유효기간 중 짧은 기간을 적용한다. CSR 확장을 무조건 복사하지 않는다.
4. 원장의 일련번호와 요청 지문을 보존하고 백업을 갱신한다. 서명된 CRL을 DER로 게시하고 재다운로드 후 서명, 번호, 시각을 확인한다. 공개 루트와 서버 인증서를 DER로 전달한다. 클라이언트와 DC가 동일한 CRL에 접근할 수 있어야 한다.
5. 사전 검사에서 하나의 해당 요청, 대상 방화벽 프로필과 정책, Basic 꺼짐, AllowUnencrypted 꺼짐, Negotiate 켜짐을 확인한다. 기존 HTTPS 충돌이나 넓게 허용한 규칙이 있으면 자동 변경을 중단한다. 승인된 PC와 실제 원본을 대조한 다음 적용한다.

```powershell
$argsDc = @{ServerFqdn=$fqdn; ServerAddress=$serverIp; ManagementAddress=$pcIp; RootCertificate=$rootDer; ServerCertificate=$leafDer; RootSha256=$rootHash; ServerSha256=$leafHash}
.\infra\winrm\Enable-DcWinRmHttps.ps1 @argsDc -GuardOtherSources
.\infra\winrm\Enable-DcWinRmHttps.ps1 @argsDc -GuardOtherSources -Apply
```

적용 시 키의 비내보내기 속성과 실제 개인 키 연산을 검사한다. 관리자가 이미 승인·설치한 공개 루트로 체인과 온라인 폐기 상태를 먼저 확인하고 머신 요청 수락 후 키를 재확인한다. 자동 루트 가져오기는 하지 않는다. 기존 HTTP 또는 RDP 경로를 유지한다. HTTPS 리스너와 모든 프로필(Any)의 허용·차단 규칙은 서버 IPv4 하나와 관리 PC IPv4 하나만 사용한다.

기존 허용 규칙이 겹칠 때는 먼저 프로그램, 서비스, 원본과 인증된 차단 예외를 점검한다. 새 적용은 관리 PC 이외의 원본 차단 승인과 `-GuardOtherSources`가 필요하다. Domain·Private·Public의 실효 정책과 모든 프로필의 겹치는 허용 규칙을 검사한다. 기존 Domain 전용 규칙은 별도 승인한 전환 전까지 거부한다. TCP 5986과 지정된 DC IPv4에 한정해 관리 PC 이외의 유니캐스트 원본을 명시적으로 차단한다. 리스너 생성 전에 영구 정책과 실제 정책의 두 주소 범위를 대조한다. 인증된 차단 예외가 있으면 중단한다. HTTP.sys가 수신하는 환경에서는 PID 4를 확인한 후 System 프로그램에 단일 원본 허용 규칙을 적용한다. 관리 PC의 성공과 별도 비관리 호스트의 실패를 모두 확인한다. [Windows 방화벽 규칙 우선순위](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/rules)를 적용한다.

### ActiveStore 적용 상태 및 전환 조건

[Microsoft의 MSFT_NetFirewallRule 정의](https://learn.microsoft.com/en-us/windows/win32/fwp/wmi/wfascimprov/msft-netfirewallrule)에 따르면 원시 값 1은 Full, 5는 InactiveProfile이다. 로컬 NetSecurity에서 단일 상태는 문자열 Enforced, 복수 상태는 ProfileInactive와 Enforced를 함께 표시할 수 있다. 로컬 콘솔에서 아래 조회로 상태 이름과 원시 배열을 함께 확인한다.

```powershell
Get-NetFirewallRule -PolicyStore ActiveStore -Name 'OfficeManLab-WinRM-HTTPS-Management*' | ForEach-Object { [pscustomobject]@{ Action=$_.Action; Profile=$_.Profile; Display=($_.EnforcementStatus -join ','); Codes=($_.CimInstanceProperties['EnforcementStatus'].Value -join ',') } }
```

원시 UInt16 배열에 1이 있어야 한다. 5의 동반은 허용하며 다른 값이 섞이거나 실제 값을 읽지 못하면 중단한다. 별도로 모든 프로필의 정책과 영구·실효 규칙의 주소, 프로그램, 방향, 포트를 검사한다. 적용 상태만으로 접속 성공을 판정할 수 없다.

- Windows 11 빌드 22631, Public 하나가 활성인 환경에서 5.1과 7.6.9로 같은 396건을 조회했다. Any 85건에서 5,1을 관측했다. 숫자와 표시 상태 대조 결과는 각각 적용 146건, 그 외 250건으로 일치했다. 기존 규칙을 변경하지 않았다.
- Server 2019에서 이전에 확인한 값은 두 규칙의 Enforced 표시뿐이다. 실제 코드·프로필 및 해당 OS의 새 스크립트 실행은 승인된 별도 콘솔 검증이 남았다.
- MLO01FINAL-144의 AD 관리 담당자가 기존 Domain 제한 여부를 확인한다. 전환은 별도 승인 후 콘솔과 비상 경로, 백업 및 기존 원본 범위를 확인하고 전 프로필 차단을 검증한 다음 단일 원본 허용을 검증한다. 차단 공백이 생기거나 접속 검증에 실패하면 진행을 중단한다. 기존 보호를 유지하고 승인된 스냅샷과 대조한다. 이 설치기는 기존 규칙을 전환하지 않는다.

## 관리 PC에서 검증

공개 루트의 지문과 신뢰 범위를 먼저 확인한다. FQDN으로 TLS 이름, 체인, 온라인 폐기 상태와 지정된 서버 지문을 검증한 후 보안 창에서만 승인된 자격 증명을 입력한다. 계정 암호를 인수, 파일, 로그에 남기지 않는다.

```powershell
.\infra\winrm\Confirm-DcWinRmHttps.ps1 -ServerFqdn $fqdn -ExpectedAddress $serverIp -ExpectedLeafSha256 $leafHash
```

인증된 Test-WSMan, Invoke-Command의 대상 DC와 관리자 권한, 난수 파일 왕복 SHA-256, 세션 종료와 재접속을 각각 기록한다. 5985 폐기는 관련 자동화와 비상 접근 의존성을 확인하고 별도 승인으로 처리한다.

## 디렉터리 TLS와 서비스 상태

- DC에서 636과 GC가 제공되는 경우 3269에 대해 FQDN, TLS 1.2, 신뢰 체인, 온라인 폐기 상태와 실제 제시된 인증서 지문을 비교한다. 디렉터리 서비스와 Schannel의 신규 오류를 확인한다.
- 자동 선택이 갱신되지 않으면 NTDS 우선순위와 머신 저장소 후보를 확인한다. 승인된 단일 후보일 때만 필요한 권한이 있는 계정으로 서명 및 봉인된 Kerberos LDAP 연결에서 RootDSE의 `renewServerCertificate`를 한 번 요청한다. 자동 재시작과 임의 권한 부여는 하지 않는다.
- 앱 호스트와 컨테이너에서 DNS 및 신뢰를 구분해 확인한다. 아래 예시는 검증한 CA와 현재 서명된 CRL의 PEM 파일을 사용한다. 제시된 인증서 지문도 별도로 대조한다.

```sh
for port in 636 3269; do
  openssl s_client -connect "$FQDN:$port" -servername "$FQDN" -tls1_2 -purpose sslserver -verify_hostname "$FQDN" -verify_return_error -CAfile "$ROOT" -CRL "$CRL" -crl_check -brief </dev/null || exit 1
done
openssl s_client -connect "$FQDN:389" -starttls ldap -servername "$FQDN" -tls1_2 -purpose sslserver -verify_hostname "$FQDN" -verify_return_error -CAfile "$ROOT" -CRL "$CRL" -crl_check -brief </dev/null
```

- 정상 TLS 확인 후에만 승인된 시험 계정으로 암호를 대화형 입력하고 RootDSE 범위만 조회한다. bind 실패 시 자동 재시도를 중단한다. 계정 및 LDAP 응답은 증빙에서 제외한다. AD DS, DNS 서비스, A와 LDAP SRV를 이전 기록과 비교한다.

## 콘솔과 복구 조건

1. 승인된 로컬 콘솔에서 실행한다. 비상 관리 경로를 유지한다. 원격 PowerShell 또는 기존 5986 연결이 있으면 쓰기 전에 중지한다. 네트워크 범주 전환이나 다른 관리자의 변경이 예상되면 작업을 연기한다. 모든 프로필에서 단일 PC 허용과 그 외 원본 차단에 대한 승인을 먼저 확인한다.
2. 사전 스냅샷의 규칙, HTTP·HTTPS 리스너, 주소, 지문과 원본 범위를 승인 기록에 연결한다. 보존 기한은 작업 시작 전 조직 정책으로 지정하고 복구와 검토가 끝날 때까지 유지한다. 기한이 지나면 책임자가 별도 확인하여 정리한다. 자동 삭제는 없다.
3. 잘못된 관리 주소로 적용된 경우 새 주소를 넣어 재실행하지 않는다. 콘솔에서 최초 스냅샷에 없던 전용 허용 규칙 한 개만 이름·포트·주소·프로그램·프로필을 양쪽 저장소에서 대조한 뒤 철회한다. 새 HTTPS 리스너만 WSMan 경로, HTTPS, 바인딩 IP, 5986, 호스트명, 지문을 모두 대조한다. 확인된 경우에만 WSMan의 winrm/config/Listener 리소스에 정확한 Address와 Transport=HTTPS 두 선택자를 지정해 제거한다. 와일드카드나 상위 경로 삭제는 금지한다.
4. 리스너와 5986 수신이 둘 다 없고 원래 차단 규칙도 없었던 경우에만 이번 전용 차단 규칙을 원본 대조 후 제거한다. 수신기나 지문이 다르거나 확인에 실패하면 차단을 유지한다. 기존 HTTP·RDP와 나머지 정책을 기준점과 비교하고 관리 원본을 재승인받는다. 기존 객체의 주소 변경은 최초 설치 도구의 범위 밖이다.
5. 코드의 자동 복구는 이번 실행에서 생성이 확인된 객체에만 적용된다. 프로세스 종료나 생성 응답 유실은 수동 대조가 필요하다. 인증서·기존 신뢰·머신 키는 자동으로 철회하지 않는다.

## 복구와 갱신

### CA 원장과 암호화 백업

1. 기존 발급자와 구분되는 이름과 새 저장 경로를 사용한다. 발급 PC의 보관 폴더는 운영자와 SYSTEM만 허용하고 상속과 재분석 지점을 검사한다. RSA 4096 루트 키를 AES-256으로 암호화하고 난수로 생성한 암호를 별도 사용자 보호 저장소에 보관한다. 서명 프로세스에 입력 스트림으로 전달하고 인수, 환경 변수와 로그에서 제외한다.
2. 루트의 CA 기본 제약, 하위 CA 금지, 인증서 및 CRL 서명 용도와 자체 서명을 확인한다. 동시에 두 작업이 발급 원장을 수정하지 않도록 잠근다. 활성 발급자가 존재하는 경로의 초기화를 거부한다.
3. 초기화, 발급, 폐기 및 CRL 갱신 직후 암호화 키, 공개 인증서, CSR, 발급 원장과 프로필, 다음 일련번호, CRL 번호 및 서명된 CRL을 새 암호화 백업에 저장한다. 복구 자료는 공유 폴더 및 소스 관리에서 제외한다.
4. 격리 폴더에 복원해 전체 파일 수와 파일별 SHA-256, 키와 루트 공개키의 일치, 자체 서명, 원장 중복, CSR과 리프 공개키, CRL 서명과 해당 일련번호의 상태를 확인한다. 검증용 사본은 정리한다. 사용자 범위 DPAPI는 원래 사용자 프로필에 의존한다. 동일 PC 복구 시험만으로 장치 분실 복구를 보장할 수 없다.
5. 실제 복구 시 발급을 중지하고 최신 신뢰 지문, 발급 기록과 공개 CRL 번호를 별도 증빙과 대조한다. 백업이 더 오래됐거나 폐기 이력이 누락됐다면 발급과 게시를 보류한다. 검증한 사본을 별도 승인 후 활성화하고 클라이언트 검증과 새 백업을 수행한다.

### 갱신 및 폐기

**두 스크립트 모두 최초 설치 전용이다.** Initialize는 기존 서버 인증용 키(만료 포함), EKU 제한이 없는 키, 대기 중인 머신 요청 또는 기존 HTTPS 리스너를 발견하면 신규 요청을 거부한다. Enable은 다른 인증서로 바인딩된 리스너를 교체하지 않는다. SAN은 승인한 DNS 이름 하나, EKU는 서버 인증 하나, CA는 false, KeyUsage는 전자서명과 키 암호화, 최초 적용 잔여기간은 최소 30일로 제한한다. 갱신은 별도 작업으로 기존 지문, AD DS 의존성, 새 CSR, 전환 및 이전 유효 바인딩 복구 계획을 승인받는다. 기존 인증서를 지우거나 검사 조건을 낮춰 최초 설치를 반복하지 않는다.

- 갱신은 새 머신 요청과 새 일련번호로 진행한다. 기존 원장과 키를 보존하고 현재 리스너의 지문이 일치할 때만 교체한다. 새 인증서로 모든 TLS 경로와 비상 접근을 확인한 뒤 기존 인증서의 사용 종료를 기록한다.
- 폐기 대상은 발급자와 일련번호, 지문을 모두 대조한다. 폐기 사유와 승인자를 남기고 발급 원장의 해당 리프만 폐기한다. 증가한 CRL 번호, 폐기 일련번호 포함, 서명 및 다음 갱신 시각을 검증한 후 기존 게시본 해시가 일치할 때만 원자 교체한다. 배포 URL에서 다시 받아 폐기한 인증서의 검증 실패와 유효한 인증서의 검증 성공을 확인한다.
- 모니터링은 전용 CRL의 서명, 순번 역행, 만료와 검사 지연을 구분한다. 검사 파일 갱신 중단 또는 수집 실패도 경보한다. 운영 설정이 새 릴리스로 바뀌면 공개 루트, 점검 주기, 규칙과 수집 대상의 지속 여부를 다시 확인한다.

### 서비스 복구

원본 차단을 추가했다면 허용 규칙, 신규 리스너, 원본 차단 순으로 복구한다. 5986 수신이 남아 있으면 차단은 유지한다. 다른 허용 규칙과 충돌할 때는 리스너가 실제로 사라진 것을 확인하기 전까지 차단을 해제하지 않는다.

- 적용 중 리스너 또는 방화벽 검증 실패 시 스크립트는 이번 실행이 추가한 규칙과 리스너만 되돌린다. 이후 클라이언트 검증 실패 시 콘솔을 유지하고 스냅샷과 대조해 신규 규칙의 단일 원본과 리스너의 주소, 포트, 지문을 재확인하고 해당 변경만 되돌린다. 전체 정책 일괄 가져오기는 피한다.
- 인증서는 자동 제거하지 않는다. 기존 리스너 및 AD DS 의존성을 먼저 확인한다. 이전 인증서가 있으면 기존 유효한 바인딩과 제시 지문을 검증한다. 이전 인증서가 없으면 제거 시 LDAPS 중단이 예상된다. 루트 제거와 인증서 폐기는 의존성 확인 및 별도 승인 후 처리한다. 머신 키를 보존하고 폐기 이력이 있는 CRL을 과거 버전으로 되돌리지 않는다.
- TLS 검사 실패, 수집 실패, 만료 지표 누락을 따로 경보한다. 제시 인증서 만료 30일, 14일, 7일 전에 각각 알린다. CRL은 배포본 서명과 nextUpdate를 매일 확인하고 7일 전 갱신, 48시간 전 긴급 경보를 권장한다. CA 만료와 백업 복구도 정기 점검한다.
- 갱신 시 새 공개키와 일련번호, 만료일, 인증서 지문, 대상별 검증 결과를 기록한다. 활성 리스너의 지문 교체는 전용 변경으로 검토한다. 최초 설치 스크립트는 다른 HTTPS 리스너를 덮어쓰지 않는다.

## 참고 문서

[Microsoft AD DS 인증서 선택](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates)과 [인증서 재조회 권한](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-adts/4cf26e43-ae0b-4823-b00c-18205ab78065)을 따른다. 관리 경로는 [WinRM HTTPS](https://learn.microsoft.com/en-us/troubleshoot/windows-client/system-management-components/configure-winrm-for-https)와 [Test-WSMan](https://learn.microsoft.com/en-us/powershell/module/microsoft.wsman.management/test-wsman?view=powershell-7.5)을 참고한다.
