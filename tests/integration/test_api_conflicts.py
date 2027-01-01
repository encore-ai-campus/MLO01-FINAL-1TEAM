"""규정 충돌 쌍의 등록 · 고치기 · 확인 · 거두기(`/admin/v1/conflicts`)와, 그것이 원문 화면의 카드에 바로 듣는지. 새 판은 진짜 워커로."""
import asyncio

import pytest
from feature_rules import feature_rules
from integration_common import FakeEmbedder, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import CONFLICTS, DOCUMENTS, RELATIONS, uid, world

from rag_api.knowledge_engine.age_backend import FallbackGraphStore
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_api.shared.config import Config
from rag_shared.current_version import today_kst
from rag_shared.policy_settings import DEFAULTS, parse_setting

COMPANY = dict(dept="COMMON", title="위임전결 규정", body="## 제2조 (할인)\n할인은 10% 까지 팀장이 정한다.\n\n## 제3조 (구매)\n구매는 품의한다.\n")
SALES = dict(dept="SLS", title="영업 할인 세칙", body="## 제3조 (할인)\n할인은 15% 까지 팀장이 정한다.\n")


def conflict_setting(**changes):
    return parse_setting("document_conflicts", {"priority": "department", "on_upload": "off", "chunk_similarity_min": 0.35, "line_similarity_min": 0.3} | changes)


OFF = conflict_setting()


def go(steps, *docs):
    async def run():
        async with world() as w:
            w.set(document_conflicts=OFF)
            await w.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_conflicts', $1::jsonb)", OFF.model_dump_json())
            for doc_id, values in docs or (("CO-1", COMPANY), ("SLS-1", SALES)):
                await w.publish(doc_id, **values)
            await steps(w)
    asyncio.run(run())


async def listed(w, actor="admin", **params) -> list[dict]:
    status, out = await w.call(actor, "GET", CONFLICTS, **params)
    assert status == 200, out
    return out["conflicts"]


async def cards(w, doc_id, actor="emp") -> list[tuple]:
    """원문 화면의 카드: (상대, 조항, 우선하는 문서, 글)."""
    w.app.state.engine = build_pg_search(w.app.state.pool, FakeEmbedder(), Config(database_url="postgresql://unused"), waits=False).engine
    status, out = await w.call(actor, "GET", f"/api/v1/documents/{doc_id}")
    assert status == 200, out
    return [(c["target_doc_id"], c["clause_pair"], c["priority_doc_id"], c["priority_rule"]) for c in (out["workflow"] or {}).get("conflicts", [])]


