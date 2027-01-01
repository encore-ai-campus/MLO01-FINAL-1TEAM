"""부서와 임시 조직(`/admin/v1/departments`), 그리고 부서를 껐을 때 있던 문서."""
import asyncio

from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import DOCUMENTS, uid, world
from readers import default_reader
from test_api_documents_admin import _ctx

from rag_api.knowledge.answers import waiting
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.pg_backend import PgKeywordIndex
from rag_shared.knowledge_tasks import replace_tasks
from rag_shared.policy_settings import DEFAULTS

DEPARTMENTS, TASKS = "/admin/v1/departments", "/admin/v1/review-tasks"


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


def test_a_closed_department_stays_in_the_documents_it_was_in():
    """이미 든 꺼진 부서는 묻지 않고, 새로 더하는 것만 막음. 되돌리기도 같음."""
    async def steps(w):
        for code in ("TF_NEW", "TF_OLD", "TF_OWN"):
            await w.owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES ($1, $1, 'tf')", code)
        await w.publish("BUY-1", allowed=["FIN", "TF_OLD"])
        await w.publish("BUY-2", allowed=["FIN"])
        await w.owner.execute("UPDATE document SET dept_owner = 'TF_OWN' WHERE doc_id = 'BUY-1'")
        await w.owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code LIKE 'TF%'")

        async def change(doc_id, **body):
            return await w.call("admin", "PATCH", f"{DOCUMENTS}/{doc_id}/acl", body)
        status, out = await change("BUY-1", security_level="B", allowed_depts=["FIN", "TF_OLD", "SLS"], dept_owner="TF_OWN")
        assert status == 200 and out["allowed_depts"] == ["FIN", "TF_OLD", "SLS"], out
        added = out["audit_log_id"]
        # 올리기: 이미 든 문서의 새 판은 되고, 새 문서와 새로 더하는 것은 안 됨(워커의 검사. 입구는 test_ingestion)
        await w.owner.execute("UPDATE document SET dept_owner = 'FIN' WHERE doc_id = 'BUY-1'")
        await w.publish("BUY-1", allowed=["FIN", "TF_OLD", "SLS"], body="## 제1조 (목적)\n고친 글.\n")
        job = await w.queue("BUY-3", allowed=["FIN", "TF_OLD"])
        await w.run()
        assert tuple(await w.owner.fetchrow("SELECT outcome, result_code FROM pipeline_job_result WHERE job_id = $1::uuid", job)) == ("failed", "DATA:UNKNOWN_DEPT")
        assert not await w.owner.fetchval("SELECT EXISTS (SELECT FROM document WHERE doc_id = 'BUY-3')")
        await w.owner.execute("UPDATE document SET dept_owner = 'TF_OWN' WHERE doc_id = 'BUY-1'")
        # 용어도 같음
        await concept(w, "TERM", level="B", depts=["FIN", "TF_OLD"])
        path = "/admin/v1/ontology/concepts/TERM"
        assert await w.refused("admin", "PATCH", path, {"allowed_depts": ["FIN", "TF_OLD", "SLS"]}) == (404, "NOT_FOUND")
        assert (await w.call("company_admin", "PATCH", path, {"allowed_depts": ["FIN", "TF_OLD", "SLS"]}))[0] == 200
        assert await w.refused("company_admin", "PATCH", path, {"allowed_depts": ["FIN", "TF_OLD", "TF_NEW"]}) == (422, "allowed_depts")
        assert await w.refused("company_admin", "PATCH", path, {"dept_owner": "TF_OLD"}) == (422, "dept_owner")
        for body in ({"security_level": "B", "allowed_depts": ["FIN", "TF_OLD", "TF_NEW"]}, {"dept_owner": "TF_OLD"}):
            assert (await change("BUY-1", **body))[0] == 422, body
        assert (await change("BUY-2", security_level="B", allowed_depts=["FIN", "TF_OLD"]))[0] == 422
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/BUY-1/acl/rollback", {"log_id": added})
        assert status == 200 and out["allowed_depts"] == ["FIN", "TF_OLD"], out
        # 뺀 뒤에는 새로 더하는 것
        status, out = await change("BUY-1", security_level="B", allowed_depts=["FIN"])
        assert await w.refused("admin", "POST", f"{DOCUMENTS}/BUY-1/acl/rollback", {"log_id": out["audit_log_id"]}) == (409, "ROLLBACK_INVALID")
    go(steps)


