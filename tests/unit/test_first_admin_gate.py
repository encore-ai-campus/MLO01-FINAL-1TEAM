"""Unregistered bootstrap adapter. Test records cannot authorize any real operation."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from unittest import IsolatedAsyncioTestCase
from uuid import uuid4

from rag_api.auth.first_admin_gate import Binding, EnrollmentBlocked, Evidence, check_locked


class Source:
    def __init__(self):
        self.proof = sha256(uuid4().bytes).digest()
        self.now = datetime.now(timezone.utc)
        self.binding = Binding(
            company=uuid4(), recipient=uuid4(), hr_version=uuid4(), designation=uuid4(),
            hr_snapshot_sha256=sha256(uuid4().bytes).hexdigest(), release_contract="synthetic-release",
            identity_policy=uuid4(), delivery_policy=uuid4(), recovery_policy=uuid4(),
            approval=uuid4(), reviewer=uuid4(), database=uuid4(), manifest_sha256=sha256(uuid4().bytes).hexdigest(),
            receipt_sha256=sha256(uuid4().bytes).hexdigest(), provider="local", role="admin",
            minimum_length=15, expires=self.now + timedelta(minutes=5),
        )
        self.empty = Evidence(self.binding, self.binding, self.binding.recipient, "DEPLOYED", 0, None, False)
        subject = uuid4()
        self.current = replace(self.empty, principal_count=1, pending_subject=subject,
                               inactive_without_password=True, issued_for=self.binding,
                               issued_subject=subject, proof_digest=self.proof,
                               valid_until=self.now + timedelta(minutes=2), unused=True)

    async def inspect_locked(self, operation, proof):
        if operation != "reserve" and proof != self.proof:
            raise PermissionError
        return self.current


class TestFirstAdminGate(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.source = Source()
        self.proof = self.source.proof

    async def test_no_adapter_or_outage(self):
        for source in (None, object()):
            with self.assertRaises(EnrollmentBlocked):
                await check_locked(source, "reserve")
        for wrong in (None, b"", self.proof[::-1]):
            with self.assertRaises(EnrollmentBlocked):
                await check_locked(self.source, "verify", wrong)

    async def test_empty_only(self):
        with self.assertRaises(EnrollmentBlocked):
            await check_locked(self.source, "reserve")
        self.source.current = self.source.empty
        await check_locked(self.source, "reserve")
        for fields in (dict(principal_count=1), dict(principal_count=False), dict(issued_subject=uuid4())):
            self.source.current = replace(self.source.empty, **fields)
            with self.assertRaises(EnrollmentBlocked):
                await check_locked(self.source, "reserve")

    async def test_missing_evidence_even_when_sources_agree(self):
        e = self.source.empty
        for field in vars(e.approved):
            with self.subTest(field=field):
                bad = replace(e.approved, **{field: None})
                self.source.current = replace(e, approved=bad, observed=bad)
                with self.assertRaises(EnrollmentBlocked):
                    await check_locked(self.source, "reserve")
        for edits in (dict(reviewer=e.approved.recipient), dict(role="employee"), dict(provider="ad"),
                      dict(receipt_sha256="0"*64), dict(expires=self.source.now), dict(minimum_length=True)):
            bad = replace(e.approved, **edits)
            self.source.current = replace(e, approved=bad, observed=bad)
            with self.assertRaises(EnrollmentBlocked):
                await check_locked(self.source, "reserve")

    async def test_verify_confers_no_authority(self):
        e = self.source.current
        await check_locked(self.source, "verify", self.proof)
        await check_locked(self.source, "complete", self.proof)
        for changes in (dict(journal_state="VERIFYING"), dict(proof_digest=self.proof[::-1]),
                        dict(unused=False), dict(pending_subject=uuid4()), dict(inactive_without_password=False),
                        dict(identified_recipient=uuid4()), dict(principal_count=2), dict(valid_until=self.source.now),
                        dict(valid_until=e.approved.expires + timedelta(seconds=1)), dict(issued_for=None)):
            self.source.current = replace(e, **changes)
            with self.assertRaises(EnrollmentBlocked):
                await check_locked(self.source, "complete", self.proof)
        for field in ("hr_version", "hr_snapshot_sha256", "release_contract", "designation", "company", "approval", "database", "identity_policy",
                      "delivery_policy", "recovery_policy", "manifest_sha256", "receipt_sha256"):
            with self.subTest(field=field):
                changed = replace(e.approved, **{field: sha256(uuid4().bytes).hexdigest()
                                                 if field.endswith("sha256") else uuid4()})
                for mutation in (dict(observed=changed), dict(approved=changed, observed=changed)):
                    self.source.current = replace(e, **mutation)
                    with self.assertRaises(EnrollmentBlocked):
                        await check_locked(self.source, "complete", self.proof)
