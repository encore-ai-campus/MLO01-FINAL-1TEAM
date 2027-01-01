"""Stage 3 worker behavior against disposable v2.4 service roles and RustFS."""
import asyncio
import base64
import hashlib
import json
from datetime import date
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import asyncpg
import httpx
import pytest
from company_rules import MANAGER_PUBLISHES
from integration_common import apply_increment, intake_basis
from openapi_check import check
from test_api_rate_limits import FIN, HR, isolated_db, role_pool, user
from test_ingest_reservation_recovery import rustfs
from test_pipeline_worker import REPLACES_WAITING, CountingEmbedder, doc, imported
from fakes import cut_by, real_tokenizer_path

from rag_api.feedback import detail
from rag_pipeline import document_archive as archives, worker
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.main import create_app
from rag_pipeline.storage import (
    ArchiveStore,
    OriginalStore,
    S3Storage,
    VersionRef,
    archive_key,
    archive_uri,
    check_store,
)
from rag_shared.auth_context import get_auth_context
from rag_shared.chunking import version_chunks
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.version_header import split_header

PURGE = "SELECT fn_purge_doc_chunks($1)"
DOC = "IT-FIN-975"
CURRENT_CHUNKS_SQL = """
SELECT chunk_id, chunk_index, section_path, content FROM chunk
WHERE version_id=$1 AND doc_id=$2 ORDER BY chunk_index, chunk_id
"""
GRANTS = """
GRANT INSERT ON document,document_version,chunk,knowledge_assertion TO rag_pipeline;
GRANT SELECT ON chunk,ontology_concept,knowledge_assertion TO rag_pipeline;
GRANT UPDATE (current_version_id,title,doc_type,source_tier,knowledge_pack,classification_method,sync_quarter,
    is_abandoned,abandoned_at,is_admin_review_needed,review_reason) ON document TO rag_pipeline;
GRANT UPDATE (version_status,effective_to,chunk_archive_uri) ON document_version TO rag_pipeline;
GRANT SELECT,INSERT ON pipeline_job TO rag_app;
REVOKE EXECUTE ON FUNCTION fn_redact_offboarded_version(uuid,text,varchar,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_redact_offboarded_version(uuid,text,varchar,text) TO rag_pipeline;
"""


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


async def buckets(s3, raw):
    bucket = raw + "-archive"
    await asyncio.to_thread(s3.create_bucket, Bucket=bucket)
    await asyncio.to_thread(s3.put_bucket_versioning, Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    return bucket


async def prepare(owner):
    await owner.execute(GRANTS)
    await apply_increment(owner, "20261208_02_document_archive_pin")
    await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', $1::jsonb)"
                        " ON CONFLICT (setting_key) DO NOTHING", MANAGER_PUBLISHES.model_dump_json())


async def one(worker_instance, pool):
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT session_user = 'rag_pipeline' AND current_user = 'rag_pipeline'")
        assert await worker_instance.run_once(conn)


async def upload(pool, s3, raw, text, doc_id=DOC, uploader=FIN, *, is_batch=False):
    intake = PgIntake(pool)
    data = text.encode()
    j = Job(str(uuid4()), str(uploader), doc_id, f"s3://{raw}/{doc_id}.md", None,
            hashlib.sha256(data).hexdigest(), str(uuid4()), trace_id="adm-fixture", requires_review=is_batch)
    if is_batch:
        j.intake_id = str(uuid5(NAMESPACE_URL, j.job_id))
    basis = await intake_basis(pool, uploader, doc_id)
    async with intake.upload_session(j.job_id) as session:
        await session.reserve(j.job_id, doc_id, uploader=j.uploader, new_doc=False, trace_id=j.trace_id,
                              reservation=Reservation(j.intake_id, "official_policy", [], requires_review=is_batch, **basis))
        await session.prepare_put(j.job_id, j.sha256, len(data))
        result = await asyncio.to_thread(s3.put_object, Bucket=raw, Key=f"{doc_id}.md", Body=data)
        j.object_version = result["VersionId"]
        await session.record_intake(j, source_type="official_policy", detail={}, ip=None)
    return j


async def versions(owner, doc_id=DOC):
    return {row["doc_version"]: row for row in await owner.fetch(
        "SELECT * FROM document_version WHERE doc_id=$1 ORDER BY fn_parse_doc_version_key(doc_version)", doc_id)}


async def current_chunks(owner, vid, doc_id=DOC):
    if vid is None:
        return []
    return [dict(row) for row in await owner.fetch(CURRENT_CHUNKS_SQL, vid, doc_id)]


async def history_chunks(owner, vid, doc_id=DOC):
    if vid is None:
        return []
    return [dict(row) for row in await owner.fetch(archives.CHUNKS_SQL, vid, doc_id)]


async def chunks(owner, vid, doc_id=DOC):
    return await current_chunks(owner, vid, doc_id) + await history_chunks(owner, vid, doc_id)


async def outcome(owner, job_id):
    return await owner.fetchrow("SELECT outcome,result_code,version_id FROM pipeline_job_result WHERE job_id=$1", job_id)


async def enqueue(owner, app, target, kind, end=None, **overrides):
    snapshot = await owner.fetchrow("""
        SELECT d.doc_id, d.current_version_id, d.security_level, d.allowed_depts, d.is_discoverable, v.effective_to
        FROM document d LEFT JOIN document_version v ON d.current_version_id = v.version_id WHERE d.doc_id=$1
    """, DOC)
    payload = {"kind": kind, "doc_id": DOC, "version_id": str(target),
               "current_version_id": str(snapshot["current_version_id"]) if snapshot["current_version_id"] else None,
               "security_level": snapshot["security_level"], "allowed_depts": snapshot["allowed_depts"],
               "is_discoverable": snapshot["is_discoverable"], "current_effective_to": snapshot["effective_to"],
               "effective_to": end, **overrides}
    assert await app.fetchval("SELECT session_user = 'rag_app' AND current_user = 'rag_app'")
    job_id = uuid4()
    await app.execute("""
        INSERT INTO pipeline_job(job_id,job_type,job_status,doc_lineage_key,doc_id,target_version_id,restore_payload)
        VALUES($1,'restore','pending',$2,$2,$3,$4)
    """, job_id, DOC, target, json.dumps(payload, default=str))
    return job_id


