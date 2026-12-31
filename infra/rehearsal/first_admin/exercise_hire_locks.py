"""PG17 disposable fixture: overlap a real registration with a password write."""
import asyncio
from unittest.mock import patch

from rag_api.auth import hires


async def exercise(password_conn, actor_id, submit):
    """submit starts a synthetic HTTP registration and checks the expected result."""
    if not await password_conn.fetchval("""
        SELECT current_database() LIKE 'local_init_lab_%'
           AND current_setting('cluster_name')='local-init-disposable'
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
