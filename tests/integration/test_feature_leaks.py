"""관리 화면을 누구에게 열어도 그 사람이 볼 수 없는 문서의 번호 · 제목 · 글이 나오지 않는지(시나리오 05 112줄, 서비스 기획서 v2.0 46 · 47줄). 실제 두 앱 + 정책 API.

기대값은 규칙의 문장(`view_rules.may_view`). 관리 목록에서 모든 문서를 지나가는 시스템 관리자 · 전사 관리자(14차 37줄)는 감사와 사전에서 뺌.
신고는 못 보는 인용의 조각 번호를 알려 주고(19차 2절 2), 못 보는 B급을 인용한 답변은 회사가 가리기로 정할 때만 가려지므로(22차 56줄) A급만 보고 조각 번호는 지움.
"""
import asyncio
import json
import random

import pytest
from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_company_roles import server_apps
from test_company_view_rules import DOCS, PEOPLE, USERS, mark, save, seat
from test_feature_screens import DAY
from view_rules import MADE, ROLES, may_view, random_roles, random_settings, rule, settings, with_roles

from rag_api.audit import later
from rag_shared.policy.features import BY_DEPT, FEATURES
from rag_shared.policy_settings import DEFAULTS

VIEWS = "document_view_permissions"
TRACE = f"api-{7:032d}"
AUDIT = {"from": DAY, "to": DAY, "limit": 500}


async def seed_traces(owner) -> None:
    """문서마다 감사(사람이 쓴 사유 · 앞뒤 값), 그 문서에서 나온 새 용어 후보. A급에서 나온 꺼진 용어와 그 고침 후보. 모든 신고를 내보내기 후보로."""
    for doc, (dept, level, depts, _) in DOCS.items():
        for action, detail in (("doc_reject", {"doc_id": doc, "reason": f"사유 {mark(doc)}"}), ("doc_acl_update", {"doc_id": doc, "before": {"note": mark(doc)}, "via": "manage"})):
            await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ($1, $2, $3::jsonb)", action, USERS[0], json.dumps(detail | {"trace_id": TRACE}, ensure_ascii=False))
        values = {"concept_id": f"NEW-{doc}", "canonical_term": f"새말{mark(doc)}", "description": f"뜻 {mark(doc)}", "security_level": "C", "related_doc_ids": [doc]}
        scope = {"status": "approved", "security_level": level, "allowed_depts": depts, "source_doc_id": doc, "source_security_level": level, "source_allowed_depts": depts}
        await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, payload_json) VALUES ('ontology_candidate', 'concept', $1, $2::jsonb)", f"term:{doc}",
                            json.dumps({"op": "create", "origin": "llm", "source_doc_id": doc, "values": values, "scope": scope | {"status": None}}, ensure_ascii=False))
        if level == "A":
            await owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack, dept_owner, security_level, allowed_depts, status, is_active, source_doc_id)"
                                " VALUES ($1, $1, '{}', '{}', $2, 'base', $3, 'B', $4, 'approved', FALSE, $5)", f"CON-{doc}", f"뜻 {mark(doc)}", dept, depts, doc)
        await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, reason, payload_json) VALUES ('dict_candidate', 'concept', $1, $2, $3::jsonb)", f"CON-{doc}", f"까닭 {mark(doc)}",
                            json.dumps({"op": "update", "origin": "llm", "values": {"description": f"고친 {mark(doc)}"}, "before": {"description": f"뜻 {mark(doc)}"}, "scope": scope}, ensure_ascii=False))
    await owner.execute("UPDATE answer_feedback SET is_golden_candidate = TRUE, golden_candidate_at = NOW()")
    await owner.execute("UPDATE ontology_concept SET related_doc_ids = $1", list(DOCS))


