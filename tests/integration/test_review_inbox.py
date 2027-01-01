"""할 일 목록(`GET /admin/v1/review-tasks`)이 종류마다 그 화면의 목록과 같은 것을 내는지. 실제 `rag_app` 계정, 설정을 DB 에서 읽는 앱 전체."""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

import asyncpg
import pytest
from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from jobs_common import caller
from knowledge_common import CONFLICTS, PEOPLE as KEEPERS, world
from test_api_departments import add, concept
from test_api_documents_admin import DOCS
from test_document_permissions import ACTIONS, WHO, running_app, save, seeded
from test_document_rules_before import VERSIONS
from test_law_links import LONG_AGO, SOON, law, night

from rag_api.inbox import SOURCES
from rag_shared.policy.document_view import can_view
from rag_shared.policy_settings import DEFAULTS

URL = "/admin/v1/review-tasks"
TERMS = {"보이는말": ("R-C", UUID(int=7001)), "가린말": ("R-A-IN", UUID(int=7002))}  # 후보 → (출처 문서, 할 일 번호)
REPORTS = {  # 신고 → (종류, 상태, 인용한 문서와 판)
    UUID(int=7101): ("error_report", "open", ("R-C", "v1.1")), UUID(int=7102): ("revision_request", "in_review", ("R-B", "v1.1")),
    UUID(int=7103): ("like", "open", ("R-C", "v1.1")), UUID(int=7104): ("error_report", "resolved", ("R-C", "v1.1")),
}


async def add_work(owner) -> None:
    for name, (doc, task_id) in TERMS.items():
        payload = {"op": "create", "origin": "llm", "values": {"canonical_term": name, "description": "뜻"}, "source_doc_id": doc}
        level, depts = await owner.fetchrow("SELECT security_level, allowed_depts FROM document WHERE doc_id = $1", doc)
        payload["scope"] = {"status": None, "security_level": level, "allowed_depts": depts, "source_doc_id": doc, "source_security_level": level, "source_allowed_depts": depts}
        await owner.execute("INSERT INTO review_task (task_id, task_type, target_type, target_id, payload_json) VALUES ($1, 'ontology_candidate', 'concept', $2, $3::jsonb)",
                            task_id, name, json.dumps(payload))
    for feedback_id, (kind, status, (doc, tag)) in REPORTS.items():
        await owner.execute("INSERT INTO answer_feedback (feedback_id, dept_code, query_text, answer_snapshot, feedback_type, review_status, cited_chunk_ids, cited_version_ids)"
                            " VALUES ($1, 'FIN', $2, '답변', $3, $4, $5, $6)", feedback_id, "질문 " * 200, kind, status, [f"{doc}::{tag}::c001"], [VERSIONS[doc, tag]])


@asynccontextmanager
async def inbox(monkeypatch, capsys=None):
    async with seeded() as db:
        await add_work(db.owner)
        if capsys:  # 점검 기한이 지난 문서를 실제 밤 작업이 찾음
            await db.owner.execute("ALTER TABLE document_version DISABLE TRIGGER USER")
            await db.owner.execute("UPDATE document_version SET created_at = now() - interval '3 years' WHERE version_status = 'active'")
            await db.owner.execute("ALTER TABLE document_version ENABLE TRIGGER USER")
            assert (await caller(db, monkeypatch, capsys)("quarterly_overdue"))[0] == 0
        async with running_app(db, monkeypatch) as client:
            async def ask(actor, path=URL, **params):
                return await client.get(path, headers={"x-actor": actor}, params=params)
            yield db.owner, client, ask


