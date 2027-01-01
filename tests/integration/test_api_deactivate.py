"""계정을 그 자리에서 끄기(23차 75줄, 17차 58 ~ 60줄): 바로 막히고, 고른 까닭이 퇴사자 폐기까지 그대로 이어지고, 꺼진 채로 까닭을 고침.
실제 PostgreSQL + `rag_app`(API) · `rag_batch`(새벽 작업) · `rag_pipeline`(폐기의 고르기 · 접수 앱)."""
import asyncio
import itertools
from datetime import datetime, time, timedelta

import asyncpg
import pytest
from account_rules import Person, may_touch
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from jobs_common import caller
from roles_common import add, audits, put, two_apps, uid
from test_account_end_date import every_way
from test_api_account_ends import back, day, end, found, people
from test_api_accounts import GIVEN_BACK, MADE, RULES, code, only
from test_company_view_rules import PEOPLE, both_apps
from test_jobs_accounts import _Of, chosen, night

from rag_api.audit import later
from rag_api.settings.account_lock import lock_accounts
from rag_shared.current_version import KST, today_kst

EVERY = {"security": None, "on_leave": None, "resigned": day(31)}  # 까닭 → 오늘 끄면 지워지는 날(기본 30일을 온전히 기다림)


async def close(client, actor: str, target, cause: str = "security", **more) -> tuple[int, dict]:
    r = await client.post(f"/admin/v1/accounts/{uid(target) if isinstance(target, str) else target}/deactivate", headers={"x-actor": actor}, json={"cause": cause, **more})
    return r.status_code, r.json()


def test_the_next_request_is_stopped_everywhere_and_the_login_ends(monkeypatch):
    """로그인한 채로 두 앱의 어느 길도. 세션은 로그인 모듈의 트리거(기준 DB 에 들어 있음)가 같은 트랜잭션에서 끊음(18차 68 · 69줄)."""
    async def run():
        async with both_apps(monkeypatch) as (owner, client, intake):
            who = PEOPLE["emp_fin"].user_id
            await owner.execute("INSERT INTO upmutok_auth.session (user_id, token_hash, expires_at) VALUES ($1, decode(repeat('ab', 32), 'hex'), now() + interval '1 hour')", who)
            assert (403, "ACCOUNT_INACTIVE") not in await every_way(client, intake, "emp_fin")
            status, body = await close(client, "company_admin", who, reason="메일로 비밀번호가 새었음")
            assert (status, body["status"], body["access_end_date"], body["personal_data_removal_on"]) == (200, "INACTIVE", None, None)
            assert await every_way(client, intake, "emp_fin") == {(403, "ACCOUNT_INACTIVE")}
            assert await owner.fetchval("SELECT revoked_at IS NOT NULL AND token_hash IS NULL FROM upmutok_auth.session")
            [line] = await audits(owner, "deactivate")
            assert line == {"actor": PEOPLE["company_admin"].user_id, "target": who, "reason": "security", "note": "메일로 비밀번호가 새었음", "trace_id": line["trace_id"]}
    asyncio.run(run())


