# PowerShell remoting over WinRM HTTPS

Use an approved local administrator console with emergency access retained to verify WinRM and prepare a certificate request. Use the approved management computer to verify the server's identity and exercise the HTTPS PowerShell endpoint. [Microsoft WinRM HTTPS](https://learn.microsoft.com/en-us/troubleshoot/windows-client/system-management-components/configure-winrm-for-https)

1. Run `Initialize-DcWinRmRequest.ps1 -ServerFqdn <server FQDN>` to inventory the listeners, authentication policy, firewall and existing certificate candidates. Use `-Action RequestCertificate` only when an eligible certificate or a pending request cannot be reused. This creates a non-exportable machine key and a public CSR.
2. Verify the CSR SHA-256, self-signature, DNS SAN, RSA 3072 and Server Authentication EKU. Use the approved CA signing procedure. Verify the CA and server certificate digests from an independent approved source. Use the CA's revocation evidence before accepting the certificate.
3. Verify that the management system resolves the server FQDN to the approved address and trusts the approved CA. Run `Enable-DcWinRmHttps.ps1` without `-Apply` to inspect the certificate, endpoint and firewall conflicts. `-Apply -GuardOtherSources` accepts the certificate and creates a WinRM HTTPS 5986 rule that permits one approved management IPv4 address. The script rejects incompatible existing HTTPS listeners and rolls back its new rule and listener if verification fails.
4. Run `Confirm-DcWinRmHttps.ps1` on the management computer to check DNS, the TLS name, chain and revocation, and the exact certificate SHA-256 before prompting for the existing administrator credential. The script tests the remote administrator token, remote command execution, both file transfer directions with SHA-256 and a new session after closing the first connection. `-KeepSession` returns the verified session for further work. Close the session after use. Retain console access until remote access is verified.

Use Negotiate over HTTPS and credentials held in memory for the session. Review dependencies of any existing HTTP listeners separately before retiring them. The DC must already trust the pinned CA. Bootstrap never imports a root. If a failure occurs after a leaf is accepted, use the recorded trust and leaf identities to determine which cert-store changes can be safely reverted.

Installing an eligible certificate in the Local Computer store can also make it available to AD DS. Measure the LDAPS baseline and verify the resulting behavior separately from the WinRM path. [Microsoft AD DS certificate selection](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates)

Before applying, check the actual management source observed on the DC. Verify the pending machine request by its public key. The bootstrap checks the non-exportable machine key with a challenge after acceptance, compares both persistent and effective firewall settings, and fails on overlapping rules. It does not change RDP, existing HTTP listeners or unrelated firewall rules. Review port 5985 separately before making any statement about its exposure.

## Initial installation only

Use canonical four-octet IPv4 inputs. Keep an emergency console open, drain HTTPS management sessions and never apply from a remoting session. Approve one System listener source and the inverse block on TCP 5986 for all profiles. Check both policy stores and every inbound profile, including Public and Private. Reject existing Domain-only pairs for separate review. The script does not migrate existing rules or perform certificate renewal.

Initial leaf checks require one matching DNS SAN, a non-CA certificate, server authentication, digital signature and key encipherment, and at least 30 remaining days. Obtain independent PKI approval for trust distribution and renewal. Do not remove existing certificates or pending requests to force enrollment. Review the [console recovery checklist](../../doc/dc01-pki-winrm-ldaps.md) before applying. Confirm the planned snapshot retention date and owner.

## Offline review

Run both `Test-DcTransportChecks.ps1` and `Test-DcRollback.ps1` under Windows PowerShell 5.1 and pwsh. The second script exercises production orchestration functions with synthetic providers, including a retained HTTP rule, eight fault sites, stale listener identity, repeat execution and certificate rejection. It cannot demonstrate live GPO, key-provider, TLS or remoting behavior. Windows CI reports analyzer findings and fails on parse errors and errors.