async def hidden_restore(pool, job_id):
    app = create_app()
    app.state.intake = PgIntake(pool)
    app.state.active_pack = "it_service"

    async def authenticate():
        return user(role="ADMIN")

    app.dependency_overrides[get_auth_context] = authenticate
    route = f"/admin/v1/ingestion/uploads/{job_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
        for path in (route, route + "/events"):
            response = await http.get(path)
            check(app, response)
            assert response.status_code == 404 and response.json()["error"]["code"] == "NOT_FOUND"


async def archived_fixture(owner, pool, s3, raw, bucket, tok):
    """7개 판(v1.0~v1.6)을 게시하고 v1.0만 3년 경과·최근 5판 밖으로 만들어 S3 보관 고정한다."""
    await owner.execute(
        "INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', $1::jsonb)"
        " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value",
        MANAGER_PUBLISHES.model_dump_json(),
    )
    archive_store = ArchiveStore(S3Storage(s3, bucket))
    task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tok, archive_store=archive_store)
    originals = {}
    for index in range(7):
        effective = f"{2020 + index}-01-01"
        text = doc(DOC, title="출장비 정산 기준", start=effective,
                   body=f"## 제1조 (기준)\n출장비 정산 자료 {index}는 영수증과 함께 제출합니다.\n",
                   extra="step_next: [IT-FIN-976]\n")
        j = await upload(pool, s3, raw, text)
        await one(task, pool)
        saved = await outcome(owner, UUID(j.job_id))
        assert (saved["outcome"], saved["result_code"]) == ("done", None), saved
        originals[saved["version_id"]] = await current_chunks(owner, saved["version_id"])
    rows = await versions(owner)
    assert [rows[v]["chunk_archive_uri"] is not None for v in rows] == [False] * 7
    await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1",
                        rows["v1.0"]["version_id"])
    async with pool.acquire() as conn:
        assert await archives.archive_document(conn, archive_store, DOC)
    rows = await versions(owner)
    assert [rows[v]["chunk_archive_uri"] is not None for v in rows] == [True, False, False, False, False, False, False]
    assert await current_chunks(owner, rows["v1.6"]["version_id"]) == originals[rows["v1.6"]["version_id"]]
    assert not await history_chunks(owner, rows["v1.6"]["version_id"])
    for tag in ("v1.0", "v1.1", "v1.2", "v1.3", "v1.4", "v1.5"):
        vid = rows[tag]["version_id"]
        assert not await current_chunks(owner, vid)
        assert await history_chunks(owner, vid) == originals[vid]
    return task, rows, originals


async def shift_to_middle(owner, rows):
    """현행을 v1.6 -> v1.1로 옮겨 v1.0이 직전 판(rollback 허용 대상)이 되게 맞춘다."""
    from rag_pipeline.chunk_history import demote_version_chunks, promote_version_chunks
    from rag_pipeline.index_dictionary import lock_dictionary

    mid, high = rows["v1.1"]["version_id"], rows["v1.6"]["version_id"]
    async with owner.transaction():
        await lock_dictionary(owner)
        doc_row = await owner.fetchrow(
            "SELECT title, knowledge_pack, allowed_depts, security_level FROM document WHERE doc_id=$1 FOR UPDATE", DOC
        )
        await owner.execute("UPDATE document_version SET version_status='archived',effective_to=date '2026-12-31' WHERE version_id=$1", high)
        await demote_version_chunks(owner, DOC, high)
        head, _ = split_header(rows["v1.1"]["raw_markdown"])
        await promote_version_chunks(owner, DOC, mid, head, doc_row)
        await owner.execute("UPDATE document_version SET version_status='active',effective_to=NULL WHERE version_id=$1", mid)
        await owner.execute("UPDATE document SET current_version_id=$1 WHERE doc_id=$2", mid, DOC)


