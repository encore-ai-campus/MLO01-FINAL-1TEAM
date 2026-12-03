"""Shared API admission, PostgreSQL publication and per-subject accounting."""
import asyncio
import hashlib
import hmac
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg
from fastapi import Request
from yaml import YAMLError

from rag_shared.auth_context import AuthContext
from rag_shared.current_version import KST
from rag_shared.errors import ApiError
from rag_shared.limit_settings import (
    DEFAULT_PATH, Feature, LimitSettings, RatePolicy, rate_key, read_settings, settings_path, startup_settings,
)

log = logging.getLogger(__name__)
ROUTES: dict[Feature, str] = {
    "search": "/api/v1/search/documents",
    "qa": "/api/v1/qa/answers",
    "document": "/api/v1/documents/{doc_id}",
    "upload": "/admin/v1/ingestion/uploads",
}
ROLES = {"EMPLOYEE": "employee", "NEW_HIRE": "employee", "DEPT_MANAGER": "manager", "ADMIN": "manager"}
PUBLIC_STATUS = {"PENDING": "pending", "REVISION_REQ": "pending", "REJECTED": "rejected"}
READ_POLICY = "SELECT version, digest, settings, key_fingerprint FROM api_rate.policy WHERE singleton"
LOCK_COUNTER = """
INSERT INTO api_rate.counter (subject_key) VALUES ($1)
ON CONFLICT (subject_key) DO UPDATE SET subject_key = EXCLUDED.subject_key RETURNING state
"""
WRITE_COUNTER = """
UPDATE api_rate.counter SET state = $2, last_seen = $3, retain_until = $4 WHERE subject_key = $1
"""


class PolicyUnavailable(RuntimeError):
    pass


class PolicyRejected(ValueError):
    pass


@dataclass(frozen=True)
class Subject:
    kind: str
    profile: str
    identifier: str


def user_profile(ctx: AuthContext) -> str | None:
    if not isinstance(ctx.user_id, UUID):
        return None
    return ROLES.get(ctx.role) if ctx.status == "ACTIVE" else PUBLIC_STATUS.get(ctx.status)


def identify(ctx: AuthContext, host: str | None) -> Subject:
    if ctx.principal_type == "user":
        if profile := user_profile(ctx):
            return Subject("user", profile, str(ctx.user_id))
    elif ctx.principal_type == "system":
        return Subject("system", "system", "mcp")
    elif ctx.principal_type == "anonymous" and host:
        try:
            address = ip_address(host)
            if isinstance(address, IPv6Address):
                if address.scope_id is not None:
                    raise ValueError("scoped address")
                address = address.ipv4_mapped or address
            return Subject("ip", "anonymous", address.compressed)
        except ValueError:
            pass
    raise PolicyUnavailable("invalid authentication context or unavailable client address")


def daily_end(now: datetime, policy: RatePolicy) -> datetime:
    zone = ZoneInfo(policy.timezone)
    local = now.astimezone(zone)
    reset = datetime.combine(local.date(), policy.reset_time, zone)
    if reset.timestamp() <= now.timestamp():
        reset = datetime.combine(local.date() + timedelta(days=1), policy.reset_time, zone)
    return reset


def deadline_window(data: dict, field: str, now: float, end: float) -> list:
    window = data.get(field)
    if window is None or window[0] <= now:
        window = data[field] = [end, 0]
    return window


@dataclass(frozen=True)
class Decision:
    retry_at: float | None = None
    retry_after: int | None = None
    daily_alert: bool = False
    repeated_alert: bool = False


def account(state: dict, feature: Feature, subject: Subject, policy: RatePolicy, now: datetime) -> Decision:
    """Mutate locked state. A live window keeps its original deadline and usage."""
    tick = now.timestamp()
    quota = policy.limits[subject.profile][feature]
    usage = state.setdefault("usage", {}).setdefault(feature, {})
    minute_end = (math.floor(tick / policy.minute_seconds) + 1) * policy.minute_seconds
    minute = deadline_window(usage, "minute", tick, minute_end)
    day = deadline_window(usage, "day", tick, daily_end(now, policy).timestamp())
    expired = [window[0] for window, limit in ((minute, quota.minute), (day, quota.day)) if window[1] >= limit]
    if not expired:
        minute[1] += 1
        day[1] += 1

    daily_alert = feature == "document" and day[1] >= quota.day and usage.get("day_alert_end") != day[0]
    if daily_alert:
        usage["day_alert_end"] = day[0]
    if not expired:
        return Decision(daily_alert=daily_alert)

    horizon = tick - policy.alert_window_seconds
    recent = [value for value in state.get("denials", []) if value >= horizon]
    recent.append(tick)
    state["denials"] = recent[-policy.alert_count:]
    repeated = len(recent) >= policy.alert_count and tick >= state.get("alert_after", 0)
    if repeated:
        state["alert_after"] = tick + policy.alert_cooldown_seconds
    retry_at = max(expired)
    return Decision(retry_at, math.ceil(retry_at - tick), daily_alert, repeated)


