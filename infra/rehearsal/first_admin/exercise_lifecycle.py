"""Additional lifecycle checks. Use a new, empty disposable LOCAL clone."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import secrets
import sys
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from candidate import Refused, check_lab
from exercise import denied, fixture_options
from lifecycle import Decision, Supply, transfer
from rag_api.auth.login import LoginService
from rag_shared.errors import ApiError


class SyntheticAuthority:
    def __init__(self):
        self.actor = uuid4()
        self.decisions = {}
        self.inbox = {}

    def verified(self, reference):
        return self.decisions[reference]

    def identify(self):
        return self.actor

    def deliver_once(self, recipient, credential):
        if recipient != self.actor or recipient in self.inbox:
            raise Refused("Unavailable channel")
        self.inbox[recipient] = credential

    def review(self, base, **changes):
        decision = replace(base, reference=uuid4(), **changes)
        self.decisions[decision.reference] = decision
        return decision.reference


async def test(conn, service):
    await check_lab(conn)
    assert not await conn.fetchval("SELECT EXISTS (SELECT FROM public.user_account)")
    depts = await conn.fetch("""SELECT dept_code FROM public.department
        WHERE is_active AND dept_code NOT IN ('PUBLIC','ALL_EMP') ORDER BY dept_code LIMIT 2""")
    dept, other = (d["dept_code"] for d in depts)
    auth = SyntheticAuthority()
    supply = Supply(auth)
    now = datetime.now(timezone.utc)
    base = Decision(uuid4(), uuid4(), auth.actor, "reserve", dept, now + timedelta(minutes=10))
    await denied(supply.request(conn, uuid4(), "reserve"))
    for bad in [dict(reviewer=auth.actor), dict(role="employee"), dict(recipient=uuid4()),
                dict(mode="ad"), dict(expires=now), dict(department="PUBLIC")]:
        await denied(supply.request(conn, auth.review(base, **bad), "reserve"))
    assert not auth.inbox
    ref = auth.review(base)
    uid = await supply.request(conn, ref, "reserve")
    await denied(supply.request(conn, ref, "reserve"))
    await denied(supply.request(conn, ref, "delete"))
    first = auth.inbox.pop(auth.actor)
    login = await conn.fetchval("SELECT login_id FROM public.user_account WHERE user_id=$1", uid)

    async def signin(identity, password):
        return await service.verify(identity, password, "127.0.0.44", trace_id="lab")

    await denied(signin(login, first), ApiError)
    new = secrets.token_urlsafe(28)
    auth.actor = uuid4()
    await denied(supply.complete(conn, ref, first, new))
    auth.actor = base.recipient
    print("PASS verified approval required, wrong recipient, mode and self-review denied")
    # Even a different process retaining the old proof must observe revocation in the DB.
    another = Supply(auth)
    next_ref = auth.review(base, operation="reissue", previous=ref, subject=uid)
    assert await another.request(conn, next_ref, "reissue") == uid
    await denied(supply.complete(conn, ref, first, new))
    await denied(supply.request(conn, next_ref, "reissue"))
    second = auth.inbox.pop(auth.actor)
    assert first != second
    await denied(another.complete(conn, next_ref, first, new))
    another._pending[next_ref][1].expires = 0
    await denied(another.complete(conn, next_ref, second, new))
    assert not await conn.fetchval("SELECT EXISTS(SELECT FROM upmutok_auth.session)")
    active = auth.review(base, operation="reissue", previous=next_ref, subject=uid)
    assert await supply.request(conn, active, "reissue") == uid
    proof = auth.inbox.pop(auth.actor)
    original_decision = auth.decisions.pop(active)
    await denied(supply.complete(conn, active, proof, new))
    auth.decisions[active] = original_decision
    await supply.complete(conn, active, proof, new)
    await denied(supply.complete(conn, active, proof, new))
    session = await signin(login, new)
    print("PASS reissue invalidates previous process, expiration and replay denied, same UUID")
    stop = auth.review(base, operation="suspend", subject=uid, previous=active)
    await denied(supply.request(conn, stop, "suspend", successor=session))
    assert (await service.session(session))["role"] == "admin"

    async def seed(role):
        user = uuid4()
        name = "lab" + user.hex[:18]
        pw = secrets.token_urlsafe(24)
        await conn.execute("""
            INSERT INTO public.user_account(user_id,login_id,email,name,role,dept_code,status,auth_provider,password_hash)
            VALUES ($1,$2,$3,'Fixture',$4,$5,'active','local',public.crypt($6,public.gen_salt('bf',12)))
        """, user, name, name+"@example.invalid", role, dept, pw)
        return user, name, pw, await signin(name, pw)

    peer, _, _, successor = await seed("admin")
    await supply.request(conn, stop, "suspend", successor=successor)
    assert await service.session(session) is None
    await denied(signin(login, new), ApiError)
    revive = auth.review(base, operation="recover", subject=uid, previous=stop)
    await denied(supply.request(conn, revive, "recover", successor=session))
    assert await supply.request(conn, revive, "recover", successor=successor) == uid
    rescue = auth.inbox.pop(auth.actor)
    await denied(signin(login, rescue), ApiError)
    fresh = secrets.token_urlsafe(28)
    await supply.complete(conn, revive, rescue, fresh)
    # A new sign-in would itself invalidate other sessions.
    assert await service.session(session) is None
    await denied(signin(login, new), ApiError)
    assert (await service.session(await signin(login, fresh)))["user_id"] == uid
    assert await service.session(session) is None
    print("PASS last admin protected, emergency suspension with successor, independent recovery, no session revival")

    staff, staff_name, staff_pw, token = await seed("employee")
    move = auth.review(base, operation="transfer", subject=staff, recipient=staff,
                       department=other, role="employee")
    with patch("lifecycle.record", side_effect=RuntimeError("audit unavailable")):
        await denied(transfer(conn, auth, move, successor), RuntimeError)
    assert (await service.session(token))["dept_code"] == dept
    await transfer(conn, auth, move, successor)
    assert await service.session(token) is None
    await denied(transfer(conn, auth, move, successor))
    token = await signin(staff_name, staff_pw)
    assert (await service.session(token))["dept_code"] == other
    role = auth.review(base, operation="transfer", subject=staff, recipient=staff,
                       department=other, role="dept_manager")
    await transfer(conn, auth, role, successor)
    assert await service.session(token) is None
    token = await signin(staff_name, staff_pw)
    assert (await service.session(token))["role"] == "dept_manager"
    await denied(transfer(conn, auth, auth.review(base, operation="transfer", subject=uid, recipient=uid, role="employee"),
                          successor))
    print("PASS department-only and role-only changes revoke sessions, replay and audit failure atomic")
    original = await conn.fetchval("SELECT expires_at FROM upmutok_auth.session WHERE user_id=$1 AND token_hash IS NOT NULL", staff)
    await asyncio.sleep(.03)
    assert await service.session(token)
    assert await conn.fetchval("SELECT expires_at>$2 FROM upmutok_auth.session WHERE user_id=$1 AND token_hash IS NOT NULL",
                               staff, original)
    await service.logout(token)
    assert await service.session(token) is None
    history = await conn.fetch("""SELECT action, detail_json::text AS details FROM public.auth_audit_log
        WHERE detail_json->>'source'='first_admin_lab'""")
    assert all(secret not in row["details"] for row in history for secret in
               (first, second, proof, new, rescue, session, token, successor, fresh, staff_pw))
    assert await conn.fetchval("""SELECT count(*) FROM public.auth_audit_log WHERE actor_user_id=$1
        AND detail_json->>'source'='first_admin_lab' AND detail_json->>'event'='transfer'""", peer) == 2
    print("PASS session renewal, logout, audit records and secret exclusion")


async def run(name):
    opts = fixture_options(name)
    async with asyncpg.create_pool(**opts, user="postgres", min_size=1, max_size=1) as db:
        async with db.acquire() as conn:
            async with asyncpg.create_pool(**opts, user="rag_auth", min_size=1, max_size=2) as auth:
                await test(conn, LoginService(auth, secrets.token_bytes(32)))


if __name__ == "__main__":
    asyncio.run(run(*sys.argv[1:]))