def test_real_archive_purge_rollback_and_reactivate(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low, mid, high = (rows[v]["version_id"] for v in ("v1.0", "v1.1", "v1.6"))
            assert await batch.fetchval("SELECT session_user = 'rag_batch' AND current_user = 'rag_batch'")
            for statement in ("UPDATE document SET title='x'", "DELETE FROM chunk_history"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await batch.execute(statement)
            low_row = rows["v1.0"]
            original_blob = await asyncio.to_thread(
                ArchiveStore(S3Storage(s3, bucket)).read_pinned,
                VersionRef(low_row["chunk_archive_uri"], low_row["chunk_archive_version_id"]),
                low_row["chunk_archive_sha256"],
            )
            assert archives.archive_chunks(original_blob, low, DOC, "v1.0") == originals[low]
            # 지금 규칙으로 다시 쪼갠 것이 워커가 보관한 것과 같은지는 SHA-256 으로(신고 상세의 정리된 근거)
            cut = version_chunks(low_row, cut_by(tokenizer))
            assert cut and detail._archive_sha256(low_row, cut) == low_row["chunk_archive_sha256"]
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])
            assert not await chunks(owner, low)
            assert await history_chunks(owner, mid) == originals[mid]
            assert await current_chunks(owner, high) == originals[high]

            await shift_to_middle(owner, rows)
            # 판의 머리말은 두 부서, 문서는 그 뒤 HR 로 좁힘: 되돌려도 문서의 좁은 값이 남음
            await owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'allowed_depts: [FIN]', 'allowed_depts: [FIN, HR]')")
            await owner.execute("UPDATE document SET allowed_depts=ARRAY['HR']::text[] WHERE doc_id=$1", DOC)

            rollback = await enqueue(owner, app, low, "rollback")
            with pytest.raises(asyncpg.UniqueViolationError):
                await enqueue(owner, app, low, "rollback")
            await hidden_restore(pool, rollback)
            await one(task, pool)
            assert tuple((await outcome(owner, rollback)).values()) == ("done", None, low)
            await hidden_restore(pool, rollback)
            assert await current_chunks(owner, low) == originals[low]
            assert not await history_chunks(owner, low)
            assert await history_chunks(owner, mid) == originals[mid]
            assert not await current_chunks(owner, mid)
            restored = await versions(owner)
            assert restored["v1.0"]["version_status"] == "active" and restored["v1.0"]["effective_to"] is None
            assert restored["v1.1"]["effective_to"] == today_kst()
            assert await owner.fetchval("SELECT allowed_depts FROM document WHERE doc_id=$1", DOC) == ["HR"]
            edges = await owner.fetch("SELECT evidence_version_id,allowed_depts FROM knowledge_assertion WHERE source_doc_id=$1 AND is_active", DOC)
            assert [tuple(r.values()) for r in edges] == [(low, ["HR"])]

            premature = await enqueue(owner, app, high, "reactivate", end=date(2035, 1, 1))
            await one(task, pool)
            assert (await outcome(owner, premature))["result_code"] == "SKIP:STATE_CHANGED"
            # v1.6 은 최근 5판 안이라 chunk_history 에 남아 있으며 재임베딩·S3 없이 승격된다.
            await owner.execute("UPDATE document_version SET version_status='archived',effective_to=date '2022-12-31' WHERE version_id=$1", low)
            await owner.execute("UPDATE document SET current_version_id=NULL WHERE doc_id=$1", DOC)
            assert await history_chunks(owner, high) == originals[high]
            embed_calls_before = len(task.embedder.calls)
            end = date(2035, 1, 1)
            recreate = await enqueue(owner, app, high, "reactivate", end=end)
            await one(task, pool)
            assert tuple((await outcome(owner, recreate)).values()) == ("done", None, high)
            assert len(task.embedder.calls) == embed_calls_before
            await hidden_restore(pool, recreate)
            assert await current_chunks(owner, high) == originals[high]
            assert not await history_chunks(owner, high)
            assert (await versions(owner))["v1.6"]["effective_to"] == end
            assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", DOC) == high
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action LIKE 'doc_rollback%' OR action LIKE 'doc_reactivate%'") == 0

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("case, expected", [
    ("missing", ("failed", "DATA:ARCHIVE_MISSING")),
    ("wrong_uri", ("failed", "DATA:ARCHIVE_INVALID")),
    ("corrupt", ("failed", "DATA:ARCHIVE_INVALID")),
    ("bad_payload", ("failed", "DATA:RESTORE_REQUEST")),
    ("acl_race", ("skipped", "SKIP:STATE_CHANGED")),
    ("pointer_race", ("skipped", "SKIP:STATE_CHANGED")),
    ("write_failure", ("failed", "OPS:PG_PERMISSION")),
])
def test_restore_guards_and_rolls_back_atomically(tokenizer, case, expected):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low, mid, high = (rows[v]["version_id"] for v in ("v1.0", "v1.1", "v1.6"))
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])
            await shift_to_middle(owner, rows)
            if case in ("missing", "corrupt"):
                key = archive_key(low)
                head = await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=key)
                await asyncio.to_thread(s3.delete_object, Bucket=bucket, Key=key, VersionId=head["VersionId"])
                if case == "corrupt":
                    data = json.dumps({"version_id": str(low), "doc_id": DOC, "doc_version": "v1.0",
                                       "chunks": [{**originals[low][0], "chunk_index": 2}]}).encode()
                    digest = hashlib.sha256(data)
                    malformed = await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=key, Body=data,
                                                        ChecksumSHA256=base64.b64encode(digest.digest()).decode())
                    await owner.execute("""
                        UPDATE document_version SET chunk_archive_version_id=$2, chunk_archive_sha256=$3 WHERE version_id=$1
                    """, low, malformed["VersionId"], digest.hexdigest())
            if case == "wrong_uri":
                await owner.execute("UPDATE document_version SET chunk_archive_uri=$2 WHERE version_id=$1",
                                    low, f"s3://{raw}/content/{low}.json")
            if case == "write_failure":
                await owner.execute("""
                    CREATE FUNCTION fixture_reject_restore() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        IF NEW.job_type='restore' AND NEW.outcome='done' THEN
                            RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='fixture write failure';
                        END IF;
                        RETURN NEW;
                    END $$;
                    CREATE TRIGGER fixture_reject_restore BEFORE INSERT ON pipeline_job_result
                    FOR EACH ROW EXECUTE FUNCTION fixture_reject_restore();
                """)
            original_embed = task._embed
            if case in ("acl_race", "pointer_race"):
                async def changed(conn, packed, vectors):
                    await original_embed(conn, packed, vectors)
                    # xact_start 는 안 됨: 쉬는 연결도 다른 DB 의 DDL 이 많으면 PostgreSQL 이 안에서 잠깐 채움(카탈로그 무효화 따라잡기)
                    assert await owner.fetchval("SELECT state FROM pg_stat_activity WHERE pid=$1", conn.get_server_pid()) == "idle"
                    if case == "acl_race":
                        await owner.execute("UPDATE document SET allowed_depts=ARRAY['HR']::text[] WHERE doc_id=$1", DOC)
                    else:
                        async with owner.transaction():
                            await owner.execute("UPDATE document_version SET version_status='archived' WHERE version_id=$1", mid)
                            await owner.execute("UPDATE document_version SET version_status='active',effective_to=NULL WHERE version_id=$1", high)
                            await owner.execute("UPDATE document SET current_version_id=$1 WHERE doc_id=$2", high, DOC)

                task._embed = changed
            extra = {"version_id": str(high)} if case == "bad_payload" else {}
            restore = await enqueue(owner, app, low, "rollback", **extra)
            await one(task, pool)
            result = await outcome(owner, restore)
            assert (result["outcome"], result["result_code"], result["version_id"]) == (*expected, None)
            assert not await chunks(owner, low)
            active = high if case == "pointer_race" else mid
            assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", DOC) == active
            assert (await versions(owner))["v1.0"]["version_status"] == "archived"

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


