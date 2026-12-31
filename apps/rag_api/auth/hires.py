"""Opt-in direct hire of ordinary staff. No HTTP input selects tenant or provider."""
import asyncio
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import re
import secrets
from typing import Callable
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from rag_shared.auth_context import unauthenticated
from rag_shared.errors import ApiError

from .account_policy import ACCOUNT_POLICY
from .enrollment_routes import PRIVATE, _fields
from .login import digest
from .managed_accounts import BASE, ID, allowed, invalid, pin, reconfirm
from .reviewed_enrollment import EnrollmentBlocked, _audit, require
from .routes import current_account, same_origin


@dataclass(frozen=True)
class Site:
    company_name: str
    candidates: Callable  # ad_worker.login_id.candidates, injected by the composition root
    reserved: frozenset[str]
    provider: str = "local"


def conflict(code="MANAGER_REVIEW_REQUIRED"):
    return ApiError(409, code, "등록 정보와 현재 조직 상태를 확인하세요.")


async def body(request, path):
    same_origin(request)
    allowed(request.headers.get("origin") == request.app.state.login_origin)
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise invalid()
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 4096:
            raise invalid()
        buf.extend(chunk)
    try:
        fields = json.loads(buf.decode(), object_pairs_hook=_fields)
        if type(fields) is not dict or any(
            type(v) is not str or len(v.encode()) > 256 or not v.isprintable()
            for v in fields.values()
        ):
            raise ValueError
        if path.startswith("notifications/"):
            if fields:
                raise ValueError
            return fields
        if path == "hires/preview":
            if fields.keys() != {"last_name", "first_name"}:
                raise ValueError
            return fields
        required = {"organization_version", "request_id", "name", "last_name", "first_name", "employee_no",
                    "position", "job_title", "hire_date", "role", "password"}
        if (not required <= fields.keys() or fields.keys() - required - {"email"}
                or any(not fields[k].strip() for k in required)
                or any(v != v.strip() for k, v in fields.items() if k != "password")
                or len(fields["password"].encode()) > 72
                or fields["role"] not in ACCOUNT_POLICY.staff_targets
                or not re.fullmatch("[가-힣]{2,40}", fields["name"])
                or not re.fullmatch("[a-zA-Z0-9_-]{1,32}", fields["employee_no"])
                or any(not re.fullmatch("[가-힣A-Za-z0-9 .()_-]{1,40}", fields[k])
                       for k in ("position", "job_title"))
                or fields.get("email") and not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", fields["email"])):
            raise ValueError
        if date.fromisoformat(fields["hire_date"]).isoformat() != fields["hire_date"]:
            raise ValueError
        fields["request_id"] = str(UUID(fields["request_id"]))
        return fields
    except (ValueError, RecursionError):
        raise invalid() from None


async def manager(c, ctl, site, actor):
    allowed(actor["role"] in ACCOUNT_POLICY.submission)
    dept = actor["dept_code"]
    heads = await c.fetch("""
        SELECT user_id, dept_code=$2 AS hr_head FROM public.user_account
        WHERE dept_code=$1 AND role='dept_manager' AND status='active' FOR SHARE
    """, dept, ctl.hr_department)
    if len(heads) != 1 or heads[0]["user_id"] != actor["user_id"]:
        raise conflict()
    uid = actor["user_id"]
    chain = {}
    while uid:
        if uid in chain or len(chain) >= 64:
            raise conflict()
        row = await c.fetchrow("""
            SELECT h.manager,h.version,h.name,h.department,h.role,d.default_name
            FROM upmutok_accounts.current_personnel h
            JOIN public.department d ON d.dept_code=h.department
            JOIN public.user_account u ON u.user_id=h.recipient
            WHERE h.company=$1 AND h.recipient=$2 AND h.active AND d.is_active
              AND h.hire_date<=(clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date
              AND h.login=u.login_id AND h.employee=u.employee_no AND u.status='active'
              AND h.department=u.dept_code AND h.role=u.role AND u.auth_provider=$3
              AND NOT EXISTS (SELECT FROM upmutok_accounts.account_lock l WHERE l.user_id=u.user_id)
            FOR SHARE OF h,u,d
        """, ctl.company, uid, site.provider)
        if not row or row["role"] not in ACCOUNT_POLICY.managers:
            raise conflict()
        if not chain and not (row["department"] == actor["dept_code"]):
            raise conflict()
        chain[uid] = row
        uid = row["manager"]
    head = chain[actor["user_id"]]
    version = hashlib.sha256(repr([(k, *v.values()) for k, v in chain.items()]).encode()).hexdigest()
    return dict(manager_id=actor["user_id"], manager_name=head["name"],
                dept_name=head["default_name"], organization_version=version, hr_head=heads[0]["hr_head"])


async def available(c, site, data):
    try:
        names = [name.casefold() for name in site.candidates(data["last_name"], data["first_name"])]
    except ValueError:
        raise invalid() from None
    taken = await c.fetch("""
        SELECT lower(login_id) AS login FROM public.user_account WHERE lower(login_id)=ANY($1::text[])
        UNION SELECT lower(login) FROM upmutok_accounts.current_personnel WHERE lower(login)=ANY($1::text[])
    """, names)
    blocked = {name.casefold() for name in site.reserved}
    blocked.update(r["login"].casefold() for r in taken)
    for name in names:
        if name not in blocked:
            return name
    raise conflict("LOGIN_EXHAUSTED")


async def notify(c, key, kind):
    # Durable internal inbox. Readers never trigger provisioning.
    await c.execute("""
        INSERT INTO upmutok_accounts.hire_event(request_id,kind,audience)
        VALUES ($1,$2,'hr'),($1,$2,'it') ON CONFLICT DO NOTHING
    """, key, kind)


async def lock_roster(c, ctl):
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"direct-hire:{ctl.company}")
    await c.execute("LOCK TABLE public.user_account, upmutok_accounts.current_personnel IN SHARE ROW EXCLUSIVE MODE")


