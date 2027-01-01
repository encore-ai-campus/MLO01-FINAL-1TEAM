"""다른 부서를 여는 API(23차 105 ~ 122줄): 한시 열람을 주고 거두기. 누가 누구에게 하는지는 따로 짠 판정기(`account_rules.may_touch`)와 견줌. 실제 PostgreSQL + `rag_app`."""
import asyncio
import itertools
from datetime import timedelta
from uuid import UUID

import pytest
from account_rules import Person, may_touch
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, two_apps, uid
from test_api_account_ends import day, found, people
from test_api_accounts import GIVEN_BACK, HR_MANAGER, MADE, RULES, change, code, only

from rag_api.audit import later
from rag_shared.current_version import today_kst
from rag_shared.policy_settings import DEFAULTS

DOC = "/api/v1/documents/V-LGL-B"
EACH = {**RULES, "나눔": {"rules": [{"who": {"roles": ["TEAM_LEAD"]}, "roles": ["*"], "actions": ["grant_dept"]}]}}


async def lend(client, actor: str, target: str, dept: str = "LGL", last: str | None = None, **more) -> tuple[int, dict]:
    r = await client.post(f"/admin/v1/accounts/{uid(target)}/dept-grants", headers={"x-actor": actor}, json={"dept_code": dept, "valid_until": last or day(3), **more})
    return r.status_code, r.json()


async def take_back(client, actor: str, target: str, grant_id: str, **more) -> tuple[int, dict]:
    r = await client.post(f"/admin/v1/accounts/{uid(target)}/dept-grants/{grant_id}/revoke", headers={"x-actor": actor}, json=more)
    return r.status_code, r.json()


async def reads(client, name: str, url: str = DOC) -> int:
    return (await client.get(url, headers={"x-actor": name})).status_code


def field(answer: tuple[int, dict]) -> tuple[int, str | None]:
    return answer[0], answer[1].get("error", {}).get("field")


def test_the_whole_life_of_a_grant(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "hr", "dept_manager")
            await add(owner, "staff", "employee", "FIN")
            assert await reads(client, "staff") == 404
            status, body = await lend(client, "hr", "staff", last=day(10), reason="연말 정산 010-1234-5678")
            [grant] = body["dept_grants"]
            assert (status, body["can"], grant) == (200, ["change_role", "set_end_date", "set_extra_depts", "grant_dept"], {"grant_id": grant["grant_id"], "dept_code": "LGL", "valid_from": day(0), "valid_until": day(10)})
            assert (await reads(client, "staff"), await reads(client, "staff", "/api/v1/documents/V-LGL-A")) == (200, 404)
            assert (await found(client, "hr"))["staff"]["dept_grants"] == [grant]
            assert await take_back(client, "hr", "staff", grant["grant_id"], reason="끝남") == (200, body | {"dept_grants": []})
            assert await reads(client, "staff") == 404
            assert (await take_back(client, "hr", "staff", grant["grant_id"]))[0] == 200  # 이미 거둠: 감사 없음
            given, taken = await audits(owner, "role_dept_change")
            shape = {"actor": uid("hr"), "target": uid("staff"), "grant_id": grant["grant_id"], "dept_code": "LGL", "valid_from": day(0), "valid_until": day(10)}
            assert given == {**shape, "op": "grant", "reason": given["reason"], "trace_id": given["trace_id"]} and "연말" in given["reason"] and "1234" not in given["reason"]
            assert taken == {**shape, "op": "revoke", "reason": "끝남", "trace_id": taken["trace_id"]}
            row = await owner.fetchrow("SELECT * FROM user_dept_grant")
            assert (row["granted_by"], row["revoked_by"], row["revoked_at"] is not None, row["reason"]) == (uid("hr"), uid("hr"), True, given["reason"])
    asyncio.run(run())


