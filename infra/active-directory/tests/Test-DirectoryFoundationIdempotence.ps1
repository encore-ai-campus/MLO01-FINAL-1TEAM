#Requires -Version 5.1
$ErrorActionPreference = 'Stop'

$bootstrap = Join-Path (Split-Path $PSScriptRoot -Parent) 'Initialize-UpmuTokAD.ps1'
$sourceBytes = [IO.File]::ReadAllBytes($bootstrap)
if ($sourceBytes.Length -lt 3 -or $sourceBytes[0] -ne 0xEF -or $sourceBytes[1] -ne 0xBB -or $sourceBytes[2] -ne 0xBF) {
    throw 'The bootstrap must have a UTF-8 BOM for Windows PowerShell 5.1.'
}
$fixture = @{
    Domain = 'example.internal'
    Controller = 'directory.example.internal'
    DomainDN = 'DC=example,DC=internal'
    Objects = @{}
    ByGuid = @{}
    DescriptionWrites = 0
}
$receipts = Join-Path ([IO.Path]::GetTempPath()) ('directory-foundation-fixture-' + [guid]::NewGuid().ToString('N'))
$names = @{
    HR='인사·노무'; FIN='재무·회계·세무'; LGL='법무·컴플라이언스'; OPS='경영운영·총무'; CX='고객운영·CS'
    PLN='기획·전략'; ENG='제작·개발'; INF='인프라·보안'; SLS='영업·마케팅'
}

$managementOuDescriptions = @{
    OfficeManLab='오피스만랩 조직 및 계정 통합 관리'; Users='오피스만랩 부서별 사용자 계정 관리'
    DepartmentGroups='오피스만랩 부서별 보안 그룹 관리'; RoleGroups='사내 애플리케이션 역할별 보안 그룹 관리'
    ServiceAccounts='오피스만랩 서비스 계정 관리'; Retired='퇴직자 및 비활성 사용자 계정 관리'
}

function Import-Module {
    param($Name,$ErrorAction)
    if ($Name -ne 'ActiveDirectory') { throw 'Unexpected module.' }
}
function Get-ADDomain {
    param($Identity,$Server)
    [pscustomobject]@{ DNSRoot=$fixture.Domain; DistinguishedName=$fixture.DomainDN }
}
function Get-ADDomainController {
    param($Identity,$Server)
    [pscustomobject]@{ HostName=$fixture.Controller; Domain=$fixture.Domain; IsReadOnly=$false }
}
function Get-ADObject {
    param($Server,$SearchBase,$SearchScope,$LDAPFilter)
    if ($LDAPFilter -notmatch '^\(name=([A-Za-z0-9_]+)\)$|^\(\|\(name=([A-Za-z0-9_]+)\)\(sAMAccountName=[A-Za-z0-9_]+\)\)$') {
        throw 'Unexpected directory search in fixture.'
    }
    $name = $Matches[1] + $Matches[2]
    if ($SearchScope -eq 'OneLevel') {
        $found = $fixture.Objects["OU=$name,$SearchBase"]
        if ($null -ne $found) { $found }
    } else {
        $fixture.Objects.Values | Where-Object { $_.Name -eq $name -or $_.SamAccountName -eq $name }
    }
}
function Get-ADOrganizationalUnit {
    param($Identity,$Server,$Properties)
    $fixture.ByGuid[$Identity]
}
function Get-ADGroup {
    param($Identity,$Server,$Properties)
    $fixture.ByGuid[$Identity]
}
function Set-ADOrganizationalUnit {
    param($Identity,$Server,$Add,[switch]$Confirm)
    $entry = $fixture.ByGuid[$Identity]
    if ($null -eq $entry -or $entry.ObjectClass -ne 'organizationalUnit' -or $Add.Count -ne 1 -or
        -not $Add.ContainsKey('description') -or $entry.Description) {
        throw 'The fixture only permits adding an absent OU description.'
    }
    $entry.Description = $Add.description
    $fixture.DescriptionWrites++
}
function New-ADOrganizationalUnit { throw 'The fixture forbids new OU writes.' }
function New-ADGroup { throw 'The fixture forbids new group writes.' }

