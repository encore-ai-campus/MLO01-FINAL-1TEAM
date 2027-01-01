"""Unwired LOCAL service candidate. No public issuance endpoint or fallback issuer.

An independently maintained approval source and a receipt verifier are required.
The producer owns approved_enrollment and current_personnel. The application
must not have write access to either relation. One installation per company.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from typing import Protocol
from uuid import UUID

from rag_shared.account_state import lock_accounts
from rag_shared.audit import record
from .account_policy import ACCOUNT_POLICY
from .first_admin_gate import Binding, EnrollmentBlocked, Evidence, check_locked
from .login import digest

def require(condition):
    if not condition:
        raise EnrollmentBlocked()


@dataclass(frozen=True, repr=False)
class Profile:
    company: UUID
    recipient: UUID
    version: UUID
    login: str
    name: str
    employee: str
    department: str
    position: str
    manager: UUID | None
    hire_date: date
    role: str

    def fingerprint(self):
        raw = json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class Review:
    approved: Binding
    observed: Binding
    identified_recipient: UUID
    journal_state: str
    requester: UUID
    predecessor: UUID | None
    deadline: datetime
    department_owner: UUID | None
    hr_department: str
    application_id: UUID | None = None


def review_digest(review: Review) -> bytes:
    """Pin authorization terms at issue, including HR, recipient and DB receipt."""
    def encode(value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        return str(value)

    raw = json.dumps(asdict(review), sort_keys=True, separators=(",", ":"), default=encode)
    return hashlib.sha256(raw.encode("utf-8")).digest()


class Controls(Protocol):
    company: UUID
    hr_department: str
    minimum_length: int
    isolated: bool

    async def authorized(self, conn) -> bool:
        """Check DB identity, signed release, current approval and adapter readiness."""
        ...

    async def attest(self, conn, approval: UUID, operation: str) -> Review:
        """Independently verify signed DEPLOYED DB state, approval and recipient identity.

        Must reject unapproved release/role, identity or policy, stale ledger,
        recovery pending, unavailable rate limiter or unverified recipient.
        """
        ...

    async def deliver(self, recipient: UUID, approval: UUID, secret: str) -> None:
        """Deliver once to the verified recipient only. Never log or return the link."""
        ...


async def _audit(conn, uid, approval, event, actor=None):
    action = {
        "approved": "approve", "activated": "approve", "head_authorized": "approve",
        "rejected": "signup_reject", "lock": "deactivate", "deactivate": "deactivate",
        "unlock": "reactivate",
    }.get(event, "signup")
    await record(conn, action, actor, uid,
                 {"event": event, "approval": str(approval) if approval else None}, None)


async def _read(conn, approval, controls, operation):
    require(controls is not None and type(controls.isolated) is bool)
    if controls.isolated:
        require(await conn.fetchval("""
            SELECT current_setting('cluster_name')='local-init-disposable'
               AND current_database() ~ '^local_init_lab_[0-9a-f]{32}$'
               AND inet_server_addr() = '127.0.0.1'::inet
        """))
    else:
        require(await conn.fetchval("""
            SELECT current_user='rag_account_ops' AND current_setting('is_superuser')='off'
        """))
    row = await conn.fetchrow("""
        SELECT a.*, h.company,h.recipient,h.version,h.login,h.name,h.employee,h.department,
               h.position,h.manager,h.hire_date,h.role
        FROM upmutok_accounts.approved_enrollment a
        JOIN upmutok_accounts.current_personnel h ON h.recipient=a.target
        JOIN public.department d ON d.dept_code=h.department AND d.is_active
        WHERE a.approval=$1 AND a.revoked_at IS NULL AND a.expires>clock_timestamp()
          AND h.active AND h.hire_date<=current_date AND h.department NOT IN ('PUBLIC','ALL_EMP')
        FOR SHARE OF a,h,d
    """, approval)
    require(row and controls and row["company"] == controls.company and await controls.authorized(conn) is True)
    profile = Profile(**{field: row[field] for field in Profile.__annotations__})
    require(profile.role in ACCOUNT_POLICY.supported)
    require(re.fullmatch("[a-z0-9._-]{1,64}", profile.login))
    require(all(v and v.strip() == v and v.isprintable()
                for v in (profile.name, profile.employee, profile.position)))
    require(len(profile.name) <= 64 and len(profile.employee) <= 50)
    require(row["reviewer"] not in (profile.recipient, row["requester"]))
    require(row["requester"] != profile.recipient)
    require(row["hr_department"] and row["hr_department"] not in ("PUBLIC", "ALL_EMP"))
    require(row["hr_department"] == controls.hr_department)
    review = await controls.attest(conn, approval, operation)
    require(isinstance(review, Review) and review.journal_state == "DEPLOYED"
            and review.identified_recipient == profile.recipient and review.approved == review.observed
            and all(row[k] == getattr(review, k) for k in
                    ("requester", "predecessor", "deadline", "department_owner", "hr_department")))
    binding = review.approved
    require(isinstance(binding, Binding) and binding.provider == "local")
    require(binding == replace(binding, approval=approval, recipient=profile.recipient,
                               reviewer=row["reviewer"], company=profile.company,
                               hr_version=profile.version, hr_snapshot_sha256=profile.fingerprint(),
                               role=profile.role, expires=row["expires"]))
    require(binding.hr_snapshot_sha256 == row["snapshot"] and binding.expires > datetime.now(timezone.utc))
    require(type(binding.minimum_length) is int and 1 <= binding.minimum_length <= 72
            and binding.minimum_length == controls.minimum_length)
    require(all(isinstance(v, UUID) and v.int for v in (
        binding.company, binding.approval, binding.recipient, binding.reviewer, binding.hr_version,
        binding.designation, binding.identity_policy, binding.delivery_policy, binding.recovery_policy,
        binding.database, row["requester"])))
    require(binding.release_contract and all(re.fullmatch("[0-9a-f]{64}", v) and int(v, 16)
                                            for v in (binding.receipt_sha256, binding.manifest_sha256)))
    if profile.role in ACCOUNT_POLICY.managers:
        require(review.application_id is None)
    if profile.role not in ACCOUNT_POLICY.administration:
        require(profile.manager and profile.manager != profile.recipient)
        actor = await conn.fetchrow("""
            SELECT role,dept_code FROM public.user_account WHERE user_id=$1
            AND status='active' AND auth_provider='local' FOR SHARE
        """, row["requester"])
        require(actor)
        if profile.role in ACCOUNT_POLICY.submission:
            require(actor["role"] in ACCOUNT_POLICY.administration and row["department_owner"] == profile.recipient)
            require(not await conn.fetchval("""
                SELECT EXISTS(SELECT FROM public.user_account WHERE dept_code=$1
                AND role='dept_manager' AND status IN ('active','pending') AND user_id<>$2)
            """, profile.department, profile.recipient))
        else:
            require(actor["role"] in ACCOUNT_POLICY.submission and actor["dept_code"] == profile.department)
            require(row["department_owner"] == row["requester"] == profile.manager)
            require(await conn.fetchval("""
                SELECT EXISTS(SELECT FROM public.user_account u JOIN public.department d USING(dept_code)
                  WHERE u.user_id=$1 AND u.status='active' AND u.auth_provider='local'
                  AND u.role='dept_manager' AND u.dept_code=$2 AND d.is_active FOR SHARE OF u,d)
            """, row["reviewer"], row["hr_department"]))
        require(await conn.fetchval("SELECT EXISTS(SELECT FROM public.user_account WHERE user_id=$1 AND status='active')",
                                    profile.manager))
    return profile, review, row


class _Snapshot:
    def __init__(self, evidence):
        self.evidence = evidence

    async def inspect_locked(self, operation, proof):
        return self.evidence


async def _validate(conn, profile, review, operation, token=None):
    uid = profile.recipient
    if operation != "reserve":
        require(await conn.fetchval("""
            SELECT EXISTS(SELECT FROM public.user_account WHERE user_id=$1 AND login_id=$2 AND name=$3
              AND dept_code=$4 AND employee_no=$5 AND role=$6 AND auth_provider='local'
              AND status='pending' AND password_hash IS NULL AND approved_at IS NOT NULL)
        """, uid, profile.login, profile.name, profile.department, profile.employee, profile.role))
    if profile.role in ACCOUNT_POLICY.staff_targets:
        require(await conn.fetchval("""
            SELECT true FROM upmutok_accounts.application a
            JOIN public.user_account u ON u.user_id=a.decided_by
            WHERE a.id=$1 AND a.recipient=$2 AND a.snapshot=$3 AND a.requester=$4
              AND a.status='approved' AND u.role='admin' AND u.auth_provider='local'
              AND u.status='active' FOR SHARE OF a,u
        """, review.application_id, uid, profile.fingerprint(), review.requester))
    if profile.role in ACCOUNT_POLICY.administration:
        count = await conn.fetchval("SELECT count(*) FROM public.user_account")
        ev = Evidence(review.approved, review.observed, review.identified_recipient,
                      review.journal_state, count, None, False)
        if token is not None:
            ev = replace(ev, pending_subject=uid, inactive_without_password=True,
                         issued_for=review.approved, issued_subject=token["user_id"],
                         valid_until=token["expires_at"], proof_digest=token["token_hash"], unused=True)
        await check_locked(_Snapshot(ev), operation, token["token_hash"] if token else None)


async def revoke(conn, approval):
    """Invalidate a pending proof. Never deactivate an already active administrator."""
    async with conn.transaction():
        row = await conn.fetchrow("""
            UPDATE upmutok_accounts.password_setup_token SET revoked_at=clock_timestamp()
            WHERE token_id=$1 AND used_at IS NULL AND revoked_at IS NULL RETURNING user_id
        """, approval)
        if row:
            await _audit(conn, row["user_id"], approval, "enrollment_revoked")
        return bool(row)


async def bootstrap(conn, controls: Controls, approval: UUID):
    """Private first installation only. No local issuer or credential in the response."""
    await issue(conn, controls, approval, bootstrap_only=True)


async def issue(conn, controls: Controls, approval: UUID, *, authorize=None, bootstrap_only=False):
    """Private operator operation. Only the approved reference is supplied by the caller."""
    require(not conn.is_in_transaction() and controls is not None)
    secret = secrets.token_urlsafe(32)
    async with conn.transaction():
        await lock_accounts(conn)
        await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
        p, review, row = await _read(conn, approval, controls, "issue")
        if not row["predecessor"]:
            require((p.role in ACCOUNT_POLICY.administration and bootstrap_only) or (p.role not in ACCOUNT_POLICY.administration and authorize is not None))
        if bootstrap_only:
            require(p.role in ACCOUNT_POLICY.administration and not row["predecessor"])
        if p.role in ACCOUNT_POLICY.staff_targets:
            require(review.application_id)
            if row["predecessor"]:
                require(await conn.fetchval("""
                    SELECT true FROM upmutok_accounts.application a
                    JOIN upmutok_accounts.password_setup_token t ON t.user_id=a.recipient
                    WHERE a.id=$1 AND a.recipient=$2 AND a.status='approved'
                      AND a.snapshot=$3 AND t.token_id=$4 FOR SHARE OF a
                """, review.application_id, p.recipient, p.fingerprint(), row["predecessor"]))
        if authorize is not None:
            await authorize(conn, p, row, review)
        uid, prior = p.recipient, row["predecessor"]
        b = review.approved
        actor = None if p.role in ACCOUNT_POLICY.administration else row["requester"]
        if prior is None:
            await _validate(conn, p, review, "reserve")
            require(not await conn.fetchval("""
                SELECT EXISTS(SELECT FROM public.user_account WHERE employee_no=$1 OR lower(login_id)=$2)
            """, p.employee, p.login))
            final_actor = None
            if review.application_id:
                final_actor = await conn.fetchval("""
                    SELECT decided_by FROM upmutok_accounts.application
                    WHERE id=$1 AND approval=$2 AND status='approved'
                """, review.application_id, approval)
                require(final_actor and final_actor != row["reviewer"])
            await conn.execute("""
                INSERT INTO public.user_account(user_id,employee_no,login_id,name,dept_code,role,
                    status,auth_provider,approved_at,approved_by)
                VALUES($1,$2,$3,$4,$5,$6,'pending','local',clock_timestamp(),$7)
            """, uid, p.employee, p.login, p.name, p.department, p.role,
                final_actor)
        else:
            if p.role in ACCOUNT_POLICY.administration:
                require(await conn.fetchval("SELECT count(*) FROM public.user_account") == 1)
            require(await conn.fetchval("""
                SELECT EXISTS(SELECT FROM upmutok_accounts.password_setup_token t
                 WHERE t.token_id=$1 AND t.user_id=$2 AND t.used_at IS NULL
                   AND NOT EXISTS (SELECT FROM upmutok_accounts.approved_enrollment x
                       JOIN upmutok_accounts.password_setup_token y ON y.token_id=x.approval
                       WHERE x.predecessor=t.token_id))
            """, prior, uid))
            require(await conn.fetchval("""SELECT EXISTS(SELECT FROM public.user_account
                WHERE user_id=$1 AND status='pending' AND password_hash IS NULL
                AND role=$2 AND dept_code=$3 AND employee_no=$4 AND login_id=$5 AND name=$6)""",
                uid, p.role, p.department, p.employee, p.login, p.name))
            await revoke(conn, prior)
        # The approved expiry is an upper bound. The adapter specifies a stricter deadline.
        require(datetime.now(timezone.utc) < row["deadline"] <= b.expires)
        await conn.execute("""
            INSERT INTO upmutok_accounts.password_setup_token
               (token_id,user_id,issued_by,token_hash,created_at,expires_at,review_digest)
            VALUES ($1,$2,$3,$4,clock_timestamp(),$5,$6)
        """, approval, uid, actor, digest(secret), row["deadline"], review_digest(review))
        await _audit(conn, uid, approval, "reissued" if prior else "reserved", actor)
    try:
        async with conn.transaction():
            await _live(conn, controls, digest(secret), "verify")
        await controls.deliver(uid, approval, secret)
        async with conn.transaction():
            await _audit(conn, uid, approval, "delivery_acknowledged", actor)
    except Exception:
        await revoke(conn, approval)
        raise EnrollmentBlocked() from None


async def _live(conn, controls, proof, operation):
    table = "upmutok_accounts.password_setup_token"
    uid = await conn.fetchval(f"SELECT user_id FROM {table} WHERE token_hash=$1", proof)
    require(uid)
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"upmutok-login-user:{uid}")
    await conn.fetchval("SELECT user_id FROM public.user_account WHERE user_id=$1 FOR UPDATE", uid)
    token = await conn.fetchrow(f"""SELECT * FROM {table} WHERE token_hash=$1 AND user_id=$2
        AND used_at IS NULL AND revoked_at IS NULL AND expires_at>clock_timestamp() FOR UPDATE""", proof, uid)
    require(token)
    p, review, row = await _read(conn, token["token_id"], controls, operation)
    b = review.approved
    require(token["review_digest"] == review_digest(review))
    require(p.recipient == uid and token["expires_at"] == row["deadline"] <= b.expires)
    await _validate(conn, p, review, operation, token)
    return p, b


async def consume(conn, controls: Controls, secret, *, password=None, confirmation=None):
    """The caller enforces same-origin, request limits, and no-store. No login is granted."""
    require(not conn.is_in_transaction() and type(secret) is str and re.fullmatch("[A-Za-z0-9_-]{43}", secret))
    action = "verify" if password is None else "complete"
    proof = digest(secret)
    async with conn.transaction():
        p, b = await _live(conn, controls, proof, action)
        if action == "verify":
            return {"status": "valid", "login_id": p.login, "min_length": b.minimum_length}
        require(type(password) is str and password == confirmation and password != secret and password.strip()
                and "\x00" not in password and len(password) >= b.minimum_length
                and len(password.encode("utf-8")) <= 72)
    # Hash outside DB locks. Revalidate everything after the expensive operation.
    import asyncio
    import bcrypt
    verifier = await asyncio.to_thread(bcrypt.hashpw, password.encode(), bcrypt.gensalt(rounds=12, prefix=b"2a"))
    async with conn.transaction():
        require(await _live(conn, controls, proof, action) == (p, b))
        require(await conn.fetchval("""
            UPDATE upmutok_accounts.password_setup_token SET used_at=clock_timestamp()
            WHERE token_hash=$1 AND used_at IS NULL AND revoked_at IS NULL
              AND expires_at>clock_timestamp() RETURNING true
        """, proof))
        require(await conn.fetchval("""
            UPDATE public.user_account SET password_hash=$2,status='active'
            WHERE user_id=$1 AND status='pending' AND password_hash IS NULL RETURNING true
        """, p.recipient, verifier.decode("ascii")))
        await _audit(conn, p.recipient, b.approval, "activated")
    return {"status": "completed"}
