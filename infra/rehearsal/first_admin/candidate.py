"""Disposable LOCAL first-administrator experiment. Never installed in APP or WEB."""
from dataclasses import dataclass, field
import hashlib
import secrets
import socket
import time
from uuid import UUID, uuid4

from rag_api.auth.login import digest


class Refused(Exception):
    """Fail closed. Never include credentials or account data in errors."""


async def check_lab(conn):
    # No production DB name, remote connection, role override or enable flag.
    if not __debug__ or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise Refused("Loopback-only fixture required")
    if not await conn.fetchval("""
        SELECT current_database() ~ '^local_init_lab_[0-9a-f]{32}$'
           AND inet_server_addr() = '127.0.0.1'::inet
           AND inet_client_addr() = '127.0.0.1'::inet
           AND current_setting('server_version_num')::int / 10000 = 17
           AND current_setting('cluster_name') = 'local-init-disposable'
           AND current_user = session_user
           AND to_regclass('upmutok_auth.session') IS NOT NULL
    """):
        raise Refused("Dedicated disposable cluster required")
    if not await conn.fetchval("""
        SELECT count(*)=17 AND max(version)='20261223_04'
           AND bool_and(result='success') AND bool_and(version <> '20261223_03')
        FROM db_release.migration_history
    """):
        raise Refused("Expected the LOCAL rehearsal ledger")


@dataclass(frozen=True)
class TestApproval:
    """Synthetic reviewer decision, never a production approval mechanism."""
    department: str
    reference: UUID
    role: str
    mode: str


async def department(conn, approval, requested):
    if (not isinstance(approval, TestApproval) or approval.mode != "local" or approval.role != "admin"
            or not isinstance(approval.reference, UUID) or not approval.reference.int
            or approval.department != requested or requested in ("PUBLIC", "ALL_EMP")
            or not await conn.fetchval("""
                SELECT is_active FROM public.department WHERE dept_code=$1 FOR SHARE
            """, requested)):
        raise Refused("Invalid scope")


async def audit(conn, target, ref, action, event, *, actor=None):
    # Bootstrap has no logged-in actor. Record the offline decision reference.
    await conn.execute("""
        INSERT INTO public.auth_audit_log(action,target_user_id,detail_json,actor_user_id)
        VALUES ($1,$2,jsonb_build_object('source','first_admin_lab',
                'event',$3::text,'approval',$4::uuid),$5)
    """, action, target, event, ref, actor)


@dataclass
class Enrollment:
    user: UUID
    approval: TestApproval
    expires: float
    _proof: bytes = field(repr=False)
    _remaining: int = field(default=3, repr=False)

    async def change_before_login(self, conn, temporary, replacement, *, confirm=None):
        if conn.is_in_transaction():
            raise Refused("Own transaction required")
        async with conn.transaction(isolation="read_committed"):
            await check_lab(conn)
            await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                               f"upmutok-login-user:{self.user}")
            await department(conn, self.approval, self.approval.department)
            await self.check_current(conn)
            if confirm is not None:
                await confirm()
            if time.monotonic() >= self.expires or self._remaining < 1:
                raise Refused("Expired or consumed")
            self._remaining -= 1
            if not secrets.compare_digest(hashlib.sha256(temporary.encode()).digest(), self._proof):
                raise Refused("Rejected one-time credential")
            if (not replacement.strip() or len(replacement) < 15 or len(replacement.encode()) > 72
                    or "\x00" in replacement or replacement == temporary):
                raise Refused("Choose a different password")
            recovery = await conn.fetchval("""
                SELECT EXISTS (SELECT FROM public.auth_audit_log WHERE target_user_id=$1
                    AND detail_json->>'source'='first_admin_lab' AND detail_json->>'event'='recover'
                    AND detail_json->>'approval'=($2::uuid)::text)
            """, self.user, self.approval.reference)
            # Only this issuance can transition the inactive, passwordless row.
            updated = await conn.fetchval("""
                UPDATE public.user_account a SET
                    password_hash=public.crypt($2,public.gen_salt('bf',12)),
                    role='admin', status='active', approved_at=CASE WHEN $5 THEN a.approved_at ELSE clock_timestamp() END
                WHERE a.user_id=$1 AND a.status='inactive' AND a.password_hash IS NULL
                  AND a.auth_provider='local' AND a.role=CASE WHEN $5 THEN 'admin' ELSE 'employee' END AND a.dept_code=$3
                  AND EXISTS (SELECT FROM public.auth_audit_log l WHERE l.target_user_id=a.user_id
                      AND l.action='signup' AND l.detail_json->>'source'='first_admin_lab'
                      AND l.detail_json->>'approval'=($4::uuid)::text)
                  AND NOT EXISTS (SELECT FROM public.auth_audit_log l WHERE l.target_user_id=a.user_id
                      AND l.action IN ('approve','deactivate','reactivate')
                      AND (l.detail_json->>'approval'=($4::uuid)::text OR
                           (NOT $5 AND (l.action <> 'deactivate' OR
                             l.detail_json->>'event' IS DISTINCT FROM 'delivery_failed'))))
                  AND ($5 OR NOT EXISTS (SELECT FROM public.user_account WHERE user_id<>$1))
                RETURNING user_id
            """, self.user, replacement, self.approval.department, self.approval.reference, recovery)
            if updated is None:
                raise Refused("Enrollment is no longer eligible")
            await audit(conn, self.user, self.approval.reference,
                        "reactivate" if recovery else "approve",
                        "credential_recovered" if recovery else "initial_password_changed")
            self._remaining = 0
            self._proof = b""

    async def check_current(self, conn):
        # A later reviewed reissue must also invalidate a retained older object.
        if await conn.fetchval("""
            SELECT EXISTS (SELECT FROM public.auth_audit_log WHERE target_user_id=$1
                AND detail_json->>'source'='first_admin_lab'
                AND detail_json->>'supersedes'=($2::uuid)::text)
        """, self.user, self.approval.reference):
            raise Refused("Superseded enrollment")


