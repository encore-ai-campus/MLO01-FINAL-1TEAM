"""사규와 법령: 게시할 때와 밤의 잇기, 원문 화면의 법령, 법이 바뀔 때의 할 일과 그 답(진짜 워커 · 실제 계정)."""
import asyncio
import json
from datetime import date, timedelta

from feature_rules import feature_rules
from integration_common import FakeEmbedder, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import RELATIONS, uid, world

from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.shared.config import Config
from rag_pipeline.jobs import Tally
from rag_pipeline.jobs.knowledge import knowledge_upkeep
from rag_pipeline.law_links import save_alias
from rag_shared.current_version import today_kst

TODAY, LONG_AGO = today_kst(), date(2020, 1, 1)
SOON, LATER = TODAY + timedelta(days=30), TODAY + timedelta(days=400)
TASKS = "/admin/v1/review-tasks"
LAW, DECREE = "001872", "002176"


def go(steps):
    async def run():
        async with world() as w:
            w.app.state.engine = build_pg_search(w.app.state.pool, FakeEmbedder(), Config(database_url="postgresql://unused"), waits=False).engine
            await steps(w)
    asyncio.run(run())


def named(number) -> str:
    """60 → 제60조, "61의2" → 제61조의2."""
    main, _, branch = str(number).partition("의")
    return f"제{main}조" + (f"의{branch}" if branch else "")


async def law(w, *versions, number=LAW, title="근로기준법") -> list[str]:
    """법의 판을 이것으로 바꿈: (시행일, {조문: 글}). 일련번호는 차례. 판의 번호들."""
    code = f"LAW-API-{number}"
    await w.owner.execute("UPDATE law_reference SET status = 'repealed' WHERE doc_code = $1", code)
    ids = []
    for n, (start, articles) in enumerate(versions, 1):
        end = versions[n][0] - timedelta(days=1) if n < len(versions) else None
        markdown = f"# {title}\n\n" + "\n\n".join(f"### {named(name)} (제목)\n{text}" for name, text in articles.items()) + "\n"
        ids.append(str(await w.owner.fetchval(
            "INSERT INTO law_reference (doc_code, law_version, title, effective_from, effective_to, source_type, content_markdown) VALUES ($1, $2, $3, $4, $5, 'api', $6)"
            " ON CONFLICT (doc_code, law_version) DO UPDATE SET status = 'active', effective_to = EXCLUDED.effective_to, content_markdown = EXCLUDED.content_markdown RETURNING law_version_id",
            code, f"{start:%Y%m%d}-{n}", title, start, end, markdown)))
    return ids


async def night(w) -> dict:
    tally = Tally()
    async with w.pipe.acquire() as conn:
        await knowledge_upkeep(conn, tally)
    assert tally.failed == 0
    return tally.more | {"done": tally.done}


async def codes(w, doc_id, *, active=True) -> list[str]:
    return [r["code"].removeprefix("LAW-API-") for r in await w.owner.fetch(
        "SELECT object_reference_code AS code FROM knowledge_assertion WHERE relation_type = 'references' AND source_doc_id = $1 AND is_active = $2 ORDER BY 1", doc_id, active)]


async def asked(w, status="pending") -> list[tuple]:
    return [tuple(r) for r in await w.owner.fetch("SELECT target_id, target_dept_owner, reason FROM review_task WHERE task_type = 'law_impact' AND target_type = 'document_law' AND status = $1 ORDER BY 1", status)]


OLD = {60: "연차", 61: "사용 촉진", "61의2": "특례"}
CITES = "## 제1조 (연차)\n「근로기준법」 제61조 및 제60조에 따라 연차를 준다. 전자상거래법도 본다.\n"


