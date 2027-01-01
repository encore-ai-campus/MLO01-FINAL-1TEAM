"""이용 종료일과 되살리기 API: 누가 누구에게 하는지는 따로 짠 판정기(`account_rules.may_touch`)와 견주고, 마지막 사람 · 지워지는 날 · 감사를 실제 PostgreSQL + `rag_app` 에서 봄."""
import asyncio
import itertools
import json
from datetime import date, datetime, timedelta

import asyncpg
import pytest
from account_rules import Person, may_touch
from integration_common import MIGRATIONS, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, two_apps, uid
from test_api_accounts import DEFAULT_RULES, HR_MANAGER, MADE, RULES, change, code, only

from rag_api.audit import later
from rag_shared.current_version import KST, today_kst

EACH = {**RULES, "나눔": {"rules": [{"who": {"roles": ["TEAM_LEAD"]}, "roles": ["*"], "actions": ["set_end_date"]}, {"who": HR_MANAGER, "roles": ["ADMIN", "NEW_HIRE"], "actions": ["reactivate"]}]}}
YEAR = timedelta(days=365)


def day(n: int) -> str:
    return (today_kst() + timedelta(days=n)).isoformat()


async def end(client, actor: str, target: str, last: str | None, **more) -> tuple[int, dict]:
    r = await client.put(f"/admin/v1/accounts/{uid(target)}/access-end-date", headers={"x-actor": actor}, json={"access_end_date": last, **more})
    assert r.headers["cache-control"] in ("private, no-store", "no-store")
    return r.status_code, r.json()


async def back(client, actor: str, target: str, last: str | None = None, **more) -> tuple[int, dict]:
    r = await client.post(f"/admin/v1/accounts/{uid(target)}/reactivate", headers={"x-actor": actor}, json={"access_end_date": last, **more})
    return r.status_code, r.json()


async def found(client, actor: str, **params) -> dict[str, dict]:
    r = await client.get("/admin/v1/accounts", headers={"x-actor": actor}, params={"limit": 100, **params})
    assert r.status_code == 200, r.text
    assert r.json()["total"] == len(r.json()["accounts"])
    return {item["name"].removeprefix("role-"): item for item in r.json()["accounts"]}


async def people(owner, *names: tuple[str, str]) -> None:
    for name, role in names:
        await add(owner, name, role)


@pytest.mark.parametrize("rules", EACH)
def test_who_ends_and_revives_whom_follows_the_sentences(monkeypatch, rules):
    """요청자 일곱 × 대상의 역할. 목록의 `can` 과 문이 같은 답이고, 회사가 전에 저장한 줄(actions 없음)과 0줄에서는 전사 관리자만."""
    actors = [Person("company_admin", "COMPANY_ADMIN"), Person("admin", "ADMIN"), Person("hr-mgr", "DEPT_MANAGER"), Person("fin-mgr", "DEPT_MANAGER", "FIN"), Person("lead", "TEAM_LEAD", "FIN"), Person("head", "DIVISION_HEAD"),
              Person("staff", "EMPLOYEE")]

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client, roles=MADE, account_permissions=EACH[rules])
            for person in (*actors, Person("company_admin-2", "COMPANY_ADMIN"), Person("admin-2", "ADMIN"), Person("target", "EMPLOYEE", "FIN")):
                await add(owner, person.name, person.role.lower(), person.dept)
            done = {True: 0, False: 0}
            for actor, role in itertools.product(actors, MADE["roles"]):
                target = Person("target", role, "FIN")
                for action, status in (("set_end_date", "ACTIVE"), ("reactivate", "INACTIVE")):
                    await owner.execute("UPDATE user_account SET role = $2, status = $3, access_end_date = NULL WHERE user_id = $1", uid("target"), role.lower(), status.lower())
                    want = may_touch(EACH[rules], MADE, actor, target, action)
                    r = await client.get("/admin/v1/accounts", headers={"x-actor": actor.name}, params={"status": status, "q": "target"})
                    listed = [item["can"] for item in r.json().get("accounts", [])]
                    assert (action in listed[0] if listed else False) is want, (actor, role, action, r.text)
                    got = code(*await (end(client, actor.name, "target", day(3)) if status == "ACTIVE" else back(client, actor.name, "target")))
                    assert got == ("ok" if want else "ROLE_REQUIRED"), (actor, role, action, got)
                    row = await owner.fetchrow("SELECT status, access_end_date FROM user_account WHERE user_id = $1", uid("target"))
                    assert tuple(row) == (("active", date.fromisoformat(day(3)) if status == "ACTIVE" else None) if want else (status.lower(), None))
                    done[want] += 1
            await later.drain()
            denied = await audits(owner, "acl_denied")
            assert len(await audits(owner, "role_dept_change")) + len(await audits(owner, "reactivate")) == done[True] and len(denied) == done[False]
            assert {line["via"] for line in denied} <= {"account_end_date", "account_reactivate"} and done[False]
            if rules == "기본":  # 23차 75줄: 인사팀장은 사원 · 신입의 종료일만
                assert all(may_touch(DEFAULT_RULES, MADE, actors[2], Person("t", role), "set_end_date") == (role in ("EMPLOYEE", "NEW_HIRE")) for role in MADE["roles"])
    asyncio.run(run())


