"""역할 바꾸기 API: 사람 × 앞 역할 × 뒤 역할 × 전사 관리자 수의 표를 따로 짠 판정기(`account_rules`)와 견주고, 동시에 온 요청과 감사를 실제 PostgreSQL + `rag_app` 에서 봄."""
import asyncio
import itertools

import pytest
from account_rules import FIRST, Person, answer
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, roles_with, two_apps, uid

from rag_api.audit import later
from rag_shared.policy_settings import DEFAULTS

HEAD, LEAD = {"name": "본부장", "grade_a": ["own_dept", "FIN"]}, {"name": "팀장", "grade_a": ["own_dept"]}
MADE = roles_with(DIVISION_HEAD=HEAD, TEAM_LEAD=LEAD)
HR_MANAGER = {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}
DEFAULT_RULES = {"rules": [{"who": HR_MANAGER, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"], "actions": ["change_role", "set_extra_depts"]},
                           {"who": HR_MANAGER, "roles": ["EMPLOYEE", "NEW_HIRE"], "actions": ["set_end_date", "grant_dept"]}]}
# 역할 바꾸기와 계정 일을 시스템 관리자에게 다시 준 회사
GIVEN_BACK = {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["change_role", "set_end_date", "reactivate", "deactivate", "set_extra_depts", "grant_dept"]}, *DEFAULT_RULES["rules"]]}
RULES = {"기본": DEFAULT_RULES, "0줄": {"rules": []}, "회사": {"rules": [{"who": {"roles": ["TEAM_LEAD"]}, "roles": ["EMPLOYEE", "TEAM_LEAD"]}, {"who": {"roles": ["ADMIN"]}, "roles": ["NEW_HIRE", "ADMIN"]}]},
         "일을 옮김": {"rules": [{"who": {"roles": ["ADMIN", "TEAM_LEAD", "DEPT_MANAGER"]}, "roles": ["*"]}]}}
