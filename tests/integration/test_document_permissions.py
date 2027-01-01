"""회사가 바꾼 권한 규칙(`document_permissions`)이 앱 전체에서 그대로 움직이는지. 실제 `rag_app` 계정.

저장한 규칙이 앱을 다시 시작하지 않고 다음 요청부터 먹는지(회사 나 · 다), 거부의 차례, 아무 규칙이나 넣어도 숨길 A급이 드러나지 않는지, 겹쳐 온 요청.
"""
import asyncio
import json
import random
from collections import Counter
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
from company_rules import sees
from fakes import settings_snapshot
from integration_common import apply_increment
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from test_api_documents_admin import DOCS, _ctx, _make_app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_api_settings import CHIEF_ID, _base_app_env, _seed_base
from test_document_rules_before import DOCUMENTS, JOBS, LOGS, PEOPLE, PICKED, VERSIONS, Recorder, ask, requests, seed, sign_in

from rag_api import main as api_main
from rag_api.audit import later
from rag_shared.auth_context import get_auth_context
from rag_shared.policy_settings import DEFAULTS, parse_setting

POLICIES = "/admin/v1/settings/policies"
ACTIONS = ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable", "rollback", "reactivate", "update_acl", "change_owner"]
ADMIN_ALL = {"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ACTIONS}
COMPANY_NA = [ADMIN_ALL, {"who": {"roles": ["EMPLOYEE"], "depts": ["HR"]}, "scope": "all", "actions": ["browse", "unpublish", "extend"]}]
COMPANY_DA = [{"who": {"roles": ["ADMIN"]}, "scope": "all", "security_levels": ["C", "D"], "actions": [a for a in ACTIONS if a != "set_discoverable"]},
              {"who": {"roles": ["ADMIN"]}, "scope": "own_dept", "actions": ACTIONS}]
WHO = {**PEOPLE, "company_admin": _ctx(CHIEF_ID, "COMPANY_ADMIN", "FIN"), "emp_hr": _ctx(HR, "EMPLOYEE", "HR"), "picked": _ctx(PICKED, "EMPLOYEE", "HR"),
       "fin_moved": _ctx(FIN, "EMPLOYEE", "HR"), "lgl": _ctx(HR, "DEPT_MANAGER", "LGL"), "admin_blank": _ctx(HR, "ADMIN", "  "), "picked_blank": _ctx(PICKED, "EMPLOYEE", None)}
WAS_GRADE_A = UUID(int=3002)  # 지금 B급인 `R-CLOSED` 의, A급이던 보관 판
WHY = {"json": {"reason": "규칙 시험"}}


def manager(*actions: str) -> list[dict]:
    """자기 부서 소관 문서에 이 행위만 하는 부서 관리자."""
    return [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": list(actions)}]


@asynccontextmanager
async def seeded():
    async with isolated_db() as db:
        await apply_increment(db.owner, "20261209_01_review_task_update_grant")
        await apply_increment(db.owner, "20261209_02_pipeline_job_result_select_grant")
        await seed(db.owner)
        await db.owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, role, status) VALUES ($1, 'chief_set', '대표이사', 'FIN', 'company_admin', 'active') ON CONFLICT (user_id) DO NOTHING", CHIEF_ID)
        yield db


@asynccontextmanager
async def running_app(db, monkeypatch):
    """설정을 DB 에서 읽어 뜨는 앱 전체."""
    await _seed_base(db.owner)
    for k, v in _base_app_env(db.dsn("rag_app"), {"SETTINGS_REFRESH_S": "60"}).items():  # 저장이 곧바로 반영되는지. 주기 갱신에 기대지 않음
        monkeypatch.setenv(k, v)
    app = api_main.create_app(auth_resolver=sign_in(WHO))
    async with app.router.lifespan_context(app), http(app) as client:
        yield client


async def save(client, key: str, value: dict, version: int) -> None:
    r = await client.put(f"{POLICIES}/{key}", headers={"x-actor": "company_admin"}, json={"version": version, "value": value, "reason": "규칙 시험"})
    assert (r.status_code, r.json().get("sync_details", {}).get("app")) == (200, "synced"), r.text


async def denials(owner) -> list[tuple]:
    """남은 `acl_denied`(문서, 길). 읽고 나면 다음 부름에는 새것만."""
    await later.drain()
    rows = await owner.fetch("SELECT log_id, detail_json ->> 'doc_id' AS doc, detail_json ->> 'via' AS via, detail_json ->> 'reason' AS reason"
                             " FROM auth_audit_log WHERE action = 'acl_denied' ORDER BY created_at")
    assert all(r["reason"] in ("grade_a_denied", "dept_forbidden") for r in rows)
    seen = denials.__dict__.setdefault("seen", set())
    new = [(r["doc"], r["via"]) for r in rows if r["log_id"] not in seen]
    seen.update(r["log_id"] for r in rows)
    return new


class Caller:
    def __init__(self, client):
        self.client = client

    async def list(self, actor: str, view: str = "all"):
        r = await self.client.get(DOCS, headers={"x-actor": actor}, params={"view": view})
        return sorted(d["doc_id"] for d in r.json()["documents"] if d["doc_id"].startswith("R-")) if r.status_code == 200 else r.status_code

    async def code(self, actor: str, path: str, **kw) -> int:
        """`kw` 가 없으면 GET, 있으면 POST."""
        return (await self.client.request("POST" if kw else "GET", DOCS + path, headers={"x-actor": actor}, **kw)).status_code


def test_company_na_gives_unpublishing_to_hr_employees_without_a_restart(monkeypatch):
    """회사 나: 부서 관리자는 검수만, 내리기 · 연장은 인사팀 직원."""
    async def run():
        async with seeded() as db, running_app(db, monkeypatch) as client:
            call = Caller(client)
            assert (await call.list("emp_hr"), await call.code("emp_hr", "/R-C/unpublish", **WHY)) == (403, 403)
            assert await call.list("fin") == sorted(d[0] for d in DOCUMENTS if d[1] == "FIN" and d[0] != "R-A-OUT")  # 소관이어도 인사팀만 읽는 문서는 안 보임(19차 39줄)
            await save(client, "document_permissions", {"rules": COMPANY_NA}, 0)

            what_hr_reads = sorted(d[0] for d in DOCUMENTS if d[3] != "A" and {"HR", "ALL_EMP"} & set(d[4]))  # 인사팀만 읽는 A급(R-A-OUT)도 사원에게는 안 보임
            assert await call.list("emp_hr") == what_hr_reads
            detail = (await client.get(f"{DOCS}/R-C", headers={"x-actor": "emp_hr"})).json()
            assert detail["allowed_actions"] == ["browse", "unpublish", "extend"] and detail["restore_job"] is not None
            context = (await client.get("/api/v1/ui/context", headers={"x-actor": "emp_hr"})).json()["workflow_capabilities"]
            assert (context["document_actions"], context["can_review"]) == (["browse", "unpublish", "extend"], False)
            assert await denials(db.owner) == []
            assert await call.code("emp_hr", "/R-A-IN") == 404 and await denials(db.owner) == [("R-A-IN", "review")]
            assert await call.code("emp_hr", "/R-A-IN/unpublish", **WHY) == 404 and await denials(db.owner) == [("R-A-IN", "manage")]
            assert (await call.code("emp_hr", "/R-SELF"), await call.code("emp_hr", "/R-SELF/unpublish", **WHY)) == (404, 404)  # 재무팀만 읽는 B급도
            assert await denials(db.owner) == [("R-SELF", "review"), ("R-SELF", "manage")]
            assert await call.code("emp_hr", "/R-C/expire", **WHY) == 403
            assert await call.code("emp_hr", f"/R-C/versions/{VERSIONS['R-C', 'v1.2']}/diff") == 403  # 본문은 안 열림
            assert await call.code("emp_hr", "/R-C/unpublish", **WHY) == 200

            assert (await call.list("emp"), await call.code("emp", "/R-C/unpublish", **WHY)) == (403, 403)  # 재무팀 직원
            assert (await call.list("fin"), await call.code("fin", "/R-C/unpublish", **WHY)) == (403, 403)
            assert await call.list("fin", "review") == ["R-A-IN", "R-C", "R-SELF"]  # 검수는 그대로
            assert (await call.code("fin", "/R-C"), await call.code("fin", "/R-DRAFT")) == (200, 404)
            waiting = (await client.get(f"{DOCS}/R-C", headers={"x-actor": "fin"})).json()
            assert waiting["allowed_actions"] == ["browse"] and waiting["pending"]["can_approve"] is True and waiting["restore_job"] is not None
            assert await call.code("fin", f"/R-C/versions/{VERSIONS['R-C', 'v1.2']}/reject", **WHY) == 200

    asyncio.run(run())


def test_company_da_keeps_other_departments_grade_b_from_the_admin(monkeypatch):
    """회사 다: 부서 관리자 없이 지정 검수자만, 전사 관리자도 다른 부서 B급을 못 봄. 설정 둘을 함께 고쳐야 함."""
    async def run():
        async with seeded() as db, running_app(db, monkeypatch) as client:
            call = Caller(client)
            assert await call.list("admin") == sorted(d[0] for d in DOCUMENTS)
            await save(client, "document_permissions", {"rules": COMPANY_DA}, 0)
            assert await call.list("admin") == ["R-BROKEN", "R-C"]
            assert (await call.code("admin", "/R-SELF"), await call.code("admin", "/R-B")) == (404, 404)  # 기본값에서 ADMIN 은 다른 부서 B급 못 봄(12-31 사용자)

            review = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            review["review"] |= {"roles": {}, "designated_reviewers": [
                {"user_id": str(PICKED), "dept_codes": ["FIN"], "doc_types": ["official_policy", "ojt_guide"], "can_approve": True, "can_reject": True}]}
            await save(client, "upload_review_permissions", read_old(review).model_dump(mode="json"), 0)
            assert [await call.code("admin", f"/{d[0]}") for d in DOCUMENTS] == [200, 404, 404, 404, 404, 404, 404, 200]
            assert await call.list("admin", "review") == []
            assert await call.code("admin", "/R-SELF/unpublish", **WHY) == 404
            assert (await call.list("fin"), await call.list("fin", "review"), await call.code("fin", "/R-C")) == (403, 403, 403)
            assert (await call.list("picked"), await call.list("picked", "review")) == (403, ["R-C"])  # 지정 검수자도 재무팀만 읽는 문서는 못 봄
            assert await call.code("picked", f"/R-SELF/versions/{VERSIONS['R-SELF', 'v1.0']}/diff") == 404
            assert await call.code("picked", f"/R-C/versions/{VERSIONS['R-C', 'v1.2']}/diff") == 200

    asyncio.run(run())


async def blocked(owner, who: str = "rag_app") -> None:
    """그 계정의 요청이 문서 줄의 잠금을 기다릴 때까지."""
    for _ in range(200):
        if await owner.fetchval("SELECT EXISTS (SELECT FROM pg_locks l JOIN pg_stat_activity a USING (pid)"
                                " WHERE NOT l.granted AND a.usename = $1 AND a.datname = current_database())", who):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("잠금을 기다리는 요청이 없음")


def test_a_request_keeps_the_rules_it_started_with(monkeypatch):
    """문서를 기다리는 사이에 규칙이 바뀌어도 그 요청은 처음 판으로 끝나고, 다음 요청은 새 판을 봄."""
    async def run():
        async with seeded() as db, running_app(db, monkeypatch) as client:
            call = Caller(client)
            await save(client, "document_permissions", {"rules": COMPANY_NA}, 0)
            holder = await asyncpg.connect(db.dsn("postgres"))
            try:
                tr = holder.transaction()
                await tr.start()
                await holder.execute("SELECT 1 FROM document WHERE doc_id = 'R-C' FOR UPDATE")
                running = asyncio.create_task(client.post(f"{DOCS}/R-C/unpublish", headers={"x-actor": "emp_hr"}, **WHY))
                await blocked(db.owner)
                await save(client, "document_permissions", {"rules": [ADMIN_ALL]}, 1)
                assert await call.list("emp_hr") == 403
                await tr.rollback()
                first = await running
            finally:
                await holder.close()
            assert (first.status_code, first.json()["allowed_actions"]) == (200, ["browse", "unpublish", "extend"]), first.text
            assert await call.code("emp_hr", "/R-B/unpublish", **WHY) == 403

    asyncio.run(run())


def test_a_document_moved_while_waiting_is_judged_as_it_is_now():
    """소관 부서나 등급을 바꾸는 요청이 먼저 끝나면, 기다리던 요청은 바뀐 문서로 판정됨."""
    async def run():
        async with seeded() as db, role_pool(db, "rag_app") as pool:
            app = _make_app(pool)
            app.dependency_overrides[get_auth_context] = sign_in(WHO)
            async with http(app) as client:
                async def raced(actor: str, doc: str, change: str) -> int:
                    holder = await asyncpg.connect(db.dsn("postgres"))
                    try:
                        async with holder.transaction():
                            await holder.execute(f"UPDATE document SET {change} WHERE doc_id = $1", doc)
                            running = asyncio.create_task(client.post(f"{DOCS}/{doc}/unpublish", headers={"x-actor": actor}, **WHY))
                            await blocked(db.owner)
                        return (await running).status_code
                    finally:
                        await holder.close()

                assert await raced("fin", "R-C", "dept_owner = 'HR'") == 404 and await denials(db.owner) == []
                app.state.settings_snapshot = settings_snapshot(document_permissions=parse_setting("document_permissions", {"rules": COMPANY_NA}))
                assert await raced("emp_hr", "R-B", "security_level = 'A', allowed_depts = '{FIN}', is_discoverable = false") == 404
                assert await denials(db.owner) == [("R-B", "manage")]
                assert await db.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_unpublish'") == 0
                assert await db.owner.fetchval("SELECT count(*) FROM document WHERE doc_id IN ('R-C', 'R-B') AND current_version_id IS NOT NULL") == 2

    asyncio.run(run())


class Tries:
    """요청마다 되돌리는 연결 하나에서 규칙을 바꿔 가며 부름."""
    def __init__(self, conn):
        self.recorder = Recorder(conn)
        self.app = _make_app(self.recorder)
        self.app.dependency_overrides[get_auth_context] = sign_in(WHO)

    def rules(self, rules: list[dict], review: dict | None = None):
        workflow = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
        self.app.state.settings_snapshot = settings_snapshot(
            document_permissions=parse_setting("document_permissions", {"rules": rules}),
            upload_review_permissions=read_old(workflow if review is None else workflow | {"review": review}))

    async def __call__(self, actor: str, method: str, path: str, body: dict | None = None) -> dict:
        return await ask(self.app, self.recorder, actor, method, path, {} if body is None else {"json": body})


def outcome(seen: dict) -> tuple:
    """(상태, 까닭, 감사의 길). 감사는 막힘만."""
    error = seen["body"].get("error") or {}
    return seen["status"], (error.get("detail") or {}).get("reason") or error.get("field") or error.get("code"), [d["via"] for a, _, d in seen["audit"] if a == "acl_denied"]


@asynccontextmanager
async def tries():
    async with seeded() as db:
        on = UUID(int=3001)  # 존재 공개가 켜져 있던 때로 되돌리는 기록
        await db.owner.execute("INSERT INTO auth_audit_log (log_id, action, actor_user_id, detail_json) VALUES ($1, 'doc_acl_update', $2,"
                               " '{\"doc_id\": \"R-SELF\", \"before\": {\"is_discoverable\": true}, \"after\": {\"is_discoverable\": false}}')", on, HR)
        head = "---\ndoc_id: R-CLOSED\ndoc_type: official_policy\ndept_owner: HR\nallowed_depts: [HR]\nsecurity_level: A\n---\n# 본문\n"
        await db.owner.execute("INSERT INTO document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to)"
                               " VALUES ($1, 'R-CLOSED', 'v0.9', $2, repeat('9', 64), 'archived', '2025-01-01', '2025-12-31')", WAS_GRADE_A, head)
        conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
        try:
            yield Tries(conn), on
        finally:
            await conn.close()


def test_changing_who_reads_needs_every_action_and_refuses_in_order():
    async def run():
        async with tries() as (call, on):
            async def acl(doc: str, **body):
                return outcome(await call("fin", "PATCH", f"/{doc}/acl", {"reason": "규칙 시험", **body}))

            b_fin, a_fin = ({"security_level": level, "allowed_depts": ["FIN"]} for level in "BA")
            no_role = (403, "ROLE_REQUIRED", [])
            call.rules(manager("extend"))
            assert await acl("R-NONE", security_level="B") == no_role  # 입구가 입력보다 먼저
            call.rules(manager("update_acl"))
            assert await acl("R-NONE", security_level="B") == (422, "allowed_depts", [])
            assert await acl("R-NONE", **b_fin) == (404, "NOT_FOUND", []) and await acl("R-B", **b_fin) == (404, "NOT_FOUND", [])
            assert await acl("R-C", dept_owner="NOWHERE") == (422, "dept_owner", [])  # 부서 확인이 칸마다의 행위보다 먼저
            assert await acl("R-C", dept_owner="FIN") == (200, None, [])  # 바뀐 것이 없음
            assert await acl("R-C", **b_fin) == (200, None, [])
            assert await acl("R-C", dept_owner="HR") == no_role and await acl("R-C", **b_fin, dept_owner="HR") == no_role
            sealed = (403, "ROLE_REQUIRED", ["acl"])
            assert await acl("R-C", **a_fin) == sealed and await acl("R-A-IN", **b_fin) == sealed  # A급으로도, A급에서도
            assert await acl("R-A-OUT", **b_fin) == (404, "NOT_FOUND", ["acl"])  # 소관이어도 못 읽는 문서
            call.rules([{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "all", "actions": ["update_acl"]}])
            assert outcome(await call("hr", "PATCH", "/R-A-IN/acl", {"reason": "규칙 시험", **b_fin})) == (404, "NOT_FOUND", ["acl"])
            call.rules([ADMIN_ALL])
            assert outcome(await call("admin", "PATCH", "/R-C/acl", {"reason": "규칙 시험", **a_fin})) == (200, None, [])

            # 등급은 그대로 두고 허용 부서만 더하는 것도 본문을 여는 일이라, 소관 변경만으로는 안 됨
            hr_reads = {"security_level": "B", "allowed_depts": ["FIN", "HR"], "reason": "규칙 시험"}
            for action, want in (("change_owner", no_role), ("update_acl", (200, None, []))):
                call.rules([{"who": {"roles": ["EMPLOYEE"], "depts": ["FIN"]}, "scope": "all", "actions": [action]}])
                assert outcome(await call("emp", "PATCH", "/R-SELF/acl", hr_reads)) == want

            async def back(log_id, doc: str = "R-SELF"):
                return outcome(await call("fin", "POST", f"/{doc}/acl/rollback", {"log_id": str(log_id), "reason": "규칙 시험"}))
            call.rules(manager("update_acl"))
            assert await back(on) == no_role  # 되돌리기로 존재 공개가 켜짐
            assert await back(UUID(int=5)) == (404, "NOT_FOUND", []) and await back(LOGS["log-acl"]) == (422, "log_id", [])
            assert await back(LOGS["log-owner"], "R-C") == no_role and await back(LOGS["log-acl"], "R-C") == (200, None, [])
            call.rules(manager("update_acl", "set_discoverable"))
            assert await back(on) == (200, None, [])

    asyncio.run(run())


def test_a_person_without_a_department_works_with_the_rules_that_do_not_need_it():
    async def run():
        async with tries() as (call, _):
            async def seen(actor: str, view: str = "all"):
                got = await call(actor, "GET", f"?view={view}")
                return sorted(d["doc_id"] for d in got["body"]["documents"]) if got["status"] == 200 else got["status"]

            call.rules([ADMIN_ALL, *manager("extend")])
            assert (await seen("no_dept"), outcome(await call("no_dept", "POST", "/R-C/extend", {"effective_to": "2099-12-31"}))[0]) == (503, 503)
            call.rules(COMPANY_DA, {"roles": {}})
            assert await seen("admin_blank") == ["R-BROKEN", "R-C"]
            own = {"EMPLOYEE": {"scope": "own_dept", "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": True}}
            call.rules([ADMIN_ALL], {"roles": own})
            assert await seen("picked_blank", "review") == 503  # 쓸 수 있는 규칙이 없음
            call.rules([ADMIN_ALL], {"roles": own, "designated_reviewers": [
                {"user_id": str(PICKED), "dept_codes": ["FIN"], "doc_types": ["ojt_guide", "official_policy"], "can_approve": True, "can_reject": True}]})
            assert await seen("picked_blank", "review") == ["R-C"]  # 부서가 없어도 전 직원이 읽는 문서는 검수함
            assert (await call("picked_blank", "GET", f"/R-C/versions/{VERSIONS['R-C', 'v1.2']}/diff"))["status"] == 200

    asyncio.run(run())


def test_what_a_person_without_a_department_can_change_is_also_listed():
    """관리와 검수 가운데 한쪽에만 쓸 규칙이 있어도, 바꿀 수 있는 문서는 목록과 상세에 보여야 함."""
    every = {"doc_types": ["official_policy", "ojt_guide"], "can_approve": True, "can_reject": True}
    fin_only = [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": ["FIN"], "actions": ["unpublish"]}]
    picked = [{"user_id": str(HR), "dept_codes": ["FIN"], **every}]

    async def run():
        async with tries() as (call, _):
            async def seen(actor: str, view: str = "all"):
                got = await call(actor, "GET", f"?view={view}")
                return {d["doc_id"] for d in got["body"]["documents"]} if got["status"] == 200 else got["status"]

            async def unpublished(actor: str) -> list[int]:
                return [(await call(actor, "POST", f"/{doc[0]}/unpublish", WHY["json"]))["status"] for doc in DOCUMENTS]

            for actor, rules, review in (("no_dept", fin_only, None), ("admin_blank", [ADMIN_ALL], {"roles": {"ADMIN": {"scope": "own_dept", **every}}})):
                call.rules(rules, review)
                can = {doc[0] for doc, status in zip(DOCUMENTS, await unpublished(actor), strict=True) if status == 200}
                listed = await seen(actor)
                assert can and can <= listed, (actor, listed)
                assert {(await call(actor, "GET", f"/{doc}"))["status"] for doc in can} == {200}
            default = DEFAULTS["document_permissions"].model_dump(mode="json")["rules"]
            call.rules(default)
            assert await seen("no_dept") == 503 and set(await unpublished("no_dept")) == {503}
            call.rules(default, {"designated_reviewers": picked, "roles": {"DEPT_MANAGER": {"scope": "own_dept", **every}}})
            assert await seen("no_dept", "review") == {"R-C"} and set(await unpublished("no_dept")) == {503}  # 바꾸는 요청은 관리 규칙만 봄

    asyncio.run(run())


def test_the_review_list_holds_only_versions_whose_changes_open():
    """지금은 OJT 인데 대기 판이 사규인 문서: 한 종류만 검수하는 사람은 변경점도 승인도 막히므로 목록에도 없음."""
    async def run():
        async with seeded() as db:
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'doc_type: ojt_guide', 'doc_type: official_policy')"
                                   " WHERE version_id = $1", VERSIONS["R-SELF", "v1.0"])
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                for kinds, opens_it in ((["ojt_guide"], False), (["official_policy"], False), (["ojt_guide", "official_policy"], True)):
                    call.rules([{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "all", "actions": ACTIONS}],
                               {"roles": {"DEPT_MANAGER": {"scope": "all", "doc_types": kinds, "can_approve": True, "can_reject": True}}})
                    listed = (await call("fin", "GET", "?view=review"))["body"]["documents"]
                    diff = await call("fin", "GET", f"/R-SELF/versions/{VERSIONS['R-SELF', 'v1.0']}/diff")
                    assert ("R-SELF" in [d["doc_id"] for d in listed], diff["status"]) == (opens_it, 200 if opens_it else 403), kinds
            finally:
                await conn.close()

    asyncio.run(run())


