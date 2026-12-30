"""Run only inside the private PG17 fixture's network namespace, never against a service."""
import asyncio
from dataclasses import replace
import os
import re
import secrets
import socket
import sys
from uuid import uuid4
from unittest.mock import patch

import asyncpg

from candidate import Refused, TestApproval, check_lab, issue, withdraw
from rag_api.auth.login import LoginService
from rag_shared.errors import ApiError


async def denied(coro, expected=Refused):
    try:
        await coro
    except expected:
        return
    raise AssertionError("Unexpected success")


def fixture_options(name):
    if (not __debug__ or not re.fullmatch(r"local_init_lab_[0-9a-f]{32}", name)
            or {n for _, n in socket.if_nameindex()} != {"lo"}
            or any(key in os.environ for key in ("DATABASE_URL", "AUTH_DATABASE_URL", "PGSERVICE"))):
        raise Refused("Isolated test only")
    return dict(host="127.0.0.1", port=5432, database=name, ssl=False, command_timeout=10)


async def run(name, scenario):
    opts = fixture_options(name)
    if scenario not in {"full", "rollback", "delivery", "expired", "existing", "locked"}:
        raise Refused("Unknown scenario")
    async with asyncpg.create_pool(**opts, user="postgres", min_size=2, max_size=2) as fixture:
        async with fixture.acquire() as a, fixture.acquire() as b:
            await check_lab(a)
            await check_lab(b)
            assert not await a.fetchval("SELECT EXISTS(SELECT FROM public.user_account)")
            dept = await a.fetchval("""SELECT dept_code FROM public.department
                        WHERE is_active AND dept_code NOT IN ('PUBLIC','ALL_EMP') ORDER BY dept_code LIMIT 1""")
            assert dept
            approval = TestApproval(dept, uuid4(), "admin", "local")
            inbox = []
            if scenario == "existing":
                await a.execute("""INSERT INTO public.user_account(login_id,email,name,status)
                    VALUES ($1,$2,'Existing fixture','pending')""",
                    uuid4().hex[:16], uuid4().hex+"@example.invalid")
                await denied(issue(a, approval, dept, inbox.append))
                assert not inbox and await a.fetchval("SELECT count(*)=1 FROM public.user_account")
                print("PASS even a pending user prevents bootstrap")
                return
            if scenario == "rollback":
                with patch("candidate.audit", side_effect=RuntimeError("fixture audit unavailable")):
                    await denied(issue(a, approval, dept, inbox.append), RuntimeError)
                assert not inbox and not await a.fetchval("SELECT EXISTS(SELECT FROM public.user_account)")
                print("PASS reservation rolled back with audit failure, no delivery")
                return
            if scenario == "delivery":
                def reject(_):
                    raise ValueError("no delivery")
                await denied(issue(a, approval, dept, reject))
                await denied(issue(a, approval, dept, inbox.append))
                assert not inbox and await a.fetchval("""SELECT count(*)=1 FROM public.user_account
                    WHERE status='inactive' AND password_hash IS NULL""")
                assert await a.fetchval("""SELECT count(*)=1 FROM public.auth_audit_log
                    WHERE detail_json->>'event'='delivery_failed'""")
                print("PASS delivery failure closed, audited, duplicate refused")
                return
            for bad in (replace(approval, role="employee"), replace(approval, mode="ad"),
                        replace(approval, department="PUBLIC")):
                await denied(issue(a, bad, dept, inbox.append))
            await denied(issue(a, replace(approval, department="missing"), "missing", inbox.append))
            await a.execute("UPDATE public.department SET is_active=false WHERE dept_code=$1", dept)
            await denied(issue(a, approval, dept, inbox.append))
            await a.execute("UPDATE public.department SET is_active=true WHERE dept_code=$1", dept)
            assert not inbox
            results = await asyncio.gather(issue(a, approval, dept, inbox.append),
                                           issue(b, approval, dept, inbox.append), return_exceptions=True)
            assert len(inbox) == 1 and sum(isinstance(x, Refused) for x in results) == 1
            candidate, = [x for x in results if not isinstance(x, Exception)]
            uid = candidate.user
            temporary = inbox.pop()
            new = secrets.token_urlsafe(28)
            login = await a.fetchval("""SELECT login_id FROM public.user_account
                WHERE user_id=$1 AND status='inactive' AND password_hash IS NULL AND role='employee'""", uid)
            assert login
            print("PASS scope, active department, empty database and single concurrent reservation")
            if scenario == "locked":
                for _ in range(3):
                    await denied(candidate.change_before_login(a, secrets.token_urlsafe(32), new))
                await denied(candidate.change_before_login(b, temporary, new))
                assert not await a.fetchval("SELECT EXISTS(SELECT FROM public.user_account WHERE status='active')")
                print("PASS exhausted credential cannot activate")
                return
            if scenario == "expired":
                candidate.expires = 0
                await denied(candidate.change_before_login(a, temporary, new))
                assert not await a.fetchval("SELECT EXISTS(SELECT FROM public.user_account WHERE status='active')")
                print("PASS expired first credential cannot activate")
                return
            async with asyncpg.create_pool(**opts, user="rag_auth", min_size=1, max_size=2) as pool:
                service = LoginService(pool, secrets.token_bytes(32))

                async def signin(password):
                    return await service.verify(login, password, "127.0.0.72", trace_id="fixture")

                await denied(signin(temporary), ApiError)
                assert not await a.fetchval("SELECT EXISTS(SELECT FROM upmutok_auth.session)")
                await denied(candidate.change_before_login(a, temporary, temporary))
                await denied(candidate.change_before_login(a, secrets.token_urlsafe(32), new))
                await candidate.change_before_login(a, temporary, new)
                await denied(candidate.change_before_login(a, temporary, new))
                await denied(signin(temporary), ApiError)
                first = await signin(new)
                account = await service.session(first)
                assert (account["user_id"], account["role"], account["dept_code"]) == (uid, "admin", dept)
                second = await signin(new)
                assert await service.session(first) is None
                print("PASS no session before change, proof and replay checks, real LOCAL login")
                decision = replace(approval, reference=uuid4())
                for mode in (True, False):
                    for proof in (None, second, secrets.token_urlsafe(32)):
                        await denied(withdraw(a, decision, uid, disable=mode, successor_token=proof))
                assert (await service.session(second))["role"] == "admin"
                print("PASS last administrator protected from self-demotion and deactivation")

                # A separate synthetic successor is a fixture prerequisite, never a supply path.
                peer = uuid4()
                peer_login = "lab" + peer.hex[:18]
                peer_password = secrets.token_urlsafe(28)
                await a.execute("""
                    INSERT INTO public.user_account
                        (user_id,login_id,email,name,auth_provider,status,dept_code,role,password_hash)
                    VALUES ($1,$2,$3,'Successor fixture','local','active',$4,'employee',
                            public.crypt($5,public.gen_salt('bf',12)))
                """, peer, peer_login, peer_login+"@example.invalid", dept, peer_password)
                proof = await service.verify(peer_login, peer_password, "127.0.0.73", trace_id="fixture")
                await denied(withdraw(a, decision, uid, disable=False, successor_token=proof))
                await service.logout(proof)
                await a.execute("UPDATE public.user_account SET role='admin' WHERE user_id=$1", peer)
                await denied(withdraw(a, decision, uid, disable=True, successor_token=proof))
                proof = await service.verify(peer_login, peer_password, "127.0.0.73", trace_id="fixture")
                await denied(withdraw(a, approval, uid, disable=False, successor_token=proof))
                await denied(withdraw(a, decision, uuid4(), disable=False, successor_token=proof))
                assert await service.session(second)
                with patch("candidate.audit", side_effect=RuntimeError("fixture audit unavailable")):
                    await denied(withdraw(a, decision, uid, disable=False, successor_token=proof), RuntimeError)
                assert (await service.session(second))["role"] == "admin"
                print("PASS failed audit rolls back demotion and revocation together")
                outcomes = await asyncio.gather(
                    withdraw(a, decision, uid, disable=False, successor_token=proof),
                    withdraw(b, decision, uid, disable=False, successor_token=proof), return_exceptions=True)
                assert outcomes.count(None) == 1 and sum(isinstance(x, Refused) for x in outcomes) == 1
                assert (await service.session(proof))["role"] == "admin"
                await denied(withdraw(a, decision, uid, disable=True, successor_token=proof))
                print("PASS non-admin and revoked proofs denied; simultaneous withdrawals commit once")
                assert await service.session(second) is None
                third = await signin(new)
                assert (await service.session(third))["role"] == "employee"
                await withdraw(a, replace(approval, reference=uuid4()), uid, disable=True, successor_token=proof)
                assert (await service.session(proof))["role"] == "admin"
                assert await a.fetchval("""SELECT count(*) FROM public.auth_audit_log
                    WHERE target_user_id=$1 AND actor_user_id=$2 AND action IN ('role_dept_change','deactivate')
                    """, uid, peer) == 2
                await service.logout(proof)
                assert await service.session(third) is None
                await denied(signin(new), ApiError)
                await denied(issue(a, approval, dept, inbox.append))
                assert not await a.fetchval("""SELECT EXISTS(SELECT FROM upmutok_auth.session
                                  WHERE token_hash IS NOT NULL OR revoked_at IS NULL)""")
                assert await a.fetchval("""SELECT count(*)=1 FROM public.user_account
                    WHERE user_id=$1 AND status='inactive' AND password_hash IS NULL""", uid)
                records = await a.fetch("""SELECT action,detail_json::text AS details FROM public.auth_audit_log
                    WHERE target_user_id=$1 ORDER BY created_at""", uid)
                assert [r["action"] for r in records] == [
                    "signup", "approve", "login", "login", "role_dept_change", "login", "deactivate"]
                assert all(value not in r["details"] for r in records for value in
                           (temporary, new, first, second, third, peer_password, proof))
                print("PASS demotion, deactivation, all sessions revoked, same UUID, 7 audit events")


if __name__ == "__main__":
    asyncio.run(run(*sys.argv[1:]))
