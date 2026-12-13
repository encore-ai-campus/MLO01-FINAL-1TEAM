#Requires -Version 5.1
$ErrorActionPreference = 'Stop'

$bootstrap = Join-Path (Split-Path $PSScriptRoot -Parent) 'Initialize-UpmuTokAD.ps1'
$fixture = @{
    Domain = 'example.internal'
    Controller = 'directory.example.internal'
    DomainDN = 'DC=example,DC=internal'
    Objects = @{}
    ByGuid = @{}
}
$receipts = Join-Path ([IO.Path]::GetTempPath()) ('directory-foundation-fixture-' + [guid]::NewGuid().ToString('N'))
$names = @{
    HR='인사·노무'; FIN='재무·회계·세무'; LGL='법무·컴플라이언스'; OPS='경영운영·총무'; CX='고객운영·CS'
    PLN='기획·전략'; ENG='제작·개발'; INF='인프라·보안'; SLS='영업·마케팅'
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
function New-ADOrganizationalUnit { throw 'The fixture forbids new OU writes.' }
function New-ADGroup { throw 'The fixture forbids new group writes.' }

$parameters = @{ Server=$fixture.Controller; ExpectedDomain=$fixture.Domain; ReceiptDirectory=$receipts }
try {
    $dry = & $bootstrap @parameters
    if ($dry.Created -ne 0 -or $dry.WouldCreate -ne 24 -or $dry.Desired -ne 24) {
        throw 'The empty directory should receive a 24-object plan.'
    }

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
            Description = if ($step.kind -eq 'Group') { "$($names[$name.Substring(7)]) — 업무톡 부서 관리용 보안 그룹" } else { $null }
        }
        $fixture.Objects[$step.dn] = $object
        $fixture.ByGuid[$object.ObjectGUID] = $object
    }
    $verified = & $bootstrap @parameters -VerifyOnly
    $rerun = & $bootstrap @parameters -Apply -Confirm:$false
    if ($verified.Desired -ne 24 -or $rerun.Created -ne 0 -or $rerun.WouldCreate -ne 0) {
        throw 'The verified inventory should produce a zero-write rerun.'
    }

    $fixture.Objects["OU=UpmuTok,$($fixture.DomainDN)"].ProtectedFromAccidentalDeletion = $false
    $blocked = $false
    try {
        $null = & $bootstrap @parameters -Apply -Confirm:$false -WarningAction SilentlyContinue
    } catch {
        if ($_.Exception.Message -notlike 'OU path or deletion protection differs at UpmuTok.*') { throw }
        $blocked = $true
    }
    if (-not $blocked) { throw 'Apply must stop on an unprotected existing root.' }

    Write-Output 'PASS: empty AD plan, verified 24-object inventory, zero-write reapply, existing-root protection guard.'
} finally {
    Get-ChildItem -LiteralPath $receipts -File -ErrorAction SilentlyContinue | Remove-Item -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $receipts) { Remove-Item -LiteralPath $receipts -ErrorAction SilentlyContinue }
}
