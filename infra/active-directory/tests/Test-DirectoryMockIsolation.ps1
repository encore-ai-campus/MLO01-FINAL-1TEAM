#Requires -Version 5.1
# Resolve commands without autoloading AD. Check both invocation styles in one process.
& {
    $ErrorActionPreference = 'Stop'
    $fixture = Join-Path $PSScriptRoot 'Test-DirectoryUserProvisioning.ps1'
    $names = @('Import-Module','Get-ADDomain','Get-ADDomainController',
        'Get-ADOrganizationalUnit','Get-ADObject','Get-ADUser','New-ADUser')
    function Get-Resolution([string]$Name) {
        $PSModuleAutoLoadingPreference = 'None'
        $command = Get-Command -Name $Name -ErrorAction SilentlyContinue | Select-Object -First 1
        if (!$command) { return 'absent' }
        return (@($command.CommandType,$command.Source,$command.Definition) -join '|')
    }
    foreach ($dotSource in $false,$true) {
        foreach ($fault in $false,$true) {
            & {
                # A pre-existing command and fixture variable in the caller must survive.
                $directoryUserFixture = 'caller'
                if ($dotSource) {
                    function Get-ADUser { throw 'Caller command unexpectedly invoked.' }
                }
                $before = @{}
                foreach ($name in $names) { $before[$name] = Get-Resolution $name }
                if ($fault) {
                    # Failure during the second payload save, after the synthetic create and replay.
                    $probe = @{ Calls=0 }
                    function Get-FileHash {
                        param($LiteralPath,$Algorithm)
                        $probe.Calls++
                        if ($probe.Calls -eq 2) { throw 'Injected fixture failure' }
                        Microsoft.PowerShell.Utility\Get-FileHash -LiteralPath $LiteralPath -Algorithm $Algorithm
                    }
                }
                $failed = $false
                try {
                    if ($dotSource) { $result = . $fixture }
                    else { $result = & $fixture }
                } catch {
                    if (!$fault -or $_.Exception.Message -ne 'Injected fixture failure') { throw }
                    $failed = $true
                }
                $changed = @($names | Where-Object { (Get-Resolution $_) -cne $before[$_] })
                if ($changed.Count) { throw "Command resolution changed: $($changed -join ', ')" }
                if ($directoryUserFixture -cne 'caller') { throw 'Caller state changed' }
                if ($fault -ne $failed -or (!$fault -and [string]$result -notlike 'PASS: mock-only*')) {
                    throw 'Fixture did not reach the expected exit'
                }
                "PASS dotSource=$dotSource injectedFailure=$fault unchanged=$($names.Count)"
            }
        }
    }
}