async def register(c, ctl, site, actor, data):
    """Caller owns transaction and has authenticated and re-pinned the current manager."""
    require(c.is_in_transaction() and site.provider in ("local", "ad"))
    allowed(actor["role"] in ACCOUNT_POLICY.submission)
    key = UUID(data["request_id"])
    uid = actor["user_id"]
    require("password" not in data)
    fingerprint = digest(json.dumps(data, sort_keys=True, ensure_ascii=False))
    await lock_roster(c, ctl)
    head = await manager(c, ctl, site, actor)
    old = await c.fetchrow("SELECT * FROM upmutok_accounts.hire WHERE request_id=$1", key)
    if old:
        if old["registered_by"] != uid or old["payload_digest"] != fingerprint:
            raise conflict("REQUEST_CONFLICT")
        return key
    if data["organization_version"] != head["organization_version"]:
        raise conflict()
    emp = data["employee_no"]
    if await c.fetchval("""
        SELECT EXISTS(SELECT FROM public.user_account WHERE lower(employee_no)=lower($1)
          UNION ALL SELECT FROM upmutok_accounts.current_personnel
          WHERE company=$2 AND lower(employee)=lower($1))
    """, emp, ctl.company):
        raise conflict("EMPLOYEE_EXISTS")
    login = await available(c, site, data)
    target, version = uuid4(), uuid4()
    role = data["role"]
    allowed(role in ACCOUNT_POLICY.staff_targets)
    await c.execute("""
        INSERT INTO upmutok_accounts.current_personnel
            (company,recipient,version,login,name,employee,department,position,manager,hire_date,role,active)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,true)
    """, ctl.company, target, version, login, data["name"], emp, actor["dept_code"],
        data["position"], uid, date.fromisoformat(data["hire_date"]), role)
    await c.execute("""
        INSERT INTO public.user_account(user_id,employee_no,login_id,name,dept_code,role,status,auth_provider)
        VALUES($1,$2,$3,$4,$5,$6,'pending',$7)
    """, target, emp, login, data["name"], actor["dept_code"], role, site.provider)
    await c.execute("""
        INSERT INTO upmutok_accounts.hire(request_id,recipient,registered_by,payload_digest,personnel_version,
          organization_version,last_name,first_name,job_title,email,provider,ad_result)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
    """, key, target, uid, fingerprint, version, head["organization_version"], data["last_name"],
        data["first_name"], data["job_title"], data.get("email") or None, site.provider,
        "unneeded" if site.provider == "local" else "queued")
    await _audit(c, target, None, "direct_hire_registered", uid)
    await notify(c, key, "registered")
    if site.provider == "local":
        await notify(c, key, "created")
    return key

