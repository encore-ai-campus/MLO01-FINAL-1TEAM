"""`retag` 와 검수 승인(청크 올리기 · 내리기)이 같은 문서를 함께 만질 때: 잃는 청크도 옛 용어도 없음(실제 PG · 실제 API · 워커)."""
import asyncio

from jobs_common import caller, wait_blocked
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_rate_limits import http, isolated_db, role_pool
from test_jobs_retag import HIT, _add_chunks, _add_term, _rows
from test_pipeline_management import one, prepare, tokenizer
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import worker
from rag_pipeline.jobs import __main__ as jobs

__all__ = ["tokenizer"]
HEAD = ("---\ndoc_id: {0}\ntitle: {0}\ndoc_type: official_policy\nsource_tier: 1\nknowledge_pack: base\ndept_owner: FIN\n"
        "allowed_depts: [ALL_EMP]\nsecurity_level: C\neffective_from: 2026-01-01\nclassification_method: manual_frontmatter\n---\n본문")
DOC_IDS = [f"OVER-{i}" for i in range(4)]


def test_retag_and_approve_on_the_same_documents(tokenizer, monkeypatch, capsys):
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await _seed_users(owner)
            await prepare(owner)
            await owner.execute("DELETE FROM ontology_concept")
            task = worker.Worker(pipe, MemoryOriginalStore(), CountingEmbedder(), tokenizer)
            async with http(_make_app(app)) as client:
                for doc_id in DOC_IDS:
                    await _insert_doc(owner, doc_id, doc_id)
                    current = await _insert_ver(owner, doc_id, "v1.0", "active", head=HEAD.format(doc_id), current=True)
                    pending = await _insert_ver(owner, doc_id, "v1.1", "pending_review", head=HEAD.format(doc_id))
                    await _add_chunks(owner, "chunk", doc_id, "v1.0", current)
                    await _add_chunks(owner, "chunk_history", doc_id, "v1.1", pending)
                    response = await client.post(f"{DOCS}/{doc_id}/versions/{pending}/approve", json={}, headers=_as("fin"))
                    assert response.status_code == 202, response.text
            await _add_term(owner, "CON-1", "시험결재문서")
            started = []

            async def retag_meets_the_first_approval(*_):
                if not started:  # 승인이 문서를 쥔 채 멈춰 있는 동안 재표시가 그 문서까지 옴
                    started.append(asyncio.create_task(call("retag")))
                    await wait_blocked(owner, "retag", started[0])
            task.hooks["in_restore_lock"] = retag_meets_the_first_approval
            async with asyncio.timeout(30):
                for _ in DOC_IDS:
                    await one(task, pipe)
                assert (await started[0])[0] == jobs.OK
            assert await owner.fetchval("SELECT count(*) FROM pipeline_job_result WHERE outcome = 'done'") == len(DOC_IDS)
            assert (await call("retag"))[0] == jobs.OK
            rows = await _rows(owner)
            assert len(rows) == 4 * len(DOC_IDS) and all(r["tsv"] for r in rows.values())
            assert all(r["concept_ids"] == (["CON-1"] if r["content"] == HIT else []) for r in rows.values())
            assert await owner.fetchval("SELECT count(*) FROM chunk c JOIN document d ON d.current_version_id = c.version_id") == 2 * len(DOC_IDS)
    asyncio.run(go())
