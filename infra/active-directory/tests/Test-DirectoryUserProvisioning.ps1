#Requires -Version 5.1
# A child scope is required even when a maintainer dot-sources the fixture.
& {
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'New-ApprovedDirectoryUser.ps1'
$work = Join-Path ([IO.Path]::GetTempPath()) ('directory-user-fixture-' + [guid]::NewGuid().ToString('N'))
$null = New-Item $work -ItemType Directory
$payloadPath = Join-Path $work 'request.json'
$directoryUserFixture = @{
    Domain = 'example.internal'
    Controller = 'directory.example.internal'
    DomainDN = 'DC=example,DC=internal'
    ManagerGuid = [guid]::NewGuid()
    Writes = 0
    Existing = $null
    OuProtected = $true
    ManagerEnabled = $true
}

function Import-Module { param($Name,$ErrorAction) if ($Name -ne 'ActiveDirectory') { throw 'Unexpected module' } }
function Get-ADDomain { param($Identity,$Server)
    [pscustomobject]@{ DNSRoot=$directoryUserFixture.Domain; DistinguishedName=$directoryUserFixture.DomainDN }
}
function Get-ADDomainController { param($Identity,$Server)
    [pscustomobject]@{ HostName=$directoryUserFixture.Controller; Domain=$directoryUserFixture.Domain; IsReadOnly=$false }
}
function Get-ADOrganizationalUnit { param($Identity,$Server,$Properties)
    [pscustomobject]@{ DistinguishedName=$Identity; ProtectedFromAccidentalDeletion=$directoryUserFixture.OuProtected }
}
function Get-ADObject { param($SearchBase,$SearchScope,$LDAPFilter,$Server)
    if ($directoryUserFixture.Existing) { $directoryUserFixture.Existing }
}
function Get-ADUser { param($Identity,$Server,$Properties)
    if ($Identity -eq $directoryUserFixture.ManagerGuid) {
        [pscustomobject]@{ Enabled=$directoryUserFixture.ManagerEnabled; DistinguishedName="CN=manager,OU=HR,OU=Users,OU=OfficeManLab,$($directoryUserFixture.DomainDN)" }
    } elseif ($directoryUserFixture.Existing -and $Identity -eq $directoryUserFixture.Existing.ObjectGUID) {
        $directoryUserFixture.Existing
    } else {
        throw 'Unknown fixture identity'
    }
}
function New-ADUser {
    param($Server,$Name,$SamAccountName,$UserPrincipalName,$Company,$EmployeeID,$Department,$GivenName,$Surname,
        $DisplayName,$Path,$Enabled,$OtherAttributes,[switch]$PassThru,[switch]$Confirm,$Manager)
    if ($Path -cne "OU=ENG,OU=Users,OU=OfficeManLab,$($directoryUserFixture.DomainDN)") { throw 'Unexpected user path' }
    if ($Enabled) { throw 'Fixture forbids enabled users.' }
    $directoryUserFixture.Writes++
    $user = [pscustomobject]@{
        ObjectGUID=[guid]::NewGuid(); ObjectClass='user'; DistinguishedName="CN=$Name,$Path"; Enabled=$Enabled
        info=$OtherAttributes.info; Company=$Company; EmployeeID=$EmployeeID; Department=$Department
        GivenName=$GivenName; Surname=$Surname; DisplayName=$DisplayName; Manager=$Manager
        SamAccountName=$SamAccountName; UserPrincipalName=$UserPrincipalName
    }
    $directoryUserFixture.Existing=$user
    $user
}
function Assert-Fixture { param([bool]$Pass,[string]$Test) if (-not $Pass) { throw "Failed fixture: $Test" } }
function Expect-FixtureFailure {
    param([scriptblock]$Command,[string]$Expected)
    try { & $Command | Out-Null } catch {
        Assert-Fixture ($_.Exception.Message -like $Expected) $Expected
        return
    }
    throw "Expected failure: $Expected"
}

try {
    # Refuse to run the target if a caller alias or another command wins resolution.
    foreach ($commandName in 'Import-Module','Get-ADDomain','Get-ADDomainController',
        'Get-ADOrganizationalUnit','Get-ADObject','Get-ADUser','New-ADUser') {
        $resolved = Get-Command -Name $commandName -ErrorAction Stop
        if ($resolved.CommandType -ne 'Function' -or $resolved.ScriptBlock.File -ne $PSCommandPath) {
            throw "Missing isolated fixture command: $commandName"
        }
    }
    $request = @{
        request_id=[guid]::NewGuid().ToString(); revision=1; status='approved'; auth_mode='AD'
        login_id='mock.employee'; employee_no='M-001'; department='ENG'; given_name='Alex'; surname='Example'
        display_name='Alex Example'; manager_guid=$directoryUserFixture.ManagerGuid.ToString(); is_root_manager=$false
    }
    $common=@{
        Server=$directoryUserFixture.Controller; ExpectedDomain=$directoryUserFixture.Domain
        Company='Example Org'; ApprovedRequestPath=$payloadPath; ApprovedRequestSha256=''
    }
    function Save-FixtureRequest {
        $request | ConvertTo-Json -Compress | Set-Content -LiteralPath $payloadPath -Encoding UTF8
        $common.ApprovedRequestSha256 = (Get-FileHash -LiteralPath $payloadPath -Algorithm SHA256).Hash
    }

    Save-FixtureRequest
    $plan=& $source @common
    Assert-Fixture ($plan.Status -eq 'WouldCreateDisabled' -and $directoryUserFixture.Writes -eq 0) 'Dry run'
    $whatIf=& $source @common -Apply -WhatIf
    Assert-Fixture ($whatIf.Status -eq 'WouldCreateDisabled' -and $directoryUserFixture.Writes -eq 0) 'Apply + WhatIf'
    $applied=& $source @common -Apply
    Assert-Fixture ($applied.Status -eq 'CreatedDisabled' -and $directoryUserFixture.Writes -eq 1) 'Create once'
    $replay=& $source @common -Apply
    Assert-Fixture ($replay.Status -eq 'AlreadyProvisioned' -and $directoryUserFixture.Writes -eq 1) 'Idempotent replay'
    $request.request_id=[guid]::NewGuid().ToString()
    Save-FixtureRequest
    Expect-FixtureFailure { & $source @common -Apply } '*does not match the approved request*'
    $directoryUserFixture.Existing=$null
    $request.status='pending'
    Save-FixtureRequest
    Expect-FixtureFailure { & $source @common -Apply } '*approved version*'
    $request.status='approved'
    Save-FixtureRequest
    $savedHash=$common.ApprovedRequestSha256
    $common.ApprovedRequestSha256='0'*64
    Expect-FixtureFailure { & $source @common -Apply } '*verified digest*'
    $common.ApprovedRequestSha256=$savedHash
    $directoryUserFixture.ManagerEnabled=$false
    Expect-FixtureFailure { & $source @common -Apply } '*manager account is not active*'
    $directoryUserFixture.ManagerEnabled=$true
    $directoryUserFixture.OuProtected=$false
    Expect-FixtureFailure { & $source @common -Apply } '*missing deletion protection*'
    Assert-Fixture ($directoryUserFixture.Writes -eq 1) 'Validation failures write nothing'
    Write-Output 'PASS: mock-only dry run, WhatIf, disabled create, zero-write replay, collision, approval, digest, manager and OU guards.'
} finally {
    if(Test-Path -LiteralPath $payloadPath -PathType Leaf){Remove-Item -LiteralPath $payloadPath}
    [IO.Directory]::Delete($work,$false)
}
}
