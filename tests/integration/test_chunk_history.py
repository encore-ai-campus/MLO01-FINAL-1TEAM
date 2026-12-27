"""v2.4 chunk_history 끝 조건(A·B·C·D·E·E′·F) 통합 시험."""
import asyncio
import base64
import hashlib
import json
from datetime import date
from uuid import UUID

import pytest
from readers import default_reader
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import (
    DOC,
    PURGE,
    archived_fixture,
    buckets,
    current_chunks,
    enqueue,
    history_chunks,
    one,
    outcome,
    prepare,
    shift_to_middle,
    tokenizer,
    upload,
    versions,
)
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import chunk_history, chunk_history_migrate, document_archive as archives, worker
from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage, archive_key, archive_uri
from rag_shared.current_version import today_kst
from rag_shared.version_header import render_header, split_header

__all__ = ["tokenizer"]


def test_promote_retags_for_grade_a_promotion_without_s3_or_embedding(tokenizer, monkeypatch):
    """P1-1: 같은 사전 판이어도 문서가 A급으로 승격된 뒤 되돌리면 concept_ids 가 비워지고 S3·임베딩 호출은 0."""
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            owner = db.owner
            await prepare(owner)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, knowledge_pack, allowed_depts)
                VALUES ('CH-PROMO-1', 'ch-v1', '정산표식', '합성 개념', 'base', ARRAY['ALL_EMP'])
            """)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=ArchiveStore(S3Storage(s3, bucket)))
            for idx, start in enumerate(("2024-01-01", "2025-01-01")):
                text = doc(
                    DOC,
                    title="출장비 정산",
                    start=start,
                    body=f"## 제1조\n정산표식 확인 본문 {idx} 입니다.\n",
                )
                j = await upload(pool, s3, raw, text)
                await one(task, pool)
                row = await outcome(owner, UUID(j.job_id))
                assert (row["outcome"], row["result_code"]) == ("done", None)

            rows = await versions(owner)
            v10, v11 = rows["v1.0"]["version_id"], rows["v1.1"]["version_id"]
            # 게시 뒤 v1.1 은 chunk 에만, 이전 현행 v1.0 은 chunk_history 에만 있음.
            before_v10 = await owner.fetch(
                "SELECT chunk_id, content, embedding::text AS emb, concept_ids, applied_dict_version "
                "FROM chunk_history WHERE version_id=$1 ORDER BY chunk_index",
                v10,
            )
            assert before_v10 and all("CH-PROMO-1" in r["concept_ids"] for r in before_v10)
            assert not await current_chunks(owner, v10)
            assert await current_chunks(owner, v11) and not await history_chunks(owner, v11)

            # 사전 판은 그대로 둔 채 문서만 A급으로 승격.
            await owner.execute(
                "UPDATE document SET security_level='A', allowed_depts=ARRAY['FIN']::text[] WHERE doc_id=$1",
                DOC,
            )

            s3_reads = []
            orig_get = s3.get_object

            def track_get(**kwargs):
                if kwargs.get("Bucket") == bucket:
                    s3_reads.append(kwargs)
                return orig_get(**kwargs)

            monkeypatch.setattr(s3, "get_object", track_get)
            embed_before = len(task.embedder.calls)

            jid = await enqueue(owner, app, v10, "rollback")
            await one(task, pool)
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, v10)
            assert len(task.embedder.calls) == embed_before
            assert s3_reads == []

            after_v10 = await owner.fetch(
                "SELECT chunk_id, content, embedding::text AS emb, concept_ids, applied_dict_version "
                "FROM chunk WHERE version_id=$1 ORDER BY chunk_index",
                v10,
            )
            assert not await history_chunks(owner, v10)
            assert await history_chunks(owner, v11) and not await current_chunks(owner, v11)
            assert [(r["chunk_id"], r["content"], r["emb"]) for r in after_v10] == [
                (r["chunk_id"], r["content"], r["emb"]) for r in before_v10
            ]
            assert all(r["concept_ids"] == [] for r in after_v10)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_reactivate_immediately_after_unpublish_retags_in_chunk_without_s3(tokenizer, monkeypatch):
    """재확인 P2-1: 급히 내리기 직후 E′ 실행 전에 되살리기를 누르면 chunk 제자리에서 세 열만 재계산(S3·임베딩 0)."""
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            owner = db.owner
            await prepare(owner)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, knowledge_pack, allowed_depts)
                VALUES ('CH-RETAG-1', 'ch-v1', '정산표식', '합성 개념', 'base', ARRAY['ALL_EMP'])
            """)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=ArchiveStore(S3Storage(s3, bucket)))
            j = await upload(pool, s3, raw, doc(DOC, title="출장비 정산", start="2024-01-01",
                                                body="## 제1조\n정산표식 확인 본문.\n"))
            await one(task, pool)
            v10 = (await outcome(owner, UUID(j.job_id)))["version_id"]
            before = await owner.fetch(
                "SELECT chunk_id, content, embedding::text AS emb, concept_ids FROM chunk WHERE version_id=$1 ORDER BY chunk_index",
                v10,
            )
            assert before and all("CH-RETAG-1" in r["concept_ids"] for r in before)

            # 서버 급히 내리기 시뮬레이션: 포인터 NULL + archived, 청크는 E′ 실행 전이라 chunk 에 그대로 남음.
            await owner.execute("UPDATE document_version SET version_status='archived', effective_to=$2 WHERE version_id=$1",
                                v10, today_kst())
            await owner.execute(
                "UPDATE document SET current_version_id=NULL, security_level='A', allowed_depts=ARRAY['FIN']::text[] WHERE doc_id=$1",
                DOC,
            )

            s3_reads = []
            orig_get = s3.get_object

            def track_get(**kwargs):
                if kwargs.get("Bucket") == bucket:
                    s3_reads.append(kwargs)
                return orig_get(**kwargs)

            monkeypatch.setattr(s3, "get_object", track_get)
            embed_before = len(task.embedder.calls)

            jid = await enqueue(owner, app, v10, "reactivate", end=date(2035, 1, 1))
            await one(task, pool)
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, v10)
            assert len(task.embedder.calls) == embed_before
            assert s3_reads == []

            after = await owner.fetch(
                "SELECT chunk_id, content, embedding::text AS emb, concept_ids FROM chunk WHERE version_id=$1 ORDER BY chunk_index",
                v10,
            )
            assert not await history_chunks(owner, v10)
            assert [(r["chunk_id"], r["content"], r["emb"]) for r in after] == [
                (r["chunk_id"], r["content"], r["emb"]) for r in before
            ]
            assert all(r["concept_ids"] == [] for r in after)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_restore_races_purge_backfill_and_archive_pin(tokenizer):
    """P1-2 경합 3종: (1) 정리 함수와 경합, (2) S3 경로 중 소급 유입, (3) 보관 고정 셋 채워짐."""
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        # (1) 되살리기/되돌리기와 정리 함수가 실제로 document FOR UPDATE 에서 엇갈려 대기하는 양방향 경합(P3-2).
        async def wait_pg_lock(owner_conn, waiter_pid, other_task):
            async with asyncio.timeout(3):
                while not await owner_conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid=$1 AND NOT granted)",
                    waiter_pid,
                ):
                    if other_task.done():
                        pytest.fail("lock contention did not occur in pg_locks")
                    await asyncio.sleep(0.02)

        # (1-a) 복원이 먼저 문서 행 잠금을 잡으면 정리 함수가 pg_locks 에서 기다린 뒤 승격된 현행 판을 건드리지 못한다.
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            await shift_to_middle(owner, rows)
            entered, release = asyncio.Event(), asyncio.Event()

            async def hold_restore_lock(conn, job, target):
                entered.set()
                await release.wait()

            task.hooks["in_restore_lock"] = hold_restore_lock
            jid = await enqueue(owner, app, low, "rollback")
            async with batch.acquire() as cleaner:
                restoring = asyncio.create_task(one(task, pool))
                purging = None
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    purging = asyncio.create_task(cleaner.fetchval(PURGE, DOC))
                    await wait_pg_lock(owner, cleaner.get_server_pid(), purging)
                    assert not purging.done()
                finally:
                    release.set()
                await restoring
                assert await purging == 0
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, low)
            assert await current_chunks(owner, low) == originals[low]
            assert not await history_chunks(owner, low)

        # (1-b) 정리 함수가 먼저 문서 행 잠금을 쥐고 지우면 복원이 pg_locks 에서 기다린 뒤 S3 경로로 안전하게 복원한다.
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            await shift_to_middle(owner, rows)
            jid = await enqueue(owner, app, low, "rollback")
            async with batch.acquire() as cleaner, pool.acquire() as worker_conn:
                async with cleaner.transaction():
                    assert await cleaner.fetchval(PURGE, DOC) == len(originals[low])
                    restoring = asyncio.create_task(task.run_once(worker_conn))
                    await wait_pg_lock(owner, worker_conn.get_server_pid(), restoring)
                    assert not restoring.done()
                assert await restoring
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, low)
            assert await current_chunks(owner, low) == originals[low]
            assert not await history_chunks(owner, low)

        # (2) S3 경로 도중 소급이 chunk_history 에 그 판을 넣어도 양표 중복 없이 승격한다.
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            saved_rows = await owner.fetch(
                "SELECT chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding, concept_ids, applied_dict_version "
                "FROM chunk_history WHERE version_id=$1 ORDER BY chunk_index",
                low,
            )
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])
            await shift_to_middle(owner, rows)

            async def simulate_backfill(conn, job, target):
                for r in saved_rows:
                    await owner.execute(
                        "INSERT INTO chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content,"
                        " tsv, embedding, concept_ids, applied_dict_version)"
                        " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                        r["chunk_id"], r["doc_id"], r["version_id"], r["chunk_index"], r["section_path"],
                        r["content"], r["tsv"], r["embedding"], r["concept_ids"], r["applied_dict_version"],
                    )

            task.hooks["before_restore_commit"] = simulate_backfill
            jid = await enqueue(owner, app, low, "rollback")
            await one(task, pool)
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, low)
            assert await current_chunks(owner, low) == originals[low]
            assert not await history_chunks(owner, low)

        # (3) 보관 대조가 chunk_archive_* 고정 셋을 채워도 거짓 SKIP:STATE_CHANGED 가 발생하지 않는다.
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=ArchiveStore(S3Storage(s3, bucket)))
            for idx in range(7):
                j = await upload(pool, s3, raw, doc(DOC, title="출장비 정산", start=f"{2020 + idx}-01-01",
                                                    body=f"## 제1조\n보관 경합 시험 {idx}.\n"))
                await one(task, pool)
                row = await outcome(owner, UUID(j.job_id))
                assert (row["outcome"], row["result_code"]) == ("done", None)
            rows = await versions(owner)
            low = rows["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", low)
            await shift_to_middle(owner, rows)
            assert (await versions(owner))["v1.0"]["chunk_archive_uri"] is None
            jid = await enqueue(owner, app, low, "rollback")
            # 큐 적재 뒤 복원 실행 전에 보관 대조가 고정 셋을 채움.
            await archives.reconcile_archives(pool, ArchiveStore(S3Storage(s3, bucket)))
            assert (await versions(owner))["v1.0"]["chunk_archive_version_id"] is not None
            await one(task, pool)
            assert tuple((await outcome(owner, jid)).values()) == ("done", None, low)
            assert await current_chunks(owner, low) and not await history_chunks(owner, low)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_demote_reconcile_moves_noncurrent_and_skips_rejected(tokenizer):
    """E′: chunk 에 남은 archived·pending_review 만 chunk_history 로 내리고 active·rejected 는 두며 멱등적이다."""
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            j1 = await upload(pool, s3, raw, doc(DOC, title="대조 문서", start="2024-01-01", body="## 제1조\n첫 판 본문.\n"))
            await one(task, pool)
            v1 = (await outcome(owner, UUID(j1.job_id)))["version_id"]
            j2 = await upload(pool, s3, raw, doc(DOC, title="대조 문서", start="2025-01-01", body="## 제1조\n둘째 판 본문.\n"))
            await one(task, pool)
            v2 = (await outcome(owner, UUID(j2.job_id)))["version_id"]

            # 워커 밖 상태 시뮬레이션: v1(archived) 을 chunk 로 되돌리고, pending_review·rejected 도 chunk 에 배치.
            await owner.execute(
                "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding,"
                " concept_ids, applied_dict_version) "
                "SELECT chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding,"
                " concept_ids, applied_dict_version FROM chunk_history WHERE version_id=$1",
                v1,
            )
            await owner.execute("DELETE FROM chunk_history WHERE version_id=$1", v1)
            v_pend = await owner.fetchval("""
                INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)
                VALUES ($1, 'v2.0', $2, repeat('2', 64), 'pending_review') RETURNING version_id
            """, DOC, render_header({"doc_id": DOC, "title": "대조 문서"}) + "대기 본문")
            v_rej = await owner.fetchval("""
                INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)
                VALUES ($1, 'v2.1', $2, repeat('3', 64), 'rejected') RETURNING version_id
            """, DOC, render_header({"doc_id": DOC, "title": "대조 문서"}) + "반려 본문")
            vec = str([1.0] + [0.0] * 1023)
            for tag, vid, text in (("v2.0", v_pend, "대기 본문"), ("v2.1", v_rej, "반려 본문")):
                await owner.execute(
                    "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                    " VALUES ($1,$2,$3,1,'제1조',$4,to_tsvector('simple',$4),$5::halfvec)",
                    f"{DOC}::{tag}::c001", DOC, vid, text, vec,
                )

            assert await chunk_history.reconcile_noncurrent_chunks(pool) == 2
            assert await current_chunks(owner, v2) and not await history_chunks(owner, v2)
            assert not await current_chunks(owner, v1) and await history_chunks(owner, v1)
            assert not await current_chunks(owner, v_pend) and await history_chunks(owner, v_pend)
            # rejected 는 옮기지 않고 정리 함수가 chunk 에서 직접 지운다.
            assert await current_chunks(owner, v_rej) and not await history_chunks(owner, v_rej)
            assert await batch.fetchval(PURGE, DOC) == 1
            assert not await current_chunks(owner, v_rej)
            # 멱등성 확인
            assert await chunk_history.reconcile_noncurrent_chunks(pool) == 0

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_document_view_keeps_chunk_location_when_version_moves_between_queries(tokenizer):
    """E: 원문 보기의 판 목록 조회와 BODY_SQL 사이에 판이 chunk -> chunk_history 로 옮겨져도 조각 위치를 잃지 않는다."""
    from rag_api.audit import later
    from rag_api.documents import service as doc_service
    from rag_api.settings.display import DisplaySettings
    from rag_api.shared.config import Config
    from rag_shared.auth_context import AuthContext
    from rag_shared.policy_settings import DEFAULTS
    from datetime import UTC, datetime

    class FakeEngine:
        cfg = Config(database_url="postgresql://unused")

        async def procedure_graph(self, *args, **kwargs):
            return []

    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await prepare(owner)
            await owner.execute("GRANT SELECT ON document, document_version, chunk, chunk_history, department TO rag_app")
            task = worker.Worker(pipe, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            j1 = await upload(pipe, s3, raw, doc(DOC, title="원문 이동 시험", start="2024-01-01",
                                                 body="## 제1조\n이동 중에도 찾을 문장입니다.\n"))
            await one(task, pipe)
            v1 = (await outcome(owner, UUID(j1.job_id)))["version_id"]
            chunk_id = f"{DOC}::v1.0::c001"

            # VERSIONS_SQL 직후, BODY_SQL 직전에 v1 청크를 chunk -> chunk_history 로 옮기는 래퍼.
            class MovingPool:
                def __init__(self, inner):
                    self.inner = inner

                async def fetch(self, sql, *args):
                    rows = await self.inner.fetch(sql, *args)
                    async with pipe.acquire() as conn, conn.transaction():
                        await chunk_history.demote_version_chunks(conn, DOC, v1)
                    return rows

                async def fetchrow(self, sql, *args):
                    return await self.inner.fetchrow(sql, *args)

                def acquire(self):
                    return self.inner.acquire()

            ctx = AuthContext(
                principal_type="user", user_id=UUID(int=9), status="ACTIVE", role="EMPLOYEE",
                dept_code="FIN", active_pack="it_service", snapshot_at=datetime.now(UTC),
            )
            res = await doc_service.view(
                FakeEngine(), MovingPool(app_pool), DisplaySettings({"FIN": "재무팀"}, DEFAULTS["document_review_cycle"], DEFAULTS["answer_evidence"], DEFAULTS["answer_texts"], DEFAULTS["search_tuning"]),
                DOC, None, chunk_id, default_reader(ctx), "tr-move-1", ip=None, today=today_kst(),
            )
            await later.drain()
            assert res.location is not None and res.location.found is True
            assert res.location.chunk_id == chunk_id
            assert "이동 중에도 찾을 문장입니다." in res.location.text

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_chunk_history_migrate_dry_run_backfill_and_idempotency(tokenizer, monkeypatch):
    """F: --dry-run 무변경, 내리기, 보관본/원문 소급(퇴사자 폐기·A급 머리말 보호), 범위 밖 제외, 건너뜀 사유, 재실행 멱등성."""
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            await owner.execute("""
                INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, knowledge_pack, allowed_depts)
                VALUES ('CH-MIG-1', 'mig-v1', '소급표식', '합성 소급 개념', 'base', ARRAY['ALL_EMP'])
            """)
            vec = str([1.0] + [0.0] * 1023)

            async def seed_doc(doc_id, *, level="C", depts=("ALL_EMP",)):
                await owner.execute("""
                    INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)
                    VALUES ($1, $2, 'official_policy', 1, 'base', 'FIN', $3::text[], $4)
                """, doc_id, f"제목 {doc_id}", list(depts), level)

            async def seed_ver(doc_id, tag, status, raw_md, *, current=False, old_years=0, pii_purged=False,
                               archive_uri=None, archive_ver=None, archive_sha=None):
                vid = await owner.fetchval("""
                    INSERT INTO document_version (
                        doc_id, doc_version, raw_markdown, content_hash, version_status,
                        created_at, pii_purged_at, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256
                    )
                    VALUES (
                        $1, $2, $3, repeat('a', 64), $4,
                        NOW() - make_interval(years => $5),
                        CASE WHEN $6 THEN NOW() END,
                        $7, $8, $9
                    ) RETURNING version_id
                """, doc_id, tag, raw_md, status, old_years, pii_purged, archive_uri, archive_ver, archive_sha)
                if current:
                    await owner.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", doc_id, vid)
                return vid

            def hdr(doc_id, *, level="C", depts=("ALL_EMP",), title=None):
                return render_header({
                    "doc_id": doc_id, "title": title or f"제목 {doc_id}", "doc_type": "official_policy",
                    "source_tier": 1, "knowledge_pack": "base", "dept_owner": "FIN",
                    "allowed_depts": list(depts), "security_level": level, "effective_from": "2024-01-01",
                })

            # Doc 1: chunk 에 남은 archived + pending_review 내리기 (열 값 보존 확인)
            await seed_doc("MIG-DEMOTE")
            d1_cur = await seed_ver("MIG-DEMOTE", "v1.1", "active", hdr("MIG-DEMOTE") + "## 제1조\n현행\n", current=True)
            d1_old = await seed_ver("MIG-DEMOTE", "v1.0", "archived", hdr("MIG-DEMOTE") + "## 제1조\n이전\n")
            d1_pnd = await seed_ver("MIG-DEMOTE", "v1.2", "pending_review", hdr("MIG-DEMOTE") + "## 제1조\n대기\n")
            for tag, vid, body, stamp in (
                ("v1.1", d1_cur, "현행", "cur-v1"),
                ("v1.0", d1_old, "이전", "old-v0"),
                ("v1.2", d1_pnd, "대기", "pnd-v0"),
            ):
                await owner.execute(
                    "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding, concept_ids, applied_dict_version)"
                    " VALUES ($1,'MIG-DEMOTE',$2,1,'제1조',$3,to_tsvector('simple',$3),$4::halfvec,ARRAY['KEEP'],$5)",
                    f"MIG-DEMOTE::{tag}::c001", vid, body, vec, stamp,
                )

            # Doc 2: 보존 범위 안 + 청크 없음 + 고정 S3 보관본 -> 보관본 소급
            await seed_doc("MIG-ARCHIVE")
            await seed_ver("MIG-ARCHIVE", "v1.1", "active", hdr("MIG-ARCHIVE") + "## 제1조\n현행\n", current=True)
            d2_old = await seed_ver("MIG-ARCHIVE", "v1.0", "archived", hdr("MIG-ARCHIVE") + "## 제1조\n원문\n")
            arch_payload = json.dumps({
                "version_id": str(d2_old), "doc_id": "MIG-ARCHIVE", "doc_version": "v1.0",
                "chunks": [{"chunk_id": "MIG-ARCHIVE::v1.0::c001", "chunk_index": 1,
                            "section_path": "보관절", "content": "소급표식 보관본 본문"}],
            }, ensure_ascii=False).encode()
            arch_sha = hashlib.sha256(arch_payload).hexdigest()
            put = await asyncio.to_thread(
                s3.put_object, Bucket=bucket, Key=archive_key(d2_old), Body=arch_payload,
                ChecksumSHA256=base64.b64encode(bytes.fromhex(arch_sha)).decode(),
            )
            await owner.execute(
                "UPDATE document_version SET chunk_archive_uri=$2, chunk_archive_version_id=$3, chunk_archive_sha256=$4 WHERE version_id=$1",
                d2_old, archive_uri(d2_old), put["VersionId"], arch_sha,
            )

            # Doc 3: 퇴사자 폐기 판 + S3 URI 잔존 -> S3 를 읽지 않고 가려진 raw_markdown 으로 소급
            await seed_doc("MIG-REDACTED")
            await seed_ver("MIG-REDACTED", "v1.1", "active", hdr("MIG-REDACTED") + "## 제1조\n현행\n", current=True)
            d3_old = await seed_ver(
                "MIG-REDACTED", "v1.0", "archived",
                hdr("MIG-REDACTED") + "## 제1조\n[가림완료] 소급표식 본문입니다.\n",
                pii_purged=True,
            )
            bad_s3 = json.dumps({
                "version_id": str(d3_old), "doc_id": "MIG-REDACTED", "doc_version": "v1.0",
                "chunks": [{"chunk_id": "MIG-REDACTED::v1.0::c001", "chunk_index": 1,
                            "section_path": "제1조", "content": "유출금지-원본PII"}],
            }, ensure_ascii=False).encode()
            bad_sha = hashlib.sha256(bad_s3).hexdigest()
            put_r = await asyncio.to_thread(
                s3.put_object, Bucket=bucket, Key=archive_key(d3_old), Body=bad_s3,
                ChecksumSHA256=base64.b64encode(bytes.fromhex(bad_sha)).decode(),
            )
            await owner.execute(
                "UPDATE document_version SET chunk_archive_uri=$2, chunk_archive_version_id=$3, chunk_archive_sha256=$4 WHERE version_id=$1",
                d3_old, f"s3://{bucket}/{archive_key(d3_old)}", put_r["VersionId"], bad_sha,
            )

            # Doc 4 (재확인 P2-2): 현행 문서는 C급이나 옛 판 머리말이 A급 -> 원문 소급 시 concept_ids 빈 배열
            await seed_doc("MIG-HEAD-A", level="C", depts=("ALL_EMP",))
            await seed_ver("MIG-HEAD-A", "v1.1", "active", hdr("MIG-HEAD-A") + "## 제1조\n현행\n", current=True)
            d4_old = await seed_ver(
                "MIG-HEAD-A", "v1.0", "archived",
                hdr("MIG-HEAD-A", level="A", depts=("FIN",)) + "## 제1조\n소급표식 A급 옛 본문.\n",
            )

            # Doc 5: 보존 범위 밖(최근 5판 밖 + 3년 경과) -> 소급 제외
            await seed_doc("MIG-OUTSIDE")
            await seed_ver("MIG-OUTSIDE", "v1.6", "active", hdr("MIG-OUTSIDE") + "## 제1조\n현행\n", current=True)
            for idx in range(1, 6):
                vid = await seed_ver("MIG-OUTSIDE", f"v1.{idx}", "archived", hdr("MIG-OUTSIDE") + f"## 제1조\n최근 {idx}\n")
                await owner.execute(
                    "INSERT INTO chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                    " VALUES ($1,'MIG-OUTSIDE',$2,1,'제1조','있음',to_tsvector('simple','있음'),$3::halfvec)",
                    f"MIG-OUTSIDE::v1.{idx}::c001", vid, vec,
                )
            d5_out = await seed_ver("MIG-OUTSIDE", "v1.0", "archived", hdr("MIG-OUTSIDE") + "## 제1조\n오래된 판\n", old_years=4)

            # Doc 6: 건너뜀 4종 (미고정 URI, 머리말 없음, 깨진 머리말, 빈 본문)
            await seed_doc("MIG-SKIPS")
            await seed_ver("MIG-SKIPS", "v2.0", "active", hdr("MIG-SKIPS") + "## 제1조\n현행\n", current=True)
            await seed_ver("MIG-SKIPS", "v1.4", "archived", hdr("MIG-SKIPS") + "## 제1조\n미고정\n",
                           archive_uri="s3://legacy/unpinned.json")
            await seed_ver("MIG-SKIPS", "v1.3", "archived", "머리말 없는 옛 본문")
            await seed_ver("MIG-SKIPS", "v1.2", "archived", "---\nallowed_depts: [broken\n---\n본문")
            await seed_ver("MIG-SKIPS", "v1.1", "archived", hdr("MIG-SKIPS") + "   \n")

            s3_keys_read = []
            orig_get = s3.get_object

            def track_get(**kwargs):
                s3_keys_read.append(kwargs.get("Key"))
                return orig_get(**kwargs)

            monkeypatch.setattr(s3, "get_object", track_get)
            embedder = CountingEmbedder()

            archive_store = ArchiveStore(S3Storage(s3, bucket))
            # 1) --dry-run: 아무것도 바꾸지 않고 임베더·S3 호출 0.
            async with pool.acquire() as conn:
                dry = await chunk_history_migrate.migrate_chunk_history(
                    conn, archive_store=archive_store, embedder=embedder, tok=tokenizer, dry_run=True,
                )
            assert dry.dry_run is True
            assert (dry.demoted, dry.backfilled_archive, dry.backfilled_raw, dry.skipped, dry.failed) == (2, 1, 2, 4, 0)
            assert embedder.calls == [] and s3_keys_read == []
            assert await owner.fetchval("SELECT count(*) FROM chunk WHERE doc_id='MIG-DEMOTE'") == 3
            assert await owner.fetchval("SELECT count(*) FROM chunk_history WHERE doc_id='MIG-ARCHIVE'") == 0

            # 2) 실제 이관 1회 실행.
            async with pool.acquire() as conn:
                first = await chunk_history_migrate.migrate_chunk_history(
                    conn, archive_store=archive_store, embedder=embedder, tok=tokenizer, dry_run=False,
                )
            assert (first.demoted, first.backfilled_archive, first.backfilled_raw, first.skipped, first.failed) == (2, 1, 2, 4, 0)
            assert {d["reason"] for d in first.skip_details} == {
                "unpinned_archive", "missing_header", "invalid_header", "empty_body",
            }
            # Doc 1: 현행만 chunk, 내린 판은 열 값 그대로 chunk_history
            assert await owner.fetchval("SELECT count(*) FROM chunk WHERE doc_id='MIG-DEMOTE'") == 1
            moved = await owner.fetch(
                "SELECT chunk_id, concept_ids, applied_dict_version FROM chunk_history WHERE doc_id='MIG-DEMOTE' ORDER BY chunk_id"
            )
            assert [(r["chunk_id"], r["concept_ids"], r["applied_dict_version"]) for r in moved] == [
                ("MIG-DEMOTE::v1.0::c001", ["KEEP"], "old-v0"),
                ("MIG-DEMOTE::v1.2::c001", ["KEEP"], "pnd-v0"),
            ]
            # Doc 2: 보관본 소급
            d2_rows = await owner.fetch(
                "SELECT section_path, content, concept_ids FROM chunk_history WHERE version_id=$1", d2_old
            )
            assert [(r["section_path"], r["content"], r["concept_ids"]) for r in d2_rows] == [
                ("보관절", "소급표식 보관본 본문", ["CH-MIG-1"]),
            ]
            # Doc 3: 퇴사자 폐기 판은 S3 를 절대 읽지 않고 가림된 원문으로 소급
            assert archive_key(d3_old) not in s3_keys_read
            d3_rows = await owner.fetch("SELECT content FROM chunk_history WHERE version_id=$1", d3_old)
            assert d3_rows and all("[가림완료]" in r["content"] and "유출금지-원본PII" not in r["content"] for r in d3_rows)
            # Doc 4 (P2-2): 옛 판 머리말 A급 -> concept_ids 빈 배열
            d4_rows = await owner.fetch("SELECT concept_ids FROM chunk_history WHERE version_id=$1", d4_old)
            assert d4_rows and all(r["concept_ids"] == [] for r in d4_rows)
            # Doc 5: 범위 밖 판은 소급하지 않음
            assert not await history_chunks(owner, d5_out, doc_id="MIG-OUTSIDE")

            # 3) 두 번째 실행: 멱등성(행 수·값 동일, 추가 임베딩 0).
            embed_after_first = len(embedder.calls)
            total_hist_before = await owner.fetchval("SELECT count(*) FROM chunk_history")
            async with pool.acquire() as conn:
                second = await chunk_history_migrate.migrate_chunk_history(
                    conn, archive_store=archive_store, embedder=embedder, tok=tokenizer, dry_run=False,
                )
            assert (second.demoted, second.backfilled_archive, second.backfilled_raw, second.skipped, second.failed) == (0, 0, 0, 4, 0)
            assert len(embedder.calls) == embed_after_first
            assert await owner.fetchval("SELECT count(*) FROM chunk_history") == total_hist_before

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_chunk_history_migrate_reports_state_changed_skip(tokenizer):
    """P3-4: 소급 임베딩 중 대상 판 상태(원문)가 바뀌면 커밋을 건너뛰고 state_changed 로 집계한다."""
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            await owner.execute("""
                INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)
                VALUES ('MIG-RACE', '경합 문서', 'official_policy', 1, 'base', 'FIN', ARRAY['ALL_EMP']::text[], 'C')
            """)
            hdr = render_header({
                "doc_id": "MIG-RACE", "title": "경합 문서", "doc_type": "official_policy",
                "source_tier": 1, "knowledge_pack": "base", "dept_owner": "FIN",
                "allowed_depts": ["ALL_EMP"], "security_level": "C", "effective_from": "2024-01-01",
            })
            cur = await owner.fetchval("""
                INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)
                VALUES ('MIG-RACE', 'v1.1', $1, repeat('a', 64), 'active') RETURNING version_id
            """, hdr + "## 제1조\n현행\n")
            await owner.execute("UPDATE document SET current_version_id=$1 WHERE doc_id='MIG-RACE'", cur)
            old = await owner.fetchval("""
                INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)
                VALUES ('MIG-RACE', 'v1.0', $1, repeat('b', 64), 'archived') RETURNING version_id
            """, hdr + "## 제1조\n소급 대상 본문\n")

            loop = asyncio.get_running_loop()
            base_embedder = CountingEmbedder()

            class MutatingEmbedder:
                def embed_passages(self, texts):
                    fut = asyncio.run_coroutine_threadsafe(
                        owner.execute(
                            "UPDATE document_version SET raw_markdown=$2 WHERE version_id=$1",
                            old, hdr + "## 제1조\n임베딩 도중 가림된 본문\n",
                        ),
                        loop,
                    )
                    fut.result(timeout=3)
                    return base_embedder.embed_passages(texts)

            async with pool.acquire() as conn:
                report = await chunk_history_migrate.migrate_chunk_history(
                    conn, embedder=MutatingEmbedder(), tok=tokenizer, dry_run=False,
                )
            assert (report.demoted, report.backfilled_archive, report.backfilled_raw, report.skipped, report.failed) == (0, 0, 0, 1, 0)
            assert report.skip_details == [{
                "doc_id": "MIG-RACE", "version_id": str(old), "doc_version": "v1.0", "reason": "state_changed",
            }]
            assert not await history_chunks(owner, old, doc_id="MIG-RACE")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_restore_pg_path_rejects_missing_header_like_s3_path(tokenizer):
    """P3-6: PG 승격 경로에서도 머리말이 없거나 깨진 판은 S3 경로와 동일하게 DATA:ARCHIVE_INVALID 로 실패한다."""
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=ArchiveStore(S3Storage(s3, bucket)))
            for idx, start in enumerate(("2024-01-01", "2025-01-01")):
                j = await upload(pool, s3, raw, doc(DOC, title="머리말 검증", start=start, body=f"## 제1조\n본문 {idx}\n"))
                await one(task, pool)
                row = await outcome(owner, UUID(j.job_id))
                assert (row["outcome"], row["result_code"]) == ("done", None)
            rows = await versions(owner)
            v10 = rows["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET raw_markdown='머리말 없는 옛 본문' WHERE version_id=$1", v10)
            jid = await enqueue(owner, app, v10, "rollback")
            await one(task, pool)
            res = await outcome(owner, jid)
            assert (res["outcome"], res["result_code"], res["version_id"]) == ("failed", "DATA:ARCHIVE_INVALID", None)
            assert await history_chunks(owner, v10) and not await current_chunks(owner, v10)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
