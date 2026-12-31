"""PG17 disposable fixture: overlap a real registration with a password write."""
import asyncio
from unittest.mock import patch

import pytest

from rag_api.auth import hires


async def exercise(password_conn, actor_id, submit):
    """submit starts a synthetic HTTP registration and checks the expected result."""
    if not await password_conn.fetchval("""
        SELECT (current_database() LIKE 'local_init_lab_%'
                AND current_setting('cluster_name')='local-init-disposable')
            OR current_database() ~ '^rag_test_[a-f0-9]{8}$'
    """):
        raise RuntimeError("Disposable fixture required")
    authenticated = asyncio.Event()
    resume = asyncio.Event()
    original = hires.reconfirm

    async def pause(*args):
        await original(*args)
        authenticated.set()
        await resume.wait()

    with patch.object(hires, "reconfirm", pause):
        task = asyncio.create_task(submit())
        try:
            await asyncio.wait_for(authenticated.wait(), 15)
            tx = password_conn.transaction()
            await tx.start()
            try:
                await password_conn.execute("SET LOCAL lock_timeout='2s'")
                await password_conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                                            f"upmutok-login-user:{actor_id}")
                resume.set()
                for _ in range(300):
                    if await password_conn.fetchval("""
                        SELECT EXISTS (SELECT FROM pg_locks WHERE locktype='advisory'
                          AND NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))
                    """):
                        break
                    await asyncio.sleep(.02)
                else:
                    raise AssertionError("Registration did not wait on the user lock")
                # Exercise the same write lock as a password change without retaining any secret.
                assert await password_conn.fetchval("""
                    UPDATE public.user_account SET password_hash=password_hash
                    WHERE user_id=$1 RETURNING true
                """, actor_id)
            finally:
                await tx.rollback()
            await asyncio.wait_for(task, 10)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def test_registration_waits_for_password_writer(with_pool):
    """Use the isolated test_dsn. A withdrawn approval rolls back the roster fixture."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import httpx
    from fastapi import FastAPI
    from rag_api.auth.login import COOKIE
    from rag_shared.errors import ApiError

    async def run(pool):
        async with pool.acquire() as c:
            actor = await c.fetchrow("""
                SELECT user_id,role,dept_code FROM public.user_account
                WHERE role='dept_manager' AND status='active' AND auth_provider='local' LIMIT 1
            """)
            assert actor
            origin = "https://review.invalid"
            app = FastAPI()
            app.state.login_origin = origin
            app.state.login_service = SimpleNamespace(session=AsyncMock(return_value=actor))
            ctl = SimpleNamespace(company=uuid4(), hr_department="HR", authorized=AsyncMock(side_effect=[True, False]))
            hires.install(app, pool, ctl, hires.Site("Example", lambda *_: (), frozenset()))
            original = hires.lock_roster

            async def roster(conn, controls):
                # The base integration DB doesn't have the optional personnel schema.
                if not await conn.fetchval("SELECT to_regclass('upmutok_accounts.current_personnel') IS NOT NULL"):
                    await conn.execute("CREATE SCHEMA IF NOT EXISTS upmutok_accounts")
                    await conn.execute("CREATE TABLE upmutok_accounts.current_personnel(recipient uuid)")
                await original(conn, controls)

            async def submit():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                             cookies={COOKIE: uuid4().hex}) as client:
                    try:
                        await client.post("/api/v1/auth/hires", headers={"Origin": origin}, json=dict(
                            organization_version=str(uuid4()), request_id=str(uuid4()), name="합성직원",
                            last_name="Fixture", first_name="Lab-Only", employee_no="SYN001",
                            position="사원", job_title="팀원", hire_date="2030-01-03",
                            role="new_hire", password=str(uuid4())))
                    except ApiError as exc:
                        assert exc.http_status == 403 and ctl.authorized.await_count == 2
                    else:
                        raise AssertionError("Expected withdrawal after acquiring both locks")

            with (patch.object(hires, "current_account", return_value=actor),
                  patch.object(hires, "reconfirm", new=AsyncMock()),
                  patch.object(hires, "lock_roster", roster)):
                await exercise(c, actor["user_id"], submit)
    return with_pool(run)


@pytest.mark.parametrize("change", ["logout", "expire", "valid"])
def test_session_after_roster_wait(with_pool, change):
    """Two PG connections. The session changes only after the roster wait is observable."""
    from contextlib import nullcontext
    from pathlib import Path
    import secrets
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import httpx
    from fastapi import FastAPI
    from rag_api.auth.login import COOKIE, LoginService, digest
    from rag_shared.errors import ApiError

    async def run(pool):
        async with pool.acquire() as writer, pool.acquire() as registration:
            assert await writer.fetchval("SELECT current_database() ~ '^rag_test_[a-f0-9]{8}$'")
            session_tx = writer.transaction()
            await session_tx.start()
            registration_tx = registration.transaction()
            await registration_tx.start()
            try:
                actor = await registration.fetchrow("""
                    SELECT user_id,role,dept_code FROM public.user_account
                    WHERE role='dept_manager' AND status='active' AND auth_provider='local'
                    AND dept_code='FIN' LIMIT 1
                """)
                assert actor
                uid = actor["user_id"]
                secret = secrets.token_urlsafe(32)
                # test_dsn has no LOCAL session migration. Use transaction-private
                # storage for the actual LoginService queries on the writer.
                await writer.execute("""
                    CREATE SCHEMA IF NOT EXISTS upmutok_auth;
                    CREATE TABLE upmutok_auth.session (
                        user_id uuid NOT NULL, token_hash bytea UNIQUE, revoked_at timestamptz,
                        last_seen timestamptz NOT NULL, expires_at timestamptz NOT NULL
                    )
                """)
                await writer.execute("""
                    INSERT INTO upmutok_auth.session(user_id,token_hash,last_seen,expires_at)
                    VALUES($1,$2,clock_timestamp(),clock_timestamp()+interval '1 hour')
                """, uid, digest(secret))
                root = Path(__file__).resolve().parents[2] / "infra/database/proposals/local-auth"
                for filename in ("reviewed-enrollment.sql", "direct-hire.sql", "direct-hire-inbox.sql"):
                    await registration.execute((root / filename).read_text(encoding="utf8"))
                origin = "https://review.invalid"
                app = FastAPI()
                app.state.login_origin = origin
                login = LoginService(SimpleNamespace(acquire=lambda: nullcontext(writer)), secrets.token_bytes(32))
                app.state.login_service = login
                ctl = SimpleNamespace(company=uuid4(), hr_department="HR", authorized=AsyncMock(return_value=True))
                site = hires.Site("Example", lambda *_: ("fixturelo01",), frozenset())
                hires.install(app, SimpleNamespace(acquire=lambda: nullcontext(registration)), ctl, site)
                await registration.execute("UPDATE public.user_account SET employee_no='SYNHEAD' WHERE user_id=$1", uid)
                await registration.execute("""
                    INSERT INTO upmutok_accounts.current_personnel
                    SELECT $1,user_id,$2,login_id,name,employee_no,dept_code,'Lead',NULL,current_date,role,true
                    FROM public.user_account WHERE user_id=$3
                """, ctl.company, uuid4(), uid)
                org = await hires.manager(registration, ctl, site, actor)
                today = await registration.fetchval("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date")
                payload = dict(organization_version=org["organization_version"], request_id=str(uuid4()),
                               name="합성직원", last_name="Fixture", first_name="Lab-Only", employee_no="SYN001",
                               position="사원", job_title="팀원", hire_date=today.isoformat(),
                               role="new_hire", password=str(uuid4()))
                waiting = asyncio.Event()
                lock = hires.lock_roster

                async def signal(conn, controls):
                    waiting.set()
                    await lock(conn, controls)

                key = f"direct-hire:{ctl.company}"
                pid = registration.get_server_pid()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                             cookies={COOKIE: secret}) as client:
                    with patch.object(hires, "reconfirm", new=AsyncMock()), patch.object(hires, "lock_roster", signal):
                        await writer.execute("SELECT pg_advisory_lock(hashtextextended($1,0))", key)
                        task = asyncio.create_task(client.post("/api/v1/auth/hires", headers={"Origin": origin},
                                                               json=payload))
                        try:
                            try:
                                await asyncio.wait_for(waiting.wait(), 10)
                                for _ in range(200):
                                    if await writer.fetchval("SELECT pg_backend_pid()=ANY(pg_blocking_pids($1))", pid):
                                        break
                                    await asyncio.sleep(.01)
                                else:
                                    raise AssertionError("No roster lock wait")
                                if change == "logout":
                                    await login.logout(secret)
                                elif change == "expire":
                                    await writer.execute("""
                                        UPDATE upmutok_auth.session SET last_seen=clock_timestamp()-interval '2s',
                                          expires_at=clock_timestamp()-interval '1s' WHERE user_id=$1
                                    """, uid)
                                deadline = await writer.fetchval("SELECT expires_at FROM upmutok_auth.session")
                            finally:
                                await writer.execute("SELECT pg_advisory_unlock(hashtextextended($1,0))", key)
                            if change == "valid":
                                response = await asyncio.wait_for(task, 5)
                                assert response.status_code == 201
                                assert response.json()["status"] == "pending_setup"
                            else:
                                with pytest.raises(ApiError) as error:
                                    await asyncio.wait_for(task, 5)
                                assert error.value.http_status == 401
                        finally:
                            if not task.done():
                                task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                assert await writer.fetchval("SELECT expires_at FROM upmutok_auth.session") == deadline
                counts = await registration.fetchrow("""
                    SELECT (SELECT count(*) FROM upmutok_accounts.current_personnel WHERE recipient<>$1),
                           (SELECT count(*) FROM public.user_account WHERE employee_no='SYN001'),
                           (SELECT count(*) FROM upmutok_accounts.hire),
                           (SELECT count(*) FROM upmutok_accounts.hire_event)
                """, uid)
                assert tuple(counts) == ((1, 1, 1, 4) if change == "valid" else (0, 0, 0, 0))
            finally:
                await registration_tx.rollback()
                await session_tx.rollback()

    return with_pool(run)
