#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ServerFqdn,
    [Parameter(Mandatory)]
    [ipaddress]$ServerAddress,
    [Parameter(Mandatory)]
    [ipaddress]$ManagementAddress,
    [Parameter(Mandatory)]
    [string]$RootCertificate,
    [Parameter(Mandatory)]
    [string]$ServerCertificate,
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string]$RootSha256,
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string]$ServerSha256,
    [switch]$Apply
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-HttpsListeners {
    foreach ($listener in Get-ChildItem WSMan:\localhost\Listener) {
        $values = @{}
        foreach ($value in Get-ChildItem -LiteralPath $listener.PSPath) {
            $values[$value.Name] = $value.Value
        }
        if ($values['Transport'] -eq 'HTTPS') {
            [pscustomobject]@{ Item = $listener; Values = $values }
        }
    }
}

function Test-WinRmPort {
    param($PortFilter)

    if ([string]$PortFilter.Protocol -notin 'TCP','6','Any','256') { return $false }
    foreach ($port in $PortFilter.LocalPort) {
        if ($port -in 'Any','5986') { return $true }
        if ($port -match '^(\d+)-(\d+)$' -and [int]$Matches[1] -le 5986 -and [int]$Matches[2] -ge 5986) { return $true }
    }
    return $false
}

function Assert-ApprovedLeafChain {
    param($Leaf, $Root)

    $chain = [Security.Cryptography.X509Certificates.X509Chain]::new($true)
    try {
        $chain.ChainPolicy.RevocationMode = 'Online'
        $chain.ChainPolicy.RevocationFlag = 'ExcludeRoot'
        $chain.ChainPolicy.UrlRetrievalTimeout = [TimeSpan]::FromSeconds(20)
        $null = $chain.ChainPolicy.ApplicationPolicy.Add([Security.Cryptography.Oid]::new('1.3.6.1.5.5.7.3.1'))
        if (-not $chain.Build($Leaf)) {
            throw "server leaf chain or revocation failed: $($chain.ChainStatus.Status -join ', ')."
        }
        $anchor = $chain.ChainElements[$chain.ChainElements.Count - 1].Certificate
        if ($anchor.Thumbprint -ne $Root.Thumbprint) { throw 'The leaf validated to a different CA.' }
    } finally {
        $chain.Dispose()
    }
}

