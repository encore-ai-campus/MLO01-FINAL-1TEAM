#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$Server,
    [Parameter(Mandatory)][string]$ExpectedDomain,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$Company,
    [Parameter(Mandatory)][string]$ApprovedRequestPath,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ApprovedRequestSha256,
    [ValidatePattern('^[A-Za-z][A-Za-z0-9_-]{0,62}$')][string]$CompanyOuName = 'OfficeManLab',
    [switch]$Apply
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Escape-LdapValue {
    param([string]$Value)
    $Value.Replace('\','\5c').Replace('*','\2a').Replace('(','\28').Replace(')','\29').Replace([string][char]0,'\00')
}

if ($Server -notmatch '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$' -or $ExpectedDomain -notmatch '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$') {
    throw 'Use the approved controller and domain DNS names.'
}

$inputPath = (Resolve-Path -LiteralPath $ApprovedRequestPath).Path
$requestBytes = [IO.File]::ReadAllBytes($inputPath)
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $actualHash = [BitConverter]::ToString($sha.ComputeHash($requestBytes)).Replace('-','')
} finally {
    $sha.Dispose()
}
if ($actualHash -ine $ApprovedRequestSha256) { throw 'The approval payload does not match its verified digest.' }
$requestJson = [Text.UTF8Encoding]::new($false,$true).GetString($requestBytes).TrimStart([char]0xFEFF)
$request = ConvertFrom-Json $requestJson
$expectedProperties = @('request_id','revision','status','auth_mode','login_id','employee_no','department','given_name','surname','display_name','manager_guid','is_root_manager')
if (-not ($request -is [pscustomobject]) -or @(Compare-Object $expectedProperties @($request.PSObject.Properties.Name)).Count -gt 0) {
    throw 'The approval payload contains an unsupported or missing field.'
}
$requestId = [guid]::Empty
if ($request.status -cne 'approved' -or $request.auth_mode -cne 'AD' -or
    -not [guid]::TryParse([string]$request.request_id,[ref]$requestId) -or $requestId -eq [guid]::Empty -or
    ($request.revision -isnot [int] -and $request.revision -isnot [long]) -or $request.revision -lt 1 -or $request.is_root_manager -isnot [bool]) {
    throw 'The payload must identify an approved version of an AD request.'
}
$departments = @('HR','FIN','LGL','OPS','CX','PLN','ENG','INF','SLS')
if ($request.login_id -isnot [string] -or $request.login_id -cnotmatch '^[a-z0-9][a-z0-9._-]{0,19}$' -or
    $request.employee_no -isnot [string] -or $request.employee_no -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,15}$' -or
    $request.department -isnot [string] -or $request.department -cnotin $departments) {
    throw 'Invalid login ID, employee number (maximum 16 characters for AD employeeID), or primary department.'
}
foreach ($englishName in @($request.given_name,$request.surname)) {
    if ($englishName -isnot [string] -or $englishName -cnotmatch "^[A-Za-z][A-Za-z '-]{0,63}$" -or $englishName -cne $englishName.Trim()) {
        throw 'The approved given name and surname must be valid English names.'
    }
}
if ($request.display_name -isnot [string] -or $request.display_name -notmatch '^\S[^\p{C}]{0,127}$' -or
    $request.display_name -cne $request.display_name.Trim() -or $Company.Length -gt 64 -or
    $Company -match '[\p{C}]' -or $Company -cne $Company.Trim() -or [string]::IsNullOrWhiteSpace($Company)) {
    throw 'Invalid display name or installation company.'
}
$managerGuid = [guid]::Empty
if ($null -ne $request.manager_guid) {
    if (-not [guid]::TryParse([string]$request.manager_guid,[ref]$managerGuid) -or $managerGuid -eq [guid]::Empty) {
        throw 'The manager must be identified by a nonempty directory GUID.'
    }
} elseif (-not $request.is_root_manager) {
    throw 'Only an approved top-level organization manager may omit a manager.'
}

