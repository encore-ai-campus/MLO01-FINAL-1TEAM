"""따라 할 차례를 빠뜨리거나 바꾸거나 중간에 그만둔 때: 두 모델의 벡터가 섞이지 않고, 틀린 모델로 찾지 않고, 멈춘 것이 보임."""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta

import asyncpg
import pytest
from integration_common import keep_process_dictionary
from jobs_common import caller
from swap_common import NEW, OLD, vector_of
from test_embedding_swap_gate import article, run

from rag_pipeline.law.store import embed_law
from rag_pipeline.pack_vectors import lowest_cosine, vector_row
from rag_pipeline.storage import FolderStorage, StorageAccessError
from rag_shared.embed_check import EmbeddingModelMismatch, require_model

__all__ = ["keep_process_dictionary", "run"]


async def models(swap):
    return (await swap.models()).keys()


async def taken_over(bench):
    """다시 뜬 워커가 멈춘 워커의 작업을 되돌리는 일(`Worker.take_over`)."""
    await bench.worker(OLD).take_over()


async def aged(bench, name: str, days: float) -> None:
    past = (datetime.fromisoformat((await bench.swap.record())[name]) - timedelta(days=days)).isoformat()
    await bench.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || jsonb_build_object($1::text, $2::text)"
                              " WHERE pipeline_name = 'embedding-swap'", name, past)


def test_giving_up_while_the_server_still_runs_the_new_model(run):
    """백업하고 서버를 새 모델로 바꾼 뒤 그만둠. 워커는 교체 전부터 떠 있음."""
    async def go(bench):
        swap = bench.swap
        await bench.upload(article("첫째 판"))
        assert await bench.drain(OLD) == 1
        await swap.begin()
        waiting = await bench.upload(article("교체 중에 올린 판"))
        swap.server.model = NEW
        code, out = await swap.call("restore")
        assert code == 2 and "옛 모델로 되돌린 뒤" in out and (await swap.record())["status"] == "backed_up"
        assert await bench.drain(OLD) == 0
        swap.server.model = OLD
        await swap.ok("restore")
        assert await bench.drain(OLD) == 1 and await bench.outcome(waiting.job_id) == "done"
        assert await models(swap) == {OLD}
    run(go)


def test_server_changed_before_begin(run):
    """떠 있던 워커는 묶음마다 서버의 모델을 봄: 저장하지 않고 멈추고, 서버를 되돌리면 그 작업을 옛 모델로 처리함."""
    async def go(bench):
        swap = bench.swap
        await bench.upload(article("첫째 판"))
        assert await bench.drain(OLD) == 1
        swap.server.model = NEW
        waiting = await bench.upload(article("서버를 바꾼 뒤 올린 판"))
        with pytest.raises(EmbeddingModelMismatch):
            await bench.drain(OLD)
        assert await bench.outcome(waiting.job_id) is None and (await swap.call(*swap.begin_args()))[0] == 2
        swap.server.model = OLD
        await taken_over(bench)
        assert await bench.drain(OLD) == 1 and await models(swap) == {OLD}
    run(go)


def test_a_restore_called_by_mistake_goes_forward_again(run):
    async def go(bench):
        swap = bench.swap
        await swap.swapped()
        before = await swap.vectors()
        assert (await swap.call("restore", "--vector-channel-off"))[0] == 2
        sent = len(swap.server.passages)
        out = await swap.ok("reembed")
        assert (await swap.record())["status"] == "reembedded" and len(swap.server.passages) == sent, out  # 고친 것이 없으니 다시 쓰지 않음
        await swap.ok("finish")
        assert await swap.vectors() == before
        await bench.upload(article("그 뒤에 올린 판"))
        assert await bench.drain(NEW) == 1
    run(go)


def test_a_half_done_restore_goes_forward_by_writing_everything_again(run, monkeypatch):
    async def go(bench):
        from rag_pipeline.embedding_swap import steps
        swap = bench.swap
        await swap.swapped()
        await swap.call("restore", "--vector-channel-off")
        await swap.switch(OLD)
        real, calls = steps.Rewriter._write, []

        async def cut_second(self, *args):
            calls.append(1)
            if len(calls) == 2:
                raise ConnectionError
            return await real(self, *args)
        with monkeypatch.context() as patch:
            patch.setattr(steps.Rewriter, "_write", cut_second)
            assert (await swap.call("restore", "--vector-channel-off"))[0] == 1
        assert await models(swap) == {OLD, NEW}
        code, out = await swap.call("reembed")  # 서버와 설정이 아직 옛 모델
        assert code == 2 and "`reembed`" in out and (await swap.record())["status"] == "restoring"
        await swap.switch(NEW)
        await swap.ok("reembed")
        await swap.ok("finish")
        assert await models(swap) == {NEW}
    run(go, documents=30)