def test_the_whole_life_of_an_end_date(monkeypatch):
    """정함 → 같은 값 → 어제로 당기면 바로 막힘 → 03:00 전에는 같은 사람이 되돌림. 응답과 감사의 모양."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("staff", "employee"))
            await add(owner, "hr", "dept_manager")
            status, body = await end(client, "hr", "staff", day(10), reason="계약 만료 010-1234-5678")
            assert (status, body) == (200, {"user_id": str(uid("staff")), "name": "role-staff", "dept_code": "HR", "extra_depts": [], "dept_grants": [], "role": "EMPLOYEE", "role_name": "사원", "status": "ACTIVE",
                                            "access_end_date": day(10), "can": ["change_role", "set_end_date", "set_extra_depts", "grant_dept"], "extra_a_blocked": False, "personal_data_removal_on": day(10 + 1 + 31)})
            assert (await end(client, "hr", "staff", day(10)))[0] == 200  # 같은 값: 감사 없음
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "staff"})).status_code == 200
            assert (await end(client, "hr", "staff", day(-1)))[0] == 200
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "staff"})).json()["error"]["code"] == "ACCOUNT_EXPIRED"
            assert (await found(client, "hr"))["staff"]["access_end_date"] == day(-1)  # 새벽 전에는 보이고 고칠 수 있음
            assert (await end(client, "hr", "staff", None))[0] == 200
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "staff"})).status_code == 200
            lines = await audits(owner, "role_dept_change")
            assert [(line["from_access_end_date"], line["to_access_end_date"]) for line in lines] == [(None, day(10)), (day(10), day(-1)), (day(-1), None)]
            assert (lines[0]["actor"], lines[0]["target"]) == (uid("hr"), uid("staff")) and set(lines[0]) == {"actor", "target", "from_access_end_date", "to_access_end_date", "reason", "trace_id"}
            assert "계약" in lines[0]["reason"] and "1234" not in lines[0]["reason"]
            for wrong in ("2027-02-30", "20270101", 5, "", day(1) + "T00:00:00"):
                assert (await end(client, "hr", "staff", wrong))[0] == 422, wrong
            for body in ({}, {"reason": "x"}, {"access_end_date": None, "status": "inactive"}):  # 빠뜨린 것을 비우기로 읽지 않음
                assert (await client.put(f"/admin/v1/accounts/{uid('staff')}/access-end-date", headers={"x-actor": "hr"}, json=body)).status_code == 422
            assert (await end(client, "hr", "staff", day(3), reason="담당 900101-1234567"))[0] == 400
            assert (await end(client, "company_admin", "staff", "9999-12-31"))[1]["personal_data_removal_on"] is None
            assert code(*await end(client, "company_admin", "company_admin", day(3))) == "OWN_ACCOUNT" and code(*await end(client, "hr", "hr", day(3))) == "ROLE_REQUIRED"
            assert (await found(client, "company_admin"))["company_admin"]["can"] == []
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid("staff"))
            assert (await end(client, "company_admin", "staff", day(3)))[0] == (await end(client, "company_admin", "nobody", day(3)))[0] == 404
    asyncio.run(run())


def test_only_a_closed_account_comes_back_and_only_with_a_day_that_is_not_over(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            admin_can = {"rules": [*DEFAULT_RULES["rules"], {"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["set_end_date", "reactivate", "deactivate", "grant_dept"]}]}
            await only(owner, client, account_permissions=admin_can)
            await people(owner, ("company_admin", "company_admin"), ("admin", "admin"), ("hr", "dept_manager"), ("staff", "employee"))
            await add(owner, "gone", "employee", status="inactive")
            await add(owner, "waits", "employee", status="pending")
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("gone"), today_kst() - YEAR)
            assert "gone" not in await found(client, "hr", status="INACTIVE")  # 되살릴 수 없는 사람에게는 나오지 않음
            assert (await found(client, "admin", status="INACTIVE"))["gone"]["can"] == ["reactivate", "deactivate"] and "gone" not in await found(client, "admin")
            assert code(*await back(client, "hr", "gone")) == "ROLE_REQUIRED"
            assert code(*await back(client, "admin", "gone", day(-1))) == "VALIDATION_FAILED"
            await add(owner, "chief", "company_admin", status="inactive")
            assert code(*await back(client, "admin", "chief", day(-1))) == "ROLE_REQUIRED"  # 권한을 먼저 봄: 막힌 것이 감사에 남게
            assert [(await back(client, "admin", name))[0] for name in ("staff", "waits", "nobody")] == [404] * 3
            status, body = await back(client, "admin", "gone", day(0), reason="재계약")
            assert (status, body["status"], body["access_end_date"], body["can"]) == (200, "ACTIVE", day(0), ["set_end_date", "deactivate", "grant_dept"])
            assert (await client.get("/api/v1/ui/context", headers={"x-actor": "gone"})).status_code == 200
            [line] = await audits(owner, "reactivate")
            assert line == {"actor": uid("admin"), "target": uid("gone"), "access_end_date": day(0), "reason": "재계약", "trace_id": line["trace_id"]}
            assert (await back(client, "admin", "gone"))[0] == 404  # 이미 켜짐
    asyncio.run(run())


@pytest.mark.parametrize("role", ["company_admin", "admin"])
def test_someone_without_an_end_date_always_stays(monkeypatch, role):
    """전사 관리자 · 시스템 관리자: 종료일 없는 사람이 없게 되는 것만 막고, 늦추거나 비우는 것은 혼자 남은 사람에게도 됨."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            await people(owner, ("a", role), ("b", role))
            if role == "admin":
                await add(owner, "boss", "company_admin")
            asker = "boss" if role == "admin" else "a"
            assert code(*await end(client, asker, "b", day(30))) == "ok"  # a 가 남음
            assert code(*await end(client, asker, "b", day(5))) == "ok"
            if role == "admin":
                assert code(*await end(client, "boss", "a", day(5))) == code(*await change(client, "boss", "a", "EMPLOYEE")) == "LAST_HOLDER"  # 남는 b 는 닷새 뒤 끝남
            else:
                assert code(*await end(client, "b", "a", day(5))) == code(*await change(client, "b", "a", "EMPLOYEE")) == "LAST_HOLDER"
            # 이미 아무도 안 남는 회사: 더 나빠지는 것만 막음
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("a"), today_kst() + timedelta(days=9))
            other, one = ("boss", "b") if role == "admin" else ("a", "b")
            assert code(*await end(client, other, one, day(4))) == code(*await change(client, other, one, "EMPLOYEE")) == "LAST_HOLDER"
            assert code(*await end(client, other, one, day(6))) == code(*await end(client, other, one, None)) == "ok"
            # 이미 끝난 사람을 내리는 것은 줄어드는 것이 없음
            await owner.execute("UPDATE user_account SET access_end_date = CASE WHEN user_id = $1 THEN $2::date ELSE $2::date + 20 END WHERE user_id IN ($1, $3)", uid(one), today_kst() - timedelta(days=1), uid("a"))
            assert code(*await change(client, other, one, "EMPLOYEE")) == "ok"
    asyncio.run(run())


