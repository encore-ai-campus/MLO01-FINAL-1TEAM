# Narrow pilot candidate. Never install unless effective access AND the member policy have been reviewed.
[CmdletBinding(SupportsShouldProcess=$true,ConfirmImpact='High')]
param(
    [ValidateSet('Plan','Apply','Rollback')][string]$Mode='Plan',
    [Parameter(Mandatory)][guid]$GroupGuid,
    [Parameter(Mandatory)][guid]$ProvisionerGuid,
    [string]$ReviewedHash,
    [string]$Receipt,
    [string]$Approval
)
$ErrorActionPreference='Stop'
if($env:COMPUTERNAME -ne 'DC01' -or $GroupGuid -eq [guid]::Empty -or $ProvisionerGuid -eq [guid]::Empty){
    throw 'DC console and verified identities required'
}
$dc=$env:COMPUTERNAME
$base=(Get-ADDomain -Server $dc).DistinguishedName
$g=Get-ADGroup -Server $dc -Identity $GroupGuid -Properties member,memberOf,adminCount,Description
$svc=Get-ADUser -Server $dc -Identity $ProvisionerGuid -Properties adminCount
$name=$g.SamAccountName
if($name -notin 'UT_ROLE_EMPLOYEE','UT_ROLE_DEPT_MANAGER' -or
   $g.DistinguishedName -ne "CN=$name,OU=RoleGroups,OU=OfficeManLab,$base" -or
   $g.GroupScope -ne 'Global' -or $g.GroupCategory -ne 'Security' -or $g.adminCount -eq 1 -or
   $svc.SamAccountName -ne 'svc_upmutok_prov' -or $svc.adminCount -eq 1 -or
   $svc.DistinguishedName -notlike "CN=*,OU=ServiceAccounts,OU=OfficeManLab,$base" -or
   $svc.DistinguishedName.Split(',').Count -ne ($base.Split(',').Count+3)){
    throw 'Out of scope'
}
if($Mode -ne 'Rollback' -and ($g.member -or $g.memberOf -or $g.Description -like '*withdrawn*')){
    throw 'Only an empty standalone candidate may receive this ACE'
}
$path="AD:\$($g.DistinguishedName)"
$member=[guid]'bf9679c0-0de6-11d0-a285-00aa003049e2'
$part=[Security.AccessControl.AccessControlSections]::Access
function Get-RuleHash($Acl){
    $content="$GroupGuid|$ProvisionerGuid|$($svc.SID.Value)|$($Acl.Owner)|$($Acl.GetSecurityDescriptorSddlForm($part))"
    $sha=[Security.Cryptography.SHA256]::Create()
    try{return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($content))).Replace('-','')}
    finally{$sha.Dispose()}
}
function Read-Descriptor {
    if((Get-ADGroup -Identity $g.DistinguishedName).ObjectGUID -ne $GroupGuid){throw 'Group changed'}
    Get-Acl -LiteralPath $path
}
$acl=Read-Descriptor
$prior=Get-RuleHash $acl
if($Mode -eq 'Plan'){
    [pscustomobject]@{Hash=$prior;Right='WriteProperty:member';Inheritance='None';RequiresEffectiveAccessReview=$true}
    return
}
if(!$Receipt -or $Approval -cne "APPROVED-MEMBER-$Mode-$name" -or $prior -ne $ReviewedHash){
    throw 'Fresh independent review required'
}
$ace=[DirectoryServices.ActiveDirectoryAccessRule]::new($svc.SID,
    [DirectoryServices.ActiveDirectoryRights]::WriteProperty,
    [Security.AccessControl.AccessControlType]::Allow,$member,
    [DirectoryServices.ActiveDirectorySecurityInheritance]::None)
if($Mode -eq 'Apply'){
    if(@($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) |
         Where-Object {$_.IdentityReference.Value -eq $svc.SID.Value}).Count){throw 'Existing ACE. Review effective access'}
    $original=$acl.GetSecurityDescriptorSddlForm($part)
    $acl.AddAccessRule($ace)
    $next=Get-RuleHash $acl
    if($next -eq $prior){throw 'No change'}
}else{
    $saved=Import-Clixml -LiteralPath $Receipt
    if($saved.After -ne $prior){throw 'State drift'}
    $acl.RemoveAccessRuleSpecific($ace)
    $next=Get-RuleHash $acl
    if($next -ne $saved.Before){throw 'Rollback would affect unrelated rules'}
}
if(!$PSCmdlet.ShouldProcess($name,"$Mode explicit member ACE")){return}
if($Mode -eq 'Apply'){
    [pscustomobject]@{Before=$prior;After=$next;Original=$original} | Export-Clixml -LiteralPath $Receipt -NoClobber
}
if((Get-RuleHash (Read-Descriptor)) -ne $prior){throw 'Concurrent change'}
Set-Acl -LiteralPath $path -AclObject $acl
if((Get-RuleHash (Read-Descriptor)) -ne $next){throw 'Stop and compare protected receipt'}
