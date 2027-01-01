"""퇴사자 폐기와 임베딩 모델 교체를 함께: 교체 중에는 폐기가 멈추고, 바꾼 뒤에는 새 모델로 다시 계산하며, 되돌리면 폐기한 판만 옛 모델로 다시 계산함."""
import asyncio
from types import SimpleNamespace

import pytest
from fakes import real_tokenizer_path
from formats_common import site
from job_logs import job_logs
from jobs_common import caller
from offboarding_common import EMAIL, Scene, connect
from storage_fakes import prepare_folder
from swap_common import NEW, OLD, EmbedServer, Swap
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.offboarding import embedding
from rag_pipeline.storage import S3Storage
from rag_shared.embed_tokens import load_tokenizer

__all__ = ["job_logs"]
LOAD = embedding.load_embedder


@pytest.fixture
def run(monkeypatch, capsys, tmp_path, job_logs):
    """`run(async fn(Scene, Swap))`: 퇴사한 사람의 값이 든 문서 하나와 들지 않은 문서 하나. 벡터는 옛 모델의 것."""
    def call(fn):
        async def go(s3, raw):
            bucket = raw + "-archive"
            s3.create_bucket(Bucket=bucket)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
            store = f"file://{prepare_folder(tmp_path / 'swap-store', 'swap')}"
            async with site(s3, raw, load_tokenizer(real_tokenizer_path()), limit_s=120) as s:
                dsn = s.pipe_pool._connect_args[0]
                db = SimpleNamespace(owner=s.owner, dsn=lambda role: dsn)
                with EmbedServer().running() as server:
                    k, swap = Scene(s, caller(db, monkeypatch, capsys), bucket, S3Storage(s3, raw), S3Storage(s3, bucket)), Swap(db, server, tmp_path, store, capsys)
                    connect(k, monkeypatch)
                    monkeypatch.setattr(embedding, "load_embedder", LOAD)  # 진짜로 이어 봄: 서버와 저장된 벡터의 모델을 모두 확인함
                    monkeypatch.setenv("RAW_BUCKET", raw)
                    monkeypatch.setenv("CHUNK_ARCHIVE_BUCKET", bucket)
                    await k.publish("IT-FIN-711", f"## 제1조 (문의)\n{EMAIL}으로 보낸다.\n\n## 제2조 (기한)\n14일 안에 한다.\n")
                    await k.publish("IT-FIN-712", "## 제1조 (정산)\n영수증을 붙여 정산한다.\n")
                    await k.leaves()
                    await k.setting()
                    await fn(k, swap)
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return call


def settings_of(swap, monkeypatch) -> None:
    """작업을 띄우는 쪽의 `EMBED_*` 를 교체 명령의 것과 같게."""
    for name, value in swap.env.items():
        if name.startswith("EMBED_"):
            monkeypatch.setenv(name, value)


def test_the_purge_waits_while_the_model_is_swapped(run, monkeypatch):
    async def go(k, swap):
        settings_of(swap, monkeypatch)
        await swap.begin()
        before = await swap.other_columns()
        assert await k.purge() == (3, 0, 0)
        assert await swap.other_columns() == before and await k.redactions() == 0 and await k.record() is None
        [intake] = await k.intakes("IT-FIN-711")
        assert k.original("IT-FIN-711", intake["object_version_id"]) and intake["original_gone_at"] is None
        await swap.ok("restore")  # 그만둠
        assert await k.purge() == (0, 1, 0)
        assert EMAIL not in await k.everything() and (await swap.models()).keys() == {OLD}
    run(go)


def test_after_the_swap_the_purge_uses_the_new_model_and_the_way_back_computes_it_again(run, monkeypatch):
    async def go(k, swap):
        settings_of(swap, monkeypatch)
        before = await swap.vectors()
        await swap.swapped()
        swap.server.model = OLD  # 설정을 고치지 않은 작업이 아직 떠 있는 옛 서버를 부름: 서버와 설정은 맞지만 저장된 벡터와 다름
        assert await k.purge() == (2, 0, 0)
        assert EMAIL in await k.everything() and await k.redactions() == 0
        swap.server.model = NEW
        settings_of(swap, monkeypatch)
        assert await k.purge() == (0, 1, 0)
        assert EMAIL not in await k.everything() and await swap.models() == {NEW: before.keys()}
        await swap.switch(OLD)
        await swap.ok("restore", "--vector-channel-off")
        after = await swap.vectors()
        assert await swap.models() == {OLD: before.keys()}  # 가린 글을 옛 모델로 계산한 것
        changed = {chunk_id for chunk_id in before if before[chunk_id] != after[chunk_id]}
        assert changed and all(chunk_id.startswith("IT-FIN-711") for chunk_id in changed)
    run(go)
