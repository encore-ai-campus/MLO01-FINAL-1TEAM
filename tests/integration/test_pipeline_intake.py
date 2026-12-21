"""통합 적재 API 의 접수(`PgIntake`)가 v2.2 세 표(작업 · 접수 기록 · 작업 결과, 16차 3절)에서 예약 → 확정 · 포기를 하고,
진행 상태를 작업 → 결과 → 판 순서로 읽음(pipeline.md §3.1 9~11 · §3.2 · §3.3)."""
import asyncio
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import asyncpg
import httpx
import pytest
from integration_accounts import LOGIN
from openapi_check import check

from rag_pipeline import ingestion, intake_store
from rag_pipeline.ingestion import Job, PgIntake, Reservation, pg_lookup
from rag_pipeline.main import create_app
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.errors import ApiError

FIN = f"SELECT user_id FROM user_account WHERE login_id = '{LOGIN['fin']}'"


def job(uploader, doc_id="IT-FIN-901", key=None) -> Job:
    return Job(str(uuid.uuid4()), str(uploader), doc_id, key or f"s3://raw/{doc_id}.md", "ver-1", "ab" * 32, str(uuid.uuid4()), trace_id="adm-1")


async def prepared(intake: PgIntake, j: Job) -> None:
    await intake.reserve(j.job_id, j.doc_id, uploader=j.uploader, new_doc=True, trace_id=j.trace_id,
                         reservation=Reservation(j.intake_id, "official_policy", j.warnings))
    await intake.prepare_put(j.job_id, j.sha256, 1)


async def accepted(intake: PgIntake, j: Job, ip=None) -> None:
    async with intake.upload_session(j.job_id) as session:
        await prepared(session, j)
        await session.record_intake(j, source_type="official_policy", detail={"intake_id": j.intake_id, "trace_id": j.trace_id}, ip=ip)


def test_confirm_writes_intake_job_pending_and_doc_upload_together(with_pool):
    async def go(pool):
        uploader = await pool.fetchval(FIN)
        intake, j = PgIntake(pool), job(uploader)
        await prepared(intake, j)
        reserved = await pool.fetchrow("SELECT * FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id)), await intake.get(j.job_id)
        await intake.record_intake(j, source_type="official_policy", detail={"intake_id": j.intake_id, "trace_id": "adm-1"},
                                   ip="10.0.0.1")
        i = await pool.fetchrow("SELECT * FROM document_intake WHERE intake_id = $1", uuid.UUID(j.intake_id))
        q = await pool.fetchrow("SELECT * FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        a = await pool.fetchrow("SELECT * FROM auth_audit_log WHERE action = 'doc_upload' AND detail_json->>'intake_id' = $1", j.intake_id)
        got = await intake.get(j.job_id)
        await pool.execute("UPDATE pipeline_job SET job_status = 'processing' WHERE job_id = $1", uuid.UUID(j.job_id))
        processing = await intake.get(j.job_id)
        await pool.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        await pool.execute("INSERT INTO pipeline_job_result (job_id, job_type, intake_id, doc_lineage_key, outcome, result_code, error_message,"
                           " trace_id) VALUES ($1, 'ingest', $2, $3, 'failed', 'DATA:EMPTY_BODY', 'DATA:EMPTY_BODY TEMP:EMBED', 'adm-1')",
                           uuid.UUID(j.job_id), uuid.UUID(j.intake_id), j.doc_id)
        failed = await intake.get(j.job_id)
        return uploader, reserved, i, q, a, got, processing, failed, await intake.get(str(uuid.uuid4())), await intake.get("not-a-uuid")
    uploader, (r_row, r_view), i, q, a, got, processing, failed, missing, bad = with_pool(go)
    assert (r_row["job_status"], r_row["job_type"], r_row["intake_id"], r_row["doc_lineage_key"]) == ("reserved", "ingest", None, "IT-FIN-901")
    assert r_view is None  # 예약 중에는 job_id 를 아직 돌려주지 않아 조회되지 않음(§3.3)
    assert (i["kind"], i["via"], i["doc_lineage_key"], i["source_type"], i["object_uri"], i["object_version_id"], i["file_hash"]) == (
        "ingest", "upload", "IT-FIN-901", "official_policy", "s3://raw/IT-FIN-901.md", "ver-1", "ab" * 32)
    assert i["uploaded_by"] == uploader and i["trace_id"] == "adm-1" and i["sync_quarter"].startswith("20")
    assert (q["job_status"], str(q["intake_id"])) == ("pending", str(i["intake_id"]))
    assert all(q[col] is None for col in q.keys() if col.startswith("reservation_"))
    assert a["actor_user_id"] == uploader and a["ip_address"] == "10.0.0.1" and json.loads(a["detail_json"])["trace_id"] == "adm-1"
    assert (got.status, got.uploader, got.doc_id, got.queue_position, got.trace_id) == ("accepted", str(uploader), "IT-FIN-901", 0, "adm-1")
    assert processing.status == "processing" and processing.queue_position is None
    assert (failed.status, failed.errors, failed.queue_position) == ("failed", ["DATA:EMPTY_BODY", "TEMP:EMBED"], None)
    assert failed.finished_at is not None and missing is None and bad is None
    assert got.accepted_at.endswith("+09:00") and failed.finished_at.endswith("+09:00")  # DB 의 UTC 값을 한국 시간으로 냄


def test_queue_position_counts_pending_jobs_ahead(with_pool):
    async def go(pool):
        uploader, intake = await pool.fetchval(FIN), PgIntake(pool)
        jobs = [job(uploader, f"IT-FIN-91{n}") for n in range(3)]
        for j in jobs:
            await accepted(intake, j)
        out = [(await intake.get(j.job_id)).queue_position for j in jobs]
        await pool.execute("DELETE FROM pipeline_job WHERE job_id = ANY($1::uuid[])", [uuid.UUID(j.job_id) for j in jobs])
        return out
    first, second, third = with_pool(go)
    assert second == first + 1 and third == first + 2


def test_intake_and_pending_are_rolled_back_when_doc_upload_fails(with_pool):
    """감사 없는 접수가 남지 않음(같은 트랜잭션). 감사 쓰기를 실패시키려고 IP 를 열 길이(64)보다 길게. 작업은 reserved 로 남아 대조가 맡음."""
    async def go(pool):
        uploader, intake = await pool.fetchval(FIN), PgIntake(pool)
        j = job(uploader, "IT-FIN-902")
        j.warnings = ["WARN:UNKNOWN_KEY:redacted"]
        await prepared(intake, j)
        try:
            await intake.record_intake(j, source_type="official_policy", detail={}, ip="x" * 65)
        except Exception as e:
            err = type(e).__name__
        else:
            err = None
        return (err, await pool.fetchval("SELECT count(*) FROM document_intake WHERE doc_lineage_key = 'IT-FIN-902'"),
                await pool.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id)))
    err, intakes, status = with_pool(go)
    assert err is not None and intakes == 0 and status == "reserved"


