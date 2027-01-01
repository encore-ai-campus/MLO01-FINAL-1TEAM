"""문서에 적혔는데 사전에 없는 용어(`/admin/v1/ontology/unregistered-terms`)."""
import asyncio

from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import world

from rag_api.settings.unregistered_terms import missing

TERMS = "/admin/v1/ontology/unregistered-terms"


def terms(*words) -> dict:
    return {"extra": f"glossary_terms: [{', '.join(words)}]\n"}


def test_terms_of_the_documents_one_may_see_that_the_dictionary_lacks():
    async def run():
        async with world() as w:
            for concept_id, term, synonyms, status, level, depts in (
                ("K-1", "품의 번호", ["품의서번호"], "approved", "C", "{ALL_EMP}"),
                ("K-2", "옛말", [], "revoked", "C", "{ALL_EMP}"),
                ("K-3", "인사비공개용어", [], "approved", "B", "{HR}"),
            ):
                await w.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, term_type, security_level, allowed_depts, status)"
                                      " VALUES ($1, $2, $3, '', 'jargon', $4, $5::text[], $6)", concept_id, term, synonyms, level, depts, status)
            await w.publish("D-1", **terms("안심번호", "품의번호", "품의서 번호", "옛 말", "SKU", "인사비공개용어"))
            await w.publish("D-2", **terms("안심번호", "sku", "안심 번호"))
            await w.publish("D-3", dept="HR", allowed=["HR"], **terms("안심번호", "징계위"))
            await w.publish("D-4", dept="HR", allowed=["HR"], **terms("감봉안"))
            await w.access("D-4", "A", "HR")
            await w.publish("D-5", **terms("외부말"))
            await w.owner.execute("UPDATE document SET knowledge_pack = 'benchmark' WHERE doc_id = 'D-5'")
            await w.publish("D-6", body="## 제1조 (예시)\nglossary_terms: [본문의 말]\n")
            await w.publish("D-7", **terms("지난말"))
            await w.publish("D-7", extra="", body="## 제1조 (목적)\n고침.\n")
            await w.owner.execute("UPDATE document_version SET raw_markdown = regexp_replace(raw_markdown, '\nglossary_terms: [^\n]*', '') WHERE doc_id = 'D-6'")  # 이 칸이 없던 때의 판

            async def found(actor, **params) -> list[tuple]:
                status, out = await w.call(actor, "GET", TERMS, **params)
                assert status == 200, out
                return [(t["term"], t["documents"], t["doc_ids"]) for t in out["terms"]]
            assert await found("company_admin") == [("안심번호", 3, ["D-1", "D-2", "D-3"]), ("SKU", 2, ["D-1", "D-2"]), ("징계위", 1, ["D-3"])]
            assert await found("company_admin", limit=1) == [("안심번호", 3, ["D-1", "D-2", "D-3"])]
            # 기본 ADMIN(COMMON) 은 타 부서 B급 문서(D-3) · 타 부서 B급 개념(K-3) 을 보지 않음
            assert await found("admin") == [("SKU", 2, ["D-1", "D-2"]), ("안심번호", 2, ["D-1", "D-2"]), ("인사비공개용어", 1, ["D-1"])]
            for actor in ("fin", "emp"):
                assert await w.refused(actor, "GET", TERMS) == (403, "ROLE_REQUIRED")
            w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["edit_dictionary"])))
            assert await found("fin") == [("SKU", 2, ["D-1", "D-2"]), ("안심번호", 2, ["D-1", "D-2"]), ("인사비공개용어", 1, ["D-1"])]  # 볼 수 없는 문서는 수에도 없고, 못 보는 개념은 제외하지 않음
            for limit in (0, 201):
                assert (await w.call("fin", "GET", TERMS, limit=limit))[0] == 422
    asyncio.run(run())


def test_the_most_common_spelling_and_five_documents():
    rows = [{"doc_id": f"D-{n}", "terms": f"[{word}]"} for n, word in enumerate(["안심 번호", "안심번호", "안심번호", "안심번호", "안심번호", "안심번호", "안심번호"])]
    [term] = missing(rows, set(), 10)
    assert (term.term, term.documents, term.doc_ids) == ("안심번호", 7, [f"D-{n}" for n in range(5)])
    assert missing([{"doc_id": "D", "terms": line} for line in ("[", "말", "[1, 2]", "[]")], set(), 10) == []
