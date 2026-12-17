#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'New-ApprovedDirectoryUser.ps1'
$work = Join-Path ([IO.Path]::GetTempPath()) ('directory-user-fixture-' + [guid]::NewGuid().ToString('N'))
$null = New-Item $work -ItemType Directory
$payloadPath = Join-Path $work 'request.json'
$global:directoryUserFixture = @{
    Domain = 'example.internal'
    Controller = 'directory.example.internal'
    DomainDN = 'DC=example,DC=internal'
    ManagerGuid = [guid]::NewGuid()
    Writes = 0
    Existing = $null
    OuProtected = $true
    ManagerEnabled = $true
}

function Global:Import-Module { param($Name,$ErrorAction) if ($Name -ne 'ActiveDirectory') { throw 'Unexpected module' } }
function Global:Get-ADDomain { param($Identity,$Server)
    [pscustomobject]@{ DNSRoot=$global:directoryUserFixture.Domain; DistinguishedName=$global:directoryUserFixture.DomainDN }
}
function Global:Get-ADDomainController { param($Identity,$Server)
    [pscustomobject]@{ HostName=$global:directoryUserFixture.Controller; Domain=$global:directoryUserFixture.Domain; IsReadOnly=$false }
}
function Global:Get-ADOrganizationalUnit { param($Identity,$Server,$Properties)
    [pscustomobject]@{ DistinguishedName=$Identity; ProtectedFromAccidentalDeletion=$global:directoryUserFixture.OuProtected }
}
function Global:Get-ADObject { param($SearchBase,$SearchScope,$LDAPFilter,$Server)
    if ($global:directoryUserFixture.Existing) { $global:directoryUserFixture.Existing }
}
function Global:Get-ADUser { param($Identity,$Server,$Properties)
    if ($Identity -eq $global:directoryUserFixture.ManagerGuid) {
        [pscustomobject]@{ Enabled=$global:directoryUserFixture.ManagerEnabled; DistinguishedName="CN=manager,OU=HR,OU=Users,OU=OfficeManLab,$($global:directoryUserFixture.DomainDN)" }
    } elseif ($global:directoryUserFixture.Existing -and $Identity -eq $global:directoryUserFixture.Existing.ObjectGUID) {
        $global:directoryUserFixture.Existing
    } else {
        throw 'Unknown fixture identity'
    }
}
function Global:New-ADUser {
    param($Server,$Name,$SamAccountName,$UserPrincipalName,$Company,$EmployeeID,$Department,$GivenName,$Surname,
        $DisplayName,$Path,$Enabled,$OtherAttributes,[switch]$PassThru,[switch]$Confirm,$Manager)
    if ($Path -cne "OU=ENG,OU=Users,OU=OfficeManLab,$($global:directoryUserFixture.DomainDN)") { throw 'Unexpected user path' }
    if ($Enabled) { throw 'Fixture forbids enabled users.' }
    $global:directoryUserFixture.Writes++
    $user = [pscustomobject]@{
        ObjectGUID=[guid]::NewGuid(); ObjectClass='user'; DistinguishedName="CN=$Name,$Path"; Enabled=$Enabled
        info=$OtherAttributes.info; Company=$Company; EmployeeID=$EmployeeID; Department=$Department
        GivenName=$GivenName; Surname=$Surname; DisplayName=$DisplayName; Manager=$Manager
        SamAccountName=$SamAccountName; UserPrincipalName=$UserPrincipalName
    }
    $global:directoryUserFixture.Existing=$user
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
    $request = @{
        request_id=[guid]::NewGuid().ToString(); revision=1; status='approved'; auth_mode='AD'
        login_id='mock.employee'; employee_no='M-001'; department='ENG'; given_name='Alex'; surname='Example'
        display_name='Alex Example'; manager_guid=$global:directoryUserFixture.ManagerGuid.ToString(); is_root_manager=$false
    }
    $common=@{
        Server=$global:directoryUserFixture.Controller; ExpectedDomain=$global:directoryUserFixture.Domain
        Company='Example Org'; ApprovedRequestPath=$payloadPath; ApprovedRequestSha256=''
    }
    function Save-FixtureRequest {
        $request | ConvertTo-Json -Compress | Set-Content -LiteralPath $payloadPath -Encoding UTF8
        $common.ApprovedRequestSha256 = (Get-FileHash -LiteralPath $payloadPath -Algorithm SHA256).Hash
    }

    Save-FixtureRequest
    $plan=& $source @common
    Assert-Fixture ($plan.Status -eq 'WouldCreateDisabled' -and $global:directoryUserFixture.Writes -eq 0) 'Dry run'
    $whatIf=& $source @common -Apply -WhatIf
    Assert-Fixture ($whatIf.Status -eq 'WouldCreateDisabled' -and $global:directoryUserFixture.Writes -eq 0) 'Apply + WhatIf'
    $applied=& $source @common -Apply
    Assert-Fixture ($applied.Status -eq 'CreatedDisabled' -and $global:directoryUserFixture.Writes -eq 1) 'Create once'
    $replay=& $source @common -Apply
    Assert-Fixture ($replay.Status -eq 'AlreadyProvisioned' -and $global:directoryUserFixture.Writes -eq 1) 'Idempotent replay'
    $request.request_id=[guid]::NewGuid().ToString()
    Save-FixtureRequest
    Expect-FixtureFailure { & $source @common -Apply } '*does not match the approved request*'
    $global:directoryUserFixture.Existing=$null
    $request.status='pending'
    Save-FixtureRequest
    Expect-FixtureFailure { & $source @common -Apply } '*approved version*'
    $request.status='approved'
    Save-FixtureRequest
    $savedHash=$common.ApprovedRequestSha256
    $common.ApprovedRequestSha256='0'*64
    Expect-FixtureFailure { & $source @common -Apply } '*verified digest*'
    $common.ApprovedRequestSha256=$savedHash
    $global:directoryUserFixture.ManagerEnabled=$false
    Expect-FixtureFailure { & $source @common -Apply } '*manager account is not active*'
    $global:directoryUserFixture.ManagerEnabled=$true
    $global:directoryUserFixture.OuProtected=$false
    Expect-FixtureFailure { & $source @common -Apply } '*missing deletion protection*'
    Assert-Fixture ($global:directoryUserFixture.Writes -eq 1) 'Validation failures write nothing'
    Write-Output 'PASS: mock-only dry run, WhatIf, disabled create, zero-write replay, collision, approval, digest, manager and OU guards.'
} finally {
    if(Test-Path -LiteralPath $payloadPath -PathType Leaf){Remove-Item -LiteralPath $payloadPath}
    [IO.Directory]::Delete($work,$false)
    Remove-Variable -Scope Global -Name directoryUserFixture -ErrorAction SilentlyContinue
}