async def add(w, dept_code="TF_AI_SEC", actor="admin", **body) -> dict:
    status, out = await w.call(actor, "POST", DEPARTMENTS, {"dept_code": dept_code, "default_name": "AI 보안 TF", **body})
    assert status == 201, out
    return out


async def recommended(w, status="pending") -> list[tuple]:
    return [tuple(r) for r in await w.owner.fetch("SELECT target_id, target_dept_owner, reason FROM review_task WHERE task_type = 'dept_recommend' AND target_type = 'document_dept' AND status = $1"
                                                  " ORDER BY target_id", status)]


async def concept(w, concept_id, *docs, level="C", depts=("ALL_EMP",)) -> None:
    await w.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, term_type, security_level, allowed_depts, related_doc_ids, status)"
                          " VALUES ($1, $1, '', 'jargon', $2, $3, $4, 'approved')", concept_id, level, list(depts), list(docs))


def test_a_department_is_made_changed_and_turned_off():
    async def steps(w):
        await concept(w, "ZERO-TRUST")
        out = await add(w, ad_group_name="grp-ai-sec", mission_profile="  생성형 인공지능의 보안을 점검함\n두 번째 줄 ", focus_concept_ids=["ZERO-TRUST", "ZERO-TRUST"])
        assert out | {"trace_id": 0} == {
            "dept_code": "TF_AI_SEC", "dept_name": "AI 보안 TF", "default_name": "AI 보안 TF", "pack_labels": {}, "layer_group": "tf", "ad_group_name": "grp-ai-sec",
            "mission_profile": "생성형 인공지능의 보안을 점검함\n두 번째 줄", "focus_concept_ids": ["ZERO-TRUST"], "is_active": True, "people": 0, "owned_documents": 0, "warnings": [], "trace_id": 0}
        assert await w.refused("admin", "POST", DEPARTMENTS, {"dept_code": "TF_AI_SEC", "default_name": "또"}) == (409, "DEPT_EXISTS")
        # 재시작 없이 열람 부서 · 계정 배정에 고를 수 있음
        await w.publish("SEC-1", allowed=["FIN", "TF_AI_SEC"])
        await w.publish("SEC-2", allowed=["FIN"])
        await w.owner.execute("UPDATE document SET dept_owner = 'TF_AI_SEC' WHERE doc_id = 'SEC-1'")
        await w.owner.execute("UPDATE user_account SET dept_code = 'TF_AI_SEC' WHERE login_id = 'k-emp'")
        await w.owner.execute("UPDATE user_account SET extra_depts = '{TF_AI_SEC}', status = 'inactive' WHERE login_id = 'k-cx'")
        await w.owner.execute("UPDATE user_account SET extra_depts = '{TF_AI_SEC}' WHERE login_id = 'k-both'")
        # 활성 팩의 이름표가 있으면 그것이 보임
        path = f"{DEPARTMENTS}/TF_AI_SEC"
        status, out = await w.call("company_admin", "PATCH", path, {"pack_labels": {"it_service": "보안 TF", "ecommerce": "몰 보안"}, "default_name": "AI 보안 특별팀"})
        assert status == 200 and (out["dept_name"], out["default_name"], out["people"], out["owned_documents"]) == ("보안 TF", "AI 보안 특별팀", 2, 1), out
        status, out = await w.call("admin", "PATCH", path, {"is_active": False, "default_name": "AI 보안 특별팀"})
        assert status == 200 and (out["is_active"], out["people"], out["owned_documents"]) == (False, 2, 0)
        assert (await w.call("admin", "PATCH", path, {"is_active": False}))[0] == 200  # 바뀐 것이 없음
        assert (await w.call("admin", "PATCH", f"{DOCUMENTS}/SEC-2/acl", {"security_level": "B", "allowed_depts": ["FIN", "TF_AI_SEC"]}))[0] == 422
        listed = {d["dept_code"]: d for d in (await w.call("admin", "GET", DEPARTMENTS))[1]["departments"]}
        assert listed["TF_AI_SEC"]["is_active"] is False and "COMMON" in listed
        made, named, closed = await w.audits("dept_update")
        assert (made["op"], made["before"], made["after"]["ad_group_name"], made["dept_code"]) == ("create", None, "grp-ai-sec", "TF_AI_SEC")
        assert named["before"] == {"default_name": "AI 보안 TF", "pack_labels": {}} and named["after"]["pack_labels"] == {"it_service": "보안 TF", "ecommerce": "몰 보안"}
        assert (closed["op"], closed["before"], closed["after"]) == ("update", {"is_active": True}, {"is_active": False})
        status, out = await w.call("admin", "PATCH", path, {"mission_profile": None, "ad_group_name": None, "focus_concept_ids": []})
        assert status == 200 and (out["mission_profile"], out["ad_group_name"], out["focus_concept_ids"]) == (None, None, [])
    go(steps)


