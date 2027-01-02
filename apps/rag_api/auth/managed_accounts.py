"""Explicitly composed LOCAL candidate. Do not install with legacy account operations."""
import asyncio
import json
import re
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from rag_shared.account_state import lock_accounts, try_lock_offboarding_user_xact, usable
from rag_shared.auth_context import unauthenticated
from rag_shared.errors import ApiError

from .account_policy import ACCOUNT_POLICY
from .enrollment_routes import PRIVATE, _fields, consumer
from .login import COOKIE, digest
from .reviewed_enrollment import EnrollmentBlocked, Profile, _audit, issue, require
from .routes import current_account, same_origin

BASE = "/api/v1/auth"
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
READ = re.compile(rf"(?:accounts(?:/candidates)?|applications|(?:accounts|applications)/{ID})")
WRITE = re.compile(rf"(?:applications|accounts/department-head|accounts/me/password|"
                   rf"applications/{ID}/(?:approve|reject|cancel)|accounts/{ID}/(?:lock|unlock|deactivate|activate|sync-role|revoke-sessions))")


def allowed(condition):
    if not condition:
        raise ApiError(403, "FORBIDDEN", "해당 작업의 권한을 확인하세요.")


def invalid():
    return ApiError(400, "INVALID_INPUT", "입력 항목을 확인하세요.")


async def fields(request, path):
    same_origin(request)
    allowed(request.headers.get("origin") == request.app.state.login_origin)
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise invalid()
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 4096:
            raise invalid()
        buf.extend(chunk)
    keys = {"password"}
    if path in ("applications", "accounts/department-head"):
        keys.add("recipient")
    if path == "accounts/me/password":
        keys.update(("new_password", "confirmation"))
    try:
        data = json.loads(buf.decode(), object_pairs_hook=_fields)
        if (type(data) is not dict or data.keys() != keys
                or any(type(v) is not str or not v.strip() or "\x00" in v
                       or len(v.encode()) > 72 for v in data.values())):
            raise ValueError
        if "recipient" in keys:
            data["recipient"] = UUID(data["recipient"])
        return data
    except (ValueError, RecursionError):
        raise invalid() from None


async def reconfirm(request, actor, password, conn):
    login = request.app.state.login_service
    session = request.cookies[COOKIE]
    uid = actor["user_id"]
    if actor["role"] in ACCOUNT_POLICY.administration:
        await login.reauthenticate(uid, session, password, request.client.host, role=actor["role"])
    else:
        identifier = await conn.fetchval("SELECT login_id FROM public.user_account WHERE user_id=$1", uid)
        require(identifier)
        await login.verify(identifier, password, request.client.host, reauth=(uid, digest(session)),
                           reauth_role=actor["role"])


async def pin(conn, request, actor):
    uid = actor["user_id"]
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"upmutok-login-user:{uid}")
    ok = await conn.fetchval(f"""
        SELECT true FROM public.user_account u JOIN public.department d USING(dept_code)
        WHERE u.user_id=$1 AND u.role=$2 AND u.dept_code=$3 AND {usable('u')}
          AND u.auth_provider='local' AND d.is_active FOR SHARE OF u,d
    """, uid, actor["role"], actor["dept_code"])
    live = await request.app.state.login_service.session(request.cookies[COOKIE], observe=True)
    if not ok or not live or live["user_id"] != uid:
        raise unauthenticated()


