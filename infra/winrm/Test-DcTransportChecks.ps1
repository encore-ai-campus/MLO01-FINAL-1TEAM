#Requires -Version 5.1
# Local unit checks only. Do not import the operational scripts or contact a DC.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$asts = @{}
foreach ($name in 'Enable-DcWinRmHttps','Confirm-DcWinRmHttps','Initialize-DcWinRmRequest','Save-DcTransportState') {
    $path = Join-Path $PSScriptRoot "$name.ps1"
    $tokens = $null
    $errors = $null
    $asts[$name] = [Management.Automation.Language.Parser]::ParseFile($path,[ref]$tokens,[ref]$errors)
    if ($errors.Count -gt 0) { throw "Parse failure in $name" }
}
$enable = $asts['Enable-DcWinRmHttps']
$helper = $enable.Find({param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-WinRmPort'
}, $true)
$filterCheck = $helper.Body.GetScriptBlock()
$cases = @(
    ,@('TCP','5986',$true)
    ,@('TCP','5985',$false)
    ,@('6','5985-5987',$true)
    ,@('Any','Any',$true)
    ,@('TCP','5987-5999',$false)
    ,@('UDP','5986',$false)
    ,@('256','5986-5986',$true)
    ,@('TCP',@('80','5986'),$true)
    ,@('TCP','RPC',$false)
)
foreach ($case in $cases) {
    $actual = & $filterCheck ([pscustomobject]@{Protocol=$case[0]; LocalPort=$case[1]})
    if ($actual -ne $case[2]) { throw "Unexpected firewall overlap for $($case[0]) $($case[1]) = $actual" }
}

function Assert-Sequence([string]$Source, [string[]]$Terms) {
    $position = -1
    foreach ($term in $Terms) {
        $position = $Source.IndexOf($term, ($position + 1), [StringComparison]::Ordinal)
        if ($position -lt 0) { throw "Missing or out-of-order guard: $term" }
    }
}
Assert-Sequence $enable.Extent.Text @(
    'REQUEST','GetPublicKeyString()', '$overlap.Count', '$PSCmdlet.ShouldProcess',
    'Assert-ServerKey $pending[0]', 'Import-Certificate', 'Assert-ApprovedLeafChain $leaf $root',
    'certreq.exe -q -accept -machine', 'Assert-ServerKey (Get-Item', 'New-Item -Path WSMan:', 'New-NetFirewallRule', 'Assert-ScopedRule $effective'
)
Assert-Sequence $asts['Confirm-DcWinRmHttps'].Extent.Text @(
    'Resolve-DnsName','AuthenticateAsClient', '$peer -ine $ExpectedLeafSha256', 'Get-Credential',
    'Test-WSMan', 'New-PSSession', 'Invoke-Command', '-ToSession', '-FromSession',
    'Remove-PSSession', 'New-PSSession', '$verified = $true'
)
Assert-Sequence $asts['Save-DcTransportState'].Extent.Text @(
    'SetAccessRuleProtection', 'CreateDirectory', 'AreAccessRulesProtected', 'advfirewall export',
    'winrm.cmd', 'Get-ADRootDSE', 'Get-DnsServerZone', 'Export-Csv', 'Import-Csv', 'Snapshot hash mismatch'
)
foreach ($ast in $asts.Values) {
    if ($ast.Extent.Text -match 'Skip(CA|CN|Revocation)Check|Set-WSManQuickConfig|Enable-PSRemoting|Export-PfxCertificate|Restart-(Computer|Service)|Set-AD[A-Za-z]+|Set-Dns[A-Za-z]+') {
        throw 'Unexpected sensitive operation in the transport scripts.'
    }
}
"PASS $($asts.Count) scripts, $($cases.Count) firewall cases, safety and sequence checks. No live connections."