def test_moving_a_document_out_of_ones_own_rules_still_answers():
    """다른 부서로 넘기면 넘긴 사람의 규칙 밖이 됨. 다시 읽다가 404 로 되돌려지지 않아야 함."""
    async def run():
        async with tries() as (call, _):
            call.rules(manager("change_owner"))
            seen = await call("fin", "PATCH", "/R-C/acl", {"dept_owner": "HR", "reason": "규칙 시험"})
            assert (seen["status"], seen["body"]["dept_owner"], seen["body"]["allowed_actions"]) == (200, "HR", [])
            assert [a for a, *_ in seen["audit"]] == ["doc_acl_update"]

    asyncio.run(run())


def test_restoring_opens_to_managers_unless_the_document_becomes_grade_a():
    async def run():
        async with tries() as (call, _):
            async def restore(actor: str, doc: str, kind: str = "rollback", version=None):
                now = {"current_version_id": str(VERSIONS.get((doc, "v1.1")))} if kind == "rollback" else {"version_id": str(version or VERSIONS[doc, "v1.0"]), "effective_to": None}
                return outcome(await call(actor, "POST", f"/{doc}/{kind}", now | {"reason": "규칙 시험"}))

            call.rules([ADMIN_ALL, *manager("rollback", "reactivate")])
            assert await restore("fin", "R-C") == (409, "RESTORE_IN_PROGRESS", []) or await restore("fin", "R-C") == (202, None, [])
            assert await restore("fin", "R-A-IN") == (202, None, [])  # 이미 A급인 자기 부서 문서
            assert await restore("fin", "R-A-OUT") == (404, "NOT_FOUND", ["rollback"])
            assert await restore("hr", "R-B") == (403, "ROLE_REQUIRED", ["rollback"])  # B급이 A급이던 판으로
            assert await restore("admin_hr", "R-B") == (404, "NOT_FOUND", ["rollback"]) and await restore("admin", "R-B") == (404, "NOT_FOUND", ["rollback"])
            assert await restore("company_admin", "R-B") == (202, None, [])
            assert await restore("hr", "R-CLOSED", "reactivate") == (202, None, [])
            assert await restore("hr", "R-CLOSED", "reactivate", WAS_GRADE_A) == (403, "ROLE_REQUIRED", ["reactivate"])
            assert await restore("admin_hr", "R-CLOSED", "reactivate", WAS_GRADE_A) == (404, "NOT_FOUND", ["reactivate"])
            assert await restore("company_admin", "R-CLOSED", "reactivate", WAS_GRADE_A) == (202, None, [])
            call.rules([{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["reactivate"], "security_levels": ["C", "D"]}])
            assert await restore("hr", "R-CLOSED", "reactivate") == (404, "NOT_FOUND", [])

    asyncio.run(run())