async def listing(c, ctl, actor, path, query):
    uid, admin = actor["user_id"], actor["role"] in ACCOUNT_POLICY.administration
    if path == "accounts/candidates":
        rows = await c.fetch("""
            SELECT h.recipient,h.name,h.department AS dept_code,h.role
            FROM upmutok_accounts.current_personnel h JOIN public.department d ON d.dept_code=h.department
            WHERE h.company=$1 AND h.active AND h.hire_date<=current_date AND d.is_active
              AND (($2 AND h.role='dept_manager' AND h.manager=$3) OR
                   (NOT $2 AND h.role IN ('employee','new_hire') AND h.manager=$3 AND h.department=$4))
              AND NOT EXISTS (SELECT FROM public.user_account u WHERE u.user_id=h.recipient
                              OR u.employee_no=h.employee OR lower(u.login_id)=h.login)
              AND NOT EXISTS (SELECT FROM upmutok_accounts.application a WHERE a.recipient=h.recipient
                              AND a.status IN ('pending','approved'))
            ORDER BY h.name,h.recipient LIMIT 100
        """, ctl.company, admin, uid, actor["dept_code"])
        return {"candidates": list(map(dict, rows))}
    kind, _, key = path.partition("/")
    target = UUID(key) if key else None
    if kind == "applications":
        rows = await c.fetch("""
            SELECT a.id,h.recipient,h.name,h.department AS dept_code,h.role,a.status,
                   ($1 AND a.requester<>$2 AND h.recipient<>$2 AND a.status='pending') AS can_approve,
                   (a.requester=$2 AND a.status='pending') AS can_cancel
            FROM upmutok_accounts.application a JOIN upmutok_accounts.current_personnel h USING(recipient)
            WHERE h.company=$3 AND ($1 OR (a.requester=$2 AND h.department=$4))
              AND ($5::uuid IS NULL OR a.id=$5) ORDER BY a.created_at DESC LIMIT 100
        """, admin, uid, ctl.company, actor["dept_code"], target)
    else:
        allowed(admin)
        rows = await c.fetch("""
            SELECT u.user_id,u.login_id,u.name,u.dept_code,u.role,h.position,
                   CASE WHEN l.user_id IS NOT NULL THEN 'locked' ELSE u.status END AS status
            FROM public.user_account u LEFT JOIN upmutok_accounts.account_lock l USING(user_id)
            LEFT JOIN upmutok_accounts.current_personnel h ON h.recipient=u.user_id AND h.company=$3
              AND h.login=u.login_id AND h.employee=u.employee_no AND h.department=u.dept_code
            WHERE u.auth_provider='local'
              AND ($1::uuid IS NULL OR u.user_id=$1)
              AND (strpos(lower(u.name),lower($2))>0 OR strpos(lower(u.login_id),lower($2))>0)
            ORDER BY u.name,u.user_id LIMIT 100
        """, target, query, ctl.company)
    if target:
        if not rows:
            raise ApiError(404, "NOT_FOUND", "대상을 찾을 수 없습니다.")
        return dict(rows[0])
    return {kind: list(map(dict, rows))}


async def submit(c, ctl, actor, recipient):
    uid = actor["user_id"]
    record = await c.fetchrow("""
        SELECT h.* FROM upmutok_accounts.current_personnel h JOIN public.department d ON d.dept_code=h.department
        WHERE recipient=$1 AND company=$2 AND h.active AND d.is_active AND hire_date<=current_date
          AND NOT EXISTS (SELECT FROM public.user_account u
                          WHERE u.user_id=recipient OR u.employee_no=h.employee OR lower(u.login_id)=h.login)
        FOR SHARE OF h,d
    """, recipient, ctl.company)
    allowed(record and record["role"] in ACCOUNT_POLICY.staff_targets
            and record["department"] == actor["dept_code"] and record["manager"] == uid and uid != recipient)
    profile = Profile(**{k: record[k] for k in Profile.__annotations__})
    key = await c.fetchval("""
        INSERT INTO upmutok_accounts.application(recipient,requester,snapshot)
        VALUES ($1,$2,$3) RETURNING id
    """, recipient, uid, profile.fingerprint())
    await _audit(c, None, key, "requested", uid)
    return {"id": key, "status": "pending"}


async def decide(c, actor, key, action, *, profile=None, grant=None):
    row = await c.fetchrow("""
        SELECT * FROM upmutok_accounts.application WHERE id=$1 AND status='pending' FOR UPDATE
    """, key)
    uid = actor["user_id"]
    require(row)
    allowed(uid != row["recipient"] and ((action == "cancel" and row["requester"] == uid)
            or (action != "cancel" and actor["role"] in ACCOUNT_POLICY.administration and row["requester"] != uid)))
    if action == "approve":
        # HR publishers lock the same pending application. Recheck under that
        # lock, after the preliminary lookup and before approving or issuing.
        require(await single_review(c, row["recipient"]) == grant["approval"])
        require(profile.role in ACCOUNT_POLICY.staff_targets and profile.recipient == row["recipient"]
                and row["snapshot"] == profile.fingerprint() and grant["requester"] == row["requester"]
                and grant["reviewer"] != uid)
    status = {"approve": "approved", "reject": "rejected", "cancel": "cancelled"}[action]
    await c.execute("UPDATE upmutok_accounts.application SET status=$2,approval=$3,decided_by=$4 WHERE id=$1",
                    key, status, grant["approval"] if grant else None, uid)
    await _audit(c, None, key, status, uid)
    return {"status": status}


async def single_review(c, recipient):
    grants = await c.fetch("""
        SELECT approval FROM upmutok_accounts.approved_enrollment
        WHERE target=$1 AND revoked_at IS NULL AND deadline>clock_timestamp() AND predecessor IS NULL
    """, recipient)
    require(len(grants) == 1)
    return grants[0]["approval"]


