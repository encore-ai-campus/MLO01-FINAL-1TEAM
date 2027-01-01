"""임베딩 모델을 바꾸는 동안과 그 뒤에 들어오는 일: 업로드 · 되돌리기 · 정해진 시각 작업 · 팩 설치 · 지난 판 내리기 · 사전. 실제 PG 와 계정."""
import asyncio
import hashlib
import uuid

import asyncpg
import pytest
from fakes_pack import add_vectors, concept, document, write_pack
from integration_common import intake_basis, keep_process_dictionary
from jobs_common import caller
from storage_fakes import MemoryOriginalStore, prepare_folder
from swap_common import NEW, OLD, EmbedServer, Swap, add_version, fill, vector_of
from test_api_rate_limits import FIN, isolated_db, role_pool
from test_law_sync import TOKENIZER
from test_pipeline_management import DOC, enqueue, prepare
from test_pipeline_worker import doc

from rag_pipeline.chunk_history import demote_noncurrent_document_chunks
from rag_pipeline.dictionary_watch import follow_dictionary
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.jobs.registry import JOBS
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_store import apply_pack
from rag_pipeline.worker import Worker
from rag_shared.embed_check import EmbeddingModelMismatch, require_model
from rag_shared.embedding import OpenAIEmbeddingClient

__all__ = ["keep_process_dictionary"]


class Bench:
    def __init__(self, swap, pool, app):
        self.swap, self.pool, self.app, self.owner, self.store = swap, pool, app, swap.db.owner, MemoryOriginalStore()
        self.embedder, self.embedders = OpenAIEmbeddingClient(swap.server.url, "any", 10), {}

    def worker(self, model: str, **kw) -> Worker:
        """`model` 의 설정으로 띄운 워커. 임베딩은 지금 서버의 것."""
        from rag_pipeline.config import Config
        from rag_pipeline.swap_gate import Model
        env = self.swap.env
        cfg = Config(env["DATABASE_URL"], original_store=env["ORIGINAL_STORE"], embed_model=model, embed_reference_path=self.swap.references[model],
                     embed_tokenizer_sha256=env["EMBED_TOKENIZER_SHA256"])
        embedder = self.embedders.get(model)  # 뜰 때 한 번 만든 것을 계속 씀: 오래 떠 있던 워커
        if embedder is None:
            embedder = self.embedders[model] = require_model(self.embedder, self.swap.references[model])
        return Worker(self.pool, self.store, embedder, TOKENIZER, model=Model.of(cfg), **kw)

    async def drain(self, model: str) -> int:
        done = 0
        async with self.pool.acquire() as conn:
            while await self.worker(model).run_once(conn):
                done += 1
        return done

    async def upload(self, text: str, doc_id: str = DOC) -> Job:
        data, intake = text.encode(), PgIntake(self.pool)
        job = Job(str(uuid.uuid4()), str(FIN), doc_id, "", None, hashlib.sha256(data).hexdigest(), str(uuid.uuid4()), trace_id="adm-swap")
        basis = await intake_basis(self.pool, job.uploader, doc_id)
        async with intake.upload_session(job.job_id) as session:
            await session.reserve(job.job_id, doc_id, uploader=job.uploader, new_doc=False, trace_id=job.trace_id,
                                  reservation=Reservation(job.intake_id, "official_policy", [], **basis))
            await session.prepare_put(job.job_id, job.sha256, len(data))
            ref = self.store.put(doc_id, data, intake_id=job.intake_id, uploaded_by=job.uploader)
            job.object_uri, job.object_version = ref.uri, ref.version_id
            await session.record_intake(job, source_type="official_policy", detail={}, ip=None)
        return job

    async def outcome(self, job_id) -> str | None:
        return await self.owner.fetchval("SELECT outcome || coalesce(' ' || result_code, '') FROM pipeline_job_result WHERE job_id = $1", uuid.UUID(str(job_id)))

    async def version(self, tag: str):
        return await self.owner.fetchval("SELECT version_id FROM document_version WHERE doc_id = $1 AND doc_version = $2", DOC, tag)


@pytest.fixture
def run(tmp_path, capsys):
    def call(fn, documents=3):
        async def go():
            store = f"file://{prepare_folder(tmp_path / 'swap-store', 'swap')}"
            with EmbedServer().running() as server:
                async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=4) as pool, role_pool(db, "rag_app", max_size=2) as app:
                    await prepare(db.owner)
                    await fill(db.owner, documents)
                    return await fn(Bench(Swap(db, server, tmp_path, store, capsys), pool, app))
        return asyncio.run(go())
    return call