def some_rules(rnd) -> list[dict]:
    return [{"who": {"roles": rnd.sample(["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"], rnd.randint(1, 4)), "depts": rnd.choice([["*"], ["*"], ["HR"], ["FIN"]])},
             "actions": rnd.sample(ACTIONS, rnd.randint(1, 6)), "scope": rnd.choice(["all", "own_dept", ["FIN"], ["HR", "LGL"]]),
             "doc_types": rnd.sample(["official_policy", "ojt_guide"], rnd.randint(1, 2)), "security_levels": rnd.sample("ABCD", rnd.randint(2, 4))}
            for _ in range(rnd.randint(1, 4))]


def opens(rules: list[dict], ctx, owner: str, kind: str, level: str, action: str | None = None) -> bool:
    """규칙을 손으로 다시 셈(앱의 함수를 쓰지 않음). `action` 이 없으면 무엇이든."""
    return any(ctx.role in r["who"]["roles"] and (r["who"]["depts"] == ["*"] or ctx.dept_code in r["who"]["depts"])
               and (r["scope"] == "all" or owner in ([ctx.dept_code] if r["scope"] == "own_dept" else r["scope"]))
               and kind in r["doc_types"] and level in r["security_levels"] and (action is None or action in r["actions"]) for r in rules)


def asked_for(seen: dict, doc: str) -> str:
    """그 요청이 DB 에 물은 것. 응답 뒤의 감사는 빼고, 없는 번호는 `doc` 으로 바꿔 견줌."""
    return json.dumps([call for call in seen["sql"] if not call[0].startswith("INSERT INTO auth_audit_log")], ensure_ascii=False, default=str).replace("R-NONE", doc)


