"""PIPE 가 보관 기간 설정(retention_policy)을 읽음: 기본값이면 지금과 같은 보관 · 이관 후보, 값을 바꾸면 재시작 없이 다음
바퀴부터 반영, 틀린 값이면 보관 대조만 그 바퀴를 건너뛰고(게시는 그대로) 이관 도구는 시작하지 않음."""
import asyncio
import json
import logging
from uuid import UUID

import pytest
from integration_common import drop_setting_checks
from pydantic import ValidationError
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import (DOC, PURGE, archived_fixture, buckets, history_chunks, one, outcome, prepare, tokenizer,
                                      upload, versions)
from test_pipeline_worker import CountingEmbedder, doc
from test_retention_policy import FIXTURE_SQL

from rag_pipeline import chunk_history_migrate, document_archive as archives, worker
from rag_pipeline.chunk_history_migrate import BACKFILL_CANDIDATES_SQL
from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage

__all__ = ["tokenizer"]

# 바꾸기 전(4f7e110f) 조건 그대로: 최근 5판 · 3년 고정
OLD_TOP5 = """SELECT prior.version_id FROM document_version prior WHERE prior.doc_id = d.doc_id
  AND prior.version_status = 'archived' AND prior.version_id IS DISTINCT FROM d.current_version_id
  ORDER BY fn_parse_doc_version_key(prior.doc_version) DESC, prior.created_at DESC LIMIT 5"""
OLD_PURGEABLE = f"""v.version_status = 'archived' AND v.version_id IS DISTINCT FROM d.current_version_id
  AND v.created_at < NOW() - INTERVAL '3 years' AND v.version_id NOT IN ({OLD_TOP5})"""
OLD_RETAINED = f"""v.version_status = 'archived' AND v.version_id IS DISTINCT FROM d.current_version_id
  AND (v.created_at >= NOW() - INTERVAL '3 years' OR v.version_id IN ({OLD_TOP5}))"""
OLD_ARCHIVE = f"""SELECT v.version_id FROM document_version v JOIN document d ON d.doc_id=v.doc_id
WHERE v.doc_id=$1 AND v.pii_purged_at IS NULL AND v.chunk_archive_uri IS NULL AND ({OLD_PURGEABLE})
  AND EXISTS (SELECT 1 FROM chunk_history c WHERE c.version_id=v.version_id AND c.doc_id=v.doc_id)"""
OLD_BACKFILL = f"""SELECT v.version_id FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.doc_id = $1 AND ({OLD_RETAINED})
  AND NOT EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.version_id AND c.doc_id = v.doc_id)
  AND NOT EXISTS (SELECT 1 FROM chunk_history ch WHERE ch.version_id = v.version_id AND ch.doc_id = v.doc_id)"""
DOCS = ("ret-a", "ret-b", "ret-c", "ret-d")
SET_SQL = """INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy', $1::jsonb)
ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1"""


def retention(versions_=5, years=3, quarters=4, days=90) -> str:
    return json.dumps({"chunk_keep_versions": versions_, "chunk_keep_years": years, "audit_db_keep_quarters": quarters,
                       "job_result_keep_days": days})


async def _tags(conn, sql, *args) -> set[str]:
    """후보 SQL 이 고른 판의 판 표기."""
    ids = [r["version_id"] for r in await conn.fetch(sql, *args)]
    return {r[0] for r in await conn.fetch("SELECT doc_version FROM document_version WHERE version_id = ANY($1::uuid[])", ids)}


def test_default_retention_keeps_the_pipe_candidates_and_a_changed_value_moves_them():
    async def go():
        async with isolated_db() as db:
            owner = db.owner
            await owner.execute(FIXTURE_SQL)
            # 보관 고정 전(후보가 되게) · 조각이 빠진 판(소급 후보가 되게)
            await owner.execute("UPDATE document_version SET chunk_archive_uri = NULL, chunk_archive_version_id = NULL,"
                                " chunk_archive_sha256 = NULL WHERE doc_id IN ('ret-a', 'ret-d')")
            await owner.execute("DELETE FROM chunk_history WHERE chunk_id = ANY($1::text[])",
                                ["ret-a::v8", "ret-a::v2", "ret-b::v1", "ret-d::v6"])

            async def candidates(keep):
                return ({d: await _tags(owner, archives.ARCHIVE_CANDIDATES_SQL, d, *keep) for d in DOCS},
                        {d: await _tags(owner, BACKFILL_CANDIDATES_SQL, d, *keep) for d in DOCS})

            old = ({d: await _tags(owner, OLD_ARCHIVE, d) for d in DOCS}, {d: await _tags(owner, OLD_BACKFILL, d) for d in DOCS})
            assert await candidates((5, 3)) == old
            assert old == ({"ret-a": {"v1", "v3", "v4", "v5"}, "ret-b": set(), "ret-c": {"v2"}, "ret-d": {"v1", "v2"}},
                           {"ret-a": {"v8"}, "ret-b": {"v1"}, "ret-c": set(), "ret-d": {"v6"}})
            archive_2_1, backfill_2_1 = await candidates((2, 1))
            assert archive_2_1["ret-a"] == {"v1", "v3", "v4", "v5", "v6", "v7"} and backfill_2_1["ret-a"] == set()
            async with role_pool(db, "rag_pipeline") as pool, pool.acquire() as conn:  # 서비스 계정으로 읽는 값
                assert (await archives.read_retention(conn)).chunk_keep_versions == 5  # 행 없음 = 기본값
                await owner.execute(SET_SQL, retention(2, 1))
                assert (await archives.read_retention(conn)).chunk_keep_years == 1

    asyncio.run(go())


