"""머리말의 앞뒤 단계에 문서를 하나만 목록 없이 적은 업로드. 실제 `rag_pipeline` 권한의 워커."""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import world


def test_a_single_step_without_brackets_becomes_a_relation():
    async def run():
        async with world() as w:
            await w.publish("FIN-1")
            await w.publish("FIN-3")
            await w.publish("FIN-2", extra="step_prev: FIN-1\nstep_next: FIN-3\nglossary_terms: 적격증빙\n")
            assert sorted(await w.rows("FIN-2")) == [("precedes", "FIN-1", "approved", True), ("precedes", "FIN-3", "approved", True)]
            assert "glossary_terms: [적격증빙]\n" in await w.owner.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = 'FIN-2'")
    asyncio.run(run())