async def waiting_for_lock(owner, conn):
    async with asyncio.timeout(3):
        while not await owner.fetchval("SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=$1", conn.get_server_pid()):
            await asyncio.sleep(0.02)


def test_purge_waits_for_pointer_and_offboarding_row_locks(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low, high = rows["v1.0"]["version_id"], rows["v1.6"]["version_id"]

            async with batch.acquire() as cleaner:
                async with owner.transaction():
                    # 포인터가 v1.0 을 가리키도록 바꾸는 동안 정리 함수는 document FOR UPDATE 에서 대기한다.
                    await owner.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", DOC, low)
                    clearing = asyncio.create_task(cleaner.fetchval(PURGE, DOC))
                    await waiting_for_lock(owner, cleaner)
                assert await clearing == 0
                assert await history_chunks(owner, low) == originals[low]

                await owner.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", DOC, high)
                # 퇴사자 가림 규약(P2-2): 가림 트랜잭션은 document FOR UPDATE 를 먼저 잡는다.
                async with pool.acquire() as redactor, redactor.transaction():
                    await redactor.fetchval("SELECT 1 FROM document WHERE doc_id=$1 FOR UPDATE", DOC)
                    assert await redactor.fetchval("SELECT fn_redact_offboarded_version($1,$2,$3)", low, "[fixture redacted]", "0"*64)
                    cleaning = asyncio.create_task(cleaner.fetchval(PURGE, DOC))
                    await waiting_for_lock(owner, cleaner)
                # v2.4 fn_purge_doc_chunks 는 퇴사자 폐기(pii_purged_at) 판을 보관 JSON 삭제 뒤에도 chunk_history 에 보존한다.
                assert await cleaning == 0
                assert await history_chunks(owner, low) == originals[low]
            await shift_to_middle(owner, rows)
            restore = await enqueue(owner, app, low, "rollback")
            await one(task, pool)
            assert (await outcome(owner, restore))["result_code"] == "SKIP:PII_PURGED"

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_conditional_archive_and_late_put_after_offboarding(tokenizer, caplog, monkeypatch):
    from threading import Event

    from botocore.exceptions import ClientError

    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low, second = rows["v1.0"]["version_id"], rows["v1.1"]["version_id"]
            low_key = archive_key(low)
            immutable_version = (await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=low_key))["VersionId"]
            with pytest.raises(ClientError) as conflict:
                await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=low_key, Body=b"replacement", IfNoneMatch="*")
            assert conflict.value.response["ResponseMetadata"]["HTTPStatusCode"] == 412
            assert (await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=low_key))["VersionId"] == immutable_version

            # v1.7 게시로 v1.1 도 최근 5판 밖이 되게 하고 3년 경과 표시 -> 정리 대상 후보.
            j8 = await upload(pool, s3, raw, doc(DOC, title="출장비 정산 기준", start="2027-01-01",
                                                 body="## 제1조 (기준)\n출장비 정산 자료 7는 영수증과 함께 제출합니다.\n"))
            await one(task, pool)
            r8 = await outcome(owner, UUID(j8.job_id))
            assert (r8["outcome"], r8["result_code"]) == ("done", None)
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", second)

            started, release, wrote = Event(), Event(), Event()
            original_put = s3.put_object

            def late_put(**kwargs):
                started.set()
                assert release.wait(5)
                try:
                    return original_put(**kwargs)
                finally:
                    wrote.set()

            monkeypatch.setattr(s3, "put_object", late_put)
            monkeypatch.setattr(archives, "ARCHIVE_IO_TIMEOUT_S", 0.15)
            archive_store = ArchiveStore(S3Storage(s3, bucket))
            async with pool.acquire() as conn, pool.acquire() as probe:
                with caplog.at_level("WARNING"):
                    archiving = asyncio.create_task(archives.archive_version(conn, archive_store, DOC, second))
                    assert await asyncio.to_thread(started.wait, 3)
                    await asyncio.sleep(0.35)
                    assert not archiving.done()
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        await probe.fetchval(
                            "SELECT 1 FROM document_version WHERE doc_id=$1 AND version_id=$2 FOR UPDATE NOWAIT",
                            DOC, second,
                        )
                    release.set()
                    with pytest.raises(TimeoutError):
                        await archiving
                assert await asyncio.to_thread(wrote.wait, 3)
                assert await conn.fetchval("SELECT fn_redact_offboarded_version($1,$2,$3)", second, "[fixture redacted]", "0"*64)
                obj = await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=archive_key(second))
                assert obj["ContentLength"] > 0
                await archives.archive_document(conn, archive_store, DOC)
            assert any(getattr(r, "event", None) == "archive.put_unknown" and str(second) in r.getMessage() for r in caplog.records)
            assert (await versions(owner))["v1.1"]["chunk_archive_uri"] is None
            await batch.fetchval(PURGE, DOC)
            assert await history_chunks(owner, second) == originals[second]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("existing", [False, True])