def test_a_published_rule_is_linked_and_the_page_shows_the_laws_in_force():
    async def steps(w):
        await law(w, (LONG_AGO, OLD))
        await law(w, (SOON, {17: "환불"}), number="000001", title="전자상거래 등에서의 소비자보호에 관한 법률")
        async with w.pipe.acquire() as conn:
            for alias in ("전자상거래법", "전자상거래법", None, "전자상거래법"):
                await save_alias(conn, "000001", alias)
                assert await conn.fetchval("SELECT metadata_json ->> '000001' FROM pipeline_checkpoint WHERE pipeline_name = 'law-names'") == alias
        first = await w.publish("HR-1", dept="HR", body=CITES)
        assert await codes(w, "HR-1") == ["000001", f"{LAW}#제60조", f"{LAW}#제61조"]

        async def laws(**params) -> list:
            status, out = await w.call("emp", "GET", "/api/v1/documents/HR-1", **params)
            assert status == 200, out
            return out["law_references"]
        assert await laws() == [{"law_id": LAW, "title": "근로기준법", "articles": ["제60조", "제61조"]}]  # 전자상거래법은 아직 시행 전
        await law(w, (LONG_AGO, {17: "환불"}), number="000001", title="전자상거래 등에서의 소비자보호에 관한 법률")
        assert (await laws())[1] == {"law_id": "000001", "title": "전자상거래 등에서의 소비자보호에 관한 법률", "articles": []}
        # 관계 목록에는 조문마다 한 줄, 거둔 것은 다음 판과 밤에도 거둔 채
        rows = (await w.call("admin", "GET", RELATIONS, doc_id="HR-1", relation_type="references"))[1]["relations"]
        assert sorted(r["object_reference_code"] for r in rows) == ["LAW-API-000001", f"LAW-API-{LAW}#제60조", f"LAW-API-{LAW}#제61조"]
        [wrong] = [r for r in rows if r["object_reference_code"].endswith("60조")]
        assert (await w.call("admin", "POST", f"{RELATIONS}/{wrong['assertion_id']}/revoke", {"reason": "예시일 뿐"}))[0] == 200
        assert (await laws())[0]["articles"] == ["제61조"] and (await night(w))["law_links_changed"] == 0
        version = await w.publish("HR-1", body=CITES + "더한 글.\n")
        assert version != first and await codes(w, "HR-1") == ["000001", f"{LAW}#제61조"] and (await night(w))["law_links_changed"] == 0
        old = await w.owner.fetchval("SELECT doc_version FROM document_version WHERE version_id = $1::uuid", first)
        assert await laws(doc_version=old) == []  # 지난 판에는 안 보임
    go(steps)


def test_the_night_catches_up_with_laws_and_documents():
    """법령이 없을 때 올린 문서, 뺀 법, A급이었다가 내려온 문서, 사라진 언급."""
    async def steps(w):
        await w.publish("HR-1", dept="HR", body=CITES)
        await w.publish("HR-2", dept="HR", body=CITES, allowed=["HR"])
        assert await codes(w, "HR-1") == []
        await law(w, (LONG_AGO, OLD))
        assert (await night(w))["law_links_changed"] == 4 and (await night(w))["law_links_changed"] == 0
        assert await codes(w, "HR-1") == await codes(w, "HR-2") == [f"{LAW}#제60조", f"{LAW}#제61조"]
        await w.access("HR-2", "A", "HR")
        assert await codes(w, "HR-2") == [] and (await night(w))["law_links_changed"] == 0
        assert (await w.call("company_admin", "GET", "/api/v1/documents/HR-2"))[1]["law_references"] == []
        await w.access("HR-2", "B", "HR")
        assert (await night(w))["law_links_changed"] == 2 and await codes(w, "HR-2") == [f"{LAW}#제60조", f"{LAW}#제61조"]
        assert await w.owner.fetchval("SELECT count(*) FROM knowledge_assertion WHERE relation_type = 'references' AND is_active AND (source_doc_id = 'HR-2') <> (security_level = 'B')") == 0
        await w.owner.execute("UPDATE law_reference SET status = 'repealed'")  # 회사가 뺀 법
        assert (await w.call("emp", "GET", "/api/v1/documents/HR-1"))[1]["law_references"] == []
        assert (await night(w))["law_links_changed"] == 4 and await codes(w, "HR-1") == []
    go(steps)


