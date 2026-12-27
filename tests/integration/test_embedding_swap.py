"""임베딩 모델 교체와 되돌리기(`python -m rag_pipeline.embedding_swap`)를 실제 PG · `rag_pipeline` 계정 · RustFS 와 폴더로. 임베딩 서버는 두 모델을 바꿔 끼우는 가짜."""
import asyncio
import json
import os
import signal
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import asyncpg
import pytest
from fakes import tiny_tokenizer_path
from integration_common import keep_process_dictionary
from storage_fakes import prepare_folder
from swap_common import NEW, OLD, EmbedServer, Swap, add_version, fill, vector_of
from test_api_rate_limits import isolated_db
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.embedding_swap import backup, steps
from rag_pipeline.reservation_locks import RECONCILE_LOCK
from rag_pipeline.swap_gate import GATE_KEY

__all__ = ["keep_process_dictionary"]
KINDS = {"chunk_vectors.parquet", "law_chunk_vectors.parquet"}


@pytest.fixture
def run(tmp_path, capsys):
    """`run(async fn(swap), store="folder")`: 자료를 채운 DB 하나."""
    @asynccontextmanager
    async def opened(store, documents):
        with EmbedServer().running() as server:
            async with isolated_db() as db:
                await fill(db.owner, documents)
                yield Swap(db, server, tmp_path, store, capsys)

    def call(fn, *, bucket=None, documents=12):
        async def go():
            store = f"s3://{bucket}" if bucket else f"file://{prepare_folder(tmp_path / 'swap-store', 'swap')}"
            async with opened(store, documents) as swap:
                return await fn(swap)
        return asyncio.run(go())
    return call


def stored_files(tmp_path) -> set[str]:
    return {p.name for p in (tmp_path / "swap-store").rglob("*.parquet")}


def test_whole_swap_and_the_way_back_is_the_same_to_the_byte(run):
    async def go(swap):
        # 옛 번호의 법령 팩은 장이 든 글로 임베딩했고 그 장은 DB 에 없음(경계 계약 3.2)
        await swap.db.owner.execute("UPDATE law_chunk SET embedding = $1::text::halfvec WHERE law_chunk_id = 'LAW-T-1::2026::c001'", str(vector_of(OLD, "제3장 다른 글")))
        before, others = await swap.vectors(), await swap.other_columns()
        out = await swap.begin()
        assert f"벡터 {len(before)}개를 떠 두고" in out and "다음: 임베딩 서버의 모델과" in out
        assert await swap.vectors() == before
        await swap.switch()
        await swap.ok("reembed")
        assert await swap.models() == {NEW: before.keys()}
        out = await swap.ok("finish")
        assert "answer_evidence" in out and "maintain --reindex" in out
        assert (await swap.record())["current"] == "new"
        assert await swap.other_columns() == others  # 본문 · tsv · 개념은 그대로

        code, out = await swap.call("restore", "--vector-channel-off")  # 적재를 멈추고, 서버가 아직 새 모델이라 기다림
        assert code == 2 and (await swap.record())["status"] == "restoring" and "옛 모델" in out
        await swap.switch(OLD)
        sent = len(swap.server.passages)
        await swap.ok("restore", "--vector-channel-off")
        assert await swap.vectors() == before and await swap.other_columns() == others
        assert len(swap.server.passages) == sent  # 되돌릴 때는 다시 계산하지 않음
        assert (await swap.record())["current"] == "old"
        await swap.ok("cleanup")
        assert (await swap.record())["status"] == "closed"

        await swap.swapped()  # 닫힌 뒤에는 다시 바꿀 수 있음
        assert (await swap.models()).keys() == {NEW}

    with rustfs() as (s3, bucket):
        run(go, bucket=bucket)
        assert {o["Key"].rpartition("/")[2] for o in s3.list_objects_v2(Bucket=bucket)["Contents"]} == KINDS