@pytest.mark.parametrize("role", ["company_admin", "admin"])
def test_two_people_ending_each_other_leave_one(monkeypatch, role):
    """서로의 종료일을 동시에 넣거나, 하나는 종료일을 넣고 하나는 역할을 내림."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            if role == "admin":
                await only(owner, client, account_permissions={"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["change_role", "set_end_date"]}]})
            else:
                await only(owner, client)
            for round_ in range(6):
                a, b = f"a{round_}", f"b{round_}"
                await people(owner, (a, role), (b, role))
                second = end(client, b, a, day(3)) if round_ % 2 else change(client, b, a, "EMPLOYEE")
                answers = sorted(code(*got) for got in await asyncio.gather(end(client, a, b, day(3)), second))
                assert answers in (["LAST_HOLDER", "ok"], ["ROLE_REQUIRED", "ok"]), answers
                assert await owner.fetchval("SELECT count(*) FROM user_account WHERE role = $1 AND status = 'active' AND access_end_date IS NULL", role) == 1
                await owner.execute("UPDATE user_account SET status = 'inactive'")
    asyncio.run(run())


def test_the_first_chief_has_no_end_date_and_an_expired_chief_still_counts(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await only(owner, client)
            await people(owner, ("admin", "admin"), ("hr", "dept_manager"), ("x", "employee"))
            assert code(*await end(client, "hr", "x", day(30))) == "ok"
            assert code(*await change(client, "admin", "x", "COMPANY_ADMIN")) == "HAS_END_DATE"
            assert code(*await change(client, "hr", "x", "DEPT_MANAGER")) == "ok"  # 다른 역할은 종료일이 있어도 됨
            assert code(*await end(client, "hr", "x", None)) == "ROLE_REQUIRED"  # 기본 규칙: 인사팀장 종료일은 사원 · 신입만
            await owner.execute("UPDATE user_account SET access_end_date = NULL WHERE user_id = $1", uid("x"))
            assert code(*await change(client, "admin", "x", "COMPANY_ADMIN")) == "ok"
            assert code(*await end(client, "admin", "x", day(3))) == "ROLE_REQUIRED"
            await add(owner, "y", "employee")
            assert code(*await change(client, "admin", "y", "COMPANY_ADMIN")) == "ROLE_REQUIRED"  # 이미 한 명 있음
            await owner.execute("UPDATE user_account SET access_end_date = $2 WHERE user_id = $1", uid("x"), today_kst() - timedelta(days=1))
            assert code(*await change(client, "admin", "y", "COMPANY_ADMIN")) == "ROLE_REQUIRED"  # 상태 · 만료와 무관하게 전사 관리자 계정이 있으면 새 지정 차단(결정 13)
    asyncio.run(run())


def test_the_day_the_name_leaves_the_documents(monkeypatch):
    """예정일, 실제로 꺼진 때로 셈한 날, 없는 경우(폐기를 끔 · 까닭이 다름 · 되살아남)."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("company_admin", "company_admin"), ("on", "employee"), ("off", "employee"), ("rest", "employee"), ("old", "employee"))
            await end(client, "company_admin", "on", day(5))
            closed = datetime.now(KST) - timedelta(days=12)
            for name, reason in (("off", "access_end_date_expired"), ("rest", "휴직")):
                await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid(name))
                await owner.execute("INSERT INTO auth_audit_log (target_user_id, action, detail_json, created_at) VALUES ($1, 'deactivate', jsonb_build_object('reason', $2::text), $3)", uid(name), reason, closed)
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", uid("old"))  # 감사가 이미 보관으로 나간 사람

            async def days() -> dict[str, str | None]:
                shown = {**await found(client, "company_admin"), **await found(client, "company_admin", status="INACTIVE")}
                return {name: shown[name]["personal_data_removal_on"] for name in ("company_admin", "on", "off", "rest", "old")}
            assert await days() == {"company_admin": None, "on": day(5 + 1 + 31), "off": (closed.date() + timedelta(days=31)).isoformat(), "rest": None, "old": None}
            purge = {"enabled": True, "reasons": ["access_end_date_expired", "휴직"], "wait_days": 0, "min_digits": 8, "max_documents": 20}
            assert (await put(client, "company_admin", "offboarding_purge", purge))[0] == 200
            assert await days() == {"company_admin": None, "on": day(5 + 1 + 1), "off": (closed.date() + timedelta(days=1)).isoformat(), "rest": (closed.date() + timedelta(days=1)).isoformat(), "old": None}
            assert (await back(client, "company_admin", "off"))[1]["personal_data_removal_on"] is None
            assert (await put(client, "company_admin", "offboarding_purge", purge | {"enabled": False}, 1))[0] == 200
            assert set((await days()).values()) == {None}
    asyncio.run(run())