def retention_deadline(state: dict, policy: RatePolicy, now: datetime) -> datetime:
    deadlines = [now.timestamp(), state.get("alert_after", 0)]
    if denials := state.get("denials"):
        deadlines.append(denials[-1] + policy.alert_window_seconds)
    for usage in state["usage"].values():
        deadlines.extend((usage["minute"][0], usage["day"][0]))
    return datetime.fromtimestamp(max(deadlines), KST)


@lru_cache(maxsize=16)
def decode_policy(raw: str) -> RatePolicy:
    return RatePolicy.model_validate_json(raw)


def unavailable() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "호출 한도를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")


class RateLimiter:
    def __init__(self, pool, key: bytes | None, initial: RatePolicy):
        self.pool = pool
        self.key = key
        self.fingerprint = hashlib.sha256(key).hexdigest() if key else None
        self.timeout_ms = initial.timeout_ms

    def _check_key(self, row, enabled: bool) -> None:
        if enabled and (not self.key or row["key_fingerprint"] != self.fingerprint):
            raise PolicyUnavailable("rate-limit key fingerprint mismatch")

    async def publish(self, settings: LimitSettings) -> None:
        """Compare and publish atomically; a disabled policy retains the registered key."""
        policy = settings.rate
        digest = hashlib.sha256(json.dumps(settings.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        payload = policy.model_dump_json()
        async with asyncio.timeout(policy.timeout_ms / 1000):
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "INSERT INTO api_rate.policy (singleton,version,digest,settings) VALUES (true,$1,$2,$3)"
                    " ON CONFLICT (singleton) DO NOTHING", settings.version, digest, payload)
                row = await conn.fetchrow(READ_POLICY + " FOR UPDATE")
                if settings.version < row["version"] or (settings.version == row["version"] and digest != row["digest"]):
                    raise PolicyRejected("older policy or conflicting policy version")
                fingerprint = row["key_fingerprint"]
                if policy.enabled:
                    if not self.key or (fingerprint is not None and fingerprint != self.fingerprint):
                        raise PolicyUnavailable("rate-limit key fingerprint mismatch")
                    fingerprint = self.fingerprint
                if settings.version != row["version"] or fingerprint != row["key_fingerprint"]:
                    await conn.execute(
                        "UPDATE api_rate.policy SET version=$1,digest=$2,settings=$3,key_fingerprint=$4 WHERE singleton",
                        settings.version, digest, payload, fingerprint)
        self.timeout_ms = policy.timeout_ms

    async def _read(self, conn) -> tuple[RatePolicy, asyncpg.Record]:
        row = await conn.fetchrow(READ_POLICY)
        if row is None:
            raise PolicyUnavailable("rate-limit policy is missing")
        policy = decode_policy(row["settings"])
        return policy, row

    async def verify(self) -> RatePolicy:
        async with asyncio.timeout(self.timeout_ms / 1000):
            async with self.pool.acquire() as conn:
                policy, row = await self._read(conn)
                self._check_key(row, policy.enabled)
                self.timeout_ms = policy.timeout_ms
                return policy

    async def check_invalid_upload_context(self, ctx: AuthContext) -> None:
        if ctx.principal_type == "user" and user_profile(ctx) is None:
            policy = await self.verify()
            if policy.enabled and policy.features["upload"]:
                raise PolicyUnavailable("invalid authentication context")

    async def consume(self, feature: Feature, ctx: AuthContext, host: str | None) -> tuple[Decision, Subject | None]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with asyncio.timeout_at(started + self.timeout_ms / 1000) as budget:
            async with self.pool.acquire() as conn, conn.transaction():
                policy, row = await self._read(conn)
                self.timeout_ms = policy.timeout_ms
                budget.reschedule(started + policy.timeout_ms / 1000)
                if loop.time() >= budget.when():
                    raise TimeoutError("rate-limit budget elapsed")
                if not policy.enabled or not policy.features[feature]:
                    return Decision(), None
                self._check_key(row, True)
                subject = identify(ctx, host)
                if feature not in policy.limits[subject.profile]:
                    raise PolicyUnavailable("route admitted an unexpected subject")
                if subject.kind == "user" and any(entry.user_id == ctx.user_id for entry in policy.exemptions):
                    if policy.exempt(ctx.user_id, await conn.fetchval("SELECT clock_timestamp()")):
                        return Decision(), subject

                key = hmac.digest(self.key, f"{subject.kind}:{subject.identifier}".encode(), "sha256").hex()
                state = json.loads(await conn.fetchval(LOCK_COUNTER, key))
                now = await conn.fetchval("SELECT clock_timestamp()")  # after locking this subject
                decision = account(state, feature, subject, policy, now)
                await conn.execute(WRITE_COUNTER, key, json.dumps(state), now, retention_deadline(state, policy, now))
                return decision, subject


STORE_FAILURES = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, PolicyUnavailable, ValueError)
RELOAD_FAILURES = (*STORE_FAILURES, YAMLError)


