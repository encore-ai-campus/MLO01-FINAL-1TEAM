"""관계 종류(`/admin/v1/ontology/relation-types`)."""
import asyncio
import json

import asyncpg
import pytest
from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import uid, world

from rag_api.knowledge.relation_types import BUILT_IN

TYPES = "/admin/v1/ontology/relation-types"


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


async def listed(w, actor="admin") -> dict:
    status, out = await w.call(actor, "GET", TYPES)
    assert status == 200, out
    return {t.pop("relation_type"): t for t in out["relation_types"]}


def test_a_type_is_added_changed_and_turned_off():
    async def steps(w):
        status, out = await w.call("admin", "POST", TYPES, {"relation_type": "replaces", "description": "  앞의 규정을 대체함 "})
        assert status == 201 and out | {"trace_id": 0} == {"relation_type": "replaces", "description": "앞의 규정을 대체함", "is_symmetric": False, "is_active": True, "built_in": False,
                                                           "relations": 0, "warnings": [], "trace_id": 0}
        assert await w.refused("admin", "POST", TYPES, {"relation_type": "replaces", "description": "또"}) == (409, "TYPE_EXISTS")
        for body in ({"is_active": False, "is_symmetric": True}, {"is_active": False}, {}):  # 뒤의 둘은 바뀌는 것이 없음
            status, out = await w.call("admin", "PATCH", f"{TYPES}/replaces", body)
            assert status == 200 and (out["is_active"], out["is_symmetric"], out["description"]) == (False, True, "앞의 규정을 대체함")
        created, updated = await w.audits("relation_type_update")
        assert created | {"trace_id": 0} == {"action": "relation_type_update", "actor": uid("admin"), "relation_type": "replaces", "op": "create", "before": None,
                                             "after": {"description": "앞의 규정을 대체함", "is_symmetric": False, "is_active": True}, "trace_id": 0}
        assert (updated["op"], updated["before"], updated["after"]) == ("update", {"is_symmetric": False, "is_active": True}, {"is_symmetric": True, "is_active": False})
    go(steps)


def test_the_six_built_in_types_keep_their_meaning_and_work_goes_on():
    async def steps(w):
        assert [name for name, t in (await listed(w)).items() if t["built_in"]] == sorted(BUILT_IN, key=lambda name: json.dumps(name).lower())
        for name in BUILT_IN:
            symmetric = name == "conflictsWith"
            for body in ({"is_active": False}, {"is_symmetric": not symmetric}, {"description": "바꾼 말", "is_active": False}):
                assert await w.refused("admin", "PATCH", f"{TYPES}/{name}", body) == (409, "BUILT_IN_TYPE")
            for change in ("is_active = FALSE", "is_symmetric = NOT is_symmetric"):
                with pytest.raises(asyncpg.CheckViolationError):
                    await w.owner.execute(f"UPDATE ontology_relation_type SET {change} WHERE relation_type = $1", name)
            status, out = await w.call("admin", "PATCH", f"{TYPES}/{name}", {"description": f"회사의 말 {name}", "is_active": True, "is_symmetric": symmetric})
            assert status == 200 and out["description"] == f"회사의 말 {name}"
        assert len(await w.audits("relation_type_update")) == len(BUILT_IN)
        await w.publish("EXIT-1", dept="HR")
        await w.publish("BUY-1", extra="step_next: [EXIT-1]\n")
        await w.register("BUY-1", "EXIT-1")
        found = await listed(w)
        assert (found["precedes"]["relations"], found["conflictsWith"]["relations"], found["requiresForm"]["relations"]) == (1, 1, 0)  # 쌍은 두 줄이 하나
        assert await w.rows("BUY-1") == [("conflictsWith", "EXIT-1", "approved", True), ("precedes", "EXIT-1", "approved", True)]
    go(steps)


def test_a_type_with_relations_keeps_its_symmetry():
    async def steps(w):
        await w.publish("BUY-1")
        assert (await w.call("admin", "POST", TYPES, {"relation_type": "replaces", "description": "대체함"}))[0] == 201
        await w.owner.execute("INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, status)"
                              " VALUES ('replaces', 'BUY-1', '', 'OLD-1', '', 'BUY-1', 'approved')")
        assert await w.refused("admin", "PATCH", f"{TYPES}/replaces", {"is_symmetric": True}) == (409, "TYPE_IN_USE")
        assert (await w.call("admin", "PATCH", f"{TYPES}/replaces", {"is_active": False}))[0] == 200
    go(steps)


def test_only_visible_relations_are_counted():
    async def steps(w):
        await w.publish("EXIT-1", dept="HR", allowed=["HR"])
        await w.publish("BUY-1", extra="step_next: [EXIT-1]\n")
        assert (await listed(w, "company_admin"))["precedes"]["relations"] == 1
        assert (await listed(w, "admin"))["precedes"]["relations"] == 0
        for actor in ("fin", "emp"):
            assert await w.refused(actor, "GET", TYPES) == (403, "ROLE_REQUIRED")
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary"])))
        assert ((await listed(w, "fin"))["precedes"]["relations"], (await listed(w, "hr"))["precedes"]["relations"]) == (0, 1)
        await w.access("EXIT-1", "A", "HR")
        w.set()
        assert (await listed(w, "company_admin"))["precedes"]["relations"] == 1
        assert (await listed(w, "admin"))["precedes"]["relations"] == 0
    go(steps)


def test_refused_input():
    async def steps(w):
        for name in ("Replaces", "대체", "a", "re-places", "x" * 65, "replaces\n"):
            assert (await w.call("admin", "POST", TYPES, {"relation_type": name, "description": "설명"}))[0] == 422, name
        for body in ({"description": ""}, {"description": "가" * 2001}, {"description": None}, {"is_active": None}, {"relation_type": "other"}):
            assert (await w.call("admin", "PATCH", f"{TYPES}/precedes", body))[0] == 422, body
        assert await w.refused("admin", "POST", TYPES, {"relation_type": "replaces", "description": "카드 4111-1111-1111-1111"}) == (400, "description")
        assert await w.refused("admin", "PATCH", f"{TYPES}/unknown", {"description": "설명"}) == (404, "NOT_FOUND")
        await w.owner.execute("REVOKE INSERT ON ontology_relation_type FROM rag_app")
        await w.owner.execute("REVOKE INSERT (relation_type, description, is_symmetric) ON ontology_relation_type FROM rag_app")
        assert await w.refused("admin", "POST", TYPES, {"relation_type": "replaces", "description": "설명"}) == (503, "SERVICE_UNAVAILABLE")
        assert await w.audits("relation_type_update") == []
    go(steps)