def test_who_is_asked_when_an_article_changes():
    async def steps(w):
        await law(w, (LONG_AGO, OLD))
        for doc_id, body in (("HR-60", "근로기준법 제60조"), ("HR-61", "근로기준법 제61조"), ("HR-ALL", "근로기준법과 제61조의2"), ("HR-NO", "법령을 따른다"), ("HR-A", "근로기준법 제61조")):
            await w.publish(doc_id, dept="HR", body=f"## 제1조 (근거)\n{body}\n", allowed=["HR"] if doc_id == "HR-A" else ["ALL_EMP"])
        await w.publish("HR-REF", dept="HR", body="## 제1조 (근거)\n근로기준법 제61조\n", doc_type="standard_template")
        await w.owner.execute("UPDATE document SET source_tier = 2 WHERE doc_id = 'HR-REF'")  # 외부 참고 자료는 점검하지 않음
        await w.publish("HR-NEW", dept="HR", body="## 제1조 (근거)\n근로기준법 제61조\n", start=SOON.isoformat())
        await w.access("HR-A", "A", "HR")
        assert (await night(w))["law_tasks_open"] == 0
        _, new = await law(w, (LONG_AGO, OLD), (SOON, OLD | {61: "바뀐 촉진", 62: "새 조문"}))
        assert (await night(w))["law_tasks_open"] == 2 and await asked(w) == [(f"HR-61 {new}", "HR", "law_changed"), (f"HR-ALL {new}", "HR", "law_changed")]
        assert (await night(w))["done"] == 0 and len(await asked(w)) == 2  # 두 번 돌아도 하나

        ids = dict(await w.owner.fetch("SELECT payload_json -> 'docs' ->> 0, task_id::text FROM review_task WHERE status = 'pending'"))
        status, out = await w.call("hr", "GET", f"{TASKS}/{ids['HR-ALL']}")
        assert status == 200 and (out["kind"], out["doc_id"], out["recommendation"]) == ("law_impact", "HR-ALL", None)
        assert out["law_change"] == {"law_id": LAW, "title": "근로기준법", "effective_from": SOON.isoformat(), "ended": False, "articles": ["제61조", "제62조"],
                                     "source_url": f"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=2&efYd={SOON:%Y%m%d}"}
        assert (await w.call("hr", "GET", f"{TASKS}/{ids['HR-61']}"))[1]["law_change"]["articles"] == ["제61조"]
        for actor in ("fin", "sls"):
            assert await w.refused(actor, "GET", f"{TASKS}/{ids['HR-61']}") == (404, "NOT_FOUND")
        # 답은 할 일에만 남고 문서도 감사도 그대로. 답한 것은 다시 안 열림
        before = await w.owner.fetchval("SELECT count(*) FROM auth_audit_log")
        for doc_id, decision, stored in (("HR-61", "approve", "approved"), ("HR-ALL", "reject", "rejected")):
            status, out = await w.call("hr", "POST", f"{TASKS}/{ids[doc_id]}/decision", {"decision": decision, "note": "확인함"})
            assert status == 200 and (out["status"], out["audit_log_id"]) == (stored, None)
            assert await w.refused("hr", "POST", f"{TASKS}/{ids[doc_id]}/decision", {"decision": decision}) == (409, "TASK_DECIDED")
        assert [tuple(r) for r in await w.owner.fetch("SELECT DISTINCT decided_by, decision_note FROM review_task")] == [(uid("hr"), "확인함")]
        assert await w.owner.fetchval("SELECT count(*) FROM auth_audit_log") == before
        assert (await night(w))["law_tasks_open"] == 0 and await asked(w) == []
    go(steps)


