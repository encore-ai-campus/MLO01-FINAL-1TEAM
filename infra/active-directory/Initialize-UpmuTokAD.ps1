#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^(?=.{1,253}$)[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$Server,

    [Parameter(Mandatory)]
    [ValidatePattern('^(?=.{1,253}$)[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ExpectedDomain,

    [switch]$Apply,
    [switch]$VerifyOnly,

    [string]$ReceiptDirectory = (Join-Path $env:LOCALAPPDATA 'UpmuTok\AD-Foundation')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($Apply -and $VerifyOnly) {
    throw 'Choose either -Apply or -VerifyOnly.'
}

$departmentNames = [ordered]@{
    HR  = '인사·노무'
    FIN = '재무·회계·세무'
    LGL = '법무·컴플라이언스'
    OPS = '경영운영·총무'
    CX  = '고객운영·CS'
    PLN = '기획·전략'
    ENG = '제작·개발'
    INF = '인프라·보안'
    SLS = '영업·마케팅'
}
$mode = 'DryRun'
if ($VerifyOnly) { $mode = 'VerifyOnly' }
if ($Apply -and -not $WhatIfPreference) { $mode = 'Apply' }
$runId = [guid]::NewGuid().ToString()
$null = New-Item -Path $ReceiptDirectory -ItemType Directory -Force -WhatIf:$false
$receipt = Join-Path $ReceiptDirectory "$runId.jsonl"

function Write-Receipt {
    param([string]$Status, $Target = $null, [string]$ObjectGuid = '', [string]$Detail = '')

    $row = [ordered]@{
        timeUtc = [DateTime]::UtcNow.ToString('o')
        runId = $runId
        mode = $mode
        server = $Server
        domain = $ExpectedDomain
        status = $Status
        kind = if ($null -ne $Target) { $Target.Kind } else { '' }
        path = if ($null -ne $Target) { $Target.RelativePath } else { '' }
        dn = if ($null -ne $Target) { $Target.DN } else { '' }
        guid = $ObjectGuid
        detail = $Detail
    }
    $row | ConvertTo-Json -Compress | Add-Content -LiteralPath $receipt -Encoding UTF8 -WhatIf:$false
}

function New-Target {
    param([string]$Kind, [string]$Name, [string]$Parent, [string]$RelativePath, [string]$Description = '')

    $rdnType = if ($Kind -eq 'OU') { 'OU' } else { 'CN' }
    [pscustomobject]@{
        Kind = $Kind
        Name = $Name
        Parent = $Parent
        DN = "$rdnType=$Name,$Parent"
        RelativePath = $RelativePath
        Description = $Description
    }
}

function Find-Target {
    param($Target, [bool]$ParentExists)

    if ($Target.Kind -eq 'Group') {
        $filter = "(|(name=$($Target.Name))(sAMAccountName=$($Target.Name)))"
        $matches = @(Get-ADObject -Server $Server -SearchBase $domainDN -SearchScope Subtree -LDAPFilter $filter)
    } elseif ($ParentExists) {
        $matches = @(Get-ADObject -Server $Server -SearchBase $Target.Parent -SearchScope OneLevel -LDAPFilter "(name=$($Target.Name))")
    } else {
        return $null
    }

    $expectedClass = if ($Target.Kind -eq 'OU') { 'organizationalUnit' } else { 'group' }
    if ($matches.Count -eq 0) { return $null }
    if ($matches.Count -ne 1 -or $matches[0].DistinguishedName -ine $Target.DN -or $matches[0].ObjectClass -ine $expectedClass) {
        throw "Name or path collision at $($Target.RelativePath)."
    }
    if ($Target.Kind -eq 'OU') {
        $object = Get-ADOrganizationalUnit -Identity $matches[0].ObjectGUID -Server $Server -Properties ProtectedFromAccidentalDeletion
        if ($object.DistinguishedName -ine $Target.DN -or -not $object.ProtectedFromAccidentalDeletion) {
            throw "OU path or deletion protection differs at $($Target.RelativePath)."
        }
    } else {
        $object = Get-ADGroup -Identity $matches[0].ObjectGUID -Server $Server -Properties Description
        if ($object.DistinguishedName -ine $Target.DN -or
            $object.SamAccountName -ine $Target.Name -or
            $object.GroupCategory -ne 'Security' -or
            $object.GroupScope -ne 'Global' -or
            $object.Description -cne $Target.Description) {
            throw "Group path, name, scope, type, or description differs at $($Target.RelativePath)."
        }
    }
    $object
}

function Get-Plan {
    $present = @{ $domainDN = $true }
    foreach ($target in $targets) {
        $existing = Find-Target $target ($present[$target.Parent] -eq $true)
        $present[$target.DN] = $null -ne $existing
        [pscustomobject]@{ Target = $target; Existing = $existing }
    }
}

function Protect-NewOU {
    param([guid]$ObjectGuid, [string]$ExpectedDN)

    # An explicit ACE on the new object preserves the preexisting parent's DACL.
    $authentication = [DirectoryServices.AuthenticationTypes]::Secure -bor
        [DirectoryServices.AuthenticationTypes]::Signing -bor
        [DirectoryServices.AuthenticationTypes]::Sealing
    $entry = [DirectoryServices.DirectoryEntry]::new("LDAP://$Server/<GUID=$($ObjectGuid.ToString('N'))>", $null, $null, $authentication)
    try {
        $entry.Options.SecurityMasks = [DirectoryServices.SecurityMasks]::Dacl
        $entry.RefreshCache(@('distinguishedName'))
        if ([string]$entry.Properties['distinguishedName'].Value -ine $ExpectedDN) {
            throw 'The newly created OU moved before deletion protection was applied.'
        }
        $rights = [DirectoryServices.ActiveDirectoryRights]::Delete -bor [DirectoryServices.ActiveDirectoryRights]::DeleteTree
        $everyone = [Security.Principal.SecurityIdentifier]::new([Security.Principal.WellKnownSidType]::WorldSid, $null)
        $rule = [DirectoryServices.ActiveDirectoryAccessRule]::new(
            $everyone, $rights, [Security.AccessControl.AccessControlType]::Deny,
            [DirectoryServices.ActiveDirectorySecurityInheritance]::None
        )
        $security = $entry.ObjectSecurity
        $security.AddAccessRule($rule)
        $entry.ObjectSecurity = $security
        $entry.CommitChanges()
    } finally {
        $entry.Dispose()
    }
}

$currentTarget = $null
$createdCount = 0
$plannedCount = 0

try {
    Write-Receipt -Status 'Started'
    Import-Module ActiveDirectory -ErrorAction Stop
    $domain = Get-ADDomain -Identity $ExpectedDomain -Server $Server
    $controller = Get-ADDomainController -Identity $Server -Server $Server
    $domainDN = $domain.DistinguishedName
    if ($domain.DNSRoot -ine $ExpectedDomain -or $controller.HostName -ine $Server -or
        $controller.Domain -ine $ExpectedDomain -or $controller.IsReadOnly) {
        throw 'The selected controller is not the expected writable target.'
    }

    $root = New-Target OU UpmuTok $domainDN 'UpmuTok'
    $users = New-Target OU Users $root.DN 'UpmuTok/Users'
    $departmentGroups = New-Target OU DepartmentGroups $root.DN 'UpmuTok/DepartmentGroups'
    $targets = @(
        $root
        $users
        foreach ($code in $departmentNames.Keys) {
            New-Target OU $code $users.DN "UpmuTok/Users/$code"
        }
        $departmentGroups
        New-Target OU RoleGroups $root.DN 'UpmuTok/RoleGroups'
        New-Target OU ServiceAccounts $root.DN 'UpmuTok/ServiceAccounts'
        New-Target OU Retired $root.DN 'UpmuTok/Retired'
        foreach ($code in $departmentNames.Keys) {
            $name = "AD_GRP_$code"
            New-Target Group $name $departmentGroups.DN "UpmuTok/DepartmentGroups/$name" "$($departmentNames[$code]) — 업무톡 부서 관리용 보안 그룹"
        }
    )

    # Collect every collision before performing the first directory write.
    $plan = @(Get-Plan)
    $missing = @($plan | Where-Object { $null -eq $_.Existing })
    foreach ($step in $plan) {
        $currentTarget = $step.Target
        if ($null -ne $step.Existing) {
            Write-Receipt -Status 'ExistingVerified' -Target $currentTarget -ObjectGuid $step.Existing.ObjectGUID
        } elseif ($mode -ne 'Apply') {
            Write-Receipt -Status 'WouldCreate' -Target $currentTarget
            Write-Host "Would create $($currentTarget.Kind) $($currentTarget.RelativePath)"
            $plannedCount++
        }
    }
    $currentTarget = $null

    if ($VerifyOnly -and $missing.Count -gt 0) {
        throw "Verification found $($missing.Count) missing objects."
    }

    if ($mode -eq 'Apply') {
        foreach ($step in $missing) {
            $currentTarget = $step.Target
            if (-not $PSCmdlet.ShouldProcess($currentTarget.RelativePath, "Create AD $($currentTarget.Kind)")) {
                throw "Apply stopped at $($currentTarget.RelativePath)."
            }
            if ($null -ne (Find-Target $currentTarget $true)) {
                throw "Directory changed during apply at $($currentTarget.RelativePath). Rerun preflight."
            }
            Write-Receipt -Status 'Creating' -Target $currentTarget

            if ($currentTarget.Kind -eq 'OU') {
                $newObject = New-ADOrganizationalUnit -Name $currentTarget.Name -Path $currentTarget.Parent -Server $Server -ProtectedFromAccidentalDeletion $false -PassThru -Confirm:$false
            } else {
                $newObject = New-ADGroup -Name $currentTarget.Name -SamAccountName $currentTarget.Name -Path $currentTarget.Parent -Server $Server -GroupScope Global -GroupCategory Security -Description $currentTarget.Description -PassThru -Confirm:$false
            }
            $createdCount++
            Write-Receipt -Status 'Created' -Target $currentTarget -ObjectGuid $newObject.ObjectGUID
            if ($currentTarget.Kind -eq 'OU') {
                Protect-NewOU $newObject.ObjectGUID $currentTarget.DN
            }

            $verified = Find-Target $currentTarget $true
            if ($null -eq $verified -or $verified.ObjectGUID -ne $newObject.ObjectGUID) {
                throw "Post-create verification failed at $($currentTarget.RelativePath)."
            }
            if ($currentTarget.Kind -eq 'Group' -and (Get-ADObject -Server $Server -SearchBase $currentTarget.DN -SearchScope Base -LDAPFilter '(member=*)')) {
                throw "The newly created group is not empty at $($currentTarget.RelativePath)."
            }
            Write-Receipt -Status 'CreatedVerified' -Target $currentTarget -ObjectGuid $verified.ObjectGUID
            Write-Host "Created and verified $($currentTarget.Kind) $($currentTarget.RelativePath)"
        }

        $currentTarget = $null
        $verification = @(Get-Plan)
        if (@($verification | Where-Object { $null -eq $_.Existing }).Count -gt 0) {
            throw 'Post-apply verification found missing directory objects.'
        }
        Write-Receipt -Status 'RecheckNoChanges' -Detail "Verified $($verification.Count) objects."
    }

    Write-Receipt -Status 'Completed' -Detail "Created=$createdCount; WouldCreate=$plannedCount; Total=$($targets.Count)."
    [pscustomobject]@{
        Mode = $mode
        Created = $createdCount
        WouldCreate = $plannedCount
        Desired = $targets.Count
        Receipt = $receipt
    }
} catch {
    $failure = $_
    try {
        Write-Receipt -Status 'Error' -Target $currentTarget -Detail $failure.Exception.Message
    } finally {
        Write-Warning "Run $runId stopped. Review $receipt and any Created entries before retrying."
    }
    throw $failure
}
