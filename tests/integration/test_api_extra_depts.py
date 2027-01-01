"""겸직 부서를 넣고 빼는 API(23차 120줄, 25차 36 · 38줄)와, 겸직으로 다른 부서 A급이 열리는 바꾸기의 문(A급을 누가 읽는지는 전사 관리자만 정함, 12-27 사용자). 실제 PostgreSQL + `rag_app`."""
import asyncio
import itertools
import random
from datetime import timedelta

import pytest
from account_rules import Person, may_touch
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, roles_with, two_apps, uid
from test_api_account_ends import back, day, end, found, people
from test_api_accounts import DEFAULT_RULES, GIVEN_BACK, HEAD, LEAD, RULES, change, code, only
from test_api_deactivate import close
from test_api_dept_access import field, lend, reads, take_back

from rag_api.audit import later
from rag_shared import metrics
from rag_shared.current_version import today_kst
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.document_view_permissions import VIEW_WORDS

B, A = "/api/v1/documents/V-LGL-B", "/api/v1/documents/V-LGL-A"
GATED = roles_with(DIVISION_HEAD=HEAD, TEAM_LEAD=LEAD, OPENER={"name": "비서실", "can": ["open_extra_a"]}, WIDE={"name": "실장", "grade_a": ["own_dept", "extra_depts"]})
WIDEST = {"rules": [{"who": {"roles": ["ADMIN", "DEPT_MANAGER", "TEAM_LEAD"]}, "roles": ["*"], "actions": ["change_role", "set_end_date", "reactivate", "deactivate", "set_extra_depts", "grant_dept"]}]}

SEEN = {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"},
                  {"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE", "WIDE", "TEAM_LEAD"]}, "allowed_depts": list(VIEW_WORDS)}], "hide_answers_citing_levels": []}


async def also(client, actor: str, target: str, plus=(), minus=(), **more) -> tuple[int, dict]:
    r = await client.patch(f"/admin/v1/accounts/{uid(target)}/extra-depts", headers={"x-actor": actor}, json={"add": list(plus), "remove": list(minus), **more})
    return r.status_code, r.json()


async def extras(owner, name: str) -> list[str]:
    return await owner.fetchval("SELECT extra_depts FROM user_account WHERE user_id = $1", uid(name))