def test_someone_who_may_not_is_stopped_before_the_body(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await people(owner, ("staff", "employee"), ("hr", "dept_manager"))
            for method, path in (("PUT", "access-end-date"), ("POST", "reactivate")):
                r = await client.request(method, f"/admin/v1/accounts/{uid('nobody')}/{path}", headers={"x-actor": "staff"}, json={"wrong": 1})
                assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
            assert (await client.post(f"/admin/v1/accounts/{uid('staff')}/reactivate", headers={"x-actor": "hr"}, json={"wrong": 1})).status_code == 403  # 다른 일만 할 수 있는 사람
            await later.drain()
            assert [line["via"] for line in await audits(owner, "acl_denied")] == ["account_end_date", "account_reactivate", "account_reactivate"]
    asyncio.run(run())


async def stored_rules(owner) -> str:
    return await owner.fetchval("SELECT setting_value::text FROM system_setting WHERE setting_key = 'account_permissions'")


@pytest.mark.parametrize("written", [{}, {"actions": ["change_role"]}])
def test_a_saved_rule_for_roles_stays_readable_for_an_older_app_and_can_be_undone(monkeypatch, written):
    """기본값과 같은 `actions` 는 저장되지 않음. 새 일을 적은 회사는 되돌리기가 멈추고, 그 줄을 빼고 다시 저장하면 지나감."""
    undo = (MIGRATIONS.parents[1] / "proposals" / "v2.4" / "account-end-date.rollback.sql").read_text(encoding="utf-8")
    rule = {"who": {"roles": ["ADMIN"]}, "roles": ["*"]}

    async def undone(owner) -> None:
        async with owner.transaction():
            await owner.execute("SET LOCAL ROLE rag_db_migrator")
            await owner.execute(undo)

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            assert (await put(client, "company_admin", "account_permissions", {"rules": [rule | written, rule | {"actions": ["set_end_date"]}]}))[0] == 200
            assert [line.get("actions") for line in json.loads(await stored_rules(owner))["rules"]] == [None, ["set_end_date"]]
            with pytest.raises(asyncpg.RaiseError, match="names actions"):
                await undone(owner)
            assert (await put(client, "company_admin", "account_permissions", {"rules": [rule | written]}, 1))[0] == 200
            assert "actions" not in await stored_rules(owner)
            await undone(owner)
    asyncio.run(run())


async def _setup_managed_local(owner, app, dsn: str, *, max_size: int = 4):
    """격리 DB 에 선택형 `upmutok_accounts` + `upmutok_auth.session` 과 `managed_accounts.install` 을 올림."""
    from pathlib import Path
    from types import SimpleNamespace
    from uuid import uuid4
    from rag_api.auth import managed_accounts
    from rag_api.auth.login import LoginService

    origin, company = "https://work.example", uuid4()
    local_auth_sql = (Path(__file__).parents[2] / "infra/database/migrations/v2.1/20261223_04_local_auth.sql").read_text(encoding="utf-8")
    await owner.execute("""
        CREATE EXTENSION IF NOT EXISTS pgcrypto;
        GRANT USAGE ON SCHEMA public TO rag_auth;
        GRANT SELECT (user_id, login_id, password_hash, status, auth_provider, name, dept_code, extra_depts, role, access_end_date)
            ON public.user_account TO rag_auth;
        CREATE SCHEMA IF NOT EXISTS upmutok_accounts;
        REVOKE ALL ON SCHEMA upmutok_accounts FROM PUBLIC;
        CREATE TABLE IF NOT EXISTS upmutok_accounts.current_personnel (
            company uuid NOT NULL, recipient uuid PRIMARY KEY, version uuid NOT NULL,
            login text NOT NULL, name text NOT NULL, employee text NOT NULL,
            department text NOT NULL, position text NOT NULL, manager uuid,
            hire_date date NOT NULL, role text NOT NULL, active boolean NOT NULL
        );
        CREATE TABLE IF NOT EXISTS upmutok_accounts.account_lock (
            user_id uuid PRIMARY KEY REFERENCES public.user_account(user_id),
            actor uuid NOT NULL REFERENCES public.user_account(user_id),
            locked_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
    """)
    if not await owner.fetchval("SELECT to_regclass('upmutok_auth.session') IS NOT NULL"):
        await owner.execute("CREATE SCHEMA IF NOT EXISTS upmutok_auth; GRANT USAGE, CREATE ON SCHEMA upmutok_auth TO rag_db_migrator;"
                            " GRANT INSERT (action, actor_user_id, target_user_id, detail_json, ip_address) ON public.auth_audit_log TO rag_db_migrator;")
        await owner.execute(f"SET ROLE rag_db_migrator; {local_auth_sql}; RESET ROLE;")
        await owner.execute("REVOKE CREATE ON SCHEMA upmutok_auth FROM rag_db_migrator")
    await owner.execute("GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth")
    auth_pool = await asyncpg.create_pool(dsn.replace("postgres@", "rag_auth@"), min_size=1, max_size=max(4, max_size))
    managed_pool = await asyncpg.create_pool(dsn, min_size=1, max_size=max_size)
    app.state.login_origin = origin
    app.state.login_service = LoginService(auth_pool, b"k" * 32)
    controls = SimpleNamespace(company=company, minimum_length=8, authorized=lambda _c: asyncio.sleep(0, result=True))
    managed_accounts.install(app, managed_pool, controls)
    return origin, company, auth_pool, managed_pool


async def _add_local_person(owner, company, name: str, role: str, password: str, *, hr_active: bool = True, dept: str = "HR", emp_no: str = "E1001") -> None:
    from uuid import uuid4
    await add(owner, name, role, dept)
    await owner.execute(
        "UPDATE user_account SET auth_provider = 'local', employee_no = $2, password_hash = crypt($3, gen_salt('bf', 4)) WHERE user_id = $1",
        uid(name), emp_no, password,
    )
    await owner.execute(
        "INSERT INTO upmutok_accounts.current_personnel VALUES ($1,$2,$3,$4,$5,$6,$7,'담당',NULL,$8,$9,$10)",
        company, uid(name), uuid4(), f"role-{name}", f"role-{name}", emp_no, dept, date(2026, 1, 1), role, hr_active,
    )


def test_temporarily_locked_account_cannot_be_reactivated_and_needs_unlock(monkeypatch):
    """일시 잠금 계정은 감사 분기가 분리되어도(잠금 행 보존) 관리 풀·권한 없는 구성 모두 복직·세션이 막히고 정식 unlock 으로만 복구됨."""
    import httpx
    from rag_api.auth.login import COOKIE
    from rag_shared.errors import ApiError

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            app = client._transport.app
            dsn = await owner.fetchval("SELECT 'postgresql://postgres@127.0.0.1:' || inet_server_port() || '/' || current_database()")
            origin, company, auth_pool, managed_pool = await _setup_managed_local(owner, app, dsn)
            try:
                await add(owner, "company_admin", "company_admin")
                await add(owner, "normal_off", "employee", status="inactive")
                await _add_local_person(owner, company, "locadmin", "admin", "pw-admin", hr_active=True, dept="COMMON", emp_no="E0001")
                await _add_local_person(owner, company, "locked", "employee", "pw-lock", hr_active=False, dept="HR", emp_no="E0002")
                admin_tok = await app.state.login_service.verify("role-locadmin", "pw-admin", "127.0.0.1")
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, cookies={COOKIE: admin_tok}) as local_http:
                    lock_res = await local_http.post(
                        f"/api/v1/auth/accounts/{uid('locked')}/lock",
                        headers={"Origin": origin}, json={"password": "pw-admin"},
                    )
                    assert (lock_res.status_code, lock_res.json()) == (200, {"status": "locked"})

                    # 과거 분기 파티션으로 잠금 사건을 옮긴 뒤 실제 분기 이관처럼 파티션을 분리(account_lock 행 보존, 현재 분기 감사는 유지)
                    await owner.execute(
                        "CREATE TABLE IF NOT EXISTS public.auth_audit_log_2025_q1 PARTITION OF public.auth_audit_log"
                        " FOR VALUES FROM ('2025-01-01 00:00:00+09') TO ('2025-04-01 00:00:00+09')"
                    )
                    await owner.execute(
                        "UPDATE public.auth_audit_log SET created_at = '2025-01-15 00:00:00+09'"
                        " WHERE target_user_id = $1 AND action = 'deactivate'",
                        uid("locked"),
                    )
                    await owner.execute("ALTER TABLE public.auth_audit_log DETACH PARTITION public.auth_audit_log_2025_q1")
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE target_user_id = $1", uid("locked")) == 0
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid("locked")) == 1

                    # 1. 관리 풀·직접 읽기 권한이 없는 구성: 감사 부재로 풀지 않고 목록 후보 제외(`can=[]`) · 복직·비활성화 보류(`409 LOCK_STATE_UNVERIFIED`)
                    app.state.managed_account_pool = None
                    listed_unverified = await found(client, "company_admin", status="INACTIVE")
                    assert listed_unverified["locked"]["can"] == [] and listed_unverified["normal_off"]["can"] == []
                    for target_name in ("locked", "normal_off"):
                        st, body = await back(client, "company_admin", target_name)
                        assert (st, body["error"]["code"], body["error"]["detail"]["reason"]) == (409, "CONFLICT", "LOCK_STATE_UNVERIFIED")
                    deact_u = await client.post(
                        f"/admin/v1/accounts/{uid('locked')}/deactivate",
                        headers={"x-actor": "company_admin"}, json={"cause": "resigned"},
                    )
                    assert (deact_u.status_code, deact_u.json()["error"]["code"], deact_u.json()["error"]["detail"]["reason"]) == (409, "CONFLICT", "LOCK_STATE_UNVERIFIED")
                    assert await audits(owner, "deactivate") == []
                    assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("locked")) == "inactive"
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid("locked")) == 1
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE user_id = $1", uid("locked")) == 0

                    # 2. 관리 풀이 있는 구성: 감사 분기가 분리된 상태 그대로 account_lock 원장으로 정확히 판정(`409 ACCOUNT_LOCKED`)
                    app.state.managed_account_pool = managed_pool
                    listed = await found(client, "company_admin", status="INACTIVE")
                    assert listed["locked"]["can"] == [] and listed["normal_off"]["can"] == ["reactivate", "deactivate"]
                    status, body = await back(client, "company_admin", "locked")
                    assert (status, body["error"]["code"], body["error"]["detail"]["reason"]) == (409, "CONFLICT", "ACCOUNT_LOCKED")
                    deact_l = await client.post(
                        f"/admin/v1/accounts/{uid('locked')}/deactivate",
                        headers={"x-actor": "company_admin"}, json={"cause": "resigned"},
                    )
                    assert (deact_l.status_code, deact_l.json()["error"]["code"], deact_l.json()["error"]["detail"]["reason"]) == (409, "CONFLICT", "ACCOUNT_LOCKED")
                    assert await audits(owner, "deactivate") == []
                    assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("locked")) == "inactive"
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid("locked")) == 1
                    assert await audits(owner, "reactivate") == []
                    with pytest.raises(ApiError) as err:
                        await app.state.login_service.verify("role-locked", "pw-lock", "127.0.0.1")
                    assert err.value.http_status == 403
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE user_id = $1", uid("locked")) == 0

                    # HR 비활성 상태에서는 정식 unlock 도 거부
                    denied = await local_http.post(
                        f"/api/v1/auth/accounts/{uid('locked')}/unlock",
                        headers={"Origin": origin}, json={"password": "pw-admin"},
                    )
                    assert denied.status_code == 409
                    assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("locked")) == "inactive"
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid("locked")) == 1

                    # HR 활성 충족 후 정식 unlock 으로만 복구 + 로그인 가능
                    await owner.execute("UPDATE upmutok_accounts.current_personnel SET active = true WHERE recipient = $1", uid("locked"))
                    unlocked = await local_http.post(
                        f"/api/v1/auth/accounts/{uid('locked')}/unlock",
                        headers={"Origin": origin}, json={"password": "pw-admin"},
                    )
                    assert (unlocked.status_code, unlocked.json()) == (200, {"status": "active"})
                    assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid("locked")) == "active"
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid("locked")) == 0
                    assert len(await audits(owner, "reactivate")) == 1
                    assert await app.state.login_service.verify("role-locked", "pw-lock", "127.0.0.1")

                    # 일반 비활성 계정은 정상 reactivate 가능
                    assert (await back(client, "company_admin", "normal_off"))[0] == 200
            finally:
                await auth_pool.close()
                await managed_pool.close()
    asyncio.run(run())