def article(text: str) -> str:
    return doc(DOC, body=f"## 제1조 (목적)\n{text}\n\n## 제2조 (기한)\n대금은 검수 후 30일 안에 정산한다.\n")


@pytest.mark.parametrize("ends", [NEW, OLD])
def test_uploads_and_rollbacks_wait_and_then_get_the_vectors_of_the_model_in_use(run, ends):
    """끝난 뒤와 되돌린 뒤 모두: 기다리던 업로드가 게시되고, 지난 판을 다시 올리면(4.8) 벡터가 지금 모델의 것."""
    async def go(bench):
        swap = bench.swap
        await bench.upload(article("첫째 판"))
        assert await bench.drain(OLD) == 1
        await bench.upload(article("둘째 판"))
        assert await bench.drain(OLD) == 1
        await swap.begin()
        waiting = await bench.upload(article("교체 중에 올린 판"))  # 접수는 계속 받음
        assert await bench.drain(OLD) == 0
        await swap.switch()
        await swap.ok("reembed")
        assert await bench.drain(NEW) == 0
        await swap.ok("finish")
        if ends == OLD:
            assert (await swap.call("restore", "--vector-channel-off"))[0] == 2  # 문을 닫고 서버가 바뀌기를 기다림
            assert await bench.drain(NEW) == 0
            await swap.switch(OLD)
            await swap.ok("restore", "--vector-channel-off")

        other = {NEW: OLD, OLD: NEW}[ends]
        bench.embedders.setdefault(other, bench.embedder)
        with pytest.raises(EmbeddingModelMismatch):  # 다시 띄우지 않은 워커
            await bench.drain(other)
        assert await bench.outcome(waiting.job_id) is None
        assert await bench.drain(ends) == 1
        assert await bench.outcome(waiting.job_id) == "done"
        back = await enqueue(bench.owner, bench.app, await bench.version("v1.1"), "rollback")
        assert await bench.drain(ends) == 1
        assert await bench.outcome(back) == "done"
        assert await bench.owner.fetchval("SELECT count(*) FROM chunk WHERE version_id = $1", await bench.version("v1.1")) == 2
        assert (await swap.models()).keys() == {ends}
    run(go)


def test_a_swap_waits_for_the_work_under_way_and_backs_it_up(run):
    async def go(bench):
        entered, leave = asyncio.Event(), asyncio.Event()

        async def hold(*_):
            entered.set()
            await leave.wait()
        await bench.upload(article("느린 판"))
        worker = bench.worker(OLD, hooks={"before_publish": hold})
        async with bench.pool.acquire() as conn:
            working = asyncio.create_task(worker.run_once(conn))
            await asyncio.wait_for(entered.wait(), 20)
            starting = asyncio.create_task(bench.swap.begin())
            async with asyncio.timeout(20):
                while (await bench.swap.record()).get("status") != "preparing":
                    await asyncio.sleep(0.05)
            async with bench.pool.acquire() as other:
                assert not await bench.worker(OLD).run_once(other)
            assert not starting.done()
            leave.set()
            assert await working
        assert "기다립니다" in await asyncio.wait_for(starting, 30)
        files = (await bench.swap.record())["files"]
        assert files["documents"]["rows"] + files["laws"]["rows"] == len(await bench.swap.vectors())
        await bench.swap.switch()
        await bench.swap.ok("reembed")
        await bench.swap.ok("finish")
        assert (await bench.swap.models()).keys() == {NEW}
    run(go)


def test_jobs_that_write_chunks_do_not_run_during_a_swap(run, monkeypatch, capsys):
    async def go(bench):
        call = caller(bench.swap.db, monkeypatch, capsys)
        await bench.swap.begin()
        before = await bench.swap.other_columns()
        for name, job in JOBS.items():
            if job.writes_chunks:
                assert await call(name) == (3, 0, 0), name
        for name in ("purge_answer_pending", "ensure_partitions", "quarterly_overdue", "expire_due"):
            assert (await call(name))[0] == 0, name
        assert await bench.swap.other_columns() == before
        await bench.swap.ok("restore")
        assert (await call("purge_chunks"))[0] == 0
    run(go)


def test_law_sync_with_the_settings_of_the_other_model_is_refused(run, monkeypatch, capsys):
    async def go(bench):
        await bench.swap.swapped()
        bench.swap.use(OLD)
        for key, value in (bench.swap.env | {"LAW_RAW_STORE": "s3://law"}).items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("RAW_BUCKET", raising=False)
        assert (await caller(bench.swap.db, monkeypatch, capsys)("law_sync"))[0] == 2
    run(go)