def test_a_store_that_cannot_be_used_is_told_before_the_work_stops(run, monkeypatch):
    async def go(bench):
        swap, good = bench.swap, dict(bench.swap.env)
        swap.env |= {"MODEL_SWAP_STORE": "s3://no-such-bucket-here", "S3_ENDPOINT_URL": os.environ["RAG_RECOVERY_S3"]}
        code, out = await swap.call(*swap.begin_args())
        assert code == 2 and "MODEL_SWAP_STORE" in out and await swap.record() == {}
        swap.env = good
        from rag_pipeline.embedding_swap import start
        monkeypatch.setattr(start, "free_bytes", lambda: 1000)
        code, out = await swap.call(*swap.begin_args())
        assert code == 2 and "TMPDIR" in out and await swap.record() == {}
        await bench.upload(article("그 뒤에 올린 판"))
        assert await bench.drain(OLD) == 1
    run(go)


def test_a_key_that_may_not_read_the_expiry_rule_is_enough(run, monkeypatch):
    """16차 회신 256줄의 권한만 있으면 만료 규칙을 물을 수 없음. 백업은 끝났으므로 실패가 아님."""
    real = FolderStorage.supports

    def supports(self, feature):
        if feature == "expire":
            raise StorageAccessError("AccessDenied", cause_name="ClientError")
        return real(self, feature)

    async def go(bench):
        monkeypatch.setattr(FolderStorage, "supports", supports)
        out = await bench.swap.begin()
        assert "알 수 없" in out and "`cleanup`" in out and (await bench.swap.record())["status"] == "backed_up"
    run(go)


def test_reference_keeps_the_texts_of_the_company_file(run, tmp_path):
    async def go(bench):
        swap = bench.swap
        own = tmp_path / "own.json"
        own.write_text(json.dumps({"items": [{"text": t, "vector": vector_of(OLD, t)} for t in ("우리 회사 글 하나", "우리 회사 글 둘")]}), encoding="utf-8")
        swap.references[OLD], swap.references[NEW] = str(own), str(tmp_path / "made.json")
        swap.use(OLD)
        swap.server.model = NEW
        await swap.ok("reference", "--out", swap.references[NEW])
        swap.server.model = OLD
        await swap.begin()
    run(go)


def test_begin_tells_the_size_and_the_time(run):
    async def go(bench):
        out = await bench.swap.begin()
        assert f"조각 {len(await bench.swap.vectors())}개" in out and "걸릴" in out
        await bench.swap.switch()
        await bench.swap.ok("reembed")
        await aged(bench, "taken_at", 4)
        out = await bench.swap.ok("finish")
        assert "까지 되돌릴 수 있습니다" not in out and "--recompute" in out  # 지난 날짜를 찍지 않음
    run(go)


def test_an_unfinished_swap_can_be_seen(run, monkeypatch, capsys, caplog):
    async def go(bench):
        from rag_pipeline import swap_gate, worker_metrics
        call = caller(bench.swap.db, monkeypatch, capsys)

        async def age():
            return (await worker_metrics.read_counts(bench.pool, stale_minutes=10, period_s=300.0))["swap_s"]
        assert await age() is None
        await bench.swap.begin()
        assert 0 <= await age() < 60

        caplog.clear()
        worker = bench.worker(OLD)

        def lines():
            return [r for r in caplog.records if getattr(r, "event", "") == "worker.swap_in_progress"]
        async with bench.pool.acquire() as conn:
            for _ in range(3):
                assert not await worker.run_once(conn)
            assert len(lines()) == 1 and lines()[0].levelno == logging.WARNING
            monkeypatch.setattr(swap_gate, "SAY_CLOSED_EVERY_S", 0)
            worker.closed_gate.next_at = 0.0
            assert not await worker.run_once(conn) and len(lines()) == 2

        assert (await call("retag"))[0] == 3
        await aged(bench, "stopped_at", 1.1)
        assert (await call("retag"))[0] == 1 and await age() > 86400
        assert (await call("purge_answer_pending"))[0] == 0
        await bench.swap.ok("restore")
        assert await age() is None and (await call("retag"))[0] == 0
    run(go)