def test_a_second_department_opens_what_the_role_reads(monkeypatch):
    """부서 관리자는 A · B급, 사원은 B급까지(서비스 기획서 v2.0 46줄). 빼면 다음 요청부터 안 보임."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            await add(owner, "mgr", "dept_manager", "FIN")
            await add(owner, "staff", "employee", "FIN")
            for actor, name, grade_a in (("company_admin", "mgr", 200), ("hr", "staff", 404)):
                assert [await reads(client, name, url) for url in (B, A)] == [404, 404]
                status, body = await also(client, actor, name, ["LGL"], reason="겸임 010-1234-5678")
                assert (status, body["extra_depts"], "set_extra_depts" in body["can"]) == (200, ["LGL"], True)
                assert [await reads(client, name, url) for url in (B, A)] == [200, grade_a]
                assert (await also(client, actor, name, ["LGL"], ["OPS"]))[0] == 200  # 이미 있는 것을 더하고 없는 것을 뺌: 감사 없음
                assert (await also(client, "hr", name, (), ["LGL"]))[0] == 200  # 거두기는 막지 않음
                assert [await reads(client, name, url) for url in (B, A)] == [404, 404]
            lines = await audits(owner, "role_dept_change")
            assert [(line["actor"], line["target"], line["from_extra_depts"], line["to_extra_depts"]) for line in lines] == [
                (uid("company_admin"), uid("mgr"), [], ["LGL"]), (uid("hr"), uid("mgr"), ["LGL"], []), (uid("hr"), uid("staff"), [], ["LGL"]), (uid("hr"), uid("staff"), ["LGL"], [])]
            assert set(lines[0]) == {"actor", "target", "from_extra_depts", "to_extra_depts", "reason", "trace_id"} and "1234" not in lines[0]["reason"]
    asyncio.run(run())


@pytest.mark.parametrize("rules", RULES)
def test_who_adds_a_department_to_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 여덟 × 대상의 역할. 겸직 부서의 A급이 열리는 역할은 `open_extra_a` 가 있어야 하고, 목록의 `can` 도 같은 답."""
    actors = [Person("company_admin", "COMPANY_ADMIN"), Person("admin", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"), Person("opener", "OPENER"), Person("staff", "EMPLOYEE")]
    company = RULES[rules] | {"rules": [*RULES[rules]["rules"], *([{"who": {"roles": ["OPENER"]}, "roles": ["*"], "actions": ["set_extra_depts"]}] if rules != "0줄" else [])]}

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=GATED, account_permissions=company)
            for person in (*actors, Person("company_admin-2", "COMPANY_ADMIN"), Person("target", "EMPLOYEE", "FIN")):
                await add(owner, person.name, person.role.lower(), person.dept)
            seen = set()
            for actor, role in itertools.product(actors, GATED["roles"]):
                await owner.execute("UPDATE user_account SET role = $2, extra_depts = '{}' WHERE user_id = $1", uid("target"), role.lower())
                may, opens = may_touch(company, GATED, actor, Person("target", role, "FIN"), "set_extra_depts"), "extra_depts" in GATED["roles"][role].get("grade_a", [])
                want = "ROLE_REQUIRED" if not may else "SYSTEM_ADMIN" if role == "ADMIN" else "OPENS_EXTRA_A" if opens and actor.role not in ("COMPANY_ADMIN", "OPENER") else "ok"
                r = await client.get("/admin/v1/accounts", headers={"x-actor": actor.name}, params={"q": "target"})
                [listed] = [item["can"] for item in r.json().get("accounts", [])] or [[]]
                got = code(*await also(client, actor.name, "target", ["LGL"]))
                assert (got, "set_extra_depts" in listed) == (want, want == "ok"), (actor, role)
                assert await extras(owner, "target") == (["LGL"] if want == "ok" else [])
                seen.add((want, may))
            assert seen >= {("ok", True), ("ROLE_REQUIRED", False)} and (rules != "기본" or ("OPENS_EXTRA_A", True) in seen)
            await later.drain()
            assert {line["via"] for line in await audits(owner, "acl_denied")} == {"account_extra_depts"}
    asyncio.run(run())


def test_what_is_refused_and_why(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            await add(owner, "staff", "employee", "FIN", extra=("OPS",))
            for dept in ("NO_SUCH", "OLD_DEPT", "COMMON", "ALL_EMP", "FIN"):
                assert field(await also(client, "hr", "staff", [dept])) == (422, "add"), dept
            assert field(await also(client, "hr", "staff")) == field(await also(client, "hr", "staff", ["LGL"], ["LGL"])) == (422, "add")
            assert code(*await also(client, "company_admin", "admin", ["LGL"])) == "SYSTEM_ADMIN"  # CHECK 의 500 이 아님
            assert code(*await also(client, "company_admin", "company_admin", ["LGL"])) == code(*await also(client, "hr", "hr", ["LGL"])) == "OWN_ACCOUNT"
            assert (await also(client, "hr", "nobody", ["LGL"]))[0] == 404
            await owner.execute("UPDATE user_account SET extra_depts = '{OLD_DEPT,OPS}' WHERE user_id = $1", uid("staff"))
            assert code(*await also(client, "hr", "staff", ["OLD_DEPT", "LGL"])) == "ok"  # 이미 있는 폐지된 부서는 다시 묻지 않음
            assert (await also(client, "hr", "staff", (), ["OLD_DEPT"]))[1]["extra_depts"] == ["OPS", "LGL"]
            for plus, minus in ((["HR"], []), ([], ["OPS"])):  # 겸직은 인사 발령이라 시스템 관리자의 일이 아님
                assert code(*await also(client, "admin", "staff", plus, minus)) == "ROLE_REQUIRED"
            # 꺼진 계정: 빼기만
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid("staff"))
            assert (await also(client, "hr", "staff", ["HR"]))[0] == 404
            assert "set_extra_depts" in (await found(client, "hr", status="INACTIVE"))["staff"]["can"]
            status, body = await also(client, "hr", "staff", (), ["OPS", "LGL"])
            assert (status, body["status"], body["extra_depts"], "set_extra_depts" in body["can"]) == (200, "INACTIVE", [], False)
    asyncio.run(run())


def test_the_same_department_lent_for_a_time_is_taken_back_with_it(monkeypatch):
    """남겨 두면 겸직을 빼도 B급이 계속 보임(검토 P3-4). 다른 부서의 것은 그대로."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("hr", "dept_manager"))
            await add(owner, "staff", "employee", "FIN")
            lent = [(await lend(client, "company_admin", "staff", dept, last=last, valid_from=first))[1]["dept_grants"][-1]["grant_id"] for dept, first, last in (("LGL", day(0), day(2)), ("LGL", day(5), day(6)), ("OPS", day(7), day(8)))]
            assert [g["dept_code"] for g in (await also(client, "hr", "staff", ["LGL"]))[1]["dept_grants"]] == ["OPS"]
            assert (await audits(owner, "role_dept_change"))[-1]["revoked_grant_ids"] == lent[:2]
            assert await owner.fetchval("SELECT array_agg(revoked_by) FROM user_dept_grant WHERE revoked_at IS NOT NULL") == [uid("hr")] * 2
            assert (await reads(client, "staff", B), (await also(client, "hr", "staff", (), ["LGL"]))[0], await reads(client, "staff", B)) == (200, 200, 404)
    asyncio.run(run())


def test_two_people_editing_the_same_list_do_not_bring_back_what_was_taken(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            for n in range(5):
                await add(owner, f"s{n}", "employee", "FIN", extra=("LGL",))
                both = await asyncio.gather(also(client, "company_admin", f"s{n}", (), ["LGL"]), also(client, "hr", f"s{n}", ["OPS"]))
                assert [code(*one) for one in both] == ["ok", "ok"] and await extras(owner, f"s{n}") == ["OPS"]
                same = await asyncio.gather(also(client, "company_admin", f"s{n}", ["HR"]), also(client, "hr", f"s{n}", ["HR"]))
                assert [code(*one) for one in same] == ["ok", "ok"]
            assert len(await audits(owner, "role_dept_change")) == 5 * 3
    asyncio.run(run())


# --- 겸직으로 다른 부서 A급이 열리는 바꾸기 -----------------------------------------------------------------------
def test_an_appointment_does_not_open_grade_a_through_an_earlier_second_department(monkeypatch):
    """검토 P1-1 의 길: 사원에게 겸직(B급까지) → 남이 부서 관리자로 올림. 어느 쪽이 나중이든 나중 것이 막히고, 막힌 것은 남지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            for name in ("one", "two"):
                await add(owner, name, "employee", "FIN")
            assert code(*await also(client, "hr", "one", ["LGL"])) == "ok"
            for actor, want in (("admin", "ROLE_REQUIRED"), ("hr", "OPENS_EXTRA_A")):
                assert code(*await change(client, actor, "one", "DEPT_MANAGER")) == want
            assert code(*await change(client, "hr", "two", "DEPT_MANAGER")) == "ok"
            assert code(*await also(client, "hr", "two", ["LGL"])) == "OPENS_EXTRA_A"
            assert [await reads(client, name, A) for name in ("one", "two")] == [404, 404]
            await later.drain()
            assert [(line["via"], line["from_role"], line.get("to_role"), line.get("add")) for line in await audits(owner, "acl_denied") if line.get("opens_extra_a")] == [
                ("account_role", "employee", "dept_manager", None), ("account_extra_depts", "dept_manager", None, ["LGL"])]
            assert len(await audits(owner, "role_dept_change")) == 2
            # 전사 관리자가 연 뒤: 낮추고 빼는 것은 되고, 다른 부서를 더하거나 낮춘 것을 되돌리는 것은 다시 전사 관리자의 일
            assert code(*await change(client, "company_admin", "one", "DEPT_MANAGER")) == "ok" and await reads(client, "one", A) == 200
            assert code(*await also(client, "hr", "one", ["OPS"])) == "OPENS_EXTRA_A"
            assert code(*await end(client, "company_admin", "one", day(9))) == "ok"  # 끝을 앞당기는 것은 그대로
            assert code(*await change(client, "hr", "one", "EMPLOYEE")) == "ok" and code(*await change(client, "hr", "one", "DEPT_MANAGER")) == "OPENS_EXTRA_A"
    asyncio.run(run())


def test_bringing_an_account_back_opens_its_departments_again(monkeypatch):
    """되살리기와 지난 종료일 늦추기도 같은 문. 인사팀장이 겸직을 먼저 빼면 시스템 관리자도 됨."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            admin_ends = {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["set_end_date", "reactivate"]}, *DEFAULT_RULES["rules"]]}
            assert (await put(client, "company_admin", "account_permissions", admin_ends))[0] == 200
            for name in ("one", "two", "late"):
                await add(owner, name, "dept_manager", "FIN", extra=("LGL",))
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = ANY($1::uuid[])", [uid("one"), uid("two")])
            shown = {who: (await found(client, who, status="INACTIVE"))["one"]["can"] for who in ("company_admin", "admin")}
            assert ["reactivate" in can for can in shown.values()] == [True, False] and ["set_extra_depts" in can for can in shown.values()] == [True, False]
            assert code(*await back(client, "admin", "one")) == "OPENS_EXTRA_A" and code(*await back(client, "company_admin", "one")) == "ok"
            assert code(*await also(client, "hr", "two", (), ["LGL"])) == code(*await back(client, "admin", "two")) == "ok"
            assert code(*await end(client, "admin", "late", day(-1))) == "ok"
            assert code(*await end(client, "admin", "late", day(5))) == "OPENS_EXTRA_A" and code(*await end(client, "company_admin", "late", day(5))) == "ok"
    asyncio.run(run())


def test_the_last_day_somebody_set_is_not_taken_away_by_another(monkeypatch):
    """A급이 열린 채로 끝을 늦추는 것도 여는 것: 앞당기기는 되고, 겸직이 없거나 A급이 안 열리는 사람의 연장은 그대로."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            assert (await put(client, "company_admin", "account_permissions", GIVEN_BACK))[0] == 200
            await add(owner, "mgr", "dept_manager", "FIN", extra=("LGL", "OPS"))
            await add(owner, "plain", "dept_manager", "FIN")
            await add(owner, "staff", "employee", "FIN", extra=("LGL",))
            for name in ("mgr", "plain", "staff"):
                assert code(*await end(client, "company_admin", name, day(3))) == "ok"
                want = "OPENS_EXTRA_A" if name == "mgr" else "ok"
                assert [code(*await end(client, "admin", name, last)) for last in (day(4), None, day(2), day(3))] == [want, want, "ok", want], name
            assert await owner.fetchval("SELECT access_end_date FROM user_account WHERE user_id = $1", uid("mgr")) == today_kst() + timedelta(days=2)
            assert code(*await end(client, "company_admin", "mgr", None)) == "ok" and code(*await end(client, "admin", "mgr", day(9))) == "ok"
            assert code(*await also(client, "hr", "mgr", (), ["LGL", "OPS"])) == code(*await end(client, "admin", "mgr", None)) == "ok"
    asyncio.run(run())


def test_someone_stopped_is_told_what_to_do_and_a_stopped_change_is_not_counted(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            admin_ends = {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["set_end_date"]}, *DEFAULT_RULES["rules"]]}
            assert (await put(client, "company_admin", "account_permissions", admin_ends))[0] == 200
            assert (await put(client, "company_admin", "roles", roles_with(OPENER=GATED["roles"]["OPENER"])))[0] == 200
            await add(owner, "mgr", "dept_manager", "FIN", extra=("OPS", "LGL"))
            await add(owner, "staff", "employee", "FIN", extra=("LGL",))
            await add(owner, "plain", "dept_manager", "FIN")
            counted, real = [], metrics.audit_written
            monkeypatch.setattr(metrics, "audit_written", lambda action, reason: (counted.append(action), real(action, reason)))
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("mgr"), today_kst())
            status, body = await end(client, "admin", "mgr", None)
            assert (status, body["error"]["code"], body["error"]["detail"]) == (403, "ROLE_REQUIRED", {"reason": "OPENS_EXTRA_A", "depts": ["LGL", "OPS"]})
            assert body["error"]["message"] == "이 바꾸기로 겸직 부서(LGL, OPS)의 A급 문서가 열리거나 더 오래 열립니다. 전사 관리자 · 비서실에게 요청해 주세요."  # 겸직을 못 빼는 사람에게 빼라고 하지 않음
            raising = (await change(client, "hr", "staff", "DEPT_MANAGER"))[1]["error"]["message"]
            assert raising == "이 바꾸기로 겸직 부서(LGL)의 A급 문서가 열리거나 더 오래 열립니다. 겸직 부서를 먼저 빼거나, 전사 관리자 · 비서실에게 요청해 주세요."
            adding = (await also(client, "hr", "plain", ["LGL"]))[1]["error"]["message"]
            assert "먼저 빼거나" not in adding and adding.endswith("전사 관리자 · 비서실에게 요청해 주세요.")
            await later.drain()
            assert counted == ["acl_denied"] * 3 and await audits(owner, "role_dept_change") == []
            assert [line["opens_extra_a"] for line in await audits(owner, "acl_denied") if line.get("via") in ("account_end_date", "account_extra_depts")] == [["LGL", "OPS"], ["LGL"]]
            # 누르기 전에도 앎: 지금 역할이나 줄 수 있는 역할에서 A급이 열리는 사람
            for who, blocked in (("admin", {"mgr"}), ("hr", {"mgr", "staff"})):  # 사원을 부서 관리자로 올릴 수 있는 사람에게만 사원도
                assert {name for name, item in (await found(client, who)).items() if item["extra_a_blocked"]} & {"admin", "hr", "mgr", "staff", "plain"} == blocked
            assert not any(item["extra_a_blocked"] for item in (await found(client, "company_admin")).values())
    asyncio.run(run())


