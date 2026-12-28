"""새벽 작업 `deactivate_expired`(실제 `rag_batch`)와 그 뒤: 종료일 → 막힘 → 꺼짐 → 기다림 → 퇴사자 폐기(실제 `rag_pipeline`)가 고름, 그 사이에 되살리면 고르지 않음."""
import asyncio
import json
from datetime import datetime, time, timedelta

import asyncpg
import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from jobs_common import caller, wait_blocked
from roles_common import add, audits, two_apps, uid
from test_api_account_ends import back, day, end, found
from test_api_rate_limits import isolated_db

from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.offboarding.accounts import RECORDS_SQL, STATUS_SQL, Rule, choose
from rag_shared.audit import last_account_events
from rag_shared.current_version import KST, today_kst
from rag_shared.policy_settings import DEFAULTS

TODAY = "(now() AT TIME ZONE 'Asia/Seoul')::date"


class _Of:
    """두 앱이 쓰는 DB 의 주소."""
    def __init__(self, app_dsn: str) -> None:
        self.app_dsn = app_dsn

    def dsn(self, role: str) -> str:
        return self.app_dsn.replace("rag_app", role)


async def night(owner, call, *, done: int) -> None:
    assert await call("deactivate_expired") == (jobs.OK, done, 0)


async def chosen(db, when: datetime) -> set:
    """`when` 의 밤에 폐기가 고르는 사람. 작업이 부르는 것과 같은 읽기와 판정, 실제 `rag_pipeline` 계정."""
    conn = await asyncpg.connect(db.dsn("rag_pipeline"))
    try:
        rule = Rule.of(DEFAULTS["offboarding_purge"], when - timedelta(days=400), when)
        records = {row["user_id"]: row for row in await conn.fetch(RECORDS_SQL)}
        events = await last_account_events(conn, rule.since)
        statuses = {r["user_id"]: r["status"] for r in await conn.fetch(STATUS_SQL, [*records, *(e.user_id for e in events)])}
        return set(choose(records, events, statuses, rule).ready)
    finally:
        await conn.close()


def test_from_the_end_date_to_the_purge_and_back(monkeypatch, capsys, caplog):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            db = _Of(await owner.fetchval("SELECT 'postgresql://rag_app@127.0.0.1:' || inet_server_port() || '/' || current_database()"))
            call = caller(db, monkeypatch, capsys)
            for name, role in (("company_admin", "company_admin"), ("hr", "dept_manager"), ("leaves", "employee"), ("returns", "employee"), ("stays", "employee")):
                await add(owner, name, role)
            assert (await end(client, "hr", "leaves", day(0)))[0] == (await end(client, "hr", "stays", day(1)))[0] == 200
            await night(owner, call, done=0)  # 마지막 날의 새벽
            for name in ("leaves", "returns"):
                assert (await end(client, "hr", name, day(-1)))[0] == 200
                assert (await client.get("/api/v1/ui/context", headers={"x-actor": name})).json()["error"]["code"] == "ACCOUNT_EXPIRED"
            await night(owner, call, done=2)
            await night(owner, call, done=0)
            assert sorted((line["target"], line["actor"], line["reason"], line["access_end_date"], line["source"]) for line in await audits(owner, "deactivate")) == sorted(
                (uid(name), None, "access_end_date_expired", day(-1), "rag_batch_0300") for name in ("leaves", "returns"))
            assert not [name for name in ("leaves", "returns") if str(uid(name)) in capsys.readouterr().out + caplog.text.replace(f"/accounts/{uid(name)}", "")]
            # 화면이 알린 날에 폐기가 고르고 그 전날에는 고르지 않음
            shown = (await found(client, "company_admin", status="INACTIVE"))["leaves"]["personal_data_removal_on"]
            assert shown == day(31)
            last = datetime.combine(today_kst() + timedelta(days=31), time(1), KST)
            assert await chosen(db, last) == {uid("leaves"), uid("returns")} and await chosen(db, last - timedelta(days=1)) == set()
            assert (await back(client, "company_admin", "returns", None))[0] == 200
            assert await chosen(db, last) == {uid("leaves")}
            # 다시 끝나면 그때부터 다시 기다림
            assert (await end(client, "hr", "returns", day(-1)))[0] == 200
            await night(owner, call, done=1)
            assert await chosen(db, last) == {uid("leaves"), uid("returns")}
    asyncio.run(run())