def test_every_command_out_of_turn_is_refused_and_says_what_to_do(run):
    async def go(swap):
        for command in ("reembed", "finish", "cleanup"):
            code, out = await swap.call(command)
            assert code == 2 and "지금 부를 명령이 아닙니다" in out and "바꾸려면 `begin`" in out, command
        code, out = await swap.call(*[a for a in swap.begin_args() if a != "--vector-channel-off"])
        assert code == 2 and "VECTOR_CHANNEL_ENABLED" in out and await swap.record() == {}
        await swap.begin()
        for command in ("begin", "finish", "cleanup"):
            code, out = await swap.call(*(swap.begin_args() if command == "begin" else [command]))
            assert code == 2 and "`reembed`" in out, command
        code, out = await swap.call("reembed")  # 명령의 설정이 아직 옛 모델
        assert code == 2 and "새 모델" in out and (await swap.record())["status"] == "backed_up"
        swap.use(NEW)
        code, out = await swap.call("reembed")  # 서버가 아직 옛 모델
        assert code == 2 and "값을 내지 않습니다" in out and (await swap.record())["status"] == "backed_up"
        code, out = await swap.call("restore")  # 명령의 설정이 새 모델
        assert code == 2 and "옛 모델로 되돌린 뒤" in out
        swap.use(OLD)
        await swap.ok("restore")  # 벡터를 고치기 전이면 그대로 그만둠
        assert (await swap.models()).keys() == {OLD}
        await swap.ok("cleanup")
    run(go, documents=2)


@pytest.mark.parametrize(("change", "said"), [
    ("same", "지금 모델의 값과 같습니다"), ("short", "1024차원이 아닙니다"), ("texts", "다른 글로"), ("tokenizer", "읽을 수 없습니다"),
    ("long", "IT-FIN-000, IT-FIN-001, LAW-T-1"), ("pack", "끊긴 팩"), ("store", "MODEL_SWAP_STORE 가 없습니다"), ("server", "값을 내지 않습니다"),
])
def test_begin_does_not_start(run, tmp_path, change, said):
    async def go(swap):
        args = swap.begin_args()
        if change == "same":
            args[args.index("--reference") + 1] = swap.references[OLD]
        if change in ("short", "texts"):
            path = tmp_path / "wrong.json"
            items = json.loads(open(swap.references[NEW], encoding="utf-8").read())["items"]
            items = [{"text": i["text"], "vector": i["vector"][:768]} for i in items] if change == "short" else items[:1]
            path.write_text(json.dumps({"items": items}), encoding="utf-8")
            args[args.index("--reference") + 1] = str(path)
        if change == "tokenizer":
            args[args.index("--tokenizer") + 1] = str(tmp_path / "none.json")
        if change == "long":
            args += ["--max-tokens", "3"]
        if change == "pack":
            await swap.db.owner.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('external-pack:x', '{\"status\": \"installing\"}')")
        if change == "store":
            swap.env["MODEL_SWAP_STORE"] = ""
        if change == "server":
            swap.server.model = NEW
        code, out = await swap.call(*args)
        assert code == 2 and said in out, out
        assert (await swap.record()).get("status") in (None, "closed")  # 적재가 멈춘 채로 남지 않음
        assert (await swap.models()).keys() == {OLD}
    run(go, documents=2)


def _kill_at(process, request):
    def on_request(count, texts):
        if count == request:
            process["now"].send_signal(signal.SIGKILL)
            time.sleep(0.3)
    return on_request