def test_a_pair_is_shown_from_both_documents_and_follows_the_company_setting():
    async def steps(w):
        status, out = await w.call("admin", "POST", CONFLICTS, {"doc_ids": ["SLS-1", "CO-1"], "clauses": ["제 3조", "제2조"], "reason": "할인 기준이 다름"})
        assert status == 201 and out | {"conflict_id": 0, "trace_id": 0} == {
            "conflict_id": 0, "documents": [
                {"doc_id": "CO-1", "title": "위임전결 규정", "dept_owner": "COMMON", "dept_name": "전사 공통", "clause": "제2조", "is_current": True},
                {"doc_id": "SLS-1", "title": "영업 할인 세칙", "dept_owner": "SLS", "dept_name": "B2B영업·마케팅", "clause": "제3조", "is_current": True}],
            "priority": "setting", "priority_doc_id": None, "applied": {"doc_id": "SLS-1", "text": "「영업 할인 세칙」(B2B영업·마케팅 소관)의 기준을 우선 적용합니다."},
            "status": "approved", "is_active": True, "recheck": False, "warnings": [], "trace_id": 0}, out
        text = out["applied"]["text"]
        assert await cards(w, "SLS-1") == [("CO-1", "제3조 ↔ 제2조", "SLS-1", text)] and await cards(w, "CO-1") == [("SLS-1", "제2조 ↔ 제3조", "SLS-1", text)]
        w.set(document_conflicts=conflict_setting(priority="company_wide"))  # 다시 시작하지 않고, 저장된 쌍도 안 바뀜
        assert (await cards(w, "CO-1"))[0][2] == "CO-1" and (await listed(w))[0]["applied"]["doc_id"] == "CO-1"
        w.set(document_conflicts=conflict_setting(priority="ask_owner"))
        assert (await cards(w, "CO-1"))[0][2:] == (None, "어느 쪽을 따를지 정해지지 않았습니다. B2B영업·마케팅에 확인해 주세요.")
        w.set(document_conflicts=OFF)
        cid = out["conflict_id"]
        status, out = await w.call("admin", "PATCH", f"{CONFLICTS}/{cid}", {"priority": "document", "priority_doc_id": "CO-1"})
        assert status == 200 and out["applied"]["doc_id"] == "CO-1" and out["documents"][0]["clause"] == "제2조", out  # 보낸 칸만 바뀜
        w.set(document_conflicts=conflict_setting(priority="department"))
        assert (await cards(w, "SLS-1"))[0][2] == "CO-1"
        create, update = await w.audits("relation_update")
        assert create | {"trace_id": 0} == {
            "action": "relation_update", "actor": uid("admin"), "op": "create", "relation_type": "conflictsWith", "assertion_id": cid, "doc_id": "CO-1", "other_doc_id": "SLS-1", "before": None,
            "after": {"clauses": ["제2조", "제3조"], "priority": "setting", "priority_doc_id": None}, "reason": "할인 기준이 다름", "trace_id": 0}
        assert (update["op"], update["before"], update["after"]) == ("update", {"priority": "setting", "priority_doc_id": None}, {"priority": "document", "priority_doc_id": "CO-1"})
    go(steps)


def test_who_may_register_and_who_may_set_the_priority():
    async def steps(w):
        body = {"doc_ids": ["CO-1", "SLS-1"]}
        for actor, expected in (("emp", (403, "ROLE_REQUIRED")), ("fin", (403, "ROLE_REQUIRED"))):  # 사원, 어느 쪽도 맡지 않은 부서장
            assert await w.refused(actor, "POST", CONFLICTS, body) == expected, actor
        for terms in ({"priority": "document", "priority_doc_id": "SLS-1"}, {"priority": "ask_owner"}):
            assert await w.refused("sls", "POST", CONFLICTS, body | terms) == (403, "ROLE_REQUIRED")  # 자기 세칙을 전사 규정보다 위로 올리지 못함
        # 조항 칸의 글로 우선순위를 말하지 못함
        for clause in ("제3조(이 세칙이 전사 규정보다 우선함)", "제99조", "세칙 우선", "제3조·세칙 우선"):
            assert await w.refused("sls", "POST", CONFLICTS, body | {"clauses": ["제2조", clause]}) == (422, "clauses"), clause
        cid = await w.register("CO-1", "SLS-1", actor="sls", clauses=["제2조·제3조", ""])
        assert (await listed(w, "sls"))[0]["documents"][0]["clause"] == "제2조·제3조" and await listed(w, "fin") == []
        assert (await cards(w, "CO-1"))[0][1] == "제2조·제3조 ↔ 문서 전체"
        assert await w.refused("sls", "PATCH", f"{CONFLICTS}/{cid}", {"priority": "ask_owner"}) == (403, "ROLE_REQUIRED")
        assert await w.refused("fin", "PATCH", f"{CONFLICTS}/{cid}", {"clauses": ["", ""]}) == (404, "NOT_FOUND")
        assert (await w.call("sls", "PATCH", f"{CONFLICTS}/{cid}", {"clauses": ["제3조", "제3조"], "priority": "setting"}))[0] == 200
        await w.publish("SLS-2", **SALES | {"title": "영업 둘째 세칙"})
        assert (await w.call("sls", "POST", CONFLICTS, {"doc_ids": ["SLS-1", "SLS-2"], "priority": "document", "priority_doc_id": "SLS-2"}))[0] == 201  # 두 소관이 다 자기 부서
    go(steps)


