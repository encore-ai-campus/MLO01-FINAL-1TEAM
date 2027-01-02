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
$rangeHelper = $enable.Find({param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-OtherSourceRanges'
}, $true).Body.GetScriptBlock()
foreach ($row in @(
    ,@('192.0.2.95','192.0.2.94','192.0.2.96')
    ,@('192.0.2.255','192.0.2.254','192.0.3.0')
    ,@('198.51.100.0','198.51.99.255','198.51.100.1')
)) {
    $ranges = @(& $rangeHelper ([ipaddress]$row[0]))
    if ($ranges.Count -ne 2 -or $ranges[0] -ne "0.0.0.1-$($row[1])" -or $ranges[1] -ne "$($row[2])-255.255.255.254") {
        throw 'Source block failed to exclude just the approved unicast source.'
    }
}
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
    'Assert-ServerKey $pending[0]', 'Assert-ApprovedLeafChain $leaf $root',
    'certreq.exe -q -accept -machine', 'Assert-ServerKey (Get-Item', '-Action Block', 'Confirm-OtherSourceBlock',
    'New-Item -Path WSMan:', 'New-NetFirewallRule', 'Assert-ScopedRule $effective', 'Confirm-OtherSourceBlock'
)
Assert-Sequence $asts['Confirm-DcWinRmHttps'].Extent.Text @(
    'Resolve-DnsName','AuthenticateAsClient', '$peer -ine $ExpectedLeafSha256', 'Get-Credential',
    'Test-WSMan', 'New-PSSession', 'Invoke-Command', '-ToSession', '-FromSession',
    '& $removeProbe $session $probeId', '$ownsRemoteProbe = $false',
    'Remove-PSSession', 'New-PSSession', '$verified = $true'
)
Assert-Sequence $asts['Save-DcTransportState'].Extent.Text @(
    'SetAccessRuleProtection', 'CreateDirectory', 'AreAccessRulesProtected', 'advfirewall export',
    'winrm.cmd', 'Get-ADRootDSE', 'Get-DnsServerZone', 'Export-Csv', 'Import-Csv', 'Snapshot hash mismatch'
)
# Pin safety checks at their call sites, not just their helper definitions.
Assert-Sequence $enable.Extent.Text @(
    'RevocationMode = ''Online''','RevocationFlag = ''ExcludeRoot''','$chain.Build($Leaf)',
    'if ($Apply) { Assert-LocalChange }','if (-not $hasRoot) { throw','Assert-ApprovedLeafChain $leaf $root',
    'if ($overlap.Count -gt 0 -and -not ($GuardOtherSources -or $existingGuard))',
    'if ($Apply -and -not ($GuardOtherSources -or $existingGuard))',
    'Assert-CspPolicy $key.CspKeyContainerInfo', '$PSCmdlet.ShouldProcess'
)
# Run the pending-request check without loading the entry point or touching a key store.
& {
    $init=$asts['Initialize-DcWinRmRequest']
    $check=$init.EndBlock.Statements | Where-Object {
        $_ -is [Management.Automation.Language.IfStatementAst] -and
        $_.Clauses[0].Item1.Extent.Text -like '*Cert:\LocalMachine\REQUEST*'
    }
    if (@($check).Count -ne 1 -or $check.Extent.EndOffset -gt $init.Extent.Text.IndexOf('& certreq.exe')) {
        throw 'Pending request guard missing or too late'
    }
    function Get-ChildItem { param($Path,$ErrorAction)
        if ($Path -ne 'Cert:\LocalMachine\REQUEST') { throw 'Unexpected store' }
        if ($pendingExists) { 'synthetic request' }
    }
    $guard=[scriptblock]::Create($check.Extent.Text)
    $pendingExists=$false
    & $guard
    $pendingExists=$true
    try { & $guard; throw 'Accepted a second request' }
    catch { if ($_.Exception.Message -notlike 'Review existing pending*') { throw } }
}
# Execute only the transfer cleanup block through an in-process session double.
& {
    $confirm=$asts['Confirm-DcWinRmHttps']
    $assignment=$confirm.EndBlock.Statements | Where-Object {
        $_ -is [Management.Automation.Language.AssignmentStatementAst] -and $_.Left.Extent.Text -eq '$removeProbe'
    }
    function Invoke-Command { param($Session,$ErrorAction,$ScriptBlock,$ArgumentList)
        if ($Session -ne 'fake') { throw 'Unexpected target' }
        & $ScriptBlock $ArgumentList
    }
    . ([scriptblock]::Create($assignment.Extent.Text))
    $oldData=$env:ProgramData
    $tmp=Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
    $id=[guid]::NewGuid().ToString('N')
    $dir=Join-Path $tmp "WinRM-test-$id"
    $file=Join-Path $dir 'out.txt'
    try {
        $env:ProgramData=$tmp
        $null=[IO.Directory]::CreateDirectory($dir)
        [IO.File]::WriteAllText($file,$id)
        try { & $removeProbe 'fake' 'invalid'; throw 'Accepted invalid probe' }
        catch { if ($_.Exception.Message -ne 'Unexpected cleanup ID.') { throw } }
        if (-not [IO.File]::Exists($file)) { throw 'Deleted another probe' }
        & $removeProbe 'fake' $id
        if ([IO.Directory]::Exists($dir)) { throw 'Probe directory left behind' }
    } finally {
        $env:ProgramData=$oldData
        if ([IO.File]::Exists($file)) { [IO.File]::Delete($file) }
        if ([IO.Directory]::Exists($dir)) { [IO.Directory]::Delete($dir,$false) }
        if ([IO.Directory]::Exists($tmp)) { [IO.Directory]::Delete($tmp,$false) }
    }
}
if ($enable.Extent.Text -match 'Import-Certificate|Remove-Item|Profile Domain|Any\|Domain') { throw 'Unsafe bootstrap operation.' }
foreach ($ast in $asts.Values) {
    if ($ast.Extent.Text -match 'Skip(CA|CN|Revocation)Check|Set-WSManQuickConfig|Enable-PSRemoting|Export-PfxCertificate|Restart-(Computer|Service)|Set-AD[A-Za-z]+|Set-Dns[A-Za-z]+') {
        throw 'Unexpected sensitive operation in the transport scripts.'
    }
}
"PASS $($asts.Count) scripts, $($cases.Count) firewall cases, 3 source ranges, safety and sequence checks. No live connections."