def test_refused_departments():
    async def steps(w):
        for code in ("tf_new", "1TF", "TF-NEW", "가", "T" * 33, "TF\n"):
            assert (await w.call("admin", "POST", DEPARTMENTS, {"dept_code": code, "default_name": "이름"}))[0] == 422, code
        for code in ("PUBLIC", "ALL_EMP"):
            assert await w.refused("admin", "POST", DEPARTMENTS, {"dept_code": code, "default_name": "이름"}) == (422, "dept_code")
        for body in ({"default_name": " "}, {"default_name": "두\n줄"}, {"default_name": "가" * 65}, {"mission_profile": "가" * 2001}, {"focus_concept_ids": ["X"] * 31}, {"layer_group": "x"}):
            assert (await w.call("admin", "POST", DEPARTMENTS, {"dept_code": "TF_X", "default_name": "이름", **body}))[0] == 422, body
        await concept(w, "HR-ONLY", level="B", depts=["HR"])
        for ids in (["NONE"], ["HR-ONLY"]):
            w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["manage_departments"])))
            assert await w.refused("fin", "POST", DEPARTMENTS, {"dept_code": "TF_X", "default_name": "이름", "focus_concept_ids": ids}) == (422, "focus_concept_ids")
        # 볼 수 없는 핵심 용어는 안 보이고, 고쳐도 남음
        await add(w, "TF_X", "hr", focus_concept_ids=["HR-ONLY"])
        await concept(w, "OPEN")
        status, out = await w.call("fin", "PATCH", f"{DEPARTMENTS}/TF_X", {"focus_concept_ids": ["OPEN"]})
        assert status == 200 and out["focus_concept_ids"] == ["OPEN"]
        assert await w.owner.fetchval("SELECT focus_concept_ids FROM department WHERE dept_code = 'TF_X'") == ["HR-ONLY", "OPEN"]
        w.set()
        assert await w.refused("admin", "PATCH", f"{DEPARTMENTS}/COMMON", {"is_active": False}) == (409, "COMMON_DEPT")
        # 이관하다 보류한 문서를 두는 부서를 끄면 이관이 멈춤: 설정에서 다른 부서로 바꾼 뒤에
        held = DEFAULTS["auto_classify"].model_copy(update={"hold_dept": "TF_X"})
        await w.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('auto_classify', $1::jsonb)"
                              " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", held.model_dump_json())
        w.set(auto_classify=held)
        assert await w.refused("admin", "PATCH", f"{DEPARTMENTS}/TF_X", {"is_active": False}) == (409, "HOLD_DEPT")
        assert (await w.call("admin", "PATCH", f"{DEPARTMENTS}/TF_X", {"default_name": "보류함"}))[0] == 200
        await w.owner.execute("DELETE FROM system_setting WHERE setting_key = 'auto_classify'")
        w.set()
        assert await w.refused("admin", "PATCH", f"{DEPARTMENTS}/NONE", {"is_active": False}) == (404, "NOT_FOUND")
        for body in ({"default_name": None}, {"is_active": None}, {"focus_concept_ids": None}, {"pack_labels": {"other": "이름"}}, {"dept_code": "TF_Y"}):
            assert (await w.call("admin", "PATCH", f"{DEPARTMENTS}/TF_X", body))[0] == 422, body
        card = "카드 4111-1111-1111-1111"
        for field, body in (("mission_profile", {"mission_profile": card}), ("default_name", {"default_name": card}), ("pack_labels", {"pack_labels": {"it_service": card}})):
            assert await w.refused("admin", "PATCH", f"{DEPARTMENTS}/TF_X", body) == (400, field)
        for actor in ("fin", "emp"):
            assert await w.refused(actor, "GET", DEPARTMENTS) == (403, "ROLE_REQUIRED")
    go(steps)