@pytest.mark.parametrize("body, field", [
    ({"doc_ids": ["CO-1", "CO-1"]}, "doc_ids"), ({"doc_ids": ["CO-1", "NONE"]}, "doc_ids"), ({"doc_ids": ["CO-1", "HR-A"]}, "doc_ids"), ({"doc_ids": ["CO-1", "DOWN"]}, "doc_ids"),
    ({"priority": "document"}, "priority_doc_id"), ({"priority": "document", "priority_doc_id": "HR-A"}, "priority_doc_id"), ({"priority_doc_id": "CO-1"}, "priority_doc_id"),
    ({"priority": "each_own"}, "priority"), ({"doc_ids": ["SLS-1", "SLS-2"], "priority": "each_own"}, "priority")])
def test_what_cannot_be_registered(body, field):
    """못 보는 A급과 게시되지 않은 문서는 없는 문서와 같은 답."""
    async def steps(w):
        await w.owner.execute("UPDATE document SET security_level = 'A', allowed_depts = '{HR}' WHERE doc_id = 'HR-A'")
        await w.owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'DOWN'")
        for actor in ("admin", "company_admin"):
            assert await w.refused(actor, "POST", CONFLICTS, {"doc_ids": ["CO-1", "SLS-1"]} | body) == (422, field)
        assert await w.owner.fetchval("SELECT count(*) FROM knowledge_assertion") == 0
    go(steps, ("CO-1", COMPANY), ("SLS-1", SALES), ("SLS-2", SALES), ("HR-A", dict(dept="HR", allowed=["HR"])), ("DOWN", {}))


def test_rules_of_two_departments():
    """둘 다 전 직원 공개면 정해지지 않음. 담당자가 부서마다 따로라고 정할 수 있음. 부서 한정 둘이 안 겹치면 저절로 따로."""
    async def steps(w):
        status, out = await w.call("admin", "POST", CONFLICTS, {"doc_ids": ["HR-1", "FIN-1"]})
        assert status == 201 and out["warnings"] == ["PRIORITY_UNDECIDED"] and out["applied"] == {"doc_id": None, "text": "어느 쪽을 따를지 정해지지 않았습니다. 재무·회계·세무 · 인사·노무에 확인해 주세요."}, out
        status, out = await w.call("admin", "PATCH", f"{CONFLICTS}/{out['conflict_id']}", {"priority": "each_own"})
        assert status == 200 and out["warnings"] == [] and out["applied"]["text"] == "「FIN-1 규정」은(는) 재무·회계·세무에, 「HR-1 규정」은(는) 인사·노무에 적용됩니다.", out
        assert await w.refused("admin", "POST", CONFLICTS, {"doc_ids": ["SLS-B", "CX-B"]}) == (422, "doc_ids")
        await w.register("SLS-B", "CX-B", actor="company_admin")
        assert (await cards(w, "SLS-B", "both"))[0][3] == "「CX-B 규정」은(는) 고객운영·CS에, 「SLS-B 규정」은(는) B2B영업·마케팅에 적용됩니다."
        assert await cards(w, "SLS-B", "emp") == []  # 겸직이 아니면 상대를 볼 수 없어 카드도 없음
        await w.register("HR-1", "SLS-B", actor="company_admin")
        assert {(c[0], c[2]) for c in await cards(w, "SLS-B", "emp")} == {("HR-1", "SLS-B")}  # 전 직원 공개와 부서 한정이면 부서 한정이 세칙
    go(steps, ("HR-1", dict(dept="HR")), ("FIN-1", {}), ("SLS-B", dict(dept="SLS", allowed=["SLS"])), ("CX-B", dict(dept="CX", allowed=["CX"])))


