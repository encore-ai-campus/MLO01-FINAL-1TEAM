"""PostgreSQL-backed LOCAL authentication for the v2.2 and v2.3 account schema."""
import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from ipaddress import ip_address
from math import ceil

from rag_api.audit import service as audit
from rag_shared.auth_context import LOCAL_SESSION_COOKIE as COOKIE
from rag_shared.errors import ApiError

PASSWORD_HASH = re.compile(r"\$2[aby]\$(?:0[4-9]|1[0-6])\$[./A-Za-z0-9]{53}")
# A fixed bcrypt salt and checksum for comparisons without a usable account row.
DUMMY_HASH = "$2a$12$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"
WINDOW = timedelta(minutes=15)
IDLE = timedelta(hours=1)
IP_WINDOW = timedelta(minutes=1)
IP_LIMIT = 60


def digest(token):
    return hashlib.sha256(token.encode()).digest()


def throttled(seconds):
    return ApiError(429, "AUTH_THROTTLED", "잠시 뒤 다시 시도해 주세요.",
                    extra={"retry_after": max(1, ceil(seconds))})


class LoginService:
    def __init__(self, pool, secret):
        self.pool = pool
        self.secret = secret

    async def count_ip(self, address):
        address = ip_address(address)
        address = getattr(address, "ipv4_mapped", None) or address
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.fetchval(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"upmutok-login-ip:{address}",
            )
            now = await conn.fetchval("SELECT clock_timestamp()")
            oldest, count = await conn.fetchrow(
                """SELECT min(created_at), count(*) FROM upmutok_auth.ip_limit
                   WHERE address = $1 AND is_allowed AND created_at > $2""", address, now - IP_WINDOW,
            )
            blocked_until = oldest + IP_WINDOW if count >= IP_LIMIT else None
            if blocked_until:
                await conn.execute(
                    """INSERT INTO upmutok_auth.ip_limit (address, created_at, is_allowed, expires_at)
                       VALUES ($1, $2, false, $3)
                       ON CONFLICT (address, expires_at) WHERE NOT is_allowed DO NOTHING""",
                    address, now, blocked_until,
                )
            else:
                await conn.execute(
                    """INSERT INTO upmutok_auth.ip_limit (address, created_at, is_allowed)
                       VALUES ($1, $2, true)""", address, now,
                )
        if blocked_until:
            raise throttled((blocked_until - now).total_seconds())

    async def verify(self, identifier, password, address, *, application=False, trace_id=None):
        await self.count_ip(address)
        login_id = identifier.strip().lower()
        key = hmac.digest(self.secret, login_id.encode(), "sha256")
        error = result = None
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.fetchval(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"upmutok-login-id:{key.hex()}",
            )
            now = await conn.fetchval("SELECT clock_timestamp()")
            failure = await conn.fetchrow(
                "SELECT * FROM upmutok_auth.failure_state WHERE identifier_key = $1", key,
            )
            locked = failure and failure["locked_until"]
            if locked and locked > now:
                raise throttled((locked - now).total_seconds())
            account = await conn.fetchrow(
                """SELECT user_id, status, password_hash, auth_provider
                   FROM public.user_account WHERE login_id = $1""", login_id,
            )
            stored = account and account["auth_provider"] == "local" and account["password_hash"]
            valid_hash = bool(stored and PASSWORD_HASH.fullmatch(stored))
            candidate = stored if valid_hash else DUMMY_HASH
            # PostgreSQL pgcrypto expects the 2a identifier for bcrypt.
            salt = "$2a$" + candidate[4:]
            calculated = await conn.fetchval("SELECT public.crypt($1, $2)", password, salt)
            matched = hmac.compare_digest(calculated, salt)
            if not (matched and valid_hash):
                current = failure and not locked and failure["window_started_at"] + WINDOW > now
                failures = failure["failed_count"] + 1 if current else 1
                first = failure["window_started_at"] if current else now
                locked_until = now + WINDOW if failures >= 5 else None
                await conn.execute(
                    """INSERT INTO upmutok_auth.failure_state (identifier_key, window_started_at, failed_count, locked_until)
                       VALUES ($1, $2, $3, $4)
                       ON CONFLICT (identifier_key) DO UPDATE SET window_started_at = EXCLUDED.window_started_at,
                         failed_count = EXCLUDED.failed_count, locked_until = EXCLUDED.locked_until""",
                    key, first, failures, locked_until,
                )
                await conn.execute(
                    """INSERT INTO upmutok_auth.login_failure
                         (identifier_key, created_at, request_kind, failed_count, window_started_at, locked_until)
                       VALUES ($1, $2, $3, $4, $5, $6)""",
                    key, now, "application_status" if application else "login", failures, first, locked_until,
                )
                error = (throttled(WINDOW.total_seconds()) if locked_until else
                         ApiError(401, "INVALID_CREDENTIALS", "아이디 또는 비밀번호를 확인해 주세요."))
            else:
                await conn.execute("DELETE FROM upmutok_auth.failure_state WHERE identifier_key = $1", key)
                status = account["status"]
                if status == "inactive" or (not application and status != "active"):
                    error = ApiError(403, "ACCOUNT_UNAVAILABLE", "이 계정은 현재 이용할 수 없습니다.")
                elif application:
                    result = {"status": status, "can_edit": status == "revision_requested"}
                else:
                    await conn.fetchval(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                        f"upmutok-login-user:{account['user_id']}",
                    )
                    eligible = await conn.fetchval(
                        """SELECT EXISTS (
                           SELECT FROM public.user_account WHERE user_id = $1 AND status = 'active'
                             AND auth_provider = 'local' AND password_hash = $2
                        )""", account["user_id"], stored,
                    )
                    if not eligible:
                        raise ApiError(403, "ACCOUNT_UNAVAILABLE", "이 계정은 현재 이용할 수 없습니다.")
                    token = secrets.token_urlsafe(32)
                    issued_at = await conn.fetchval("SELECT clock_timestamp()")
                    await conn.execute(
                        """UPDATE upmutok_auth.session SET token_hash = NULL,
                             revoked_at = CASE WHEN expires_at > $2 THEN $2 ELSE revoked_at END
                           WHERE user_id = $1 AND token_hash IS NOT NULL""",
                        account["user_id"], issued_at,
                    )
                    await conn.execute(
                        """INSERT INTO upmutok_auth.session
                             (user_id, token_hash, created_at, last_seen, expires_at)
                           VALUES ($1, $2, $3, $3, $4)""",
                        account["user_id"], digest(token), issued_at, issued_at + IDLE,
                    )
                    await audit.record_login(conn, account["user_id"], trace_id, address)
                    result = token
        if error:
            raise error
        return result

    async def session(self, token):
        if not token or len(token) != 43:
            return None
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """UPDATE upmutok_auth.session AS s
                   SET last_seen = greatest(s.last_seen, statement_timestamp()),
                       expires_at = greatest(s.last_seen, statement_timestamp()) + $2::interval
                   FROM public.user_account AS a
                   WHERE s.token_hash = $1 AND s.user_id = a.user_id AND s.revoked_at IS NULL
                     AND s.expires_at > clock_timestamp() AND a.status = 'active'
                     AND a.auth_provider = 'local'
                   RETURNING a.user_id, a.name, a.dept_code, a.extra_depts, a.role""", digest(token), IDLE,
            )

    async def logout(self, token):
        if token and len(token) == 43:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """UPDATE upmutok_auth.session SET token_hash = NULL,
                         revoked_at = CASE WHEN expires_at > statement_timestamp()
                                           THEN statement_timestamp() ELSE revoked_at END
                       WHERE token_hash = $1""", digest(token),
                )