async def every_screen(client, name: str) -> dict[str, str]:
    """이 사람이 여는 관리 화면의 응답 전부. 막힌 화면은 빠짐."""
    texts = {}

    async def ask(path: str, method: str = "GET", **kw):
        r = await client.request(method, f"/admin/v1/{path}", headers={"x-actor": name}, **kw)
        assert r.status_code in ((200, 403) if method == "GET" else (200, 403, 404, 409)), (name, path, r.text[:300])
        if r.status_code != 403:
            texts[f"{method} {path}"] = r.text
        return r.json() if r.status_code == 200 and r.headers["content-type"].startswith("application/json") else {}
    await ask("audit-logs", params=AUDIT)
    await ask("audit-logs/export", params={"from": DAY, "to": DAY})
    await ask("ontology/concepts")
    for doc in DOCS:
        await ask(f"ontology/concepts/CON-{doc}", "PATCH", json={"term_type": "jargon"})
        await ask("audit-logs", params=AUDIT | {"doc_id": doc})
    for item in (await ask("ontology/candidates", params={"limit": 100})).get("candidates", ()):
        await ask(f"ontology/candidates/{item['task_id']}")
    for item in (await ask("feedback", params={"limit": 50})).get("feedback", ()):
        await ask(f"feedback/{item['feedback_id']}")
        await ask(f"feedback/{item['feedback_id']}", "PATCH", json={"review_status": "open"})
    await ask("feedback/golden-candidates/export")
    await ask("packs")
    await ask("ojt/questions")
    return texts


def leaked(texts: dict[str, str], doc: str) -> list[str]:
    grade_a = DOCS[doc][1] == "A"
    out = []
    for path, text in texts.items():
        if "feedback" in path:
            text = text.replace(f'"chunk_id":"{doc}::v2.0::c001"', "") if grade_a or "golden" in path else ""
        out += [path] if doc in text or mark(doc) in text else []
    return out


def closed_to(name: str, views: dict, roles: dict) -> list[str]:
    return [doc for doc, (_, level, depts, kind) in DOCS.items() if not may_view(views, PEOPLE[name], {"security_level": level, "allowed_depts": depts, "doc_type": kind}, roles)]


def random_features(rnd: random.Random) -> dict:
    """줄 1 ~ 4개. 부서가 없는 일은 `all` 로만."""
    rows = []
    for _ in range(rnd.randint(1, 4)):
        scope = rnd.choice(["all", "own_dept", rnd.sample(["HR", "FIN", "LGL"], 2)])
        rows.append({"who": {"roles": rnd.sample(["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE", *MADE], rnd.randint(1, 3))}, "scope": scope,
                     "actions": rnd.sample(FEATURES if scope == "all" else sorted(BY_DEPT), rnd.randint(1, 7 if scope == "all" else 2))})
    return {"rules": rows + [{"who": {"roles": ["EMPLOYEE", "DIVISION_HEAD"]}, "scope": "all", "actions": rnd.sample(FEATURES[:4], 2)}]}


def test_random_rules_never_show_a_document_the_person_may_not_see(monkeypatch):
    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            await seed_traces(owner)
            asked = {}
            await save(client, "roles", with_roles(**{name: {"name": name} for name in MADE}), actor="company_admin")
            for name in ("head", "chief"):
                await seat(owner, name)
            for seed in range(12):
                rnd = random.Random(seed)
                views, roles, rules = random_settings(rnd), random_roles(rnd), random_features(rnd)
                for key, value, version in (("roles", roles, seed + 1), (VIEWS, views, seed), ("feature_permissions", rules, seed)):
                    await save(client, key, value, version, actor="company_admin")
                for name in ("mgr_fin", "new_hr", "emp_fin", "head", "chief"):
                    texts = await every_screen(client, name)
                    for doc in closed_to(name, views, roles):
                        assert not leaked(texts, doc), (seed, name, doc, leaked(texts, doc), rules, views, roles)
                        asked[doc] = asked.get(doc, 0) + len(texts)
            assert set(asked) == {doc for doc in DOCS if doc != "V-HUB-D"} and min(asked.values()) > 50  # 물은 것이 있음
    asyncio.run(run())


def test_the_editor_of_permissions_who_takes_every_job_still_does_not_reach_grade_a(monkeypatch):
    """`edit_permissions` 만 있는 역할이 관리 화면의 일곱 가지와 모든 부서의 문서 보기를 스스로에게 줌."""
    roles = with_roles(DIVISION_HEAD={"name": "기획", "can": ["edit_permissions"]}, C_LEVEL={"name": "임원"})
    views = settings(*DEFAULTS[VIEWS].model_dump(mode="json")["rules"], rule("all", ["DIVISION_HEAD"]))
    own = {"rules": [*DEFAULTS["feature_permissions"].model_dump(mode="json")["rules"], {"who": {"roles": ["DIVISION_HEAD"]}, "scope": "all", "actions": list(FEATURES)}]}

    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            await seed_traces(owner)
            await save(client, "roles", roles, actor="company_admin")
            await seat(owner, "head")
            await save(client, "feature_permissions", own, actor="head")
            before = await every_screen(client, "head")
            for doc in closed_to("head", DEFAULTS[VIEWS].model_dump(mode="json"), roles):
                assert not leaked(before, doc), (doc, leaked(before, doc))
            await save(client, VIEWS, views, actor="head")
            after = await every_screen(client, "head")
            assert after.keys() >= {"GET audit-logs", "GET audit-logs/export", "GET ontology/concepts", "GET ontology/candidates", "GET feedback", "GET feedback/golden-candidates/export", "GET packs", "GET ojt/questions"}
            assert closed_to("head", views, roles) == ["V-HR-A", "V-LGL-A"] and not [(doc, leaked(after, doc)) for doc in ("V-HR-A", "V-LGL-A") if leaked(after, doc)]
            assert "CON-V-LGL-B" in after["GET ontology/concepts"] and "V-LGL-B" not in after["GET audit-logs"]
            assert (await client.put("/admin/v1/settings/policies/roles", headers={"x-actor": "head"}, json={"version": 1, "value": roles, "reason": "A급"})).status_code == 403
    asyncio.run(run())