def test_an_imported_version_waits_with_its_proposal_and_without_edges(tokenizer, existing):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, upload_review_policy=REPLACES_WAITING)
            if existing:
                j = await upload(pool, s3, raw, doc(DOC, start="2020-01-01"))
                await one(task, pool)
                init = await outcome(owner, UUID(j.job_id))
                assert (init["outcome"], init["result_code"]) == ("done", None)
            before = await owner.fetchrow("SELECT * FROM document WHERE doc_id=$1", DOC)
            visible_chunks = await current_chunks(owner, before["current_version_id"]) if before else []

            dept, level = ("FIN", "B") if existing else ("HR", "A")  # 있는 문서의 새 판은 문서의 값을 따름
            pending = []
            for sequence in (1, 2):
                j = await upload(pool, s3, raw, imported(DOC, f"## 제1조\n검수 중인 합성 지침 {sequence}. 연락처 010-0123-4567.\n", reason="sensitive_dept",
                                                         dept=dept, start="2020-01-01", extra=f"security_level: {level}\nstep_next: [IT-FIN-976]\n"), is_batch=True)
                await one(task, pool)
                r = await outcome(owner, UUID(j.job_id))
                assert (r["outcome"], r["result_code"]) == ("done", None) and (await PgIntake(pool).get(j.job_id)).status == "pending_review"
                pending.append(r["version_id"])
            current = await owner.fetchrow("SELECT * FROM document WHERE doc_id=$1", DOC)
            if existing:
                flags = {"is_admin_review_needed", "review_reason", "updated_at"}
                assert {k:v for k,v in dict(current).items() if k not in flags} == {
                    k:v for k,v in dict(before).items() if k not in flags}
                assert current["is_admin_review_needed"] and current["review_reason"] == "sensitive_dept"
            else:
                assert current["current_version_id"] is None and current["is_admin_review_needed"]
                assert current["classification_method"] == "auto_dict_rule" and current["review_reason"] == "sensitive_dept"
            rows = await owner.fetch("SELECT version_id,version_status,raw_markdown FROM document_version WHERE version_id=ANY($1)", pending)
            assert {r["version_id"]:r["version_status"] for r in rows} == dict(zip(pending, ("rejected","pending_review")))
            head, body = split_header(next(row for row in rows if row["version_status"] == "pending_review")["raw_markdown"])
            assert (head["dept_owner"], head["security_level"], head["allowed_depts"], head["confidence_score"], head["review_reason"]) == (
                dept, level, [dept], 0.4, "sensitive_dept")
            assert "연락처 010-0123-4567" in body
            assert next(row for row in rows if row["version_status"] == "rejected")["raw_markdown"].endswith("연락처 ●●●-●●●●-●●●●.")  # 새 판이 밀어낸 판도 반려
            assert not await owner.fetchval("SELECT EXISTS(SELECT 1 FROM knowledge_assertion WHERE evidence_version_id=ANY($1))", pending)
            assert await current_chunks(owner, current["current_version_id"]) == visible_chunks
            for vid in pending:
                assert not await current_chunks(owner, vid)
                assert bool(await history_chunks(owner, vid)) == (vid == pending[1])  # 걸린 자리가 있던 판은 반려될 때 조각을 지움

            manual = await upload(pool, s3, raw, doc(DOC, dept=current["dept_owner"], start="2022-01-01",
                                                    body="## 제1조\n수동 검토 종결"), uploader=FIN if existing else HR)
            await one(task, pool)
            published = await outcome(owner, UUID(manual.job_id))
            assert (published["outcome"], published["result_code"]) == ("done", None)
            after = await owner.fetchrow("SELECT * FROM document WHERE doc_id=$1", DOC)
            assert (after["is_admin_review_needed"], after["review_reason"], after["current_version_id"]) == (
                False, None, published["version_id"])
            assert tuple(after[k] for k in ("dept_owner", "security_level", "allowed_depts")) == tuple(
                current[k] for k in ("dept_owner", "security_level", "allowed_depts"))
            assert await owner.fetchval("SELECT count(*) FROM review_task WHERE target_id=$1", DOC) == 0
            assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id=$1", pending[-1]) == "rejected"

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_archive_readback_leaves_lock_free_and_rechecks_offboarding(tokenizer, monkeypatch):
    from threading import Event

    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            task, rows, _ = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            second = rows["v1.1"]["version_id"]
            j8 = await upload(pool, s3, raw, doc(DOC, title="출장비 정산 기준", start="2027-01-01",
                                                 body="## 제1조 (기준)\n출장비 정산 자료 7는 영수증과 함께 제출합니다.\n"))
            await one(task, pool)
            r8 = await outcome(owner, UUID(j8.job_id))
            assert (r8["outcome"], r8["result_code"]) == ("done", None)
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", second)

            await_read, release = Event(), Event()
            archive_store = ArchiveStore(S3Storage(s3, bucket))
            original_read = archive_store.read_pinned

            def held_read(*args):
                await_read.set()
                assert release.wait(3)
                return original_read(*args)

            monkeypatch.setattr(archive_store, "read_pinned", held_read)
            async with pool.acquire() as archiver, pool.acquire() as redactor:
                waiting = asyncio.create_task(archives.archive_version(archiver, archive_store, DOC, second))
                try:
                    assert await asyncio.to_thread(await_read.wait, 3)
                    assert await owner.fetchval("SELECT state FROM pg_stat_activity WHERE pid=$1", archiver.get_server_pid()) == "idle"
                    async with asyncio.timeout(2):
                        assert await redactor.fetchval("SELECT fn_redact_offboarded_version($1,$2,$3)",
                                                       second, "[fixture redacted]", "0"*64)
                finally:
                    release.set()
                    await waiting
            stored = (await versions(owner))["v1.1"]
            assert stored["chunk_archive_uri"] is None and stored["pii_purged_at"] is not None

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("replacement", ["same_hash", "different_content", "original_lost"])
def test_restore_reads_only_the_verified_rustfs_version(tokenizer, monkeypatch, replacement):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]
            vid, version, sha = low["version_id"], low["chunk_archive_version_id"], low["chunk_archive_sha256"]
            original = await asyncio.to_thread(
                ArchiveStore(S3Storage(s3, bucket)).read_pinned, VersionRef(low["chunk_archive_uri"], version), sha
            )
            assert await batch.fetchval(PURGE, DOC) == len(originals[vid])
            await shift_to_middle(owner, rows)
            payload = original
            if replacement == "different_content":
                changed = json.loads(payload)
                changed["chunks"][0]["content"] += " 다른 합성 문구"
                payload = json.dumps(changed, ensure_ascii=False).encode()
            key = archive_key(vid)
            another = await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=key, Body=payload,
                                              ChecksumSHA256=base64.b64encode(hashlib.sha256(payload).digest()).decode())
            assert another["VersionId"] != version
            if replacement == "original_lost":
                await asyncio.to_thread(s3.delete_object, Bucket=bucket, Key=key, VersionId=version)

            reads = []
            original_get = s3.get_object

            def tracked_get(**kwargs):
                if kwargs["Key"] == key:
                    reads.append(kwargs.get("VersionId"))
                return original_get(**kwargs)

            monkeypatch.setattr(s3, "get_object", tracked_get)
            jid = await enqueue(owner, app, vid, "rollback")
            await one(task, pool)
            result = await outcome(owner, jid)
            assert reads == [version]
            if replacement == "original_lost":
                assert (result["outcome"], result["result_code"]) == ("failed", "DATA:ARCHIVE_MISSING")
                assert not await chunks(owner, vid)
                assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", DOC) == rows["v1.1"]["version_id"]
            else:
                assert (result["outcome"], result["version_id"]) == ("done", vid)
                assert await current_chunks(owner, vid) == originals[vid]
                assert not await history_chunks(owner, vid)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_legacy_archive_uri_without_pin_is_preserved(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, originals = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            await owner.execute("""
                UPDATE document_version SET chunk_archive_version_id=NULL, chunk_archive_sha256=NULL WHERE version_id=$1
            """, low)
            # 고정 셋이 비어 있으면 정리 함수가 지우지 않는다.
            assert await batch.fetchval(PURGE, DOC) == 0
            assert await history_chunks(owner, low) == originals[low]
            # v2.4 규칙: rejected 판은 보관 고정 셋과 무관하게 정리 함수가 지운다.
            await owner.execute("UPDATE document_version SET version_status='rejected' WHERE version_id=$1", low)
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])
            assert not await chunks(owner, low)
            # 청크가 없는 미고정 보관 주소 판을 복원하면 SKIP:ARCHIVE_UNPINNED.
            await owner.execute("UPDATE document_version SET version_status='archived' WHERE version_id=$1", low)
            await shift_to_middle(owner, rows)
            jid = await enqueue(owner, app, low, "rollback")
            await one(task, pool)
            saved = await outcome(owner, jid)
            assert (saved["outcome"], saved["result_code"]) == ("skipped", "SKIP:ARCHIVE_UNPINNED")
            assert (await versions(owner))["v1.0"]["chunk_archive_version_id"] is None
            assert not await chunks(owner, low)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_archive_bucket_requires_versioning():
    async def go(s3, raw):
        await check_store(ArchiveStore(S3Storage(s3, raw)), timeout_s=archives.ARCHIVE_IO_TIMEOUT_S)
        cold = raw + "-unversioned"
        await asyncio.to_thread(s3.create_bucket, Bucket=cold)
        with pytest.raises(RuntimeError, match="판 ID 를 주지 않습니다"):
            await check_store(ArchiveStore(S3Storage(s3, cold)), timeout_s=archives.ARCHIVE_IO_TIMEOUT_S)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("at_lock", [False, True])
