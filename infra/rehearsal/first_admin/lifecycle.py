"""Isolated lifecycle candidate. No HTTP endpoint, environment switch or production adapter."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID

from personnel import Directory, ReviewPacket, bind_profile, require_review
from candidate import (Refused, TestApproval, _deliver, check_lab, department, issue,
                       require_successor)


@dataclass(frozen=True)
class Decision:
    reference: UUID
    reviewer: UUID
    recipient: UUID
    operation: str
    department: str
    expires: datetime
    subject: UUID | None = None
    previous: UUID | None = None
    mode: str = "local"
    role: str = "admin"
    profile_ref: UUID | None = None


class Authority(Protocol):
    """Trusted approval lookup and independently authenticated recipient channel.

    Both calls must verify the upstream identity. A caller-supplied UUID is not proof.
    The adapter is intentionally absent from APP and WEB.
    """
    def verified(self, reference: UUID) -> Decision: ...
    def reviewed_packet(self, reference: UUID) -> ReviewPacket: ...
    def identify(self) -> UUID: ...
    def deliver_once(self, recipient: UUID, credential: str) -> None: ...


def validate(authority, ref, operation):
    try:
        decision = authority.verified(ref)
        if (isinstance(decision, Decision) and decision.reference == ref
                and decision.operation == operation and decision.mode == "local"
                and decision.expires > datetime.now(timezone.utc)
                and all(isinstance(i, UUID) and i.int for i in
                        (ref, decision.reviewer, decision.recipient))
                and decision.reviewer != decision.recipient
                and (operation in ("suspend", "transfer")
                     or authority.identify() == decision.recipient)):
            return decision
    except Exception:
        pass
    raise Refused("Decision or identity unavailable")


async def record(conn, uid, decision, actor=None):
    # Only opaque references. A superseded reference can never be used for a second branch.
    action = {"suspend": "deactivate", "transfer": "role_dept_change"}.get(decision.operation, "signup")
    await conn.execute("""
        INSERT INTO public.auth_audit_log(action,target_user_id,actor_user_id,detail_json)
        VALUES ($1,$2,$3,jsonb_build_object('source','first_admin_lab','event',$4::text,
            'approval',$5::uuid,'reviewer',$6::uuid,'recipient',$7::uuid,'supersedes',$8::uuid,
            'department',$9::text,'role',$10::text,'hr_snapshot',$11::uuid))
    """, action, uid, actor, decision.operation, decision.reference, decision.reviewer,
        decision.recipient, decision.previous, decision.department, decision.role, decision.profile_ref)


async def lock(conn, decision):
    await check_lab(conn)
    await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                       f"upmutok-login-user:{decision.subject}")
    if decision.expires <= datetime.now(timezone.utc) or await conn.fetchval("""
        SELECT EXISTS (SELECT FROM public.auth_audit_log WHERE detail_json->>'source'='first_admin_lab'
            AND (detail_json->>'approval'=($1::uuid)::text OR
                 detail_json->>'supersedes'=($2::uuid)::text))
    """, decision.reference, decision.previous):
        raise Refused("Expired or consumed decision")


def confirm_approval(authority, decision, packet):
    if validate(authority, decision.reference, decision.operation) != decision:
        raise Refused("Decision changed")
    if packet is not None and require_review(authority, decision.reference, packet.snapshot) != packet:
        raise Refused("Enrollment review changed")


class Supply:
    def __init__(self, authority: Authority, *, directory: Directory | None = None):
        self._directory = directory
        self._authority = authority
        self._pending = {}

    async def request(self, conn, ref, operation, *, successor=None):
        if operation not in ("reserve", "reissue", "suspend", "recover") or conn.is_in_transaction():
            raise Refused("Unsupported request")
        d = validate(self._authority, ref, operation)
        if d.role != "admin":
            raise Refused("Unexpected scope")
        # Older, profile-free fixtures may not continue a personnel-bound decision.
        if (d.profile_ref is None) != (self._directory is None):
            raise Refused("Missing profile or directory")
        profile = self._directory.resolve(d) if self._directory is not None else None
        # Never gate revocation on the availability of a credential delivery policy.
        packet = (require_review(self._authority, ref, profile)
                  if profile is not None and operation != "suspend" else None)
        approval = TestApproval(d.department, ref, d.role, d.mode)

        def deliver(value):
            # Re-check after commit. Delivery failure leaves a disabled reservation.
            confirm_approval(self._authority, d, packet)
            self._authority.deliver_once(d.recipient, value)

        if operation == "reserve":
            if d.subject is not None or d.previous is not None:
                raise Refused("Unexpected subject")

            async def register(tx, uid):
                if profile is not None:
                    await bind_profile(tx, uid, profile, reserve=True)
                confirm_approval(self._authority, d, packet)
                await record(tx, uid, d)

            pending = await issue(conn, approval, d.department, deliver, record=register)
        else:
            if not isinstance(d.subject, UUID) or not isinstance(d.previous, UUID):
                raise Refused("Missing binding")
            async with conn.transaction(isolation="read_committed"):
                await lock(conn, d)
                await department(conn, approval, d.department)
                if profile is not None:
                    await bind_profile(conn, d.subject, profile)
                prior = await conn.fetchval("""
                    SELECT detail_json->>'event' FROM public.auth_audit_log
                    WHERE target_user_id=$1 AND detail_json->>'source'='first_admin_lab'
                      AND detail_json->>'approval'=($2::uuid)::text
                      AND detail_json->>'recipient'=($3::uuid)::text
                      AND detail_json->>'department'=$4 AND detail_json->>'role'='admin'
                      AND (detail_json->>'hr_snapshot') IS NOT DISTINCT FROM ($5::uuid)::text
                """, d.subject, d.previous, d.recipient, d.department, d.profile_ref)
                permitted = {"reissue": ("reserve", "reissue"), "suspend": ("reserve", "reissue", "recover"),
                             "recover": ("suspend", "recover")}
                if prior not in permitted[operation]:
                    raise Refused("Stale or mismatched decision")
                actor = None
                if operation in ("suspend", "recover"):
                    actor = await require_successor(conn, d.subject, successor)
                if operation == "suspend":
                    changed = await conn.fetchval("""
                        UPDATE public.user_account SET status='inactive',password_hash=NULL
                        WHERE user_id=$1 AND role='admin' AND auth_provider='local'
                          AND status='active' AND dept_code=$2 RETURNING user_id
                    """, d.subject, d.department)
                    if not changed:
                        raise Refused("Cannot suspend")
                elif not await conn.fetchval("""
                    SELECT EXISTS (SELECT FROM public.user_account WHERE user_id=$1
                        AND auth_provider='local' AND dept_code=$2 AND status='inactive'
                        AND password_hash IS NULL AND role=$3)
                """, d.subject, d.department, "admin" if operation == "recover" else "employee"):
                    raise Refused("Not awaiting enrollment")
                confirm_approval(self._authority, d, packet)
                await record(conn, d.subject, d, actor)
            self._pending.pop(d.previous, None)
            if operation == "suspend":
                return d.subject
            pending = await _deliver(conn, d.subject, approval, deliver)
        self._pending[ref] = d, pending, packet
        return pending.user

    async def complete(self, conn, ref, credential, replacement):
        if ref not in self._pending:
            raise Refused("No outstanding enrollment")
        d, pending, packet = self._pending[ref]

        async def confirm():
            if self._directory is not None:
                await bind_profile(conn, pending.user, self._directory.resolve(d))
            confirm_approval(self._authority, d, packet)

        await pending.change_before_login(conn, credential, replacement, confirm=confirm)
        self._pending.pop(ref, None)


async def transfer(conn, authority, ref, successor):
    """Candidate policy for non-admin transfers. Never promotes to or removes admin."""
    d = validate(authority, ref, "transfer")
    if (not isinstance(d.subject, UUID) or d.recipient != d.subject or d.role not in ("employee", "dept_manager")
            or d.previous is not None or conn.is_in_transaction()):
        raise Refused("Unexpected transfer")
    async with conn.transaction(isolation="read_committed"):
        await lock(conn, d)
        actor = await require_successor(conn, d.subject, successor)
        if d.department in ("PUBLIC", "ALL_EMP") or not await conn.fetchval(
                "SELECT is_active FROM public.department WHERE dept_code=$1 FOR SHARE", d.department):
            raise Refused("Invalid department")
        if not await conn.fetchval("""
            UPDATE public.user_account SET dept_code=$2,role=$3,extra_depts='{}'
            WHERE user_id=$1 AND role IN ('employee','dept_manager') AND status='active'
              AND auth_provider='local' AND (dept_code IS DISTINCT FROM $2 OR role<>$3)
            RETURNING user_id
        """, d.subject, d.department, d.role):
            raise Refused("No eligible change")
        await conn.execute("""
            UPDATE upmutok_auth.session SET token_hash=NULL, revoked_at=clock_timestamp()
            WHERE user_id=$1 AND token_hash IS NOT NULL
        """, d.subject)
        if validate(authority, ref, "transfer") != d:
            raise Refused("Decision changed during transfer")
        await record(conn, d.subject, d, actor)
