#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ServerFqdn,
    [Parameter(Mandatory)]
    [Alias('ServerAddress')]
    [ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')]
    [string]$ServerAddressInput,
    [Parameter(Mandatory)]
    [Alias('ManagementAddress')]
    [ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')]
    [string]$ManagementAddressInput,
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
    [switch]$GuardOtherSources,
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

function Assert-LocalChange {
    if ($null -ne (Get-Variable PSSenderInfo -ValueOnly -ErrorAction SilentlyContinue)) {
        throw 'Use the approved DC console. Remote application is prohibited.'
    }
    if (@(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
        $_.LocalPort -eq 5986 -and $_.State -eq 'Established'
    }).Count) { throw 'Drain HTTPS management sessions and keep console access.' }
}

function Assert-FirewallProfiles {
    foreach ($name in 'Domain','Private','Public') {
        $profiles = @(Get-NetFirewallProfile -Name $name -PolicyStore ActiveStore -ErrorAction Stop)
        if ($profiles.Count -ne 1 -or [string]$profiles[0].Enabled -ne 'True' -or
            [string]$profiles[0].DefaultInboundAction -notin 'Block','NotConfigured' -or
            [string]$profiles[0].AllowLocalFirewallRules -notin 'True','NotConfigured' -or
            [string]$profiles[0].AllowInboundRules -notin 'True','NotConfigured') {
            throw 'All firewall profiles must enforce the restricted local rules.'
        }
    }
}

function Assert-CertificateProfile($Leaf,$Root,[string]$Name) {
    $now = Get-Date
    $bc = @($Leaf.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.19' })
    $usage = @($Leaf.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.15' })
    $san = @($Leaf.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.17' })
    $eku = @($Leaf.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.37' })
    if ($bc.Count -ne 1 -or $bc[0].CertificateAuthority -or $usage.Count -ne 1 -or
        [int]$usage[0].KeyUsages -ne 160 -or $san.Count -ne 1 -or $eku.Count -ne 1 -or
        $eku[0].EnhancedKeyUsages.Count -ne 1 -or
        $eku[0].EnhancedKeyUsages[0].Value -ne '1.3.6.1.5.5.7.3.1') {
        throw 'Require CA false, signature and key encipherment, one DNS SAN and server EKU.'
    }
    # A single dNSName in a DER GeneralNames sequence. No locale-dependent Format() parsing.
    $dns = $Leaf.GetNameInfo('DnsFromAlternativeName',$false)
    if (!$dns -or $dns -ine $Name -or $dns.Length -gt 253) { throw 'Unexpected DNS name.' }
    $bytes = [Text.Encoding]::ASCII.GetBytes($dns)
    $tag = if ($bytes.Length -lt 128) { 130,$bytes.Length } else { 130,129,$bytes.Length }
    $size = $tag.Count + $bytes.Length
    $header = if ($size -lt 128) { 48,$size } else { 48,129,$size }
    if ([Convert]::ToBase64String([byte[]]($header + $tag + $bytes)) -cne
        [Convert]::ToBase64String($san[0].RawData)) { throw 'Unexpected SAN set.' }
    if ($Leaf.GetNameInfo('SimpleName',$false) -ine $Name -or
        $Leaf.SignatureAlgorithm.Value -ne '1.2.840.113549.1.1.11' -or
        ($Leaf.NotAfter.ToUniversalTime() - $Leaf.NotBefore.ToUniversalTime()).TotalDays -gt 365 -or
        $Leaf.NotAfter -gt $Root.NotAfter -or $now -lt $Leaf.NotBefore -or
        $Leaf.NotAfter -lt $now.AddDays(30)) { throw 'Invalid initial certificate or less than 30 days left.' }
}

function Assert-ListenerIdentity($Listener,[string]$CreatedPath) {
    $v = $Listener.Values
    if (!$CreatedPath -or $CreatedPath -notmatch '^(?:Microsoft\.WSMan\.Management\\)?WSMan::localhost\\Listener\\Listener_-?[0-9]+\z' -or
        $Listener.Item.PSPath -ine $CreatedPath -or $v['Transport'] -ine 'HTTPS' -or
        $v['Address'] -ine $targetListener -or [string]$v['Port'] -ne '5986' -or
        $v['Hostname'] -ine $ServerFqdn -or $v['CertificateThumbprint'] -ine $leaf.Thumbprint) {
        throw 'Listener identity is absent or changed.'
    }
}

function Undo-NewListener([string]$CreatedPath) {
    $live = @(Read-HttpsListeners)
    if ($live.Count -ne 1) { throw 'Ambiguous HTTPS listener. Retain source protection.' }
    Assert-ListenerIdentity $live[0] $CreatedPath
    Remove-WSManInstance -ResourceURI 'winrm/config/Listener' -SelectorSet @{
        Address=$targetListener; Transport='HTTPS'
    } -ErrorAction Stop
    if (@(Read-HttpsListeners).Count) { throw 'HTTPS removal not verified.' }
}

function Undo-NewRule([string]$Name) {
    if ($Name -notin $ruleName,$guardName) { throw 'Unexpected rule name.' }
    $found = @(Get-NetFirewallRule -Name $Name -PolicyStore PersistentStore -ErrorAction Stop)
    if ($found.Count -ne 1 -or $found[0].Name -ne $Name) { throw 'Unexpected rule identity.' }
    if ($Name -eq $ruleName) { Assert-ScopedRule $found[0] }
    else { Assert-OtherSourceBlock $found[0] }
    Remove-NetFirewallRule -Name $Name -PolicyStore PersistentStore -ErrorAction Stop
    if (@(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop | Where-Object Name -eq $Name).Count) {
        throw 'Removal not confirmed.'
    }
}

$ServerAddress = [ipaddress]$ServerAddressInput
$ManagementAddress = [ipaddress]$ManagementAddressInput
if ($Apply) { Assert-LocalChange }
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
Assert-FirewallProfiles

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
Assert-CertificateProfile $leaf $root $ServerFqdn

$rootStore = "Cert:\LocalMachine\Root\$($root.Thumbprint)"
$leafStore = "Cert:\LocalMachine\My\$($leaf.Thumbprint)"
$hasRoot = Test-Path -LiteralPath $rootStore
$hasLeaf = Test-Path -LiteralPath $leafStore
if (-not $hasRoot) { throw 'Approved public root must already be trusted. No automatic root import.' }
Assert-ApprovedLeafChain $leaf $root
if ($hasLeaf -and -not (Get-Item -LiteralPath $leafStore).HasPrivateKey) { throw 'The installed leaf has no private key.' }
if (-not $hasLeaf) {
    $pending = @(Get-ChildItem Cert:\LocalMachine\REQUEST | Where-Object {
        $_.GetPublicKeyString() -ceq $leaf.GetPublicKeyString()
    })
    if ($pending.Count -ne 1) { throw 'No unique pending machine request matches the server public key.' }
    if (-not $pending[0].HasPrivateKey) { throw 'The pending machine key is unavailable. Review enrollment before importing trust.' }
}

function Assert-ScopedRule($Rule) {
    if (@($Rule).Count -ne 1 -or $Rule.Name -ne $ruleName) { throw 'Unexpected allow identity.' }
    $af = $Rule | Get-NetFirewallAddressFilter
    $pf = $Rule | Get-NetFirewallPortFilter
    if ([string]$Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or
        $Rule.Action -ne 'Allow' -or [string]$Rule.Profile -ne 'Any' -or
        @($af.RemoteAddress).Count -ne 1 -or [string]$af.RemoteAddress -notin $ManagementAddress.ToString(),"$ManagementAddress/32" -or
        @($af.LocalAddress).Count -ne 1 -or [string]$af.LocalAddress -notin $ServerAddress.ToString(),"$ServerAddress/32" -or
        [string]$pf.Protocol -notin 'TCP','6' -or [string]$pf.LocalPort -ne '5986' -or
        [string]$pf.RemotePort -ne 'Any' -or
        [string]($Rule | Get-NetFirewallInterfaceFilter).InterfaceAlias -ne 'Any' -or
        [string]($Rule | Get-NetFirewallInterfaceTypeFilter).InterfaceType -ne 'Any' -or
        [string]($Rule | Get-NetFirewallServiceFilter).Service -ne 'Any' -or
        [string]($Rule | Get-NetFirewallApplicationFilter).Program -ne 'System') {
        throw 'The effective rule does not match the single approved management source.'
    }
}

$ruleName = 'OfficeManLab-WinRM-HTTPS-Management'
$guardName = "$ruleName-BlockOtherIPv4"
function Get-OtherSourceRanges {
    param([ipaddress]$Approved)
    $bytes = $Approved.GetAddressBytes()
    if ($bytes.Length -ne 4 -or $bytes[0] -in 0,127 -or $bytes[0] -ge 224) { throw 'Expected a unicast management IPv4 address.' }
    if ([BitConverter]::IsLittleEndian) { [array]::Reverse($bytes) }
    $number = [BitConverter]::ToUInt32($bytes,0)
    $lower = [BitConverter]::GetBytes([uint32]($number - 1))
    $upper = [BitConverter]::GetBytes([uint32]($number + 1))
    if ([BitConverter]::IsLittleEndian) { [array]::Reverse($lower); [array]::Reverse($upper) }
    # Unspecified and limited broadcast are not usable TCP sources.
    "0.0.0.1-$([ipaddress]::new($lower))"
    "$([ipaddress]::new($upper))-255.255.255.254"
}
$ranges = @(Get-OtherSourceRanges $ManagementAddress)
function Assert-OtherSourceBlock($Rule) {
    if (@($Rule).Count -ne 1 -or $Rule.Name -ne $guardName) { throw 'Unexpected block identity.' }
    $af = $Rule | Get-NetFirewallAddressFilter
    $pf = $Rule | Get-NetFirewallPortFilter
    if ([string]$Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or $Rule.Action -ne 'Block' -or
        [string]$Rule.Profile -ne 'Any' -or [string]$pf.Protocol -notin 'TCP','6' -or [string]$pf.LocalPort -ne '5986' -or
        [string]$pf.RemotePort -ne 'Any' -or @($af.LocalAddress).Count -ne 1 -or
        [string]$af.LocalAddress -notin $ServerAddress.ToString(),"$ServerAddress/32" -or
        @($af.RemoteAddress).Count -ne 2 -or (Compare-Object $ranges @($af.RemoteAddress)) -or
        [string]($Rule | Get-NetFirewallServiceFilter).Service -ne 'Any' -or
        [string]($Rule | Get-NetFirewallApplicationFilter).Program -ne 'Any' -or
        [string]($Rule | Get-NetFirewallInterfaceFilter).InterfaceAlias -ne 'Any' -or
        [string]($Rule | Get-NetFirewallInterfaceTypeFilter).InterfaceType -ne 'Any') {
        throw 'Management source block is missing or its effective scope differs.'
    }
}
function Assert-ActiveEnforcement($Rule, [string]$Label) {
    # ActiveStore only. PowerShell projects 1/5 as Enforced/ProfileInactive.
    # MSFT_NetFirewallRule names them Full/InactiveProfile. Never infer from text.
    $codes = $Rule.CimInstanceProperties['EnforcementStatus'].Value
    if ($codes -isnot [uint16[]] -or $codes -notcontains 1 -or
        @($codes | Where-Object { $_ -notin 1,5 }).Count) {
        throw "$Label not enforced."
    }
}

function Confirm-OtherSourceBlock {
    foreach ($store in 'ActiveStore','PersistentStore') {
        $guards = @(Get-NetFirewallRule -PolicyStore $store -Name $guardName -ErrorAction Stop)
        if ($guards.Count -ne 1) { throw 'Expected one source block.' }
        Assert-OtherSourceBlock $guards[0]
        if ($store -eq 'ActiveStore') { Assert-ActiveEnforcement $guards[0] 'Source block' }
    }
}
$targetListener = "IP:$ServerAddress"
$existingListeners = @(Read-HttpsListeners)
if ($existingListeners.Count -gt 1 -or ($existingListeners.Count -eq 1 -and
    ($existingListeners[0].Values['Address'] -ne $targetListener -or
        $existingListeners[0].Values['Hostname'] -ine $ServerFqdn -or
        $existingListeners[0].Values['Port'] -ne '5986' -or
        $existingListeners[0].Values['CertificateThumbprint'] -ine $leaf.Thumbprint))) {
    throw 'An incompatible HTTPS listener is present. Review it without replacing it.'
}

function Get-ScopedRule([string]$Name,[string]$Store) {
    $rules = @(Get-NetFirewallRule -PolicyStore $Store -ErrorAction Stop | Where-Object Name -eq $Name)
    if ($rules.Count -gt 1) { throw 'Ambiguous rule name.' }
    if ($rules.Count) { return $rules[0] }
}
$existingRule = Get-ScopedRule $ruleName PersistentStore
if ($existingRule) { Assert-ScopedRule $existingRule }
$activeRule = Get-ScopedRule $ruleName ActiveStore
if ($activeRule) {
    Assert-ScopedRule $activeRule
    Assert-ActiveEnforcement $activeRule 'Allow'
}
if ([bool]$existingRule -ne [bool]$activeRule) { throw 'Persistent and effective rules disagree.' }
function Get-OverlappingRule {
    foreach ($rule in Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Inbound -Action Allow) {
        if ($rule.Name -eq $ruleName) { continue }
        if (-not (Test-WinRmPort ($rule | Get-NetFirewallPortFilter))) { continue }
        $security = $rule | Get-NetFirewallSecurityFilter
        if ([string]$security.OverrideBlockRules -ne 'False') { throw 'Review a possible authenticated firewall exception.' }
        $svc = [string]($rule | Get-NetFirewallServiceFilter).Service
        $prog = [string]($rule | Get-NetFirewallApplicationFilter).Program
        if ($svc -in '', 'Any', 'WinRM' -and ($prog -in '', 'Any', 'System' -or $prog -match '\\svchost\.exe$')) { $rule.Name }
    }
}
$overlap = @(Get-OverlappingRule)
$existingGuard = Get-ScopedRule $guardName PersistentStore
$activeGuard = Get-ScopedRule $guardName ActiveStore
if ($existingGuard -or $activeGuard) { Confirm-OtherSourceBlock }
if ($overlap.Count -gt 0 -and -not ($GuardOtherSources -or $existingGuard)) {
    throw 'Review overlaps across every profile before exposing 5986.'
}
if ($Apply -and -not ($GuardOtherSources -or $existingGuard)) {
    throw 'Explicit approval for all-profile source protection is required.'
}
if (-not $existingListeners.Count -and (Get-NetTCPConnection -LocalPort 5986 -State Listen -ErrorAction SilentlyContinue)) {
    throw 'A different service already listens on this port.'
}

[pscustomobject]@{
    WinRMPort = 5986
    ExistingMatchingListener = ($existingListeners.Count -eq 1)
    ExistingRestrictedRule = [bool]$existingRule
    ExistingSourceBlock = [bool]$existingGuard
    OverlappingRules = $overlap.Count
    RootPresent = $hasRoot
    LeafWithPrivateKeyPresent = $hasLeaf
    Mode = if ($Apply -and -not $WhatIfPreference) { 'Apply' } else { 'Audit' }
}
if (-not $Apply) { return }

function Assert-CspPolicy($Info) {
    if ($Info.Exportable -or -not $Info.MachineKeyStore) { throw 'The CSP key must be a non-exportable machine key.' }
}

function Assert-ServerKey($installed) {
    if (-not $installed.HasPrivateKey) { throw 'Missing server machine key.' }
    $key = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($installed)
    $pub = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($leaf)
    try {
        if ($key.KeySize -ne 3072) { throw 'Expected the approved RSA 3072 machine key.' }
        if ($key -is [Security.Cryptography.RSACryptoServiceProvider]) {
            Assert-CspPolicy $key.CspKeyContainerInfo
        } elseif ($key -is [Security.Cryptography.RSACng]) {
            if (-not $key.Key.IsMachineKey -or [int]$key.Key.ExportPolicy -ne 0) { throw 'The CNG key must be a non-exportable machine key.' }
        } else { throw 'Unrecognized key provider.' }
        $challenge = [guid]::NewGuid().ToByteArray()
        $padding = [Security.Cryptography.RSAEncryptionPadding]::Pkcs1
        $response = $key.Decrypt($pub.Encrypt($challenge,$padding),$padding)
        if ([Convert]::ToBase64String($challenge) -cne [Convert]::ToBase64String($response)) { throw 'Machine key mismatch.' }
    } finally { if ($key) { $key.Dispose() }; if ($pub) { $pub.Dispose() } }
}

function Invoke-ScopedSetup {
    [CmdletBinding(SupportsShouldProcess)]
    param()
    if (-not $PSCmdlet.ShouldProcess($ServerFqdn, 'Accept reviewed certificate and enable scoped WinRM HTTPS')) { return }
    Assert-LocalChange
    if (-not ($GuardOtherSources -or $existingGuard)) { throw 'Source protection required.' }
    $ruleAdded = $false
    $guardAdded = $false
    $listenerAdded = $null
    try {
        if ($hasLeaf) { Assert-ServerKey (Get-Item -LiteralPath $leafStore) }
        else { Assert-ServerKey $pending[0] }
        Assert-LocalChange
        Assert-ApprovedLeafChain $leaf $root
        if (-not $hasLeaf) {
            & certreq.exe -q -accept -machine $ServerCertificate | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'The leaf could not be associated with the pending machine key.' }
        }
        Assert-ServerKey (Get-Item -LiteralPath $leafStore)
        Assert-LocalChange
        if ($GuardOtherSources -and -not $existingGuard) {
            $null = New-NetFirewallRule -Name $guardName -DisplayName 'OfficeManLab WinRM HTTPS block other IPv4 sources' -PolicyStore PersistentStore -Direction Inbound -Action Block -Enabled True -Profile Any -Protocol TCP -LocalPort 5986 -LocalAddress $ServerAddress.ToString() -RemoteAddress $ranges
            $guardAdded = $true
        }
        if ($GuardOtherSources -or $existingGuard) { Confirm-OtherSourceBlock }
        Assert-FirewallProfiles
        if ($existingListeners.Count -eq 0) {
            $listenerAdded = New-Item -Path WSMan:\localhost\Listener -Address $targetListener -Transport HTTPS -HostName $ServerFqdn -CertificateThumbPrint $leaf.Thumbprint -ErrorAction Stop
            if ($null -eq $listenerAdded) { throw 'Listener creation receipt missing.' }
        }
        if (-not $existingRule) {
            # HTTP.sys accepts connections in the System process. Check before allowing traffic.
            $tcpOwners = @(Get-NetTCPConnection -State Listen -LocalPort 5986 | Select-Object -ExpandProperty OwningProcess -Unique)
            if ($tcpOwners.Count -ne 1 -or $tcpOwners[0] -ne 4) { throw 'Expected the Windows System listener.' }
            $null = New-NetFirewallRule -Name $ruleName -DisplayName 'OfficeManLab WinRM HTTPS from management PC' -PolicyStore PersistentStore -Direction Inbound -Action Allow -Enabled True -Profile Any -Protocol TCP -LocalPort 5986 -LocalAddress $ServerAddress.ToString() -RemoteAddress $ManagementAddress.ToString() -Program System -Service Any
            $ruleAdded = $true
        }
        $effective = Get-NetFirewallRule -Name $ruleName -PolicyStore ActiveStore
        Assert-ScopedRule $effective
        Assert-ActiveEnforcement $effective 'Allow'
        Assert-ScopedRule (Get-NetFirewallRule -Name $ruleName -PolicyStore PersistentStore -ErrorAction Stop)
        if ($GuardOtherSources -or $existingGuard) { Confirm-OtherSourceBlock }
        $activeListener = @(Read-HttpsListeners)
        if (-not $effective -or $activeListener.Count -ne 1 -or $activeListener[0].Values['Port'] -ne '5986' -or
            $activeListener[0].Values['Address'] -ne $targetListener -or $activeListener[0].Values['Hostname'] -ine $ServerFqdn -or
            $activeListener[0].Values['CertificateThumbprint'] -ine $leaf.Thumbprint) {
            throw 'The new listener or firewall rule is not effective.'
        }
        if ($null -ne $listenerAdded) { Assert-ListenerIdentity $activeListener[0] $listenerAdded.PSPath }
        Write-Host 'WinRM HTTPS is configured. Validate the TLS peer and a PowerShell session from the management PC.'
    } catch {
        $failure = $_
        if ($ruleAdded) {
            try { Undo-NewRule $ruleName } catch { Write-Warning 'New rule rollback needs review.' }
        }
        if ($null -ne $listenerAdded) {
            try { Undo-NewListener $listenerAdded.PSPath } catch { Write-Warning 'New listener rollback needs review.' }
        }
        if ($guardAdded) {
            try {
                if (@(Read-HttpsListeners).Count -eq 0 -and
                    -not @(Get-NetTCPConnection -ErrorAction Stop | Where-Object { $_.State -eq 'Listen' -and $_.LocalPort -eq 5986 }).Count) {
                    Undo-NewRule $guardName
                } else { Write-Warning 'Retained the source block because HTTPS might still be active.' }
            } catch { Write-Warning 'Retained the source block for manual review.' }
        }
        Write-Warning 'Review any leaf installed in this run before retrying. Machine keys, previous listeners, and existing firewall rules were retained.'
        throw $failure
    }
}
Invoke-ScopedSetup -WhatIf:$WhatIfPreference
