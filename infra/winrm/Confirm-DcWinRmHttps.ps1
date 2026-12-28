#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ServerFqdn,
    [Parameter(Mandatory)]
    [Alias('ExpectedAddress')]
    [ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')]
    [string]$ExpectedAddressInput,
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string]$ExpectedLeafSha256,
    [pscredential]$Credential,
    [switch]$KeepSession
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ExpectedAddress = [ipaddress]$ExpectedAddressInput
$resolved = @(Resolve-DnsName -Name $ServerFqdn -Type A -DnsOnly | Where-Object Type -eq 'A' | Select-Object -ExpandProperty IPAddress)
if (@($resolved | Select-Object -Unique).Count -ne 1 -or $resolved[0] -ne $ExpectedAddress.ToString()) {
    throw 'The management PC does not resolve the FQDN to the approved address.'
}
$tcp = [Net.Sockets.TcpClient]::new()
$tls = $null
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $pending = $tcp.ConnectAsync($ExpectedAddress, 5986)
    if (-not $pending.Wait(5000)) { throw 'WinRM HTTPS did not respond on TCP 5986.' }
    $tcp.ReceiveTimeout = 15000
    $tcp.SendTimeout = 15000
    $tls = [Net.Security.SslStream]::new($tcp.GetStream(), $false)
    $tls.AuthenticateAsClient($ServerFqdn, $null, [Security.Authentication.SslProtocols]::None, $true)
    $peer = [BitConverter]::ToString($sha.ComputeHash($tls.RemoteCertificate.GetRawCertData())).Replace('-','')
    if ($peer -ine $ExpectedLeafSha256) { throw 'The trusted TLS peer differs from the approved WinRM leaf.' }
    $tlsVersion = [string]$tls.SslProtocol
} finally {
    if ($tls) { $tls.Dispose() }
    $sha.Dispose()
    $tcp.Dispose()
}

if (-not $Credential) {
    $Credential = Get-Credential -Message 'HTTPS identity verified. Use an approved domain-qualified account (DOMAIN\user or user@domain).'
}
if (-not $Credential) { throw 'Existing DC administrator credentials are required.' }
if ($Credential.Password.Length -lt 1 -or $Credential.UserName -notmatch '^(?:[^\\@.\s]+\\[^\\@\s]+|[^@\\\s]+@[^@\\\s]+)$') {
    throw 'Enter a domain-qualified account and a nonempty password in the local credential prompt.'
}
$identity = Test-WSMan -ComputerName $ServerFqdn -Port 5986 -UseSSL -Authentication Negotiate -Credential $Credential -ErrorAction Stop
if (-not $identity) { throw 'No WS-Management identity returned by the HTTPS endpoint.' }