async def provision(c, ctl, request, actor, key=None, recipient=None):
    uid = actor["user_id"]
    if key:
        recipient = await c.fetchval("""
            SELECT recipient FROM upmutok_accounts.application WHERE id=$1 AND status='pending'
        """, key)
    require(recipient)
    approval = await single_review(c, recipient)

    async def authorize(conn, profile, grant, review):
        require(review.application_id == key)
        await pin(conn, request, actor)
        require(profile.recipient == recipient and uid not in (recipient, grant["reviewer"]))
        if key:
            await decide(conn, actor, key, "approve", profile=profile, grant=grant)
        else:
            require(profile.role in ACCOUNT_POLICY.submission and grant["requester"] == uid and profile.manager == uid)
            await _audit(conn, None, grant["approval"], "head_authorized", uid)

    await issue(c, ctl, approval, authorize=authorize)
    return {"status": "approved"}


class StaffProgression(BaseModel):
    """The only supported HR progression, independent of the acting administrator."""
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    current: Literal["new_hire"]
    approved: Literal["employee"]


async def approved_action(c, ctl, actor, target, action, locked):
    """No requested role or identity comes from the browser. Fail closed without HR."""
    outcome = "revoked"
    reference = None
    if action != "revoke-sessions":
        row = await c.fetchrow("""
            SELECT h.*,u.status AS account_status,u.role AS account_role
            FROM public.user_account u JOIN upmutok_accounts.current_personnel h ON h.recipient=u.user_id
            JOIN public.department d ON d.dept_code=h.department
            WHERE u.user_id=$1 AND h.company=$2 AND u.auth_provider='local'
              AND h.active AND h.hire_date<=current_date AND d.is_active AND u.password_hash IS NOT NULL
              AND h.department=u.dept_code AND h.employee=u.employee_no AND h.login=u.login_id AND h.name=u.name
              AND h.manager<>h.recipient AND EXISTS (
                SELECT FROM public.user_account m WHERE m.user_id=h.manager AND m.status='active'
                  AND m.role='dept_manager' AND m.dept_code=h.department AND m.auth_provider='local' FOR SHARE)
            FOR SHARE OF h,d
        """, target, ctl.company)
        require(row and not locked and row["role"] in ACCOUNT_POLICY.staff_targets)
        if action == "activate":
            require(row["account_status"] == "inactive" and row["account_role"] == row["role"])
            role = row["account_role"]
            outcome = "active"
        else:
            require(action == "sync-role" and row["account_status"] == "active")
            try:
                progression = StaffProgression(current=row["account_role"], approved=row["role"])
            except ValidationError:
                raise EnrollmentBlocked() from None
            role = progression.approved
            outcome = "updated"
        consume = getattr(ctl, "consume_change", None)
        require(callable(consume))
        profile = Profile(**{k: row[k] for k in Profile.__annotations__})
        reference = await consume(c, profile, action, actor["user_id"])
        require(isinstance(reference, UUID) and reference.int)
        await c.execute("UPDATE public.user_account SET role=$2,status='active' WHERE user_id=$1",
                        target, role)
    await c.execute("""
        UPDATE upmutok_auth.session SET revoked_at=clock_timestamp(),token_hash=NULL
        WHERE user_id=$1 AND revoked_at IS NULL AND token_hash IS NOT NULL
    """, target)
    await _audit(c, target, reference, action, actor["user_id"])
    return {"status": outcome}


async def transition(c, ctl, actor, target, action):
    allowed(actor["user_id"] != target)
    await lock_accounts(c)
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"upmutok-login-user:{target}")
    row = await c.fetchrow("""
        SELECT status FROM public.user_account WHERE user_id=$1 AND auth_provider='local' FOR UPDATE
    """, target)
    require(row)
    locked = await c.fetchval("SELECT true FROM upmutok_accounts.account_lock WHERE user_id=$1", target)
    if action in ("activate", "revoke-sessions", "sync-role"):
        return await approved_action(c, ctl, actor, target, action, locked)
    if action == "lock":
        require(row["status"] == "active" and not locked)
        await c.execute("INSERT INTO upmutok_accounts.account_lock(user_id,actor) VALUES($1,$2)",
                        target, actor["user_id"])
    else:
        require(locked or (action == "deactivate" and row["status"] == "active"))
        if action == "unlock":
            require(await try_lock_offboarding_user_xact(c, target))
            require(await c.fetchval("""
                SELECT true FROM upmutok_accounts.current_personnel h JOIN public.user_account u
                  ON u.user_id=h.recipient AND u.role=h.role AND u.dept_code=h.department
                JOIN public.department d ON d.dept_code=h.department
                WHERE h.recipient=$1 AND h.active AND h.company=$2 AND d.is_active AND u.status='inactive'
                  AND u.employee_no=h.employee AND u.login_id=h.login FOR SHARE OF h,d
            """, target, ctl.company))
        await c.execute("DELETE FROM upmutok_accounts.account_lock WHERE user_id=$1", target)
    status = "active" if action == "unlock" else "inactive"
    await c.execute("UPDATE public.user_account SET status=$2 WHERE user_id=$1", target, status)
    await _audit(c, target, None, action, actor["user_id"])
    return {"status": "locked" if action == "lock" else status}