ROWS = """
    SELECT r.request_id AS id,h.name,h.login AS login_id,h.department AS dept_code,h.role,
           h.hire_date AS activation_date,h.employee AS employee_no,h.position,r.job_title,
           m.name AS manager_name,b.name AS registered_by,r.registered_at,r.provider AS auth_mode,
           r.ad_result,
           CASE WHEN NOT h.active OR u.status='inactive' THEN 'inactive'
                WHEN r.ad_result='failed' THEN 'failed'
                WHEN h.hire_date>(clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date THEN 'scheduled'
                WHEN u.status='active' THEN 'active'
                WHEN r.provider='ad' THEN 'provisioning' ELSE 'pending_setup' END AS status
    FROM upmutok_accounts.hire r JOIN upmutok_accounts.current_personnel h USING(recipient)
    JOIN public.user_account u ON u.user_id=h.recipient
    JOIN public.user_account b ON b.user_id=r.registered_by
    LEFT JOIN public.user_account m ON m.user_id=h.manager
    WHERE h.company=$1 AND r.provider=$2
"""
HR = ("employee_no", "position", "job_title", "manager_name", "registered_by", "registered_at")
TECH = ("login_id", "auth_mode", "ad_result")
BASIC = ("id", "name", "login_id", "role", "dept_code", "activation_date", "status")


def pick(row, keys):
    return {k: row[k] for k in keys}


async def deliver(c, key):
    await c.execute("""
        INSERT INTO upmutok_accounts.hire_delivery(event) VALUES ($1) ON CONFLICT DO NOTHING
    """, key)


async def retry_inbox(c, ctl, audience, provider):
    """Pull delivery. A failed projection cannot undo or re-run account provisioning."""
    require(c.is_in_transaction() and audience in ("hr", "it"))
    events = await c.fetch("""
        SELECT e.id,h.recipient FROM upmutok_accounts.hire_event e
        JOIN upmutok_accounts.hire r USING(request_id)
        JOIN upmutok_accounts.current_personnel h USING(recipient)
        WHERE h.company=$1 AND e.audience=$2 AND r.provider=$3 AND NOT EXISTS (
            SELECT FROM upmutok_accounts.hire_delivery d WHERE d.event=e.id)
        ORDER BY e.created_at,e.id LIMIT 100 FOR UPDATE OF e SKIP LOCKED
    """, ctl.company, audience, provider)
    failed = 0
    for event in events:
        try:
            async with c.transaction():
                await deliver(c, event["id"])
        except (asyncpg.PostgresError, TimeoutError):
            failed += 1
            await _audit(c, event["recipient"], None, f"hire_{audience}_delivery_failed")
    return failed


async def read_inbox(c, ctl, site, actor, audience, path):
    allowed(audience in ("hr", "it"))
    uid = actor["user_id"]
    if path != "notifications":
        key = UUID(path.split("/")[1])
        allowed(await c.fetchval("""
            SELECT true FROM upmutok_accounts.hire_event e JOIN upmutok_accounts.hire r USING(request_id)
            JOIN upmutok_accounts.current_personnel h USING(recipient)
            JOIN upmutok_accounts.hire_delivery d ON d.event=e.id
            WHERE e.id=$1 AND e.audience=$2 AND h.company=$3 AND r.provider=$4
        """, key, audience, ctl.company, site.provider))
        await c.execute("INSERT INTO upmutok_accounts.hire_seen(event,viewer) VALUES($1,$2) ON CONFLICT DO NOTHING",
                        key, uid)
        return {"status": "read"}
    failed = await retry_inbox(c, ctl, audience, site.provider)
    unread = await c.fetchval("""
        SELECT count(*) FROM upmutok_accounts.hire_event e
        JOIN upmutok_accounts.hire r USING(request_id)
        JOIN upmutok_accounts.current_personnel h USING(recipient)
        WHERE h.company=$1 AND r.provider=$2 AND e.audience=$3 AND NOT EXISTS (
            SELECT FROM upmutok_accounts.hire_seen s WHERE s.event=e.id AND s.viewer=$4)
    """, ctl.company, site.provider, audience, uid)
    rows = await c.fetch(f"""
        SELECT t.*, e.id AS event_id,e.created_at,e.kind,(s.viewer IS NOT NULL) AS read
        FROM ({ROWS}) t JOIN upmutok_accounts.hire_event e ON e.request_id=t.id
        JOIN upmutok_accounts.hire_delivery d ON d.event=e.id
        LEFT JOIN upmutok_accounts.hire_seen s ON s.event=e.id AND s.viewer=$3
        WHERE e.audience=$4
        ORDER BY (s.viewer IS NOT NULL), CASE WHEN s.viewer IS NULL THEN e.created_at END,
                 e.created_at DESC,e.id LIMIT 100
    """, ctl.company, site.provider, uid, audience)
    items = []
    for r in rows:
        details = pick(r, ("name", "dept_code", "status") + (HR if audience == "hr" else TECH))
        details["hire_date"] = r["activation_date"]
        items.append(dict(id=r["event_id"], audience=audience, details=details,
                          **pick(r, ("read", "created_at", "kind"))))
    return dict(pending=failed, notifications=items, unread=unread)