def test_concurrent_unlock_and_reactivate_have_no_deadlock_or_503(monkeypatch):
    """2개 DB 연결에서 동일 대상 unlock + reactivate, 그리고 pin(actor) + actor 대상 변경을 동시 실행해도 교착·503 0건."""
    import httpx
    from rag_api.auth.login import COOKIE

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            app = client._transport.app
            dsn = await owner.fetchval("SELECT 'postgresql://postgres@127.0.0.1:' || inet_server_port() || '/' || current_database()")
            origin, company, auth_pool, managed_pool = await _setup_managed_local(owner, app, dsn)
            try:
                await add(owner, "company_admin", "company_admin")
                await _add_local_person(owner, company, "locadmin", "admin", "pw-admin", hr_active=True, dept="COMMON", emp_no="E1001")
                await _add_local_person(owner, company, "locadmin2", "admin", "pw-admin2", hr_active=True, dept="COMMON", emp_no="E1002")
                admin_tok = await app.state.login_service.verify("role-locadmin", "pw-admin", "127.0.0.1")

                async def wait_both_queued(task_a, task_b) -> None:
                    async with asyncio.timeout(10):
                        while await owner.fetchval(
                            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                            " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                        ) < 2:
                            assert not task_a.done() and not task_b.done()
                            await asyncio.sleep(0.01)

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, cookies={COOKIE: admin_tok}) as local_http:
                    # 1. 동일 대상에 대한 동시 unlock(managed_pool) + reactivate(rag_app pool): 잠금 장벽 동시 해제 포함 6회
                    for idx in range(6):
                        name = f"race{idx}"
                        await _add_local_person(owner, company, name, "employee", "pw-race", hr_active=True, dept="HR", emp_no=f"E20{idx}")
                        lock_res = await local_http.post(
                            f"/api/v1/auth/accounts/{uid(name)}/lock",
                            headers={"Origin": origin}, json={"password": "pw-admin"},
                        )
                        assert lock_res.status_code == 200
                        async with owner.transaction():
                            await owner.execute("SELECT pg_advisory_xact_lock(1, hashtext('account-roles'))")
                            t_unlock = asyncio.create_task(local_http.post(
                                f"/api/v1/auth/accounts/{uid(name)}/unlock",
                                headers={"Origin": origin}, json={"password": "pw-admin"},
                            ))
                            t_react = asyncio.create_task(back(client, "company_admin", name))
                            await wait_both_queued(t_unlock, t_react)
                        unlock_res, (react_status, react_body) = await asyncio.gather(t_unlock, t_react)
                        assert unlock_res.status_code == 200 and unlock_res.json() == {"status": "active"}
                        assert react_status in (404, 409), (react_status, react_body)
                        if react_status == 409:
                            assert react_body["error"]["detail"]["reason"] == "ACCOUNT_LOCKED"
                        assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid(name)) == "active"
                        assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid(name)) == 0
                        rows = [line for line in await audits(owner, "reactivate") if line["target"] == uid(name)]
                        assert len(rows) == 1 and rows[0].get("event") == "unlock"

                    # 2. pin(actor) 행 잠금과 actor 대상 계정 변경(set_end_date) 동시 실행: 잠금 장벽 동시 해제 포함 4회(교착·503 0건)
                    for idx in range(4):
                        name = f"pin{idx}"
                        await _add_local_person(owner, company, name, "employee", "pw-pin", hr_active=True, dept="HR", emp_no=f"E30{idx}")
                        assert (await local_http.post(
                            f"/api/v1/auth/accounts/{uid(name)}/lock",
                            headers={"Origin": origin}, json={"password": "pw-admin"},
                        )).status_code == 200
                        target_day = day(10 + idx)
                        async with owner.transaction():
                            await owner.execute("SELECT pg_advisory_xact_lock(1, hashtext('account-roles'))")
                            t_unlock = asyncio.create_task(local_http.post(
                                f"/api/v1/auth/accounts/{uid(name)}/unlock",
                                headers={"Origin": origin}, json={"password": "pw-admin"},
                            ))
                            t_end = asyncio.create_task(end(client, "company_admin", "locadmin", target_day))
                            await wait_both_queued(t_unlock, t_end)
                        unlock_res, (end_status, _end_body) = await asyncio.gather(t_unlock, t_end)
                        assert unlock_res.status_code == 200 and end_status == 200
                        assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid(name)) == "active"
                        assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid(name)) == 0
                        assert str(await owner.fetchval("SELECT access_end_date FROM user_account WHERE user_id = $1", uid("locadmin"))) == target_day
            finally:
                await auth_pool.close()
                await managed_pool.close()
    asyncio.run(run())