async def operate(c, ctl, actor, request, path):
    admin = actor["role"] in ACCOUNT_POLICY.administration
    change = path == "accounts/me/password"
    allowed(change or actor["role"] in ACCOUNT_POLICY.managers)
    if request.method == "GET":
        query = request.query_params.get("query", "").strip()
        if len(query) > 64 or "\x00" in query:
            raise invalid()
        return await listing(c, ctl, actor, path, query)
    data = await fields(request, path)
    await reconfirm(request, actor, data["password"], c)
    if path == "accounts/department-head" or path.endswith("/approve"):
        allowed(admin)
        key = UUID(path.split("/")[1]) if path.endswith("/approve") else None
        return await provision(c, ctl, request, actor, key, data.get("recipient"))
    if change:
        import bcrypt
        new = data["new_password"]
        require(type(ctl.minimum_length) is int and 1 <= ctl.minimum_length <= len(new) and new == data["confirmation"] and new != data["password"])
        hashed = await asyncio.to_thread(bcrypt.hashpw, new.encode(), bcrypt.gensalt(rounds=12, prefix=b"2a"))
    async with c.transaction():
        await lock_accounts(c)
        await pin(c, request, actor)
        require(await ctl.authorized(c) is True)
        if change:
            await c.execute("UPDATE public.user_account SET password_hash=$2 WHERE user_id=$1",
                            actor["user_id"], hashed.decode("ascii"))
            await _audit(c, actor["user_id"], None, "password_changed", actor["user_id"])
            return {"status": "changed"}
        if path == "applications":
            allowed(actor["role"] in ACCOUNT_POLICY.submission)
            return await submit(c, ctl, actor, data["recipient"])
        kind, key, action = path.split("/")
        if kind == "applications":
            return await decide(c, actor, UUID(key), action)
        allowed(admin)
        return await transition(c, ctl, actor, UUID(key), action)


def install(app, pool, controls):
    """Explicit composition only. The trusted approval adapter is never supplied by HTTP."""
    if (not pool or not controls or getattr(app.state, "account_database_url", None)
            or getattr(app.state, "account_writes_enabled", False)
            or not getattr(app.state, "login_origin", "").startswith("https://")):
        raise RuntimeError("Reviewed LOCAL configuration required")
    app.state.managed_account_pool = pool
    app.include_router(consumer(pool, controls))
    router = APIRouter(prefix=BASE, include_in_schema=False)

    async def handle(request: Request):
        path = request.url.path[len(BASE) + 1:]
        if not (READ if request.method == "GET" else WRITE).fullmatch(path):
            raise ApiError(404, "NOT_FOUND", "경로를 확인하세요.")
        if request.headers.get("authorization"):
            raise ApiError(403, "FORBIDDEN", "웹 세션이 필요합니다.")
        try:
            actor = await current_account(request)
            if not actor:
                raise unauthenticated()
            async with pool.acquire() as c:
                if await controls.authorized(c) is not True:
                    raise ApiError(503, "AUTH_UNAVAILABLE", "승인 근거가 유효하지 않습니다.")
                result = await operate(c, controls, actor, request, path)
            status = 201 if request.method == "POST" and path in ("applications", "accounts/department-head") else 200
            return JSONResponse(jsonable_encoder(result), status_code=status, headers=PRIVATE)
        except ApiError:
            raise
        except (EnrollmentBlocked, asyncpg.IntegrityConstraintViolationError):
            raise ApiError(409, "ACCOUNT_CONFLICT", "인사 승인과 현재 계정 상태를 다시 확인하세요.") from None
        except Exception:
            raise ApiError(503, "AUTH_UNAVAILABLE", "계정 서비스를 확인할 수 없습니다.") from None

    for group in ("applications", "accounts"):
        for suffix in ("", "/{rest:path}"):
            router.add_api_route("/" + group + suffix, handle, methods=["GET", "POST"])
    app.include_router(router)
