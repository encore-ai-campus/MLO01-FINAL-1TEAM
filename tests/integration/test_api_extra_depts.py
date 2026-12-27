"""겸직 부서를 넣고 빼는 API(23차 120줄, 25차 36 · 38줄)와, 겸직으로 다른 부서 A급이 열리는 바꾸기의 문("A급을 누가 읽는지는 대표이사만 정함", 12-27 사용자). 실제 PostgreSQL + `rag_app`."""
import asyncio
import itertools
import random

import pytest
from account_rules import Person, may_touch
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, roles_with, two_apps, uid
from test_api_account_ends import back, day, end, found, people
from test_api_accounts import HEAD, LEAD, RULES, change, code, only
from test_api_dept_access import field, lend, reads, take_back

from rag_api.audit import later

B, A = "/api/v1/documents/V-LGL-B", "/api/v1/documents/V-LGL-A"
GATED = roles_with(DIVISION_HEAD=HEAD, TEAM_LEAD=LEAD, OPENER={"name": "비서실", "can": ["open_extra_a"]}, WIDE={"name": "실장", "grade_a": ["own_dept", "extra_depts"]})
WIDEST = {"rules": [{"who": {"roles": ["ADMIN", "DEPT_MANAGER", "TEAM_LEAD"]}, "roles": ["*"], "actions": ["change_role", "set_end_date", "reactivate", "deactivate", "set_extra_depts", "grant_dept"]}]}


async def also(client, actor: str, target: str, plus=(), minus=(), **more) -> tuple[int, dict]:
    r = await client.patch(f"/admin/v1/accounts/{uid(target)}/extra-depts", headers={"x-actor": actor}, json={"add": list(plus), "remove": list(minus), **more})
    return r.status_code, r.json()


async def extras(owner, name: str) -> list[str]:
    return await owner.fetchval("SELECT extra_depts FROM user_account WHERE user_id = $1", uid(name))