def test_index_is_rebuilt_on_any_day_when_asked(run, monkeypatch, capsys):
    async def go(bench):
        await bench.swap.swapped()
        node = "SELECT relfilenode FROM pg_class WHERE relname = 'idx_chunk_embedding_hnsw'"
        before = await bench.owner.fetchval(node)
        code, _, failed = await caller(bench.swap.db, monkeypatch, capsys)("maintain", "--reindex")
        assert (code, failed) == (0, 0) and await bench.owner.fetchval(node) != before
    run(go)


def test_a_pack_waits_and_then_does_not_bring_vectors_of_the_old_model(run, tmp_path):
    async def go(bench):
        swap, name = bench.swap, bench.swap.db.name
        await bench.owner.execute("UPDATE ontology_relation_type SET domain_concept_id = NULL, range_concept_id = NULL; DELETE FROM ontology_concept")
        root = write_pack(tmp_path / "pack", "knowledge", docs=[document("STD-FIN-901")], concepts=[concept("KP-9", "교체검증표식", source_doc_id="STD-FIN-901")])
        plain = load_pack(root, tokenizer=TOKENIZER)
        texts = [chunk.embed_text for chunk in plain.docs[0].chunks]
        add_vectors(root, "chunks.jsonl", [vector_of(OLD, text) for text in texts])
        pack = load_pack(root, tokenizer=TOKENIZER)
        async with bench.pool.acquire() as conn:
            await swap.begin()
            with pytest.raises(InstallError, match="being changed"):
                await apply_pack(conn, pack, name)
            await swap.switch()
            await swap.ok("reembed")
            await swap.ok("finish")
            with pytest.raises(InstallError, match="another embedding model"):  # 서버 없이 팩의 벡터를 그대로 넣는 길
                await apply_pack(conn, pack, name)
            done = await apply_pack(conn, pack, name, embedder_factory=lambda: bench.embedder)
        assert "computed" in done["vectors"]
        assert (await swap.models()).keys() == {NEW}
    run(go)


@pytest.mark.parametrize("first", [True, False])  # 다 옮긴 뒤에 벡터를 쓰거나, 옮기는 것과 겹치거나
def test_a_version_taken_down_and_a_new_term_while_vectors_are_rewritten(run, first):
    """5분 대조(지난 판 내리기)와 사전 따라가기는 벡터를 만들지 않아 멈추지 않음. 내리는 판의 벡터를 옛것으로 옮겨 적지 않아야 함."""
    async def go(bench):
        swap, owner, loop, tasks = bench.swap, bench.owner, asyncio.get_running_loop(), []
        await follow_dictionary(bench.pool)
        await swap.begin()
        await swap.switch()

        async def meanwhile():
            for row in await owner.fetch("SELECT doc_id, current_version_id AS v FROM document WHERE current_version_id IS NOT NULL ORDER BY doc_id"):
                await owner.execute("UPDATE document_version SET version_status = 'archived' WHERE version_id = $1", row["v"])
                await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", row["doc_id"])
                async with bench.pool.acquire() as conn:
                    assert (await demote_noncurrent_document_chunks(conn, row["doc_id"]))[0] == 1
            await owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description) VALUES ('SWAP-1', '조문', '시험')")
            await follow_dictionary(bench.pool)

        def once(count, texts):
            if not tasks and texts[0].startswith("passage: "):
                tasks.append(asyncio.run_coroutine_threadsafe(meanwhile(), loop))
                if first:
                    tasks[0].result(30)
        swap.server.on_request = once
        await swap.ok("reembed")
        await asyncio.wrap_future(tasks[0])
        assert await owner.fetchval("SELECT count(*) FROM chunk") == 0
        await swap.ok("finish")
        assert (await swap.models()).keys() == {NEW}
    run(go, documents=24)


def test_the_function_is_closed_when_no_swap_is_under_way(run):
    async def go(bench):
        async def write():
            async with bench.pool.acquire() as conn:
                return await conn.fetchval("SELECT fn_swap_embeddings('documents', ARRAY['x'], ARRAY[$1::text::halfvec])", str(vector_of(NEW, "x")))
        for reach in (None, bench.swap.begin, bench.swap.switch, lambda: bench.swap.ok("reembed"), lambda: bench.swap.ok("finish")):
            if reach:
                await reach()
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                await write()
        await add_version(bench.owner, "IT-FIN-700", "v1.0", "active", model=NEW)
    run(go, documents=1)