def test_only_the_next_change_is_asked_and_it_follows_the_law_and_the_document():
    async def steps(w):
        past = TODAY - timedelta(days=90)
        await w.publish("HR-1", dept="HR", body="## 제1조 (근거)\n근로기준법 제61조\n", start="2024-01-01")
        texts = [(LONG_AGO, OLD), (date(2025, 1, 1), OLD | {61: "가"}), (past, OLD | {61: "나"}), (SOON, OLD | {61: "다"}), (LATER, OLD | {61: "라"})]
        _, _, due, soon, later = await law(w, *texts)
        assert (await night(w))["law_tasks_open"] == 1 and await asked(w) == [(f"HR-1 {due}", "HR", "law_changed")]  # 이미 시행된 것 가운데 가장 나중 것

        async def answer() -> None:
            task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE status = 'pending'")
            assert (await w.call("hr", "POST", f"{TASKS}/{task}/decision", {"decision": "approve"}))[0] == 200
        await answer()
        await night(w)
        assert await asked(w) == [(f"HR-1 {soon}", "HR", "law_changed")]
        # 시행 전에 글이 바뀌어 다른 판이 됨: 옛것이 닫히고 새것 하나
        await law(w, *texts[:3], (SOON + timedelta(days=1), OLD | {61: "마"}), texts[4])
        assert (await night(w))["done"] == 0 and len(await asked(w)) == 1 and [t[0] for t in await asked(w, "revoked")] == [f"HR-1 {soon}"]
        await answer()
        assert (await night(w))["law_tasks_open"] == 0  # 먼 미래의 판은 그 앞이 시행된 뒤에
        # 폐지
        ids = await law(w, *texts[:3])
        await w.owner.execute("UPDATE law_reference SET effective_to = $2 WHERE law_version_id = $1::uuid", ids[-1], SOON)
        await night(w)
        assert await asked(w) == [(f"HR-1 {ids[-1]} end", "HR", "law_ended")]
        task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE status = 'pending'")
        change = (await w.call("hr", "GET", f"{TASKS}/{task}"))[1]["law_change"]
        assert (change["ended"], change["articles"], change["effective_from"]) == (True, [], (SOON + timedelta(days=1)).isoformat())
        # 소관이 바뀌면 새 부서장에게
        assert (await w.call("company_admin", "PATCH", "/admin/v1/documents/HR-1/acl", {"dept_owner": "FIN"}))[0] == 200
        assert (await w.call("fin", "GET", f"{TASKS}/{task}"))[0] == 200 and await w.refused("hr", "GET", f"{TASKS}/{task}") == (404, "NOT_FOUND")
        # 법이 없어진 뒤에 시행되는 새 판을 올리면 물을 것이 없음
        await w.publish("HR-1", start=LATER.isoformat(), dept="FIN")
        assert (await night(w))["law_tasks_open"] == 0 and await asked(w) == []
    go(steps)