@pytest.mark.parametrize("rules", EACH)
def test_who_opens_a_department_to_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 일곱 × 대상의 역할. 목록의 `can` 과 문이 같은 답. 회사가 전에 저장한 줄과 0줄에서는 전사 관리자만."""
    actors = [Person("company_admin", "COMPANY_ADMIN"), Person("admin", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("fin-mgr", "DEPT_MANAGER", "FIN"), Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"),
              Person("staff", "EMPLOYEE")]

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=MADE, account_permissions=EACH[rules])
            for person in (*actors, Person("company_admin-2", "COMPANY_ADMIN"), Person("target", "EMPLOYEE", "FIN")):
                await add(owner, person.name, person.role.lower(), person.dept)
            seen = set()
            for actor, role in itertools.product(actors, MADE["roles"]):
                await owner.execute("DELETE FROM user_dept_grant")
                await owner.execute("UPDATE user_account SET role = $2 WHERE user_id = $1", uid("target"), role.lower())
                may = may_touch(EACH[rules], MADE, actor, Person("target", role, "FIN"), "grant_dept")
                r = await client.get("/admin/v1/accounts", headers={"x-actor": actor.name}, params={"q": "target"})
                [listed] = [item["can"] for item in r.json().get("accounts", [])] or [[]]
                got = code(*await lend(client, actor.name, "target"))
                assert ("grant_dept" in listed, got) == ((True, "ok") if may and role != "ADMIN" else (False, "SYSTEM_ADMIN" if may else "ROLE_REQUIRED")), (actor, role)
                seen.add(got)
            assert seen >= {"ok", "SYSTEM_ADMIN", "ROLE_REQUIRED"}
            await later.drain()
            denied = await audits(owner, "acl_denied")
            assert {line["via"] for line in denied} == {"account_dept_grant"}
            if rules == "기본":  # 무엇을 여는 것이 막혔는지는 본문을 읽은 뒤에 막힌 줄에만 있음. 23차 120줄: 인사팀장은 사원 · 신입에게만
                assert {(line["op"], line["dept_code"], line["from_role"]) for line in denied if "op" in line} == {("grant", "LGL", role) for role in ("company_admin", "admin", "dept_manager", "team_lead", "division_head")}
                assert [role for role in MADE["roles"] if may_touch(EACH[rules], MADE, actors[2], Person("t", role), "grant_dept")] == ["EMPLOYEE", "NEW_HIRE"]
    asyncio.run(run())


def test_someone_who_only_opens_departments_finds_the_people(monkeypatch):
    """`grant_dept` 만 받은 사람도 목록을 씀(검토 P3-3)."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, account_permissions={"rules": [{"who": HR_MANAGER, "roles": ["EMPLOYEE"], "actions": ["grant_dept"]}]})
            await people(owner, ("hr", "dept_manager"), ("staff", "employee"), ("new", "new_hire"))
            assert {name: item["can"] for name, item in (await found(client, "hr")).items()} == {"staff": ["grant_dept"]}
            assert code(*await change(client, "hr", "staff", "NEW_HIRE")) == "ROLE_REQUIRED"
    asyncio.run(run())