def test_the_count_of_documents_shows_only_what_the_viewer_may_see():
    async def steps(w):
        await w.publish("HR-1", dept="HR", allowed=["HR"])
        await w.publish("HR-2", dept="HR")
        await w.publish("HR-3", dept="HR", allowed=["HR"])
        await w.access("HR-3", "A", "HR")
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["manage_departments"]), ("ADMIN", "all", ["manage_departments"])))
        counts = {actor: {d["dept_code"]: d["owned_documents"] for d in (await w.call(actor, "GET", DEPARTMENTS))[1]["departments"]}["HR"] for actor in ("company_admin", "admin", "hr", "fin")}
        assert counts == {"company_admin": 3, "admin": 1, "hr": 3, "fin": 1}
    go(steps)


SECURITY = "## 제1조 (접근 통제)\n생성형 인공지능 도구의 접근 통제와 취약점 점검을 정한다.\n"


def test_who_sees_a_recommendation_and_which_terms():
    """소관 부서장과 관리자만. 만든 사람에게는 수도 알리지 않음. 볼 수 없는 용어는 빠짐."""
    async def steps(w):
        for doc_id, allowed in (("SEC-B", ["CX"]), ("SEC-C", ["ALL_EMP"]), ("SEC-A", ["CX"]), ("SEC-D", ["CX"])):
            await w.publish(doc_id, dept="CX", allowed=allowed, body=SECURITY)
        await w.access("SEC-A", "A", "CX")
        await concept(w, "HR-ONLY", "SEC-B", "SEC-C", "SEC-A", level="B", depts=["HR"])
        await concept(w, "OPEN", "SEC-B", "SEC-D")
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "own_dept", ["review_knowledge"]), ("ADMIN", "all", ["manage_departments", "review_knowledge"]),
                                                ("EMPLOYEE", "all", ["manage_departments"])))
        out = await add(w, actor="company_admin", focus_concept_ids=["HR-ONLY", "OPEN"])
        assert await recommended(w) == [("SEC-B TF_AI_SEC", "CX", "focus"), ("SEC-D TF_AI_SEC", "CX", "focus")] and "SEC-" not in str(out) and out["warnings"] == []
        ids = dict(await w.owner.fetch("SELECT payload_json -> 'docs' ->> 0, task_id::text FROM review_task WHERE status = 'pending'"))
        task = f"{TASKS}/{ids['SEC-B']}"
        status, out = await w.call("cx", "GET", task)
        assert status == 200 and out | {"task_id": 0, "created_at": 0, "trace_id": 0} == {
            "task_id": 0, "kind": "dept_recommend", "status": "pending", "reason": "focus", "doc_id": "SEC-B", "title": "SEC-B 규정", "dept_owner": "CX", "dept_name": out["dept_name"], "created_at": 0,
            "recommendation": {"dept_code": "TF_AI_SEC", "dept_name": "TF_AI_SEC", "concepts": [{"concept_id": "OPEN", "canonical_term": "OPEN"}]}, "law_change": None, "trace_id": 0}
        assert out["created_at"].endswith("+09:00")
        assert [c["concept_id"] for c in (await w.call("company_admin", "GET", task))[1]["recommendation"]["concepts"]] == ["HR-ONLY", "OPEN"]
        assert await w.refused("admin", "GET", task) == (404, "NOT_FOUND")
        # 맞은 용어를 하나도 볼 수 없으면 용어로 맞았다는 것도 안 나옴
        await concept(w, "HR-TWO", "SEC-E", level="B", depts=["HR"])
        await w.publish("SEC-E", dept="CX", allowed=["CX"], body="## 제1조 (목적)\n다른 글.\n")
        assert (await w.call("company_admin", "PATCH", f"{DEPARTMENTS}/TF_AI_SEC", {"focus_concept_ids": ["HR-ONLY", "OPEN", "HR-TWO"]}))[0] == 200
        only = await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_id = 'SEC-E TF_AI_SEC' AND status = 'pending'")
        for actor, reason, terms in (("cx", "mission", []), ("company_admin", "focus", ["HR-TWO"])):
            seen = (await w.call(actor, "GET", f"{TASKS}/{only}"))[1]
            assert (seen["reason"], [c["concept_id"] for c in seen["recommendation"]["concepts"]]) == (reason, terms), actor
        for actor in ("admin", "hr", "fin", "sls"):
            for ask in (("GET", task), ("POST", task + "/decision", {"decision": "reject"})):
                assert await w.refused(actor, *ask) == (404, "NOT_FOUND"), actor
        assert await w.refused("emp", "GET", task) == (403, "ROLE_REQUIRED")
        async with w.app.state.pool.acquire() as conn:
            seen = {name: sorted(t["doc_id"] for t in await waiting(conn, default_reader(_ctx(uid(name), "DEPT_MANAGER", dept)), (dept,), "dept_recommend")) for name, dept in (("cx", "CX"), ("hr", "HR"))}
        assert seen == {"cx": ["SEC-B", "SEC-D", "SEC-E"], "hr": []}
        # A급이 되면 없음
        await w.access("SEC-B", "A", "CX")
        for actor in ("cx", "admin", "company_admin"):
            assert await w.refused(actor, "POST", task + "/decision", {"decision": "approve"}) == (404, "NOT_FOUND")
    go(steps)