WORKS = ["change_a_access", "edit_permissions"]
MOVED = roles_with(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"]}, DIVISION_HEAD=HEAD, TEAM_LEAD=LEAD | {"can": WORKS})  # 시스템 관리자의 일을 팀장에게 옮긴 회사


async def only(owner, client, **settings) -> None:
    """설정을 저장하고, 시험이 뒤에 만드는 사람 말고는 승인된 계정도 전사 관리자 계정도 없게 함."""
    await add(owner, "setter", "company_admin")
    for key, value in settings.items():
        assert (await put(client, "setter", key, value))[0] == 200
    await owner.execute("UPDATE user_account SET status = 'inactive', role = CASE role WHEN 'company_admin' THEN 'employee' ELSE role END")


async def change(client, actor: str, target, role: str, **more) -> tuple[int, dict]:
    r = await client.put(f"/admin/v1/accounts/{target if not isinstance(target, str) else uid(target)}/role", headers={"x-actor": actor}, json={"role": role, **more})
    return r.status_code, r.json()


def code(status: int, body: dict) -> str:
    if status == 200:
        return "ok"
    return body["error"].get("detail", {}).get("reason") or body["error"]["code"]


def test_the_default_is_the_decision():
    assert DEFAULTS["account_permissions"].model_dump(mode="json", exclude_defaults=True) == DEFAULT_RULES


@pytest.mark.parametrize("rules", RULES)
def test_who_changes_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 여덟 × 앞 역할 × 뒤 역할(없는 역할도) × 전사 관리자 0 · 1 · 2명. 바뀐 것은 되돌리고 다음으로."""
    actors = [Person("company_admin-a", "COMPANY_ADMIN"), Person("admin-a", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("fin-mgr", "DEPT_MANAGER", "FIN"), Person("hr-extra", "DEPT_MANAGER", "FIN", ("HR",)),
              Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"), Person("staff", "EMPLOYEE")]

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            roles = MOVED if rules == "일을 옮김" else MADE
            await only(owner, client, roles=roles, account_permissions=RULES[rules])
            seen = {}
            for person in (*actors, Person("target", "EMPLOYEE", "FIN"), Person("company_admin-b", "COMPANY_ADMIN")):
                await add(owner, person.name, person.role.lower(), person.dept, person.extra)
            for chiefs, extra, actor in itertools.product((0, 1, 2), ((), ("LGL",)), actors):
                if actor.role == "COMPANY_ADMIN" and chiefs == 0:
                    continue
                await owner.execute("UPDATE user_account SET status = CASE WHEN user_id = $1 AND $3 > 0 OR user_id = $2 AND $3 > 1 THEN 'active' ELSE 'inactive' END,"
                                    " role = CASE WHEN $3 = 0 THEN 'employee' ELSE 'company_admin' END WHERE user_id IN ($1, $2)",
                                    uid("company_admin-a"), uid("company_admin-b"), chiefs)
                people = [p for p in actors if p.role != "COMPANY_ADMIN"] + [Person("company_admin-a", "COMPANY_ADMIN"), Person("company_admin-b", "COMPANY_ADMIN")][:chiefs]
                for before, after in itertools.product(roles["roles"], (*roles["roles"], "NOBODY")):
                    if extra and "ADMIN" not in (before, after):
                        continue
                    if extra and before == "ADMIN":
                        continue  # 겸직이 있는 시스템 관리자는 DB 에 없음
                    await owner.execute("UPDATE user_account SET role = $2, extra_depts = $3 WHERE user_id = $1", uid("target"), before.lower(), list(extra))
                    target = Person("target", before, "FIN", extra)
                    want = answer(RULES[rules], roles, [*people, target], actor, target, after)
                    status, body = await change(client, actor.name, "target", after)
                    got, now = code(status, body), await owner.fetchval("SELECT upper(role) FROM user_account WHERE user_id = $1", uid("target"))
                    assert got == want.replace("same", "ok"), (chiefs, extra, actor, before, after, want, got)
                    assert now == (after if want == "ok" else before)
                    seen[want] = seen.get(want, 0) + 1
            assert {"ok", "same", "ROLE_REQUIRED", "VALIDATION_FAILED", "HAS_EXTRA_DEPTS"} <= seen.keys(), seen
            await later.drain()
            changed, denied = await audits(owner, "role_dept_change"), await audits(owner, "acl_denied")
            assert (len(changed), len(denied)) == (seen["ok"], seen["ROLE_REQUIRED"])
    asyncio.run(run())


def test_someone_who_only_edits_permissions_does_not_make_an_administrator(monkeypatch):
    """권한 설정만 고치는 역할이 자기 줄에 `*` 를 적어도, 자기에게 없는 일이 든 시스템 관리자는 주지도 거두지도 못함. 그런 일이 없는 역할과 자기 역할은 됨."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=roles_with(PLANNER={"name": "기획", "can": ["edit_permissions"]}))
            for name, role in (("planner", "planner"), ("peer", "employee"), ("admin", "admin"), ("admin2", "admin")):
                await add(owner, name, role)
            assert (await put(client, "planner", "account_permissions", {"rules": [{"who": {"roles": ["PLANNER"]}, "roles": ["*"]}]}))[0] == 200
            assert code(*await change(client, "planner", "peer", "ADMIN")) == code(*await change(client, "planner", "admin", "EMPLOYEE")) == "ROLE_REQUIRED"
            assert code(*await change(client, "planner", "peer", "DEPT_MANAGER")) == code(*await change(client, "planner", "peer", "PLANNER")) == "ok"
    asyncio.run(run())


def test_an_administrator_whose_works_were_moved_does_not_hand_them_out(monkeypatch):
    """일 셋을 다른 역할로 옮긴 회사: 시스템 관리자는 그 역할을 동료에게 주지도 거두지도 못함. 전사 관리자는 됨."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=MOVED, account_permissions=GIVEN_BACK)
            for name, role in (("company_admin", "company_admin"), ("admin", "admin"), ("peer", "employee"), ("lead", "team_lead")):
                await add(owner, name, role)
            assert code(*await change(client, "admin", "peer", "TEAM_LEAD")) == code(*await change(client, "admin", "lead", "EMPLOYEE")) == "ROLE_REQUIRED"
            assert code(*await change(client, "admin", "peer", "DEPT_MANAGER")) == code(*await change(client, "company_admin", "peer", "TEAM_LEAD")) == "ok"
    asyncio.run(run())


def test_a_person_left_in_a_removed_role_can_be_moved_by_the_company_administrator_only(monkeypatch):
    """퇴사자가 쓰던 역할은 뺄 수 있음. 그 사람이 되돌아오면 전사 관리자에게만 보이고, 설정에 있는 역할로만 옮김."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            await add(owner, "admin", "admin", "INF")
            assert (await put(client, "company_admin", "roles", roles_with(TEAM_LEAD=LEAD)))[0] == 200
            await add(owner, "back", "team_lead", status="inactive")
            assert (await put(client, "company_admin", "roles", roles_with(), 1))[0] == 200
            await owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", uid("back"))

            async def found(actor, **params):
                body = (await client.get("/admin/v1/accounts", headers={"x-actor": actor}, params=params)).json()
                return [(a["name"], a["role_name"]) for a in body["accounts"] if a["role"] == "TEAM_LEAD"], body
            assert (await found("company_admin"))[0] == (await found("company_admin", role="TEAM_LEAD"))[0] == [("role-back", "TEAM_LEAD")]
            assert "TEAM_LEAD" not in {r["role"] for r in (await found("company_admin"))[1]["assignable_roles"]}
            assert (await client.get("/admin/v1/accounts", headers={"x-actor": "admin"})).status_code == 403
            assert code(*await change(client, "admin", "back", "EMPLOYEE")) == "ROLE_REQUIRED"
            assert code(*await change(client, "company_admin", "back", "TEAM_LEAD")) == "VALIDATION_FAILED"
            assert code(*await change(client, "company_admin", "back", "EMPLOYEE")) == "ok"
            await later.drain()
            assert [line["actor_role"] for line in await audits(owner, "acl_denied")] == ["admin"]
    asyncio.run(run())


def test_the_cursor_of_a_person_the_asker_cannot_see_is_an_unknown_one(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            for name, role, status in (("a-staff", "employee", "active"), ("m-hr", "dept_manager", "active"), ("n-admin", "admin", "active"), ("p-wait", "employee", "pending"), ("z-staff", "employee", "active")):
                await add(owner, name, role, status=status)

            async def after(cursor, **params):
                r = await client.get("/admin/v1/accounts", headers={"x-actor": "m-hr"}, params={"cursor": str(cursor), **params})
                return r.status_code, r.json()["total"], [a["name"] for a in r.json()["accounts"]]
            assert await after(uid("n-admin")) == await after(uid("p-wait")) == await after(uid("nobody-at-all")) == (200, 3, [])
            assert await after(uid("a-staff")) == (200, 3, ["role-m-hr", "role-z-staff"])
            assert await after(uid("m-hr"), role="EMPLOYEE") == (200, 2, ["role-z-staff"])  # 쪽 사이에 그 사람의 역할이 바뀌어도 이어 읽음
    asyncio.run(run())


def test_by_default_appointments_belong_to_the_hr_manager_and_not_to_the_administrator(monkeypatch):
    """시스템 관리자의 역할을 주고 거두는 것은 전사 관리자뿐. 회사가 다시 주면 시스템 관리자도 함."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            for name, role in (("company_admin", "company_admin"), ("admin", "admin"), ("admin2", "admin"), ("hr", "dept_manager"), ("peer", "employee")):
                await add(owner, name, role)
            below = ("DEPT_MANAGER", "NEW_HIRE", "EMPLOYEE")
            for role in (*below, "ADMIN", "COMPANY_ADMIN"):
                assert code(*await change(client, "admin", "peer", role)) == "ROLE_REQUIRED", role
            assert [code(*await change(client, "hr", "peer", role)) for role in below] == ["ok"] * 3
            assert code(*await change(client, "hr", "peer", "ADMIN")) == code(*await change(client, "hr", "admin2", "EMPLOYEE")) == code(*await change(client, "admin", "admin2", "EMPLOYEE")) == "ROLE_REQUIRED"
            assert [code(*await change(client, "company_admin", who, role)) for who, role in (("peer", "ADMIN"), ("peer", "EMPLOYEE"), ("admin2", "EMPLOYEE"))] == ["ok"] * 3
            assert code(*await change(client, "company_admin", "admin", "EMPLOYEE")) == "LAST_HOLDER"
            assert (await put(client, "company_admin", "account_permissions", GIVEN_BACK))[0] == 200
            assert [code(*await change(client, "admin", "peer", role)) for role in ("DEPT_MANAGER", "ADMIN", "EMPLOYEE")] == ["ok"] * 3
    asyncio.run(run())


def test_the_last_holder_and_the_own_role_are_kept(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, account_permissions=GIVEN_BACK)
            for name, role in (("company_admin", "company_admin"), ("admin", "admin"), ("mgr", "dept_manager")):
                await add(owner, name, role)
            await add(owner, "waiting", "admin", status="pending")  # 승인된 계정만 셈
            assert code(*await change(client, "company_admin", "company_admin", "EMPLOYEE")) == code(*await change(client, "mgr", "mgr", "EMPLOYEE")) == "OWN_ROLE"
            assert code(*await change(client, "admin", "admin", "EMPLOYEE")) == "ROLE_REQUIRED"
            assert code(*await change(client, "mgr", "mgr", "ADMIN")) == "ROLE_REQUIRED"
            assert code(*await change(client, "company_admin", "admin", "EMPLOYEE")) == "LAST_HOLDER"
            await add(owner, "company_admin2", "company_admin")
            assert code(*await change(client, "company_admin", "company_admin2", "EMPLOYEE")) == "ok"
            for target in ("waiting", uid("nobody-at-all")):
                assert (await change(client, "company_admin", target, "EMPLOYEE"))[0] == 404
    asyncio.run(run())


def test_a_change_holds_from_the_next_request_and_leaves_one_line(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            await add(owner, "staff", "employee", "FIN")
            assert (await client.get("/admin/v1/documents", headers={"x-actor": "staff"})).status_code == 403
            status, body = await change(client, "company_admin", "staff", "DEPT_MANAGER", reason="승진 010-1234-5678")
            assert (status, body) == (200, {"user_id": str(uid("staff")), "name": "role-staff", "dept_code": "FIN", "extra_depts": [], "dept_grants": [], "role": "DEPT_MANAGER", "role_name": "부서 관리자",
                                              "status": "ACTIVE", "access_end_date": None, "can": ["change_role", "set_end_date", "deactivate", "set_extra_depts", "grant_dept"], "extra_a_blocked": False, "personal_data_removal_on": None})
            assert (await client.get("/admin/v1/documents", headers={"x-actor": "staff"})).status_code == 200
            assert (await change(client, "company_admin", "staff", "DEPT_MANAGER"))[0] == 200  # 같은 역할은 바꾸지 않고 감사도 없음
            [line] = await audits(owner, "role_dept_change")
            assert (line["actor"], line["target"], line["from_role"], line["to_role"]) == (uid("company_admin"), uid("staff"), "employee", "dept_manager")
            assert line["trace_id"].startswith("adm-") and "승진" in line["reason"] and "1234" not in line["reason"]
            assert (await change(client, "company_admin", "staff", "EMPLOYEE", reason="담당 900101-1234567"))[0] == 400
            assert (await change(client, "company_admin", "staff", "EMPLOYEE", reason="가" * 501))[0] == 422
            await change(client, "staff", "company_admin", "EMPLOYEE")
            await later.drain()
            [denied] = await audits(owner, "acl_denied")
            assert {key: denied[key] for key in ("target", "via", "reason", "actor_role")} == {"target": uid("company_admin"), "via": "account_role", "reason": "role_required", "actor_role": "dept_manager"}
    asyncio.run(run())


def test_someone_who_changes_nobody_is_stopped_before_the_body_and_cannot_probe_numbers(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "staff", "employee")
            for target in ("staff", uid("nobody-at-all")):
                r = await client.put(f"/admin/v1/accounts/{target if not isinstance(target, str) else uid(target)}/role", headers={"x-actor": "staff"}, json={"wrong": 1})
                assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
            assert (await client.get("/admin/v1/accounts", headers={"x-actor": "staff"})).status_code == 403
            await later.drain()
            assert len(await audits(owner, "acl_denied")) == 2
    asyncio.run(run())


def test_the_list_shows_only_the_people_whose_role_can_change(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=MADE)
            for name, role, dept in (("a-staff", "employee", "FIN"), ("b-new", "new_hire", "HR"), ("c-mgr", "dept_manager", "HR"), ("d-admin", "admin", "INF"), ("e-lead", "team_lead", "FIN"), ("f-head", "division_head", "FIN")):
                await add(owner, name, role, dept)
            await add(owner, "g-wait", "employee", status="pending")

            async def found(actor, **params):
                r = await client.get("/admin/v1/accounts", headers={"x-actor": actor}, params=params)
                assert r.status_code == 200, r.text
                body = r.json()
                return [item["name"].removeprefix("role-") for item in body["accounts"]], body
            names, body = await found("c-mgr")
            assert names == ["a-staff", "b-new", "c-mgr"] and body["total"] == 3 and body["next_cursor"] is None
            assert body["assignable_roles"] == [{"role": "DEPT_MANAGER", "name": "부서 관리자"}, {"role": "EMPLOYEE", "name": "사원"}, {"role": "NEW_HIRE", "name": "신입"}]
            assert set(body["accounts"][0]) == {"user_id", "name", "dept_code", "extra_depts", "dept_grants", "role", "role_name", "status", "access_end_date", "can", "extra_a_blocked", "personal_data_removal_on"}
            names, body = await found("d-admin")  # 전사 관리자가 없어 한 명을 정할 수 있음
            assert names == ["a-staff", "b-new", "c-mgr", "d-admin", "e-lead"] and "COMPANY_ADMIN" in {r["role"] for r in body["assignable_roles"]}
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "d-admin"})).json()["workflow_capabilities"]["can_change_roles"] is True
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "c-mgr"})).json()["workflow_capabilities"]["can_change_roles"] is True
            await add(owner, "h-company_admin", "company_admin")
            assert (await client.get("/admin/v1/accounts", headers={"x-actor": "d-admin"})).status_code == 403
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "d-admin"})).json()["workflow_capabilities"]["can_change_roles"] is False
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "c-mgr"})).json()["workflow_capabilities"]["can_change_roles"] is True
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "h-company_admin"})).json()["workflow_capabilities"]["can_change_roles"] is True
            names, body = await found("h-company_admin")
            assert names == ["a-staff", "b-new", "c-mgr", "d-admin", "e-lead", "f-head", "h-company_admin"] and len(body["assignable_roles"]) == 7
            assert [(await found("h-company_admin", **params))[0] for params in ({"q": "LEAD"}, {"q": "%"}, {"dept_code": "HR"}, {"role": "DIVISION_HEAD"}, {"role": "GHOST"})] == [
                ["e-lead"], [], ["b-new", "c-mgr", "h-company_admin"], ["f-head"], []]
            assert (await found("c-mgr", role="DIVISION_HEAD"))[0] == []
            pages, cursor = [], {}
            while True:
                names, body = await found("h-company_admin", limit=3, **cursor)
                pages.append(names)
                assert body["total"] == 7
                if body["next_cursor"] is None:
                    break
                cursor = {"cursor": body["next_cursor"]}
            assert pages == [["a-staff", "b-new", "c-mgr"], ["d-admin", "e-lead", "f-head"], ["h-company_admin"]]
            for wrong in ({"limit": 0}, {"limit": 101}, {"cursor": "x"}, {"role": "lower"}, {"mail": "a"}):
                assert (await client.get("/admin/v1/accounts", headers={"x-actor": "h-company_admin"}, params=wrong)).status_code == 422
    asyncio.run(run())


@pytest.mark.parametrize("role", ["company_admin", "admin"])
def test_two_people_demoting_each_other_leave_one(monkeypatch, role):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, account_permissions=GIVEN_BACK)
            for round_ in range(5):
                a, b = f"a{round_}", f"b{round_}"
                await add(owner, a, role)
                await add(owner, b, role)
                answers = await asyncio.gather(change(client, a, b, "EMPLOYEE"), change(client, b, a, "EMPLOYEE"))
                assert sorted(code(*got) for got in answers) == ["ROLE_REQUIRED", "ok"], answers  # 뒤에 선 사람은 이미 그 역할이 아님
                assert await owner.fetchval("SELECT count(*) FROM user_account WHERE role = $1 AND status = 'active'", role) == 1
                await owner.execute("UPDATE user_account SET status = 'inactive'")
    asyncio.run(run())


@pytest.mark.parametrize("rules", ["0줄", "기본"])
def test_only_one_first_chief_is_named(monkeypatch, rules):
    """전사 관리자가 없을 때만 시스템 관리자가 한 명을 정함. 역할 바꾸기가 없는 기본값에서도 되고, 정한 뒤에는 닫힘."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, account_permissions=RULES[rules])
            for name, role in (("admin1", "admin"), ("admin2", "admin"), ("x", "employee"), ("y", "dept_manager"), ("z", "employee")):
                await add(owner, name, role)
            answers = await asyncio.gather(change(client, "admin1", "x", "COMPANY_ADMIN"), change(client, "admin2", "y", "COMPANY_ADMIN"))
            assert sorted(code(*got) for got in answers) == ["ROLE_REQUIRED", "ok"], answers
            assert await owner.fetchval("SELECT count(*) FROM user_account WHERE role = 'company_admin' AND status = 'active'") == 1
            for actor in ("admin1", "admin2"):
                assert code(*await change(client, actor, "z", "COMPANY_ADMIN")) == code(*await change(client, actor, "z", "DEPT_MANAGER")) == "ROLE_REQUIRED"
    asyncio.run(run())


@pytest.mark.parametrize("status", ["inactive", "pending", "active"])
def test_an_account_in_any_status_closes_the_first_chief_way(monkeypatch, status):
    """전사 관리자를 잠그거나 끈 뒤 새 사람을 앉히지 못함. 계정이 아예 없을 때만 열림."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            for name, role in (("admin", "admin"), ("x", "employee")):
                await add(owner, name, role)
            await add(owner, "chief", "company_admin", status=status)

            async def assignable() -> set[str]:
                r = await client.get("/admin/v1/accounts", headers={"x-actor": "admin"})
                return set() if r.status_code == 403 else {item["role"] for item in r.json()["assignable_roles"]}
            assert code(*await change(client, "admin", "x", "COMPANY_ADMIN")) == "ROLE_REQUIRED"
            assert "COMPANY_ADMIN" not in await assignable()
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "admin"})).json()["workflow_capabilities"]["can_change_roles"] is False
            assert await owner.fetchval("SELECT role FROM user_account WHERE user_id = $1", uid("x")) == "employee"
            await later.drain()
            assert [(line["target"], line["to_role"]) for line in await audits(owner, "acl_denied")] == [(uid("x"), "company_admin")]
            await owner.execute("UPDATE user_account SET role = 'employee' WHERE user_id = $1", uid("chief"))
            assert "COMPANY_ADMIN" in await assignable()
            assert code(*await change(client, "admin", "x", "COMPANY_ADMIN")) == "ok"
    asyncio.run(run())


def test_a_role_does_not_leave_while_it_is_being_given(monkeypatch):
    """`roles` 저장과 임명이 겹침: 어느 쪽이 먼저든 설정에 없는 역할을 가진 사람이 생기지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            await add(owner, "company_admin2", "company_admin")
            version = 0
            for round_ in range(8):
                assert (await put(client, "company_admin", "roles", MADE, version))[0] == 200
                await add(owner, f"s{round_}")
                pair = (put(client, "company_admin", "roles", roles_with(), version + 1), change(client, "company_admin2", f"s{round_}", "TEAM_LEAD"))
                saved, given = await asyncio.gather(*pair) if round_ % 2 else reversed(await asyncio.gather(*reversed(pair)))
                assert (saved[0], given[0]) in {(200, 422), (409, 200)}, (saved, given)
                version += 2 if saved[0] == 200 else 1
                await owner.execute("UPDATE user_account SET role = 'employee' WHERE role = 'team_lead'")
    asyncio.run(run())