async def screens(ask, actor) -> dict[str, set[str]]:
    """그 사람이 종류마다의 화면에서 보는 것. 화면이 막히면 빈 것."""
    async def rows(path, key, **params):
        r = await ask(actor, path, **params)
        assert r.status_code in (200, 403), r.text
        return r.json()[key] if r.status_code == 200 else []
    waiting = await rows(DOCS, "documents", view="review")
    overdue = [doc for doc in await rows(DOCS, "documents", view="unverified") if {"verify", "unpublish"} & set(doc["allowed_actions"])]
    terms = await rows("/admin/v1/ontology/candidates", "candidates", limit=50)
    reports = await rows("/admin/v1/feedback", "feedback", limit=50)
    return {"doc_classify": {doc["pending"]["version_id"] for doc in waiting}, "quarterly_overdue": {doc["doc_id"] for doc in overdue},
            "ontology_candidate": {term["task_id"] for term in terms}, "feedback": {report["feedback_id"] for report in reports}}


async def listed(ask, actor) -> dict[str, set[str]]:
    r = await ask(actor)
    if r.status_code == 403:
        assert r.json()["error"]["code"] == "ROLE_REQUIRED"
        return {}
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store", (actor, r.text)
    found: dict[str, set[str]] = {}
    for task in r.json()["tasks"]:
        key = {"doc_classify": "version_id", "quarterly_overdue": "doc_id"}.get(task["kind"], "task_id")
        found.setdefault(task["kind"], set()).add(task[key])
    return found


