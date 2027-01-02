#Requires -Version 5.1
# Parse selected production functions only. No dot-sourcing of the entry point.
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $PSScriptRoot 'Enable-DcWinRmHttps.ps1'),[ref]$null,[ref]$errors)
if ($errors.Count) { throw 'Bootstrap parse failure' }
foreach($name in 'Invoke-ScopedSetup','Get-OverlappingRule','Assert-LocalChange','Assert-FirewallProfiles',
    'Assert-CertificateProfile','Assert-ListenerIdentity','Undo-NewListener','Undo-NewRule','Assert-ScopedRule',
    'Assert-OtherSourceBlock','Confirm-OtherSourceBlock','Assert-ActiveEnforcement','Assert-CspPolicy','Test-WinRmPort','Get-OtherSourceRanges'){
    $node=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
    . ([scriptblock]::Create($node.Extent.Text))
}
$ruleName='fixture-allow'
$guardName='fixture-block'
$ServerFqdn='dc.example.invalid'
$ManagementAddress=[ipaddress]'192.0.2.91'
$ServerAddress=[ipaddress]'192.0.2.1'
$targetListener="IP:$ServerAddress"
$ranges=@(Get-OtherSourceRanges $ManagementAddress)
$leaf=[pscustomobject]@{Thumbprint='A'*40}
$root='fixture'
$leafStore='fixture'
$hasLeaf=$true
$GuardOtherSources=$true
$existingRule=$existingGuard=$null
$existingListeners=@()
$listenerPath='Microsoft.WSMan.Management\WSMan::localhost\Listener\Listener_42'
function New-Fixture {
    @{ Rules=@{ old=[pscustomobject]@{Name='old';Profile='Any';Port=5985} }
       Http='HTTP:*:5985'; Listener=$null; Writes=0; Failure=''; Active=$false; Removed=0 }
}
function Assert-Old {
    if ($sim.Http -ne 'HTTP:*:5985' -or $sim.Rules.old.Port -ne 5985 -or $sim.Rules.old.Profile -ne 'Any') {
        throw 'Existing HTTP listener or firewall rule changed'
    }
}
function Assert-Rejected([scriptblock]$Run,[string]$Pattern){
    try { & $Run } catch { if($_.Exception.Message -notlike $Pattern){throw};return }
    throw "Expected rejection: $Pattern"
}
function Get-NetFirewallProfile {param($Name,$PolicyStore)
    [pscustomobject]@{Enabled=($Name -ne $sim.Failure);DefaultInboundAction='Block'
        AllowLocalFirewallRules='True';AllowInboundRules='True'}
}
function Get-NetTCPConnection {param($State,$LocalPort,$ErrorAction)
    if($sim.Active){[pscustomobject]@{LocalPort=5986;State='Established'}}
    if($sim.Listener){
        $owner=if($sim.Failure -eq 'owner'){7}else{4}
        [pscustomobject]@{LocalPort=5986;State='Listen';OwningProcess=$owner}
    }
}
function Get-NetFirewallRule {param($PolicyStore,$Name,$Enabled,$Direction,$Action,$ErrorAction)
    if(!$Name){return $sim.Rules.Values}
    if($PolicyStore -eq 'ActiveStore' -and $Name -eq $ruleName -and $sim.Failure -eq 'allow-verify'){throw 'fault-allow-verify'}
    if($PolicyStore -eq 'ActiveStore' -and $Name -eq $guardName -and $sim.Failure -eq 'guard-verify'){throw 'fault-guard-verify'}
    if($sim.Rules.ContainsKey($Name)){return $sim.Rules[$Name]}
}
function Get-NetFirewallAddressFilter {process{$_}}
function Get-NetFirewallPortFilter {process{$_}}
function Get-NetFirewallApplicationFilter {process{$_}}
function Get-NetFirewallInterfaceFilter {process{$_}}
function Get-NetFirewallInterfaceTypeFilter {process{$_}}
function Get-NetFirewallServiceFilter {process{$_}}
function Get-NetFirewallSecurityFilter {process{$_}}
function New-NetFirewallRule {
    param($Name,$DisplayName,$PolicyStore,$Direction,$Action,$Enabled,[Alias('Profile')]$TestProfile,$Protocol,$LocalPort,$LocalAddress,
          $RemoteAddress,$Program='Any',$Service='Any')
    if($sim.Failure -eq $Action){throw "fault-$Action"}
    if($sim.Rules.ContainsKey($Name)){throw 'overwrote fixture'}
    $sim.Writes++
    $sim.Rules[$Name]=[pscustomobject]@{Name=$Name;Profile=$TestProfile;Direction=$Direction;Enabled=$Enabled;Action=$Action
        Protocol=$Protocol;LocalPort=$LocalPort;LocalAddress=$LocalAddress;RemoteAddress=$RemoteAddress;Program=$Program
        Service=$Service;RemotePort='Any';InterfaceAlias='Any';InterfaceType='Any';OverrideBlockRules='False'
        EnforcementStatus=@('ProfileInactive','Enforced')
        CimInstanceProperties=@{EnforcementStatus=@{Value=[uint16[]](5,1)}}}
    if ($sim.Failure -eq "inactive-$Action") {
        $sim.Rules[$Name].CimInstanceProperties.EnforcementStatus.Value=[uint16[]]@(5)
        $sim.Rules[$Name].EnforcementStatus='ProfileInactive'
    }
}
function Remove-NetFirewallRule {param($Name,$PolicyStore,$ErrorAction)
    if($Name -notin $ruleName,$guardName){throw 'unexpected rule'}
    $sim.Rules.Remove($Name)
}
function Get-Item {param($LiteralPath); 'fixture'}
function Assert-ServerKey {param($Installed);if($sim.Failure -eq 'key'){throw 'fault-key'}}
function Assert-ApprovedLeafChain {param($Leaf,$Root);if($sim.Failure -eq 'chain'){throw 'fault-chain'}}
function New-Item {param($Path,$Address,$Transport,$HostName,$CertificateThumbPrint,$ErrorAction)
    if($sim.Failure -eq 'listener'){throw 'fault-listener'}
    if($sim.Listener -or !$sim.Rules.ContainsKey($guardName)){throw 'listener without guard'}
    $sim.Writes++
    $item=[pscustomobject]@{PSPath=$listenerPath}
    $sim.Listener=[pscustomobject]@{Item=$item;Values=@{Transport=$Transport;Address=$Address
        Hostname=$HostName;CertificateThumbprint=$CertificateThumbPrint;Port=5986}}
    return $item
}
function Read-HttpsListeners {
    if($sim.Listener){
        if($sim.Failure -eq 'drift'){$sim.Listener.Values.CertificateThumbprint='B'*40}
        return $sim.Listener
    }
}
function Remove-WSManInstance {param($ResourceURI,$SelectorSet,$ErrorAction)
    if($ResourceURI -ne 'winrm/config/Listener' -or $SelectorSet.Address -ne $targetListener -or
        $SelectorSet.Transport -ne 'HTTPS' -or $SelectorSet.Count -ne 2){throw 'wrong selector'}
    $sim.Listener=$null
    $sim.Removed++
}
# Test the parameter validation attributes directly without executing the entry point.
$ipPattern=$ast.ParamBlock.Parameters[1].Attributes | Where-Object { $_.TypeName.Name -eq 'ValidatePattern' }
$regexp=$ipPattern.PositionalArguments[0].Value
if('10.0.5' -match $regexp -or '010.0.0.5' -match $regexp -or '192.0.2.91' -notmatch $regexp){
    throw 'Address text was normalized before validation'
}
# All command boundaries above are local mocks. No certificate, firewall, service or listener is used.
$dnsBytes=[Text.Encoding]::ASCII.GetBytes($ServerFqdn)
$dns=[byte[]](@(48,($dnsBytes.Length+2),130,$dnsBytes.Length)+$dnsBytes)
$cert=[pscustomobject]@{
    Dns=$ServerFqdn; NotBefore=(Get-Date).AddDays(-1); NotAfter=(Get-Date).AddDays(100)
    SignatureAlgorithm=@{Value='1.2.840.113549.1.1.11'}
    Extensions=@(
        @{Oid=@{Value='2.5.29.19'};CertificateAuthority=$false}
        @{Oid=@{Value='2.5.29.15'};KeyUsages=160}
        @{Oid=@{Value='2.5.29.17'};RawData=$dns}
        @{Oid=@{Value='2.5.29.37'};EnhancedKeyUsages=@(@{Value='1.3.6.1.5.5.7.3.1'})}
    )
}
$cert | Add-Member ScriptMethod GetNameInfo {return $this.Dns}
$anchor=@{NotAfter=(Get-Date).AddDays(500)}
Assert-CertificateProfile $cert $anchor $ServerFqdn
$cert.Extensions[0].CertificateAuthority=$true
Assert-Rejected {Assert-CertificateProfile $cert $anchor $ServerFqdn} '*CA false*'
$cert.Extensions[0].CertificateAuthority=$false
$cert.Extensions[1].KeyUsages=128
Assert-Rejected {Assert-CertificateProfile $cert $anchor $ServerFqdn} '*CA false*'
$cert.Extensions[1].KeyUsages=160
$cert.Extensions[2].RawData=$dns + $dns
Assert-Rejected {Assert-CertificateProfile $cert $anchor $ServerFqdn} '*SAN set*'
$cert.Extensions[2].RawData=$dns
$cert.NotAfter=(Get-Date).AddDays(7)
Assert-Rejected {Assert-CertificateProfile $cert $anchor $ServerFqdn} '*30 days*'
$cert.Extensions[3].EnhancedKeyUsages=@()
Assert-Rejected {Assert-CertificateProfile $cert $anchor $ServerFqdn} '*CA false*'
$sim=New-Fixture
Invoke-ScopedSetup -WhatIf
if($sim.Writes){throw 'WhatIf wrote state'}
$sim.Active=$true
Assert-Rejected {Invoke-ScopedSetup} '*Drain*'
$sim.Active=$false
Assert-Rejected {Set-Variable -Scope Local -Name PSSenderInfo -Value 'remote';Invoke-ScopedSetup} '*Remote application*'
if($sim.Writes){throw 'Session guard wrote state'}
foreach($profileName in 'Private','Public','Domain'){
    $sim.Failure=$profileName
    Assert-Rejected {Assert-FirewallProfiles} '*All firewall profiles*'
}
$sim=New-Fixture
$sim.Rules=@{}
foreach($profileName in 'Public','Private','Domain','Any'){
    New-NetFirewallRule -Name $profileName -Action Allow -Profile $profileName -Protocol TCP -LocalPort 5986
}
if(@(Get-OverlappingRule).Count -ne 4){throw 'Ignored a profile'}
$sim.Rules.Public.OverrideBlockRules='True'
Assert-Rejected {Get-OverlappingRule | Out-Null} '*authenticated firewall exception*'
foreach ($bad in @(@{Exportable=$true;MachineKeyStore=$true},@{Exportable=$false;MachineKeyStore=$false})) {
    Assert-Rejected { Assert-CspPolicy $bad } '*non-exportable*'
}
Assert-CspPolicy @{Exportable=$false;MachineKeyStore=$true}
$sample=@{CimInstanceProperties=@{EnforcementStatus=@{Value=[uint16[]]@(1)}}}
Assert-ActiveEnforcement $sample 'Allow'
foreach ($bad in $null,'Enforced',([uint16[]]@()),([uint16[]]@(5)),([uint16[]](5,19)),
                 ([uint16[]](1,2)),([uint16[]](1,16)),([uint16[]](1,65535))) {
    $sample.CimInstanceProperties.EnforcementStatus.Value=$bad
    Assert-Rejected { Assert-ActiveEnforcement $sample 'Allow' } 'Allow not enforced.'
}
foreach ($action in 'Block','Allow') {
    $sim=New-Fixture
    $sim.Failure="inactive-$action"
    $expected=if ($action -eq 'Block') {'Source block'} else {'Allow'}
    Assert-Rejected { Invoke-ScopedSetup -WarningAction SilentlyContinue } "$expected not enforced."
    Assert-Old
    if ($sim.Listener -or $sim.Rules.Count -ne 1 -or $sim.Removed -ne [int]($action -eq 'Allow')) {
        throw 'Failed to isolate inactive rule or restore listener'
    }
}
foreach($fault in 'key','chain','Block','guard-verify','listener','owner','Allow','allow-verify'){
    $sim=New-Fixture
    $sim.Failure=$fault
    $pattern=if($fault -eq 'owner'){'*Windows System*'}else{"fault-$fault"}
    Assert-Rejected {Invoke-ScopedSetup -WarningAction SilentlyContinue} $pattern
    Assert-Old
    if($sim.Listener -or $sim.Rules.Count -ne 1){throw "Partial rollback at $fault"}
    if($fault -in 'owner','Allow','allow-verify' -and $sim.Removed -ne 1){throw 'No listener rollback'}
}
$sim=New-Fixture
$sim.Failure='drift'
Assert-Rejected {Invoke-ScopedSetup -WarningAction SilentlyContinue} '*not effective*'
if(!$sim.Listener -or $sim.Removed -or !$sim.Rules.ContainsKey($guardName)){throw 'Lost guarded drift'}
Assert-Old
$sim=New-Fixture
Invoke-ScopedSetup 6>$null
Assert-Old
if($sim.Writes -ne 3 -or $sim.Rules[$ruleName].Profile -ne 'Any' -or $sim.Rules[$guardName].Profile -ne 'Any'){
    throw 'Expected one protected listener and two all-profile rules'
}
$existingGuard=$sim.Rules[$guardName]
$existingRule=$sim.Rules[$ruleName]
$existingListeners=@($sim.Listener)
Invoke-ScopedSetup 6>$null
if($sim.Writes -ne 3){throw 'Repeat wrote state'}
$sim.Failure='allow-verify'
Assert-Rejected {Invoke-ScopedSetup -WarningAction SilentlyContinue} 'fault-allow-verify'
if(!$sim.Listener -or $sim.Removed -or $sim.Rules.Count -ne 3){throw 'Pre-existing object was removed'}
Assert-Rejected {Undo-NewListener 'WSMan::localhost\Listener\*'} '*identity*'
foreach($field in 'Transport','Address','Port','Hostname','CertificateThumbprint'){
    $original=$sim.Listener.Values[$field]
    $sim.Listener.Values[$field]='drift'
    Assert-Rejected {Undo-NewListener $listenerPath} '*identity*'
    $sim.Listener.Values[$field]=$original
}
if($sim.Removed){throw 'Wrong listener removed'}
$sim.Rules[$guardName].Profile='Domain'
Assert-Rejected {Confirm-OtherSourceBlock} '*scope differs*'
Assert-Old
'PASS rollback: 10 fault points, preserved HTTP, all profiles, drift, repeat, remote, WhatIf and 5 certificate rejections.'
