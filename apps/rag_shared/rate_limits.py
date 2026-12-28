"""Shared API admission, PostgreSQL publication and per-subject accounting."""
import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from uuid import UUID

import asyncpg
from fastapi import Request

from rag_shared import metrics
from rag_shared.auth_context import AuthContext
from rag_shared.current_version import KST
from rag_shared.errors import ApiError
from rag_shared.rate_accounting import Decision, account, retention_deadline
from rag_shared.rate_settings import (
    Feature, RateSettings, RatePolicy, rate_key, read_settings, startup_settings,
)

log = logging.getLogger(__name__)
ROUTES: dict[Feature, str] = {
    "search": "/api/v1/search/documents",
    "archive": "/api/v1/search/archive",
    "feedback": "/api/v1/feedback",
    "qa": "/api/v1/qa/answers",
    "document": "/api/v1/documents/{doc_id}",
    "upload": "/admin/v1/ingestion/uploads",
}
ROLES = {"EMPLOYEE": "employee", "NEW_HIRE": "employee", "DEPT_MANAGER": "manager", "ADMIN": "manager", "COMPANY_ADMIN": "manager"}
COMPANY_ROLE = "employee"  # 회사가 만든 역할
PUBLIC_STATUS = {"PENDING": "pending", "REVISION_REQ": "pending", "REJECTED": "rejected"}
READ_POLICY = "SELECT version, digest, settings, key_fingerprint FROM api_rate.policy WHERE singleton"
LOCK_COUNTER = "SELECT state FROM api_rate.counter WHERE subject_key = $1 FOR UPDATE"
UPSERT_COUNTER = """
INSERT INTO api_rate.counter (subject_key) VALUES ($1)
ON CONFLICT (subject_key) DO UPDATE SET subject_key = EXCLUDED.subject_key RETURNING state
"""
WRITE_COUNTER = """
UPDATE api_rate.counter SET state = $2, last_seen = $3, retain_until = $4 WHERE subject_key = $1
"""
# 앱이 뜨지 않을 때 운영자가 보는 글. 하는 법은 api_limits.md
OFF = "한도 없이 띄우려면 APP 의 한도 파일(RAG_API_LIMITS_FILE)에 enabled: false 와 DB 의 판보다 높은 version 을 적습니다"
NO_TABLE = "호출 한도가 켜져 있는데 DB 에 api_rate 표가 없습니다. 증분 20261208_03 을 먼저 넣습니다. 한도 없이 띄우려면 이 앱의 한도 파일(RAG_API_LIMITS_FILE)에 enabled: false 를 적습니다"
NO_POLICY = "DB 에 게시된 호출 한도 정책이 없습니다. 정책은 APP(rag_api)이 게시하므로 APP 을 먼저 띄웁니다"
NO_KEY = (f"호출 한도가 켜져 있는데 RAG_RATE_LIMIT_KEY 가 없거나 꼴이 틀립니다. openssl rand -hex 32 로 만든 값 하나를 APP 과 PIPE 에"
          f" 똑같이 넣고 다시 띄웁니다. {OFF}")
OTHER_KEY = ("RAG_RATE_LIMIT_KEY 가 DB 에 등록된 열쇠와 다릅니다. APP 과 PIPE 의 값이 같은지 봅니다. 열쇠를 바꾼 것이면 api_limits.md 의"
             f" '열쇠 바꾸기'대로 합니다. {OFF}")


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
    if ctx.status != "ACTIVE":
        return PUBLIC_STATUS.get(ctx.status)
    return ROLES.get(ctx.role, COMPANY_ROLE) if isinstance(ctx.role, str) else None


def identify(ctx: AuthContext, host: str | None) -> Subject:
    if ctx.principal_type == "user":
        if profile := user_profile(ctx):
            return Subject("user", profile, str(ctx.user_id))
    elif ctx.principal_type == "system":
        return Subject("system", "system", "mcp")
    elif ctx.principal_type == "anonymous" and host:
        try:
            return Subject("ip", "anonymous", _client_address(host))
        except ValueError:
            pass
    raise PolicyUnavailable("invalid authentication context or unavailable client address")


def _client_address(host: str) -> str:
    """ValueError: 주소가 아니거나 범위(scope) 붙은 IPv6. IPv4 대응 IPv6 는 IPv4 로."""
    address = ip_address(host)
    if isinstance(address, IPv6Address):
        if address.scope_id is not None:
            raise ValueError("scoped address")
        address = address.ipv4_mapped or address
    return address.compressed


def _is_stale(version: int, digest: str, row) -> bool:
    """게시하려는 판이 저장된 판보다 낮거나, 같은 판인데 내용이 다름."""
    if version < row["version"]:
        return True
    return version == row["version"] and digest != row["digest"]


def _is_foreign(stored: str | None, fingerprint: str | None) -> bool:
    return stored is not None and stored != fingerprint


