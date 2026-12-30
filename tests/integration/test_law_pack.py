"""동기화한 DB → 법령 팩 → 다른 DB 에 설치 → 첫 동기화(실제 PG). 임베딩 서버와 법제처는 가짜."""
import argparse
import asyncio
import math
from contextlib import asynccontextmanager

import asyncpg
import pytest
from build_law_pack import build, write_files, write_manifest
from integration_common import fake_vec, keep_process_dictionary
from law_common import CountingEmbedder, LawGoKr, RuleWorld, World, day
from storage_fakes import MemoryLawRawStore
from test_api_rate_limits import isolated_db
from test_law_sync import TOKENIZER, _install, _old

from rag_pipeline.law.store import old_laws
from rag_pipeline.law.sync import LawTools, identify, sync_law
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_store import apply_pack

__all__ = ["keep_process_dictionary"]
ITEMS = [("2026-12-10", "2026-06-09", 100, ""), ("2027-01-01", "2026-04-07", 90, ""), ("2027-06-10", "2026-06-09", 101, "")]
ARGS = {"pack_id": "law", "version": "1", "model": "m", "model_revision": "r"}
LAWS = "SELECT law_version_id, doc_code, law_version, title, category, source_org, promulgated_date, effective_from, effective_to, content_markdown, status, collected_at FROM law_reference WHERE doc_code !~ '-P' ORDER BY 1"
CHUNKS = "SELECT law_chunk_id, law_version_id, chunk_index, section_path, content, tsv::text, embedding::text FROM law_chunk WHERE doc_code !~ '-P' ORDER BY 1"


def world():
    return LawGoKr(World("000100", list(ITEMS), "2026-12-25"), RuleWorld("777", ("2026-11-01", 1)))


async def sync(conn, source, embedder=None):
    tools = LawTools(conn, source, MemoryLawRawStore(), embedder or CountingEmbedder(), TOKENIZER, today=day("2026-12-25"))
    old = {}
    for law in await old_laws(conn):
        old.setdefault(await identify(source, law), []).append(law)
    source.calls.clear()
    return [await sync_law(number, tools, old=old.get(number, ())) for number in ("000100", "ADM-777")]


@asynccontextmanager
async def database():
    async with isolated_db() as db:
        await db.owner.execute("DELETE FROM law_reference; DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
        conn = await asyncpg.connect(db.dsn("rag_pipeline"), server_settings={"timezone": "Asia/Seoul"})
        try:
            yield db, conn
        finally:
            await conn.close()


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """(팩 폴더, 만든 DB 의 줄 · 청크). 한 번 만들어 같이 씀."""
    root = tmp_path_factory.mktemp("made") / "pack"

    async def go():
        async with database() as (db, conn):
            await sync(conn, world())
            args = argparse.Namespace(folder=root, **ARGS)
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))
                await build(args)
            again = root.with_name("again")
            write_manifest(again, args, (await write_files(conn, again))[1])
            assert {p.name: p.read_bytes() for p in root.iterdir()} == {p.name: p.read_bytes() for p in again.iterdir()}  # 같은 DB 면 같은 바이트
            with pytest.raises(FileExistsError):
                await write_files(conn, root)
            return await conn.fetch(LAWS), await conn.fetch(CHUNKS)
    return root, *asyncio.run(go())


async def install(db, conn, root, embedder=None):
    return await apply_pack(conn, load_pack(root, tokenizer=TOKENIZER), db.name, embedder_factory=embedder and (lambda: embedder))