def test_status_of_a_done_job_follows_version_state_and_other_outcomes(with_pool):
    """끝난 작업의 진행 상태는 판의 지금 상태: 검수 대기 → 반려되면 rejected, 게시 뒤 대체돼도 published. skipped · abandoned(§3.3)."""
    async def go(pool):
        uploader, intake = await pool.fetchval(FIN), PgIntake(pool)
        v = await pool.fetchrow("SELECT version_id, version_status FROM document_version LIMIT 1")
        j = job(uploader, "IT-FIN-903")
        j.warnings = ["WARN:UNKNOWN_KEY:redacted"]
        await accepted(intake, j)
        assert (await intake.get(j.job_id)).warnings == j.warnings
        await pool.execute("UPDATE pipeline_job SET job_status = 'processing' WHERE job_id = $1", uuid.UUID(j.job_id))
        assert (await intake.get(j.job_id)).warnings == j.warnings
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("INSERT INTO pipeline_job_result (job_id, job_type, intake_id, doc_lineage_key, outcome, version_id)"
                               " VALUES ($1, 'ingest', $2, $3, 'done', $4)", uuid.UUID(j.job_id), uuid.UUID(j.intake_id), j.doc_id,
                               v["version_id"])
            await conn.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        out = {}
        for state in ("pending_review", "rejected", "archived", "active"):
            await pool.execute("UPDATE document_version SET version_status = $2 WHERE version_id = $1", v["version_id"], state)
            got = await intake.get(j.job_id)
            out[state] = got.status
            assert got.warnings == j.warnings
        await pool.execute("UPDATE document_version SET version_status = $2 WHERE version_id = $1", v["version_id"], v["version_status"])
        s = job(uploader, "IT-FIN-905")
        s.warnings = ["WARN:PII_IN_REASON:phone_number"]
        await accepted(intake, s)
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("INSERT INTO pipeline_job_result (job_id, job_type, intake_id, doc_lineage_key, outcome, result_code)"
                               " VALUES ($1, 'ingest', $2, $3, 'skipped', 'SKIP:SUPERSEDED')", uuid.UUID(s.job_id), uuid.UUID(s.intake_id),
                               s.doc_id)
            await conn.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(s.job_id))
        skipped = await intake.get(s.job_id)
        assert skipped.warnings == s.warnings
        out["skipped"] = (skipped.status, skipped.errors)
        await pool.execute("UPDATE pipeline_job_result SET outcome = 'failed' WHERE job_id = $1", uuid.UUID(s.job_id))
        failed = await intake.get(s.job_id)
        assert failed.status == "failed" and failed.warnings == s.warnings
        return out, got
    out, got = with_pool(go)
    assert out == {"pending_review": "pending_review", "rejected": "rejected", "archived": "published", "active": "published",
                   "skipped": ("skipped", [])}
    assert got.doc_version is not None and got.version_id is not None and got.uploader is not None


