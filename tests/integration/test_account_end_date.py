"""이용 종료일이 지난 계정과 꺼진 계정은 어느 길로도 들어오지 못함(23차 66 · 73줄, 18차 69줄). 실제 PostgreSQL + `rag_app` · `rag_pipeline`."""
import asyncio
import logging
import os
from uuid import UUID

import asyncpg
import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, two_apps, uid
from test_api_rate_limits import isolated_db
from test_company_view_rules import both_apps
from view_rules import person

from rag_api import main as api_main
from rag_api.settings.account_lock import current_actor
from rag_pipeline import main as pipe_main
from rag_pipeline.store_gone import CannotMark, can_mark
from rag_shared.account_state import is_usable
from rag_shared.audit import record_once_a_day
from rag_shared.auth_context import AuthContext
from rag_shared.logs import JsonFormatter

UPLOAD = "/admin/v1/ingestion/uploads"
SEARCH = {"query": "출장비 정산 기준"}
TODAY = "(now() AT TIME ZONE 'Asia/Seoul')::date"


async def ends(owner, name: str, days: int | None) -> None:
    """오늘(한국)에서 며칠 뒤가 마지막 날인지. None 이면 기한 없음."""
    await owner.execute(f"UPDATE user_account SET access_end_date = {TODAY} + $2::int WHERE user_id = $1", uid(name), days)


async def clock(owner, at: str) -> None:
    """새 연결부터 DB 의 `statement_timestamp()` 를 `at` 으로. 이름만 가려 우리 SQL 이 보는 시각만 바뀜."""
    db = await owner.fetchval("SELECT quote_ident(current_database())")
    await owner.execute(f"CREATE FUNCTION public.statement_timestamp() RETURNS timestamptz LANGUAGE sql STABLE AS $$ SELECT '{at}'::timestamptz $$")
    await owner.execute(f"ALTER DATABASE {db} SET search_path = public, pg_catalog")


def answer(response) -> tuple[int, str | None]:
    return response.status_code, response.json().get("error", {}).get("code") if response.content else None


async def every_way(client, intake, name: str) -> set[tuple[int, str | None]]:
    """로그인한 채로 들어오는 길: 공개 검색 · 원문 · 화면 정보 · 관리 화면 · 올리기 · 진행 상태."""
    who = {"x-actor": name}
    return {answer(r) for r in (
        await client.post("/api/v1/search/documents", headers=who, json=SEARCH), await client.get("/api/v1/documents/V-HUB-D", headers=who),
        await client.get("/api/v1/ui/context", headers=who), await client.get("/admin/v1/accounts", headers=who),
        await intake.post(UPLOAD, headers=who, data={"mode": "new"}, files={"file": ("a.md", b"x")}), await intake.get(f"{UPLOAD}/{UUID(int=5)}", headers=who),
        await intake.get(f"{UPLOAD}/{UUID(int=5)}/events", headers=who))}


def test_the_last_day_is_open_and_the_next_day_is_closed_on_every_way(monkeypatch, caplog):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, intake):
            await add(owner, "boss", "company_admin")
            for days in (None, 0, 1):
                await ends(owner, "boss", days)
                assert not {(403, "ACCOUNT_EXPIRED"), (403, "ACCOUNT_INACTIVE")} & await every_way(client, intake, "boss"), days
            with caplog.at_level(logging.INFO):
                await ends(owner, "boss", -1)
                assert await every_way(client, intake, "boss") == {(403, "ACCOUNT_EXPIRED")}
                assert await every_way(client, intake, "boss") == {(403, "ACCOUNT_EXPIRED")}
            # 되풀이해 불러도 두 앱을 합쳐 하루에 한 줄, 종료일이 바뀌면 새 줄
            [line] = await audits(owner, "acl_denied")
            last = str(await owner.fetchval("SELECT access_end_date FROM user_account WHERE user_id = $1", uid("boss")))
            assert line == {"actor": uid("boss"), "target": None, "via": "account", "reason": "account_expired", "access_end_date": last, "actor_role": "company_admin", "trace_id": line["trace_id"]}
            await ends(owner, "boss", -2)
            await asyncio.gather(*(every_way(client, intake, "boss") for _ in range(3)))
            assert len(await audits(owner, "acl_denied")) == 2
            await owner.execute("UPDATE auth_audit_log SET created_at = created_at - interval '1 day' WHERE action = 'acl_denied'")
            await every_way(client, intake, "boss")
            assert len(await audits(owner, "acl_denied")) == 3
            assert str(uid("boss")) not in "\n".join(JsonFormatter("test").format(rec) for rec in caplog.records if rec.name.startswith("rag_"))
    asyncio.run(run())


