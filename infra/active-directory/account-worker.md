# Directory account worker boundary

The candidate entry point `New-ApprovedDirectoryUser.ps1` processes one AD approval payload at a time. Its default mode is a directory read and plan. When separately authorized, `-Apply` creates a **disabled** account. Approval acceptance, activation and password handoff stay with their own workflow stages. This design has no dependency on changing the application database.

## Input and identity

- The approval service emits an immutable, versioned UTF-8 request after the authorized approver completes the HR workflow. It passes the exact file and the expected SHA-256 from its approval ledger to the worker. The digest protects file integrity. Authentication, signer identity, authorization and replay controls belong to the approval service and worker runtime. Never treat a self-supplied JSON and hash as approval.
- The request contains its GUID and revision, approved AD mode, login ID, employee number, primary department, English given name and surname, display name, manager GUID and the approved top-level-manager exception. The company comes from trusted deployment configuration. The baseline AD employeeID attribute holds up to 16 characters. A longer source employee number must be reviewed without truncation. [Microsoft AD employeeID schema](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-ada1/9b7eea1c-f3f3-4248-8570-bad026b18285) The worker resolves the manager on the selected controller and checks that the account is enabled inside the managed user OUs.
- Login is the exact sAMAccountName, at most 20 characters, and UPN uses the approved AD domain. The worker uses the primary department's protected user OU and checks for request, sAMAccountName, UPN and employee conflicts across the domain. Existing users are read for verification. Before live integration, the worker must serialize apply jobs for the same company and employee number using the approval ledger. LDAP read-before-write alone does not enforce that pair’s uniqueness across concurrent jobs. A matching request is a no-op. An ambiguous collision, identity mismatch or rehire is a manual review state.
- The account is created disabled and read back by GUID. This entry point stores no password and grants no group membership. Application role, first-password delivery, activation and approved membership follow their own controls. The initial approval record and worker execution state remain separate.

## Service account and delegation design

Use the platform's existing managed service identity pattern when it can scope the worker to a domain-joined execution host. Consider a gMSA only where the worker runtime supports it, the platform already manages prerequisites and its host retrieval permissions are explicitly approved. Use a dedicated identity for read-only application bind and a separate identity for worker mutations. Privileged administrator accounts remain for break-glass management.

| Scope | Candidate privilege |
| --- | --- |
| Managed user OUs | Read approved account and manager attributes. For the first stage only, create user objects and write the specific identity attributes the approval payload owns. |
| Approved department groups | A later group stage may change membership on the nine individually approved groups. It may read group identity and membership. |
| Separate control-plane operations | Review any future password initialization, enable/disable, account move, or membership removal separately and grant only the attributes and objects each approved operation needs. |

Avoid broad write permissions or delegation at the domain root, default users container, privileged groups and role groups. Prevent the worker from changing directory DACLs, group definitions, or account policies. Keep group changes outside this creation stage and audit actor, approval version, GUID correlation and write outcome without secrets. Verify positive and negative access in an isolated domain before any delegation is applied.

## Mock verification

Run `tests/Test-DirectoryUserProvisioning.ps1` on a management workstation. Local mocks replace directory commands. The tests exercise dry run, one disabled-account write, safe replay, collisions, an unauthorized approval, digest mismatch, invalid manager, and loss of OU protection. They do not establish production authentication, delegation or live user creation.

The deployment setting `CompanyOuName` defaults to `OfficeManLab`. Resolve the protected primary department below `Users` in that company OU. Keep the application request marker and the company attribute separate from the directory path. Never synthesize a COMMON account container. Wait for verified directory convergence before enabling a user workflow.