async def dispatch(c, ctl, site, actor, path, data):
    head = actor["role"] in ACCOUNT_POLICY.submission
    it = actor["role"] in ACCOUNT_POLICY.administration
    info = await manager(c, ctl, site, actor) if head else {}
    hr = head and info["hr_head"] is True
    if path == "hires/context":
        return dict(company_id=ctl.company, company_name=site.company_name, dept_code=actor["dept_code"],
                    dept_name=info.get("dept_name"), manager_id=info.get("manager_id"),
                    manager_name=info.get("manager_name"), auth_mode=site.provider,
                    organization_version=info.get("organization_version"),
                    can_register=head, can_hr=hr, can_it=it)
    if path.startswith("notifications"):
        return await read_inbox(c, ctl, site, actor, "hr" if hr else "it" if it else None, path)
    if path == "hires/me":
        row = await c.fetchrow("""
            SELECT h.name,h.login AS login_id,h.department AS dept_code,h.role,h.position,
                   h.hire_date,m.name AS manager_name,r.job_title
            FROM upmutok_accounts.current_personnel h LEFT JOIN upmutok_accounts.hire r USING(recipient)
            LEFT JOIN public.user_account m ON m.user_id=h.manager
            WHERE h.company=$1 AND h.recipient=$2 AND h.active
        """, ctl.company, actor["user_id"])
        allowed(row)
        return dict(row)
    if path == "hires/preview":
        allowed(head)
        return dict(login_id=await available(c, site, data), status="preview")
    allowed(head or it)
    if data is not None:
        key = await register(c, ctl, site, actor, data)
    else:
        key = UUID(path.split("/")[1]) if "/" in path else None
    rows = await c.fetch(ROWS + """
        AND ($3::uuid IS NULL OR r.request_id=$3) AND ($4 OR h.department=$5)
        ORDER BY r.registered_at DESC LIMIT 100
    """, ctl.company, site.provider, key, hr or it, actor["dept_code"])
    keys = BASIC + (HR if hr else ())
    if not key:
        return {"hires": [pick(row, keys) for row in rows]}
    if not rows:
        raise ApiError(404, "NOT_FOUND", "등록 내역을 확인하세요.")
    return pick(rows[0], ("id", "status", "login_id", "activation_date") if data is not None else keys)


def install(app, pool, ctl, site):
    """Compose only with reviewed LOCAL authentication. AD has a separate session boundary."""
    if (site.provider != "local" or not site.company_name or not callable(site.candidates)
            or not ctl.hr_department or getattr(app.state, "direct_hires", None)):
        raise RuntimeError("Invalid direct hire configuration")
    app.state.direct_hires = site
    router = APIRouter(prefix=BASE, include_in_schema=False)

    async def handle(request: Request):
        write = request.method == "POST"
        path = request.url.path[len(BASE) + 1:]
        if request.query_params or request.headers.get("authorization"):
            raise invalid()
        if path.count("/") and path not in ("hires/me", "hires/context", "hires/preview"):
            if not re.fullmatch(rf"notifications/{ID}/read" if write else rf"hires/{ID}", path):
                raise invalid()
        try:
            actor = await current_account(request)
            if not actor:
                raise unauthenticated()
            data = await body(request, path) if write else None
            create = write and path == "hires"
            async with pool.acquire() as c:
                require(await ctl.authorized(c) is True)
                if create:
                    allowed(actor["role"] in ACCOUNT_POLICY.submission)
                    await reconfirm(request, actor, data.pop("password"), c)
                async with c.transaction():
                    # Password changes also pin the user before taking table write locks.
                    await pin(c, request, actor)
                    if create:
                        await lock_roster(c, ctl)
                    # Approval can be withdrawn while reauthenticating or waiting for a lock.
                    allowed(await ctl.authorized(c) is True)
                    if create:
                        # The user lock does not prevent logout or expiry during the roster wait.
                        # Recheck the same actor and cookie without extending the idle deadline.
                        await pin(c, request, actor)
                    result = await dispatch(c, ctl, site, actor, path, data)
            return JSONResponse(jsonable_encoder(result), status_code=201 if create else 200, headers=PRIVATE)
        except ApiError:
            raise
        except (EnrollmentBlocked, asyncpg.IntegrityConstraintViolationError):
            raise conflict("ACCOUNT_CONFLICT") from None
        except Exception:
            raise ApiError(503, "AUTH_UNAVAILABLE", "계정 서비스를 확인할 수 없습니다.") from None

    for route in ("hires", "hires/context", "hires/me", "hires/{key}", "notifications"):
        router.add_api_route("/" + route, handle, methods=["GET"])
    for route in ("hires", "hires/preview", "notifications/{key}/read"):
        router.add_api_route("/" + route, handle, methods=["POST"])
    app.include_router(router)

