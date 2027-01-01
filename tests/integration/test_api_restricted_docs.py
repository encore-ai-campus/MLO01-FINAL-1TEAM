"""용어의 관련 문서 가운데 열 수 없는 것의 표시(22차 회신 81 · 82줄): B급은 번호와 표시, A급은 아예 없음."""
import asyncio

from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import world
from view_rules import MINE, rule, settings

from rag_shared.policy_settings import parse_setting

CONCEPTS = "/admin/v1/ontology/concepts"


def test_which_related_documents_are_marked():
    async def run():
        async with world() as w:
            for doc_id, allowed in (("D-OPEN", ["ALL_EMP"]), ("D-HR", ["HR"]), ("D-A", ["HR"])):
                await w.publish(doc_id, dept="HR", allowed=allowed)
            await w.access("D-A", "A", "HR")
            await w.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, term_type, security_level, allowed_depts, related_doc_ids, status)"
                                  " VALUES ('K', '연차', '설명', 'jargon', 'C', '{ALL_EMP}', '{D-HR,D-A,NONE,D-OPEN}', 'approved')")

            async def marks(actor) -> tuple:
                [concept] = [c for c in (await w.call(actor, "GET", CONCEPTS))[1]["concepts"] if c["concept_id"] == "K"]
                return concept["related_doc_ids"], concept["restricted_doc_ids"]
            assert await marks("admin") == (["D-HR", "NONE", "D-OPEN"], []) and await marks("company_admin") == (["D-HR", "D-A", "NONE", "D-OPEN"], [])  # 기본: 시스템 관리자는 B급을 모두 엶
            narrow = parse_setting("document_view_permissions", settings(rule(MINE, ["ADMIN", "DEPT_MANAGER"])))
            w.set(document_view_permissions=narrow)  # 회사가 시스템 관리자의 보기를 자기 부서로 좁힘
            assert await marks("admin") == (["D-HR", "NONE", "D-OPEN"], ["D-HR"])
            status, out = await w.call("admin", "PATCH", f"{CONCEPTS}/K", {"description": "고친 설명"})
            assert status == 200 and out["restricted_doc_ids"] == ["D-HR"]
            [log] = await w.audits("dict_update")
            assert log["after"] == {"description": "고친 설명"}
            w.set(document_view_permissions=narrow, feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary"])))
            assert await marks("fin") == (["NONE", "D-OPEN"], []) and await marks("hr") == (["D-HR", "D-A", "NONE", "D-OPEN"], [])  # 지나가는 사람이 아니면 번호부터 없음
    asyncio.run(run())