@pytest.mark.parametrize("rules", RULES)
def test_who_closes_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 여섯 × 대상의 역할 × 켜진 · 꺼진 계정. 목록의 `can` 과 문이 같은 답. 인사팀장은 종료일을 씀(23차 75줄)."""
    actors = [Person("company_admin", "COMPANY_ADMIN"), Person("admin", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"), Person("staff", "EMPLOYEE")]

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=MADE, account_permissions=RULES[rules])
            for person in (*actors, Person("company_admin-2", "COMPANY_ADMIN"), Person("admin-2", "ADMIN"), Person("target", "EMPLOYEE", "FIN")):
                await add(owner, person.name, person.role.lower(), person.dept)
            done = {True: 0, False: 0}
            for actor, role, status in itertools.product(actors, MADE["roles"], ("ACTIVE", "INACTIVE")):
                await owner.execute("DELETE FROM auth_audit_log WHERE action = 'deactivate'")
                await owner.execute("UPDATE user_account SET role = $2, status = $3 WHERE user_id = $1", uid("target"), role.lower(), status.lower())
                want = may_touch(RULES[rules], MADE, actor, Person("target", role, "FIN"), "deactivate")
                r = await client.get("/admin/v1/accounts", headers={"x-actor": actor.name}, params={"status": status, "q": "target"})
                [listed] = [item["can"] for item in r.json().get("accounts", [])] or [[]]
                assert (code(*await close(client, actor.name, "target")), "deactivate" in listed) == ("ok" if want else "ROLE_REQUIRED", want), (actor, role, status)
                assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("target")) == ("inactive" if want else status.lower())
                assert len(await audits(owner, "deactivate")) == want
                done[want] += 1
            assert done[True] and done[False]
            await later.drain()
            assert {line["via"] for line in await audits(owner, "acl_denied")} == {"account_deactivate"}
            if rules == "기본":
                assert not [role for role in MADE["roles"] if may_touch(RULES[rules], MADE, actors[2], Person("t", role), "deactivate")]
    asyncio.run(run())


def test_what_is_refused_and_why(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, account_permissions=GIVEN_BACK)
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("staff", "employee"))
            await add(owner, "waits", "employee", status="pending")
            assert code(*await close(client, "company_admin", "company_admin")) == code(*await close(client, "admin", "admin")) == "OWN_ACCOUNT"
            assert code(*await close(client, "admin", "company_admin")) == "ROLE_REQUIRED"
            status, body = await close(client, "company_admin", "admin")
            assert code(status, body) == "LAST_HOLDER" and "비밀번호를 바꾸" in body["error"]["message"]  # 혼자인 사람의 계정이 샜을 때의 길
            assert [(await close(client, "admin", name))[0] for name in ("waits", "nobody")] == [404, 404]
            for wrong in ("퇴사", "access_end_date_expired", "", None, ["resigned"]):
                assert (await close(client, "admin", "staff", wrong))[0] == 422, wrong
            assert (await client.post(f"/admin/v1/accounts/{uid('staff')}/deactivate", headers={"x-actor": "admin"}, json={"reason": "resigned"})).status_code == 422  # 글로는 안 받음
            assert (await close(client, "admin", "staff", reason="담당 900101-1234567"))[0] == 400
            assert not await audits(owner, "deactivate")
            # 종료일이 있는 사람만 남기는 것도 막음. 이미 끝난 사람을 끄는 것은 줄어드는 것이 없음
            await add(owner, "admin-2", "admin")
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("admin-2"), today_kst() + timedelta(days=9))
            assert code(*await close(client, "company_admin", "admin")) == "LAST_HOLDER" and code(*await close(client, "company_admin", "admin-2")) == "ok"
            await add(owner, "admin-3", "admin")
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("admin"), today_kst() - timedelta(days=1))
            assert code(*await close(client, "company_admin", "admin")) == "ok"
    asyncio.run(run())


def test_the_written_words_never_replace_the_chosen_cause(monkeypatch):
    """검토 P2-1: 까닭과 적은 글이 바뀌면 휴직한 사람의 값이 지워지거나 퇴사한 사람의 값이 남음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("a", "employee"), ("b", "employee"))
            assert (await close(client, "company_admin", "a", "on_leave", reason="resigned"))[1]["personal_data_removal_on"] is None
            assert (await close(client, "company_admin", "b", "resigned"))[1]["personal_data_removal_on"] == day(31)
            assert [(line["reason"], line["note"]) for line in await audits(owner, "deactivate")] == [("on_leave", "resigned"), ("resigned", None)]
            assert (await end(client, "company_admin", "company_admin", None))[0] == 200  # 다른 일의 적은 글은 그대로 `reason`
    asyncio.run(run())