def test_abandon_leaves_an_abandoned_result_and_no_job(with_pool):
    """S3 저장 실패(§3.1 10): 결과 abandoned + 작업 행 지움. 조회는 관리자만(올린 사람 기록 없음), failed + 결과 코드."""
    async def go(pool):
        uploader, intake = await pool.fetchval(FIN), PgIntake(pool)
        j = job(uploader, "IT-FIN-906")
        await intake.reserve(j.job_id, j.doc_id, uploader=j.uploader, new_doc=True, trace_id="adm-9")
        await intake.abandon(j.job_id, j.doc_id, "OPS:RAW_PUT_FAILED", "adm-9")
        r = await pool.fetchrow("SELECT * FROM pipeline_job_result WHERE job_id = $1", uuid.UUID(j.job_id))
        left = await pool.fetchval("SELECT count(*) FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        return r, left, await intake.get(j.job_id)
    r, left, got = with_pool(go)
    assert (r["outcome"], r["result_code"], r["doc_lineage_key"], r["intake_id"], r["trace_id"]) == (
        "abandoned", "OPS:RAW_PUT_FAILED", "IT-FIN-906", None, "adm-9")
    assert left == 0 and (got.status, got.errors, got.uploader, got.warnings) == ("failed", ["OPS:RAW_PUT_FAILED"], None, [])


@pytest.mark.parametrize("case, expected_calls, stored, http_status", [
    ("before_commit", 2, True, None),
    ("lost_reply", 2, True, None),
    ("exhausted", 4, False, 503),
    ("last_reply_lost", 4, True, 503),
])
def test_record_intake_retries_the_same_warnings(with_pool, monkeypatch, case, expected_calls, stored, http_status):
    monkeypatch.setattr(intake_store, "RETRY_DELAYS_S", (0, 0, 0))

    async def go(pool):
        uploader = await pool.fetchval(FIN)
        intake = PgIntake(pool)
        j = job(uploader, f"IT-FIN-D2-{case}")
        warnings = ["WARN:UNKNOWN_KEY:redacted", "WARN:PII_IN_REASON:phone_number"]
        j.warnings = warnings.copy()
        await prepared(intake, j)
        record = intake.finalize_intake
        audit_record = ingestion.audit.record
        calls = []

        async def audit_with_failure(*args):
            if case == "before_commit" and len(calls) == 1:
                raise asyncpg.SerializationError("합성 일시 오류")
            await audit_record(*args)

        monkeypatch.setattr(ingestion.audit, "record", audit_with_failure)

        async def record_with_failure(job, *args):
            calls.append((job.intake_id, job.warnings.copy()))
            attempt = len(calls)
            if case == "exhausted" or (case == "last_reply_lost" and attempt < 4):
                raise asyncpg.SerializationError("합성 일시 오류")
            await record(job, *args)
            if (case == "lost_reply" and attempt == 1) or case == "last_reply_lost":
                raise ConnectionResetError("합성 커밋 응답 유실")

        monkeypatch.setattr(intake, "finalize_intake", record_with_failure)
        try:
            await intake.record_intake(j, source_type="official_policy",
                                       detail={"intake_id": j.intake_id, "warnings": len(warnings)}, ip=None)
        except ApiError as exc:
            assert exc.http_status == http_status == 503 and exc.code == "SERVICE_UNAVAILABLE"
        else:
            assert http_status is None

        assert calls == [(j.intake_id, warnings)] * expected_calls
        assert await pool.fetchval("SELECT warnings FROM document_intake WHERE intake_id = $1", uuid.UUID(j.intake_id)) == (
            warnings if stored else None)
        assert await pool.fetchval("SELECT count(*) FROM auth_audit_log WHERE detail_json->>'intake_id' = $1", j.intake_id) == int(stored)
        view = await intake.get(j.job_id)
        if stored:
            assert view.status == "accepted" and view.warnings == warnings
        else:
            assert view is None
            assert await pool.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id)) == "reserved"

    with_pool(go)