def test_a_new_version_asks_again_and_the_question_stays_visible_after_a_second_one():
    async def steps(w):
        cid = await w.register("CO-1", "SLS-1")
        assert (await listed(w))[0]["recheck"] is False
        for n in (2, 3):  # 아무도 안 본 사이 두 번째 새 판: 하나이고 보임
            await w.publish("SLS-1", body=f"## 제3조 (할인)\n할인은 {n}0% 까지.\n")
            assert [t for t in await w.tasks("conflict_pair") if t[1] == "pending"] == [(cid, "pending", "new_version")]
            assert (await listed(w))[0]["recheck"] is True, n
            assert (await listed(w, "sls"))[0]["recheck"] is True
        assert (await w.call("sls", "POST", f"{CONFLICTS}/{cid}/confirm", {"note": "그대로"}))[0] == 200
        assert (await listed(w))[0]["recheck"] is False and [a["op"] for a in await w.audits("relation_update")] == ["create"]  # 확인만 한 것은 할 일에만 남음
        assert ("approved", uid("sls"), "그대로") in [tuple(r) for r in await w.owner.fetch("SELECT status, decided_by, decision_note FROM review_task")]
        current = await w.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'SLS-1'")
        assert (await w.call("admin", "POST", f"{DOCUMENTS}/SLS-1/rollback", {"current_version_id": str(current)}))[0] == 202
        await w.run()
        assert (await listed(w))[0]["recheck"] is True  # 되돌려도 물음
        assert (await w.call("sls", "PATCH", f"{CONFLICTS}/{cid}", {"clauses": ["제2조", "제3조"]}))[1]["recheck"] is False  # 고치면 답한 것
        await w.publish("CO-1", body="## 제2조 (할인)\n바뀐 글.\n")
        assert (await listed(w))[0]["recheck"] is True and await w.rows("CO-1", "SLS-1") == [("conflictsWith", "SLS-1", "approved", True), ("conflictsWith", "CO-1", "approved", True)]
    go(steps)


def test_taking_a_document_down_and_back_keeps_the_pair_with_the_new_access():
    async def steps(w):
        await w.register("CO-1", "SLS-1")
        version = await w.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'SLS-1'")
        assert (await w.call("admin", "POST", f"{DOCUMENTS}/SLS-1/unpublish", {"reason": "잠시"}))[0] == 200
        assert await cards(w, "CO-1") == [] and (await listed(w))[0]["documents"][1]["is_current"] is False
        await w.access("SLS-1", "B", "SLS")
        assert (await w.call("company_admin", "POST", f"{DOCUMENTS}/SLS-1/reactivate", {"version_id": str(version)}))[0] == 202
        await w.run()
        assert await w.rows("CO-1", "SLS-1") == [("conflictsWith", "SLS-1", "approved", True), ("conflictsWith", "CO-1", "approved", True)]
        assert await w.owner.fetchval("SELECT allowed_depts FROM knowledge_assertion WHERE subject_key = 'SLS-1'") == ["SLS"]
        assert (await cards(w, "CO-1"))[0][0] == "SLS-1" and await cards(w, "CO-1", "fin") == []
    go(steps)