Import-Module ActiveDirectory -ErrorAction Stop
$domain = Get-ADDomain -Identity $ExpectedDomain -Server $Server
$controller = Get-ADDomainController -Identity $Server -Server $Server
if ($domain.DNSRoot -ine $ExpectedDomain -or $controller.HostName -ine $Server -or
    $controller.Domain -ine $ExpectedDomain -or $controller.IsReadOnly) {
    throw 'The selected controller is not the expected writable target.'
}
$domainDN = $domain.DistinguishedName
if ($CompanyOuName -ieq 'UpmuTok') { throw 'The legacy service OU is not an approved company root.' }
$rootDN = "OU=$CompanyOuName,$domainDN"
$usersDN = "OU=Users,$rootDN"
$ouDN = "OU=$($request.department),$usersDN"
$ou = Get-ADOrganizationalUnit -Identity $ouDN -Server $Server -Properties ProtectedFromAccidentalDeletion
if ($ou.DistinguishedName -ine $ouDN -or -not $ou.ProtectedFromAccidentalDeletion) {
    throw 'The approved target OU is unavailable or missing deletion protection.'
}

$managerDN = $null
if ($managerGuid -ne [guid]::Empty) {
    $manager = Get-ADUser -Identity $managerGuid -Server $Server
    $managerDN = [string]$manager.DistinguishedName
    if (-not $manager.Enabled -or -not $managerDN.EndsWith(",$usersDN",[StringComparison]::OrdinalIgnoreCase)) {
        throw 'The manager account is not active within the approved user OUs.'
    }
}

$login = [string]$request.login_id
$upn = "$login@$ExpectedDomain"
$expectedDN = "CN=$login,$ouDN"
$marker = "UpmuTok:$($requestId.ToString('D'))"
$companyValue = Escape-LdapValue $Company
$employeeValue = Escape-LdapValue $request.employee_no
$filter = "(|(sAMAccountName=$login)(userPrincipalName=$upn)(info=$marker)(&(employeeID=$employeeValue)(|(company=$companyValue)(!(company=*)))))"
$collisions = @(Get-ADObject -SearchBase $domainDN -SearchScope Subtree -LDAPFilter $filter -Server $Server)
$status = 'WouldCreateDisabled'
if ($collisions.Count -gt 0) {
    if ($collisions.Count -ne 1 -or $collisions[0].ObjectClass -ine 'user' -or $collisions[0].DistinguishedName -ine $expectedDN) {
        throw 'Directory login, request, or employee identity collision. Review separately.'
    }
    $existing = Get-ADUser -Identity $collisions[0].ObjectGUID -Server $Server -Properties info,Company,EmployeeID,Department,DisplayName,Manager,Surname,GivenName
    if ($existing.info -cne $marker -or $existing.SamAccountName -ine $login -or $existing.UserPrincipalName -ine $upn -or
        $existing.Company -ine $Company -or $existing.EmployeeID -ine $request.employee_no -or $existing.Department -ine $request.department -or
        $existing.DisplayName -cne $request.display_name -or $existing.GivenName -cne $request.given_name -or
        $existing.Surname -cne $request.surname -or [string]$existing.Manager -ine [string]$managerDN) {
        throw 'Existing directory account does not match the approved request. Review separately.'
    }
    $status = 'AlreadyProvisioned'
} elseif ($Apply -and $PSCmdlet.ShouldProcess($requestId.ToString('D'),'Create disabled directory user')) {
    $parameters = @{
        Server = $Server
        Name = $login
        SamAccountName = $login
        UserPrincipalName = $upn
        Company = $Company
        EmployeeID = $request.employee_no
        Department = $request.department
        GivenName = $request.given_name
        Surname = $request.surname
        DisplayName = $request.display_name
        Path = $ouDN
        Enabled = $false
        OtherAttributes = @{info = $marker}
        PassThru = $true
        Confirm = $false
    }
    if ($managerDN) { $parameters.Manager = $managerDN }
    $created = New-ADUser @parameters
    $readback = Get-ADUser -Identity $created.ObjectGUID -Server $Server -Properties info
    if ($readback.Enabled -or $readback.DistinguishedName -ine $expectedDN -or $readback.info -cne $marker) {
        throw 'Creation returned, but verification failed. Review the new object before retrying.'
    }
    $status = 'CreatedDisabled'
}

[pscustomobject]@{
    RequestId = $requestId
    Revision = $request.revision
    Status = $status
}