@pytest.mark.parametrize("pool_size", [1, 4])
def test_concurrent_unlock_and_reactivate_under_pool_saturation(monkeypatch, pool_size):
    """관리 풀 연결 1/1 및 4/4 포화 조건에서 unlock · reactivate · 목록 조회가 기한 내 종료되고 503·중복 감사·상태 불일치 0건."""
    import httpx
    from rag_api.auth.login import COOKIE

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            app = client._transport.app
            dsn = await owner.fetchval("SELECT 'postgresql://postgres@127.0.0.1:' || inet_server_port() || '/' || current_database()")
            origin, company, auth_pool, managed_pool = await _setup_managed_local(owner, app, dsn, max_size=pool_size)
            try:
                await add(owner, "company_admin", "company_admin")
                await _add_local_person(owner, company, "locadmin", "admin", "pw-admin", hr_active=True, dept="COMMON", emp_no="E5001")
                admin_tok = await app.state.login_service.verify("role-locadmin", "pw-admin", "127.0.0.1")
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, cookies={COOKIE: admin_tok}) as local_http:
                    for round_idx in range(3):
                        names = [f"sat{pool_size}_{round_idx}_{i}" for i in range(pool_size)]
                        for i, name in enumerate(names):
                            await _add_local_person(owner, company, name, "employee", "pw-sat", hr_active=True, dept="HR", emp_no=f"S{pool_size}{round_idx}{i}")
                            assert (await local_http.post(
                                f"/api/v1/auth/accounts/{uid(name)}/lock",
                                headers={"Origin": origin}, json={"password": "pw-admin"},
                            )).status_code == 200
                        unlock_calls = [
                            local_http.post(f"/api/v1/auth/accounts/{uid(name)}/unlock",
                                            headers={"Origin": origin}, json={"password": "pw-admin"})
                            for name in names
                        ]
                        react_calls = [back(client, "company_admin", name) for name in names]
                        # 라운드마다 시작 순서를 바꿔 unlock 먼저·reactivate 먼저 모두 풀 포화 경합
                        tasks = [*react_calls, *unlock_calls] if round_idx % 2 else [*unlock_calls, *react_calls]
                        async with asyncio.timeout(15):
                            results = await asyncio.gather(*tasks, found(client, "company_admin", status="INACTIVE"))
                        listed = results[-1]
                        assert isinstance(listed, dict)
                        first, second = results[:pool_size], results[pool_size:-1]
                        unlock_results, react_results = (second, first) if round_idx % 2 else (first, second)
                        for u_res, (r_status, r_body), name in zip(unlock_results, react_results, names, strict=True):
                            assert u_res.status_code == 200 and u_res.json() == {"status": "active"}
                            assert r_status in (404, 409), (r_status, r_body)
                            if r_status == 409:
                                assert r_body["error"]["detail"]["reason"] == "ACCOUNT_LOCKED"
                            assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid(name)) == "active"
                            assert await owner.fetchval("SELECT count(*) FROM upmutok_accounts.account_lock WHERE user_id = $1", uid(name)) == 0
                            rows = [line for line in await audits(owner, "reactivate") if line["target"] == uid(name)]
                            assert len(rows) == 1 and rows[0].get("event") == "unlock"
            finally:
                await auth_pool.close()
                await managed_pool.close()
    asyncio.run(run())