async def _is_exempt(conn, policy: RatePolicy, user_id) -> bool:
    exemption = next((entry for entry in policy.exemptions if entry.user_id == user_id), None)
    if exemption is None:
        return False
    now = await conn.fetchval("SELECT clock_timestamp()")
    return exemption.expires_at is None or exemption.expires_at > now


@lru_cache(maxsize=16)
def decode_policy(raw: str) -> RatePolicy:
    return RatePolicy.model_validate_json(raw)


def unavailable() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "호출 한도를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")


class RateLimiter:
    def __init__(self, pool, key: bytes | None, initial: RateSettings):
        self.pool = pool
        self.key = key
        self.fingerprint = hashlib.sha256(key).hexdigest() if key else None
        self.timeout_ms = initial.rate.timeout_ms
        self.policy_sync_timeout_ms = initial.policy_sync_timeout_ms
        self.reload_seconds = initial.rate.reload_seconds
        self._policy_version = 0

    def _observe(self, version: int, policy: RatePolicy) -> None:
        # An in-flight transaction may finish reading an older snapshot after a refresh.
        if version >= self._policy_version:
            self._policy_version = version
            self.timeout_ms = policy.timeout_ms
            self.reload_seconds = policy.reload_seconds

    def _check_key(self, row, enabled: bool) -> None:
        if not enabled:
            return
        if not self.key:
            raise PolicyUnavailable(NO_KEY)
        if row["key_fingerprint"] != self.fingerprint:
            raise PolicyUnavailable(OTHER_KEY)

    def _published_fingerprint(self, enabled: bool, stored: str | None) -> str | None:
        """켜진 정책은 이 키의 지문을 등록, 꺼진 정책은 등록된 지문을 그대로 둠."""
        if not enabled:
            return stored
        if not self.key:
            raise PolicyUnavailable(NO_KEY)
        if _is_foreign(stored, self.fingerprint):
            raise PolicyUnavailable(OTHER_KEY)
        return self.fingerprint

    async def publish(self, settings: RateSettings) -> None:
        """Compare and publish atomically; a disabled policy retains the registered key."""
        if settings.policy_sync_timeout_ms != self.policy_sync_timeout_ms:
            raise PolicyRejected("policy_sync_timeout_ms is fixed at startup")
        policy = settings.rate
        digest = hashlib.sha256(json.dumps(settings.publication_data(), sort_keys=True).encode()).hexdigest()
        payload = policy.model_dump_json()
        async with (asyncio.timeout(self.policy_sync_timeout_ms / 1000), self.pool.acquire() as conn,
                    conn.transaction()):
            await conn.execute(
                "INSERT INTO api_rate.policy (singleton,version,digest,settings) VALUES (true,$1,$2,$3)"
                " ON CONFLICT (singleton) DO NOTHING", settings.version, digest, payload)
            row = await conn.fetchrow(READ_POLICY + " FOR UPDATE")
            if _is_stale(settings.version, digest, row):
                raise PolicyRejected("older policy or conflicting policy version")
            fingerprint = self._published_fingerprint(policy.enabled, row["key_fingerprint"])
            if settings.version != row["version"] or fingerprint != row["key_fingerprint"]:
                await conn.execute(
                    "UPDATE api_rate.policy SET version=$1,digest=$2,settings=$3,key_fingerprint=$4 WHERE singleton",
                    settings.version, digest, payload, fingerprint)
        self._observe(settings.version, policy)

    async def _read(self, conn) -> tuple[RatePolicy, asyncpg.Record]:
        row = await conn.fetchrow(READ_POLICY)
        if row is None:
            raise PolicyUnavailable(NO_POLICY)
        policy = decode_policy(row["settings"])
        return policy, row

    async def verify(self) -> RatePolicy:
        async with asyncio.timeout(self.policy_sync_timeout_ms / 1000):
            async with self.pool.acquire() as conn:
                policy, row = await self._read(conn)
                self._check_key(row, policy.enabled)
        self._observe(row["version"], policy)
        return policy

    async def check_invalid_upload_context(self, ctx: AuthContext) -> None:
        if ctx.principal_type == "user" and user_profile(ctx) is None:
            policy = await self.verify()
            if policy.enabled and policy.features["upload"]:
                raise PolicyUnavailable("invalid authentication context")

    async def consume(self, feature: Feature, ctx: AuthContext, host: str | None) -> tuple[Decision, Subject | None]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with (asyncio.timeout_at(started + self.timeout_ms / 1000) as budget, self.pool.acquire() as conn,
                    conn.transaction()):
            policy, row = await self._read(conn)
            self._observe(row["version"], policy)
            budget.reschedule(started + policy.timeout_ms / 1000)
            if loop.time() >= budget.when():
                raise TimeoutError("rate-limit budget elapsed")
            if not policy.enabled:
                return Decision(), None
            if feature not in policy.features:
                raise PolicyUnavailable("rate-limit policy has no quota for this operation")
            if not policy.features[feature]:
                return Decision(), None
            self._check_key(row, True)
            subject = identify(ctx, host)
            if feature not in policy.limits[subject.profile]:
                raise PolicyUnavailable("route admitted an unexpected subject")
            if subject.kind == "user" and await _is_exempt(conn, policy, ctx.user_id):
                return Decision(), subject

            key = hmac.digest(self.key, f"{subject.kind}:{subject.identifier}".encode(), "sha256").hex()
            stored = await conn.fetchval(LOCK_COUNTER, key)
            if stored is None:
                stored = await conn.fetchval(UPSERT_COUNTER, key)
            state = json.loads(stored)
            now = await conn.fetchval("SELECT clock_timestamp()")  # after locking this subject
            decision = account(state, feature, subject.profile, policy, now)
            await conn.execute(WRITE_COUNTER, key, json.dumps(state), now, retention_deadline(state, policy, now))
            return decision, subject


