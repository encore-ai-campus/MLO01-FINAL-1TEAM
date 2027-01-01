"""LOCAL bootstrap review boundary. No provider, route or mutation is installed.

Only a trusted adapter may construct these inputs. Never deserialize them from a
request. Receipt verification, authorization and the HR lookup are independent
of the person presenting the setup link.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from secrets import compare_digest
from typing import Protocol
from uuid import UUID

from .account_policy import ACCOUNT_POLICY


class EnrollmentBlocked(Exception):
    """No evidence or insufficient evidence. Do not expose the failing field."""


@dataclass(frozen=True, repr=False)
class Binding:
    company: UUID
    recipient: UUID
    hr_version: UUID
    hr_snapshot_sha256: str
    designation: UUID
    identity_policy: UUID
    delivery_policy: UUID
    recovery_policy: UUID
    approval: UUID
    reviewer: UUID
    database: UUID
    release_contract: str
    manifest_sha256: str
    receipt_sha256: str
    role: str
    provider: str
    minimum_length: int
    expires: datetime


@dataclass(frozen=True, repr=False)
class Evidence:
    approved: Binding
    # Rebuilt independently from verified live sources including the complete
    # migration ledger, signed DEPLOYED receipt, HR record and current policy.
    observed: Binding
    identified_recipient: UUID
    journal_state: str
    principal_count: int
    pending_subject: UUID | None
    inactive_without_password: bool
    # One-time decision captured at issue, never replaced by a later review.
    issued_for: Binding | None = None
    issued_subject: UUID | None = None
    valid_until: datetime | None = None
    proof_digest: bytes | None = None
    unused: bool = False


class Authority(Protocol):
    async def inspect_locked(self, operation: str, proof: bytes | None) -> Evidence:
        """Revalidate the independent grants, signatures and identity under lock.

        Reject unavailable rate limiting, audit, recovery, or delivery services.
        The caller owns the transaction. Proof is a digest, never a password.
        """
        ...


def _valid_id(value):
    return isinstance(value, UUID) and value.int != 0


def _valid_digest(value):
    return (type(value) is str and len(value) == 64 and value != "0" * 64
            and all(c in "0123456789abcdef" for c in value))


async def check_locked(authority: Authority | None, operation: str, proof: bytes | None = None) -> None:
    """Check inside each reserve/verify/complete transaction. Never a reusable permit."""
    if authority is None or operation not in ("reserve", "verify", "complete"):
        raise EnrollmentBlocked()
    if operation == "reserve":
        if proof is not None:
            raise EnrollmentBlocked()
    elif type(proof) is not bytes or len(proof) != 32:
        raise EnrollmentBlocked()
    try:
        evidence = await authority.inspect_locked(operation, proof)
        binding = evidence.approved
        now = datetime.now(timezone.utc)
        if (type(evidence) is not Evidence or type(binding) is not Binding
                or type(evidence.observed) is not Binding or evidence.observed != binding
                or evidence.journal_state != "DEPLOYED"
                or type(binding.release_contract) is not str or not binding.release_contract.strip()
                or not _valid_digest(binding.hr_snapshot_sha256)
                or binding.provider != "local" or binding.role not in ACCOUNT_POLICY.administration
                or not all(_valid_id(x) for x in (
                    binding.company, binding.recipient, binding.hr_version, binding.designation,
                    binding.identity_policy, binding.delivery_policy, binding.recovery_policy,
                    binding.approval, binding.reviewer, binding.database))
                or binding.reviewer == binding.recipient
                or evidence.identified_recipient != binding.recipient
                or not _valid_digest(binding.manifest_sha256)
                or not _valid_digest(binding.receipt_sha256)
                or type(binding.minimum_length) is not int or not 1 <= binding.minimum_length <= 72
                or binding.expires <= now or type(evidence.principal_count) is not int):
            raise EnrollmentBlocked()
        if operation == "reserve":
            if (evidence.principal_count != 0 or evidence.pending_subject is not None
                    or evidence.proof_digest is not None
                    or evidence.issued_subject is not None or evidence.issued_for is not None
                    or evidence.valid_until is not None or evidence.unused is not False):
                raise EnrollmentBlocked()
        elif (evidence.principal_count != 1 or evidence.inactive_without_password is not True
              or not _valid_id(evidence.pending_subject)
              or evidence.pending_subject != evidence.issued_subject
              or type(evidence.proof_digest) is not bytes or not compare_digest(evidence.proof_digest, proof)
              or evidence.issued_for != binding or evidence.unused is not True
              or not now < evidence.valid_until <= binding.expires):
            raise EnrollmentBlocked()
    except Exception:
        raise EnrollmentBlocked() from None