def test_the_day_of_each_cause_is_told_before_closing(monkeypatch):
    """목록이 까닭마다 지워지는 날을 알리고(검토 P2-3) 그대로 됨. 회사가 바꾼 설정도 다시 시작하지 않고. 끌 수 있는 사람이 없으면 비어 있음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("hr", "dept_manager"))

            async def told(actor: str = "company_admin") -> dict:
                body = (await client.get("/admin/v1/accounts", headers={"x-actor": actor})).json()
                return {item["cause"]: item["personal_data_removal_on"] for item in body["deactivate_causes"]}
            policy = {"enabled": True, "reasons": ["access_end_date_expired", "resigned"], "wait_days": 30, "min_digits": 8, "max_documents": 20}
            for n, (change, want) in enumerate((({}, EVERY), ({"reasons": ["access_end_date_expired"]}, dict.fromkeys(EVERY)), ({"reasons": ["security"], "wait_days": 0}, {**dict.fromkeys(EVERY), "security": day(1)}),
                                                ({"enabled": False}, dict.fromkeys(EVERY)))):
                if n:
                    assert (await put(client, "company_admin", "offboarding_purge", policy | change, n - 1))[0] == 200
                assert await told() == want
                for cause in EVERY:
                    await add(owner, f"{cause}-{n}", "employee")
                    assert (await close(client, "company_admin", f"{cause}-{n}", cause))[1]["personal_data_removal_on"] == want[cause]
            assert await told("hr") == {}
    asyncio.run(run())


def test_from_closing_through_a_corrected_cause_to_the_purge(monkeypatch, capsys):
    """폐기가 실제로 고르는 사람이 화면이 알린 날과 같음. 퇴사 → 휴직은 안 지우고, 휴직 → 퇴사는 고친 날부터 셈. 다시 켤 필요가 없음(검토 P2-2)."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            db = _Of(await owner.fetchval("SELECT 'postgresql://rag_app@127.0.0.1:' || inet_server_port() || '/' || current_database()"))
            names = ("leak", "leave", "quit", "quit-then-leave", "leave-then-quit", "expired-then-leave", "back")
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), *((name, "employee") for name in names))
            for name, cause in zip(names, ("security", "on_leave", "resigned", "resigned", "on_leave", None, "resigned"), strict=True):
                if cause:
                    assert (await close(client, "company_admin", name, cause))[0] == 200
            assert (await end(client, "company_admin", "expired-then-leave", day(-1)))[0] == 200
            await night(owner, caller(db, monkeypatch, capsys), done=1)  # 실제 rag_batch. 이미 꺼진 계정은 건드리지 않음
            await owner.execute("UPDATE auth_audit_log SET created_at = created_at - interval '10 days' WHERE action = 'deactivate'")
            for name, cause in (("quit-then-leave", "on_leave"), ("leave-then-quit", "resigned"), ("expired-then-leave", "on_leave")):
                for _ in range(2):  # 같은 까닭을 다시 보내면 200 이고 감사는 없음
                    status, body = await close(client, "company_admin", name, cause, reason="까닭을 고침")
                    assert (status, body["status"]) == (200, "INACTIVE")
            assert (await back(client, "company_admin", "back"))[0] == 200
            assert len(await audits(owner, "deactivate")) == len(names) + 3
            shown = {name: item["personal_data_removal_on"] for name, item in (await found(client, "company_admin", status="INACTIVE")).items()}
            assert shown == {**dict.fromkeys(names[:-1]), "quit": day(21), "leave-then-quit": day(31)}

            def at(days: int) -> datetime:
                return datetime.combine(today_kst() + timedelta(days=days), time(1), KST)
            assert await chosen(db, at(20)) == set() and await chosen(db, at(21)) == await chosen(db, at(30)) == {uid("quit")}
            assert await chosen(db, at(31)) == await chosen(db, at(300)) == {uid("quit"), uid("leave-then-quit")}
    asyncio.run(run())


