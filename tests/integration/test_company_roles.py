"""회사가 만든 역할과 전사 관리자를 실제 두 앱에서 끝까지: 설계서 3.1 의 예를 정책 API 로 저장하고 다시 시작하지 않은 채 묻는다. 실제 PostgreSQL + `rag_app` · `rag_pipeline`.

한 사람의 줄과 신입의 줄(3.1 의 셋째 · 넷째)은 `test_company_view_rules` 의 예에 있다.
"""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from integration_common import apply_increment, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_company_view_rules import DOCS, KEY, PEOPLE, UPLOAD, USERS, Asker, both_apps, file_of, mark, save, seat
from view_rules import ADMIN_ALL, MINE, STAFF, may_view, rule, settings, with_roles

from rag_api import main as api_main
from rag_api.audit import later
from rag_pipeline import main as pipe_main
from rag_shared.policy_settings import DEFAULTS


def widened(key: str, role: str, **scope) -> dict:
    """부서 관리자 옆에 이 역할을 나란히 적은 값. 금지 줄까지."""
    value = DEFAULTS[key].model_dump(mode="json")
    own = next(row for row in value["rules"] if row["who"]["roles"] == ["DEPT_MANAGER"])
    value["rules"].append(json.loads(json.dumps(own)) | {"who": {"roles": [role]}} | scope)
    for row in value.get("deny", ()):
        row["who"]["roles"].append(role)
    return value


# 개발본부장: 재무 · 인사의 A급까지. 관리와 검수도 두 부서
HEAD_ROLES = with_roles(DIVISION_HEAD={"name": "본부장", "grade_a": ["own_dept", "HR"], "can": ["change_a_access"]}, C_LEVEL={"name": "임원"})
HEAD_VIEWS = settings(ADMIN_ALL, rule(MINE), rule([*MINE, "HR"], ["DIVISION_HEAD"]), hide=["B"])  # 못 보는 부서의 신고도 검수하므로 답변도 가림
HEAD = {"roles": HEAD_ROLES, KEY: HEAD_VIEWS, "document_permissions": widened("document_permissions", "DIVISION_HEAD", scope=["FIN", "HR"]),
        "upload_review_permissions": widened("upload_review_permissions", "DIVISION_HEAD", scope=["FIN", "HR"]),
        "feature_permissions": {"rules": [*DEFAULTS["feature_permissions"].model_dump(mode="json")["rules"], {"who": {"roles": ["DIVISION_HEAD"]}, "scope": "all", "actions": ["review_feedback"]}]}}
CHIEF_ROLES = with_roles(C_LEVEL={"name": "임원", "grade_a": "all"}, DIVISION_HEAD={"name": "본부장"})
CHIEF_VIEWS = settings(ADMIN_ALL, rule(MINE), rule("all", ["C_LEVEL"]))


# 서버에는 있지만 시험의 기본 DB 에는 없는 권한: 검수 작업의 결정, 복원 결과 읽기, 신고 처리
GRANTS = ("20261209_01_review_task_update_grant", "20261209_02_pipeline_job_result_select_grant", "20261221_01_rag_app_feedback_ontology_update")


@asynccontextmanager
async def server_apps(monkeypatch):
    async with both_apps(monkeypatch) as (owner, client, intake):
        for name in GRANTS:
            await apply_increment(owner, name)
        yield owner, client, intake


async def saved(client, values: dict) -> None:
    for key, value in values.items():
        await save(client, key, value, actor="company_admin")


def seen_by(name: str, views: dict, roles: dict) -> set[str]:
    return {doc for doc, (_, level, depts, kind) in DOCS.items() if may_view(views, PEOPLE[name], {"security_level": level, "allowed_depts": depts, "doc_type": kind}, roles)}