STORE_FAILURES = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, PolicyUnavailable, ValueError)


def _startup_key() -> bytes | None:
    """꼴이 틀린 열쇠는 알리고 없는 것으로 봄: 한도가 켜져 있으면 뒤의 확인이 멈추고, 꺼져 있으면 앱은 뜸."""
    try:
        return rate_key()
    except ValueError as exc:
        log.error("%s", exc, extra={"event": "rate_limit.key_invalid"})
        return None


async def _has_table(pool, initial: RateSettings) -> bool:
    async with asyncio.timeout(initial.policy_sync_timeout_ms / 1000):
        if await pool.fetchval("SELECT to_regclass('api_rate.policy')") is not None:
            return True
    if initial.rate.enabled:
        raise PolicyUnavailable(NO_TABLE)
    log.warning("DB 에 api_rate 표가 없어 호출 한도 없이 뜸. 켜려면 증분 20261208_03 을 넣고 다시 띄움", extra={"event": "rate_limit.no_table"})
    return False


async def create_limiter(pool, *, publisher: bool) -> RateLimiter | None:
    """지금 듣는 정책은 파일이 아니라 DB 의 것. 켜져 있는데 셀 수 없으면 말없이 끄지 않고 할 일을 말하며 멈춤."""
    initial = startup_settings()
    limiter = RateLimiter(pool, _startup_key(), initial)
    if not await _has_table(pool, initial):
        return None
    if publisher:
        try:
            await limiter.publish(initial)
        except PolicyRejected:
            log.warning("호출 한도 설정 게시 거부", extra={"event": "rate_limit.reload_failed"})
    policy = await limiter.verify()
    if policy.enabled != initial.rate.enabled:
        log.warning("호출 한도의 파일(판 %d)과 DB(판 %d)가 다름. DB 의 것(%s)으로 돎. 파일의 것으로 하려면 APP 의 파일에 DB 보다 높은 version 을 적음",
                    initial.version, limiter._policy_version, "켜짐" if policy.enabled else "꺼짐", extra={"event": "rate_limit.not_applied"})
    return limiter


async def watch_policy(limiter: RateLimiter) -> None:
    """Refresh the admission budget independently of requests and never retry a charge."""
    while True:
        await asyncio.sleep(limiter.reload_seconds)
        try:
            await limiter.verify()
        except Exception as exc:  # 뜻밖의 예외에도 감시는 계속(재시작 전까지 갱신이 끊기지 않게). 취소는 그대로 전달
            log.warning("공용 호출 한도 설정 확인 실패",
                        extra={"event": "rate_limit.sync_failed", "code": type(exc).__name__})


async def _publish_if_changed(limiter: RateLimiter, path: Path, previous: RateSettings) -> RateSettings:
    """바뀐 설정 파일을 게시하고 새 기준을 돌려줌. 게시가 실패하면 예외(기준은 그대로)."""
    candidate = await asyncio.to_thread(read_settings, path)
    if candidate != previous:
        await limiter.publish(candidate)
        return candidate
    return previous


async def watch_settings(limiter: RateLimiter, path: Path, initial: RateSettings) -> None:
    previous = initial
    while True:
        await asyncio.sleep(previous.rate.reload_seconds)
        try:
            previous = await _publish_if_changed(limiter, path, previous)
        except Exception as exc:  # 뜻밖의 예외(깊은 YAML 의 RecursionError 등)에도 감시는 계속. 취소는 그대로 전달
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
        metrics.rate_limit_alert("document_daily")
    if decision.retry_after is not None:
        fields["reset_at"] = datetime.fromtimestamp(decision.retry_at, KST).isoformat()
        log.warning("호출 한도 초과", extra={**fields, "event": "rate_limit.blocked", "code": "RATE_LIMITED"})
        if decision.repeated_alert:
            log.warning("호출 한도 반복 초과", extra={**fields, "event": "rate_limit.repeated"})
            metrics.rate_limit_alert("repeated")
        raise ApiError(429, "RATE_LIMITED", "호출 한도를 넘었습니다.", headers={"Retry-After": str(decision.retry_after)})