def test_a_department_opened_for_a_while_is_for_reading_only():
    """한시로 열린 부서(23차 121줄): 원문 화면의 충돌 카드에는 들고, 쌍 · 후보 · 관계를 관리하는 화면에는 안 들음."""
    async def steps(w):
        await w.access("SLS-1", "B", "SLS")
        cid = await w.register("CO-1", "SLS-1", actor="company_admin")
        await w.owner.execute("UPDATE system_setting SET setting_value = $1::jsonb WHERE setting_key = 'document_conflicts'", conflict_setting(on_upload="notify").model_dump_json())
        meal = "## 제3조 (식대)\n평일 점심 식대는 1일 {} 한도로 지원한다.\n"
        await w.publish("SLS-9", dept="SLS", allowed=("SLS",), body=meal.format("12,000원"))
        await w.publish("HR-9", dept="HR", body=meal.format("1만 원"), extra="step_next: [SLS-9]\n")
        assert (await w.call("admin", "GET", CONFLICTS + "/candidates"))[1]["candidates"] == []
        [task] = (await w.call("company_admin", "GET", CONFLICTS + "/candidates"))[1]["candidates"]
        rules = DEFAULTS["feature_permissions"]
        everyone = rules.model_copy(update={"rules": (*rules.rules, *(rule.model_copy(update={"who": rules.rules[0].who.model_copy(update={"roles": ("DEPT_MANAGER",)})}) for rule in rules.rules))})
        w.set(feature_permissions=everyone)

        async def managed() -> list:
            seen = [(await w.call("hr", "GET", path))[1] for path in (CONFLICTS, CONFLICTS + "/candidates", RELATIONS)]
            return [*seen[0]["conflicts"], *seen[1]["candidates"], *(r for r in seen[2]["relations"] if not r["object"]["restricted"])]
        assert await cards(w, "CO-1", "hr") == [] and await managed() == []
        w.lent["hr"] = ("SLS",)
        assert [c[0] for c in await cards(w, "CO-1", "hr")] == ["SLS-1"] and await managed() == []
        assert (await w.call("hr", "GET", "/api/v1/documents/SLS-9"))[0] == 200
        for path in (f"{CONFLICTS}/{cid}/confirm", f"{CONFLICTS}/candidates/{task['task_id']}/reject"):
            assert await w.refused("hr", "POST", path) == (404, "NOT_FOUND")
    go(steps)


def test_calling_a_document_one_cannot_see_is_audited_and_looks_like_a_missing_one():
    """문서 관리와 같은 규칙: 있는데 닫힌 문서마다 한 줄, 답은 없는 것과 같음."""
    async def steps(w):
        none = "00000000-0000-4000-8000-000000000001"
        await w.publish("SLS-B", dept="SLS", allowed=["SLS"], extra="step_next: [SLS-1]\n")
        await w.publish("SLS-A", dept="SLS", allowed=["SLS"])
        await w.access("SLS-A", "A", "SLS")
        assert await w.denied() == []

        async def register(actor, *docs) -> tuple:
            status, out = await w.call(actor, "POST", CONFLICTS, {"doc_ids": list(docs)})
            return status, {key: value for key, value in out["error"].items() if key != "trace_id"}
        missing = await register("hr", "CO-1", "NONE")
        assert missing[0] == 422 and await w.denied() == []
        assert await register("hr", "CO-1", "SLS-B") == await register("hr", "SLS-A", "SLS-B") == missing
        assert await w.denied() == [("hr", "SLS-A", "grade_a_denied"), ("hr", "SLS-B", "dept_forbidden"), ("hr", "SLS-B", "dept_forbidden")]
        assert await register("company_admin", "CO-1", "SLS-A") == missing and await w.denied() == [("company_admin", "SLS-A", "grade_a_denied")]  # 볼 수 있어도 지식에는 못 씀
        # 고치는 중인 문서를 기다리지 않음: 기다린 시간으로 있다는 것이 드러남
        async with w.owner.transaction():
            await w.owner.execute("SELECT FROM document WHERE doc_id = 'SLS-B' FOR UPDATE")
            assert await asyncio.wait_for(register("hr", "CO-1", "SLS-B"), 5) == missing
        await w.denied()

        cid = await w.register("CO-1", "SLS-B", actor="company_admin")
        [step] = [r for r in (await w.call("company_admin", "GET", RELATIONS, doc_id="SLS-B"))[1]["relations"] if r["relation_type"] == "precedes"]
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary", "review_knowledge"]), ("ADMIN", "all", ["review_knowledge", "edit_dictionary"])))
        for method, path, body in (("PATCH", CONFLICTS + "/{}", {"clauses": ["", ""]}), ("POST", CONFLICTS + "/{}/confirm", None), ("POST", CONFLICTS + "/{}/revoke", {"reason": "x"})):
            for actor in ("hr", "fin"):
                assert await w.refused(actor, method, path.format(cid), body) == await w.refused(actor, method, path.format(none), body) == (404, "NOT_FOUND")
                assert await w.denied() == [(actor, "SLS-B", "dept_forbidden")], path
        for action in ("revoke", "restore"):
            assert await w.refused("hr", "POST", f"{RELATIONS}/{step['assertion_id']}/{action}", {"reason": "x"}) == (404, "NOT_FOUND")
            assert await w.refused("hr", "POST", f"{RELATIONS}/{none}/{action}", {"reason": "x"}) == (404, "NOT_FOUND")
            assert await w.denied() == [("hr", "SLS-B", "dept_forbidden")], action
        # 볼 수 있지만 맡지 않은 것은 감사가 아님
        w.set()
        open_pair = await w.register("CO-1", "SLS-1")
        assert await w.refused("fin", "POST", f"{CONFLICTS}/{open_pair}/confirm") == (404, "NOT_FOUND") and await w.denied() == []
        await w.access("SLS-1", "A", "SLS")
        for actor in ("sls", "admin"):  # A급은 볼 수 있는 부서장에게도 지식에 없음
            assert await w.refused(actor, "POST", f"{CONFLICTS}/{open_pair}/confirm") == (404, "NOT_FOUND")
        assert await w.denied() == [("admin", "SLS-1", "grade_a_denied"), ("sls", "SLS-1", "grade_a_denied")]
    go(steps)


