"""PG17 disposable fixture: overlap a real registration with a password write."""
import asyncio
from unittest.mock import patch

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
