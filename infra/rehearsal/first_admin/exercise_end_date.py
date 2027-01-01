"""Verify current LOCAL access_end_date enforcement on the latest schema clone."""
import asyncio
import secrets
import sys
from uuid import uuid4

import asyncpg

from exercise import denied, fixture_options
from rag_api.auth.login import LoginService, digest
from rag_shared.errors import ApiError


async def run(name):
    opts = fixture_options(name)
    async with asyncpg.create_pool(**opts, user="postgres", min_size=2, max_size=2) as fixture:
        async with fixture.acquire() as conn:
            assert await conn.fetchval("""
                SELECT current_database() ~ '^local_init_lab_[0-9a-f]{32}$'
                   AND inet_server_addr() = '127.0.0.1'::inet
                   AND inet_client_addr() = '127.0.0.1'::inet
                   AND current_setting('server_version_num')::int / 10000 = 17
                   AND current_setting('cluster_name') = 'local-init-disposable'
                   AND current_user = session_user
                   AND to_regclass('upmutok_auth.session') IS NOT NULL
                   AND has_column_privilege('rag_auth', 'public.user_account', 'access_end_date', 'SELECT')
                   AND EXISTS (SELECT FROM db_release.migration_history WHERE version = '20261231_02' AND result = 'success')
            """)
            assert not await conn.fetchval("SELECT EXISTS(SELECT FROM public.user_account)")
            dept = await conn.fetchval(
                "SELECT dept_code FROM public.department WHERE is_active AND dept_code NOT IN ('PUBLIC','ALL_EMP') ORDER BY dept_code LIMIT 1"
            )
            assert dept
            uid, login, password = uuid4(), "end" + uuid4().hex[:14], secrets.token_urlsafe(24)
            await conn.execute(
                """INSERT INTO public.user_account
                     (user_id, login_id, email, name, auth_provider, status, dept_code, role, password_hash, access_end_date)
                   VALUES ($1, $2, $3, 'End-date fixture', 'local', 'active', $4, 'admin',
                           public.crypt($5, public.gen_salt('bf', 4)), (now() AT TIME ZONE 'Asia/Seoul')::date)""",
                uid, login, f"{login}@example.invalid", dept, password,
            )

            async with asyncpg.create_pool(**opts, user="rag_auth", min_size=1, max_size=2) as pool:
                service = LoginService(pool, secrets.token_bytes(32))

                async def set_days(delta):
                    await conn.execute(
                        "UPDATE public.user_account SET access_end_date = (now() AT TIME ZONE 'Asia/Seoul')::date + $2::int WHERE user_id = $1",
                        uid, delta,
                    )

                # Same day: login, observe, and renewal all succeed.
                tok = await service.verify(login, password, "127.0.0.81", trace_id="end-date-ok")
                assert (await service.session(tok, observe=True))["user_id"] == uid
                assert (await service.session(tok))["user_id"] == uid

                # Next day before 03:00 batch: login refused with 0 new sessions.
                await set_days(-1)
                before_sessions = await conn.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE user_id = $1", uid)
                try:
                    await service.verify(login, password, "127.0.0.81", trace_id="end-date-denied")
                except ApiError as err:
                    assert (err.http_status, err.code) == (403, "ACCOUNT_EXPIRED")
                else:
                    raise AssertionError("Expired LOCAL account logged in")
                assert await conn.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE user_id = $1", uid) == before_sessions

                # Existing session is neither extended nor kept active on touch or observe.
                for observe in (False, True):
                    await set_days(0)
                    active_tok = await service.verify(login, password, "127.0.0.81", trace_id="end-date-reuse")
                    snap = dict(await conn.fetchrow(
                        "SELECT session_id, last_seen, expires_at FROM upmutok_auth.session WHERE token_hash = $1",
                        digest(active_tok),
                    ))
                    await set_days(-1)
                    try:
                        await service.session(active_tok, observe=observe)
                    except ApiError as err:
                        assert (err.http_status, err.code) == (403, "ACCOUNT_EXPIRED")
                    else:
                        raise AssertionError(f"Expired LOCAL session succeeded (observe={observe})")
                    after = await conn.fetchrow(
                        "SELECT token_hash, revoked_at, last_seen, expires_at FROM upmutok_auth.session WHERE session_id = $1",
                        snap["session_id"],
                    )
                    assert after["token_hash"] is None and after["revoked_at"] is not None
                    assert (after["last_seen"], after["expires_at"]) == (snap["last_seen"], snap["expires_at"])

                # Logout remains available after expiration.
                await set_days(0)
                out_tok = await service.verify(login, password, "127.0.0.81", trace_id="end-date-logout")
                out_id = await conn.fetchval("SELECT session_id FROM upmutok_auth.session WHERE token_hash = $1", digest(out_tok))
                await set_days(-1)
                await service.logout(out_tok)
                assert await conn.fetchval("SELECT token_hash IS NULL AND revoked_at IS NOT NULL FROM upmutok_auth.session WHERE session_id = $1", out_id)
                await denied(service.verify(login, password, "127.0.0.81", trace_id="end-date-after"), ApiError)
                print("PASS latest schema LOCAL access_end_date enforcement")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