def test_a_note_with_nowhere_to_stay_is_refused():
    """바뀐 것이 없으면 감사가 없고, 열린 "다시 확인"도 없으면 적은 글이 말없이 사라짐."""
    async def steps(w):
        cid = await w.register("CO-1", "SLS-1")
        path = f"{CONFLICTS}/{cid}"
        assert (await w.call("sls", "POST", path + "/confirm"))[0] == 200 and (await w.call("sls", "PATCH", path, {}))[0] == 200
        assert await w.refused("sls", "POST", path + "/confirm", {"note": "그대로"}) == (409, "NO_OPEN_RECHECK")
        assert await w.refused("sls", "PATCH", path, {"reason": "그대로"}) == (409, "NO_OPEN_RECHECK")
        assert (await w.call("sls", "PATCH", path, {"clauses": ["제2조", "제3조"], "reason": "조항을 정함"}))[0] == 200
        assert (await w.audits("relation_update"))[-1]["reason"] == "조항을 정함"
        await w.publish("SLS-1", body="## 제3조 (할인)\n할인은 20% 까지.\n")
        assert (await w.call("sls", "PATCH", path, {"reason": "그대로"}))[0] == 200
        assert await w.owner.fetchval("SELECT decision_note FROM review_task WHERE target_type = 'conflict_pair' AND status = 'approved'") == "그대로"
    go(steps)


def test_grade_a_closes_the_pair_and_a_person_opens_it_again():
    async def steps(w):
        cid = await w.register("CO-1", "SLS-1", clauses=["제2조", "제3조"])
        await w.access("SLS-1", "A", "SLS")
        assert [r[3] for r in await w.rows("CO-1", "SLS-1")] == [False, False]
        for actor in ("admin", "company_admin", "sls"):  # A급은 볼 수 있는 사람에게도 지식에 없음
            assert await listed(w, actor) == [] and await cards(w, "CO-1", actor) == []
            assert await w.refused(actor, "POST", f"{CONFLICTS}/{cid}/confirm") == (404, "NOT_FOUND")
        await w.access("SLS-1", "C")
        assert [r[3] for r in await w.rows("CO-1", "SLS-1")] == [False, False] and await cards(w, "CO-1") == []
        [pair] = await listed(w)
        assert (pair["is_active"], pair["recheck"]) == (False, True) and (await w.tasks("conflict_pair")) == [(cid, "pending", "turned_off")]  # 아무도 모르게 빠지지 않음
        status, out = await w.call("sls", "POST", f"{CONFLICTS}/{cid}/confirm")
        assert status == 200 and (out["is_active"], out["recheck"]) == (True, False) and len(await cards(w, "CO-1")) == 1
        assert (await w.audits("relation_update"))[-1]["after"] == {"is_active": True}
        # 꺼진 쌍을 다시 등록해도 그 줄이 켜짐
        await w.access("CO-1", "A", "HR")
        await w.access("CO-1", "C")
        assert await w.register("CO-1", "SLS-1") == cid and len(await w.rows("CO-1", "SLS-1")) == 2
        assert "pending" not in {status for _, status, _ in await w.tasks("conflict_pair")}
    go(steps)


