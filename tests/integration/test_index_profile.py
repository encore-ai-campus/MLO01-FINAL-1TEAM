"""쪼개는 숫자의 설정(`index_profile`): 첫 사내 문서 조각 전까지만 바뀌고, 그 뒤로는 첫 조각 때 적은 값으로 쪼갬. 실제 `rag_app` · `rag_pipeline` 권한."""
import asyncio
import hashlib
import json
from uuid import UUID

import asyncpg
import pytest
from fakes import SIZES
from fakes_pack import add_vectors, document, law, write_pack
from integration_common import fake_vec, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import DOCUMENTS, world
from law_common import CountingEmbedder
from law_common import World as LawWorld
from storage_fakes import MemoryArchiveStore
from test_api_rate_limits import isolated_db
from test_knowledge_pack import read
from test_law_sync import BASE, CODE, LAW, TOKENIZER, Bench

from rag_pipeline import pack_store
from rag_pipeline.chunk_history_migrate import migrate_chunk_history
from rag_pipeline.index_profile import in_use, settle
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_store import apply_from_env, apply_pack
from rag_shared.chunking import archive_json
from rag_shared.index_lock import lock_index_profile

URL = "/admin/v1/settings/policies/index_profile"
LONG = "## 제1조 (목적)\n" + "\n\n".join(letter * 300 for letter in "가나다라")
SAVED = "SELECT metadata_json->'chunking'->>'target_max_chars' FROM pipeline_checkpoint WHERE pipeline_name = 'index-profile'"
LENGTHS = "SELECT array_agg(length(content) ORDER BY chunk_index) FROM chunk WHERE doc_id = $1"


def value(**sizes) -> dict:
    return {"chunking": SIZES.model_dump() | sizes}


async def save(w, version=0, **sizes):
    return await w.call("admin", "PUT", URL, {"version": version, "value": value(**sizes), "reason": "쪼개는 숫자를 바꿈"})


async def force(owner, **sizes) -> None:
    """설정 행만 바꿈(관리 API 의 409 를 거치지 않음)."""
    await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('index_profile', $1::jsonb)"
                        " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value(**sizes)))


def go(steps):
    async def run():
        async with world() as w:
            await w.owner.execute("DELETE FROM chunk_history; DELETE FROM chunk")
            await steps(w)
    asyncio.run(run())


def test_the_numbers_change_until_the_first_chunk_and_the_first_chunk_fixes_them():
    async def steps(w):
        assert await w.owner.fetchval(SAVED) is None
        status, out = await save(w, target_max_chars=650)
        assert status == 200 and out["value"] == value(target_max_chars=650) and out["version"] == 1, out
        await w.publish("FIN-1", body=LONG)
        assert await w.owner.fetchval(LENGTHS, "FIN-1") == [602, 602] and await w.owner.fetchval(SAVED) == "650"
        assert await w.refused("admin", "PUT", URL, {"version": 1, "value": value(), "reason": "되돌림"}) == (409, "REINDEX_REQUIRED")
        assert (await save(w, 1, target_max_chars=650))[0] == 200  # 바뀌는 것이 없는 저장
        assert len(await w.audits("policy_update")) == 2  # 막힌 저장은 남지 않음
        await w.owner.execute("INSERT INTO chunk_history SELECT * FROM chunk; DELETE FROM chunk")  # 지난 판의 조각만 남아도
        assert await w.refused("admin", "PUT", URL, {"version": 2, "value": value(), "reason": "되돌림"}) == (409, "REINDEX_REQUIRED")
        await w.owner.execute("DELETE FROM chunk_history")
        assert (await save(w, 2))[0] == 200
        await w.publish("FIN-2", body=LONG)
        assert await w.owner.fetchval(LENGTHS, "FIN-2") == [602, 602] and await w.owner.fetchval(SAVED) == "880"
    go(steps)


def test_with_chunks_the_recorded_numbers_win_over_the_setting():
    async def steps(w):
        await force(w.owner, target_max_chars=650)
        await w.publish("FIN-1", body=LONG)
        await force(w.owner, target_max_chars=310)
        await w.publish("FIN-2", body=LONG)
        assert await w.owner.fetchval(LENGTHS, "FIN-2") == [602, 602] and await w.owner.fetchval(SAVED) == "650"
        # 이 기록이 생기기 전에 쪼갠 조각: 그때는 기본값뿐이었음
        await w.owner.execute("DELETE FROM pipeline_checkpoint WHERE pipeline_name = 'index-profile'")
        await w.publish("FIN-3", body=LONG)
        assert await w.owner.fetchval(SAVED) == "880"
    go(steps)