def test_a_second_department_opens_what_the_role_reads(monkeypatch):
    """부서 관리자는 A · B급, 사원은 B급까지(서비스 기획서 v2.0 46줄). 빼면 다음 요청부터 안 보임."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"))
            await add(owner, "mgr", "dept_manager", "FIN")
            await add(owner, "staff", "employee", "FIN")
            for actor, name, grade_a in (("ceo", "mgr", 200), ("admin", "staff", 404)):
                assert [await reads(client, name, url) for url in (B, A)] == [404, 404]
                status, body = await also(client, actor, name, ["LGL"], reason="겸임 010-1234-5678")
                assert (status, body["extra_depts"], "set_extra_depts" in body["can"]) == (200, ["LGL"], True)
                assert [await reads(client, name, url) for url in (B, A)] == [200, grade_a]
                assert (await also(client, actor, name, ["LGL"], ["OPS"]))[0] == 200  # 이미 있는 것을 더하고 없는 것을 뺌: 감사 없음
                assert (await also(client, "admin", name, (), ["LGL"]))[0] == 200  # 거두기는 막지 않음
                assert [await reads(client, name, url) for url in (B, A)] == [404, 404]
            lines = await audits(owner, "role_dept_change")
            assert [(line["actor"], line["target"], line["from_extra_depts"], line["to_extra_depts"]) for line in lines] == [
                (uid("ceo"), uid("mgr"), [], ["LGL"]), (uid("admin"), uid("mgr"), ["LGL"], []), (uid("admin"), uid("staff"), [], ["LGL"]), (uid("admin"), uid("staff"), ["LGL"], [])]
            assert set(lines[0]) == {"actor", "target", "from_extra_depts", "to_extra_depts", "reason", "trace_id"} and "1234" not in lines[0]["reason"]
    asyncio.run(run())


@pytest.mark.parametrize("rules", RULES)
def test_who_adds_a_department_to_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 여덟 × 대상의 역할. 겸직 부서의 A급이 열리는 역할은 `open_extra_a` 가 있어야 하고, 목록의 `can` 도 같은 답."""
    actors = [Person("ceo", "CEO"), Person("admin", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"), Person("opener", "OPENER"), Person("staff", "EMPLOYEE")]
    company = RULES[rules] | {"rules": [*RULES[rules]["rules"], *([{"who": {"roles": ["OPENER"]}, "roles": ["*"], "actions": ["set_extra_depts"]}] if rules != "0줄" else [])]}

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=GATED, account_permissions=company)
            for person in (*actors, Person("ceo-2", "CEO"), Person("target", "EMPLOYEE", "FIN")):
                await add(owner, person.name, person.role.lower(), person.dept)
            seen = set()
            for actor, role in itertools.product(actors, GATED["roles"]):
                await owner.execute("UPDATE user_account SET role = $2, extra_depts = '{}' WHERE user_id = $1", uid("target"), role.lower())
                may, opens = may_touch(company, GATED, actor, Person("target", role, "FIN"), "set_extra_depts"), "extra_depts" in GATED["roles"][role].get("grade_a", [])
                want = "ROLE_REQUIRED" if not may else "SYSTEM_ADMIN" if role == "ADMIN" else "ROLE_REQUIRED" if opens and actor.role not in ("CEO", "OPENER") else "ok"
                r = await client.get("/admin/v1/accounts", headers={"x-actor": actor.name}, params={"q": "target"})
                [listed] = [item["can"] for item in r.json().get("accounts", [])] or [[]]
                got = code(*await also(client, actor.name, "target", ["LGL"]))
                assert (got, "set_extra_depts" in listed) == (want, want == "ok"), (actor, role)
                assert await extras(owner, "target") == (["LGL"] if want == "ok" else [])
                seen.add((want, may))
            assert seen >= {("ok", True), ("ROLE_REQUIRED", False)} and (rules != "기본" or ("ROLE_REQUIRED", True) in seen)
            await later.drain()
            assert {line["via"] for line in await audits(owner, "acl_denied")} == {"account_extra_depts"}
    asyncio.run(run())


def test_what_is_refused_and_why(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"))
            await add(owner, "staff", "employee", "FIN", extra=("OPS",))
            for dept in ("NO_SUCH", "OLD_DEPT", "COMMON", "ALL_EMP", "FIN"):
                assert field(await also(client, "admin", "staff", [dept])) == (422, "add"), dept
            assert field(await also(client, "admin", "staff")) == field(await also(client, "admin", "staff", ["LGL"], ["LGL"])) == (422, "add")
            assert code(*await also(client, "ceo", "admin", ["LGL"])) == "SYSTEM_ADMIN"  # CHECK 의 500 이 아님
            assert code(*await also(client, "ceo", "ceo", ["LGL"])) == code(*await also(client, "admin", "admin", (), ["LGL"], reason="x")).replace("ok", "OWN_ACCOUNT") == "OWN_ACCOUNT"
            assert (await also(client, "admin", "nobody", ["LGL"]))[0] == 404
            await owner.execute("UPDATE user_account SET extra_depts = '{OLD_DEPT,OPS}' WHERE user_id = $1", uid("staff"))
            assert code(*await also(client, "admin", "staff", ["OLD_DEPT", "LGL"])) == "ok"  # 이미 있는 폐지된 부서는 다시 묻지 않음
            assert (await also(client, "admin", "staff", (), ["OLD_DEPT"]))[1]["extra_depts"] == ["OPS", "LGL"]
            # 꺼진 계정: 빼기만
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid("staff"))
            assert (await also(client, "admin", "staff", ["HR"]))[0] == 404
            assert "set_extra_depts" in (await found(client, "admin", status="INACTIVE"))["staff"]["can"]
            status, body = await also(client, "admin", "staff", (), ["OPS", "LGL"])
            assert (status, body["status"], body["extra_depts"], "set_extra_depts" in body["can"]) == (200, "INACTIVE", [], False)
    asyncio.run(run())


def test_the_same_department_lent_for_a_time_is_taken_back_with_it(monkeypatch):
    """남겨 두면 겸직을 빼도 B급이 계속 보임(검토 P3-4). 다른 부서의 것은 그대로."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("admin", "admin"))
            await add(owner, "staff", "employee", "FIN")
            lent = [(await lend(client, "admin", "staff", dept, last=last, valid_from=first))[1]["dept_grants"][-1]["grant_id"] for dept, first, last in (("LGL", day(0), day(2)), ("LGL", day(5), day(6)), ("OPS", day(7), day(8)))]
            assert [g["dept_code"] for g in (await also(client, "admin", "staff", ["LGL"]))[1]["dept_grants"]] == ["OPS"]
            assert (await audits(owner, "role_dept_change"))[-1]["revoked_grant_ids"] == lent[:2]
            assert await owner.fetchval("SELECT array_agg(revoked_by) FROM user_dept_grant WHERE revoked_at IS NOT NULL") == [uid("admin")] * 2
            assert (await reads(client, "staff", B), (await also(client, "admin", "staff", (), ["LGL"]))[0], await reads(client, "staff", B)) == (200, 200, 404)
    asyncio.run(run())


def test_two_people_editing_the_same_list_do_not_bring_back_what_was_taken(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"))
            for n in range(5):
                await add(owner, f"s{n}", "employee", "FIN", extra=("LGL",))
                both = await asyncio.gather(also(client, "ceo", f"s{n}", (), ["LGL"]), also(client, "admin", f"s{n}", ["OPS"]))
                assert [code(*one) for one in both] == ["ok", "ok"] and await extras(owner, f"s{n}") == ["OPS"]
                same = await asyncio.gather(also(client, "ceo", f"s{n}", ["HR"]), also(client, "admin", f"s{n}", ["HR"]))
                assert [code(*one) for one in same] == ["ok", "ok"]
            assert len(await audits(owner, "role_dept_change")) == 5 * 3
    asyncio.run(run())


# --- 겸직으로 다른 부서 A급이 열리는 바꾸기 -----------------------------------------------------------------------
def test_an_appointment_does_not_open_grade_a_through_an_earlier_second_department(monkeypatch):
    """검토 P1-1 의 길: 사원에게 겸직(B급까지) → 남이 부서 관리자로 올림. 어느 쪽이 나중이든 나중 것이 막히고, 막힌 것은 남지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"), ("hr", "dept_manager"))
            for name in ("one", "two"):
                await add(owner, name, "employee", "FIN")
            assert code(*await also(client, "admin", "one", ["LGL"])) == "ok"
            for actor in ("admin", "hr"):
                assert code(*await change(client, actor, "one", "DEPT_MANAGER")) == "ROLE_REQUIRED"
            assert code(*await change(client, "admin", "two", "DEPT_MANAGER")) == "ok"
            assert code(*await also(client, "admin", "two", ["LGL"])) == "ROLE_REQUIRED"
            assert [await reads(client, name, A) for name in ("one", "two")] == [404, 404]
            await later.drain()
            assert [(line["via"], line["from_role"], line.get("to_role"), line.get("add")) for line in await audits(owner, "acl_denied") if line.get("via", "").startswith("account_")] == [
                ("account_role", "employee", "dept_manager", None), ("account_role", "employee", "dept_manager", None), ("account_extra_depts", "dept_manager", None, ["LGL"])]
            assert len(await audits(owner, "role_dept_change")) == 2
            # 대표이사가 연 뒤: 낮추고 빼는 것은 되고, 다른 부서를 더하거나 낮춘 것을 되돌리는 것은 다시 대표이사의 일
            assert code(*await change(client, "ceo", "one", "DEPT_MANAGER")) == "ok" and await reads(client, "one", A) == 200
            assert code(*await also(client, "admin", "one", ["OPS"])) == "ROLE_REQUIRED"
            assert code(*await end(client, "admin", "one", day(9))) == "ok"  # A급이 이미 열린 사람의 다른 일은 그대로
            assert code(*await change(client, "admin", "one", "EMPLOYEE")) == "ok" and code(*await change(client, "admin", "one", "DEPT_MANAGER")) == "ROLE_REQUIRED"
    asyncio.run(run())


def test_bringing_an_account_back_opens_its_departments_again(monkeypatch):
    """되살리기와 지난 종료일 늦추기도 같은 문. 겸직을 먼저 빼면 시스템 관리자도 됨."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"))
            for name in ("one", "two", "late"):
                await add(owner, name, "dept_manager", "FIN", extra=("LGL",))
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = ANY($1::uuid[])", [uid("one"), uid("two")])
            shown = {who: (await found(client, who, status="INACTIVE"))["one"]["can"] for who in ("ceo", "admin")}
            assert ["reactivate" in can for can in shown.values()] == [True, False] and "set_extra_depts" in shown["admin"]
            assert code(*await back(client, "admin", "one")) == "ROLE_REQUIRED" and code(*await back(client, "ceo", "one")) == "ok"
            assert code(*await also(client, "admin", "two", (), ["LGL"])) == code(*await back(client, "admin", "two")) == "ok"
            assert code(*await end(client, "admin", "late", day(-1))) == "ok"
            assert code(*await end(client, "admin", "late", day(5))) == "ROLE_REQUIRED" and code(*await end(client, "ceo", "late", day(5))) == "ok"
    asyncio.run(run())


@pytest.mark.parametrize("seed", range(6))
def test_no_order_of_changes_by_people_without_the_work_opens_grade_a_elsewhere(monkeypatch, seed):
    """시스템 관리자 둘, 인사팀장, 팀장이 권한을 끝까지 넓힌 채 아무 차례로 이어서 바꿈. 주 부서 밖 A급은 한 번도 열리지 않고, 바꾸기는 실제로 여럿 됨."""
    rnd, done = random.Random(seed), {}

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "setter", "ceo")
            assert (await put(client, "setter", "roles", GATED))[0] == 200
            await people(owner, ("a1", "admin"), ("a2", "admin"), ("hr", "dept_manager"), ("lead", "team_lead"))
            assert (await put(client, "a1", "account_permissions", WIDEST))[0] == 200
            for name in ("x", "y"):
                await add(owner, name, "employee", "FIN")
            asks = {
                "역할": lambda who, whom: change(client, who, whom, rnd.choice(["DEPT_MANAGER", "DEPT_MANAGER", "WIDE", "EMPLOYEE", "TEAM_LEAD"])),
                "겸직": lambda who, whom: also(client, who, whom, *rnd.choice([(["LGL"], []), (["OPS", "LGL"], []), ([], ["LGL"]), (["OPS"], ["LGL"])])),
                "종료일": lambda who, whom: end(client, who, whom, rnd.choice([None, day(-1), day(3)])),
                "되살리기": lambda who, whom: back(client, who, whom),
                "한시": lambda who, whom: lend(client, who, whom),
            }
            for step in range(120):
                name, whom = rnd.choice(list(asks)), rnd.choice("xy")
                got = code(*await asks[name](rnd.choice(["a1", "a2", "hr", "lead"]), whom))
                done[name, got] = done.get((name, got), 0) + 1
                if rnd.random() < .04:
                    await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid(whom))
                for row in await owner.fetch("SELECT name FROM user_account WHERE name IN ('role-x', 'role-y') AND status = 'active'"):  # 꺼진 계정은 로그인하지 못함
                    assert await reads(client, row["name"].removeprefix("role-"), A) in (403, 404), (step, name, whom, row["name"])
            assert done["역할", "ok"] and done["겸직", "ok"] and done.get(("겸직", "ROLE_REQUIRED"), 0) + done.get(("역할", "ROLE_REQUIRED"), 0) > 0, done
    asyncio.run(run())


def test_the_company_gives_the_work_to_another_role(monkeypatch):
    """`roles` 는 전사 관리자만 고치므로 스스로 열지 못하고, 받은 역할은 그 자리에서 함."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("ceo", "ceo"), ("admin", "admin"))
            await add(owner, "mgr", "dept_manager", "FIN")
            given = roles_with(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a", "edit_permissions", "open_extra_a"]})
            assert (await put(client, "admin", "roles", given))[0] == 403
            assert code(*await also(client, "admin", "mgr", ["LGL"])) == "ROLE_REQUIRED"
            assert (await put(client, "ceo", "roles", given))[0] == 200
            assert code(*await also(client, "admin", "mgr", ["LGL"])) == "ok" and await reads(client, "mgr", A) == 200
            assert code(*await take_back(client, "admin", "mgr", str(uid("x")))) == "NOT_FOUND"
    asyncio.run(run())