@pytest.mark.parametrize("name, values, manages", [("head", HEAD, True), ("chief", {"roles": CHIEF_ROLES, KEY: CHIEF_VIEWS}, False)], ids=["개발본부장", "C-Level 전원"])
def test_a_company_role_opens_what_was_written_and_nothing_else(monkeypatch, name, values, manages):
    async def run():
        async with both_apps(monkeypatch) as apps:
            client = apps[1]
            await seat(apps[0], name)  # 역할은 아직 설정에 없음
            before = await Asker(*apps, name).everything()
            assert before.opened == {"V-HUB-D"} and not [doc for doc in DOCS if doc != "V-HUB-D" and before.told(doc)]
            others = {other: (await Asker(*apps, other).everything()).opened for other in ("emp_fin", "mgr_hr")}
            await saved(client, values)
            me, want = await Asker(*apps, name, manages=manages).everything(), seen_by(name, values[KEY], values["roles"])
            assert me.opened == me.found == want and {"V-HR-A", "V-HR-B"} < want
            if manages:
                assert me.uploadable == want
            assert all(me.told(doc) for doc in want) and not [(doc, me.told(doc)) for doc in DOCS.keys() - want if me.told(doc)]
            assert ("V-LGL-A" in want) == (name == "chief")
            assert {other: (await Asker(*apps, other).everything()).opened for other in others} == others  # 다른 사람은 그대로
    asyncio.run(run())


async def _pending(owner, doc: str) -> UUID:
    """그 문서에 검수를 기다리는 판을 하나."""
    return await owner.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, uploaded_by) VALUES ($1, 'v3.0', $2, repeat('1', 64),"
                                " 'pending_review', '2026-06-01', $3) RETURNING version_id", doc, file_of(doc).replace("### 제1조", "### 제1조 바뀜"), USERS[4])


def test_a_division_head_works_inside_the_two_departments(monkeypatch):
    """규칙이 닿고 앞뒤를 모두 볼 수 있는 A급만 바꾸고, 자기가 올린 것은 승인하지 못함(금지 줄에도 적음)."""
    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            await saved(client, HEAD)
            await seat(owner, "head")
            me = {"x-actor": "head"}

            async def acl(doc, level, depts):
                r = await client.patch(f"/admin/v1/documents/{doc}/acl", headers=me, json={"security_level": level, "allowed_depts": depts})
                return r.status_code
            assert await acl("V-HR-A", "A", ["HR", "FIN"]) == 403  # 부서 관리자의 줄에는 열람 값 바꾸기가 없음: 일이 있어도 규칙이 없으면 안 됨
            value = HEAD["document_permissions"]
            value = value | {"rules": [*value["rules"], {"who": {"roles": ["DIVISION_HEAD"]}, "scope": ["FIN", "HR"], "actions": ["update_acl"]}]}
            await save(client, "document_permissions", value, 1, actor="company_admin")
            assert [await acl("V-HR-A", "A", ["HR", "FIN"]), await acl("V-HR-A", "A", ["LGL"]), await acl("V-LGL-A", "A", ["HR"])] == [200, 403, 404]
            version = await _pending(owner, "V-FIN-B")
            await owner.execute("UPDATE document_version SET uploaded_by = $2 WHERE version_id = $1", version, USERS[8])
            r = await client.post(f"/admin/v1/documents/V-FIN-B/versions/{version}/approve", headers=me, json={})
            assert (r.status_code, "본인이 올린" in r.text) == (403, True)
            await owner.execute("UPDATE document_version SET uploaded_by = $2 WHERE version_id = $1", version, USERS[4])
            assert (await client.post(f"/admin/v1/documents/V-FIN-B/versions/{version}/reject", headers=me, json={"reason": "고쳐 주세요"})).status_code == 200
    asyncio.run(run())