def test_numbers_saved_while_the_first_document_is_being_split_are_used():
    async def steps(w):
        seen = []

        async def before_publish(conn, job, p):
            seen.append(len(p.chunks))
            if len(seen) == 1:
                assert (await save(w, target_max_chars=310))[0] == 200
        w.worker.hooks["before_publish"] = before_publish
        await w.publish("FIN-1", body=LONG)
        assert seen == [2, 4] and await w.owner.fetchval(LENGTHS, "FIN-1") == [300] * 4 and await w.owner.fetchval(SAVED) == "310"
    go(steps)


def test_a_save_waits_for_the_first_chunk_that_is_being_written():
    async def steps(w):
        async with w.pipe.acquire() as conn:
            async with conn.transaction():
                assert await settle(conn, SIZES)
                async with w.pipe.acquire() as other, other.transaction():  # 다른 워커는 기다리지 않음
                    await asyncio.wait_for(lock_index_profile(other, shared=True), 2)
                saving = asyncio.create_task(save(w, target_max_chars=650))
                await asyncio.sleep(0.5)
                assert not saving.done()
                await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level, sync_quarter)"
                                   " VALUES ('FIN-1', '시험', 'official_policy', 1, 'it_service', 'FIN', '{ALL_EMP}', 'C', '2026-Q4')")
                await conn.execute("INSERT INTO document_version (version_id, doc_id, doc_version, sync_quarter, raw_markdown, content_hash)"
                                   " VALUES ('00000000-0000-4000-8000-0000000000f1', 'FIN-1', 'v1.0', '2026-Q4', '-', repeat('a', 64))")
                await conn.execute("INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                                   " VALUES ('FIN-1::v1.0::c001', 'FIN-1', '00000000-0000-4000-8000-0000000000f1', 1, '장', '글', '', $1::halfvec)", str(fake_vec("글")))
            status, out = await asyncio.wait_for(saving, 5)
            assert (status, out["error"]["detail"]["reason"]) == (409, "REINDEX_REQUIRED")
    go(steps)


OLD_PIECES = "SELECT array_agg(length(content) ORDER BY chunk_index) FROM chunk_history WHERE doc_id = $1"


def test_the_import_of_old_versions_splits_by_the_numbers_in_use():
    async def steps(w):
        async def bring_back():
            async with w.pipe.acquire() as conn:
                report = await migrate_chunk_history(conn, embedder=w.worker.embedder, tok=w.worker.tok)
            assert (report.backfilled_raw, report.failed) == (1, 0), report
            return await w.owner.fetchval(OLD_PIECES, "FIN-1")
        await force(w.owner, target_max_chars=650)
        await w.publish("FIN-1", body=LONG)
        await w.publish("FIN-1", body="## 제1조 (목적)\n새 글.")
        await w.owner.execute("DELETE FROM chunk_history")
        await force(w.owner, target_max_chars=310)
        assert await bring_back() == [602, 602]  # 지금 판의 조각이 있음: 적힌 값
        await w.owner.execute("DELETE FROM chunk_history; DELETE FROM chunk")
        assert await bring_back() == [300] * 4 and await w.owner.fetchval(SAVED) == "310"
    go(steps)


def test_chunks_brought_back_from_the_archive_also_fix_the_numbers():
    """보관본은 다시 쪼개지 않지만, 그것이 첫 조각이면 그때의 값을 적음."""
    async def steps(w):
        store = w.worker.archive_store = MemoryArchiveStore()
        old = await w.publish("FIN-1", body=LONG)
        now = await w.publish("FIN-1", body="## 제1조 (목적)\n새 글.")
        kept = await w.owner.fetch("SELECT chunk_id, chunk_index, section_path, content FROM chunk_history WHERE version_id = $1 ORDER BY chunk_index", UUID(old))
        data = archive_json(old, "FIN-1", "v1.0", kept)
        ref = store.put_once(old, data, digest := hashlib.sha256(data).hexdigest())
        await w.owner.execute("UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = $3, chunk_archive_sha256 = $4 WHERE version_id = $1",
                              UUID(old), ref.uri, ref.version_id, digest)
        await w.owner.execute("DELETE FROM chunk_history; DELETE FROM chunk; DELETE FROM pipeline_checkpoint WHERE pipeline_name = 'index-profile'")
        await force(w.owner, target_max_chars=650)
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/FIN-1/rollback", {"current_version_id": now, "reason": "되돌림"})
        assert status == 202, out
        await w.run()
        assert await w.owner.fetchval(LENGTHS, "FIN-1") == [602, 602] and await w.owner.fetchval(SAVED) == "650"
    go(steps)


async def _pipeline(db):
    return await asyncpg.connect(db.dsn("rag_pipeline"), server_settings={"timezone": "Asia/Seoul"})


def test_a_pack_of_documents_is_split_by_the_numbers_of_the_company(tmp_path, monkeypatch):
    """담아 온 벡터는 규격대로 쪼갠 글의 것이라 다시 쪼갠 팩에는 쓰지 않음."""
    docs = [document("STD-FIN-901", body=LONG), document("STD-FIN-902", body=LONG)]
    write_pack(tmp_path, "knowledge", "common", docs=docs)
    add_vectors(tmp_path, "chunks.jsonl", [fake_vec(f"벡터 {n}") for n in range(sum(len(chunks) for _, chunks in docs))])
    pack, embedder = load_pack(tmp_path, tokenizer=TOKENIZER), CountingEmbedder()

    async def run():
        async with isolated_db() as db:
            await db.owner.execute("DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
            await force(db.owner, target_max_chars=310)
            for key, setting in {"RAG_PACK_DATABASE_URL": db.dsn("rag_pipeline"), "RAG_PACK_TARGET_DATABASE": db.name, "RAG_PACK_EMBED_BASE_URL": "http://127.0.0.1:1/v1"}.items():
                monkeypatch.setenv(key, setting)
            monkeypatch.setattr(pack_store, "_embedding_from_env", lambda tokenizer: embedder)
            changed = pack_store.cut_for_company(pack, TOKENIZER, SIZES.model_copy(update={"target_max_chars": 650}))
            conn = await _pipeline(db)
            try:
                with pytest.raises(InstallError, match="index_profile"):  # 다시 쪼갠 뒤에 숫자가 바뀜
                    await apply_pack(conn, changed, db.name, embedder_factory=lambda: embedder)
            finally:
                await conn.close()
            assert await db.owner.fetchval("SELECT count(*) FROM chunk") == 0 and await db.owner.fetchval(SAVED) is None
            embedder.texts.clear()
            assert (await apply_from_env(pack, TOKENIZER))["vectors"] == "computed"
            assert [await db.owner.fetchval(LENGTHS, doc_id) for doc_id in ("STD-FIN-901", "STD-FIN-902")] == [[300] * 4] * 2
            assert len(embedder.texts) == 8 and await db.owner.fetchval(SAVED) == "310"
            assert (await apply_from_env(pack, TOKENIZER))["status"] == "skipped"
    asyncio.run(run())


def test_a_pack_of_documents_fixes_the_numbers_and_a_law_pack_does_not(tmp_path):
    async def run():
        async with isolated_db() as db:
            await db.owner.execute("DELETE FROM pipeline_checkpoint; DELETE FROM data_sync_log")
            conn = await _pipeline(db)
            try:
                await apply_pack(conn, read(tmp_path / "law", pack_id="laws", kind="law", laws=[law()]), db.name, embedder_factory=CountingEmbedder)
                await force(db.owner, target_max_chars=650)
                assert await db.owner.fetchval("SELECT count(*) FROM law_chunk") == 1 and await db.owner.fetchval(SAVED) is None
                assert (await in_use(conn)).target_max_chars == 650
                await force(db.owner)
                await apply_pack(conn, read(tmp_path / "docs", docs=[document()]), db.name, embedder_factory=CountingEmbedder)
                await force(db.owner, target_max_chars=650)
                assert await db.owner.fetchval(SAVED) == "880" and await in_use(conn) == SIZES
            finally:
                await conn.close()
    asyncio.run(run())


def test_a_law_is_split_by_the_numbers_in_use_and_does_not_fix_them():
    async def run():
        async with isolated_db() as db:
            conn = await _pipeline(db)
            try:
                bench = Bench(conn, db.owner, db.name)
                await bench.clear()
                await force(db.owner, target_max_chars=310, tail_merge_max_chars=310, table_max_chars=310, heading_extra_chars=1)
                await bench.sync(LawWorld(LAW, BASE[:1], "2026-12-25"))
                assert await db.owner.fetchval("SELECT max(length(content)) FROM law_chunk WHERE doc_code = $1 AND content NOT LIKE '[상위 조문]%'", CODE) <= 311
                assert await db.owner.fetchval(SAVED) is None
            finally:
                await conn.close()
    asyncio.run(run())