def test_killed_at_every_step_and_called_again(run, monkeypatch):
    async def go(swap):
        owner, before, process = swap.db.owner, await swap.vectors(), {}

        async def killed(args, request):
            swap.server.count, swap.server.on_request = 0, _kill_at(process, request)
            process["now"] = swap.start(*args)
            code = await asyncio.to_thread(process["now"].wait, 60)
            swap.server.on_request = None
            assert code == -signal.SIGKILL, process["now"].stdout.read()
            await asyncio.sleep(0.2)  # PG 가 끊긴 연결의 잠금을 놓을 때까지

        await owner.execute("SELECT pg_advisory_lock_shared($1, hashtext($2))", RECONCILE_LOCK, GATE_KEY)  # 돌고 있는 작업
        waiting = swap.start(*swap.begin_args())
        async with asyncio.timeout(20):
            while (await swap.record()).get("status") != "preparing":
                await asyncio.sleep(0.05)
        waiting.kill()
        await asyncio.to_thread(waiting.wait, 10)
        await owner.execute("SELECT pg_advisory_unlock_shared($1, hashtext($2))", RECONCILE_LOCK, GATE_KEY)

        with monkeypatch.context() as patch:  # 올린 뒤 기록하기 앞에서
            async def cut(*args):
                raise ConnectionError
            patch.setattr(backup, "fetch_backup", cut)
            assert (await swap.call(*swap.begin_args()))[0] == 1
        first = await swap.record()
        await swap.begin()
        assert [(await swap.record())[key] for key in ("swap_id", "stopped_at")] == [first["swap_id"], first["stopped_at"]]

        await swap.switch()
        await killed(["reembed"], 6)  # 둘째 쪽의 가운데
        middle = await swap.record()
        assert middle["status"] == "reembedding" and middle["after"] and 0 < middle["rewritten"] < len(before)
        assert (await swap.models()).keys() == {OLD, NEW}
        swap.server.passages.clear()
        await swap.ok("reembed")
        assert len(swap.server.passages) == len(before) - middle["rewritten"]  # 끝낸 판은 다시 하지 않음
        await killed(["finish"], 3)
        assert (await swap.record())["status"] == "reembedded"
        await swap.ok("finish")
        assert await swap.models() == {NEW: before.keys()}

        await swap.switch(OLD)
        with monkeypatch.context() as patch:
            real, calls = steps.Rewriter._write, []

            async def cut_second(self, *args):
                calls.append(1)
                if len(calls) == 2:
                    raise ConnectionError
                return await real(self, *args)
            patch.setattr(steps.Rewriter, "_write", cut_second)
            assert (await swap.call("restore", "--vector-channel-off"))[0] == 1
        middle = await swap.record()
        assert middle["status"] == "restoring" and 0 < middle["rewritten"] < len(before)
        await swap.ok("restore", "--vector-channel-off")
        assert await swap.vectors() == before
    run(go, documents=20)


def test_server_that_stops_or_goes_back_to_the_old_model_writes_nothing_wrong(run):
    async def go(swap):
        before = await swap.vectors()
        await swap.begin()
        await swap.switch()

        def stop(count, texts):
            swap.server.down = count >= 6
        swap.server.count, swap.server.on_request = 0, stop
        code, out = await swap.call("reembed")
        assert code == 1 and "같은 명령을 다시" in out
        swap.server.down, swap.server.on_request = False, None
        middle = (await swap.record())["rewritten"]
        assert 0 < middle < len(before) and "?" not in await swap.models()

        for passage in (1, 2):  # 묶음을 보내는 바로 그때, 서버가 조용히 옛 모델로 돌아감
            seen = []

            def back(count, texts):
                seen.extend(t for t in texts if t.startswith("passage: "))
                if texts[0].startswith("passage: ") and len({*seen}) > (passage - 1) * 32:
                    swap.server.model = OLD
            swap.server.on_request = back
            code, out = await swap.call("reembed")
            assert code == 2 and "값을 내지 않습니다" in out
            swap.server.on_request, swap.server.model = None, NEW
            done = (await swap.record())["rewritten"]
            assert len((await swap.models())[NEW]) == done  # 끝냈다고 적은 것만큼만 새 벡터이고, 옛 모델의 값을 새것으로 적지 않음
        await swap.ok("reembed")
        await swap.ok("finish")
        assert await swap.models() == {NEW: before.keys()}
    run(go, documents=30)


def test_finish_finds_an_old_vector_that_the_count_does_not(run):
    async def go(swap):
        owner = swap.db.owner
        await swap.begin()
        await swap.switch()
        await swap.ok("reembed")
        await owner.execute("UPDATE law_chunk SET embedding = $1::text::halfvec", str(vector_of(OLD, "옛 값")))  # 줄 수는 그대로
        code, out = await swap.call("finish")
        assert code == 2 and "이 모델의 벡터가 아닙니다" in out and (await swap.record())["status"] == "reembedding"
        await swap.ok("reembed")
        await add_version(owner, "IT-FIN-900", "v1.0", "active")  # 문을 거치지 않고 들어온 판
        code, out = await swap.call("finish")
        assert code == 2 and "지금 조각은" in out
        await swap.ok("reembed")
        await swap.ok("finish")
        assert (await swap.models()).keys() == {NEW}
    run(go, documents=2)