def test_the_mission_finds_documents_after_the_focus_terms_and_within_the_limit():
    async def steps(w):
        for n in range(3):
            await w.publish(f"SEC-{n}", dept="CX", allowed=["CX"], body=SECURITY)
        await w.publish("FOOD-1", dept="CX", allowed=["CX"], body="## 제1조 (식대)\n점심 식대 한도를 정한다.\n")
        await w.publish("FOCUS-1", dept="CX", allowed=["CX"], body="## 제1조 (휴가)\n연차 휴가를 정한다.\n")
        await concept(w, "OPEN", "FOCUS-1")
        await add(w, mission_profile="인공지능 도구의 취약점 점검", focus_concept_ids=["OPEN"])
        assert await recommended(w) == [("FOCUS-1 TF_AI_SEC", "CX", "focus"), *((f"SEC-{n} TF_AI_SEC", "CX", "mission") for n in range(3))]
        w.set(ontology_policy=DEFAULTS["ontology_policy"].model_copy(update={"recommend_documents_max": 2}))
        path = f"{DEPARTMENTS}/TF_AI_SEC"
        assert (await w.call("admin", "PATCH", path, {"mission_profile": "인공지능 도구 점검"}))[0] == 200
        kept = await recommended(w)
        assert len(kept) == 2 and kept[0][0] == "FOCUS-1 TF_AI_SEC"
        w.set(ontology_policy=DEFAULTS["ontology_policy"].model_copy(update={"recommend_documents_max": 0}))
        assert (await w.call("admin", "PATCH", path, {"mission_profile": "취약점"}))[0] == 200 and await recommended(w) == []
        w.set()
        assert (await w.call("admin", "PATCH", path, {"mission_profile": "점심 식대", "focus_concept_ids": []}))[0] == 200
        assert [target for target, *_ in await recommended(w)] == ["FOOD-1 TF_AI_SEC"]
        await w.access("FOOD-1", "B", "CX", "TF_AI_SEC")  # 이미 열린 문서
        assert (await w.call("admin", "PATCH", path, {"mission_profile": "점심 식대 한도"}))[0] == 200 and await recommended(w) == []
        await w.access("FOOD-1", "B", "CX")
        assert (await w.call("admin", "PATCH", path, {"mission_profile": "점심 식대"}))[0] == 200 and len(await recommended(w)) == 1
        assert (await w.call("admin", "PATCH", path, {"is_active": False}))[0] == 200 and await recommended(w) == []
        assert (await w.call("admin", "PATCH", path, {"is_active": True}))[0] == 200 and len(await recommended(w)) == 1
    go(steps)


