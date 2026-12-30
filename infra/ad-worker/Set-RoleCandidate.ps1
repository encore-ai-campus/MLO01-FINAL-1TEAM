# One approved role per invocation. Rollback retains the new group and its GUID.
[CmdletBinding(SupportsShouldProcess=$true,ConfirmImpact='High')]
param(
    [ValidateSet('Plan','Apply','Rollback')][string]$Mode='Plan',
    [Parameter(Mandatory)][ValidateSet('employee','dept_manager')][string]$Role,
    [guid]$ParentGuid,
    [string]$Receipt,
    [string]$Approval
)
$ErrorActionPreference='Stop'
$name=@{employee='UT_ROLE_EMPLOYEE';dept_manager='UT_ROLE_DEPT_MANAGER'}[$Role]
if($Mode -eq 'Plan'){
    [pscustomobject]@{Role=$Role;Sam=$name;Scope='Global';Category='Security';Members=0}
    return
}
if($env:COMPUTERNAME -ne 'DC01' -or !$ParentGuid -or $ParentGuid -eq [guid]::Empty -or
   !$Receipt -or $Approval -cne "APPROVED-$Mode-$name"){throw 'Separate approval required'}
$dc=$env:COMPUTERNAME
$base=(Get-ADDomain -Server $dc).DistinguishedName
$parent=Get-ADOrganizationalUnit -Server $dc -Identity $ParentGuid
if($parent.DistinguishedName -ne "OU=RoleGroups,OU=OfficeManLab,$base"){throw 'Unapproved parent'}
$dn="CN=$name,$($parent.DistinguishedName)"
function Read-EmptyGroup([guid]$Id){
    $g=Get-ADGroup -Server $dc -Identity $Id -Properties member,memberOf,adminCount,Description
    if($g.DistinguishedName -ne $dn -or $g.SamAccountName -ne $name -or
       $g.GroupScope -ne 'Global' -or $g.GroupCategory -ne 'Security' -or
       $g.member -or $g.memberOf -or $g.adminCount -eq 1){throw 'Group drift or membership detected'}
    return $g
}
$label="UpmuTok $Role - pending mapping"
$hold="UpmuTok $Role - withdrawn"
if($Mode -eq 'Rollback'){
    $saved=Import-Clixml -LiteralPath $Receipt
    if($saved.Name -ne $name -or $saved.Parent -ne "$ParentGuid"){throw 'Receipt mismatch'}
    $g=Read-EmptyGroup $saved.Guid
    if($g.Description -eq $hold){return}
    if($g.Description -ne $label){throw 'Description changed'}
    if($PSCmdlet.ShouldProcess($name,'Withdraw empty candidate after reverting routes and explicit delegation')){
        Set-ADGroup -Server $dc -Identity $g.ObjectGUID -Description $hold
        if((Read-EmptyGroup $g.ObjectGUID).Description -ne $hold){throw 'Verify withdrawal'}
    }
    return
}
if(Test-Path -LiteralPath $Receipt){throw 'Use original receipt to review or roll back'}
if(@(Get-ADObject -Server $dc -SearchBase $base -LDAPFilter "(|(sAMAccountName=$name)(cn=$name))").Count){
    throw 'Name collision. Review the existing GUID without creating another group.'
}
if(!$PSCmdlet.ShouldProcess($name,'Create one empty role group')){return}
$intent="$Receipt.intent"
[pscustomobject]@{Name=$name;Parent="$ParentGuid";Prior='absent'}|Export-Clixml -LiteralPath $intent -NoClobber
$made=New-ADGroup -Server $dc -Name $name -SamAccountName $name -GroupScope Global -GroupCategory Security -Path $parent.DistinguishedName -Description $label -PassThru
[pscustomobject]@{Name=$name;Parent="$ParentGuid";Guid="$($made.ObjectGUID)"}|Export-Clixml -LiteralPath $Receipt -NoClobber
$checked=Read-EmptyGroup $made.ObjectGUID
if($checked.Description -ne $label){throw 'Review creation'}
[pscustomobject]@{Role=$Role;ObjectGuid=$checked.ObjectGUID;ApprovedForMembership=$false}
