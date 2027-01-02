"""머리말의 앞뒤 단계를 대괄호 없이 하나만, 또는 한 줄에 하나씩 적은 업로드. 실제 `rag_pipeline` 권한의 워커."""
import asyncio

import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import world


@pytest.mark.parametrize("extra", [
    "step_prev: FIN-1\nstep_next: FIN-3\nglossary_terms: 적격증빙\n",
    "step_prev:\n  - FIN-1\nstep_next:\n- FIN-3\nglossary_terms:\n  - \"적격증빙\"\n"], ids=["one value", "one item per line"])
def test_steps_without_brackets_become_relations(extra):
    async def run():
        async with world() as w:
            await w.publish("FIN-1")
            await w.publish("FIN-3")
            await w.publish("FIN-2", extra=extra)
            assert sorted(await w.rows("FIN-2")) == [("precedes", "FIN-1", "approved", True), ("precedes", "FIN-3", "approved", True)]
            assert "glossary_terms: [적격증빙]\n" in await w.owner.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = 'FIN-2'")
    asyncio.run(run())