def test_both_documents_raised_to_grade_a_at_once():
    """서로 자기 줄을 잡고 상대 줄을 기다리면 한쪽이 500 이고 막으려던 문서가 그대로 남음."""
    async def steps(w):
        await w.register("CO-1", "SLS-1")
        for _ in range(8):
            both = [w.call("company_admin", "PATCH", f"{DOCUMENTS}/{doc}/acl", {"security_level": "A", "allowed_depts": [dept]}) for doc, dept in (("CO-1", "HR"), ("SLS-1", "SLS"))]
            assert [status for status, _ in await asyncio.gather(*both)] == [200, 200]
            assert [r[3] for r in await w.rows("CO-1", "SLS-1")] == [False, False]
            for doc in ("CO-1", "SLS-1"):
                await w.access(doc, "C")
            await w.register("CO-1", "SLS-1")
    go(steps)


def test_a_change_that_turns_the_priority_over_asks_the_keeper_again():
    async def steps(w):
        await w.publish("FIN-1", dept="FIN")
        cid = await w.register("FIN-1", "SLS-1")
        await w.register("CO-1", "SLS-1", priority="ask_owner")  # 사람이 정해 두어 뒤집히지 않는 쌍
        await w.access("SLS-1", "D")  # 전 직원 공개끼리: 그대로 정해지지 않음
        assert await w.tasks("conflict_pair") == []
        await w.access("SLS-1", "B", "SLS")  # 이제 영업 세칙이 우선
        assert [p for p in await listed(w, "admin") if p["conflict_id"] == cid] == []
        [pair] = [p for p in await listed(w, "company_admin") if p["conflict_id"] == cid]
        assert pair["applied"]["doc_id"] == "SLS-1" and pair["recheck"] and await w.tasks("conflict_pair") == [(cid, "pending", "priority_changed")]
        assert (await w.call("company_admin", "POST", f"{CONFLICTS}/{cid}/confirm"))[0] == 200
        w.set(document_conflicts=conflict_setting(priority="ask_owner"))  # 회사가 늘 물어보라고 정했으면 뒤집힐 것이 없음
        await w.access("SLS-1", "C")
        assert [t[1] for t in await w.tasks("conflict_pair")] == ["approved"]
        await w.call("company_admin", "PATCH", f"{DOCUMENTS}/SLS-1/acl", {"dept_owner": "COMMON"})
        w.set(document_conflicts=OFF)
        await w.call("company_admin", "PATCH", f"{DOCUMENTS}/SLS-1/acl", {"dept_owner": "SLS"})  # 소관이 바뀌어 재무 세칙 우선이 풀림
        assert [t[1:] for t in await w.tasks("conflict_pair")] == [("approved", "priority_changed"), ("pending", "priority_changed")]
    go(steps)


def test_both_documents_find_the_same_record_in_the_audit():
    async def steps(w):
        await w.register("CO-1", "SLS-1")
        for doc in ("CO-1", "SLS-1"):
            status, out = await w.call("admin", "GET", "/admin/v1/audit-logs", action="relation_update", doc_id=doc, **{"from": today_kst().isoformat(), "to": today_kst().isoformat()})
            assert status == 200 and len(out["logs"]) == 1, out
    go(steps)


def test_two_people_register_the_same_pair_at_once():
    async def steps(w):
        got = await asyncio.gather(*(w.call(actor, "POST", CONFLICTS, {"doc_ids": docs}) for actor, docs in (("admin", ["CO-1", "SLS-1"]), ("company_admin", ["SLS-1", "CO-1"]))))
        assert sorted(status for status, _ in got) == [201, 409], got
        assert len(await w.rows("CO-1", "SLS-1")) == 2 and len(await w.audits("relation_update")) == 1
        assert await w.refused("admin", "POST", CONFLICTS, {"doc_ids": ["CO-1", "SLS-1"]}) == (409, "CONFLICT_EXISTS")
    go(steps)