async def create_limiter(pool, *, publisher: bool) -> RateLimiter | None:
    initial = startup_settings()
    path = settings_path()
    limiter = RateLimiter(pool, rate_key(), initial.rate)
    if path == DEFAULT_PATH and not initial.rate.enabled:
        async with asyncio.timeout(initial.rate.timeout_ms / 1000):
            table = await pool.fetchval("SELECT to_regclass('api_rate.policy')")
        if table is None:
            return None  # bundled disabled installation before the D1 migration
    if publisher:
        try:
            await limiter.publish(initial)
        except PolicyRejected:
            log.warning("호출 한도 설정 게시 거부", extra={"event": "rate_limit.reload_failed"})
    await limiter.verify()
    return limiter


async def watch_settings(limiter: RateLimiter, path: Path, initial: LimitSettings) -> None:
    previous = initial
    while True:
        await asyncio.sleep(previous.rate.reload_seconds)
        try:
            candidate = await asyncio.to_thread(read_settings, path)
            if candidate != previous:
                await limiter.publish(candidate)
                previous = candidate
        except RELOAD_FAILURES as exc:
            log.warning("호출 한도 설정 갱신 실패", extra={"event": "rate_limit.reload_failed", "code": type(exc).__name__})


async def check_upload_context(request: Request, ctx: AuthContext) -> None:
    if limiter := getattr(request.app.state, "rate_limiter", None):
        try:
            await limiter.check_invalid_upload_context(ctx)
        except STORE_FAILURES as exc:
            log.warning("업로드 인증 컨텍스트 확인 실패", extra={"event": "rate_limit.unavailable", "code": type(exc).__name__})
            raise unavailable() from None


async def enforce(request: Request, ctx: AuthContext, feature: Feature, trace_id: str) -> None:
    limiter = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        return
    host = request.client.host if request.client else None  # ASGI trusted proxy configuration resolves the peer
    fields = {"trace_id": trace_id, "api_path": ROUTES[feature]}
    try:
        decision, subject = await limiter.consume(feature, ctx, host)
    except STORE_FAILURES as exc:
        log.warning("호출 한도 확인 실패", extra={**fields, "event": "rate_limit.unavailable", "code": type(exc).__name__})
        raise unavailable() from None
    if subject is None:
        return

    fields["subject_kind"] = subject.kind
    if decision.daily_alert:
        log.warning("원문 보기 일일 한도 도달", extra={**fields, "event": "rate_limit.document_daily"})
    if decision.retry_after is not None:
        fields["reset_at"] = datetime.fromtimestamp(decision.retry_at, KST).isoformat()
        log.warning("호출 한도 초과", extra={**fields, "event": "rate_limit.blocked", "code": "RATE_LIMITED"})
        if decision.repeated_alert:
            log.warning("호출 한도 반복 초과", extra={**fields, "event": "rate_limit.repeated"})
        raise ApiError(429, "RATE_LIMITED", "호출 한도를 넘었습니다.", headers={"Retry-After": str(decision.retry_after)})