def test_requests_stopped_at_the_same_moment_leave_one_line_without_waiting():
    async def run():
        async with isolated_db() as db:
            await add(db.owner, "one")
            detail = {"via": "account", "reason": "account_expired", "access_end_date": "2027-01-01", "actor_role": "employee", "trace_id": "t"}
            first, second = await asyncpg.connect(db.dsn("rag_app")), await asyncpg.connect(db.dsn("rag_pipeline"))
            async with asyncio.timeout(5):
                async with first.transaction():  # 아직 저장하지 않은 한 줄
                    await record_once_a_day(first, uid("one"), detail, None)
                    await record_once_a_day(second, uid("one"), detail, None)
                await record_once_a_day(second, uid("one"), detail, None)
            assert len(await audits(db.owner, "acl_denied")) == 1
            await first.close()
            await second.close()
    asyncio.run(run())


@pytest.mark.parametrize("at, days, closed", [("2027-03-02 23:59:59.999+09", "2027-03-02", False), ("2027-03-03 00:00:00+09", "2027-03-02", True), ("2027-03-02 14:59:59+00", "2027-03-02", False),
                                              ("2027-03-02 15:00:00+00", "2027-03-02", True)])
def test_the_day_turns_at_midnight_in_seoul_whatever_the_zone_of_the_connection(at, days, closed):
    async def run():
        async with isolated_db() as db:
            await add(db.owner, "one")
            await db.owner.execute("UPDATE user_account SET access_end_date = $2::text::date WHERE user_id = $1", uid("one"), days)
            await clock(db.owner, at)
            for role in ("rag_app", "rag_pipeline"):
                for zone in ("UTC", "Asia/Seoul", "America/Los_Angeles"):
                    conn = await asyncpg.connect(db.dsn(role), server_settings={"timezone": zone})
                    try:
                        assert await is_usable(conn, uid("one")) is not closed
                    finally:
                        await conn.close()
    asyncio.run(run())


def test_an_account_that_is_closed_or_gone_is_stopped_and_one_that_waits_is_not(monkeypatch):
    """로그인 모듈이 아직 승인된 사람이라고 말해도 계정의 지금 상태를 따름. 승인 전 · 거절된 계정은 공개 문서를 봄(22차 43줄)."""
    async def run():
        said = {}

        async def sign_in(request) -> AuthContext:
            return said["ctx"].model_copy(update={"active_pack": request.app.state.settings_snapshot.active_pack})
        async with both_apps(monkeypatch, sign_in) as (owner, client, intake):
            await add(owner, "off", "employee", status="inactive")
            for name in ("off", "nobody-at-all"):
                said["ctx"] = person("EMPLOYEE", "HR", user=uid(name))
                assert await every_way(client, intake, name) == {(403, "ACCOUNT_INACTIVE")}
            assert await audits(owner, "acl_denied") == []
            for status, stored in (("PENDING", "pending"), ("REVISION_REQ", "revision_requested"), ("REJECTED", "rejected")):
                await add(owner, stored, status=stored)
                await ends(owner, stored, -5)
                said["ctx"] = person("EMPLOYEE", "HR", user=uid(stored), status=status)
                r = await client.post("/api/v1/search/documents", json=SEARCH)
                assert r.status_code == 200 and (await client.get("/api/v1/documents/V-HUB-D")).status_code == 200
    asyncio.run(run())