@pytest.mark.parametrize("grade_a, views, everything", [(None, None, False), ("all", None, False), (None, "all", False), ("all", "all", True)])
def test_an_auditor_reads_the_details_only_with_every_document_open(monkeypatch, grade_a, views, everything):
    roles = with_roles(DIVISION_HEAD={"name": "감사 담당", **({"grade_a": grade_a} if grade_a else {})}, C_LEVEL={"name": "임원"})
    default = DEFAULTS[VIEWS].model_dump(mode="json")

    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            await seed_traces(owner)
            await save(client, "roles", roles, actor="company_admin")
            await seat(owner, "head")
            await save(client, VIEWS, default | {"rules": [*default["rules"], rule(views or ["ALL_EMP", "own_dept"], ["DIVISION_HEAD"])]}, actor="company_admin")
            await save(client, "feature_permissions", {"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "scope": "all", "actions": ["view_audit"]}]}, actor="company_admin")
            head = {"x-actor": "head"}

            async def seen(actor):
                r = await client.get("/admin/v1/audit-logs", headers={"x-actor": actor}, params=AUDIT | {"trace_id": TRACE})
                return {row["log_id"]: row for row in r.json()["logs"]}
            mine, whole = await seen("head"), await seen("company_admin")
            assert mine.keys() == whole.keys() and len(mine) == 2 * len(DOCS)
            if everything:
                assert mine == whole
            else:
                assert {json.dumps(row["detail"], sort_keys=True) for row in mine.values()} == {json.dumps(detail, sort_keys=True) for detail in ({"detail_hidden": True, "trace_id": TRACE}, {"detail_hidden": True, "trace_id": TRACE, "via": "manage"})}
                assert [row | {"detail": 0} for row in mine.values()] == [row | {"detail": 0} for row in whole.values()]
            counted = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'audit_log_view'")
            for path in ("audit-logs", "audit-logs/export"):
                for query in ({"doc_id": "V-LGL-A"}, {"doc_id": "NONE"}, {"reason": "grade_a_denied"}):
                    r = await client.get(f"/admin/v1/{path}", headers=head, params={"from": DAY, "to": DAY} | query)
                    assert r.status_code == (200 if everything else 403), (path, query)
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'audit_log_view'") == counted + (6 if everything else 0)
            await later.drain()
    asyncio.run(run())


def test_the_default_roles_are_the_ones_in_the_plan():
    assert ROLES["roles"]["EMPLOYEE"] == {"name": "사원"}  # 사원은 A급을 못 봄: 위의 기대값의 바탕


def test_a_candidate_is_shown_only_to_who_may_see_it_now_and_when_it_was_asked(monkeypatch):
    """후보의 글은 지금 값과 요청 때 값을 둘 다 볼 수 있어야 보임(서비스 기획서 v2.0 47줄, 문서가 지금 값과 그 판의 값을 둘 다 보는 것과 같음). 모두 앱의 길로 만들고, LLM 후보만 줄을 넣음(만드는 작업이 아직 없음)."""
    concepts, candidates, asks = "/admin/v1/ontology/concepts", "/admin/v1/ontology/candidates", "/admin/v1/ontology/requests"
    rules = feature_rules(("ADMIN", "all", ["edit_dictionary"]), ({"roles": ["EMPLOYEE"], "depts": ["FIN"]}, "all", ["edit_dictionary"]))

    async def run():
        async with server_apps(monkeypatch) as (owner, client, _):
            await save(client, "feature_permissions", rules.model_dump(mode="json"))

            async def send(actor, method, path, **body):
                r = await client.request(method, path, headers={"x-actor": actor}, json=body)
                assert r.status_code in (200, 201), (path, r.status_code, r.text[:300])
                return r.json()

            async def seen(task, actor="emp_fin"):
                """상세의 답과, 목록에 있는지가 같은지."""
                status = await owner.fetchval("SELECT status FROM review_task WHERE task_id::text = $1", task)
                page = await client.get(candidates, headers={"x-actor": actor}, params={"status": status, "limit": 50})
                code = (await client.get(f"{candidates}/{task}", headers={"x-actor": actor})).status_code
                assert code in (200, 404) and (task in page.text) == (code == 200)
                return code == 200

            # C급 새 용어를 승인한 뒤 인사 B급으로 좁힘
            made = (await send("mgr_hr", "POST", asks, op="create", reason="까닭", values={"concept_id": "CON-NARROW", "canonical_term": "좁힌말", "description": "뜻"}))["task_id"]
            assert await seen(made)
            await send("admin", "POST", f"{candidates}/{made}/approve", note="확인")
            assert await seen(made)
            await send("admin", "PATCH", f"{concepts}/CON-NARROW", security_level="B", allowed_depts=["HR"])
            assert not await seen(made) and await seen(made, "admin")

            # 인사 B급 용어의 고침 요청을 남기고(하나는 반려) C급으로 넓힘
            for number, decided in (("CON-WIDE-1", True), ("CON-WIDE-2", False)):
                await send("admin", "POST", concepts, concept_id=number, canonical_term=number, description="인사팀만 보던 뜻", dept_owner="HR", security_level="B", allowed_depts=["HR"])
                task = (await send("mgr_hr", "POST", asks, op="update", concept_id=number, values={"description": "인사팀만 볼 고칠 뜻"}, reason="까닭"))["task_id"]
                if decided:
                    await send("admin", "POST", f"{candidates}/{task}/reject", reason="아님")
                assert not await seen(task)
                await send("admin", "PATCH", f"{concepts}/{number}", description="모두에게 열 뜻", security_level="C")
                assert not await seen(task) and await seen(task, "admin")

            # 부서 관리자가 인사 B급으로 낸 새 용어를 승인 뒤 C급으로 넓힘
            made = (await send("mgr_hr", "POST", asks, op="create", reason="까닭", values={"concept_id": "CON-WIDE-3", "canonical_term": "넓힌말", "description": "인사팀만 볼 뜻", "security_level": "B", "allowed_depts": ["HR"]}))["task_id"]
            await send("admin", "POST", f"{candidates}/{made}/approve", note="확인")
            await send("admin", "PATCH", f"{concepts}/CON-WIDE-3", security_level="C")
            assert not await seen(made) and await seen(made, "admin")

            # 법무 B급 문서에서 뽑은 새 용어 후보: 문서를 C급으로 넓혀도, 요청 때 범위를 적지 않은 줄도 닫힘
            scope = {"status": None, "security_level": "B", "allowed_depts": ["LGL"], "source_doc_id": "V-LGL-B", "source_security_level": "B", "source_allowed_depts": ["LGL"]}
            values = {"concept_id": "CON-LLM", "canonical_term": "법무말", "description": "법무팀만 볼 뜻", "security_level": "B"}
            tasks = [await owner.fetchval("INSERT INTO review_task (task_type, target_type, target_id, payload_json) VALUES ('ontology_candidate', 'concept', $1, $2::jsonb) RETURNING task_id::text", f"말{n}",
                                          json.dumps({"op": "create", "origin": "llm", "source_doc_id": "V-LGL-B", "values": values} | more, ensure_ascii=False)) for n, more in enumerate(({"scope": scope}, {}))]
            await send("company_admin", "PATCH", "/admin/v1/documents/V-LGL-B/acl", security_level="C", allowed_depts=["ALL_EMP"])
            assert [(await seen(task), await seen(task, "company_admin")) for task in tasks] == [(False, True)] * 2
            assert not await seen(tasks[0], "admin")
            r = await client.post(f"{candidates}/{tasks[1]}/approve", headers={"x-actor": "company_admin"}, json={})
            assert (r.status_code, r.json()["error"]["detail"]["reason"]) == (409, "CANDIDATE_INVALID")  # 계약에 맞지 않는 줄은 반려로 닫음
            await later.drain()
    asyncio.run(run())