@pytest.mark.parametrize("saved", [True, False], ids=["연장이 저장됨", "연장이 되돌아감"])
def test_an_extension_saved_first_keeps_the_account_open(monkeypatch, capsys, saved):
    """작업이 연장을 기다렸다가 저장된 값으로 다시 봄."""
    async def run():
        async with isolated_db() as db:
            await add(db.owner, "one")
            await db.owner.execute(f"UPDATE user_account SET access_end_date = {TODAY} - 1 WHERE user_id = $1", uid("one"))
            call = caller(db, monkeypatch, capsys)
            app = await asyncpg.connect(db.dsn("rag_app"))
            held = app.transaction()
            await held.start()
            await app.execute(f"UPDATE user_account SET access_end_date = {TODAY} + 30 WHERE user_id = $1", uid("one"))
            task = asyncio.create_task(call("deactivate_expired"))
            await wait_blocked(db.owner, "deactivate_expired", task)
            await (held.commit() if saved else held.rollback())
            assert await task == (jobs.OK, 0 if saved else 1, 0)
            assert await db.owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("one")) == ("active" if saved else "inactive")
            assert len(await audits(db.owner, "deactivate")) == (0 if saved else 1)
            await app.close()
    asyncio.run(run())


def test_the_batch_account_changes_an_account_only_through_the_function():
    async def run():
        async with isolated_db() as db:
            conn = await asyncpg.connect(db.dsn("rag_batch"))
            for sql in ("UPDATE user_account SET status = 'active' WHERE false", "UPDATE user_account SET access_end_date = NULL WHERE false", "INSERT INTO auth_audit_log (action) VALUES ('deactivate')"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(sql)
            await conn.close()
            for role in ("rag_app", "rag_pipeline"):
                conn = await asyncpg.connect(db.dsn(role))
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.fetchval("SELECT public.fn_deactivate_expired_accounts()")
                await conn.close()
    asyncio.run(run())


def test_login_records_older_than_a_year_leave_and_the_login_audit_stays(monkeypatch, capsys):
    """17차 84 · 85줄. 실제 `rag_batch`, 기준 DB 에 든 로그인 모듈의 표와 함수."""
    async def run():
        async with isolated_db() as db:
            await add(db.owner, "one")
            call = caller(db, monkeypatch, capsys)
            for days in (366, 364, 0):
                await db.owner.execute("INSERT INTO upmutok_auth.session (user_id, created_at, last_seen, expires_at, revoked_at) SELECT $1, t - interval '1 hour', t - interval '1 hour', t, t"
                                       " FROM (SELECT now() - make_interval(days => $2)) AS x(t)", uid("one"), days)
                await db.owner.execute("INSERT INTO upmutok_auth.login_failure (identifier_key, created_at, request_kind, failed_count, window_started_at) SELECT decode(repeat('ab', 32), 'hex'), t, 'login', 1, t"
                                       " FROM (SELECT now() - make_interval(days => $1)) AS x(t)", days)
                await db.owner.execute("INSERT INTO upmutok_auth.ip_limit (address, created_at, is_allowed) VALUES ('10.0.0.1', now() - make_interval(days => $1), true)", days)
            await db.owner.execute("INSERT INTO upmutok_auth.session (user_id, created_at, last_seen, expires_at, token_hash) VALUES ($1, now() - interval '400 days', now(), now() + interval '1 hour', decode(repeat('cd', 32), 'hex'))",
                                   uid("one"))  # 오래 쓰고 있는 세션
            await db.owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, created_at) VALUES ('login', $1, now() - interval '1 day')", uid("one"))
            for _ in range(2):
                assert await call("purge_login_records") == (jobs.OK, 0, 0)
                assert [await db.owner.fetchval(f"SELECT count(*) FROM {table}") for table in ("upmutok_auth.session", "upmutok_auth.login_failure", "upmutok_auth.ip_limit")] == [3, 2, 2]
            assert await db.owner.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE revoked_at IS NULL") == 1 and len(await audits(db.owner, "login")) == 1
    asyncio.run(run())


def test_a_server_without_the_login_module_is_told_apart_from_a_broken_one(monkeypatch, capsys):
    async def run():
        async with isolated_db() as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_batch"))

            async def night_line() -> tuple[int, str | None]:
                capsys.readouterr()
                status = await asyncio.to_thread(jobs.main, ["purge_login_records"])
                return status, json.loads(capsys.readouterr().out.strip().splitlines()[-1]).get("login_module")
            await db.owner.execute("REVOKE EXECUTE ON FUNCTION upmutok_auth.purge_expired_records() FROM rag_batch")
            assert (await night_line())[0] != jobs.OK
            await db.owner.execute("DROP FUNCTION upmutok_auth.purge_expired_records()")
            assert (await night_line())[0] != jobs.OK
            await db.owner.execute("DROP SCHEMA upmutok_auth CASCADE")
            assert await night_line() == (jobs.OK, "absent")
    asyncio.run(run())