def test_a_common_word_is_not_enough_to_recommend():
    """상관없는 목적이면 0건: 흔한 낱말만 같은 문서는 뺌. 하한은 회사가 정함(1 이면 모든 낱말)."""
    async def steps(w):
        for n, about in enumerate(("출장 여비", "연차 휴가", "법인 카드", "회의실 예약")):
            await w.publish(f"CX-{n}", dept="CX", allowed=["CX"], body=f"## 제1조 (운영)\n{about} 운영 방안을 정한다.\n")
        await term_stats.refresh(PgKeywordIndex(w.app.state.pool))
        await add(w, mission_profile="사내 어린이집 설립과 운영 방안")
        assert await recommended(w) == []

        async def found(mission, **policy) -> list[str]:
            w.set(ontology_policy=DEFAULTS["ontology_policy"].model_copy(update=policy))
            assert (await w.call("admin", "PATCH", f"{DEPARTMENTS}/TF_AI_SEC", {"mission_profile": mission}))[0] == 200
            return [target.split()[0] for target, *_ in await recommended(w)]
        assert await found("법인 카드 운영 방안 점검") == ["CX-2"]
        assert await found("법인 카드 운영 방안 점검표", recommend_overlap_min=1.0) == []
        assert await found("법인 카드 운영", recommend_overlap_min=1.0) == ["CX-2"]
        assert sorted(await found("어린이집 운영 방안", recommend_overlap_min=0.01)) == ["CX-0", "CX-1", "CX-2", "CX-3"]
    go(steps)


def test_answers_to_a_recommendation():
    async def steps(w):
        for doc_id in ("SEC-1", "SEC-2", "SEC-3"):
            await w.publish(doc_id, dept="CX", allowed=["CX"], body=SECURITY)
        await concept(w, "OPEN", "SEC-1", "SEC-2", "SEC-3")
        await add(w, focus_concept_ids=["OPEN"])
        ids = dict(await w.owner.fetch("SELECT payload_json -> 'docs' ->> 0, task_id::text FROM review_task WHERE status = 'pending'"))

        async def answer(actor, doc_id, decision, **body):
            return await w.call(actor, "POST", f"{TASKS}/{ids[doc_id]}/decision", {"decision": decision, **body})
        status, out = await answer("cx", "SEC-1", "approve")  # 열람 값을 바꿀 수 있는 사람이 아님
        assert (status, out["error"]["code"]) == (403, "ROLE_REQUIRED") and len(await recommended(w)) == 3
        status, out = await answer("cx", "SEC-1", "reject", note="우리만 씀")
        assert status == 200 and (out["status"], out["audit_log_id"]) == ("rejected", None)
        assert tuple(await w.owner.fetchrow("SELECT decided_by, decision_note FROM review_task WHERE task_id = $1::uuid", ids["SEC-1"])) == (uid("cx"), "우리만 씀")
        assert await w.refused("admin", "POST", f"{TASKS}/{ids['SEC-2']}/decision", {"decision": "approve"}) == (404, "NOT_FOUND")
        status, out = await answer("company_admin", "SEC-2", "approve", note="TF 가 함께 씀")
        assert status == 200 and out["status"] == "approved", out
        [log] = await w.audits("doc_acl_update")
        assert log | {"trace_id": 0} == {"action": "doc_acl_update", "actor": uid("company_admin"), "doc_id": "SEC-2", "task_id": ids["SEC-2"], "before": {"allowed_depts": ["CX"]},
                                         "after": {"allowed_depts": ["CX", "TF_AI_SEC"]}, "reason": "TF 가 함께 씀", "trace_id": 0}
        assert await w.owner.fetchval("SELECT decision_note FROM review_task WHERE task_id = $1::uuid", ids["SEC-2"]) is None  # 까닭은 감사 한 줄에
        for actor, decision in (("company_admin", "approve"), ("cx", "reject")):
            assert (await answer(actor, "SEC-2", decision))[1]["error"]["detail"]["reason"] == "TASK_DECIDED"
        status, back = await w.call("company_admin", "POST", f"{DOCUMENTS}/SEC-2/acl/rollback", {"log_id": out["audit_log_id"]})
        assert status == 200 and back["allowed_depts"] == ["CX"]
        # 답한 것은 목적을 다시 저장해도 안 뜸
        assert (await w.call("admin", "PATCH", f"{DEPARTMENTS}/TF_AI_SEC", {"mission_profile": "인공지능 접근 통제"}))[0] == 200
        assert [target for target, *_ in await recommended(w)] == ["SEC-3 TF_AI_SEC"]
        # 그새 손으로 열렸으면 바꾸지 않고 닫힘
        await w.access("SEC-3", "C")
        ids["SEC-3"] = await w.owner.fetchval("SELECT task_id::text FROM review_task WHERE status = 'pending'")
        status, out = await answer("admin", "SEC-3", "approve")
        assert status == 200 and out["audit_log_id"] is None and await w.owner.fetchval("SELECT allowed_depts FROM document WHERE doc_id = 'SEC-3'") == ["ALL_EMP"]
        for body in ({"decision": "hold"}, {}):
            assert (await w.call("admin", "POST", f"{TASKS}/{ids['SEC-3']}/decision", body))[0] == 422
    go(steps)