def test_taking_a_pair_back_from_either_screen():
    async def steps(w):
        cid = await w.register("CO-1", "SLS-1")
        await w.publish("SLS-1", body="## 제3조 (할인)\n새 판.\n")
        assert await w.refused("sls", "POST", f"{CONFLICTS}/{cid}/revoke", {}) == (422, "VALIDATION_FAILED")
        assert (await w.call("sls", "POST", f"{CONFLICTS}/{cid}/revoke", {"reason": "고쳐서 이제 같음"}))[1]["status"] == "revoked"
        assert await cards(w, "CO-1") == [] and await listed(w) == [] and [c["conflict_id"] for c in await listed(w, status="revoked")] == [cid]
        assert [t[1] for t in await w.tasks("conflict_pair")] == ["revoked"]
        assert await w.refused("admin", "POST", f"{CONFLICTS}/{cid}/confirm") == (409, "CONFLICT_REVOKED")
        again = await w.register("CO-1", "SLS-1")
        # 거둔 옛 쌍을 되살리려 하면 이미 새것이 있음
        assert again != cid and await w.refused("admin", "POST", f"{RELATIONS}/{cid}/restore") == (409, "CONFLICT_EXISTS")
        # 관계 화면에서는 한 줄로 보이고, 짝 줄의 번호로 거둬도 두 줄이 함께
        [shown] = (await w.call("admin", "GET", RELATIONS))[1]["relations"]
        mate = await w.owner.fetchval("SELECT assertion_id FROM knowledge_assertion WHERE subject_key = 'SLS-1' AND status = 'approved'")
        assert shown["assertion_id"] == again and str(mate) != again
        assert (await w.call("admin", "POST", f"{RELATIONS}/{mate}/revoke", {"reason": "짝으로"}))[0] == 200
        assert {r[2] for r in await w.rows("CO-1", "SLS-1")} == {"revoked"} and len(await w.audits("review_revoke")) == 2
        assert (await w.call("admin", "POST", f"{RELATIONS}/{again}/restore"))[0] == 200
        assert [(c["conflict_id"], c["is_active"]) for c in await listed(w)] == [(again, True)] and len(await cards(w, "CO-1")) == 1
        got = await asyncio.gather(*(w.call("admin", "POST", f"{RELATIONS}/{key}/revoke", {"reason": "동시"}) for key in (again, mate)))
        assert sorted(status for status, _ in got) == [200, 409]
    go(steps)


def test_nothing_is_kept_when_the_audit_cannot_be_written():
    async def steps(w):
        await w.owner.execute("REVOKE INSERT ON auth_audit_log FROM rag_app")
        assert (await w.call("admin", "POST", CONFLICTS, {"doc_ids": ["CO-1", "SLS-1"]}))[0] == 503
        assert await w.owner.fetchval("SELECT count(*) FROM knowledge_assertion") == 0
    go(steps)


def test_a_company_with_age_sees_the_pair_at_once():
    """등록은 PG 에만 쓰므로 충돌은 그래프에 묻지 않음."""
    class Broken:
        async def step_edges(self, *args, relation_type, **kwargs):
            assert relation_type != "conflictsWith"
            return []

    async def steps(w):
        await w.register("CO-1", "SLS-1")
        bundle = build_pg_search(w.app.state.pool, FakeEmbedder(), Config(database_url="postgresql://unused"), waits=False)
        bundle.engine.graph = FallbackGraphStore(Broken(), bundle.engine.graph)
        w.app.state.engine = bundle.engine
        assert len((await w.call("emp", "GET", "/api/v1/documents/CO-1"))[1]["workflow"]["conflicts"]) == 1
    go(steps)