COMPANIES = {
    "기본값": {},
    "인사팀 직원이 내리고 사원이 신고를 맡음": {
        "document_permissions": {"rules": [{"who": {"roles": ["EMPLOYEE"], "depts": ["HR"]}, "scope": "all", "actions": ["browse", "unpublish"]}]},
        "feature_permissions": feature_rules(("EMPLOYEE", "all", ["review_feedback"])).model_dump(mode="json")},
    "시스템 관리자는 보기만, 사전은 부서 관리자가": {
        "document_permissions": {"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["browse"]}]},
        "feature_permissions": feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary"])).model_dump(mode="json")},
}


SEEN = dict(zip(COMPANIES, ({"doc_classify", "quarterly_overdue", "ontology_candidate", "feedback"}, {"doc_classify", "quarterly_overdue", "feedback"},
                            {"doc_classify", "ontology_candidate"}), strict=True))  # 회사마다 누군가에게는 나오는 종류


@pytest.mark.parametrize("name", COMPANIES)
def test_everyone_sees_exactly_what_each_screen_shows_them(monkeypatch, capsys, name):
    async def run():
        async with inbox(monkeypatch, capsys) as (_, client, ask):
            for key, value in COMPANIES[name].items():
                await save(client, key, value, 0)
            total: dict[str, set[str]] = {}
            for actor in (*(who for who in WHO if who not in ("no_dept", "admin_blank", "picked_blank")),):
                want = {kind: found for kind, found in (await screens(ask, actor)).items() if found}
                got = await listed(ask, actor)
                assert got == want, (name, actor)
                if actor != "company_admin":
                    for kind, found in got.items():
                        total.setdefault(kind, set()).update(found)
            assert set(total) == SEEN[name]  # 견준 것이 비어 있지 않음
            assert name != "기본값" or total["ontology_candidate"] == {str(TERMS["보이는말"][1])}  # A급에서 뽑은 말은 시스템 관리자에게 안 나옴(22차 42줄)
            assert total.get("feedback", set()) <= {str(UUID(int=7101)), str(UUID(int=7102))}  # 좋아요와 끝난 신고는 없음
    asyncio.run(run())


def test_the_line_says_what_waits_from_the_oldest(monkeypatch, capsys):
    async def run():
        async with inbox(monkeypatch, capsys) as (owner, _, ask):
            await owner.execute("UPDATE document_intake SET via = 'upload' WHERE intake_id = (SELECT source_intake_id FROM document_version WHERE version_id = $1)", VERSIONS["R-C", "v1.2"])
            await owner.execute("DELETE FROM review_task WHERE target_id = $1", str(VERSIONS["R-SELF", "v1.0"]))  # 할 일 줄이 없는 옛 대기 판
            odd = json.dumps({"op": "create", "origin": "dept_manager", "values": {"canonical_term": {"꼴": "틀림"}}})
            await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, payload_json) VALUES ('ontology_candidate', 'concept_request', '손상된 요청', $1::jsonb)", odd)
            tasks = (await ask("company_admin")).json()["tasks"]
            assert "손상된 요청" in [task["title"] for task in tasks]  # 꼴이 틀린 후보 하나가 목록 전체를 막지 않음
            times = [datetime.fromisoformat(task["created_at"]) for task in tasks]
            assert times == sorted(times) and all(task["created_at"].endswith("+09:00") for task in tasks)
            one = {(task["kind"], task["doc_id"] or task["task_id"]): task for task in tasks}
            waiting, old = one["doc_classify", "R-C"], one["doc_classify", "R-SELF"]
            assert [waiting[key] for key in ("title", "dept_owner", "reason", "version_id", "via")] == ["R-C 문서", "FIN", "manual_review", str(VERSIONS["R-C", "v1.2"]), "upload"]
            assert (old["task_id"], old["reason"]) == (str(VERSIONS["R-SELF", "v1.0"]), "manual_review")
            overdue = one["quarterly_overdue", "R-B"]
            assert [overdue[key] for key in ("title", "dept_owner", "version_id", "via")] == ["R-B 문서", "HR", str(VERSIONS["R-B", "v1.1"]), None]
            admin_one = {(task["kind"], task["doc_id"] or task["task_id"]): task for task in (await ask("admin")).json()["tasks"]}
            assert admin_one["quarterly_overdue", "R-B"]["title"] is None
            term, report = one["ontology_candidate", str(TERMS["보이는말"][1])], one["feedback", str(UUID(int=7101))]
            assert (term["title"], term["doc_id"]) == ("보이는말", None)
            assert (report["reason"], report["dept_owner"]) == ("error_report", None)
            assert report["title"] == ("질문 " * 200)[:DEFAULTS["search_tuning"].display.snippet_chars]
    asyncio.run(run())


def test_pages_put_together_are_the_whole_list(monkeypatch, capsys):
    """어느 거름 · 어느 크기로 나눠 받아도 이어 붙이면 전체와 같고, 건수는 어느 쪽에서나 보이는 것의 수."""
    async def run():
        async with inbox(monkeypatch, capsys) as (owner, _, ask):
            await owner.execute("UPDATE review_task SET created_at = '2026-12-20 09:00:00+09'")  # 때가 같은 것끼리 번호로 가름
            for actor in ("admin", "fin", "hr"):
                for kind in (None, "feedback", "quarterly_overdue,doc_classify", "dict_candidate"):
                    asked = {"kind": kind} if kind else {}
                    whole = (await ask(actor, **asked)).json()
                    assert whole["total"] == len(whole["tasks"]) and whole["next_cursor"] is None
                    assert {task["kind"] for task in whole["tasks"]} <= set((kind or ",".join(SOURCES)).split(","))
                    for size in (1, 2, 3):
                        parts, cursor = [], None
                        for _ in range(whole["total"] + 1):  # 커서가 나아가지 않아도 끝남
                            page = (await ask(actor, limit=size, **asked, **({"cursor": cursor} if cursor else {}))).json()
                            assert page["total"] == whole["total"] and len(page["tasks"]) <= size
                            parts += page["tasks"]
                            if (cursor := page["next_cursor"]) is None:
                                break
                        assert parts == whole["tasks"], (actor, kind, size)
            all_kinds = (await ask("admin")).json()["tasks"]
            assert len(all_kinds) > 4 and [task for task in all_kinds if task["kind"] == "feedback"] == (await ask("admin", kind="feedback")).json()["tasks"]
            other = (await ask("admin", kind="feedback", limit=1)).json()["next_cursor"]
            assert (await ask("admin", kind="feedback, feedback", limit=1, cursor=other)).status_code == 200
            for wrong in ({"kind": "law"}, {"kind": "feedback,"}, {"cursor": other}, {"cursor": "x"}, {"limit": 0}, {"limit": 10_000}, {"page": 1}):
                r = await ask("admin", **wrong)
                assert (r.status_code, r.json()["error"]["code"]) == (422, "VALIDATION_FAILED"), wrong
            assert (await ask("emp", kind="law")).status_code == 403
    asyncio.run(run())


def test_a_hidden_task_leaves_no_trace(monkeypatch):
    """볼 수 없는 할 일이 있는 응답과 아예 없는 응답이 글자까지 같고, 문서를 A급으로 올리거나 부서를 옮기면 다음 조회부터 바뀜."""
    async def run():
        async with inbox(monkeypatch) as (owner, _, ask):
            async def text(actor):
                r = await ask(actor)
                return r.text.replace(r.json()["trace_id"], "")
            before = {actor: await text(actor) for actor in ("company_admin", "admin", "hr")}
            assert "가린말" not in before["admin"] and "R-A-IN" not in before["hr"] and "R-A-IN" not in before["admin"] and "R-A-IN" in before["company_admin"]
            await owner.execute("DELETE FROM review_task WHERE task_id = $1", TERMS["가린말"][1])
            assert await text("admin") == before["admin"]
            await owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1", VERSIONS["R-A-IN", "v1.2"])
            assert await text("hr") == before["hr"]

            assert "R-C" in await text("fin") and "보이는말" in await text("admin")
            await owner.execute("UPDATE document SET security_level = 'A', allowed_depts = ARRAY['HR'] WHERE doc_id = 'R-C'")
            assert "R-C" not in await text("fin") and "보이는말" not in await text("admin")
            await owner.execute("UPDATE document SET security_level = 'C', allowed_depts = ARRAY['ALL_EMP'], dept_owner = 'HR' WHERE doc_id = 'R-C'")
            assert "R-C 문서" not in await text("fin") and "R-C 문서" in await text("hr")
    asyncio.run(run())


def test_who_may_open_the_list(monkeypatch):
    async def run():
        async with inbox(monkeypatch) as (owner, client, ask):
            async def menu_is_the_door():
                """화면이 메뉴를 보이는 사람은 403 이 아닌 사람."""
                for actor in WHO:
                    shown = (await ask(actor, "/api/v1/ui/context")).json()["workflow_capabilities"]["can_open_review_tasks"]
                    assert shown == ((await ask(actor)).status_code != 403), actor
            await menu_is_the_door()
            assert [(await ask(actor)).status_code for actor in ("emp", "newhire", "no_dept", "admin_blank")] == [403, 403, 503, 200]
            await save(client, "document_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ACTIONS}]}, 0)
            await save(client, "upload_review_permissions", {**DEFAULTS["upload_review_permissions"].model_dump(mode="json"), "rules": []}, 0)
            await save(client, "feature_permissions", feature_rules(("EMPLOYEE", "all", ["edit_dictionary"])).model_dump(mode="json"), 0)
            assert set(await listed(ask, "emp")) == {"ontology_candidate"}  # 사전만 맡은 사람
            await menu_is_the_door()
            assert (await ask("fin")).status_code == 403
            # 한 종류라도 못 읽으면 빠진 목록이 아니라 오류
            await owner.execute("REVOKE SELECT ON answer_feedback FROM rag_app")
            await save(client, "feature_permissions", feature_rules(("EMPLOYEE", "all", ["edit_dictionary", "review_feedback"])).model_dump(mode="json"), 1)
            assert (await ask("emp")).status_code >= 500
    asyncio.run(run())


def meal(price) -> str:
    return f"## 제3조 (식대)\n평일 점심 식대는 1일 {price} 한도로 지원한다.\n"


async def knowledge(w, name) -> tuple[set, set]:
    """(그 사람의 충돌 화면 둘에서 답을 기다리는 것, 할 일 목록에 나오는 것)."""
    (code, found), (_, pairs), (opened, mine) = [await w.call(name, "GET", path) for path in (CONFLICTS + "/candidates", CONFLICTS, URL)]
    assert opened in ((200,) if code == 200 else (200, 403)), (name, mine)
    waiting = {("후보", item["task_id"]) for item in found.get("candidates", ())} | {("다시 확인", item["conflict_id"]) for item in pairs.get("conflicts", ()) if item["recheck"]}
    return waiting, {("다시 확인", task["conflict_id"]) if task["conflict_id"] else ("후보", task["task_id"]) for task in mine.get("tasks", ()) if task["kind"] == "knowledge_candidate"}


def test_conflicts_wait_for_the_same_people_as_on_their_screens():
    """후보 · 다시 확인이 열리고 닫히고 보이지 않게 될 때마다 모든 사람의 목록이 두 화면과 같음. 한시로 열린 부서는 할 일을 넓히지 않음(23차 122줄)."""
    async def run():
        async with world() as w:
            async def everyone() -> dict[str, set[str]]:
                seen = {name: await knowledge(w, name) for name in KEEPERS}
                assert {name: got for name, (_, got) in seen.items()} == {name: want for name, (want, _) in seen.items()}
                return {name: {kind for kind, _ in got} for name, (_, got) in seen.items() if got}
            await w.publish("FIN-9", dept="FIN", body=meal("12,000원"), title="식대 지침")
            await w.publish("HR-27", dept="HR", body=meal("1만 원"), title="복리후생 규정")
            both = {"company_admin", "admin", "hr", "fin"}
            assert await everyone() == dict.fromkeys(both, {"후보"})
            [task] = (await w.call("hr", "GET", URL))[1]["tasks"]
            assert [task[key] for key in ("kind", "title", "dept_owner", "doc_id", "conflict_id")] == ["knowledge_candidate", "식대 지침 ↔ 복리후생 규정", None, None, None]

            await w.access("FIN-9", "B", "FIN")
            assert await everyone() == dict.fromkeys(both - {"hr", "admin"}, {"후보"})  # 상대 문서를 못 보면 자기 규정의 것도 없음
            w.lent["hr"] = ("FIN",)
            assert can_view(w.view_of("hr"), {"security_level": "B", "allowed_depts": ["FIN"], "doc_type": "official_policy"}) and "hr" not in await everyone()  # 읽을 수는 있음
            w.lent.clear()
            await w.access("FIN-9", "C")

            await w.call("admin", "POST", f"{CONFLICTS}/candidates/{task['task_id']}/approve")
            assert await everyone() == {}
            await w.publish("HR-27", body=meal("9천 원"))
            now = await everyone()
            assert set(now) == both and all("다시 확인" in kinds for kinds in now.values())
            [again] = [task for task in (await w.call("fin", "GET", URL))[1]["tasks"] if task["conflict_id"]]
            assert (again["title"], again["reason"]) == ("식대 지침 ↔ 복리후생 규정", "new_version")
            await w.access("FIN-9", "A", "FIN")
            assert await everyone() == {}
            await w.access("FIN-9", "C")
            now = await everyone()
            assert set(now) == both and all("다시 확인" in kinds for kinds in now.values())
            assert (await w.call("fin", "POST", f"{CONFLICTS}/{again['conflict_id']}/confirm"))[0] == 200
            assert not any("다시 확인" in kinds for kinds in (await everyone()).values())
    asyncio.run(run())


ANSWERED = "dept_recommend,law_impact"
MANAGERS = ("DEPT_MANAGER", "own_dept", ["review_knowledge"])
SEE_ALL_EMP = {"rules": [{"who": {"roles": ["DEPT_MANAGER", "ADMIN", "EMPLOYEE"]}, "allowed_depts": ["ALL_EMP"]}], "hide_answers_citing_levels": []}
SETTINGS = {  # 회사마다 (설정, 두 종류의 할 일이 나오는 사람)
    "기본값": ({}, {"company_admin", "admin", "hr", "cx"}),
    "사원은 모든 부서, 부서장은 고객지원 부서와 재무팀을 맡음": ({"feature_permissions": feature_rules(("EMPLOYEE", "all", ["review_knowledge"]), ("DEPT_MANAGER", ["CX", "FIN"], ["review_knowledge"]))}, {"company_admin", "both", "cx", "emp"}),
    "전 직원 문서만 봄": ({"feature_permissions": feature_rules(MANAGERS), "document_view_permissions": SEE_ALL_EMP}, {"company_admin", "hr"}),
}


async def opened(w, name) -> dict[str, dict]:
    """목록에 나온 것은 상세가 열리고 같은 칸의 값이 같으며, 안 나온 것은 없는 것과 같은지. 목록에 나온 것."""
    code, mine = await w.call(name, "GET", URL, kind=ANSWERED, limit=200)
    assert code in (200, 403), (name, mine)
    listed = {task["task_id"]: task for task in mine.get("tasks", ())}
    missing = await w.refused(name, "GET", f"{URL}/{UUID(int=1)}")
    for row in await w.owner.fetch("SELECT task_id::text AS id FROM review_task WHERE task_type = ANY($1::text[]) AND status = 'pending'", ANSWERED.split(",")):
        status, one = await w.call(name, "GET", f"{URL}/{row['id']}")
        if row["id"] in listed:
            assert status == 200, (name, one)
            assert {key: one[key] for key in one.keys() & listed[row["id"]].keys()} == {key: listed[row["id"]][key] for key in ("task_id", "kind", "reason", "title", "dept_owner", "doc_id", "created_at")}
        else:
            assert (status, one["error"]["code"]) == missing, name
    assert missing[0] in (403, 404) and (missing[0] == 404 or not listed)
    return listed


def test_what_is_listed_opens_and_what_is_not_does_not_exist():
    """부서에 추천한 문서와 바뀐 법을 가리키는 사규: 회사의 규칙이 바뀌어도 목록과 상세가 같은 사람에게 같은 것을 보임."""
    async def run():
        async with world() as w:
            await w.publish("CX-1", dept="CX", allowed=["CX"])
            await w.publish("HR-1", dept="HR", body="## 제1조 (근거)\n근로기준법 제61조\n")
            await concept(w, "OPEN", "CX-1")
            await add(w, focus_concept_ids=["OPEN"])
            await law(w, (LONG_AGO, {61: "가"}), (SOON, {61: "나"}))
            await night(w)
            for name, (policies, people) in SETTINGS.items():
                w.set(**{key: DEFAULTS[key].model_validate(value) if isinstance(value, dict) else value for key, value in policies.items()})
                seen = {who: await opened(w, who) for who in KEEPERS}
                assert {who for who, tasks in seen.items() if tasks} == people, name
                assert {task["kind"] for task in seen["company_admin"].values()} == {"dept_recommend", "law_impact"}, name
            w.set()
            for task in (await opened(w, "company_admin")).values():
                assert (await w.call("company_admin", "POST", f"{URL}/{task['task_id']}/decision", {"decision": "reject"}))[0] == 200
            assert await opened(w, "company_admin") == {}  # 답한 것은 목록에서 빠짐
            await concept(w, "HR-ONLY", "HR-2", level="B", depts=["HR"])
            await w.publish("HR-2", dept="CX", allowed=["CX"])
            assert (await w.call("company_admin", "PATCH", "/admin/v1/departments/TF_AI_SEC", {"focus_concept_ids": ["HR-ONLY"]}))[0] == 200
            assert {who: [task["reason"] for task in (await opened(w, who)).values()] for who in ("cx", "company_admin")} == {"cx": ["mission"], "company_admin": ["focus"]}  # 못 보는 용어로 맞았다는 말이 목록에도 없음
    asyncio.run(run())


def test_every_kind_the_database_takes_is_listed(test_dsn):
    """DB 의 CHECK 에 종류를 더하고 여기에 안 넣으면 그 할 일이 말없이 빠짐."""
    async def kinds():
        conn = await asyncpg.connect(test_dsn)
        try:
            check = await conn.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'review_task_task_type_check'")
            return set(re.findall(r"'(\w+)'", check))
        finally:
            await conn.close()
    assert asyncio.run(kinds()) == set(SOURCES) - {"feedback"}
