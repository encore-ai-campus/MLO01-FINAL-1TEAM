#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^(?=.{1,253}$)[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$')]
    [string]$ServerFqdn,
    [ValidateSet('Audit','RequestCertificate')]
    [string]$Action = 'Audit',
    [string]$OutputDirectory = (Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'UpmuTok-WinRM')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($Action -ne 'Audit' -and $null -ne (Get-Variable PSSenderInfo -ValueOnly -ErrorAction SilentlyContinue)) {
    throw 'Run initial enrollment from the DC console.'
}
$computer = Get-CimInstance -ClassName Win32_ComputerSystem
$actualFqdn = "$($computer.DNSHostName).$($computer.Domain)"
$role = $computer.DomainRole
if ($role -notin 4,5 -or $actualFqdn -ine $ServerFqdn) {
    throw 'Open the approved domain controller console and supply its exact FQDN.'
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Use an elevated PowerShell on the approved domain controller.'
}

$winrm = Get-CimInstance Win32_Service -Filter "Name='WinRM'"
if ($winrm.State -ne 'Running') {
    throw 'WinRM is stopped. Review existing service policy before applying changes.'
}
$listeners = @(
    foreach ($listener in Get-ChildItem WSMan:\localhost\Listener) {
        $values = @{}
        foreach ($property in Get-ChildItem -LiteralPath $listener.PSPath) {
            $values[$property.Name] = $property.Value
        }
        [pscustomobject]@{
            Address = $values['Address']
            Transport = $values['Transport']
            Port = $values['Port']
            Enabled = $values['Enabled']
            Hostname = $values['Hostname']
            Thumbprint = $values['CertificateThumbprint']
        }
    }
)
$inbound = @(Get-NetFirewallRule -PolicyStore ActiveStore -Direction Inbound -Enabled True)
$rules = @(
    foreach ($rule in $inbound) {
        $portFilter = $rule | Get-NetFirewallPortFilter
        $localPorts = @($portFilter.LocalPort)
        if ($rule.Name -notmatch 'WINRM' -and $rule.DisplayName -notmatch 'WinRM|Remote Management' -and
            '5985' -notin $localPorts -and '5986' -notin $localPorts) {
            continue
        }
        $addressFilter = $rule | Get-NetFirewallAddressFilter
        [pscustomobject]@{
            Name = $rule.Name
            Source = $rule.PolicyStoreSourceType
            Action = [string]$rule.Action
            Profile = [string]$rule.Profile
            Protocol = [string]$portFilter.Protocol
            LocalPort = $portFilter.LocalPort
            RemoteAddress = $addressFilter.RemoteAddress
        }
    }
)
$serverAuthentication = @(Get-ChildItem Cert:\LocalMachine\My | Where-Object {
    $cert = $_
    $eku = @($cert.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.37' })
    $cert.HasPrivateKey -and ($eku.Count -eq 0 -or
        @($eku | ForEach-Object { $_.EnhancedKeyUsages } | Select-Object -ExpandProperty Value) -contains '1.3.6.1.5.5.7.3.1')
} | Select-Object Subject,Thumbprint,NotAfter)

[pscustomobject]@{
    Server = $actualFqdn
    WinRM = [string]$winrm.State
    StartMode = [string]$winrm.StartMode
    Listeners = $listeners
    Basic = (Get-Item WSMan:\localhost\Service\Auth\Basic).Value
    Negotiate = (Get-Item WSMan:\localhost\Service\Auth\Negotiate).Value
    Kerberos = (Get-Item WSMan:\localhost\Service\Auth\Kerberos).Value
    AllowUnencrypted = (Get-Item WSMan:\localhost\Service\AllowUnencrypted).Value
    PSSessionEndpoints = @(Get-PSSessionConfiguration | Select-Object -ExpandProperty Name)
    FirewallProfiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore | Select-Object Name,Enabled,DefaultInboundAction,AllowLocalFirewallRules)
    WinRMFirewallRules = $rules
    ServerAuthenticationCertificates = $serverAuthentication
} | ConvertTo-Json -Depth 6

if ($Action -eq 'Audit') { return }

$certificateRequest = Join-Path $OutputDirectory 'server.req'
$certificateInf = Join-Path $OutputDirectory 'server.inf'
if (@(Get-ChildItem Cert:\LocalMachine\REQUEST -ErrorAction Stop).Count) {
    throw 'Review existing pending machine requests before creating another key.'
}
if ($serverAuthentication.Count -gt 0) {
    throw 'An existing key with Server Authentication or unrestricted EKU needs review.'
}
if (@($listeners | Where-Object Transport -eq 'HTTPS').Count -gt 0) {
    throw 'An HTTPS listener already exists. Review its certificate before creating a request.'
}
if ((Test-Path -LiteralPath $certificateRequest) -or (Test-Path -LiteralPath $certificateInf)) {
    throw 'An existing request or INF is present. Review the existing request before generating another key.'
}
if (-not $PSCmdlet.ShouldProcess($actualFqdn, 'Generate non-exportable machine key and public CSR')) { return }

$null = New-Item -ItemType Directory -Path $OutputDirectory -Force
$inf = @(
    '[Version]'
    'Signature="$Windows NT$"'
    '[NewRequest]'
    "Subject = `"CN=$ServerFqdn`""
    'RequestType = PKCS10'
    'ProviderName = "Microsoft RSA SChannel Cryptographic Provider"'
    'ProviderType = 12'
    'KeySpec = 1'
    'KeyLength = 3072'
    'HashAlgorithm = sha256'
    'MachineKeySet = TRUE'
    'Exportable = FALSE'
    'UserProtected = FALSE'
    'KeyUsage = 0xa0'
    '[Extensions]'
    '2.5.29.17 = "{text}"'
    "_continue_ = `"DNS=$ServerFqdn`""
    '[EnhancedKeyUsageExtension]'
    'OID=1.3.6.1.5.5.7.3.1'
)
$inf | Set-Content -LiteralPath $certificateInf -Encoding Ascii
& certreq.exe -q -new $certificateInf $certificateRequest
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $certificateRequest -PathType Leaf)) {
    throw 'The request failed. Check pending machine enrollment before generating a new key.'
}
[pscustomobject]@{
    CSR = $certificateRequest
    SHA256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $certificateRequest).Hash
    Server = $actualFqdn
}