def test_reactivate_expiration_is_checked_again_under_lock(tokenizer, monkeypatch, at_lock):
    from datetime import timedelta

    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task, rows, _ = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            assert await batch.fetchval(PURGE, DOC) > 0
            async with owner.transaction():
                await owner.execute("UPDATE document_version SET version_status='archived' WHERE doc_id=$1 AND version_status='active'", DOC)
                await owner.execute("UPDATE document SET current_version_id=NULL WHERE doc_id=$1", DOC)
            end = today_kst()
            jid = await enqueue(owner, app, low, "reactivate", end=end)
            now = end if at_lock else end + timedelta(days=1)
            monkeypatch.setattr(worker, "today_kst", lambda: now)
            original_embed = task._embed
            embedded = False

            async def cross_midnight(conn, packed, vectors):
                nonlocal now, embedded
                await original_embed(conn, packed, vectors)
                embedded = True
                now = end + timedelta(days=1)

            task._embed = cross_midnight
            await one(task, pool)
            saved = await outcome(owner, jid)
            assert (saved["outcome"], saved["result_code"]) == ("skipped", "SKIP:STATE_CHANGED")
            assert embedded == at_lock
            assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", DOC) is None
            assert not await chunks(owner, low)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("quarterly", ["none", "flag_only", "separate", "closed", "already_closed"])
