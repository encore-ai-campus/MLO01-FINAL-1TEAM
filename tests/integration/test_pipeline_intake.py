"""통합 적재 API 의 접수 기록(`PgIntake`)이 실제 스키마(15차 판)에서 큐 한 행 + `doc_upload` 를 한 트랜잭션으로 쓰고, 진행 상태를 큐에서 읽음."""
import json
import uuid

from rag_pipeline.ingestion import Job, PgIntake


def job(uploader, doc_id="IT-FIN-901", key=None) -> Job:
    return Job(str(uuid.uuid4()), str(uploader), doc_id, key or f"{doc_id}.md", "ver-1", "ab" * 32)


def test_record_intake_writes_queue_row_and_doc_upload_together(with_pool):
    async def go(pool):
        uploader = await pool.fetchval("SELECT user_id FROM user_account WHERE status = 'active' ORDER BY email LIMIT 1")
        intake, j = PgIntake(pool), job(uploader)
        await intake.record_intake(j, source_type="official_policy", detail={"raw_id": j.job_id, "trace_id": "adm-1"}, ip="10.0.0.1")
        q = await pool.fetchrow("SELECT * FROM document_ingest_queue WHERE raw_id = $1", uuid.UUID(j.job_id))
        a = await pool.fetchrow("SELECT * FROM auth_audit_log WHERE action = 'doc_upload' AND detail_json->>'raw_id' = $1", j.job_id)
        pending = await intake.pending_new(j.doc_id), await intake.pending_new("IT-FIN-999")
        got = await intake.get(j.job_id)
        await pool.execute("UPDATE document_ingest_queue SET process_status = 'failed', error_message = 'DATA:EMPTY_BODY TEMP:EMBED',"
                           " processed_at = NOW() WHERE raw_id = $1", uuid.UUID(j.job_id))
        failed = await intake.get(j.job_id)
        return uploader, q, a, pending, got, failed, await intake.get(str(uuid.uuid4())), await intake.get("not-a-uuid")
    uploader, q, a, pending, got, failed, missing, bad = with_pool(go)
    assert (q["doc_lineage_key"], q["source_type"], q["object_uri"], q["object_version_id"], q["file_hash"]) == (
        "IT-FIN-901", "official_policy", "IT-FIN-901.md", "ver-1", "ab" * 32)
    assert q["uploaded_by"] == uploader and q["process_status"] == "pending"  # 15차 3절
    assert a["actor_user_id"] == uploader and a["ip_address"] == "10.0.0.1" and json.loads(a["detail_json"])["trace_id"] == "adm-1"
    assert pending == (True, False)
    assert (got.status, got.uploader, got.doc_id, got.queue_position) == ("accepted", str(uploader), "IT-FIN-901", 0)
    assert (failed.status, failed.errors, failed.queue_position) == ("failed", ["DATA:EMPTY_BODY", "TEMP:EMBED"], None)
    assert failed.finished_at is not None and missing is None and bad is None
    assert got.accepted_at.endswith("+09:00") and failed.finished_at.endswith("+09:00")  # DB 의 UTC 값을 한국 시간으로 냄


def test_queue_row_is_rolled_back_when_doc_upload_fails(with_pool):
    """감사 없는 접수가 남지 않음(같은 트랜잭션). 감사 쓰기를 실패시키려고 IP 를 열 길이(64)보다 길게."""
    async def go(pool):
        uploader = await pool.fetchval("SELECT user_id FROM user_account WHERE status = 'active' ORDER BY email LIMIT 1")
        j = job(uploader, "IT-FIN-902")
        try:
            await PgIntake(pool).record_intake(j, source_type="official_policy", detail={}, ip="x" * 65)
        except Exception as e:
            err = type(e).__name__
        else:
            err = None
        return err, await pool.fetchval("SELECT count(*) FROM document_ingest_queue WHERE doc_lineage_key = 'IT-FIN-902'")
    err, rows = with_pool(go)
    assert err is not None and rows == 0


def test_status_follows_version_state_including_rejected(with_pool):
    """끝난 접수의 진행 상태는 판의 지금 상태: 검수 대기 → 반려되면 rejected, 게시 뒤 대체돼도 published(pipeline.md §3.3)."""
    async def go(pool):
        uploader = await pool.fetchval("SELECT user_id FROM user_account WHERE status = 'active' ORDER BY email LIMIT 1")
        v = await pool.fetchrow("SELECT version_id, version_status FROM document_version LIMIT 1")
        intake, j = PgIntake(pool), job(uploader, "IT-FIN-903")
        await intake.record_intake(j, source_type="official_policy", detail={"raw_id": j.job_id}, ip=None)
        await pool.execute("UPDATE document_ingest_queue SET process_status = 'processed', version_id = $2, processed_at = NOW()"
                           " WHERE raw_id = $1", uuid.UUID(j.job_id), v["version_id"])
        out = {}
        for state in ("pending_review", "rejected", "archived", "active"):
            await pool.execute("UPDATE document_version SET version_status = $2 WHERE version_id = $1", v["version_id"], state)
            out[state] = (await intake.get(j.job_id)).status
        await pool.execute("UPDATE document_version SET version_status = $2 WHERE version_id = $1", v["version_id"], v["version_status"])
        # 반려된 신규 문서를 03:00 정리가 지우면 큐 version_id 가 NULL(ON DELETE SET NULL) — 경계 계약 v2.1 4.13
        await pool.execute("UPDATE document_ingest_queue SET version_id = NULL WHERE raw_id = $1", uuid.UUID(j.job_id))
        out["purged"] = (await intake.get(j.job_id)).status
        return out
    out = with_pool(go)
    assert out == {"pending_review": "pending_review", "rejected": "rejected", "archived": "published", "active": "published",
                   "purged": "rejected"}


def test_record_intake_treats_lost_commit_reply_as_done(with_pool):
    """앞 시도가 커밋됐는데 응답을 잃은 경우: 같은 raw_id 로 다시 쓰면 유일 제약에 걸리지만 이미 있으므로 성공."""
    async def go(pool):
        uploader = await pool.fetchval("SELECT user_id FROM user_account WHERE status = 'active' ORDER BY email LIMIT 1")
        intake, j = PgIntake(pool), job(uploader, "IT-FIN-904")
        await intake.record_intake(j, source_type="official_policy", detail={"raw_id": j.job_id}, ip=None)
        await intake.record_intake(j, source_type="official_policy", detail={"raw_id": j.job_id}, ip=None)
        return await pool.fetchval("SELECT count(*) FROM document_ingest_queue WHERE raw_id = $1", uuid.UUID(j.job_id))
    assert with_pool(go) == 1