@pytest.mark.parametrize("ended", [True, False])
def test_the_nightly_job_deletes_an_old_backup(run, monkeypatch, capsys, tmp_path, ended):
    def files():
        return [p for p in (tmp_path / "swap-store").rglob("*.parquet")]

    async def go(bench):
        call = caller(bench.swap.db, monkeypatch, capsys)
        monkeypatch.setenv("ORIGINAL_STORE", "s3://unused-original")
        monkeypatch.delenv("RAW_BUCKET", raising=False)
        monkeypatch.delenv("MODEL_SWAP_STORE", raising=False)
        assert await call("purge_swap_backup") == (0, 0, 0)  # 자리를 정하지 않은 회사
        monkeypatch.setenv("MODEL_SWAP_STORE", bench.swap.env["MODEL_SWAP_STORE"])
        await bench.swap.begin()
        await bench.swap.switch()
        await bench.swap.ok("reembed")
        if ended:
            await bench.swap.ok("finish")
        assert await call("purge_swap_backup") == (0, 0, 0) and len(files()) == 2
        await aged(bench, "taken_at", 3)
        for path in files():
            os.utime(path, (path.stat().st_atime, path.stat().st_mtime - 3 * 86400))
        assert await call("purge_swap_backup") == (0, 2, 0) and files() == []
        assert (await bench.swap.record())["status"] == ("closed" if ended else "reembedded")
        if not ended:  # 진행 중에 지워졌으면 되돌리기는 다시 계산하는 길뿐
            code, out = await bench.swap.call("restore", "--vector-channel-off")
            assert code == 2 and "--recompute" in out
    run(go)


def test_the_app_account_learns_only_which_model_is_stored(run):
    ask = "SELECT * FROM fn_stored_embedding_model()"

    async def go(bench):
        async with bench.app.acquire() as conn:
            assert await conn.fetch(ask) == []
            await bench.swap.begin()
            row, = await conn.fetch(ask)
            assert row["in_progress"] and set(row.keys()) == {"reference_sha256", "in_progress"}
            old = row["reference_sha256"]
            await bench.swap.switch()
            await bench.swap.ok("reembed")
            await bench.swap.ok("finish")
            row, = await conn.fetch(ask)
            assert not row["in_progress"] and row["reference_sha256"] == (await bench.swap.record())["new"]["reference_sha256"] != old
        for role in ("rag_pipeline", "rag_batch"):
            conn = await asyncpg.connect(bench.swap.db.dsn(role))
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetch(ask)
            await conn.close()
    run(go)


def test_a_law_pack_is_not_made_with_the_name_of_another_model(run, tmp_path, monkeypatch):
    async def go(bench):
        from build_law_pack import build, parse_args
        await bench.owner.execute("UPDATE law_reference SET doc_code = 'LAW-API-000123', law_version = '20260101-1' WHERE doc_code = 'LAW-T-1'")
        monkeypatch.setenv("DATABASE_URL", bench.swap.db.dsn("rag_pipeline"))
        monkeypatch.setenv("EMBED_REFERENCE_PATH", bench.swap.references[NEW])

        def args(folder, model):
            return parse_args([str(tmp_path / folder), "--version", "1", "--model-revision", "r", "--model", model])
        await bench.swap.begin()
        with pytest.raises(SystemExit, match="바꾸는 중"):
            await build(args("a", NEW))
        await bench.swap.switch()
        await bench.swap.ok("reembed")
        await bench.swap.ok("finish")
        with pytest.raises(SystemExit, match=NEW):
            await build(args("b", "nlpai-lab/KURE-v3"))
        await build(args("c", NEW))
        info = json.loads((tmp_path / "c" / "manifest.json").read_text(encoding="utf-8"))["vectors"]
        assert (info["model"], info["tokenizer_sha256"]) == (NEW, (await bench.swap.record())["new"]["tokenizer_sha256"])
    run(go)


def test_a_continued_restore_does_not_hold_what_is_already_done(tmp_path):
    """끝 가까이에서 이을 때 그 앞의 백업을 메모리에 올리지 않음."""
    from rag_pipeline.embedding_swap.backup import COLUMNS, OldVectors
    from rag_pipeline.parquet_file import ParquetWriter
    with ParquetWriter(tmp_path / "v.parquet", COLUMNS, {}) as out:
        out.write([{"version_id": f"{n:04d}", "chunk_id": f"c{n}", "embedding": b"v"} for n in range(3000)])
    assert list(OldVectors(tmp_path / "v.parquet", "2990").upto("2992")) == [("2991", "c2991"), ("2992", "c2992")]


