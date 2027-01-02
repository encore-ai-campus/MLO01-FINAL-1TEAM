#Requires -Version 5.1
$ErrorActionPreference='Stop'
$ad=Split-Path $PSScriptRoot -Parent
. (Join-Path $ad DirectoryLayout.ps1)
$dir=Join-Path ([IO.Path]::GetTempPath()) ('company-audit-'+[guid]::NewGuid().ToString('N'))
$null=New-Item $dir -ItemType Directory
$fixture=@{DN='DC=example,DC=internal'; Writes=0; Items=@{}}
$params=@{Server='dc.example.internal';ExpectedDomain='example.internal';ReceiptDirectory=$dir}
$domainDacl='D:AI(A;;RP;;;AU)'
function New-FixtureDescriptor {
    $sd=[DirectoryServices.ActiveDirectorySecurity]::new()
    $sd.SetSecurityDescriptorSddlForm($domainDacl,'Access')
    $sd
}
function Import-Module { param($Name,$ErrorAction) if ($Name -ne 'ActiveDirectory') { throw 'Unexpected import' } }
function Get-ADDomainController {param($Identity,$Server) [pscustomobject]@{Domain='example.internal';HostName=$Server;IsReadOnly=$false}}
function Get-ADDomain {param($Identity,$Server) [pscustomobject]@{DNSRoot=$Identity; DistinguishedName=$fixture.DN}}
function Get-ADObject {
    param($Server,$Identity,$SearchBase,$SearchScope,$LDAPFilter,$Properties)
    if ($Identity -eq $fixture.DN) { return [pscustomobject]@{nTSecurityDescriptor=(New-FixtureDescriptor)} }
    if ($SearchScope -eq 'OneLevel') { return $fixture.Items.Values | Where-Object { $_.Name -in 'UpmuTok','OfficeManLab' } }
    if ($SearchBase -eq $fixture.DN) {return $fixture.Items.Values | Where-Object ObjectClass -eq 'group'}
    $fixture.Items.Values
}
function Get-ADGroup {param($Identity,$Server,$Properties) $fixture.Items[$Identity]}
function Get-ADOrganizationalUnit {param($Identity,$Server,$Properties) $fixture.Items[$Identity]}
function Rename-ADObject {
    param($Identity,$Server,$NewName,[switch]$Confirm)
    $r=$fixture.Items[$Identity]
    if ($r.Name -cne 'UpmuTok' -or $NewName -cne 'OfficeManLab') {throw 'Invalid rename'}
    $r.Name=$NewName
    foreach ($e in $fixture.Items.Values){$e.DistinguishedName=$e.DistinguishedName.Replace('OU=UpmuTok,','OU=OfficeManLab,')}
    $fixture.Writes++
}
function Set-ADOrganizationalUnit {
    param($Identity,$Server,$Description,[switch]$Confirm)
    $fixture.Items[$Identity].Description=$Description
    $fixture.Writes++
}
try {
    $src=Join-Path $ad 'Update-CompanyDirectory.ps1'
    $run=Join-Path $dir 'Update-CompanyDirectory.ps1'
    Copy-Item $src $dir
    Copy-Item (Join-Path $ad DirectoryLayout.ps1) $dir
    @'
function Open-ProtectionConnection { [IO.MemoryStream]::new() }
function Protect-DirectoryOU {
    param($Connection,$ObjectGuid,$ExpectedDN,$ExpectedDacl)
    $root=$fixture.Items[$ObjectGuid]
    if ($root.DistinguishedName -cne $ExpectedDN -or $root.Name -ne 'OfficeManLab') {throw 'Wrong protection target'}
    $root.nTSecurityDescriptor.AddAccessRule([DirectoryServices.ActiveDirectoryAccessRule]::new([Security.Principal.SecurityIdentifier]::new('S-1-1-0'),[DirectoryServices.ActiveDirectoryRights]'Delete,DeleteTree',[Security.AccessControl.AccessControlType]::Deny,[DirectoryServices.ActiveDirectorySecurityInheritance]::None))
    $root.ProtectedFromAccidentalDeletion=$true
    $fixture.Writes++
}
'@ | Set-Content (Join-Path $dir DirectoryProtection.ps1) -Encoding UTF8
    $old=@{UpmuTok='업무톡 통합 사용자 및 권한 관리'; Users='업무톡 부서별 사용자 계정 관리'; HR='인사팀'; SLS='영업팀'
        DepartmentGroups='부서별 보안 그룹 관리';RoleGroups='업무톡 역할별 보안 그룹 관리';ServiceAccounts='업무톡 서비스 계정 관리'}
    foreach ($t in Get-DirectoryLayout 'UpmuTok' $fixture.DN) {
        $id=[guid]::NewGuid()
        $fixture.Items[$id]=[pscustomobject]@{Name=$t.Name;ObjectGUID=$id; DistinguishedName=$t.DN
            ObjectClass=if($t.Kind -eq 'OU'){'organizationalUnit'}else{'group'}
            Description=if($old.ContainsKey($t.Name)){$old[$t.Name]}else{$t.Description}
            ProtectedFromAccidentalDeletion=$t.Name -ne 'UpmuTok';gPLink=$null;nTSecurityDescriptor=(New-FixtureDescriptor)
            member=@('CN=example,DC=example,DC=internal');memberOf=@();SID=@{Value=$id.ToString()}
            SamAccountName=$t.Name; GroupCategory='Security'; GroupScope='Global'}
    }
    $plan=& $run @params
    if (!$plan.Rename -or !$plan.ProtectRoot -or $plan.DescriptionChanges -ne 7 -or $fixture.Writes) { throw 'Dry-run plan mismatch' }
    try { & $run @params -Apply -ExpectedRootGuid ([guid]::NewGuid()); throw 'GUID guard failed' }
    catch { if ($_.Exception.Message -notlike 'Root identity differs*') {throw} }
    $params.ExpectedRootGuid=$plan.RootGuid
    try { & $run @params -Apply -RequireNoChange -Confirm:$false; throw 'Replay guard failed' }
    catch { if ($_.Exception.Message -notlike 'Replay would write*' -or $fixture.Writes) {throw} }
    $group=$fixture.Items.Values | Where-Object Name -eq 'AD_GRP_HR'
    $saved=$group.Description
    $group.Description='unexpected'
    try { & $run @params -Apply; throw 'Group guard failed' }
    catch { if ($_.Exception.Message -notlike 'Group mismatch*') {throw} }
    $group.Description=$saved
    $updated=& $run @params -Apply -Confirm:$false
    $verified=& $run @params -VerifyOnly
    $repeat=& $run @params -Apply -Confirm:$false
    if ($updated.Writes -ne 9 -or $verified.Writes -or $repeat.Writes -or $fixture.Writes -ne 9 -or $repeat.Created) {throw 'Replay mismatch'}
    $fixture.Items[$plan.RootGuid].ProtectedFromAccidentalDeletion=$false
    $blocked=& $run @params
    if (!$blocked.ParentReviewRequired -or $blocked.ProtectRoot) {throw 'Duplicate ACE planned'}
    try { & $run @params -VerifyOnly; throw 'Strict verification failed open' }
    catch { if ($_.Exception.Message -ne 'Directory is not converged.') {throw} }
    try { & $run @params -Apply -Confirm:$false; throw 'Repeated ACL write permitted' }
    catch { if ($_.Exception.Message -notlike 'Root deny already exists*') {throw} }
    $guarded=& $run @params -Apply -RequireNoChange -Confirm:$false
    if (!$guarded.ParentReviewRequired -or $guarded.Writes -or $guarded.Created -or $fixture.Writes -ne 9) {throw 'Exception replay failed'}
    Write-Output 'PASS: existing root deny, strict verification blocked, parent review visible, guarded replay writes 0.'
    Write-Output 'PASS: 15 OUs, 9 groups, GUID and group conflict stops, 1 rename, 7 descriptions, 1 protected root, preserved memberships and DACL checks, VerifyOnly, replay 0.'
} finally {
    if ((Resolve-Path $dir).Path -eq $dir -and (Split-Path $dir -Leaf) -match '^company-audit-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $dir -Force -Recurse
    }
}