def test_every_article_changed_since_the_last_answer_is_told():
    """답하기 전에 다음 판에 밀려도, 첫 밤에 이미 여럿이 시행됐어도 앞서 바뀐 조문이 빠지지 않음. "같은 법" 으로 적은 조도."""
    async def steps(w):
        days = [TODAY - timedelta(days=n) for n in (90, 60, 30)]
        await w.publish("HR-1", dept="HR", body="## 제1조 (근거)\n근로기준법 제60조와 제61조\n", start="2024-01-01")
        await w.publish("HR-2", dept="HR", body="## 제1조 (근거)\n근로기준법 제60조에 따른다. 같은 법 제61조에 따라 촉진한다.\n", start="2024-01-01")
        texts = [(LONG_AGO, OLD), (days[0], OLD | {60: "가"}), (days[1], OLD | {60: "가", 61: "나"}), (days[2], OLD | {60: "가", 61: "나", "61의2": "다"}), (SOON, OLD | {60: "라", 61: "나", "61의2": "다"})]

        async def told(doc_id) -> tuple:
            row = await w.owner.fetchrow("SELECT task_id, target_id, payload_json -> 'articles' #>> '{}' AS articles FROM review_task WHERE status = 'pending' AND payload_json -> 'docs' ? $1", doc_id)
            return row and (row["target_id"].split()[1], json.loads(row["articles"]))

        async def answer(doc_id) -> None:
            task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE status = 'pending' AND payload_json -> 'docs' ? $1", doc_id)
            assert (await w.call("hr", "POST", f"{TASKS}/{task}/decision", {"decision": "approve"}))[0] == 200
        ids = await law(w, *texts[:2])
        await night(w)
        assert await told("HR-1") == (ids[1], ["제60조"])
        ids = await law(w, *texts[:3])  # 답하기 전에 다음 판이 시행됨
        await night(w)
        assert await told("HR-1") == (ids[2], ["제60조", "제61조"]) == await told("HR-2")
        await answer("HR-1")
        ids = await law(w, *texts)
        await night(w)
        assert await told("HR-1") == (ids[4], ["제60조"])  # 답한 것 뒤로 바뀐 것만
        assert await told("HR-2") == (ids[3], ["제60조", "제61조", "제61조의2"])  # 법 전체를 봄: 적지 않은 조문까지
    go(steps)


def test_nobody_is_asked_about_a_document_that_is_gone_or_hidden():
    async def steps(w):
        await w.publish("HR-1", dept="HR", body="## 제1조 (근거)\n근로기준법 제61조\n", allowed=["HR"])
        await law(w, (LONG_AGO, OLD), (SOON, OLD | {61: "가"}))
        await night(w)
        task = f"{TASKS}/{await w.owner.fetchval('SELECT task_id FROM review_task')}"
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["review_knowledge"])))
        assert (await w.call("hr", "GET", task))[0] == 200 and await w.refused("fin", "GET", task) == (404, "NOT_FOUND")
        assert await w.denied() == [("fin", "HR-1", "dept_forbidden")]
        w.set()
        await w.access("HR-1", "A", "HR")
        for actor in ("hr", "admin", "company_admin"):
            assert await w.refused(actor, "POST", task + "/decision", {"decision": "approve"}) == (404, "NOT_FOUND")
        assert (await night(w))["law_tasks_open"] == 0 and len(await asked(w, "revoked")) == 1
        # 저절로 닫힌 것은 답한 것이 아니라, 내려오면 다시 물음
        await w.access("HR-1", "B", "HR")
        assert (await night(w))["law_tasks_open"] == 1 and len(await asked(w)) == 1
    go(steps)


def test_the_night_closes_recommendations_that_no_longer_fit():
    async def steps(w):
        for n in range(4):
            await w.publish(f"CX-{n}", dept="CX", allowed=["CX"])
        await w.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, term_type, security_level, allowed_depts, related_doc_ids, status)"
                              " VALUES ('T', 'T', '', 'jargon', 'C', '{ALL_EMP}', '{CX-0,CX-1,CX-2,CX-3}', 'approved')")
        for code in ("TF_A", "TF_B"):
            assert (await w.call("admin", "POST", "/admin/v1/departments", {"dept_code": code, "default_name": code, "focus_concept_ids": ["T"]}))[0] == 201

        async def left() -> list[str]:
            return [r["target_id"] for r in await w.owner.fetch("SELECT target_id FROM review_task WHERE status = 'pending' ORDER BY 1")]
        assert len(await left()) == 8 and (await night(w))["done"] == 0
        await w.access("CX-0", "B", "CX", "TF_A")
        await w.access("CX-1", "C")
        await w.access("CX-2", "A", "CX")
        assert (await night(w))["done"] == 5 and await left() == ["CX-0 TF_B", "CX-3 TF_A", "CX-3 TF_B"]
        await w.owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code = 'TF_B'")
        assert (await night(w))["done"] == 2 and await left() == ["CX-3 TF_A"]
    go(steps)