@pytest.mark.parametrize("size", [32, 5])
def test_no_request_is_larger_than_the_setting(run, size):
    """기준 글 둘까지 세어 워커 · 법령 · 팩의 견줌 · 교체 명령이 모두 `EMBED_BATCH_SIZE` 안에서 보냄(경계 계약 3.4)."""
    async def go(bench):
        swap, sizes = bench.swap, []
        swap.server.on_request = lambda count, texts: sizes.append(len(texts))
        checked = bench.embedders[OLD] = require_model(bench.embedder, swap.references[OLD], size)
        many = "\n\n".join(f"## 제{n}조 (항목 {n})\n{n}번째 조문. 출장비 정산 " + "내용 " * 200 for n in range(1, 41))
        job = await bench.upload(article(many))
        assert await bench.drain(OLD) == 1 and await bench.outcome(job.job_id) == "done"
        async with bench.pool.acquire() as conn:
            await embed_law(conn, [{"embed_text": f"법 조문 {n}"} for n in range(40)], checked, 1)
            text = "팩의 글"
            assert await lowest_cosine(conn, [(vector_row(vector_of(OLD, text)), text)] * 9, checked, 1) > 0.99
        swap.env["EMBED_BATCH_SIZE"] = str(size)
        await swap.swapped()
        assert max(sizes) == size
        swap.env["EMBED_BATCH_SIZE"] = "2"
        swap.use(OLD)
        code, out = await swap.call("restore", "--vector-channel-off")
        assert code == 2 and "EMBED_BATCH_SIZE" in out
    run(go, documents=20)


@pytest.mark.parametrize("gone", ["old", "deleted"])
def test_reembed_does_not_start_without_a_way_back(run, tmp_path, gone):
    async def go(bench):
        swap = bench.swap
        await swap.begin()
        if gone == "old":
            await aged(bench, "taken_at", 3)
        else:
            next((tmp_path / "swap-store").rglob("law_chunk_vectors.parquet")).unlink()
        await swap.switch()
        code, out = await swap.call("reembed")
        assert code == 2 and "`begin` 을 다시" in out and (await swap.record())["status"] == "backed_up"
        assert await models(swap) == {OLD}
        await swap.switch(OLD)
        await swap.ok("restore")
        await swap.ok("cleanup")
        await swap.swapped()
    run(go)


def test_a_restore_that_fails_its_last_check_is_not_taken_for_untouched(run, monkeypatch):
    async def go(bench):
        from rag_pipeline.embedding_swap import steps
        swap = bench.swap
        await swap.swapped()
        await swap.call("restore", "--vector-channel-off")
        await swap.switch(OLD)

        async def wrong(*args):
            return "백업과 다른 벡터가 1개 있습니다"
        with monkeypatch.context() as patch:
            patch.setattr(steps, "why_not_done", wrong)
            assert (await swap.call("restore", "--vector-channel-off"))[0] == 2
        await swap.switch(NEW)
        await swap.ok("reembed")
        assert await models(swap) == {NEW}
        await swap.ok("finish")
    run(go)


def test_the_nightly_job_says_that_it_does_not_know_the_place(run, monkeypatch, capsys):
    async def go(bench):
        call = caller(bench.swap.db, monkeypatch, capsys)
        monkeypatch.delenv("MODEL_SWAP_STORE", raising=False)
        assert await call("purge_swap_backup") == (0, 0, 0)
        await bench.swap.swapped()
        assert await call("purge_swap_backup") == (2, 0, 0)
        await aged(bench, "taken_at", 3)
        await bench.swap.ok("cleanup")
        assert await call("purge_swap_backup") == (0, 0, 0)
    run(go)


def test_documents_past_their_end_are_closed_while_vectors_are_rewritten(run, monkeypatch, capsys):
    async def go(bench):
        from rag_pipeline.embedding_swap import steps
        swap, call = bench.swap, caller(bench.swap.db, monkeypatch, capsys)
        await bench.owner.execute("UPDATE document_version SET effective_to = current_date - 2 WHERE version_status = 'active'")
        await swap.begin()
        await swap.switch()
        real, calls, loop = steps.Rewriter._write, [], asyncio.get_running_loop()

        async def meanwhile(self, *args):
            calls.append(1)
            if len(calls) == 2:
                closing = asyncio.run_coroutine_threadsafe(call("expire_due"), loop)
                assert await asyncio.wrap_future(closing) == (0, 30, 0)
            return await real(self, *args)
        monkeypatch.setattr(steps.Rewriter, "_write", meanwhile)
        code, out = await swap.call("reembed")
        assert code == 0
        await swap.ok("finish")
        assert await bench.owner.fetchval("SELECT count(*) FROM chunk") == 0 and await models(swap) == {NEW}
    run(go, documents=30)