def test_concurrent_deactivate_and_password_change_have_no_deadlock_or_503(monkeypatch):
    """동일 계정의 즉시 비활성화(deactivate)와 본인 비밀번호 변경(me/password)을 동시 실행해도 교착·503 0건."""
    import importlib.util
    import sys
    from types import SimpleNamespace
    import httpx
    from rag_api.auth.login import COOKIE

    if importlib.util.find_spec("bcrypt") is None:
        fake_bcrypt = SimpleNamespace(
            gensalt=lambda rounds=12, prefix=b"2a": b"$2a$04$000000000000000000000u",
            hashpw=lambda pw, salt: salt + b"0" * 31,
        )
        monkeypatch.setitem(sys.modules, "bcrypt", fake_bcrypt)

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            app = client._transport.app
            dsn = await owner.fetchval("SELECT 'postgresql://postgres@127.0.0.1:' || inet_server_port() || '/' || current_database()")
            origin, company, auth_pool, managed_pool = await _setup_managed_local(owner, app, dsn)
            try:
                await add(owner, "company_admin", "company_admin")
                for idx in range(4):
                    name = f"pw_race_{idx}"
                    await _add_local_person(owner, company, name, "employee", "pw-user12", hr_active=True, dept="HR", emp_no=f"P90{idx}")
                    tok = await app.state.login_service.verify(f"role-{name}", "pw-user12", "127.0.0.1")
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, cookies={COOKIE: tok}) as user_http:
                        deact_res, pw_res = await asyncio.gather(
                            client.post(f"/admin/v1/accounts/{uid(name)}/deactivate", headers={"x-actor": "company_admin"}, json={"cause": "resigned"}),
                            user_http.post("/api/v1/auth/accounts/me/password", headers={"Origin": origin},
                                           json={"password": "pw-user12", "new_password": "new-pw-1234", "confirmation": "new-pw-1234"}),
                        )
                    assert deact_res.status_code == 200, deact_res.text
                    assert pw_res.status_code in (200, 401, 403), (pw_res.status_code, pw_res.text)
                    assert await owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", uid(name)) == "inactive"
                    assert await owner.fetchval("SELECT count(*) FROM upmutok_auth.session WHERE user_id = $1 AND (revoked_at IS NULL OR token_hash IS NOT NULL)", uid(name)) == 0
            finally:
                await auth_pool.close()
                await managed_pool.close()
    asyncio.run(run())