def test_way_back_for_versions_made_or_purged_after_the_swap(run):
    async def go(swap):
        owner, before = swap.db.owner, await swap.vectors()
        await swap.swapped()
        await add_version(owner, "IT-FIN-000", "v2.0", "archived", model=NEW)
        await add_version(owner, "IT-FIN-800", "v1.0", "active", model=NEW)
        # 퇴사자 폐기: 글을 가리고 벡터를 다시 계산함(16차 245줄). 옛 벡터에는 지운 글의 흔적이 있음
        gone = "IT-FIN-001::v1.0::c001"
        await owner.execute("UPDATE chunk_history SET content = '[퇴사자정보폐기]' WHERE chunk_id = $1", gone)
        await owner.execute("UPDATE document_version SET pii_purged_at = now() WHERE version_id = (SELECT version_id FROM chunk_history WHERE chunk_id = $1)", gone)
        await swap.switch(OLD)
        await swap.ok("restore", "--vector-channel-off")
        after = await swap.vectors()
        assert await swap.models() == {OLD: after.keys()}
        assert after[gone] != before[gone]
        assert {k: v for k, v in after.items() if k in before and k != gone} == {k: v for k, v in before.items() if k != gone}
    run(go, documents=4)


def test_broken_or_expired_backup_is_refused_before_the_work_stops(run, tmp_path):
    async def go(swap):
        await swap.swapped()
        path = next((tmp_path / "swap-store").rglob("chunk_vectors.parquet"))
        whole = path.read_bytes()
        os.chmod(path, 0o600)
        path.write_bytes(whole[: len(whole) // 2])
        code, out = await swap.call("restore", "--vector-channel-off")
        assert code == 2 and "깨져" in out and "--recompute" in out
        path.unlink()
        code, out = await swap.call("restore", "--vector-channel-off")
        assert code == 2 and "3일이 지나" in out and (await swap.record())["status"] == "finished"
        await swap.switch(OLD)
        await swap.ok("restore", "--vector-channel-off", "--recompute")
        assert (await swap.models()).keys() == {OLD}
    run(go, documents=3)


def test_backup_is_kept_for_three_days_and_then_deleted(run, tmp_path):
    async def go(swap):
        assert "`cleanup` 을 꼭" in await swap.begin()  # 폴더는 저절로 지우지 못함
        await swap.switch()
        await swap.ok("reembed")
        assert (await swap.call("cleanup"))[0] == 2
        await swap.ok("finish")
        code, out = await swap.call("cleanup")
        assert code == 2 and "까지는 되돌릴 수 있게" in out and stored_files(tmp_path) == KINDS
        taken = datetime.fromisoformat((await swap.record())["taken_at"]) - timedelta(days=3)
        await swap.db.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || jsonb_build_object('taken_at', $1::text)"
                                    " WHERE pipeline_name = 'embedding-swap'", taken.isoformat())
        await swap.ok("cleanup")
        assert stored_files(tmp_path) == set() and (await swap.record())["status"] == "closed"
    run(go, documents=1)


def test_only_one_command_and_only_the_pipeline_account(run):
    async def go(swap):
        await swap.begin()
        await swap.switch()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow(count, texts):
            loop.call_soon_threadsafe(started.set)
            time.sleep(0.2)
        swap.server.on_request = slow
        first = swap.start("reembed")
        await asyncio.wait_for(started.wait(), 20)
        code, out = await swap.call("reembed")
        assert code == 3 and "다른 교체 명령" in out
        assert await asyncio.to_thread(first.wait, 60) == 0
        swap.server.on_request = None
        swap.env["DATABASE_URL"] = swap.db.dsn("rag_batch")
        code, out = await swap.call("finish")
        assert code == 2 and "rag_pipeline" in out
        for role in ("rag_app", "rag_batch"):
            conn = await asyncpg.connect(swap.db.dsn(role))
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchval("SELECT fn_swap_embeddings('documents', '{}'::text[], '{}'::halfvec[])")
            await conn.close()
    run(go, documents=2)


def test_reference_command_makes_the_file_begin_takes(run, tmp_path):
    async def go(swap):
        swap.server.model = NEW
        out = tmp_path / "made.json"
        await swap.ok("reference", "--out", str(out), "--revision", "r1")
        swap.server.model = OLD
        args = swap.begin_args()
        args[args.index("--reference") + 1] = str(out)
        await swap.ok(*args)
        swap.references[NEW] = str(out)
        await swap.switch()
        await swap.ok("reembed")
        await swap.ok("finish")
    run(go, documents=1)


