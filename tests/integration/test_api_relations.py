"""지식 관계의 목록 · 거두기 · 되살리기(`/admin/v1/ontology/relations`). 새 판과 되돌리기는 진짜 워커로."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import pytest
from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import DOCUMENTS, RELATIONS, uid, world

from rag_pipeline.pack_knowledge import _leave_other_document

LINKED = "step_next: [EXIT-1]\n"


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


async def _only(w, actor="admin", **params) -> dict:
    status, out = await w.call(actor, "GET", RELATIONS, **params)
    assert status == 200 and len(out["relations"]) == 1, out
    return out["relations"][0]


def test_a_revoked_relation_stays_away_in_every_later_version_until_it_is_restored():
    """새 판을 두 번 올림: 거둔 사람을 옮기지 않으면 두 번째 판에서 되살아남."""
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        first = await w.publish("BUY-1", extra=LINKED)
        relation = await _only(w, doc_id="BUY-1")
        assert relation | {"assertion_id": 0} == {
            "assertion_id": 0, "relation_type": "precedes", "subject": {"doc_id": "BUY-1", "title": "BUY-1 규정", "restricted": False},
            "object": {"doc_id": "EXIT-1", "title": "EXIT-1 규정", "restricted": False}, "source_doc_id": "BUY-1", "source_type": "rule", "clause": None, "object_reference_code": None, "status": "approved", "is_active": True}
        path = f"{RELATIONS}/{relation['assertion_id']}"
        assert (await w.refused("admin", "POST", path + "/restore")) == (409, "RELATION_NOT_REVOKED")
        status, out = await w.call("admin", "POST", path + "/revoke", {"reason": "머리말이 틀림"})
        assert status == 200 and (out["status"], out["is_active"]) == ("revoked", False), out
        assert (await w.refused("admin", "POST", path + "/revoke", {"reason": "또"})) == (409, "RELATION_REVOKED")
        for n in (2, 3):
            await w.publish("BUY-1", body=f"## 제1조 (목적)\n고친 글 {n}.\n")
            assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "revoked", False)], n
        current = await w.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'BUY-1'")
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/BUY-1/rollback", {"current_version_id": str(current)})
        assert status == 202, out
        await w.run()  # 되돌리기도 관계를 다시 넣음: 그 판에는 처음 게시한 때의 줄도 남아 있음
        assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "revoked", False)] * 2
        assert (await w.refused("admin", "POST", path + "/restore")) == (409, "RELATION_NOT_CURRENT") and first != str(current)
        assert (await w.call("admin", "GET", RELATIONS))[1]["relations"] == []

        gone = await _only(w, status="revoked")
        status, out = await w.call("admin", "POST", f"{RELATIONS}/{gone['assertion_id']}/restore", {"reason": "맞았음"})
        assert out["note"] is None  # 그래프 저장소를 안 쓰는 서버에서는 바로 나옴
        assert status == 200 and out["is_active"], out
        await w.publish("BUY-1", body="## 제1조 (목적)\n고친 글 4.\n")
        assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "approved", True)]
        revoke, restore = await w.audits("review_revoke", "relation_update")
        assert revoke | {"trace_id": 0} == {
            "action": "review_revoke", "actor": uid("admin"), "target_type": "knowledge_assertion", "target_id": relation["assertion_id"], "relation_type": "precedes", "doc_id": "BUY-1",
            "other_doc_id": "EXIT-1", "before": {"status": "approved"}, "after": {"status": "revoked"}, "reason": "머리말이 틀림", "trace_id": 0}
        assert (restore["op"], restore["target_id"], restore["after"]) == ("restore", gone["assertion_id"], {"status": "approved"})
    go(steps)


def test_the_restore_note_is_only_for_relations_kept_in_the_graph_store():
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        await w.publish("BUY-1", extra=LINKED)
        w.app.state.cfg = replace(w.app.state.cfg, graph_backend="age")
        paths = {r["relation_type"]: f"{RELATIONS}/{r['assertion_id']}" for r in (await w.call("admin", "GET", RELATIONS))[1]["relations"]}
        paths["conflictsWith"] = f"{RELATIONS}/{await w.register('BUY-1', 'EXIT-1')}"
        notes = {}
        for kind, path in paths.items():
            status, out = await w.call("admin", "POST", path + "/revoke", {"reason": "확인"})
            assert (status, out["note"]) == (200, None)
            notes[kind] = (await w.call("admin", "POST", path + "/restore"))[1]["note"]
        assert notes["conflictsWith"] is None and "다음 새벽" in notes["precedes"]
    go(steps)


def test_a_relation_a_pack_turned_off_comes_back_with_the_company_version():
    """팩 설치가 끈 줄에는 거둔 사람이 없음. 사람이 거뒀다가 되살린 줄이어도."""
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        version = await w.publish("BUY-1", extra=LINKED)
        path = f"{RELATIONS}/{(await _only(w))['assertion_id']}"
        for step in ("revoke", "restore"):
            assert (await w.call("admin", "POST", f"{path}/{step}", {"reason": "확인"}))[0] == 200
        async with w.pipe.acquire() as conn:
            await _leave_other_document(SimpleNamespace(conn=conn, state={}, pack=SimpleNamespace(docs=[SimpleNamespace(version_id=UUID(version))])), SimpleNamespace(doc_id="EXIT-1"))
        assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "revoked", False)]
        await w.publish("BUY-1", body="## 제1조 (목적)\n회사의 글.\n")
        assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "approved", True)]
    go(steps)


def test_what_is_hidden_and_who_may_enter():
    async def steps(w):
        await w.publish("EXIT-1", dept="HR", allowed=["HR"])  # B급
        await w.publish("BUY-1", extra=LINKED)
        assert (await w.call("admin", "GET", RELATIONS))[1]["relations"] == []  # 기본 ADMIN(COMMON) 은 타 부서 B급 관계를 보지 않음
        assert (await _only(w, "company_admin"))["object"]["restricted"] is False
        for actor in ("fin", "emp"):
            assert (await w.refused(actor, "GET", RELATIONS)) == (403, "ROLE_REQUIRED")
        # 사전 편집을 받은 부서장: 볼 수 없는 문서의 줄은 줄째로 없음
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary"]), ("ADMIN", "all", ["edit_dictionary"])))
        assert (await w.call("fin", "GET", RELATIONS))[1]["relations"] == [] and (await _only(w, "hr"))["object"]["title"] == "EXIT-1 규정"
        aid = (await _only(w, "company_admin"))["assertion_id"]
        assert (await w.refused("fin", "POST", f"{RELATIONS}/{aid}/revoke", {"reason": "x"})) == (404, "NOT_FOUND")
        assert (await w.refused("admin", "POST", f"{RELATIONS}/{aid}/revoke", {"reason": "x"})) == (404, "NOT_FOUND")
        # 회사가 시스템 관리자의 보기를 전 부서로 열면 보임
        from view_rules import rule, settings
        from rag_shared.policy_settings import parse_setting
        w.set(document_view_permissions=parse_setting("document_view_permissions", settings(rule("all", ["ADMIN"]))))
        assert (await _only(w))["object"] == {"doc_id": "EXIT-1", "title": "EXIT-1 규정", "restricted": False}
        await w.access("EXIT-1", "A", "HR")
        assert (await w.refused("admin", "POST", f"{RELATIONS}/{aid}/revoke", {"reason": "x"})) == (404, "NOT_FOUND")
        assert ("admin", "EXIT-1", "grade_a_denied") in (denied := await w.denied()) and "BUY-1" not in {doc for _, doc, _ in denied}
        w.set()
        assert (await w.call("admin", "GET", RELATIONS))[1]["relations"] == []
        assert (await w.refused("admin", "POST", f"{RELATIONS}/{aid}/revoke", {"reason": "x"})) == (404, "NOT_FOUND")
        # 개인정보가 든 사유
        await w.access("EXIT-1", "C")
        assert (await w.refused("admin", "POST", f"{RELATIONS}/{aid}/revoke", {"reason": "카드 4111-1111-1111-1111"})) == (400, "VALIDATION_FAILED")
    go(steps)


def test_a_relation_of_a_grade_a_document_is_not_restored():
    """A급 문서를 보는 전사 관리자도: 되살려도 답변에 쓰지 못하고, 내려온 뒤에 저절로 켜지지 않게 함."""
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        await w.publish("BUY-1", extra=LINKED)
        path = f"{RELATIONS}/{(await _only(w))['assertion_id']}"
        assert (await w.call("company_admin", "POST", path + "/revoke", {"reason": "틀림"}))[0] == 200
        await w.access("EXIT-1", "A", "HR")
        assert await w.refused("company_admin", "POST", path + "/restore") == (409, "SOURCE_UNAVAILABLE")
    go(steps)


def test_two_people_at_once_and_a_failed_audit():
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        await w.publish("BUY-1", extra=LINKED)
        path = f"{RELATIONS}/{(await _only(w))['assertion_id']}/revoke"
        await w.owner.execute("REVOKE INSERT ON auth_audit_log FROM rag_app")
        assert (await w.call("admin", "POST", path, {"reason": "감사 없음"}))[0] == 503 and await w.rows("BUY-1") == [("precedes", "EXIT-1", "approved", True)]
        await w.owner.execute("GRANT INSERT ON auth_audit_log TO rag_app")
        got = await asyncio.gather(*(w.call(actor, "POST", path, {"reason": "동시"}) for actor in ("admin", "company_admin")))
        assert sorted(status for status, _ in got) == [200, 409] and len(await w.audits("review_revoke")) == 1
    go(steps)


def test_publishing_waits_for_the_revoke():
    """거두는 트랜잭션이 끝나기 전에 게시가 줄을 넣으면 거둔 것을 모르고 켜진 채로 넣음."""
    async def steps(w):
        await w.publish("EXIT-1", dept="HR")
        await w.publish("BUY-1", extra=LINKED)
        aid = (await _only(w))["assertion_id"]
        app = await asyncpg.connect(w.app.state.pool._connect_args[0])
        try:
            tx = app.transaction()
            await tx.start()
            await app.execute("SELECT FROM document WHERE doc_id = 'BUY-1' FOR SHARE")  # 거두기가 문서를 잡은 상태
            await w.queue("BUY-1", body="## 제1조 (목적)\n새 글.\n")
            publishing = asyncio.create_task(w.run())
            await asyncio.sleep(0.5)
            assert not publishing.done()
            await app.execute("UPDATE knowledge_assertion SET status = 'revoked', is_active = FALSE, approved_by = $2, approved_at = now() WHERE assertion_id = $1::uuid", aid, uid("admin"))
            await tx.commit()
            await publishing
        finally:
            await app.close()
        assert await w.rows("BUY-1") == [("precedes", "EXIT-1", "revoked", False)]
    go(steps)


@pytest.mark.parametrize("path", ["", "/00000000-0000-4000-8000-000000000001/revoke"])
def test_unknown_things_are_refused(path):
    async def steps(w):
        if path:
            assert (await w.refused("admin", "POST", RELATIONS + path, {"reason": "x"})) == (404, "NOT_FOUND")
        else:
            assert (await w.call("admin", "GET", RELATIONS, status="all"))[0] == 422 and (await w.call("admin", "GET", RELATIONS, cursor="x"))[0] == 422
    go(steps)