def test_concurrent_new_documents_with_the_same_id_take_one_reservation(with_pool):
    """같은 문서 ID 의 새 문서 동시 접수(T5 입구): 계보 키 잠금으로 하나만 예약, 나머지 409. 새 판(new_doc=False)은 막지 않음."""
    async def go(pool):
        uploader, intake = str(await pool.fetchval(FIN)), PgIntake(pool)

        async def one():
            try:
                await intake.reserve(str(uuid.uuid4()), "IT-FIN-907", uploader=uploader, new_doc=True, trace_id="adm-1")
                return 202
            except ApiError as e:
                return e.http_status
        codes = await asyncio.gather(*(one() for _ in range(6)))
        await intake.reserve(str(uuid.uuid4()), "IT-FIN-907", uploader=uploader, new_doc=False, trace_id="adm-1")
        n = await pool.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_lineage_key = 'IT-FIN-907'")
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key = 'IT-FIN-907'")
        return sorted(codes), n
    codes, n = with_pool(go)
    assert codes == [202, 409, 409, 409, 409, 409] and n == 2


def test_doc_id_numbering_is_unique_under_concurrent_uploads_and_skips_unpublished_ids(with_pool):
    """자동 채번(명세 v0.5 2절): 동시 업로드에서 같은 번호가 나지 않음. 게시 전(작업 · 접수 기록 · 결과)의 번호와 문서 표의 번호를 모두 피함."""
    async def go(pool):
        uploader, intake = str(await pool.fetchval(FIN)), PgIntake(pool)
        await pool.execute("INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome) VALUES ($1, 'ingest', 'IT-QQ-004',"
                           " 'abandoned')", uuid.uuid4())
        await pool.execute("INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome) VALUES ($1, 'ingest', 'IT-QQ-0x9',"
                           " 'abandoned')", uuid.uuid4())
        got = await asyncio.gather(*(intake.reserve(str(uuid.uuid4()), "IT-QQ-000", uploader=uploader, new_doc=True, trace_id="adm-1",
                                                    assign="IT-QQ-") for _ in range(8)))
        other = await intake.reserve(str(uuid.uuid4()), "STD-QQ-000", uploader=uploader, new_doc=True, trace_id="adm-1", assign="STD-QQ-")
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key LIKE 'IT-QQ-%' OR doc_lineage_key LIKE 'STD-QQ-%'")
        return sorted(got), other
    got, other = with_pool(go)
    assert got == [f"IT-QQ-{n:03d}" for n in range(5, 13)] and other == "STD-QQ-001"


def test_confirm_after_the_reservation_is_gone_writes_nothing(with_pool):
    """대조가 오래된 reserved 를 포기한 뒤 늦게 온 확정: 접수 기록 · 감사를 남기지 않고 오류(500)."""
    async def go(pool):
        uploader, intake = await pool.fetchval(FIN), PgIntake(pool)
        j = job(uploader, "IT-FIN-908")
        await intake.reserve(j.job_id, j.doc_id, uploader=j.uploader, new_doc=True, trace_id="adm-1")
        await intake.abandon(j.job_id, j.doc_id, "OPS:RAW_PUT_FAILED", "adm-1")
        try:
            await intake.record_intake(j, source_type="official_policy", detail={"intake_id": j.intake_id}, ip=None)
        except RuntimeError:
            err = True
        else:
            err = False
        return err, await pool.fetchval("SELECT count(*) FROM document_intake WHERE doc_lineage_key = 'IT-FIN-908'"), \
            await pool.fetchval("SELECT count(*) FROM auth_audit_log WHERE detail_json->>'intake_id' = $1", j.intake_id)
    assert with_pool(go) == (True, 0, 0)


def test_numbering_skips_ids_kept_only_in_the_intake_ledger(with_pool):
    """작업 결과는 90일 뒤 지워짐. 그 뒤에도 실패 · 포기한 번호를 다시 쓰지 않는 근거는 접수 기록(영구 원장)뿐."""
    async def go(pool):
        uploader, intake = str(await pool.fetchval(FIN)), PgIntake(pool)
        j = job(uploader, "IT-RR-007")
        await accepted(intake, j)
        await pool.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))  # 처리 끝 + 결과 행은 보관 기간이 지나 지워짐
        got = await intake.reserve(str(uuid.uuid4()), "IT-RR-000", uploader=uploader, new_doc=True, trace_id="adm-1", assign="IT-RR-")
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key LIKE 'IT-RR-%'")
        return got
    assert with_pool(go) == "IT-RR-008"