async def pending(c, ctl, *, login=None, employee=None, proof=None):
    require(await ctl.authorized(c) is True)
    row = await c.fetchrow("""
        SELECT r.request_id,u.user_id,u.login_id FROM upmutok_accounts.hire r
        JOIN upmutok_accounts.current_personnel h USING(recipient)
        JOIN public.user_account u ON u.user_id=h.recipient
        JOIN public.department d ON d.dept_code=h.department
        WHERE h.company=$1 AND h.active AND d.is_active AND h.version=r.personnel_version
          AND r.provider='local' AND u.auth_provider='local' AND u.status='pending'
          AND u.password_hash IS NULL AND h.role=u.role AND u.role IN ('employee','new_hire')
          AND u.login_id=h.login AND u.employee_no=h.employee AND u.dept_code=h.department
          AND h.hire_date<=(clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date
          AND NOT EXISTS (SELECT FROM upmutok_accounts.account_lock WHERE user_id=u.user_id)
          AND ((h.login=$2 AND h.employee=$3) OR EXISTS (
              SELECT FROM upmutok_accounts.hire_setup s WHERE s.request_id=r.request_id
              AND s.proof=$4 AND s.used_at IS NULL AND s.issued_at<=clock_timestamp()
              AND s.expires_at>clock_timestamp()))
        FOR UPDATE OF r,h,u
    """, ctl.company, login, employee, proof)
    require(row)
    return row


async def receive(c, ctl, login, employee):
    """Private synthetic handoff only. No HTTP issuer, no automatic renewal."""
    require(ctl.isolated is True and not c.is_in_transaction())
    secret = secrets.token_urlsafe(32)
    async with c.transaction():
        row = await pending(c, ctl, login=login, employee=employee)
        require(await c.fetchval("""
            WITH t AS (SELECT clock_timestamp() AS ts)
            INSERT INTO upmutok_accounts.hire_setup(request_id,proof,issued_at,expires_at)
            SELECT $1,$2,ts,ts+interval '86400 seconds' FROM t
            ON CONFLICT DO NOTHING RETURNING true
        """, row["request_id"], digest(secret)))
        await _audit(c, row["user_id"], None, "hire_setup_issued")
    return secret


async def consume_hire(c, ctl, secret, password=None, confirmation=None):
    require(re.fullmatch("[A-Za-z0-9_-]{43}", secret))
    proof = digest(secret)
    if not await c.fetchval("SELECT 1 FROM upmutok_accounts.hire_setup WHERE proof=$1", proof):
        return None
    async with c.transaction():
        row = await pending(c, ctl, proof=proof)
        minimum = ctl.minimum_length
        require(type(minimum) is int and minimum > 0)
        if password is None:
            return dict(status="valid", login_id=row["login_id"], min_length=minimum)
        require(password == confirmation and password != secret and password.strip() and "\x00" not in password
                and len(password) >= minimum and len(password.encode()) <= 72)
    import bcrypt
    hashed = await asyncio.to_thread(bcrypt.hashpw, password.encode(), bcrypt.gensalt(rounds=12, prefix=b"2a"))
    async with c.transaction():
        require(await pending(c, ctl, proof=proof) == row and ctl.minimum_length == minimum)
        require(await c.fetchval("""
            UPDATE upmutok_accounts.hire_setup SET used_at=clock_timestamp()
            WHERE proof=$1 AND used_at IS NULL AND expires_at>clock_timestamp() RETURNING true
        """, proof))
        require(await c.fetchval("""
            UPDATE public.user_account SET status='active',password_hash=$2
            WHERE user_id=$1 AND status='pending' AND password_hash IS NULL RETURNING true
        """, row["user_id"], hashed.decode("ascii")))
        await _audit(c, row["user_id"], None, "hire_setup_completed")
    return {"status": "completed"}
