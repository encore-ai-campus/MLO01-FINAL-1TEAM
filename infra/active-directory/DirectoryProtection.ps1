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

function Protect-DirectoryOU {
    param($Connection, [guid]$ObjectGuid, [string]$ExpectedDN, [string]$ExpectedDacl)

    # Target the recorded GUID and replace only the DACL of this OU. Never write a parent DACL.
    $guidDN = "<GUID=$($ObjectGuid.ToString())>"
    $security = Read-OUDacl $Connection $guidDN $ExpectedDN
    if ($ExpectedDacl -and $security.GetSecurityDescriptorSddlForm('Access') -cne $ExpectedDacl) {
        throw 'OU access changed since the snapshot.'
    }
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