def test_a_number_that_opens_nothing_leaves_a_line_only_when_the_document_may_not_be_seen():
    """문서 번호를 받는 관리의 길 모두. 볼 수 없는 문서(소관이든 아니든) · 볼 수 있지만 소관이 아닌 문서 · 없는 문서의 답과 DB 에 묻는 것이 같고,
    볼 수 없는 문서만 감사에 남음(서비스 기획서 v2.0 46줄)."""
    async def run():
        ways, counted = {name.split(" ", 1)[1] for name, *_ in requests() if name.startswith("R-C ")}, Counter()
        async with tries() as (call, _):
            for actor in ("fin", "hr", "hr_extra_fin", "picked", "fin_moved"):  # 끝은 올린 문서를 이제 못 보는 사람(바뀐 글 받기)
                ctx = WHO[actor]
                for doc, owner, _, level, depts, _ in DOCUMENTS:
                    seen = sees(ctx, level, depts)
                    if seen and owner == ctx.dept_code:
                        continue
                    for name, method, path, kw in requests():
                        if not name.startswith(f"{doc} "):
                            continue
                        got, none = [await ask(call.app, call.recorder, actor, method, path.replace(doc, number), kw) for number in (doc, "R-NONE")]
                        where = (actor, name, got["status"], got["audit"])
                        assert (got["status"], got["body"], asked_for(got, doc)) == (none["status"], none["body"], asked_for(none, doc)), where
                        denied = [(d["doc_id"], d["reason"]) for a, _, d in got["audit"] if a == "acl_denied"]
                        assert none["audit"] == [] and denied == ([] if seen or none["status"] != 404 else [(doc, "grade_a_denied" if level == "A" else "dept_forbidden")]), where
                        counted["볼 수 없음" if denied else "볼 수 있음", owner == ctx.dept_code] += none["status"] == 404
        assert len(ways) >= 16 and min(counted[key] for key in (("볼 수 없음", True), ("볼 수 없음", False), ("볼 수 있음", False))) >= 10, counted

    asyncio.run(run())