def test_acl_denied_is_written_to_the_audit_log(with_pool):
    """올리기 권한 거부(16차 2절 #1)는 감사 `acl_denied` 한 줄. 상태를 바꾸지 않는 기록이라 실패해도 예외를 올리지 않음."""
    async def go(pool):
        uploader = await pool.fetchval(FIN)
        detail = {"via": "upload", "doc_id": "IT-HR-002", "mode": "new_version", "http_status": 404,
                  "reason": "not_found", "actor_role": "dept_manager", "trace_id": f"adm-{uuid.uuid4().hex}"}
        await PgIntake(pool).acl_denied(uploader, detail, "10.0.0.1", detail["trace_id"])
        row = await pool.fetchrow("SELECT * FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'trace_id' = $1",
                                  detail["trace_id"])
        return uploader, row
    uploader, row = with_pool(go)
    assert row["actor_user_id"] == uploader and row["ip_address"] == "10.0.0.1"
    assert json.loads(row["detail_json"])["reason"] == "not_found"


@pytest.mark.parametrize("role, mode, status, reason", [("DEPT_MANAGER", "new", 403, "dept_forbidden"),
                                                       ("DEPT_MANAGER", "new_version", 404, "not_found"),
                                                       ("EMPLOYEE", "new", 403, "role_required")])
def test_upload_denial_is_unchanged_when_pgintake_cannot_write_audit(with_pool, caplog, role, mode, status, reason):
    doc_id = "IT-HR-999"
    markdown = f"""---
doc_id: {doc_id}
title: 합성 문서
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: HR
allowed_depts: [HR]
effective_from: "2026-12-01"
---
시험 본문
"""

    async def go(pool):
        ctx = AuthContext(principal_type="user", user_id=await pool.fetchval(FIN), status="ACTIVE",
                          dept_code="FIN", role=role, active_pack="it_service", snapshot_at=datetime.now(UTC))

        async def actor():
            return ctx

        app = create_app()
        app.dependency_overrides[get_auth_context] = actor
        intake = PgIntake(pool)
        intake.reserve = AsyncMock(wraps=intake.reserve)
        intake.record_intake = AsyncMock(wraps=intake.record_intake)
        app.state.intake = intake
        app.state.s3 = Mock()
        app.state.departments = {"FIN": True, "HR": True}
        app.state.lookup_doc = pg_lookup(pool)

        async def upload(ip):
            transport = httpx.ASGITransport(app=app, client=(ip, 12345), raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post("/admin/v1/ingestion/uploads", data={"mode": mode, "doc_id": doc_id},
                                             files={"file": ("test.md", markdown, "text/markdown")})
            check(app, response)
            return response

        recorded = await upload("127.0.0.1")
        failed = await upload("x" * 65)  # auth_audit_log.ip_address의 열 길이 제한으로 실제 INSERT 실패
        recorded_tid = recorded.json()["error"]["trace_id"]
        failed_tid = failed.json()["error"]["trace_id"]
        try:
            assert recorded.status_code == failed.status_code == status
            assert recorded.content.replace(recorded_tid.encode(), failed_tid.encode()) == failed.content
            assert dict(recorded.headers) == dict(failed.headers)
            rows = await pool.fetch(
                "SELECT actor_user_id, detail_json FROM auth_audit_log"
                " WHERE action = 'acl_denied' AND detail_json->>'trace_id' = ANY($1::text[])",
                [recorded_tid, failed_tid])
            assert len(rows) == 1 and rows[0]["actor_user_id"] == ctx.user_id
            role_denied = reason == "role_required"  # 역할 확인은 본문을 읽기 전
            assert json.loads(rows[0]["detail_json"]) == {
                "via": "upload", "doc_id": None if role_denied else doc_id, "mode": None if role_denied else mode,
                "http_status": status, "reason": reason, "trace_id": recorded_tid, "actor_role": role.lower(),
            }
            intake.reserve.assert_not_called()
            intake.record_intake.assert_not_called()
            app.state.s3.put_object.assert_not_called()
            assert not await pool.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_lineage_key = $1", doc_id)
            assert not await pool.fetchval("SELECT count(*) FROM document_intake WHERE doc_lineage_key = $1", doc_id)
            return failed_tid
        finally:
            await pool.execute("DELETE FROM auth_audit_log WHERE detail_json->>'trace_id' = $1", recorded_tid)

    failed_tid = with_pool(go)
    failures = [r for r in caplog.records if getattr(r, "event", None) == "audit.write_failed"]
    assert [(r.trace_id, r.code) for r in failures] == [(failed_tid, "StringDataRightTruncationError")]