$session = $null
$probeFolder = $null
$remoteProbe = $null
$localProbe = $null
$returnedProbe = $null
$ownsRemoteProbe = $false
$removeProbe = {
    param($TargetSession,$ProbeIdentifier)
        Invoke-Command -Session $TargetSession -ErrorAction Stop -ScriptBlock {
            param([string]$Id)
            if ($Id -notmatch '^[a-f0-9]{32}$') { throw 'Unexpected cleanup ID.' }
            $dir = Join-Path $env:ProgramData "WinRM-test-$Id"
            $path = Join-Path $dir 'out.txt'
            if (Test-Path -LiteralPath $path -PathType Leaf) { Remove-Item -LiteralPath $path -ErrorAction Stop }
            if (Test-Path -LiteralPath $dir -PathType Container) { [IO.Directory]::Delete($dir,$false) }
        } -ArgumentList $ProbeIdentifier
}
$verified = $false
try {
    $connection = @{
        ComputerName = $ServerFqdn
        Port = 5986
        UseSSL = $true
        Authentication = 'Negotiate'
        ConfigurationName = 'Microsoft.PowerShell'
        Credential = $Credential
    }
    $session = New-PSSession @connection
    $server = Invoke-Command -Session $session -ScriptBlock {
        $machine = Get-CimInstance Win32_ComputerSystem
        $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
        [pscustomobject]@{
            Fqdn = "$($machine.DNSHostName).$($machine.Domain)"
            DomainController = ($machine.DomainRole -in 4,5)
            Administrator = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
        }
    }
    if ($server.Fqdn -ine $ServerFqdn -or -not $server.DomainController -or -not $server.Administrator) {
        throw 'The remote endpoint is not the approved DC administrator session.'
    }

    $probeId = [guid]::NewGuid().ToString('N')
    $probeFolder = Join-Path ([IO.Path]::GetTempPath()) "UpmuTok-WinRM-$probeId"
    $null = New-Item -Path $probeFolder -ItemType Directory
    $localProbe = Join-Path $probeFolder 'out.txt'
    $returnedProbe = Join-Path $probeFolder 'back.txt'
    Set-Content -LiteralPath $localProbe -Value $probeId -Encoding Ascii
    $remoteProbe = Invoke-Command -Session $session -ScriptBlock {
        param([string]$Id)
        $ErrorActionPreference = 'Stop'
        if ($Id -notmatch '^[a-f0-9]{32}$') { throw 'Invalid probe ID.' }
        $dir = Join-Path $env:ProgramData "WinRM-test-$Id"
        if (Test-Path -LiteralPath $dir) { throw 'Probe folder in use.' }
        $acl = [Security.AccessControl.DirectorySecurity]::new()
        $acl.SetAccessRuleProtection($true,$false)
        foreach ($sid in 'S-1-5-18','S-1-5-32-544') {
            $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($sid),'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
        }
        $null = [IO.Directory]::CreateDirectory($dir,$acl)
        if (-not (Test-Path -LiteralPath $dir -PathType Container) -or -not (Get-Acl -LiteralPath $dir).AreAccessRulesProtected) {
            throw 'Cannot create protected probe folder.'
        }
        Join-Path $dir 'out.txt'
    } -ArgumentList $probeId -ErrorAction Stop
    $remoteProbe = [string]$remoteProbe
    $ownsRemoteProbe = $true
    $transferMethod = 'Copy-Item'
    try {
        Copy-Item -Path $localProbe -Destination (Split-Path -Parent $remoteProbe) -ToSession $session -ErrorAction Stop
        Copy-Item -Path $remoteProbe -Destination $returnedProbe -FromSession $session -ErrorAction Stop
    } catch {
        # Some Windows PowerShell configurations cannot copy across providers.
        # Exercise the same authenticated session with only this fixed-size nonce.
        $transferMethod = 'Invoke-Command byte array'
        $payload = [IO.File]::ReadAllBytes($localProbe)
        $reply = Invoke-Command -Session $session -ScriptBlock {
            param([string]$Id,[byte[]]$Bytes)
            $ErrorActionPreference = 'Stop'
            if ($Id -notmatch '^[a-f0-9]{32}$' -or $Bytes.Length -gt 36 -or [Text.Encoding]::ASCII.GetString($Bytes).Trim() -cne $Id) {
                throw 'Unexpected transfer probe.'
            }
            $dir = Join-Path $env:ProgramData "WinRM-test-$Id"
            $file = Join-Path $dir 'out.txt'
            if (-not (Test-Path -LiteralPath $file)) { [IO.File]::WriteAllBytes($file,$Bytes) }
            $return = [IO.File]::ReadAllBytes($file)
            if ($return.Length -gt 36 -or [Text.Encoding]::ASCII.GetString($return).Trim() -cne $Id) { throw 'Probe content differs.' }
            [Convert]::ToBase64String($return)
        } -ArgumentList $probeId,$payload -ErrorAction Stop
        [IO.File]::WriteAllBytes($returnedProbe,[Convert]::FromBase64String($reply))
    }
    $remoteDigest = Invoke-Command -Session $session -ScriptBlock {
        param($Path)
        (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    } -ArgumentList $remoteProbe -ErrorAction Stop
    $digest = (Get-FileHash -LiteralPath $localProbe -Algorithm SHA256).Hash
    if ($remoteDigest -ne $digest -or (Get-FileHash -LiteralPath $returnedProbe -Algorithm SHA256).Hash -ne $digest) {
        throw 'File transfer round-trip verification failed.'
    }
    & $removeProbe $session $probeId
    $ownsRemoteProbe = $false
    $firstId = $session.InstanceId
    Remove-PSSession -Session $session
    $session = $null
    $session = New-PSSession @connection
    $again = Invoke-Command -Session $session -ScriptBlock {
        $machine = Get-CimInstance Win32_ComputerSystem
        $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
        if ($machine.DomainRole -notin 4,5 -or -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw 'Reconnected session is not an authorized DC session.'
        }
        "$($machine.DNSHostName).$($machine.Domain)"
    } -ErrorAction Stop
    if ($firstId -eq $session.InstanceId -or $again -ine $ServerFqdn) { throw 'Session reconnection verification failed.' }
    $verified = $true
    [pscustomobject]@{
        Server = $server.Fqdn
        Transport = 'HTTPS'
        TlsProtocol = $tlsVersion
        Port = 5986
        TestWSMan = 'Verified'
        Administration = 'Verified'
        RemoteCommand = 'Verified'
        Reconnection = 'Verified'
        Method = $transferMethod
        FileTransfer = 'Verified both directions with SHA-256'
        Session = if ($KeepSession) { $session } else { $null }
    }
} finally {
    if ($session -and $ownsRemoteProbe) {
        try { & $removeProbe $session $probeId } catch { Write-Warning 'Check protected probe cleanup on the DC.' }
    }
    if ($probeFolder -and (Test-Path -LiteralPath $probeFolder -PathType Container)) {
        foreach ($probe in @($localProbe,$returnedProbe)) {
            if ($probe -and (Test-Path -LiteralPath $probe -PathType Leaf)) { Remove-Item -LiteralPath $probe -ErrorAction Continue }
        }
        Remove-Item -LiteralPath $probeFolder -ErrorAction Continue
    }
    if ($session -and (-not $KeepSession -or -not $verified)) { Remove-PSSession -Session $session }
}