def test_a_restore_job_of_a_document_one_may_not_see_is_recorded_too():
    async def run():
        async with tries() as (call, _):
            jobs = {name: f"/restore-jobs/{job}" for name, job in JOBS.items()} | {"없음": f"/restore-jobs/{UUID(int=9)}"}
            async def opened(actor: str) -> dict:
                got = {name: await call(actor, "GET", path) for name, path in jobs.items()}
                assert len({(json.dumps(g["body"]), len([c for c in g["sql"] if "auth_audit_log" not in c[0]])) for g in got.values() if g["status"] == 404}) == 1
                return {name: (g["status"], [(d["doc_id"], d["via"], d["reason"]) for _, _, d in g["audit"]]) for name, g in got.items()}
            assert await opened("fin") == {  # R-A-OUT 은 소관이지만 인사팀만 읽는 A급, R-B 는 소관이 아니지만 읽을 수 있음
                "job-approve": (200, []), "job-rollback": (404, [("R-A-OUT", "review", "grade_a_denied")]), "job-done": (404, []), "없음": (404, [])}
            call.rules(manager("extend"), {"roles": {}})
            assert await opened("lgl") == {
                "job-approve": (404, []), "job-rollback": (404, [("R-A-OUT", "review", "grade_a_denied")]), "job-done": (404, [("R-B", "review", "dept_forbidden")]), "없음": (404, [])}

    asyncio.run(run())