def test_two_people_closing_at_the_same_time(monkeypatch):
    """서로를 끄면 한 명은 남고, 한 사람을 같은 까닭으로 둘이 끄면 감사는 한 줄."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            for n in range(5):
                a, b, s = f"a{n}", f"b{n}", f"s{n}"
                await people(owner, (a, "company_admin"), (b, "company_admin"), (s, "employee"))
                same = await asyncio.gather(close(client, a, s, "resigned"), close(client, b, s, "resigned"))
                assert [code(*one) for one in same] == ["ok", "ok"] and len([line for line in await audits(owner, "deactivate") if line["target"] == uid(s)]) == 1
                assert sorted(code(*one) for one in await asyncio.gather(close(client, a, b), close(client, b, a))) == ["ROLE_REQUIRED", "ok"]
                assert await owner.fetchval("SELECT count(*) FROM user_account WHERE role = 'company_admin' AND status = 'active'") == 1
                await owner.execute("UPDATE user_account SET status = 'inactive'")
    asyncio.run(run())


def test_what_a_person_chose_while_waiting_behind_the_night_is_the_last_word(monkeypatch):
    """화면의 바꾸기가 잠금을 기다리는 사이에 새벽 작업이 그 계정을 끔: 감사의 때가 앞서면 고른 "휴직"이 지고 퇴사로 지워짐."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("one", "employee"))
            await owner.execute("UPDATE user_account SET access_end_date = $1 WHERE user_id = $2", today_kst() - timedelta(days=1), uid("one"))
            port, name = await owner.fetchrow("SELECT inet_server_port(), current_database()")
            waits = await asyncpg.connect(f"postgresql://rag_app@127.0.0.1:{port}/{name}")
            try:
                async with waits.transaction():
                    await lock_accounts(waits)
                    asked = asyncio.create_task(close(client, "company_admin", "one", "on_leave"))
                    async with asyncio.timeout(10):
                        while not await owner.fetchval("SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))"):
                            await asyncio.sleep(0.01)
                    await owner.fetchval("SELECT fn_deactivate_expired_accounts()")
                status, body = await asked
            finally:
                await waits.close()
            assert (status, body["personal_data_removal_on"]) == (200, None)
            assert [line["reason"] for line in await audits(owner, "deactivate")] == ["access_end_date_expired", "on_leave"]
            # 서버 시계가 틀려 앞날의 때로 남은 일이 있으면 끝없이 돌지 않고 멈춤
            await owner.execute("INSERT INTO auth_audit_log (target_user_id, action, detail_json, created_at) VALUES ($1, 'deactivate', '{}', now() + interval '1 hour')", uid("one"))
            assert (await close(client, "company_admin", "one", "resigned"))[0] == 503
    asyncio.run(run())


def test_closing_first_leaves_nothing_for_the_night(monkeypatch, capsys):
    """종료일이 지난 사람을 새벽 작업과 겹쳐 끔: 어느 쪽이 먼저든 계정은 한 번 꺼지고 마지막 까닭은 사람이 고른 것."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            db = _Of(await owner.fetchval("SELECT 'postgresql://rag_app@127.0.0.1:' || inet_server_port() || '/' || current_database()"))
            await people(owner, ("company_admin", "company_admin"), ("one", "employee"), ("two", "employee"))
            await owner.execute("UPDATE user_account SET access_end_date = $1 WHERE user_id = ANY($2::uuid[])", today_kst() - timedelta(days=1), [uid("one"), uid("two")])
            await close(client, "company_admin", "one", "on_leave")
            await night(owner, caller(db, monkeypatch, capsys), done=1)
            assert [line["reason"] for line in await audits(owner, "deactivate") if line["target"] == uid("one")] == ["on_leave"]
            assert (await close(client, "company_admin", "two", "on_leave"))[1]["personal_data_removal_on"] is None
            assert [line["reason"] for line in await audits(owner, "deactivate") if line["target"] == uid("two")] == ["access_end_date_expired", "on_leave"]
    asyncio.run(run())
