#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ServerFqdn
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$machine = Get-CimInstance Win32_ComputerSystem
if ($machine.DomainRole -notin 4,5 -or "$($machine.DNSHostName).$($machine.Domain)" -ine $ServerFqdn) {
    throw 'Run on the approved domain controller.'
}
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Use Windows PowerShell 5.1 on the DC.' }

# Each snapshot is new. Only local administrators and SYSTEM have access.
$folder = Join-Path $env:ProgramData ('DcTransport-' + [guid]::NewGuid().ToString('N'))
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in 'S-1-5-18','S-1-5-32-544') {
    $id = [Security.Principal.SecurityIdentifier]::new($sid)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($id,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
}
if (Test-Path -LiteralPath $folder) { throw 'Snapshot path in use.' }
$null = [IO.Directory]::CreateDirectory($folder, $acl)
$actual = Get-Acl -LiteralPath $folder
$rules = @($actual.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
if (-not $actual.AreAccessRulesProtected -or $rules.Count -ne 2 -or
    @($rules | Where-Object { $_.IdentityReference.Value -notin 'S-1-5-18','S-1-5-32-544' }).Count) {
    throw 'Unable to protect the backup directory.'
}
Write-Host "Local snapshot: $folder"
& netsh.exe advfirewall export "$folder\before.wfw" | Out-Null
if ($LASTEXITCODE -ne 0 -or (Get-Item -LiteralPath "$folder\before.wfw").Length -eq 0) { throw 'Firewall export failed.' }
Get-NetFirewallProfile -PolicyStore ActiveStore | Export-Clixml -LiteralPath "$folder\profiles.xml"
Get-NetFirewallRule -PolicyStore ActiveStore -Direction Inbound -Enabled True |
    Select-Object Name,Profile,Action,PolicyStoreSourceType | Export-Clixml -LiteralPath "$folder\inbound.xml"
foreach ($query in 'get winrm/config','enumerate winrm/config/listener') {
    $verb, $uri = $query.Split(' ')
    $output = & winrm.cmd $verb $uri
    if ($LASTEXITCODE -ne 0 -or -not $output) { throw 'WinRM configuration capture failed.' }
    $output | Set-Content -LiteralPath "$folder\winrm-$verb.txt" -Encoding UTF8
}
$ntdsPath = 'HKLM:\SOFTWARE\Microsoft\Cryptography\Services\NTDS\SystemCertificates\My\Certificates'
$ntds = @()
if (Test-Path -LiteralPath $ntdsPath) {
    $ntds = @(Get-ChildItem -LiteralPath $ntdsPath | Select-Object -ExpandProperty PSChildName)
}
$inventory = @(
    foreach ($store in 'Root','CA','My','REQUEST') {
        if (-not (Test-Path -LiteralPath "Cert:\LocalMachine\$store")) { continue }
        foreach ($cert in Get-ChildItem -LiteralPath "Cert:\LocalMachine\$store") {
            $file = "$store-$($cert.Thumbprint).cer"
            [IO.File]::WriteAllBytes((Join-Path $folder $file), $cert.RawData)
            [pscustomobject]@{Store=$store; Thumbprint=$cert.Thumbprint; HasKey=$cert.HasPrivateKey; End=$cert.NotAfter}
        }
    }
)
$dc = Get-ADDomainController -Identity $ServerFqdn -Server $ServerFqdn
$rootDse = Get-ADRootDSE -Server $ServerFqdn
$domain = Get-ADDomain -Server $ServerFqdn
$adSettings = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\NTDS\Parameters' |
    Select-Object LDAPServerIntegrity,LdapEnforceChannelBinding,'DSA not writable'
$state = [ordered]@{
    CollectedUTC = [datetime]::UtcNow.ToString('o')
    Server = $ServerFqdn
    Dc = $dc | Select-Object HostName,Site,IsGlobalCatalog,IsReadOnly,OperatingSystem,IPv4Address
    RootDse = $rootDse | Select-Object dnsHostName,isSynchronized,isGlobalCatalogReady,defaultNamingContext
    Domain = $domain | Select-Object DNSRoot,DomainMode,Forest
    Settings = $adSettings
    Services = @(Get-Service WinRM,NTDS,DNS | Select-Object Name,@{n='State';e={[string]$_.Status}})
    Addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Select-Object IPAddress,InterfaceIndex)
    Zones = @(Get-DnsServerZone | Select-Object ZoneName,ZoneType,IsDsIntegrated)
    LdapSrv = @(Resolve-DnsName -Server 127.0.0.1 -Name "_ldap._tcp.dc._msdcs.$($domain.DNSRoot)" -Type SRV -DnsOnly |
        Where-Object Type -eq 'SRV' | Select-Object NameTarget,Port)
    NtdsPersonalThumbprints = $ntds
    PublicCertificates = $inventory
}
$state | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath "$folder\state.json" -Encoding UTF8
$manifest = @(Get-ChildItem -LiteralPath $folder -File | Get-FileHash -Algorithm SHA256 | Select-Object Path,Hash)
$manifest | Export-Csv -LiteralPath "$folder\manifest.csv" -NoTypeInformation -Encoding UTF8
$recorded = @(Import-Csv -LiteralPath "$folder\manifest.csv")
if ($recorded.Count -ne $manifest.Count) { throw 'Snapshot manifest incomplete.' }
foreach ($entry in $recorded) {
    if ((Get-FileHash -LiteralPath $entry.Path -Algorithm SHA256).Hash -ne $entry.Hash) { throw 'Snapshot hash mismatch.' }
}
[pscustomobject]@{
    Directory = $folder
    VerifiedFiles = $recorded.Count
    NtdsPersonal = $ntds.Count
    IsGC = $dc.IsGlobalCatalog
    ServicesOK = (@($state.Services | Where-Object State -ne 'Running').Count -eq 0)
    DnsOK = (@($state.LdapSrv | Where-Object { $_.NameTarget.TrimEnd('.') -ieq $ServerFqdn -and $_.Port -eq 389 }).Count -gt 0)
}