async def issue(conn, approval, requested, deliver, *, record=None):
    """Reserve one disabled synthetic identity and deliver only to a private test sink."""
    if conn.is_in_transaction():
        raise Refused("Own transaction required")
    uid = uuid4()
    login = "lab" + uid.hex[:18]
    async with conn.transaction(isolation="read_committed"):
        await check_lab(conn)
        await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
        if await conn.fetchval("""
            SELECT EXISTS (SELECT FROM public.user_account)
                OR EXISTS (SELECT FROM public.auth_audit_log WHERE detail_json->>'source'='first_admin_lab')
        """):
            raise Refused("Not an empty first installation")
        await department(conn, approval, requested)
        await conn.execute("""
            INSERT INTO public.user_account
                (user_id,login_id,email,name,auth_provider,status,dept_code,role)
            VALUES ($1,$2,$3,'Isolated fixture','local','inactive',$4,'employee')
        """, uid, login, login+"@example.invalid", requested)
        if record is None:
            await audit(conn, uid, approval.reference, "signup", "bootstrap_reserved")
        else:
            await record(conn, uid)
    return await _deliver(conn, uid, approval, deliver)


async def _deliver(conn, uid, approval, deliver):
    temporary = secrets.token_urlsafe(32)
    pending = Enrollment(uid, approval, time.monotonic()+600, hashlib.sha256(temporary.encode()).digest())
    try:
        deliver(temporary)
    except Exception:
        async with conn.transaction():
            await check_lab(conn)
            await audit(conn, uid, approval.reference, "deactivate", "delivery_failed")
        raise Refused("Delivery failed, manual review required") from None
    return pending


async def require_successor(conn, uid, token):
    # Validate a different administrator's own session without refreshing its idle timeout.
    if not isinstance(token, str) or len(token) != 43:
        raise Refused("An authenticated successor is required")
    actor = await conn.fetchval("""
        SELECT a.user_id
          FROM public.user_account a
          JOIN public.department d USING (dept_code)
          JOIN upmutok_auth.session s ON a.user_id=s.user_id
         WHERE a.user_id<>$1 AND a.role='admin' AND a.status='active'
           AND a.auth_provider='local' AND a.password_hash IS NOT NULL AND d.is_active
           AND s.token_hash=$2 AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp()
         FOR SHARE OF a,d,s
    """, uid, digest(token))
    if actor is None:
        raise Refused("Cannot remove the last active administrator")
    return actor


async def withdraw(conn, approval, uid, *, disable, successor_token=None):
    """Deprivilege the isolated first admin or deactivate it, keeping UUID and audit links."""
    if conn.is_in_transaction():
        raise Refused("Own transaction required")
    async with conn.transaction(isolation="read_committed"):
        await check_lab(conn)
        # Serialize changes with reservations and other withdrawals, then re-read state.
        await conn.execute("LOCK TABLE public.user_account IN SHARE ROW EXCLUSIVE MODE")
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"upmutok-login-user:{uid}")
        await department(conn, approval, approval.department)
        if not isinstance(disable, bool):
            raise Refused("Expected an explicit withdrawal mode")
        actor = await require_successor(conn, uid, successor_token)
        if await conn.fetchval("""
            SELECT EXISTS (SELECT FROM public.auth_audit_log
                           WHERE detail_json->>'source'='first_admin_lab'
                             AND detail_json->>'approval'=($1::uuid)::text)
        """, approval.reference):
            raise Refused("Approval already used")
        target = await conn.fetchval("""
            UPDATE public.user_account a SET role='employee',
                status=CASE WHEN $2 THEN 'inactive' ELSE status END,
                password_hash=CASE WHEN $2 THEN NULL ELSE password_hash END
            WHERE a.user_id=$1 AND a.auth_provider='local' AND a.status='active'
                AND ($2 OR a.role='admin') AND a.dept_code=$3
                AND EXISTS (SELECT FROM public.auth_audit_log WHERE target_user_id=a.user_id
                    AND action='approve' AND detail_json->>'source'='first_admin_lab'
                    AND detail_json->>'event'='initial_password_changed')
            RETURNING user_id
        """, uid, disable, approval.department)
        if target is None:
            raise Refused("Unexpected subject or state")
        # The existing DB trigger covers status and password changes, not role-only updates.
        await conn.execute("""
            UPDATE upmutok_auth.session SET token_hash=NULL,revoked_at=clock_timestamp()
            WHERE user_id=$1 AND token_hash IS NOT NULL
        """, uid)
        await audit(conn, uid, approval.reference, "deactivate" if disable else "role_dept_change",
                    "account_disabled" if disable else "admin_removed", actor=actor)