def test_review_flags_follow_pending_and_publication_transactions(tokenizer, quarterly):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, upload_review_policy=REPLACES_WAITING)
            first_job = await upload(pool, s3, raw, doc(DOC, start="2020-01-01"))
            await one(task, pool)
            first_row = await outcome(owner, UUID(first_job.job_id))
            assert (first_row["outcome"], first_row["result_code"]) == ("done", None)
            flagged = quarterly != "none"
            await owner.execute("""
                UPDATE document SET is_admin_review_needed=$2,
                    review_reason=$3 WHERE doc_id=$1
            """, DOC, flagged, "quarterly_overdue" if flagged else None)
            existing_task = None
            existing_status = "approved" if quarterly == "already_closed" else "pending"
            if quarterly in ("separate", "closed", "already_closed"):  # flag_only: 할 일 없이 표시만 있으면 표시가 꺼짐
                existing_task = await owner.fetchval("""
                    INSERT INTO review_task (task_type,target_type,target_id,status)
                    VALUES ('quarterly_overdue','document',$1,$2) RETURNING task_id
                """, DOC, existing_status)
            flag_query = "SELECT is_admin_review_needed,review_reason,current_version_id FROM document WHERE doc_id=$1"
            doc_query = "SELECT current_version_id, dept_owner, security_level, allowed_depts FROM document WHERE doc_id=$1"
            before = await owner.fetchrow(doc_query, DOC)
            current = before["current_version_id"]
            seen = []
            for next_reason in ("sensitive_dept", "low_confidence"):
                j = await upload(pool, s3, raw, imported(DOC, "## 제1조\n검수 대기 " + next_reason, reason=next_reason, start="2020-01-01"), is_batch=True)
                await one(task, pool)
                row = await outcome(owner, UUID(j.job_id))
                assert (row["outcome"], row["result_code"]) == ("done", None)
                seen.append(row["version_id"])
                assert tuple((await owner.fetchrow(flag_query, DOC)).values()) == (
                    True, next_reason, current)
                assert await owner.fetchrow(doc_query, DOC) == before
                assert await owner.fetchval("""
                    SELECT count(*) FROM review_task WHERE task_type='quarterly_overdue' AND target_type='document'
                      AND target_id=$1 AND status='pending'
                """, DOC) == int(quarterly in ("separate", "closed"))
                if existing_task and quarterly != "closed":
                    assert await owner.fetchval("SELECT status FROM review_task WHERE task_id=$1", existing_task) == existing_status

            if quarterly == "closed":
                async with owner.transaction():
                    await owner.fetchval("SELECT doc_id FROM document WHERE doc_id=$1 FOR UPDATE", DOC)
                    await owner.execute("""
                        UPDATE review_task SET status='approved' WHERE task_type='quarterly_overdue'
                          AND target_type='document' AND target_id=$1
                    """, DOC)

            commit = task._finish

            async def reject_commit(conn, job, status, code, vid):
                if status == "done":
                    raise asyncpg.InsufficientPrivilegeError("fixture rollback")
                await commit(conn, job, status, code, vid)

            task._finish = reject_commit
            broken = await upload(pool, s3, raw, doc(DOC, start="2022-01-01", body="## 제1조\n실패할 게시"))
            await one(task, pool)
            broken_row = await outcome(owner, UUID(broken.job_id))
            assert (broken_row["outcome"], broken_row["result_code"]) == ("failed", "OPS:PG_PERMISSION")
            assert tuple((await owner.fetchrow(flag_query, DOC)).values()) == (
                True, "low_confidence", current)
            assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id=$1", seen[-1]) == "pending_review"

            task._finish = commit
            normal = await upload(pool, s3, raw, doc(DOC, start="2022-01-01", body="## 제1조\n정상 새 게시"))
            await one(task, pool)
            published = await outcome(owner, UUID(normal.job_id))
            assert (published["outcome"], published["result_code"]) == ("done", None)
            open_quarterly = quarterly == "separate"
            assert tuple((await owner.fetchrow(flag_query, DOC)).values()) == (
                open_quarterly, "quarterly_overdue" if open_quarterly else None, published["version_id"])
            after = dict(await owner.fetchrow(doc_query, DOC))
            assert (after | {"current_version_id": current}) == dict(before)
            assert await owner.fetchval("SELECT count(*) FROM document_version WHERE version_id=ANY($1) AND version_status='rejected'", seen) == 2

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_failed_archive_candidate_does_not_block_the_next_version(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            for i in range(8):
                j = await upload(pool, s3, raw, doc(DOC, start=f"{2020 + i}-01-01", body=f"## 제1조\n보관 시험 {i}"))
                await one(task, pool)
                row = await outcome(owner, UUID(j.job_id))
                assert (row["outcome"], row["result_code"]) == ("done", None)
            rows = await versions(owner)
            broken, healthy = rows["v1.1"]["version_id"], rows["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = ANY($1)",
                                [broken, healthy])
            bad = b'{"fixture":"wrong archive"}'
            await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=archive_key(broken),
                                    Body=bad, ChecksumSHA256=base64.b64encode(hashlib.sha256(bad).digest()).decode())
            await archives.reconcile_archives(pool, ArchiveStore(S3Storage(s3, bucket)))
            saved = await versions(owner)
            assert saved["v1.1"]["chunk_archive_uri"] is None and saved["v1.1"]["chunk_archive_version_id"] is None
            assert saved["v1.0"]["chunk_archive_uri"] == archive_uri(healthy)
            assert saved["v1.0"]["chunk_archive_version_id"]
            assert saved["v1.2"]["chunk_archive_uri"] is None

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_same_lineage_can_publish_while_prior_archive_reads_back(tokenizer, monkeypatch):
    from threading import Event

    from rag_pipeline.reservation_locks import JOB_LOCK, try_advisory_lock, unlock_advisory

    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            archive_store = ArchiveStore(S3Storage(s3, bucket))
            first = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=archive_store)
            second = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer, archive_store=archive_store)

            async def queued(number):
                return await upload(pool, s3, raw, doc(DOC, start=f"{2020 + number}-01-01", body=f"## 제1조\n합성 내용 {number}"))

            for number in range(6):
                await queued(number)
                await one(first, pool)
            low = (await versions(owner))["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", low)
            original = await history_chunks(owner, low)
            j_arch, j_next = await queued(6), await queued(7)
            entered, release = Event(), Event()
            real_read = archive_store.read_pinned

            def delayed(ref, expected_sha256):
                if archive_store.matches_uri(low, ref.uri) and not entered.is_set():
                    entered.set()
                    assert release.wait(5)
                return real_read(ref, expected_sha256)

            monkeypatch.setattr(archive_store, "read_pinned", delayed)
            taking = asyncio.create_task(one(first, pool))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                arch_row = await outcome(owner, UUID(j_arch.job_id))
                assert (arch_row["outcome"], arch_row["result_code"]) == ("done", None)
                async with pool.acquire() as conn:
                    for namespace, key in ((JOB_LOCK, j_arch.job_id), (4, DOC)):
                        assert await try_advisory_lock(conn, namespace, key)
                        await unlock_advisory(conn, namespace, key)
                async with asyncio.timeout(3):
                    await one(second, pool)
                next_row = await outcome(owner, UUID(j_next.job_id))
                assert (next_row["outcome"], next_row["result_code"]) == ("done", None) and not taking.done()
            finally:
                release.set()
                await taking
            rows = await versions(owner)
            stored = rows["v1.0"]
            archive = await asyncio.to_thread(
                ArchiveStore(S3Storage(s3, bucket)).read_pinned,
                VersionRef(stored["chunk_archive_uri"], stored["chunk_archive_version_id"]),
                stored["chunk_archive_sha256"],
            )
            assert archives.archive_chunks(archive, low, DOC, "v1.0") == original
            assert (await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", DOC)) == rows["v1.7"]["version_id"]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_only_one_archive_cycle_can_scan_the_same_database(tokenizer, monkeypatch):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            for i in range(7):
                await upload(pool, s3, raw, doc(DOC, start=f"{2020 + i}-01-01", body=f"## 제1조\n보관 대조 {i}"))
                await one(task, pool)
            low = (await versions(owner))["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", low)
            entered, release = asyncio.Event(), asyncio.Event()
            scans, puts = [], []
            original_archive, original_put = archives.archive_document, s3.put_object

            async def paused(conn, store, document):
                scans.append(document)
                entered.set()
                await release.wait()
                return await original_archive(conn, store, document)

            def tracked_put(**params):
                puts.append(params["Key"])
                return original_put(**params)

            monkeypatch.setattr(archives, "archive_document", paused)
            monkeypatch.setattr(s3, "put_object", tracked_put)
            archive_store = ArchiveStore(S3Storage(s3, bucket))
            first = asyncio.create_task(archives.reconcile_archives(pool, archive_store))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                await asyncio.wait_for(archives.reconcile_archives(pool, archive_store), 0.5)
                assert scans == [DOC]
            finally:
                release.set()
                await first
            row = (await versions(owner))["v1.0"]
            assert puts == [archive_key(row["version_id"])] and row["chunk_archive_version_id"]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_rollback_and_reactivate_restore_doc_type_and_title_keeping_db_acl(tokenizer):
    """[이후 재검토 지점] rollback·reactivate 시 대상 판의 doc_type·title·source_tier·sync_quarter 복원, knowledge_pack·DB ACL/소관 유지."""
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            await upload(pool, s3, raw, doc(DOC, title="원래 공식 사규", doc_type="official_policy", start="2024-01-01"))
            await one(task, pool)
            v2_md = doc(
                DOC, title="변경된 표준 양식", doc_type="standard_template", start="2025-01-01",
                body="## 제1조\n변경된 표준 양식 내용입니다.\n",
            ).replace("source_tier: 1", "source_tier: 2")
            await upload(pool, s3, raw, v2_md)
            await one(task, pool)
            rows = await versions(owner)
            v1, v2 = rows["v1.0"]["version_id"], rows["v1.1"]["version_id"]
            await owner.execute("UPDATE document_version SET sync_quarter='2024-Q1' WHERE version_id=$1", v1)
            await owner.execute("UPDATE document_version SET sync_quarter='2025-Q4' WHERE version_id=$1", v2)
            # 판의 머리말은 두 부서, 문서는 그 뒤 HR 로 좁힘: 되돌려도 문서의 좁은 값이 남음
            await owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'allowed_depts: [FIN]', 'allowed_depts: [FIN, HR]')")
            await owner.execute(
                "UPDATE document SET allowed_depts=ARRAY['HR']::text[], is_discoverable=TRUE, sync_quarter='2025-Q4' WHERE doc_id=$1",
                DOC,
            )

            # Rollback v1.1 (standard_template, tier 2, 2025-Q4) -> v1.0 (official_policy, tier 1, 2024-Q1)
            rb = await enqueue(owner, app, v1, "rollback")
            await one(task, pool)
            rb_row = await outcome(owner, rb)
            assert (rb_row["outcome"], rb_row["result_code"]) == ("done", None)
            d = await owner.fetchrow(
                "SELECT title, doc_type, source_tier, sync_quarter, knowledge_pack,"
                " allowed_depts, dept_owner, security_level, is_discoverable"
                " FROM document WHERE doc_id=$1",
                DOC,
            )
            assert (
                d["title"], d["doc_type"], d["source_tier"], d["sync_quarter"], d["knowledge_pack"],
                list(d["allowed_depts"]), d["dept_owner"], d["security_level"], d["is_discoverable"],
            ) == ("원래 공식 사규", "official_policy", 1, "2024-Q1", "it_service", ["HR"], "FIN", "B", True)

            # Unpublish v1.0 then reactivate v1.1 -> restores v1.1 title/doc_type/source_tier/sync_quarter while keeping DB ACL
            await owner.execute("UPDATE document_version SET version_status='archived', effective_to=DATE '2025-12-31' WHERE version_id=$1", v1)
            await owner.execute("UPDATE document SET current_version_id=NULL WHERE doc_id=$1", DOC)
            re = await enqueue(owner, app, v2, "reactivate", end=date(2035, 1, 1))
            await one(task, pool)
            re_row = await outcome(owner, re)
            assert (re_row["outcome"], re_row["result_code"]) == ("done", None)
            d2 = await owner.fetchrow(
                "SELECT title, doc_type, source_tier, sync_quarter, knowledge_pack,"
                " allowed_depts, dept_owner, security_level, is_discoverable"
                " FROM document WHERE doc_id=$1",
                DOC,
            )
            assert (
                d2["title"], d2["doc_type"], d2["source_tier"], d2["sync_quarter"], d2["knowledge_pack"],
                list(d2["allowed_depts"]), d2["dept_owner"], d2["security_level"], d2["is_discoverable"],
            ) == ("변경된 표준 양식", "standard_template", 2, "2025-Q4", "it_service", ["HR"], "FIN", "B", True)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