def test_two_people_at_once_and_a_failed_audit():
    async def steps(w):
        await w.publish("SEC-1", dept="CX", allowed=["CX"], body=SECURITY)
        await concept(w, "OPEN", "SEC-1")
        body = {"dept_code": "TF_AI_SEC", "default_name": "TF", "focus_concept_ids": ["OPEN"]}
        await w.owner.execute("REVOKE INSERT ON auth_audit_log FROM rag_app")
        assert (await w.call("admin", "POST", DEPARTMENTS, body))[0] == 503 and await recommended(w) == []
        assert not await w.owner.fetchval("SELECT EXISTS (SELECT FROM department WHERE dept_code = 'TF_AI_SEC')")
        await w.owner.execute("GRANT INSERT ON auth_audit_log TO rag_app")
        got = await asyncio.gather(*(w.call(actor, "POST", DEPARTMENTS, body) for actor in ("admin", "company_admin")))
        assert sorted(status for status, _ in got) == [201, 409]
        got = await asyncio.gather(*(w.call(actor, "PATCH", f"{DEPARTMENTS}/TF_AI_SEC", {"mission_profile": f"접근 통제 {actor}"}) for actor in ("admin", "company_admin")))
        assert [status for status, _ in got] == [200, 200] and len(await recommended(w)) == 1
        task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE status = 'pending'")
        from view_rules import rule, settings
        from rag_shared.policy_settings import parse_setting
        w.set(document_view_permissions=parse_setting("document_view_permissions", settings(rule("all", ["ADMIN"]))))
        got = await asyncio.gather(*(w.call(actor, "POST", f"{TASKS}/{task}/decision", {"decision": "approve"}) for actor in ("admin", "company_admin")))
        assert sorted(status for status, _ in got) == [200, 409] and len(await w.audits("doc_acl_update")) == 1
    go(steps)