def test_what_is_refused_and_why(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"))
            assert (await put(client, "company_admin", "account_permissions", GIVEN_BACK))[0] == 200
            await add(owner, "hr", "dept_manager")
            await add(owner, "mgr", "dept_manager", "FIN", extra=("OPS",))
            for dept in ("NO_SUCH", "OLD_DEPT", "COMMON", "PUBLIC", "ALL_EMP"):
                assert field(await lend(client, "admin", "mgr", dept)) == (422, "dept_code"), dept
            assert field(await lend(client, "admin", "mgr", valid_from=day(-1))) == (422, "valid_from")
            assert field(await lend(client, "admin", "mgr", last=day(4), valid_from=day(5))) == field(await lend(client, "admin", "mgr", last=day(-1))) == (422, "valid_until")
            for body in ({}, {"dept_code": "", "valid_until": day(1)}, {"dept_code": "LGL"}, {"dept_code": "LGL", "valid_until": None}, {"dept_code": "LGL", "valid_until": "2027-02-30"}, {"dept_code": "LGL", "valid_until": day(1), "note": 1}):  # 끝날은 꼭(23차 120줄)
                assert (await client.post(f"/admin/v1/accounts/{uid('mgr')}/dept-grants", headers={"x-actor": "admin"}, json=body)).status_code == 422, body
            assert [code(*await lend(client, "admin", "mgr", dept)) for dept in ("FIN", "OPS")] == ["ALREADY_OPEN"] * 2  # 주 부서 · 겸직 부서
            assert code(*await lend(client, "admin", "admin")) == code(*await lend(client, "company_admin", "company_admin")) == "OWN_ACCOUNT"
            assert code(*await lend(client, "company_admin", "admin")) == "SYSTEM_ADMIN"
            assert (await lend(client, "admin", "nobody"))[0] == 404
            # 기간: 겹치면 막고, 이어지면 둘 다 됨
            assert [code(*await lend(client, "admin", "mgr", last=last, valid_from=first)) for first, last in ((day(5), day(9)), (day(9), day(12)), (day(1), day(5)), (day(1), day(20)), (day(1), day(4)), (day(10), day(12)))] == [
                "ok", "ALREADY_OPEN", "ALREADY_OPEN", "ALREADY_OPEN", "ok", "ok"]
            grants = (await found(client, "admin"))["mgr"]["dept_grants"]
            assert [(g["valid_from"], g["valid_until"]) for g in grants] == [(day(1), day(4)), (day(5), day(9)), (day(10), day(12))]
            assert await reads(client, "mgr") == 404  # 아직 시작하지 않음
            await add(owner, "other", "employee")
            assert (await take_back(client, "admin", "other", grants[0]["grant_id"]))[0] == (await take_back(client, "admin", "mgr", str(UUID(int=5))))[0] == 404
            assert code(*await take_back(client, "hr", "mgr", grants[0]["grant_id"])) == "ROLE_REQUIRED"
            assert len(await audits(owner, "role_dept_change")) == 3
    asyncio.run(run())


def test_the_longest_time_is_a_setting_that_holds_at_once(monkeypatch):
    """첫날과 끝날을 모두 셈. 늘 열린 것과 같아지지 않게(25차 40줄)."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("a", "employee"), ("b", "employee"))
            assert field(await lend(client, "company_admin", "a", last=day(366))) == field(await lend(client, "company_admin", "a", last="9999-12-31")) == (422, "valid_until")
            assert code(*await lend(client, "company_admin", "a", last=day(365))) == "ok"
            assert (await put(client, "company_admin", "dept_grants", {"max_days": 1}))[0] == 200
            assert field(await lend(client, "company_admin", "b", last=day(1))) == (422, "valid_until")
            assert code(*await lend(client, "company_admin", "b", last=day(0))) == code(*await lend(client, "company_admin", "b", last=day(7), valid_from=day(7))) == "ok"
            assert (await put(client, "company_admin", "dept_grants", {"max_days": 3661}, 1))[0] == 422
    asyncio.run(run())


def test_a_closed_account_only_loses_departments(monkeypatch):
    """안 거두면 되살리는 순간 함께 열림(검토 P3-6). 거둘 것이 없는 꺼진 계정은 거두기만 하는 사람에게 나오지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("hr", "dept_manager"), ("lent", "employee"), ("plain", "employee"), ("over", "employee"))
            grant_id = (await lend(client, "hr", "lent"))[1]["dept_grants"][0]["grant_id"]
            await owner.execute("INSERT INTO user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ($1, 'LGL', $2::date - 9, $2::date - 1)", uid("over"), today_kst())
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = ANY($1::uuid[])", [uid(name) for name in ("lent", "plain", "over")])
            assert {name: item["can"] for name, item in (await found(client, "hr", status="INACTIVE")).items()} == {"lent": ["grant_dept"]}
            assert {name: "grant_dept" in item["can"] for name, item in (await found(client, "company_admin", status="INACTIVE")).items()} == {"lent": True, "plain": False, "over": False}
            assert (await lend(client, "hr", "lent", "OPS"))[0] == 404
            status, body = await take_back(client, "hr", "lent", grant_id)
            assert (status, body["status"], body["dept_grants"], body["can"]) == (200, "INACTIVE", [], [])
            await add(owner, "waits", "employee", status="pending")
            assert (await take_back(client, "company_admin", "waits", grant_id))[0] == 404
    asyncio.run(run())


