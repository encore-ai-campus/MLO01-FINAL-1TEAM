# DC console only. Pair the allow rule with the inverse IPv4 block. No listener operations.
[CmdletBinding(SupportsShouldProcess=$true,ConfirmImpact='High')]
param(
    [ValidateSet('Plan','Apply','Rollback')][string]$Mode='Plan',
    [Alias('Server')][Parameter(Mandatory)][ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')][string]$ServerInput,
    [Alias('Old')][Parameter(Mandatory)][ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')][string]$OldInput,
    [Alias('New')][Parameter(Mandatory)][ValidatePattern('^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}\z')][string]$NewInput,
    [string]$Approval,
    [string]$Receipt
)
$ErrorActionPreference='Stop'
function Get-Inverse([ipaddress]$Address) {
    $b=$Address.GetAddressBytes()
    if($b.Length -ne 4 -or $b[3] -in 0,255 -or
       !($b[0] -eq 10 -or ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) -or
         ($b[0] -eq 192 -and $b[1] -eq 168))){throw 'Expected a private unicast IPv4 address'}
    $prefix=$b[0..2] -join '.'
    @("0.0.0.1-$prefix.$($b[3]-1)","$prefix.$($b[3]+1)-255.255.255.254")
}
$allow='OfficeManLab-WinRM-HTTPS-Management'
$block="$allow-BlockOtherIPv4"
$Server,$Old,$New=[ipaddress]$ServerInput,[ipaddress]$OldInput,[ipaddress]$NewInput
$before=@(Get-Inverse $Old)
$after=@(Get-Inverse $New)
$null=Get-Inverse $Server
if($Old.Equals($New) -or $Server.Equals($Old) -or $Server.Equals($New)){throw 'Distinct addresses required'}
if($Mode -eq 'Plan'){
    [pscustomobject]@{Port=5986;ChangedRules=2;PermitSources=1;OldRanges=$before.Count;NewRanges=$after.Count}
    return
}
if($null -ne (Get-Variable PSSenderInfo -ValueOnly -ErrorAction SilentlyContinue)){
    throw 'Do not change firewall scope from a remote session'
}
if(@(Get-NetTCPConnection | Where-Object { $_.LocalPort -eq 5986 -and $_.State -eq 'Established' }).Count){
    throw 'Close existing HTTPS management sessions before switching the source'
}
if($env:COMPUTERNAME -ne 'DC01' -or $Approval -cne "APPROVED-5986-$Mode" -or !$Receipt){
    throw 'Separate change approval and protected receipt path required'
}
if(!@(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $Server.ToString()).Count){throw 'Server mismatch'}
if(!@(Get-NetTCPConnection -LocalPort 3389 -State Established | Where-Object {
    $_.RemoteAddress -in $New.ToString(),"::ffff:$New"}).Count){throw 'Keep the new management RDP path open'}
function Assert-Pair($Source,$Denied) {
    foreach($store in 'PersistentStore','ActiveStore'){
        foreach($key in $allow,$block){
            $r=Get-NetFirewallRule -PolicyStore $store -Name $key
            $a=$r|Get-NetFirewallAddressFilter
            $p=$r|Get-NetFirewallPortFilter
            $wanted=if($key -eq $allow){'Allow'}else{'Block'}
            $ranges=if($key -eq $allow){$Source.ToString()}else{$Denied}
            if(@($r).Count -ne 1 -or $r.Enabled -ne 'True' -or [string]$r.Profile -ne 'Any' -or
               $r.Direction -ne 'Inbound' -or $r.Action -ne $wanted -or
               ($p.LocalPort -join ',') -ne '5986' -or $p.Protocol -notin 'TCP','6' -or ($p.RemotePort -join ',') -ne 'Any' -or
               ($r|Get-NetFirewallInterfaceFilter).InterfaceAlias -ne 'Any' -or
               ($r|Get-NetFirewallInterfaceTypeFilter).InterfaceType -ne 'Any' -or
               ($a.LocalAddress -join ',') -ne $Server.ToString() -or
               ($store -eq 'ActiveStore' -and $r.EnforcementStatus -notcontains 'Enforced') -or
               ($r|Get-NetFirewallServiceFilter).Service -ne 'Any' -or
               ($key -eq $allow -and ($r|Get-NetFirewallApplicationFilter).Program -ne 'System') -or
               ($key -eq $block -and ($r|Get-NetFirewallApplicationFilter).Program -ne 'Any') -or
               (Compare-Object @($ranges) @($a.RemoteAddress))){throw 'Unexpected rule state'}
        }
    }
}
function Set-Pair($Source,$Denied) {
    # Updating the allow first does not open the new source while the old block remains.
    Set-NetFirewallRule -PolicyStore PersistentStore -Name $allow -RemoteAddress $Source.ToString()
    Set-NetFirewallRule -PolicyStore PersistentStore -Name $block -RemoteAddress $Denied
    Assert-Pair $Source $Denied
}
if($Mode -eq 'Rollback'){
    $saved=Import-Clixml -LiteralPath $Receipt
    if($saved.Server -ne "$Server" -or $saved.Old -ne "$Old" -or $saved.New -ne "$New"){
        throw 'Receipt mismatch'
    }
    $Old,$New=$New,$Old
    $before,$after=$after,$before
}
Assert-Pair $Old $before
if(!$PSCmdlet.ShouldProcess('DC01 TCP 5986',"$Mode approved management source pair")){return}
if($Mode -eq 'Apply'){
    [pscustomobject]@{Server="$Server";Old="$Old";New="$New";OriginalBlock=$before} |
        Export-Clixml -LiteralPath $Receipt -NoClobber
}
try {Set-Pair $New $after}
catch {Set-Pair $Old $before; throw 'Update failed. Previous pair restored.'}
'Pair verified. Independently verify TLS, remote commands and denial from an unauthorized test host.'