def test_installed_without_an_embedding_server_it_equals_the_source_and_the_first_sync_adds_nothing(made):
    root, laws, chunks = made

    async def go():
        async with database() as (db, conn):
            done = await install(db, conn, root)
            assert done["status"] == "installed" and done["vectors"] == "pack (not compared: no embedding server)"
            assert await conn.fetch(LAWS) == laws and await conn.fetch(CHUNKS) == chunks and len(laws) == 4
            sources = await conn.fetch("SELECT DISTINCT source_type, raw_uri FROM law_reference ORDER BY 2")
            assert {r["source_type"] for r in sources} == {"pack"} and all(r["raw_uri"].startswith("https://www.law.go.kr/") for r in sources)
            first = await sync(conn, source := world())
            assert not any(o.added or o.switched or o.old_off for o in first)
            assert source.calls == ["versions 000100", "law 90", "law 101", "rule 777"]  # 앞날 판만 다시 받음
            assert (await install(db, conn, root))["status"] == "skipped"
            source.worlds["000100"].items.append(("2027-03-01", "2026-12-20", 95, ""))  # 팩을 만든 뒤의 개정
            added = (await sync(conn, source))[0].added
            assert added == ("20270301-95", "20270610-101.2")
    asyncio.run(go())


def test_the_first_sync_turns_off_the_rows_of_the_first_pack(made, tmp_path):
    root, laws, _ = made

    async def go():
        async with database() as (db, conn):
            bench = argparse.Namespace(conn=conn, name=db.name)
            await _install(bench, tmp_path, _old(1, 2))
            assert (await install(db, conn, root))["status"] == "installed"
            assert (await sync(conn, world()))[0].old_off == 2
            assert await conn.fetchval("SELECT count(*) FROM law_reference WHERE status = 'active'") == len(laws)
    asyncio.run(go())


class Broken(CountingEmbedder):
    """견줄 첫 글에는 맞는 값, 그 뒤에는 `NaN`."""
    def embed_passages(self, texts):
        return [*super().embed_passages(texts[:1]), *([math.nan] * 1024 for _ in texts[1:])]


class OtherModel(CountingEmbedder):
    def embed_passages(self, texts):
        super().embed_passages(texts)
        return [fake_vec(t[::-1] + "다른") for t in texts]


def test_the_embedding_server_decides_whether_the_vectors_are_used(made):
    root, _, chunks = made

    async def go():
        async with database() as (db, conn):
            down = CountingEmbedder()
            down.fail = True
            with pytest.raises(InstallError, match="comparing"):
                await install(db, conn, root, down)
            assert await conn.fetchval("SELECT count(*) FROM pipeline_checkpoint WHERE pipeline_name LIKE 'external-pack:%'") == 0
            same = CountingEmbedder()
            assert (await install(db, conn, root, same))["vectors"] == "pack" and len(same.texts) == 4 < len(chunks)
            assert await conn.fetch(CHUNKS) == chunks
        async with database() as (db, conn):
            other = OtherModel()
            done = await install(db, conn, root, other)
            assert done["vectors"].startswith("computed (pack vectors differ") and len(other.texts) == 4 + len(chunks)
            assert [r["embedding"] for r in await conn.fetch(CHUNKS)] != [r["embedding"] for r in chunks]
    asyncio.run(go())


def test_a_server_that_answers_nan_does_not_let_the_pack_vectors_through(made):
    root, *_ = made

    async def go():
        async with database() as (db, conn):
            with pytest.raises(InstallError, match="embedding response does not match"):  # 새로 계산하는 쪽을 골랐고, 그 값도 받지 않음
                await install(db, conn, root, Broken())
            assert await conn.fetchval("SELECT count(*) FROM law_chunk") == 0
    asyncio.run(go())


def test_an_interrupted_install_keeps_the_vector_source_it_began_with(made):
    root, _, chunks = made

    class Dies(OtherModel):
        def embed_passages(self, texts):
            self.fail = len(self.texts) >= 4 + 4  # 견주기 4개와 첫 법 다음에 서버가 죽음
            return super().embed_passages(texts)

    async def go():
        async with database() as (db, conn):
            with pytest.raises(InstallError, match="embedding failed"):
                await install(db, conn, root, Dies())
            before = await conn.fetchval("SELECT count(*) FROM law_chunk")
            assert 0 < before < len(chunks)
            with pytest.raises(InstallError, match="began with vectors from 'computed' and would continue with 'pack'"):
                await install(db, conn, root)
            assert await conn.fetchval("SELECT count(*) FROM law_chunk") == before
            assert (await install(db, conn, root, OtherModel()))["status"] == "installed"
    asyncio.run(go())