def test_no_rule_reveals_or_changes_a_protected_document():
    """무작위 규칙 40벌: 숨길 문서는 없는 문서와 똑같이 답하고, 목록과 상세가 같고, A급은 감사 없이 막히지도 전사 관리자 밖에서 바뀌지도 않음."""
    async def run():
        rnd, hidden, sealed, listed_all = random.Random(26), 0, 0, 0
        async with tries() as (call, _):
            for _ in range(40):
                rules, actor = some_rules(rnd), rnd.choice(sorted(set(WHO) - {"no_dept", "picked", "company_admin"}))
                ctx = WHO[actor]
                call.rules(rules, {"roles": {}})  # 검수로 보이는 문서를 빼고 견줌
                seen = await call(actor, "GET", "", None)
                listed = {d["doc_id"] for d in seen["body"]["documents"]} if seen["status"] == 200 else set()
                listed_all += len(listed)
                for doc, owner, kind, level, depts, versions in DOCUMENTS:
                    outside = not sees(ctx, level, depts)
                    requests = (("GET", "", None), ("POST", "/unpublish", {"reason": "규칙 시험"}), ("POST", "/abandon", {"reason": "규칙 시험"}), ("POST", "/verify", None),
                                ("PATCH", "/acl", {"dept_owner": "HR" if owner == "FIN" else "FIN", "reason": "규칙 시험"}),
                                ("PATCH", "/acl", {"security_level": "B" if level == "A" else "A", "allowed_depts": [owner], "reason": "규칙 시험"}),
                                ("POST", "/rollback", {"current_version_id": str(VERSIONS[doc, versions[-1][0]]), "reason": "규칙 시험"}))
                    for method, path, body in requests:
                        got, none = await call(actor, method, f"/{doc}{path}", body), await call(actor, method, f"/R-NONE{path}", body)
                        where = (rules, actor, doc, method, path, body, got["status"])
                        denied = [d for a, _, d in got["audit"] if a == "acl_denied"]
                        if path == "" and got["status"] != 403:
                            assert (got["status"] == 200) == (doc in listed), where
                        if doc not in listed:
                            assert (got["status"], got["body"]) == (none["status"], none["body"]), where
                            assert len(denied) == (none["status"] == 404 and outside), where  # 규칙이 닿지 않는 문서여도 볼 수 없으면 남김
                            hidden += len(denied)
                        if path == "/acl" and ctx.role != "ADMIN" and "A" in (level, body.get("security_level")):
                            assert got["status"] != 200, where
                            wanted = "update_acl" if "security_level" in body else "change_owner"
                            if doc in listed and all(opens(rules, ctx, owner, kind, x, wanted) for x in (level, body.get("security_level", level))):
                                assert got["status"] == 403 and [d["via"] for d in denied] == ["acl"], where
                                sealed += 1
        assert min(hidden, sealed, listed_all) > 5, (hidden, sealed, listed_all)  # 볼 것이 실제로 있었는지

    asyncio.run(run())