def test_an_account_past_its_last_day_takes_no_new_department(monkeypatch):
    """아니면 A급이 안 열린 채로 쌓였다가, 남이 종료일을 늦출 때 함께 열림."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"))
            await add(owner, "bare", "employee", "FIN")
            await add(owner, "held", "dept_manager", "FIN", extra=("OPS",))
            await owner.execute("UPDATE user_account SET access_end_date = $1 WHERE name IN ('role-bare', 'role-held')", today_kst() - timedelta(days=1))
            listed = await found(client, "company_admin")
            assert ["set_extra_depts" in listed[name]["can"] for name in ("bare", "held")] == [False, True]
            assert [code(*await also(client, who, name, ["LGL"])) for who in ("hr", "company_admin") for name in ("bare", "held")] == ["ACCOUNT_EXPIRED"] * 4
            assert (await also(client, "hr", "held", (), ["OPS"]))[1]["extra_depts"] == []
            assert await extras(owner, "bare") == [] and code(*await end(client, "company_admin", "bare", day(0))) == code(*await also(client, "hr", "bare", ["LGL"])) == "ok"
    asyncio.run(run())


@pytest.mark.parametrize("seed", range(6))
def test_no_order_of_changes_by_people_without_the_work_opens_grade_a_elsewhere(monkeypatch, seed):
    """시스템 관리자 둘, 인사팀장, 팀장이 권한을 끝까지 넓힌 채 아무 차례로 이어서 바꿈. 주 부서 밖 A급은 한 번도 열리지 않고, 바꾸기는 실제로 여럿 됨."""
    rnd, done = random.Random(seed), {}

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "setter", "company_admin")
            assert (await put(client, "setter", "roles", GATED))[0] == 200
            assert (await put(client, "setter", "document_view_permissions", SEEN))[0] == 200  # 아니면 만든 역할은 문이 없어도 A급을 못 봄
            await people(owner, ("a1", "admin"), ("a2", "admin"), ("hr", "dept_manager"), ("lead", "team_lead"))
            assert (await put(client, "setter", "account_permissions", WIDEST))[0] == 200
            for name in ("x", "y"):
                await add(owner, name, "employee", "FIN")
            asks = {
                "역할": lambda who, whom: change(client, who, whom, rnd.choice(["DEPT_MANAGER", "DEPT_MANAGER", "WIDE", "EMPLOYEE", "TEAM_LEAD"])),
                "겸직": lambda who, whom: also(client, who, whom, *rnd.choice([(["LGL"], []), (["OPS", "LGL"], []), ([], ["LGL"]), (["OPS"], ["LGL"])])),
                "종료일": lambda who, whom: end(client, who, whom, rnd.choice([None, day(-1), day(3)])),
                "되살리기": lambda who, whom: back(client, who, whom),
                "끄기": lambda who, whom: close(client, who, whom),
                "한시": lambda who, whom: lend(client, who, whom),
            }
            for step in range(120):
                [name], whom = rnd.choices(list(asks), (4, 4, 1, 3, 1, 1)), rnd.choice("xy")
                got = code(*await asks[name](rnd.choice(["a1", "a2", "hr", "lead"]), whom))
                done[name, got] = done.get((name, got), 0) + 1
                for row in await owner.fetch("SELECT name FROM user_account WHERE name IN ('role-x', 'role-y') AND status = 'active'"):  # 꺼진 계정은 로그인하지 못함
                    assert await reads(client, row["name"].removeprefix("role-"), A) in (403, 404), (step, name, whom, row["name"])
            assert done["역할", "ok"] and done["겸직", "ok"] and done.get(("겸직", "OPENS_EXTRA_A"), 0) + done.get(("역할", "OPENS_EXTRA_A"), 0) > 0, done
    asyncio.run(run())


def test_the_company_gives_the_work_to_another_role(monkeypatch):
    """`roles` 는 전사 관리자만 고치므로 스스로 열지 못하고, 받은 역할은 그 자리에서 함."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"))
            await add(owner, "mgr", "dept_manager", "FIN")
            assert code(*await also(client, "admin", "mgr", ["LGL"])) == "ROLE_REQUIRED"  # 기본값에서 겸직은 인사팀장
            assert (await put(client, "company_admin", "account_permissions", GIVEN_BACK))[0] == 200
            given = roles_with(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a", "edit_permissions", "open_extra_a"]})
            assert (await put(client, "admin", "roles", given))[0] == 403
            assert code(*await also(client, "admin", "mgr", ["LGL"])) == "OPENS_EXTRA_A"
            assert (await put(client, "company_admin", "roles", given))[0] == 200
            assert code(*await also(client, "admin", "mgr", ["LGL"])) == "ok" and await reads(client, "mgr", A) == 200
            assert code(*await take_back(client, "admin", "mgr", str(uid("x")))) == "NOT_FOUND"
    asyncio.run(run())


def test_hold_dept_cannot_be_added_to_extra_depts(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("hr", "dept_manager"))
            await add(owner, "staff", "employee", "FIN", extra=("OPS",))
            await owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES ('TF_HOLD', '보류함', 'common')")
            base = DEFAULTS["auto_classify"].model_dump(mode="json")
            assert (await put(client, "company_admin", "auto_classify", base | {"hold_dept": "TF_HOLD"}))[0] == 200
            status, body = await also(client, "hr", "staff", ["TF_HOLD"])
            assert (status, body["error"]["code"], body["error"]["detail"]["reason"]) == (409, "CONFLICT", "HOLD_DEPT")
            assert await extras(owner, "staff") == ["OPS"]
            assert (await also(client, "hr", "staff", (), ["OPS"]))[0] == 200
            assert await extras(owner, "staff") == []
    asyncio.run(run())