def test_nothing_opens_when_the_account_cannot_be_read(monkeypatch, caplog):
    """연결이 모두 나가 있거나 표를 읽지 못하면 시간 안에 503."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, intake):
            await add(owner, "boss", "company_admin")
            for app in (client._transport.app, intake._transport.app):
                app.state.account_timeout_s = 0.3
                pool = app.state.pool
                held = [await pool.acquire() for _ in range(pool.get_max_size())]
                try:
                    http_client, path = (client, "/api/v1/ui/context") if app is client._transport.app else (intake, f"{UPLOAD}/{UUID(int=5)}")
                    async with asyncio.timeout(3):
                        assert answer(await http_client.get(path, headers={"x-actor": "boss"})) == (503, "SERVICE_UNAVAILABLE")
                finally:
                    for conn in held:
                        await pool.release(conn)
            await owner.execute("REVOKE SELECT (access_end_date) ON user_account FROM rag_app, rag_pipeline")
            assert await every_way(client, intake, "boss") == {(503, "SERVICE_UNAVAILABLE")}
    asyncio.run(run())


def test_a_line_that_cannot_be_written_does_not_open_the_door(monkeypatch, caplog):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, intake):
            await add(owner, "boss", "company_admin")
            await ends(owner, "boss", -1)
            await owner.execute("CREATE FUNCTION public.no_audit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'no' USING ERRCODE = '42501'; END $$")
            await owner.execute("CREATE TRIGGER no_audit BEFORE INSERT ON auth_audit_log FOR EACH ROW EXECUTE FUNCTION public.no_audit()")
            with caplog.at_level(logging.ERROR):
                assert await every_way(client, intake, "boss") == {(403, "ACCOUNT_EXPIRED")}
            assert "audit.write_failed" in {getattr(rec, "event", None) for rec in caplog.records}
    asyncio.run(run())


def test_a_slow_audit_does_not_hide_the_reason(monkeypatch, caplog):
    """감사 표가 잠겨도(분기를 떼는 동안) 403 이고, 쓰지 못한 것은 알림."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "boss", "company_admin")
            await ends(owner, "boss", -1)
            client._transport.app.state.account_timeout_s = 0.5
            async with owner.transaction():
                await owner.execute("LOCK TABLE auth_audit_log IN ACCESS EXCLUSIVE MODE")
                async with asyncio.timeout(5):
                    assert answer(await client.get("/api/v1/ui/context", headers={"x-actor": "boss"})) == (403, "ACCOUNT_EXPIRED")
            assert "audit.write_failed" in {getattr(rec, "event", None) for rec in caplog.records}
    asyncio.run(run())


def test_an_expired_person_does_not_save_or_ask_for_a_purge_while_waiting(monkeypatch):
    """문을 지난 뒤 기다리는 사이에 끝난 사람: 저장할 때 다시 읽음. 명령을 부르는 사람도 같음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "boss", "company_admin")
            pool = client._transport.app.state.pool
            async with owner.transaction():
                await owner.execute("SELECT pg_advisory_xact_lock(1, hashtext('account-roles'))")
                waiting = asyncio.create_task(put(client, "boss", "account_permissions", {"rules": []}))
                async with asyncio.timeout(10):
                    while not await owner.fetchval("SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))"):
                        await asyncio.sleep(0.02)
                await owner.execute(f"UPDATE user_account SET access_end_date = {TODAY} - 1 WHERE user_id = $1", uid("boss"))
            status, _body = await waiting
            assert status == 403
            async with pool.acquire() as conn:
                ctx = AuthContext(principal_type="user", user_id=uid("boss"), status="ACTIVE", role="COMPANY_ADMIN", active_pack="base", snapshot_at="2027-01-01T00:00:00+09:00")
                assert await current_actor(conn, ctx) is None
            with pytest.raises(CannotMark, match="이용 종료일이 지나지"):
                await can_mark(owner, uid("boss"))
            await ends(owner, "boss", 0)
            await can_mark(owner, uid("boss"))
    asyncio.run(run())


def test_both_apps_take_their_own_time_limit_and_do_not_start_before_the_increment(monkeypatch):
    """두 앱을 실제로 켬. 칸이 없거나 읽을 수 없는 DB 에서는 증분의 이름과 함께 멈춤."""
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "2.5")
    monkeypatch.setenv("PIPE_AUTH_TIMEOUT_S", "1.5")

    async def refuses(app) -> None:
        with pytest.raises(RuntimeError, match="20261231_02"):
            async with app.router.lifespan_context(app):
                pass

    async def run():
        async with two_apps(monkeypatch) as (owner, client, intake):
            api, pipe = client._transport.app, intake._transport.app
            assert (api.state.account_timeout_s, pipe.state.account_timeout_s) == (2.5, 1.5)
            pipe_dsn = os.environ["DATABASE_URL"]
            for change in ("REVOKE SELECT (access_end_date) ON user_account FROM rag_app, rag_pipeline", "ALTER TABLE user_account DROP COLUMN access_end_date"):
                await owner.execute(change)
                monkeypatch.setenv("DATABASE_URL", pipe_dsn.replace("rag_pipeline", "rag_app"))
                await refuses(api_main.create_app())
                monkeypatch.setenv("DATABASE_URL", pipe_dsn)
                await refuses(pipe_main.create_app())
    asyncio.run(run())