def test_an_answer_given_while_the_tasks_are_made_again_stays_answered():
    """찾은 뒤 넣기 전에 부서장이 답함: 넣는 쪽이 기다렸다가 그 답을 봄."""
    async def steps(w):
        await w.publish("SEC-1", dept="CX", allowed=["CX"], body=SECURITY)
        await concept(w, "OPEN", "SEC-1")
        await add(w, focus_concept_ids=["OPEN"])
        async with w.app.state.pool.acquire() as answering, w.app.state.pool.acquire() as making:
            async with making.transaction():
                rows = [("SEC-1 TF_AI_SEC", "CX", "focus", {"docs": ["SEC-1"], "versions": {}, "dept": "TF_AI_SEC", "concepts": ["OPEN"]})]
                tx = answering.transaction()
                await tx.start()
                await answering.execute("UPDATE review_task SET status = 'rejected', decided_by = $1, decided_at = now() WHERE status = 'pending'", uid("cx"))
                again = asyncio.create_task(replace_tasks(making, "document_dept", rows, dept="TF_AI_SEC"))
                await asyncio.sleep(0.3)
                assert not again.done()
                await tx.commit()
                await again
        assert await recommended(w) == [] and len(await recommended(w, "rejected")) == 1
    go(steps)


def test_a_conflict_is_answered_on_its_own_screen():
    async def steps(w):
        await w.publish("BUY-1")
        await w.publish("EXIT-1", dept="HR")
        await w.register("BUY-1", "EXIT-1")
        await w.publish("BUY-1", body="## 제1조 (목적)\n고친 글.\n")
        task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_type = 'conflict_pair'")
        for ask in (("GET", f"{TASKS}/{task}"), ("POST", f"{TASKS}/{task}/decision", {"decision": "approve"})):
            assert await w.refused("admin", *ask) == (409, "OTHER_SCREEN")
            assert await w.refused("sls", *ask) == (404, "NOT_FOUND")
        assert await w.refused("admin", "GET", f"{TASKS}/{uid('none')}") == (404, "NOT_FOUND")
    go(steps)


def test_concurrent_department_deactivation_and_hold_dept_save_never_deadlock_or_leave_inactive_hold_dept(monkeypatch):
    """부서 비활성화와 auto_classify.hold_dept 저장이 동시에 와도 교착·불일치가 없어야 한다(최초 저장 포함)."""
    from integration_common import apply_increment
    from test_api_policy_settings import POLICIES_URL
    from test_api_request_limits import ADMIN, running

    base = DEFAULTS["auto_classify"].model_dump(mode="json")

    async def run():
        async with running(monkeypatch) as (owner, _app, client, _):
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            for idx, (dept, expected_ver) in enumerate((("INBOX_ZERO", 0), ("INBOX_NEXT", 1))):
                await owner.execute(
                    "INSERT INTO department (dept_code, default_name, layer_group) VALUES ($1, $1, 'common')",
                    dept,
                )
                if idx == 1:
                    await owner.execute(
                        "INSERT INTO department (dept_code, default_name, layer_group) VALUES ('INBOX_SEED', 'INBOX_SEED', 'common')"
                    )
                    r0 = await client.put(
                        f"{POLICIES_URL}/auto_classify",
                        headers=ADMIN,
                        json={"version": 0, "value": base | {"hold_dept": "INBOX_SEED"}, "reason": "초기 저장"},
                    )
                    assert r0.status_code == 200, r0.text

                async def deactivate():
                    return await client.patch(f"{DEPARTMENTS}/{dept}", headers=ADMIN, json={"is_active": False})

                async def set_hold():
                    return await client.put(
                        f"{POLICIES_URL}/auto_classify",
                        headers=ADMIN,
                        json={"version": expected_ver, "value": base | {"hold_dept": dept}, "reason": "보류함 지정"},
                    )

                r_dept, r_pol = await asyncio.gather(deactivate(), set_hold())
                assert (r_dept.status_code, r_pol.status_code) in ((200, 422), (409, 200)), (
                    dept, r_dept.status_code, r_dept.text, r_pol.status_code, r_pol.text,
                )
                is_active = await owner.fetchval("SELECT is_active FROM department WHERE dept_code = $1", dept)
                saved_hold = await owner.fetchval(
                    "SELECT setting_value ->> 'hold_dept' FROM system_setting WHERE setting_key = 'auto_classify'"
                )
                if r_pol.status_code == 200:
                    assert is_active is True and saved_hold == dept
                else:
                    assert is_active is False and saved_hold != dept
                await owner.execute("DELETE FROM system_setting WHERE setting_key = 'auto_classify'")

    asyncio.run(run())