$parameters = @{ Server=$fixture.Controller; ExpectedDomain=$fixture.Domain; ReceiptDirectory=$receipts }
try {
    $dry = & $bootstrap @parameters
    if ($dry.Created -ne 0 -or $dry.WouldCreate -ne 24 -or $dry.Desired -ne 24) {
        throw 'The empty directory should receive a 24-object plan.'
    }

    $fixture.Objects["OU=UpmuTok,$($fixture.DomainDN)"] = 'legacy'
    try {
        $null = & $bootstrap @parameters -Apply -WarningAction SilentlyContinue
        throw 'Incorrectly allowed a second root.'
    } catch { if ($_.Exception.Message -notlike 'Legacy UpmuTok exists*') { throw } }
    $fixture.Objects.Remove("OU=UpmuTok,$($fixture.DomainDN)")
    try {
        $null = & $bootstrap @parameters -ExistingOnly -Apply -WarningAction SilentlyContinue
        throw 'An incomplete inventory must fail in ExistingOnly mode.'
    } catch { if ($_.Exception.Message -notlike 'Existing-only mode requires*') { throw } }
    $entries = Get-Content -LiteralPath $dry.Receipt | ForEach-Object { ConvertFrom-Json $_ }
    foreach ($step in $entries | Where-Object status -eq 'WouldCreate') {
        $name = ($step.path -split '/')[-1]
        $object = [pscustomobject]@{
            Name = $name
            ObjectGUID = [guid]::NewGuid()
            DistinguishedName = $step.dn
            ObjectClass = if ($step.kind -eq 'OU') { 'organizationalUnit' } else { 'group' }
            ProtectedFromAccidentalDeletion = $step.kind -eq 'OU'
            SamAccountName = if ($step.kind -eq 'Group') { $name } else { $null }
            GroupScope = 'Global'
            GroupCategory = 'Security'
            Description = if ($step.kind -eq 'Group') { "$($names[$name.Substring(7)]) — 업무톡 부서 관리용 보안 그룹" } elseif ($names.ContainsKey($name)) { $names[$name] } else { $managementOuDescriptions[$name] }
        }
        $fixture.Objects[$step.dn] = $object
        $fixture.ByGuid[$object.ObjectGUID] = $object
    }
    $verified = & $bootstrap @parameters -VerifyOnly
    $rerun = & $bootstrap @parameters -ExistingOnly -Apply -Confirm:$false
    if ($verified.Desired -ne 24 -or $rerun.Created -ne 0 -or $rerun.WouldCreate -ne 0) {
        throw 'The verified inventory should produce a zero-write rerun.'
    }

    $fixture.Objects["OU=OfficeManLab,$($fixture.DomainDN)"].ProtectedFromAccidentalDeletion = $false
    $blocked = $false
    try {
        $null = & $bootstrap @parameters -Apply -Confirm:$false -WarningAction SilentlyContinue
    } catch {
        if ($_.Exception.Message -notlike 'OU path or deletion protection differs at OfficeManLab.*') { throw }
        $blocked = $true
    }
    if (-not $blocked) { throw 'Apply must stop on an unprotected existing root.' }

    $fixture.Objects["OU=OfficeManLab,$($fixture.DomainDN)"].ProtectedFromAccidentalDeletion = $true
    foreach ($entry in $fixture.Objects.Values | Where-Object ObjectClass -eq 'organizationalUnit') {
        $entry.Description = $null
    }
    $hr = $fixture.Objects["OU=HR,OU=Users,OU=OfficeManLab,$($fixture.DomainDN)"]
    $sls = $fixture.Objects["OU=SLS,OU=Users,OU=OfficeManLab,$($fixture.DomainDN)"]
    $hr.Description = '인사팀'
    $sls.Description = '영업팀'
    $plan = & $bootstrap @parameters -DescriptionOnly -Apply -WhatIf -WarningAction SilentlyContinue
    if ($plan.WouldUpdateDescriptions -ne 13 -or $plan.DescriptionConflicts -ne 2 -or $fixture.DescriptionWrites -ne 0) {
        throw 'Expected 13 blank OU descriptions and two protected conflicts in the dry run.'
    }

    $updated = & $bootstrap @parameters -DescriptionOnly -Apply -Confirm:$false -WarningAction SilentlyContinue
    if ($updated.Created -ne 0 -or $updated.UpdatedDescriptions -ne 13 -or $updated.DescriptionConflicts -ne 2 -or
        $fixture.DescriptionWrites -ne 13 -or $hr.Description -cne '인사팀' -or $sls.Description -cne '영업팀') {
        throw 'Expected only the 13 blank descriptions to be added.'
    }
    foreach ($entry in $fixture.Objects.Values | Where-Object { $_.ObjectClass -eq 'organizationalUnit' -and $_.Name -notin 'HR','SLS' }) {
        $expected = if ($names.ContainsKey($entry.Name)) { $names[$entry.Name] } else { $managementOuDescriptions[$entry.Name] }
        if ($entry.Description -cne $expected) { throw "UTF-8 description mismatch for $($entry.Name)." }
    }

    $again = & $bootstrap @parameters -DescriptionOnly -Apply -Confirm:$false -WarningAction SilentlyContinue
    if ($again.Created -ne 0 -or $again.UpdatedDescriptions -ne 0 -or $again.DescriptionConflicts -ne 2 -or $fixture.DescriptionWrites -ne 13) {
        throw 'Repeating the description pass must perform zero writes.'
    }
    $verificationBlocked = $false
    try {
        $null = & $bootstrap @parameters -DescriptionOnly -VerifyOnly -WarningAction SilentlyContinue
    } catch {
        if ($_.Exception.Message -notlike '*2 conflicting OU descriptions*') { throw }
        $verificationBlocked = $true
    }
    if (-not $verificationBlocked) { throw 'VerifyOnly must report the two surviving description conflicts.' }

    Write-Output 'PASS: empty AD plan, verified 24-object inventory, zero-write reapply, existing-root protection guard, UTF-8 and blank-only description rollout with zero-write replay.'
} finally {
    Get-ChildItem -LiteralPath $receipts -File -ErrorAction SilentlyContinue | Remove-Item -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $receipts) { Remove-Item -LiteralPath $receipts -ErrorAction SilentlyContinue }
}