$computer = Get-CimInstance Win32_ComputerSystem
if ($computer.DomainRole -notin 4,5 -or "$($computer.DNSHostName).$($computer.Domain)" -ine $ServerFqdn) {
    throw 'Run on the approved DC console.'
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Elevated console required.' }
if ($ServerAddress.AddressFamily -ne 'InterNetwork' -or $ManagementAddress.AddressFamily -ne 'InterNetwork' -or
    [ipaddress]::IsLoopback($ManagementAddress) -or $ManagementAddress.Equals([ipaddress]::Any) -or $ServerAddress.Equals($ManagementAddress)) {
    throw 'Supply the two distinct, approved IPv4 addresses.'
}
$bound = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $ServerAddress.ToString()
$network = Get-NetConnectionProfile -InterfaceIndex $bound.InterfaceIndex
if ($network.NetworkCategory -ne 'DomainAuthenticated') { throw 'The DC binding is not on the domain firewall profile.' }
$domainProfile = Get-NetFirewallProfile -Name Domain -PolicyStore ActiveStore
if ([string]$domainProfile.Enabled -ne 'True' -or [string]$domainProfile.DefaultInboundAction -eq 'Allow' -or
    [string]$domainProfile.AllowLocalFirewallRules -eq 'False' -or [string]$domainProfile.AllowInboundRules -eq 'False') {
    throw 'The active domain firewall does not support the intended restricted inbound rule.'
}

if ((Get-Service WinRM).Status -ne 'Running' -or -not (Get-PSSessionConfiguration -Name Microsoft.PowerShell -ErrorAction SilentlyContinue)) {
    throw 'The existing WinRM service or PowerShell endpoint is unavailable.'
}
if ([string](Get-Item WSMan:\localhost\Service\Auth\Basic).Value -ne 'false' -or
    [string](Get-Item WSMan:\localhost\Service\AllowUnencrypted).Value -ne 'false' -or
    [string](Get-Item WSMan:\localhost\Service\Auth\Negotiate).Value -ne 'true') {
    throw 'Existing authentication policy needs review before creating the listener.'
}
if ((Get-FileHash -LiteralPath $RootCertificate -Algorithm SHA256).Hash -ine $RootSha256 -or
    (Get-FileHash -LiteralPath $ServerCertificate -Algorithm SHA256).Hash -ine $ServerSha256) {
    throw 'Certificate file digest mismatch.'
}

$root = [Security.Cryptography.X509Certificates.X509Certificate2]::new((Resolve-Path -LiteralPath $RootCertificate).Path)
$leaf = [Security.Cryptography.X509Certificates.X509Certificate2]::new((Resolve-Path -LiteralPath $ServerCertificate).Path)
$eku = @($leaf.Extensions | Where-Object { $_ -is [Security.Cryptography.X509Certificates.X509EnhancedKeyUsageExtension] } |
    ForEach-Object { $_.EnhancedKeyUsages } | Select-Object -ExpandProperty Value)
if ($leaf.GetNameInfo('SimpleName', $false) -ine $ServerFqdn -or
    $leaf.GetNameInfo('DnsFromAlternativeName', $false) -ine $ServerFqdn -or
    $eku.Count -ne 1 -or '1.3.6.1.5.5.7.3.1' -notin $eku -or
    $leaf.SignatureAlgorithm.Value -ne '1.2.840.113549.1.1.11' -or
    ($leaf.NotAfter.ToUniversalTime() - $leaf.NotBefore.ToUniversalTime()).TotalDays -gt 365 -or
    $leaf.NotAfter -gt $root.NotAfter -or
    (Get-Date) -lt $leaf.NotBefore -or (Get-Date) -gt $leaf.NotAfter) {
    throw 'The leaf certificate name, EKU, or validity does not match.'
}

$rootStore = "Cert:\LocalMachine\Root\$($root.Thumbprint)"
$leafStore = "Cert:\LocalMachine\My\$($leaf.Thumbprint)"
$hasRoot = Test-Path -LiteralPath $rootStore
$hasLeaf = Test-Path -LiteralPath $leafStore
if ($hasRoot) { Assert-ApprovedLeafChain $leaf $root }
if ($hasLeaf -and -not (Get-Item -LiteralPath $leafStore).HasPrivateKey) { throw 'The installed leaf has no private key.' }
if (-not $hasLeaf) {
    $pending = @(Get-ChildItem Cert:\LocalMachine\REQUEST | Where-Object {
        $_.GetPublicKeyString() -ceq $leaf.GetPublicKeyString()
    })
    if ($pending.Count -ne 1) { throw 'No unique pending machine request matches the server public key.' }
    if (-not $pending[0].HasPrivateKey) { throw 'The pending machine key is unavailable. Review enrollment before importing trust.' }
}

function Assert-ScopedRule($Rule) {
    $af = $Rule | Get-NetFirewallAddressFilter
    $pf = $Rule | Get-NetFirewallPortFilter
    if ([string]$Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or
        $Rule.Action -ne 'Allow' -or [string]$Rule.Profile -ne 'Domain' -or
        @($af.RemoteAddress).Count -ne 1 -or [string]$af.RemoteAddress -notin $ManagementAddress.ToString(),"$ManagementAddress/32" -or
        @($af.LocalAddress).Count -ne 1 -or [string]$af.LocalAddress -notin $ServerAddress.ToString(),"$ServerAddress/32" -or
        [string]$pf.Protocol -notin 'TCP','6' -or [string]$pf.LocalPort -ne '5986' -or
        [string]($Rule | Get-NetFirewallServiceFilter).Service -ne 'WinRM') {
        throw 'The effective rule does not match the single approved management source.'
    }
}

$ruleName = 'OfficeManLab-WinRM-HTTPS-Management'
$targetListener = "IP:$ServerAddress"
$existingListeners = @(Read-HttpsListeners)
if ($existingListeners.Count -gt 1 -or ($existingListeners.Count -eq 1 -and
    ($existingListeners[0].Values['Address'] -ne $targetListener -or
        $existingListeners[0].Values['Hostname'] -ine $ServerFqdn -or
        $existingListeners[0].Values['Port'] -ne '5986' -or
        $existingListeners[0].Values['CertificateThumbprint'] -ine $leaf.Thumbprint))) {
    throw 'An incompatible HTTPS listener is present. Review it without replacing it.'
}

$existingRule = Get-NetFirewallRule -Name $ruleName -PolicyStore PersistentStore -ErrorAction SilentlyContinue
if ($existingRule) {
    Assert-ScopedRule $existingRule
}
$activeRule = Get-NetFirewallRule -Name $ruleName -PolicyStore ActiveStore -ErrorAction SilentlyContinue
if ($activeRule) { Assert-ScopedRule $activeRule }
if ([bool]$existingRule -ne [bool]$activeRule) { throw 'Persistent and effective rules disagree.' }
$overlap = @(
    foreach ($rule in Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Inbound -Action Allow) {
        if ($rule.Name -eq $ruleName -or [string]$rule.Profile -notmatch 'Any|Domain') { continue }
        if (-not (Test-WinRmPort ($rule | Get-NetFirewallPortFilter))) { continue }
        $svc = [string]($rule | Get-NetFirewallServiceFilter).Service
        $prog = [string]($rule | Get-NetFirewallApplicationFilter).Program
        if ($svc -in '', 'Any', 'WinRM' -and ($prog -in '', 'Any', 'System' -or $prog -match '\\svchost\.exe$')) { $rule.Name }
    }
)
if ($overlap.Count -gt 0) { throw "Review overlapping inbound allow rules before exposing 5986: $($overlap -join ', ')." }

[pscustomobject]@{
    WinRMPort = 5986
    ExistingMatchingListener = ($existingListeners.Count -eq 1)
    ExistingRestrictedRule = [bool]$existingRule
    RootPresent = $hasRoot
    LeafWithPrivateKeyPresent = $hasLeaf
    Mode = if ($Apply -and -not $WhatIfPreference) { 'Apply' } else { 'Audit' }
}
if (-not $Apply -or -not $PSCmdlet.ShouldProcess($ServerFqdn, 'Install reviewed certificate and enable scoped WinRM HTTPS')) { return }

function Assert-ServerKey($installed) {
    if (-not $installed.HasPrivateKey) { throw 'Missing server machine key.' }
    $key = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($installed)
    $pub = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($leaf)
    try {
        if ($key.KeySize -ne 3072) { throw 'Expected the approved RSA 3072 machine key.' }
        if ($key -is [Security.Cryptography.RSACryptoServiceProvider]) {
            if ($key.CspKeyContainerInfo.Exportable -or -not $key.CspKeyContainerInfo.MachineKeyStore) { throw 'The CSP key must be a non-exportable machine key.' }
        } elseif ($key -is [Security.Cryptography.RSACng]) {
            if (-not $key.Key.IsMachineKey -or [int]$key.Key.ExportPolicy -ne 0) { throw 'The CNG key must be a non-exportable machine key.' }
        } else { throw 'Unrecognized key provider.' }
        $challenge = [guid]::NewGuid().ToByteArray()
        $padding = [Security.Cryptography.RSAEncryptionPadding]::Pkcs1
        $response = $key.Decrypt($pub.Encrypt($challenge,$padding),$padding)
        if ([Convert]::ToBase64String($challenge) -cne [Convert]::ToBase64String($response)) { throw 'Machine key mismatch.' }
    } finally { if ($key) { $key.Dispose() }; if ($pub) { $pub.Dispose() } }
}

$ruleAdded = $false
$listenerAdded = $null
try {
    if ($hasLeaf) { Assert-ServerKey (Get-Item -LiteralPath $leafStore) }
    else { Assert-ServerKey $pending[0] }
    if (-not $hasRoot) {
        $null = Import-Certificate -FilePath $RootCertificate -CertStoreLocation Cert:\LocalMachine\Root
        Write-Host 'Imported the verified public CA certificate.'
    }
    Assert-ApprovedLeafChain $leaf $root
    if (-not $hasLeaf) {
        & certreq.exe -q -accept -machine $ServerCertificate | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'The leaf could not be associated with the pending machine key.' }
    }
    Assert-ServerKey (Get-Item -LiteralPath $leafStore)
    if ($existingListeners.Count -eq 0) {
        $listenerAdded = New-Item -Path WSMan:\localhost\Listener -Address $targetListener -Transport HTTPS -HostName $ServerFqdn -CertificateThumbPrint $leaf.Thumbprint
    }
    if (-not $existingRule) {
        $null = New-NetFirewallRule -Name $ruleName -DisplayName 'OfficeManLab WinRM HTTPS from management PC' -PolicyStore PersistentStore -Direction Inbound -Action Allow -Enabled True -Profile Domain -Protocol TCP -LocalPort 5986 -LocalAddress $ServerAddress.ToString() -RemoteAddress $ManagementAddress.ToString() -Service WinRM
        $ruleAdded = $true
    }
    $effective = Get-NetFirewallRule -Name $ruleName -PolicyStore ActiveStore
    Assert-ScopedRule $effective
    $activeListener = @(Read-HttpsListeners)
    if (-not $effective -or $activeListener.Count -ne 1 -or $activeListener[0].Values['Port'] -ne '5986' -or
        $activeListener[0].Values['Address'] -ne $targetListener -or $activeListener[0].Values['Hostname'] -ine $ServerFqdn -or
        $activeListener[0].Values['CertificateThumbprint'] -ine $leaf.Thumbprint) {
        throw 'The new listener or firewall rule is not effective.'
    }
    Write-Host 'WinRM HTTPS is configured. Validate the TLS peer and a PowerShell session from the management PC.'
} catch {
    $failure = $_
    if ($ruleAdded) {
        try { Remove-NetFirewallRule -Name $ruleName -PolicyStore PersistentStore } catch { Write-Warning 'New rule rollback needs review.' }
    }
    if ($null -ne $listenerAdded) {
        try { Remove-Item -LiteralPath $listenerAdded.PSPath -Recurse -Force } catch { Write-Warning 'New listener rollback needs review.' }
    }
    Write-Warning 'Review any CA or leaf installed in this run before retrying. Machine keys, previous listeners, and existing firewall rules were retained.'
    throw $failure
}