def test_wrong_value_skips_archive_rounds_but_not_publishing_and_a_fixed_value_applies_next_round(tokenizer, caplog):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            await drop_setting_checks(owner, "retention_policy")  # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            await owner.execute(SET_SQL, retention(777))
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=ArchiveStore(S3Storage(s3, bucket)))
            with caplog.at_level(logging.WARNING):
                for index in range(3):
                    j = await upload(pool, s3, raw, doc(DOC, title="보관 기간", start=f"{2022 + index}-01-01",
                                                         body=f"## 제1조\n보관 기간 본문 {index}.\n"))
                    await one(task, pool)
                    assert (await outcome(owner, UUID(j.job_id)))["outcome"] == "done"
            assert [r.event for r in caplog.records if getattr(r, "event", "").startswith("archive.")] == [
                "archive.retention_invalid"] * 3
            invalid = [r for r in caplog.records if getattr(r, "event", None) == "archive.retention_invalid"]
            assert all(not hasattr(r, "user_id") and not hasattr(r, "actor") for r in invalid) and "777" not in caplog.text
            rows = await versions(owner)
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '2 years' WHERE version_id = $1",
                                rows["v1.0"]["version_id"])

            async def pinned():
                return [tag for tag, row in (await versions(owner)).items() if row["chunk_archive_uri"]]

            caplog.clear()
            with caplog.at_level(logging.WARNING):
                await archives.reconcile_archives(pool, ArchiveStore(S3Storage(s3, bucket)))  # 틀린 값: 이 바퀴는 건너뜀
            assert await pinned() == []
            assert [getattr(r, "event", None) for r in caplog.records] == ["archive.retention_invalid"]
            await owner.execute(SET_SQL, retention())  # 기본값: v1.0 은 최근 5판 안
            await archives.reconcile_archives(pool, ArchiveStore(S3Storage(s3, bucket)))
            assert await pinned() == []
            await owner.execute(SET_SQL, retention(1, 1))  # 재시작 없이 다음 바퀴: v1.0 은 1판 · 1년 밖
            await archives.reconcile_archives(pool, ArchiveStore(S3Storage(s3, bucket)))
            assert await pinned() == ["v1.0"]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_migration_tool_refuses_a_wrong_value_and_refills_purged_versions_after_the_value_grows(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            await drop_setting_checks(owner, "retention_policy")  # 틀린 값을 DB 에 직접 넣음(증분 20261223_02 전 DB 흉내)
            _, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])  # 기본값(5판 · 3년)으로 정리된 판
            embedder = CountingEmbedder()

            async def migrate(dry_run=False):
                async with pool.acquire() as conn:
                    return await chunk_history_migrate.migrate_chunk_history(
                        conn, archive_store=ArchiveStore(S3Storage(s3, bucket)), embedder=embedder, tok=tokenizer, dry_run=dry_run)

            total = await owner.fetchval("SELECT count(*) FROM chunk_history")
            await owner.execute(SET_SQL, '{"chunk_keep_versions": 10, "chunk_keep_years": 3, "audit_db_keep_quarters": 4}')
            with pytest.raises(ValidationError):
                await migrate()
            assert await owner.fetchval("SELECT count(*) FROM chunk_history") == total and embedder.calls == []
            await owner.execute(SET_SQL, retention())
            assert (await migrate(dry_run=True)).backfilled_archive == 0  # 기본값: 정리된 판은 범위 밖
            await owner.execute(SET_SQL, retention(10))
            report = await migrate()
            assert (report.backfilled_archive, report.backfilled_raw, report.failed) == (1, 0, 0)
            assert await history_chunks(owner, low) == originals[low]  # 늘린 값이면 S3 보관본에서 다시 채움

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
