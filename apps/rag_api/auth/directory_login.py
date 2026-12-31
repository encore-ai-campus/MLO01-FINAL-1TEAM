"""Opt-in single-target AD pilot. No directory write or LOCAL authentication."""
import asyncio
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Callable
from uuid import UUID

from rag_api.audit import service as audit
from rag_shared.errors import ApiError
from .login import LoginService, digest


def unavailable():
    return ApiError(503, "AUTH_UNAVAILABLE", "인증 서비스를 확인할 수 없습니다.")


def denied(status=403):
    if status == 401:
        return ApiError(401, "INVALID_CREDENTIALS", "로그인 정보를 확인하세요.")
    return ApiError(403, "ACCOUNT_UNAVAILABLE", "이 계정은 현재 이용할 수 없습니다.")


@dataclass(frozen=True, repr=False)
class DirectoryPilot:
    target: object
    endpoint: object
    load_snapshot: Callable
    personnel_version: UUID
    decision_version: int
    security_epoch: int
    role: str
    extra_depts: tuple[str, ...] = field(default_factory=tuple)

    def snapshot(self):
        t = self.target
        company = t.scope.policy
        current = self.load_snapshot(company.key, t.user)
        today = (datetime.now(UTC) + timedelta(hours=9)).date()
        if (company.mode != "ad" or company.pilot is not True or not current
                or current.ready is not True or current.active is not True or current.approved is not True
                or current.mapped_guid != t.guid or current.decision.version != self.decision_version
                or type(current.epoch) is not int or current.epoch != self.security_epoch or current.epoch < 0
                or current.starts > today or (current.ends is not None and current.ends <= today)):
            raise denied()
        t.check(current.decision)
        return current, today

    def bind(self, password):
        from ad_worker.ad_login import authenticate
        snapshot, today = self.snapshot()
        result = authenticate(self.target, self.endpoint, self.load_snapshot, self.target.login, password, today)
        if result.status in (401, 403):
            raise denied(result.status)
        if (result.status != 200 or result.gate != "continue_existing_auth_context"
                or type(result.security_epoch) is not int or result.security_epoch != snapshot.epoch):
            raise unavailable()
        return snapshot


class DirectoryLogin(LoginService):
    def __init__(self, *args, directory, **kwargs):
        super().__init__(*args, **kwargs)
        self.directory = directory

    async def reauthenticate(self, *args, **kwargs):
        # LOCAL pack reauthentication must never be used by this provider.
        raise denied()

    async def _current(self, c):
        p = self.directory
        t = p.target
        await c.fetchval("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"upmutok-login-user:{t.user}")
        row = await c.fetchrow("""
            SELECT u.user_id,u.name,u.dept_code,u.extra_depts,u.role
            FROM public.user_account u
            JOIN upmutok_accounts.current_personnel h ON h.recipient=u.user_id
            JOIN public.department d ON d.dept_code=u.dept_code
            WHERE u.user_id=$1 AND h.company=$2 AND h.version=$3 AND h.active AND d.is_active
              AND u.auth_provider='ad' AND u.status='active' AND u.external_ad_id::text=$4
              AND u.login_id=h.login AND h.login=$5 AND h.employee=u.employee_no AND h.employee=$6
              AND h.department=u.dept_code AND h.department=$7 AND h.role=u.role AND h.role=$8
              AND h.hire_date <= (clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date
              AND NOT EXISTS(SELECT FROM upmutok_accounts.account_lock WHERE user_id=u.user_id)
              AND NOT EXISTS(SELECT FROM upmutok_accounts.hire r WHERE r.recipient=u.user_id
                  AND (r.provider<>'ad' OR r.ad_result<>'created' OR r.personnel_version<>h.version))
            FOR SHARE OF u,h,d
        """, t.user, t.scope.policy.key, p.personnel_version, str(t.guid), t.login, t.employee, t.department, p.role)
        if not row or tuple(row["extra_depts"] or ()) != p.extra_depts:
            raise denied()
        return row

    def _session_key(self, token):
        p = self.directory
        context = (p.target.scope.policy.key, p.target.user, p.target.guid,
                   p.personnel_version, p.decision_version, p.security_epoch)
        return hmac.digest(self.secret, b"ad-v1:" + repr(context).encode() + digest(token), "sha256")

    async def verify(self, identifier, password, address, *, application=False, trace_id=None, **options):
        if application or options:
            raise denied()
        try:
            await self.count_ip(address)
            t = self.directory.target
            if identifier.strip().lower() != t.login or not password or "\x00" in password:
                raise denied(401)
            async with self.pool.acquire() as c, c.transaction():
                await self._current(c)
            checked = await asyncio.to_thread(self.directory.bind, password)
            async with self.pool.acquire() as c, c.transaction():
                await self._current(c)
                if (await asyncio.to_thread(self.directory.snapshot))[0] != checked:
                    raise denied()
                token = secrets.token_urlsafe(32)
                now = await c.fetchval("SELECT clock_timestamp()")
                await c.execute("""
                    UPDATE upmutok_auth.session SET token_hash=NULL,
                        revoked_at=CASE WHEN expires_at>$2 THEN $2 ELSE revoked_at END
                    WHERE user_id=$1 AND token_hash IS NOT NULL
                """, t.user, now)
                await c.execute("""
                    INSERT INTO upmutok_auth.session(user_id,token_hash,created_at,last_seen,expires_at)
                    VALUES ($1,$2,$3,$3,$4)
                """, t.user, self._session_key(token), now, now+self.session_idle)
                await audit.record_login(c, t.user, trace_id, address)
            return token
        except ApiError:
            raise
        except Exception:
            raise unavailable() from None

    async def session(self, token, *, observe=False):
        if not token or len(token) != 43:
            return None
        try:
            async with self.pool.acquire() as c, c.transaction():
                uid = self.directory.target.user
                key = self._session_key(token)
                if not await c.fetchval("SELECT 1 FROM upmutok_auth.session WHERE user_id=$1 AND token_hash=$2",
                                        uid, key):
                    return None
                row = await self._current(c)
                await asyncio.to_thread(self.directory.snapshot)
                if observe:
                    ms = await c.fetchval("""
                        SELECT greatest(1,ceil(extract(epoch FROM expires_at-clock_timestamp())*1000))::bigint
                        FROM upmutok_auth.session WHERE user_id=$1 AND token_hash=$2 AND revoked_at IS NULL
                        AND expires_at>clock_timestamp()
                    """, uid, key)
                    return dict(row, session_remaining_ms=ms) if ms else None
                renewed = await c.fetchval("""
                    UPDATE upmutok_auth.session SET last_seen=greatest(last_seen,statement_timestamp()),
                        expires_at=greatest(last_seen,statement_timestamp())+$3::interval
                    WHERE user_id=$1 AND token_hash=$2 AND revoked_at IS NULL AND expires_at>clock_timestamp()
                    RETURNING true
                """, uid, key, self.session_idle)
                return row if renewed else None
        except ApiError as exc:
            if exc.http_status == 403:
                await self.logout(token)
                return None
            raise
        except Exception:
            raise unavailable() from None

    async def logout(self, token):
        if token and len(token) == 43:
            await self.pool.execute("""
                UPDATE upmutok_auth.session SET token_hash=NULL,
                    revoked_at=CASE WHEN expires_at>statement_timestamp() THEN statement_timestamp() ELSE revoked_at END
                WHERE user_id=$1 AND token_hash=$2
            """, self.directory.target.user, self._session_key(token))
