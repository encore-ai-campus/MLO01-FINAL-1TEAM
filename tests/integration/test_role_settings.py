"""역할(`roles`)과 역할 이름이 든 설정의 저장: 누가 저장하나, 없는 이름, 쓰는 역할 빼기, 이름 표. 실제 PostgreSQL + `rag_app`."""
import asyncio

import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from roles_common import add, audits, put, roles_with, two_apps

from rag_api.settings import account_lock, policies
from rag_shared.policy_settings import DEFAULTS

HEAD = {"name": "본부장", "grade_a": ["own_dept", "FIN"], "can": ["change_a_access"]}
WHO = {"who": {"roles": ["DIVISION_HEAD"]}}
# 역할 이름을 적는 설정마다 DIVISION_HEAD 를 적은 값과 그 칸
NAMING = {
    "document_permissions": ({"rules": [WHO | {"actions": ["browse"], "scope": "all"}]}, "value.rules.0.who.roles"),
    "upload_review_permissions": ({"rules": [], "deny": [WHO | {"actions": ["approve"], "when": "uploaded_by_me"}], "block_overwrite_pending_review": True}, "value.deny.0.who.roles"),
    "document_view_permissions": ({"rules": [WHO | {"allowed_depts": "all"}], "hide_answers_citing_levels": []}, "value.rules.0.who.roles"),
    "account_permissions": ({"rules": [WHO | {"roles": ["EMPLOYEE"]}]}, "value.rules.0.who.roles"),
    "feature_permissions": ({"rules": [WHO | {"scope": "all", "actions": ["review_feedback"]}]}, "value.rules.0.who.roles"),
    "ontology_policy": ({"change_requests": {"roles": ["DIVISION_HEAD"]}}, "value.change_requests.roles"),
}


def test_only_the_company_administrator_saves_roles_and_the_names_go_to_the_table(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            for name, role in (("company_admin", "company_admin"), ("admin", "admin"), ("mgr", "dept_manager")):
                await add(owner, name, role)
            value = roles_with(DIVISION_HEAD=HEAD)
            for name in ("admin", "mgr"):
                assert (await put(client, name, "roles", value))[1].get("code") == "ROLE_REQUIRED"
            status, body = await put(client, "company_admin", "roles", value)
            assert (status, body["value"], body["sync_details"]) == (200, value, {"app": "synced", "pipe": "synced"})
            assert await owner.fetchval("SELECT count(*) FROM account_role WHERE role_id = 'division_head'") == 1
            status, body = await put(client, "company_admin", "roles", roles_with(), 1)  # 아무도 안 쓰는 역할은 뺌. 이름은 표에 남음
            assert status == 200, body
            assert await owner.fetchval("SELECT count(*) FROM account_role WHERE role_id = 'division_head'") == 1
            assert [(a["key"], a["before_version"]) for a in await audits(owner, "policy_update")] == [("roles", 0), ("roles", 1)]
            assert await put(client, "company_admin", "roles", roles_with(HEAD=HEAD | {"grade_a": ["own_dept", "NOPE"]}), 2) == (422, {
                "code": "VALIDATION_FAILED", "message": "value.roles.HEAD.grade_a: 'NOPE' 은(는) 없는 부서 코드입니다.", "field": "value.roles.HEAD.grade_a"} | {"trace_id": ANY_TRACE})
    asyncio.run(run())


class _Any:
    def __eq__(self, other):
        return isinstance(other, str)


ANY_TRACE = _Any()


@pytest.mark.parametrize("key", NAMING)
def test_a_role_must_exist_to_be_named_and_cannot_leave_while_named(monkeypatch, key):
    value, field = NAMING[key]

    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            status, error = await put(client, "company_admin", key, value)
            assert (status, error.get("field")) == (422, field), error
            assert (await put(client, "company_admin", "roles", roles_with(DIVISION_HEAD=HEAD)))[0] == 200
            assert (await put(client, "company_admin", key, value))[0] == 200
            status, error = await put(client, "company_admin", "roles", roles_with(), 1)
            assert (status, error.get("detail")) == (409, {"reason": "ROLE_IN_USE", "roles": [{"role": "DIVISION_HEAD", "accounts": 0, "settings": [key]}]})
    asyncio.run(run())


def test_a_role_in_use_by_accounts_cannot_leave_but_a_closed_account_does_not_hold_it(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            assert (await put(client, "company_admin", "roles", roles_with(DIVISION_HEAD=HEAD)))[0] == 200
            for name, status in (("a", "active"), ("b", "pending"), ("c", "inactive")):
                await add(owner, name, "division_head", status=status)
            status, error = await put(client, "company_admin", "roles", roles_with(), 1)
            assert (status, error.get("detail", {}).get("roles")) == (409, [{"role": "DIVISION_HEAD", "accounts": 2, "settings": []}])
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE role = 'division_head'")
            assert (await put(client, "company_admin", "roles", roles_with(), 1))[0] == 200
    asyncio.run(run())


def test_a_role_that_opens_other_departments_is_not_written_in_the_account_rules(monkeypatch):
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            await put(client, "company_admin", "roles", roles_with(DIVISION_HEAD=HEAD, TEAM_LEAD={"name": "팀장", "grade_a": ["own_dept"]}))
            for role, want in (("DIVISION_HEAD", (422, "value.rules.0.roles")), ("TEAM_LEAD", (200, None))):
                status, body = await put(client, "company_admin", "account_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": [role]}]})
                assert (status, body.get("field")) == want
            assert (await put(client, "company_admin", "account_permissions", {"rules": [WHO | {"roles": ["*"]}]}, 1))[0] == 200  # 누가 칸에는 적음
    asyncio.run(run())


@pytest.mark.parametrize("key", ["roles", "account_permissions", "document_permissions"])
def test_the_editor_is_asked_again_after_the_wait(monkeypatch, key):
    """기다리는 사이에 역할이 바뀐 사람의 저장은 지나가지 않음."""
    async def run():
        async with two_apps(monkeypatch) as (owner, client, _):
            await add(owner, "company_admin", "company_admin")
            await add(owner, "other", "company_admin")
            real = account_lock.lock_accounts

            async def demoted_while_waiting(conn):
                await owner.execute("UPDATE user_account SET role = 'employee' WHERE login_id = 'role-company_admin'")
                await real(conn)
            monkeypatch.setattr(policies, "lock_accounts", demoted_while_waiting)
            status, error = await put(client, "company_admin", key, DEFAULTS[key].model_dump(mode="json"))
            assert (status, error.get("code")) == (403, "ROLE_REQUIRED")
            assert await owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key = $1", key) == 0 and not await audits(owner, "policy_update")
    asyncio.run(run())
