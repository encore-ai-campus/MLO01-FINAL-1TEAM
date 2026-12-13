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
    [switch]$DescriptionOnly,
    [guid]$ResumeRunId = [guid]::Empty,

    [string]$ReceiptDirectory = (Join-Path $env:LOCALAPPDATA 'UpmuTok\AD-Foundation')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($VerifyOnly -and ($Apply -or $ResumeRunId -ne [guid]::Empty)) {
    throw 'VerifyOnly cannot be combined with Apply or ResumeRunId.'
}
if ($DescriptionOnly -and $ResumeRunId -ne [guid]::Empty) {
    throw 'DescriptionOnly cannot be combined with ACL recovery.'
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
    param($Target, [bool]$ParentExists, [guid]$PermittedUnprotectedOU = [guid]::Empty)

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
        $object = Get-ADOrganizationalUnit -Identity $matches[0].ObjectGUID -Server $Server -Properties ProtectedFromAccidentalDeletion,Description
        if ($object.DistinguishedName -ine $Target.DN -or
            (-not $DescriptionOnly -and -not $object.ProtectedFromAccidentalDeletion -and $object.ObjectGUID -ne $PermittedUnprotectedOU)) {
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

function Get-OuDescriptionState {
    param($Target, $DirectoryObject)
    $descriptions = @($DirectoryObject.Description | Where-Object { $null -ne $_ -and $_ -cne '' })
    if ($descriptions.Count -eq 0) { return 'Missing' }
    if ($descriptions.Count -eq 1 -and $descriptions[0] -ceq $Target.Description) { return 'Matches' }
    'Conflict'
}

function Get-Plan {
    param([switch]$AllowResume)

    $present = @{ $domainDN = $true }
    foreach ($target in $targets) {
        $pendingGuid = [guid]::Empty
        if ($AllowResume -and $null -ne $resume -and $target.DN -ieq $resume.Target.DN) {
            $pendingGuid = $resume.Guid
        }
        $existing = Find-Target $target ($present[$target.Parent] -eq $true) $pendingGuid
        $present[$target.DN] = $null -ne $existing
        $descriptionState = if ($null -ne $existing -and $target.Kind -eq 'OU') {
            Get-OuDescriptionState $target $existing
        } else {
            'NotApplicable'
        }
        [pscustomobject]@{ Target = $target; Existing = $existing; DescriptionState = $descriptionState }
    }
}

function Read-ResumeTarget {
    $priorPath = Join-Path $ReceiptDirectory "$ResumeRunId.jsonl"
    $rows = @(Get-Content -LiteralPath $priorPath -Encoding UTF8 | ForEach-Object { ConvertFrom-Json -InputObject $_ })
    if ($rows.Count -lt 4 -or $rows[0].status -ne 'Started' -or $rows[-1].status -ne 'Error' -or
        @($rows | Where-Object { $_.runId -ne $ResumeRunId.ToString() -or $_.mode -ne 'Apply' -or
            $_.server -ine $Server -or $_.domain -ine $ExpectedDomain }).Count -gt 0) {
        throw 'Resume requires a failed Apply receipt from the same controller and domain.'
    }

    $failed = $rows[-1]
    $created = @($rows | Where-Object { $_.status -eq 'Created' -and $_.kind -eq 'OU' -and $_.dn -ieq $failed.dn })
    $matchingTarget = @($targets | Where-Object { $_.Kind -eq 'OU' -and $_.DN -ieq $failed.dn })
    $createdGuid = [guid]::Empty
    if ($created.Count -ne 1 -or $matchingTarget.Count -ne 1 -or
        -not [guid]::TryParse($created[0].guid, [ref]$createdGuid) -or $createdGuid -eq [guid]::Empty -or
        @($rows | Where-Object { $_.status -eq 'CreatedVerified' -and $_.guid -eq $createdGuid.ToString() }).Count -gt 0) {
        throw 'The failed step does not identify one newly created, unverified OU.'
    }
    [pscustomobject]@{ Target = $matchingTarget[0]; Guid = $createdGuid }
}

function Open-ProtectionConnection {
    Add-Type -AssemblyName System.DirectoryServices.Protocols
    $destination = [DirectoryServices.Protocols.LdapDirectoryIdentifier]::new($Server, 389, $true, $false)
    $connection = [DirectoryServices.Protocols.LdapConnection]::new($destination)
    try {
        $connection.AuthType = [DirectoryServices.Protocols.AuthType]::Negotiate
        $connection.Timeout = [TimeSpan]::FromSeconds(15)
        $connection.SessionOptions.ProtocolVersion = 3
        $connection.SessionOptions.ReferralChasing = [DirectoryServices.Protocols.ReferralChasingOptions]::None
        $connection.SessionOptions.Signing = $true
        $connection.SessionOptions.Sealing = $true
        $connection.Bind()
    } catch {
        $connection.Dispose()
        throw
    }
    $connection
}

function Read-OUDacl {
    param($Connection, [string]$GuidDN, [string]$ExpectedDN)

    $scope = [DirectoryServices.Protocols.SecurityMasks]::Dacl
    $search = [DirectoryServices.Protocols.SearchRequest]::new(
        $GuidDN, '(objectClass=organizationalUnit)', [DirectoryServices.Protocols.SearchScope]::Base,
        [string[]]@('nTSecurityDescriptor')
    )
    $null = $search.Controls.Add([DirectoryServices.Protocols.SecurityDescriptorFlagControl]::new($scope))
    $response = $Connection.SendRequest($search)
    if ($response.Entries.Count -ne 1 -or $response.Entries[0].DistinguishedName -ine $ExpectedDN) {
        throw 'The recorded OU GUID does not resolve to the expected path.'
    }
    $descriptor = $response.Entries[0].Attributes['nTSecurityDescriptor']
    if ($null -eq $descriptor -or $descriptor.Count -ne 1) {
        throw 'The OU DACL is unavailable.'
    }
    $security = [DirectoryServices.ActiveDirectorySecurity]::new()
    $security.SetSecurityDescriptorBinaryForm([byte[]]$descriptor.GetValues([byte[]])[0], [Security.AccessControl.AccessControlSections]::Access)
    $security
}

function Protect-NewOU {
    param($Connection, [guid]$ObjectGuid, [string]$ExpectedDN)

    # Target the recorded GUID and replace only the DACL of the new OU.
    $guidDN = "<GUID=$($ObjectGuid.ToString())>"
    $security = Read-OUDacl $Connection $guidDN $ExpectedDN
    $rights = [DirectoryServices.ActiveDirectoryRights]::Delete -bor [DirectoryServices.ActiveDirectoryRights]::DeleteTree
    $everyone = [Security.Principal.SecurityIdentifier]::new([Security.Principal.WellKnownSidType]::WorldSid, $null)
    $rule = [DirectoryServices.ActiveDirectoryAccessRule]::new(
        $everyone, $rights, [Security.AccessControl.AccessControlType]::Deny,
        [DirectoryServices.ActiveDirectorySecurityInheritance]::None
    )
    $security.AddAccessRule($rule)

    $change = [DirectoryServices.Protocols.DirectoryAttributeModification]::new()
    $change.Name = 'nTSecurityDescriptor'
    $change.Operation = [DirectoryServices.Protocols.DirectoryAttributeOperation]::Replace
    $null = $change.Add([byte[]]$security.GetSecurityDescriptorBinaryForm())
    $request = [DirectoryServices.Protocols.ModifyRequest]::new()
    $request.DistinguishedName = $guidDN
    $null = $request.Modifications.Add($change)
    $null = $request.Controls.Add([DirectoryServices.Protocols.SecurityDescriptorFlagControl]::new(
        [DirectoryServices.Protocols.SecurityMasks]::Dacl
    ))
    $null = $Connection.SendRequest($request)
}

$currentTarget = $null
$ldap = $null
$resume = $null
$createdCount = 0
$plannedCount = 0
$recoveredCount = 0
$wouldRecover = 0
$updatedDescriptions = 0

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

    $root = New-Target OU UpmuTok $domainDN 'UpmuTok' '업무톡 통합 사용자 및 권한 관리'
    $users = New-Target OU Users $root.DN 'UpmuTok/Users' '업무톡 부서별 사용자 계정 관리'
    $departmentGroups = New-Target OU DepartmentGroups $root.DN 'UpmuTok/DepartmentGroups' '부서별 보안 그룹 관리'
    $targets = @(
        $root
        $users
        foreach ($code in $departmentNames.Keys) {
            New-Target OU $code $users.DN "UpmuTok/Users/$code" $departmentNames[$code]
        }
        $departmentGroups
        New-Target OU RoleGroups $root.DN 'UpmuTok/RoleGroups' '업무톡 역할별 보안 그룹 관리'
        New-Target OU ServiceAccounts $root.DN 'UpmuTok/ServiceAccounts' '업무톡 서비스 계정 관리'
        New-Target OU Retired $root.DN 'UpmuTok/Retired' '퇴직자 및 비활성 사용자 계정 관리'
        foreach ($code in $departmentNames.Keys) {
            $name = "AD_GRP_$code"
            New-Target Group $name $departmentGroups.DN "UpmuTok/DepartmentGroups/$name" "$($departmentNames[$code]) — 업무톡 부서 관리용 보안 그룹"
        }
    )

    # Collect every collision before performing the first directory write.
    if ($ResumeRunId -ne [guid]::Empty) {
        $resume = Read-ResumeTarget
    }
    $plan = @(Get-Plan -AllowResume)
    $recovery = $null
    if ($null -ne $resume) {
        $step = $plan | Where-Object { $_.Target.DN -ieq $resume.Target.DN }
        if ($null -eq $step.Existing -or $step.Existing.ObjectGUID -ne $resume.Guid) {
            throw 'The recorded OU is missing or its identity changed. No recovery was applied.'
        }
        if (-not $step.Existing.ProtectedFromAccidentalDeletion) {
            $recovery = $step
        }
    }
    $missing = @($plan | Where-Object { $null -eq $_.Existing })
    $missingDescriptions = @($plan | Where-Object DescriptionState -eq 'Missing')
    $descriptionConflicts = @($plan | Where-Object DescriptionState -eq 'Conflict')
    foreach ($step in $descriptionConflicts) {
        $observed = $step.Existing.Description -join ' | '
        $detail = "Expected '$($step.Target.Description)', observed '$observed'."
        Write-Receipt -Status 'DescriptionConflict' -Target $step.Target -ObjectGuid $step.Existing.ObjectGUID -Detail $detail
        Write-Warning "Existing description differs at $($step.Target.RelativePath). $detail"
    }
    if ($DescriptionOnly -and $missing.Count -gt 0) {
        throw 'DescriptionOnly requires all planned OUs and groups to exist.'
    }
    if (-not $DescriptionOnly -and $descriptionConflicts.Count -gt 0) {
        throw 'Existing OU descriptions differ from the plan. Review the reported values before applying foundation changes.'
    }
    foreach ($step in $missingDescriptions) {
        Write-Receipt -Status 'DescriptionMissing' -Target $step.Target -ObjectGuid $step.Existing.ObjectGUID -Detail $step.Target.Description
        if ($mode -ne 'Apply') {
            Write-Host "Would set the missing description on $($step.Target.RelativePath)"
        }
    }

    foreach ($step in $plan) {
        $currentTarget = $step.Target
        if ($null -ne $recovery -and $step.Target.DN -ieq $recovery.Target.DN) {
            if ($mode -ne 'Apply') {
                Write-Receipt -Status 'WouldRecoverProtection' -Target $currentTarget -ObjectGuid $resume.Guid
                Write-Host "Would enable deletion protection on $($currentTarget.RelativePath)"
                $wouldRecover = 1
            }
        } elseif ($null -ne $step.Existing) {
            Write-Receipt -Status 'ExistingVerified' -Target $currentTarget -ObjectGuid $step.Existing.ObjectGUID
        } elseif ($mode -ne 'Apply') {
            Write-Receipt -Status 'WouldCreate' -Target $currentTarget
            Write-Host "Would create $($currentTarget.Kind) $($currentTarget.RelativePath)"
            $plannedCount++
        }
    }
    $currentTarget = $null

    if ($VerifyOnly -and ($missing.Count -gt 0 -or $missingDescriptions.Count -gt 0 -or $descriptionConflicts.Count -gt 0)) {
        throw "Verification found $($missing.Count) missing objects, $($missingDescriptions.Count) empty OU descriptions and $($descriptionConflicts.Count) conflicting OU descriptions."
    }

    if ($null -ne $resume -or ($mode -eq 'Apply' -and @($missing | Where-Object { $_.Target.Kind -eq 'OU' }).Count -gt 0)) {
        $ldap = Open-ProtectionConnection
    }
    if ($null -ne $resume) {
        $currentTarget = $resume.Target
        $null = Read-OUDacl $ldap "<GUID=$($resume.Guid.ToString())>" $currentTarget.DN
    }

    if ($mode -eq 'Apply') {
        if ($null -ne $recovery) {
            $currentTarget = $recovery.Target
            if (-not $PSCmdlet.ShouldProcess($currentTarget.RelativePath, 'Complete deletion protection for recorded OU')) {
                throw "Apply stopped at $($currentTarget.RelativePath)."
            }
            Write-Receipt -Status 'RecoveringProtection' -Target $currentTarget -ObjectGuid $resume.Guid -Detail "Original run $ResumeRunId"
            Protect-NewOU $ldap $resume.Guid $currentTarget.DN
            $protected = Find-Target $currentTarget $true
            if ($null -eq $protected -or $protected.ObjectGUID -ne $resume.Guid) {
                throw 'Verification of the recovered OU failed.'
            }
            Write-Receipt -Status 'RecoveredProtection' -Target $currentTarget -ObjectGuid $resume.Guid
            $recoveredCount = 1
            Write-Host "Completed and verified deletion protection on $($currentTarget.RelativePath)"
        }
        foreach ($step in $missingDescriptions) {
            $currentTarget = $step.Target
            if (-not $PSCmdlet.ShouldProcess($currentTarget.RelativePath, 'Add missing OU description')) {
                throw "Apply stopped at $($currentTarget.RelativePath)."
            }
            $current = Find-Target $currentTarget $true
            if ($null -eq $current -or $current.ObjectGUID -ne $step.Existing.ObjectGUID) {
                throw "OU identity changed at $($currentTarget.RelativePath)."
            }
            $state = Get-OuDescriptionState $currentTarget $current
            if ($state -eq 'Matches') { continue }
            if ($state -ne 'Missing') {
                throw "OU description changed after preflight at $($currentTarget.RelativePath)."
            }
            # Add preserves concurrent values. Readback alerts the operator if one was added.
            Set-ADOrganizationalUnit -Identity $current.ObjectGUID -Server $Server -Add @{ description = $currentTarget.Description } -Confirm:$false
            $verified = Find-Target $currentTarget $true
            if ($null -eq $verified -or $verified.ObjectGUID -ne $current.ObjectGUID -or
                (Get-OuDescriptionState $currentTarget $verified) -ne 'Matches') {
                throw "Description readback differs at $($currentTarget.RelativePath)."
            }
            $updatedDescriptions++
            Write-Receipt -Status 'DescriptionUpdated' -Target $currentTarget -ObjectGuid $verified.ObjectGUID -Detail $currentTarget.Description
        }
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
                $newObject = New-ADOrganizationalUnit -Name $currentTarget.Name -Path $currentTarget.Parent -Server $Server -Description $currentTarget.Description -ProtectedFromAccidentalDeletion $false -PassThru -Confirm:$false
            } else {
                $newObject = New-ADGroup -Name $currentTarget.Name -SamAccountName $currentTarget.Name -Path $currentTarget.Parent -Server $Server -GroupScope Global -GroupCategory Security -Description $currentTarget.Description -PassThru -Confirm:$false
            }
            $createdCount++
            Write-Receipt -Status 'Created' -Target $currentTarget -ObjectGuid $newObject.ObjectGUID
            if ($currentTarget.Kind -eq 'OU') {
                Protect-NewOU $ldap $newObject.ObjectGUID $currentTarget.DN
            }

            $verified = Find-Target $currentTarget $true
            if ($null -eq $verified -or $verified.ObjectGUID -ne $newObject.ObjectGUID -or
                ($currentTarget.Kind -eq 'OU' -and (Get-OuDescriptionState $currentTarget $verified) -ne 'Matches')) {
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
        if (@($verification | Where-Object DescriptionState -eq 'Missing').Count -gt 0 -or
            @($verification | Where-Object DescriptionState -eq 'Conflict').Count -ne $descriptionConflicts.Count) {
            throw 'Post-apply verification found changed OU description status.'
        }
        Write-Receipt -Status 'RecheckNoChanges' -Detail "Rechecked $($verification.Count) objects; existing description conflicts=$($descriptionConflicts.Count)."
    }

    Write-Receipt -Status 'Completed' -Detail "Created=$createdCount; WouldCreate=$plannedCount; Recovered=$recoveredCount; WouldRecover=$wouldRecover; UpdatedDescriptions=$updatedDescriptions; DescriptionConflicts=$($descriptionConflicts.Count); Total=$($targets.Count)."
    [pscustomobject]@{
        Mode = $mode
        Created = $createdCount
        WouldCreate = $plannedCount
        Recovered = $recoveredCount
        WouldRecover = $wouldRecover
        UpdatedDescriptions = $updatedDescriptions
        WouldUpdateDescriptions = if ($mode -ne 'Apply') { $missingDescriptions.Count } else { 0 }
        DescriptionConflicts = $descriptionConflicts.Count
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
} finally {
    if ($null -ne $ldap) { $ldap.Dispose() }
}