def test_an_administrator_has_no_other_department(monkeypatch):
    """한시 열람이 남은 사람은 시스템 관리자가 되지 못함(25차 36줄). 아직 시작하지 않은 것도. 끝난 것은 상관없음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("staff", "employee"))
            grant_id = (await lend(client, "company_admin", "staff", last=day(9), valid_from=day(5)))[1]["dept_grants"][0]["grant_id"]
            assert code(*await change(client, "company_admin", "staff", "ADMIN")) == "HAS_DEPT_GRANTS"
            assert code(*await change(client, "company_admin", "staff", "DEPT_MANAGER")) == "ok"
            await take_back(client, "company_admin", "staff", grant_id)
            await owner.execute("INSERT INTO user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ($1, 'LGL', $2::date - 9, $2::date - 1)", uid("staff"), today_kst() - timedelta(days=1))
            assert code(*await change(client, "company_admin", "staff", "ADMIN")) == "ok"
    asyncio.run(run())


def test_requests_at_the_same_time_stand_in_line(monkeypatch):
    """같은 부서를 둘이 열면 하나만, 시스템 관리자로 올리기와 열기가 겹치면 하나만, 거두기와 열기는 어느 차례든 줄이 겹치지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("company_admin2", "company_admin"))
            for n in range(5):
                name = f"s{n}"
                await add(owner, name, "employee")
                both = await asyncio.gather(lend(client, "company_admin", name), lend(client, "company_admin2", name))
                assert sorted(code(*one) for one in both) == ["ALREADY_OPEN", "ok"]
                [grant] = next(body for status, body in both if status == 200)["dept_grants"]
                taken, again = await asyncio.gather(take_back(client, "company_admin", name, grant["grant_id"]), lend(client, "company_admin2", name))
                assert taken[0] == 200 and code(*again) in ("ok", "ALREADY_OPEN")
                assert await owner.fetchval("SELECT count(*) FROM user_dept_grant WHERE user_id = $1 AND revoked_at IS NULL", uid(name)) == (code(*again) == "ok")
                await add(owner, f"up{n}", "employee")
                raised, lent = await asyncio.gather(change(client, "company_admin", f"up{n}", "ADMIN"), lend(client, "company_admin2", f"up{n}"))
                assert (code(*raised), code(*lent)) in (("ok", "SYSTEM_ADMIN"), ("HAS_DEPT_GRANTS", "ok"))
    asyncio.run(run())


def test_hold_dept_cannot_be_granted(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("hr", "dept_manager"), ("staff", "employee"))
            await owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES ('TF_HOLD', '보류함', 'common')")
            base = DEFAULTS["auto_classify"].model_dump(mode="json")
            assert (await put(client, "company_admin", "auto_classify", base | {"hold_dept": "TF_HOLD"}))[0] == 200
            status, body = await lend(client, "hr", "staff", "TF_HOLD")
            assert (status, body["error"]["code"], body["error"]["detail"]["reason"]) == (409, "CONFLICT", "HOLD_DEPT")
            assert await owner.fetchval("SELECT count(*) FROM user_dept_grant WHERE user_id = $1", uid("staff")) == 0
    asyncio.run(run())