def test_an_administrator_without_the_three_does_not_reach_grade_a(monkeypatch):
    """전사 관리자가 시스템 관리자에게서 셋을 뺌. 관리 목록의 제목은 남고(14차 37줄), 나머지 설정은 그대로 고침."""
    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            admin, version = {"x-actor": "admin"}, await _pending(owner, "V-LGL-A")
            diff = f"/admin/v1/documents/V-LGL-A/versions/{version}/diff"
            tries = [("GET", diff, None), ("POST", f"/admin/v1/documents/V-LGL-A/versions/{version}/reject", {"reason": "반려"}),
                     ("PATCH", "/admin/v1/documents/V-LGL-A/acl", {"security_level": "A", "allowed_depts": ["LGL", "HR"]}), ("PATCH", "/admin/v1/documents/V-HR-B/acl", {"security_level": "A", "allowed_depts": ["HR"]})]
            assert (await client.get(diff, headers=admin)).status_code == 404  # 기본값에서 ADMIN 은 review_a 없음(12-31 사용자)
            await saved(client, {"roles": with_roles(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"]}, DIVISION_HEAD={"name": "본부장"}, C_LEVEL={"name": "임원"})})
            assert [(await client.request(method, url, headers=admin, **({"json": body} if body else {}))).status_code for method, url, body in tries] == [404, 404, 403, 403]
            assert mark("V-LGL-A") not in (await client.get(diff, headers=admin)).text
            assert "V-LGL-A" in (await client.get("/admin/v1/documents", headers=admin)).text
            for key, want in (("document_permissions", 403), ("upload_review_permissions", 403), (KEY, 403), ("account_permissions", 403), ("roles", 403), ("feedback_policy", 200)):
                r = await client.put(f"/admin/v1/settings/policies/{key}", headers=admin, json={"version": 0, "value": DEFAULTS[key].model_dump(mode="json"), "reason": "시험"})
                assert r.status_code == want, (key, r.text)
            await later.drain()
            why = {(row["doc"], row["why"]) for row in await owner.fetch("SELECT detail_json ->> 'doc_id' AS doc, detail_json ->> 'reason' AS why FROM auth_audit_log WHERE action = 'acl_denied'")}
            assert why == {("V-LGL-A", "grade_a_denied"), ("V-HR-B", "grade_a_denied")}
            assert (await client.get(diff, headers={"x-actor": "company_admin"})).status_code == 200
    asyncio.run(run())


# 시험 자료에 없는 번호로만 물을 수 있는 길: 404 는 "없음"
NOT_SEEDED = {"/admin/v1/documents/restore-jobs/{job_id}", "/admin/v1/ontology/candidates/{task_id}", "/admin/v1/ontology/candidates/{task_id}/approve", "/admin/v1/ontology/candidates/{task_id}/reject",
              "/admin/v1/accounts/{user_id}/dept-grants/{grant_id}/revoke", "/admin/v1/ontology/relations/{assertion_id}/revoke", "/admin/v1/ontology/relations/{assertion_id}/restore", "/admin/v1/conflicts/{conflict_id}",
              "/admin/v1/conflicts/{conflict_id}/confirm", "/admin/v1/ontology/relation-types/{relation_type}", "/admin/v1/review-tasks/{task_id}", "/admin/v1/review-tasks/{task_id}/decision", "/admin/v1/conflicts/{conflict_id}/revoke", "/admin/v1/conflicts/candidates/{task_id}",
              "/admin/v1/conflicts/candidates/{task_id}/approve", "/admin/v1/conflicts/candidates/{task_id}/reject", "/api/v1/laws/{law_id}", "/admin/v1/ingestion/uploads/{job_id}", "/admin/v1/ingestion/uploads/{job_id}/events"}
REAUTH = "/admin/v1/packs/active"  # 여기서는 재인증 허가 없이 불러 누구에게나 막힘(권한이 아님)


def _routes(client) -> list[tuple[str, str]]:
    """앱이 라우트에서 만든 주소 목록."""
    return sorted((method.upper(), path) for path, item in client._transport.app.openapi()["paths"].items() if path != "/health" for method in item)


def test_no_address_refuses_the_company_administrator(monkeypatch):
    """주소는 앱의 라우트에서 읽어 새 주소도 저절로 듦. 번호는 다른 부서 A급의 것. 본문이 드는 요청은 빈 본문이라 422 가 권한을 지났다는 뜻."""
    async def run():
        monkeypatch.setenv("TEXT_READING_ORIGIN", "http://127.0.0.1:9")  # 주소가 비면 캡처로 묻기는 누구에게나 404. 빈 본문이라 부르지는 않음
        async with server_apps(monkeypatch) as (owner, client, intake):
            version = await _pending(owner, "V-LGL-A")
            await owner.execute("UPDATE document_version SET source_format = 'docx' WHERE version_id = $1", version)  # 글로 바꾼 판 받기
            await seat(owner, "chief")
            report = await owner.fetchval("SELECT feedback_id FROM answer_feedback WHERE answer_snapshot = $1", f"답변 {mark('V-LGL-A')}")
            names = {"doc_id": "V-LGL-A", "version_id": version, "dept_code": "LGL", "key": "roles", "user_id": USERS[0], "feedback_id": report, "concept_id": "CON-V-LGL-B", "job_id": uuid4(), "task_id": uuid4(), "law_id": "001872", "assertion_id": uuid4(), "conflict_id": uuid4(), "relation_type": "NONE", "grant_id": uuid4()}
            query = {"/admin/v1/audit-logs": {"from": "2026-12-01", "to": "2026-12-31"}, "/admin/v1/audit-logs/export": {"from": "2026-12-01", "to": "2026-12-31"}}
            refused, stopped = [], 0
            for ask in (client, intake):
                routes = _routes(ask)
                assert routes
                for method, path in routes:
                    url = re.sub(r"\{(\w+)[^}]*\}", lambda found: str(names[found[1]]), path)
                    body = {} if method == "GET" else {"json": {}}
                    r = await ask.request(method, url, headers={"x-actor": "company_admin"}, params=query.get(path), **body)
                    if path == REAUTH and method == "PUT":
                        assert r.json()["error"]["code"] == "REAUTH_REQUIRED"
                    elif r.status_code in (401, 403, 500, 503) or (r.status_code == 404 and path not in NOT_SEEDED):
                        refused.append((method, path, r.status_code, r.text[:160]))
                    stopped += (await ask.request(method, url, headers={"x-actor": "chief"}, params=query.get(path), **body)).status_code in (403, 404)
            assert not refused, "\n".join(map(str, refused))
            assert stopped > 30  # 아무 규칙에도 없는 역할은 막힘: 위의 0 이 뜻이 있음
    asyncio.run(run())


def test_the_company_administrator_reads_and_does_everything(monkeypatch):
    """규칙 어디에도 적지 않고, 기본값에서. 다른 부서 A급의 검색 · 원문 · 지난 판 · 관리 · 신고 · 새 판, 자기가 올린 것의 승인까지."""
    async def run():
        async with server_apps(monkeypatch) as (owner, client, intake):
            me = await Asker(owner, client, intake, "company_admin").everything()
            assert me.opened == me.found == me.uploadable == set(DOCS) and all(me.told(doc) for doc in DOCS)
            head = {"x-actor": "company_admin"}
            r = await intake.post(UPLOAD, headers=head, data={"mode": "new_version", "doc_id": "V-LGL-A"}, files={"file": ("a.md", file_of("V-LGL-A").encode())})
            assert r.status_code == 202, r.text
            version = await _pending(owner, "V-HR-A")
            await owner.execute("UPDATE document_version SET uploaded_by = $2 WHERE version_id = $1", version, USERS[7])
            assert (await client.post(f"/admin/v1/documents/V-HR-A/versions/{version}/approve", headers=head, json={})).status_code == 202
            for method, path, body in (("PATCH", "V-LGL-A/acl", {"security_level": "A", "allowed_depts": ["LGL", "FIN"]}), ("PATCH", "V-LGL-A/acl", {"dept_owner": "FIN"}), ("POST", "V-LGL-A/unpublish", {"reason": "틀린 규정"})):
                r = await client.request(method, f"/admin/v1/documents/{path}", headers=head, json=body)
                assert r.status_code == 200, r.text
            await later.drain()
            denied = await owner.fetch("SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'acl_denied' AND actor_user_id = $1", USERS[7])
            assert [json.loads(row["d"]) for row in denied] == []
    asyncio.run(run())
