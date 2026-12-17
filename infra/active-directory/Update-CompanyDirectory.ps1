#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')][string]$Server,
    [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')][string]$ExpectedDomain,
    [ValidatePattern('^[A-Za-z][A-Za-z0-9_-]{0,62}$')][string]$CompanyOuName='OfficeManLab',
    [guid]$ExpectedRootGuid=[guid]::Empty,
    [switch]$Apply,
    [switch]$RequireNoChange,
    [switch]$VerifyOnly,
    [string]$ReceiptDirectory=(Join-Path $env:LOCALAPPDATA 'OfficeManLab\DirectoryAudit')
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
if ($CompanyOuName -ieq 'UpmuTok' -or ($Apply -and $VerifyOnly)) { throw 'Invalid root or mode.' }
if ($RequireNoChange -and !$Apply) { throw 'RequireNoChange requires Apply.' }
if ($Apply -and !$WhatIfPreference -and $ExpectedRootGuid -eq [guid]::Empty) { throw 'Pin the root GUID from the dry run.' }
Import-Module ActiveDirectory -ErrorAction Stop
. (Join-Path $PSScriptRoot DirectoryLayout.ps1)
. (Join-Path $PSScriptRoot DirectoryProtection.ps1)
$dc=Get-ADDomainController -Identity $Server -Server $Server
$domain=Get-ADDomain -Identity $ExpectedDomain -Server $Server
if ($dc.IsReadOnly -or $dc.HostName -ine $Server -or $dc.Domain -ine $ExpectedDomain -or $domain.DNSRoot -ine $ExpectedDomain) { throw 'Unexpected controller.' }
$dn=$domain.DistinguishedName
$desired=@(Get-DirectoryLayout $CompanyOuName $dn)
$previous=@{
    OfficeManLab='업무톡 통합 사용자 및 권한 관리'
    Users='업무톡 부서별 사용자 계정 관리'
    HR='인사팀'
    SLS='영업팀'
    DepartmentGroups='부서별 보안 그룹 관리'
    RoleGroups='업무톡 역할별 보안 그룹 관리'
    ServiceAccounts='업무톡 서비스 계정 관리'
}
$folder=Join-Path $ReceiptDirectory ([guid]::NewGuid().ToString('N'))
$null=New-Item -Path $folder -ItemType Directory -Force -WhatIf:$false

function Read-DirectorySnapshot {
    $roots=@(Get-ADObject -Server $Server -SearchBase $dn -SearchScope OneLevel -LDAPFilter "(|(name=UpmuTok)(name=$CompanyOuName))")
    if ($roots.Count -ne 1 -or $roots[0].ObjectClass -ne 'organizationalUnit') { throw 'Missing, ambiguous or incompatible root.' }
    $root=$roots[0]
    if ($ExpectedRootGuid -ne [guid]::Empty -and $root.ObjectGUID -ne $ExpectedRootGuid) { throw 'Root identity differs from the dry run.' }
    $layout=@(Get-DirectoryLayout $root.Name $dn)
    if ($root.DistinguishedName -ine $layout[0].DN) { throw 'Unexpected root location.' }
    $objects=@(Get-ADObject -SearchBase $root.DistinguishedName -SearchScope Subtree -LDAPFilter '(objectClass=*)' -Server $Server)
    if ($objects.Count -ne 24) { throw 'Review nonstandard descendants before changing DNs.' }
    $groups=@(Get-ADObject -SearchBase $dn -SearchScope Subtree -LDAPFilter '(|(name=AD_GRP_*)(sAMAccountName=AD_GRP_*))' -Server $Server)
    if ($groups.Count -ne 9) { throw 'Group collision or unexpected group count.' }
    $parent=Get-ADObject -Server $Server -Identity $dn -Properties nTSecurityDescriptor
    $rows=for ($i=0; $i -lt $layout.Count; $i++) {
        $t=$layout[$i]
        $o=@($objects | Where-Object DistinguishedName -eq $t.DN)
        if ($o.Count -ne 1) { throw "Missing or duplicate object at index $i." }
        $o=$o[0]
        $members=@()
        $parents=@()
        $sid=''
        $protected=$false
        if ($t.Kind -eq 'Group') {
            if ($o.ObjectClass -ne 'group' -or $o.ObjectGUID -notin $groups.ObjectGUID) { throw 'Unexpected group.' }
            $g=Get-ADGroup -Identity $o.ObjectGUID -Server $Server -Properties Description,member,memberOf,nTSecurityDescriptor
            if ($g.GroupScope -ne 'Global' -or $g.GroupCategory -ne 'Security' -or $g.SamAccountName -cne $t.Name -or
                $g.Name -cne $t.Name -or $g.Description -cne $t.Description) { throw "Group mismatch at $($t.Name)." }
            $sid=$g.SID.Value
            $members=@($g.member | Where-Object {$_} | Sort-Object)
            $parents=@($g.memberOf | Where-Object {$_} | Sort-Object)
            $entry=$g
        } else {
            if ($o.ObjectClass -ne 'organizationalUnit') { throw 'Unexpected OU type.' }
            $entry=Get-ADOrganizationalUnit -Server $Server -Identity $o.ObjectGUID -Properties Description,ProtectedFromAccidentalDeletion,nTSecurityDescriptor,gPLink
            if ($entry.gPLink) { throw 'Review linked GPO dependencies before renaming.' }
            $protected=[bool]$entry.ProtectedFromAccidentalDeletion
            if ($i -ne 0 -and !$protected) { throw 'Protection drift outside the approved root.' }
            if ($entry.Description -and $entry.Description -cne $t.Description -and
                $entry.Description -cne $previous[$desired[$i].Name]) { throw "Unreviewed description at $($t.Name)." }
        }
        if ($entry.DistinguishedName -ine $t.DN -or $entry.ObjectGUID -ne $o.ObjectGUID) { throw 'Object moved during inspection.' }
        $access=$entry.nTSecurityDescriptor.GetSecurityDescriptorSddlForm('Access')
        if (!$access) { throw 'Missing DACL.' }
        [pscustomobject]@{
            Guid=$o.ObjectGUID; DN=$t.DN; Name=$entry.Name; Description=[string]$entry.Description
            Protected=$protected; Dacl=$access; SID=$sid; Members=$members; MemberOf=$parents
        }
    }
    [pscustomobject]@{At=[DateTime]::UtcNow.ToString('o');Root=$root.Name;Server=$Server;Rows=$rows
        ParentDacl=$parent.nTSecurityDescriptor.GetSecurityDescriptorSddlForm('Access')}
}

function Save-DirectorySnapshot($Snapshot,$Name) {
    $Snapshot | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $folder "$Name.json") -Encoding UTF8 -WhatIf:$false
}
function Compare-DirectorySnapshot($Left,$Right,[switch]$AllowRootProtection) {
    if (!$Left.ParentDacl -or $Right.ParentDacl -cne $Left.ParentDacl) { throw 'Domain DACL differs.' }
    for ($i=0;$i -lt 24;$i++) {
        $a=$Left.Rows[$i]
        $b=$Right.Rows[$i]
        if ($a.Guid -ne $b.Guid -or $a.SID -ne $b.SID -or ($i -gt 0 -and $a.Name -cne $b.Name)) { throw 'Identity change detected.' }
        foreach ($attr in 'Members','MemberOf') {
            $old=@($a.$attr | ForEach-Object { $_.Replace($Left.Rows[0].DN,$Right.Rows[0].DN) } | Sort-Object)
            if (($old -join "`n") -ine ($b.$attr -join "`n")) { throw 'Membership changed.' }
        }
        if ($i -eq 0 -and $AllowRootProtection -and !$a.Protected -and $b.Protected) {
            $sd=[DirectoryServices.ActiveDirectorySecurity]::new()
            $sd.SetSecurityDescriptorSddlForm($a.Dacl,'Access')
            $rights=[DirectoryServices.ActiveDirectoryRights]::Delete -bor [DirectoryServices.ActiveDirectoryRights]::DeleteTree
            $sd.AddAccessRule([DirectoryServices.ActiveDirectoryAccessRule]::new([Security.Principal.SecurityIdentifier]::new('S-1-1-0'),$rights,[Security.AccessControl.AccessControlType]::Deny,[DirectoryServices.ActiveDirectorySecurityInheritance]::None))
            if ($sd.GetSecurityDescriptorSddlForm('Access') -cne $b.Dacl) { throw 'Unexpected change to root DACL.' }
        } elseif ($a.Dacl -cne $b.Dacl -or $a.Protected -ne $b.Protected) { throw 'Unexpected DACL or protection change.' }
    }
}
function Test-RootDeleteDeny([string]$Dacl) {
    $sd=[DirectoryServices.ActiveDirectorySecurity]::new()
    $sd.SetSecurityDescriptorSddlForm($Dacl,'Access')
    $required=[DirectoryServices.ActiveDirectoryRights]::Delete -bor [DirectoryServices.ActiveDirectoryRights]::DeleteTree
    $mask=0
    foreach ($rule in $sd.GetAccessRules($true,$false,[Security.Principal.SecurityIdentifier])) {
        if ($rule.IdentityReference.Value -eq 'S-1-1-0' -and $rule.AccessControlType -eq 'Deny' -and
            $rule.InheritanceType -eq 'None' -and $rule.ObjectType -eq [guid]::Empty) {
            $mask=$mask -bor [int]$rule.ActiveDirectoryRights
        }
    }
    ($mask -band [int]$required) -eq [int]$required
}
$before=Read-DirectorySnapshot
Save-DirectorySnapshot $before 'before'
$guid=$before.Rows[0].Guid
$rename=$before.Root -ine $CompanyOuName
$missingProtection=!$before.Rows[0].Protected
$parentReview=$missingProtection -and (Test-RootDeleteDeny $before.Rows[0].Dacl)
$protect=$missingProtection -and !$parentReview
$changes=@(0..14 | Where-Object { $before.Rows[$_].Description -cne $desired[$_].Description })
$writes=0
if ($VerifyOnly -and ($rename -or $missingProtection -or $changes.Count)) { throw 'Directory is not converged.' }
if ($RequireNoChange -and ($rename -or $protect -or $changes.Count)) { throw 'Replay would write. Review drift.' }
if ($Apply -and $parentReview -and !$RequireNoChange) { throw 'Root deny already exists. Review parent protection separately.' }
if ($Apply -and ($rename -or $protect -or $changes.Count) -and $PSCmdlet.ShouldProcess($CompanyOuName,'Reconcile the audited company directory in place')) {
    if ($rename) {
        if (!$protect) { throw 'Protected legacy root. Do not weaken its ACL.' }
        Rename-ADObject -Identity $guid -Server $Server -NewName $CompanyOuName -Confirm:$false
        $writes++
    }
    $current=Read-DirectorySnapshot
    Save-DirectorySnapshot $current 'after-rename'
    Compare-DirectorySnapshot $before $current
    if ($current.Root -cne $CompanyOuName) { throw 'Root name mismatch.' }
    foreach ($i in $changes) {
        $row=$before.Rows[$i]
        $live=Get-ADOrganizationalUnit -Server $Server -Identity $row.Guid -Properties Description
        if ($live.DistinguishedName -ine $desired[$i].DN -or [string]$live.Description -cne $row.Description) { throw 'Description or DN changed.' }
        Set-ADOrganizationalUnit -Server $Server -Identity $row.Guid -Description $desired[$i].Description -Confirm:$false
        $writes++
    }
    if ($protect) {
        $conn=Open-ProtectionConnection
        try { Protect-DirectoryOU $conn $guid $desired[0].DN $before.Rows[0].Dacl } finally { $conn.Dispose() }
        $writes++
    }
    $after=Read-DirectorySnapshot
    Save-DirectorySnapshot $after 'after'
    Compare-DirectorySnapshot $before $after -AllowRootProtection
    if (!$after.Rows[0].Protected -or @(0..14 | Where-Object { $after.Rows[$_].Description -cne $desired[$_].Description }).Count) { throw 'Final state mismatch.' }
}
[pscustomobject]@{RootGuid=$guid;Rename=$rename;ProtectRoot=$protect;ParentReviewRequired=$parentReview
    DescriptionChanges=$changes.Count;Writes=$writes;Created=0;Audit=$folder}
