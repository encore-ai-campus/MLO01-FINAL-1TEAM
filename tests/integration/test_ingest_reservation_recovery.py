"""Reservation recovery with the real v2.3 service role and a disposable RustFS."""
import asyncio
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError
from integration_common import apply_increment
from test_api_rate_limits import FIN, isolated_db, role_pool

from rag_pipeline.ingestion import Job, PgIntake, Reservation
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_pipeline.storage import S3OriginalStore
from rag_shared.errors import ApiError

SOURCE = "official_policy"
WARNINGS = ["WARN:UNKNOWN_KEY:redacted", "WARN:PII_IN_REASON:phone_number"]
DATA = b"# Synthetic reservation\n\nContent for the recovery fixture.\n"


@contextmanager
def rustfs():
    endpoint = os.environ.get("RAG_RECOVERY_S3")
    if endpoint is None:
        pytest.skip("Requires the disposable RustFS recovery fixture")
    url = urlsplit(endpoint)
    assert (url.scheme, url.hostname, url.port, url.path, url.username) == (
        "http", "127.0.0.1", int(os.environ["V23_HTTP_PORT"]), "", None)
    bucket = "recovery-" + uuid4().hex
    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      config=Config(retries={"total_max_attempts": 1}, s3={"addressing_style": "path"}))
    try:
        s3.create_bucket(Bucket=bucket)
        s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        yield s3, bucket
    finally:
        s3.close()


class Paginated:
    def __init__(self, s3, *, fail_after_first=False):
        self.s3 = s3
        self.fail_after_first = fail_after_first
        self.pages = 0
        self.heads, self.bodies = [], []

    def get_paginator(self, operation):
        assert operation == "list_object_versions"
        return self

    def paginate(self, **kwargs):
        for page in self.s3.get_paginator("list_object_versions").paginate(**kwargs, PaginationConfig={"PageSize": 1}):
            self.pages += 1
            yield page
            if self.fail_after_first:
                raise EndpointConnectionError(endpoint_url="http://127.0.0.1")

    def head_object(self, **kwargs):
        self.heads.append(kwargs["VersionId"])
        return self.s3.head_object(**kwargs)

    def get_object(self, **kwargs):
        self.bodies.append(kwargs["VersionId"])
        return self.s3.get_object(**kwargs)


def job(doc, bucket):
    return Job(str(uuid4()), str(FIN), doc, f"s3://{bucket}/{doc}.md", None, hashlib.sha256(DATA).hexdigest(),
               str(uuid4()), warnings=WARNINGS, trace_id=f"adm-{uuid4().hex}")


async def reserve(session, j, *, start=True):
    await session.reserve(j.job_id, j.doc_id, uploader=j.uploader, new_doc=True, trace_id=j.trace_id,
                          reservation=Reservation(j.intake_id, SOURCE, j.warnings))
    if start:
        await session.prepare_put(j.job_id, j.sha256, len(DATA))


async def age(conn, j, *, started=True):
    column = "reservation_put_started_at" if started else "created_at"
    await conn.execute(f"UPDATE pipeline_job SET {column}=clock_timestamp()-interval '11 minutes' WHERE job_id=$1", UUID(j.job_id))


async def put(s3, bucket, j, *, data=DATA, intake_id=None, key=None):
    result = await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=key or f"{j.doc_id}.md", Body=data,
                                     Metadata={"intake_id": intake_id or j.intake_id, "uploaded_by": j.uploader})
    return result["VersionId"]


async def snapshot(conn, j):
    job_row = await conn.fetchrow("SELECT to_jsonb(p)::text FROM pipeline_job p WHERE job_id=$1", UUID(j.job_id))
    return json.loads(job_row[0]) if job_row else None


async def receipt(conn, j):
    return await conn.fetchrow("""
        SELECT i.via,i.object_version_id,i.file_hash,i.uploaded_by,i.trace_id,i.warnings,
               j.job_status,j.trace_id AS job_trace
        FROM document_intake i JOIN pipeline_job j USING(intake_id) WHERE i.intake_id=$1 AND j.job_id=$2
    """, UUID(j.intake_id), UUID(j.job_id))


def test_real_rustfs_legacy_cutover_and_unstarted_only(monkeypatch):
    raw = os.environ.get("RAG_RECOVERY_RECEIVED_SQL")
    if raw is None:
        pytest.skip("Supply the received v2.3 SQL for the cutover fixture")
    monkeypatch.setenv("RAG_INIT_SQL", raw)

    async def go(s3, bucket):
        async with isolated_db(increments=("20261208_03_api_rate_limits",)) as db, \
                role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner, intake = db.owner, PgIntake(pool)
            legacy = job("IT-FIN-961", bucket)
            await owner.execute("""
                INSERT INTO pipeline_job(job_id,job_type,job_status,doc_lineage_key,trace_id,created_at)
                VALUES($1,'ingest','reserved',$2,$3,clock_timestamp()-interval '11 minutes')
            """, UUID(legacy.job_id), legacy.doc_id, legacy.trace_id)
            before = await snapshot(owner, legacy)
            migration_notices = []
            owner.add_log_listener(lambda _, event: migration_notices.append(event.message))
            assert await apply_increment(owner, "20261208_01_ingest_reservation_recovery")  # 증분 전 DB 에 넣는 경로를 봄
            assert await apply_increment(owner, "20261210_01_document_workflow_review")
            assert await apply_increment(owner, "20261220_01_ingest_accepted_scope")
            after = await snapshot(owner, legacy)
            assert after == before | dict.fromkeys(after.keys() - before.keys())
            assert any("1 legacy ingest reservations" in line for line in migration_notices)

            assert await pool.fetchval("SELECT session_user = 'rag_pipeline' AND current_user = 'rag_pipeline'")
            new = job("IT-FIN-962", bucket)
            async with intake.upload_session(new.job_id) as session:
                await reserve(session, new, start=False)
            await age(owner, new, started=False)
            other_version = await put(s3, bucket, new, intake_id=str(uuid4()))
            await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
            assert await snapshot(owner, legacy) == after
            assert await snapshot(owner, new) is None
            assert await owner.fetchval("SELECT result_code FROM pipeline_job_result WHERE job_id=$1", UUID(new.job_id)) == (
                "OPS:RAW_PUT_NOT_STARTED")
            assert await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=f"{new.doc_id}.md", VersionId=other_version)

            with pytest.raises(ApiError) as conflict:
                async with intake.upload_session(str(uuid4())) as session:
                    await reserve(session, job(legacy.doc_id, bucket))
            assert conflict.value.http_status == 409
            # Operator-confirmed legacy close uses the existing transaction and keeps no auto-link.
            assert not await owner.fetchval("SELECT EXISTS(SELECT FROM document_intake WHERE doc_lineage_key=$1)", legacy.doc_id)
            async with intake.upload_session(legacy.job_id) as session:
                await session.abandon(legacy.job_id, legacy.doc_id, "OPS:RAW_PUT_FAILED", legacy.trace_id)
            new = job(legacy.doc_id, bucket)
            async with intake.upload_session(new.job_id) as session:
                await reserve(session, new, start=False)
            assert (await snapshot(owner, new))["job_status"] == "reserved"

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


def test_real_rustfs_recovers_late_put_after_session_loss_with_exact_receipt(caplog):
    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            intake, owner = PgIntake(pool), db.owner
            j = job("IT-FIN-963", bucket)
            async with intake.upload_session(j.job_id) as session:
                await reserve(session, j)
                await age(owner, j)
                pid = await session.conn.fetchval("SELECT pg_backend_pid()")
                assert not await owner.fetchval("SELECT xact_start IS NOT NULL FROM pg_stat_activity WHERE pid=$1", pid)
                client = Paginated(s3)
                await reconcile_reservations(pool, S3OriginalStore(client, bucket))
                assert client.pages == 0 and await snapshot(owner, j)
                assert await owner.fetchval("SELECT pg_terminate_backend($1, 5000)", pid)

            await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
            assert await snapshot(owner, j) and await receipt(owner, j) is None
            assert any(getattr(r, "event", None) == "ingest.reconcile_put_unknown" for r in caplog.records)

            older = await put(s3, bucket, j)
            newest = await put(s3, bucket, j)
            assert older != newest
            other = await put(s3, bucket, j, intake_id=str(uuid4()))
            prefixed = await put(s3, bucket, j, key=f"{j.doc_id}.md.unrelated")
            async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, "reconcile") as locked:
                assert locked
                client = Paginated(s3)
                await reconcile_reservations(pool, S3OriginalStore(client, bucket))
                assert client.pages == 0 and await receipt(owner, j) is None
            client = Paginated(s3)
            await reconcile_reservations(pool, S3OriginalStore(client, bucket))
            assert client.pages >= 3 and client.heads == [other, newest, older]
            assert client.bodies == [newest, older] and prefixed not in client.heads
            row = await receipt(owner, j)
            assert tuple(row.values()) == ("reconcile", newest, j.sha256, FIN, j.trace_id, WARNINGS, "pending", j.trace_id)
            assert all(value is None for key, value in (await snapshot(owner, j)).items() if key.startswith("reservation_"))
            assert (await intake.get(j.job_id)).warnings == WARNINGS
            assert await intake.confirmed(replace(j, object_version=newest))
            assert not await intake.confirmed(replace(j, object_version=older))
            assert not await intake.confirmed(replace(j, object_version=newest, job_id=str(uuid4())))
            assert not await intake.confirmed(replace(j, object_version=newest, sha256="a" * 64))

            await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
            logs = await owner.fetch("""
                SELECT detail_json, ip_address FROM auth_audit_log WHERE action='doc_upload' AND detail_json->>'trace_id'=$1
            """, j.trace_id)
            (saved,) = logs
            detail = json.loads(saved["detail_json"])
            assert (detail["trace_id"], detail["via"], detail["reason"], saved["ip_address"]) == (j.trace_id, "reconcile", "", None)
            assert detail["reconcile_trace_id"].startswith("reconcile-") and detail["object_version"] == newest

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


@pytest.mark.parametrize("case", ["different_bytes", "list_interrupted", "audit_rollback", "fresh"])
def test_real_rustfs_recovery_keeps_incomplete_or_conflicting_reservations(case):
    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner, intake = db.owner, PgIntake(pool)
            j = job("IT-FIN-964", bucket)
            async with intake.upload_session(j.job_id) as session:
                await reserve(session, j)
            await age(owner, j, started=case != "fresh")  # A fresh PUT supersedes the old reservation clock.
            await put(s3, bucket, j, data=b"unrelated bytes" if case == "different_bytes" else DATA)
            newest = await put(s3, bucket, j)
            client = Paginated(s3, fail_after_first=case == "list_interrupted")
            if case == "audit_rollback":
                await owner.execute("REVOKE INSERT (detail_json) ON auth_audit_log FROM rag_pipeline")
                assert not await owner.fetchval("SELECT has_column_privilege('rag_pipeline','auth_audit_log','detail_json','INSERT')")
            before = await snapshot(owner, j)
            await reconcile_reservations(pool, S3OriginalStore(client, bucket))
            assert (client.pages == 0) == (case == "fresh")
            assert await snapshot(owner, j) == before and await receipt(owner, j) is None
            assert not await owner.fetchval("SELECT EXISTS(SELECT FROM document_intake WHERE intake_id=$1)", UUID(j.intake_id))
            assert not await owner.fetchval("SELECT EXISTS(SELECT FROM auth_audit_log WHERE detail_json->>'trace_id'=$1)", j.trace_id)
            assert (await asyncio.to_thread(s3.head_object, Bucket=bucket, Key=f"{j.doc_id}.md", VersionId=newest))["VersionId"] == newest
            if case == "audit_rollback":
                await owner.execute("GRANT INSERT (detail_json) ON auth_audit_log TO rag_pipeline")
                await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
                assert (await receipt(owner, j))["object_version_id"] == newest

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


@pytest.mark.parametrize("case, status", [("put_reply_lost", 503), ("recovered_same", 202), ("recovered_other_version", 503)])
def test_http_retry_only_succeeds_for_the_exact_recovered_version(monkeypatch, case, status):
    from types import SimpleNamespace

    import httpx
    from botocore.exceptions import ReadTimeoutError
    from fastapi import Request
    from openapi_check import check
    from test_api_rate_limits import user
    from test_pipeline_worker import doc

    from rag_pipeline import ingestion
    from rag_pipeline.main import create_app
    from rag_shared.auth_context import get_auth_context

    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner = db.owner
            app = create_app()
            app.state.cfg = SimpleNamespace(raw_bucket=bucket, kms_key_id=None)
            app.state.active_pack, app.state.departments = "it_service", {"FIN": True}
            app.state.original_store, app.state.intake, app.state.lookup_doc = S3OriginalStore(s3, bucket), PgIntake(pool), ingestion.pg_lookup(pool)
            own_job = []

            async def auth(request: Request):
                return user() if not request.headers.get("x-anonymous") else user().model_copy(update={"principal_type": "anonymous"})

            app.dependency_overrides[get_auth_context] = auth
            put_original, record_original = ingestion.put_raw, PgIntake.record_intake
            doc_id = "IT-FIN-965"
            data = doc(doc_id, start="2020-01-01", extra="synthetic_unknown_marker: value\n").encode()
            text = "synthetic reason 010-1234-5678"

            async def put_without_reply(s3_state, key, body, **kwargs):
                row = await owner.fetchrow("""
                    SELECT reservation_sha256, reservation_bytes, reservation_put_started_at FROM pipeline_job
                    WHERE reservation_intake_id=$1
                """, UUID(kwargs["intake_id"]))
                assert row["reservation_put_started_at"] and row["reservation_sha256"] == hashlib.sha256(body).hexdigest()
                assert row["reservation_bytes"] == len(body)
                assert await owner.fetchval("""
                    SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING(pid)
                    WHERE l.locktype='advisory' AND l.classid=2 AND l.granted
                      AND a.datname=current_database() AND a.usename='rag_pipeline' AND a.xact_start IS NULL
                """) == 1
                await put_original(s3_state, key, body, **kwargs)
                raise ReadTimeoutError(endpoint_url=os.environ["RAG_RECOVERY_S3"])

            async def recover_before_original(session, j, **kwargs):
                own_job.append(j)
                pid = await session.conn.fetchval("SELECT pg_backend_pid()")
                assert await owner.fetchval("SELECT pg_terminate_backend($1, 5000)", pid)
                await age(owner, j)
                if case == "recovered_other_version":
                    assert await put(s3, bucket, j, data=data) != j.object_version
                await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
                await record_original(session, j, **kwargs)

            if case == "put_reply_lost":
                monkeypatch.setattr(ingestion, "put_raw", put_without_reply)
            else:
                monkeypatch.setattr(PgIntake, "record_intake", recover_before_original)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
                response = await http.post("/admin/v1/ingestion/uploads", files={"file": ("fixture.md", data)},
                                           data={"mode": "new", "reason": text})
                check(app, response)
                assert response.status_code == status, response.text
                trace = response.json()["trace_id"] if status == 202 else response.json()["error"]["trace_id"]

                if case == "put_reply_lost":
                    row, = await owner.fetch("SELECT to_jsonb(p)::text FROM pipeline_job p WHERE trace_id=$1", trace)
                    reserved = json.loads(row[0])
                    assert reserved["reservation_put_started_at"] and reserved["reservation_warnings"] == WARNINGS
                    assert text not in row[0] and "010-1234-5678" not in row[0] and "synthetic_unknown_marker" not in row[0]
                    path = f"/admin/v1/ingestion/uploads/{reserved['job_id']}"
                    assert (await http.get(path)).status_code == 404
                    assert (await http.get(path + "/events", headers={"x-anonymous": "1"})).status_code == 401
                    await owner.execute("""
                        UPDATE pipeline_job SET reservation_put_started_at=clock_timestamp()-interval '11 minutes'
                        WHERE job_id=$1
                    """, UUID(reserved["job_id"]))
                    await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
                else:
                    path = f"/admin/v1/ingestion/uploads/{own_job[0].job_id}"
                view = await http.get(path)
                check(app, view)
                assert view.status_code == 200 and view.json()["warnings"] == WARNINGS and view.json()["trace_id"] == trace
                details, = await owner.fetch("SELECT detail_json FROM auth_audit_log WHERE action='doc_upload' AND detail_json->>'trace_id'=$1",
                                             trace)
                detail = json.loads(details["detail_json"])
                assert detail["via"] == "reconcile" and detail["reason"] == ""

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


def test_recovery_uses_the_stored_size_after_the_upload_limit_is_lowered(monkeypatch, tmp_path):
    import yaml

    from rag_shared.limit_settings import DEFAULT_PATH, request_limit, startup_settings

    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline") as pool:
            candidate = job("IT-FIN-966", bucket)
            async with PgIntake(pool).upload_session(candidate.job_id) as session:
                await reserve(session, candidate)
            await age(db.owner, candidate)
            version = await put(s3, bucket, candidate)
            settings = yaml.safe_load(DEFAULT_PATH.read_bytes())
            settings["request"]["upload_max_bytes"] = len(DATA) - 1
            path = tmp_path / "limits.yaml"
            path.write_text(yaml.safe_dump(settings))
            monkeypatch.setenv("RAG_API_LIMITS_FILE", str(path))
            startup_settings.cache_clear()
            try:
                assert request_limit("upload_max_bytes") == len(DATA) - 1
                await reconcile_reservations(pool, S3OriginalStore(s3, bucket))
            finally:
                startup_settings.cache_clear()
            saved = await receipt(db.owner, candidate)
            assert saved["object_version_id"] == version and saved["file_hash"] == candidate.sha256

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


def make_upload_app(pool, s3, bucket):
    from types import SimpleNamespace

    from test_api_rate_limits import user
    from rag_pipeline.ingestion import pg_lookup
    from rag_pipeline.main import create_app
    from rag_shared.auth_context import get_auth_context

    app = create_app()
    app.state.cfg = SimpleNamespace(raw_bucket=bucket, kms_key_id=None)
    app.state.active_pack, app.state.departments = "it_service", {"FIN": True}
    app.state.original_store, app.state.intake, app.state.lookup_doc = S3OriginalStore(s3, bucket), PgIntake(pool), pg_lookup(pool)

    async def auth():
        return user()

    app.dependency_overrides[get_auth_context] = auth
    return app


async def http_upload(client, doc_id):
    from test_pipeline_worker import doc

    return await client.post("/admin/v1/ingestion/uploads",
                             files={"file": ("fixture.md", doc(doc_id, start="2020-01-01").encode())}, data={"mode": "new"})


@pytest.mark.parametrize("commit_lost", [False, True])
def test_lost_pg_session_after_put_retries_only_the_receipt(monkeypatch, commit_lost):
    import httpx
    from openapi_check import check

    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=4) as pool:
            owner, attempts, lost = db.owner, [], []
            original_execute, original_finalize = asyncpg.pool.PoolConnectionProxy.execute, PgIntake.finalize_intake

            async def execute(conn, query, *args, **kwargs):
                if "INSERT INTO document_intake (" in query:
                    pid = conn.get_server_pid()
                    attempts.append(pid)
                    if not commit_lost and not lost:
                        assert await owner.fetchval("SELECT pg_terminate_backend($1, 5000)", pid)
                        lost.append(pid)
                return await original_execute(conn, query, *args, **kwargs)

            async def commit(self, *args, **kwargs):
                await original_finalize(self, *args, **kwargs)
                if not lost:
                    pid = self.conn.get_server_pid()
                    assert await owner.fetchval("SELECT pg_terminate_backend($1, 5000)", pid)
                    lost.append(pid)
                    raise ConnectionResetError("synthetic COMMIT response loss")

            monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, "execute", execute)
            if commit_lost:
                monkeypatch.setattr(PgIntake, "finalize_intake", commit)

            app = make_upload_app(pool, s3, bucket)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
                response = await http_upload(client, "IT-FIN-967")
            check(app, response)
            assert response.status_code == 202
            assert len(lost) == 1 and len(attempts) == len(set(attempts)) == (1 if commit_lost else 2)
            intake, = await owner.fetch("SELECT via,object_version_id FROM document_intake")
            assert await owner.fetchval("SELECT job_status FROM pipeline_job") == "pending"
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='doc_upload'") == 1
            versions = await asyncio.to_thread(s3.list_object_versions, Bucket=bucket, Prefix="IT-FIN-967.md")
            assert [item["VersionId"] for item in versions["Versions"]] == [intake["object_version_id"]]
            assert intake["via"] == "upload"

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


def test_delayed_puts_leave_capacity_for_status_and_sse(monkeypatch):
    import httpx
    from openapi_check import check, sse_items

    from rag_pipeline import ingestion

    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=4) as pool:
            app, owner = make_upload_app(pool, s3, bucket), db.owner
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
                previous = await http_upload(client, "IT-FIN-970")
                assert previous.status_code == 202
                jid = UUID(previous.json()["job_id"])
                async with owner.transaction():
                    await owner.execute("""
                        INSERT INTO pipeline_job_result(job_id,job_type,intake_id,doc_lineage_key,outcome,trace_id)
                        SELECT job_id,job_type,intake_id,doc_lineage_key,'failed',trace_id FROM pipeline_job WHERE job_id=$1
                    """, jid)
                    await owner.execute("DELETE FROM pipeline_job WHERE job_id=$1", jid)
                entered, release, admissions = asyncio.Event(), asyncio.Event(), asyncio.Event()
                put_original, rate_original = ingestion.put_raw, ingestion.enforce
                concurrent = admitted = 0

                async def put(*args, **kwargs):
                    nonlocal concurrent
                    concurrent += 1
                    if concurrent == 3:
                        entered.set()
                    await release.wait()
                    concurrent -= 1
                    return await put_original(*args, **kwargs)

                async def rate(*args, **kwargs):
                    nonlocal admitted
                    await rate_original(*args, **kwargs)
                    admitted += 1
                    if admitted == 4:
                        admissions.set()

                monkeypatch.setattr(ingestion, "put_raw", put)
                monkeypatch.setattr(ingestion, "enforce", rate)
                uploads = [asyncio.create_task(http_upload(client, f"IT-FIN-{number}")) for number in range(971, 975)]
                try:
                    await asyncio.wait_for(asyncio.gather(entered.wait(), admissions.wait()), 5)
                    async with asyncio.timeout(0.5):
                        get, events = await asyncio.gather(client.get(previous.json()["status_url"]),
                                                           client.get(previous.json()["events_url"]))
                    assert concurrent == 3 and all(not upload.done() for upload in uploads)
                    assert get.status_code == events.status_code == 200 and get.json()["status"] == "failed"
                    assert json.loads(sse_items(events.text)[0]["data"]) == get.json()
                    check(app, get)
                    check(app, events)
                finally:
                    release.set()
                    completed = await asyncio.gather(*uploads)
                assert [reply.status_code for reply in completed] == [202] * 4

    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


@pytest.mark.parametrize("warnings", [["WARN:UNKNOWN_KEY:redacted", None], [["WARN:UNKNOWN_KEY:redacted"]]])
def test_reservation_and_receipt_refuse_null_or_nested_warnings(warnings):
    """되맞춤(reconcile.py)과 작업 조회(intake_store.get)는 경고를 글자 목록으로 읽음: NULL 원소 · 다차원은 DB 가 받지 않음."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            j = job("IT-FIN-975", "unused")
            with pytest.raises(asyncpg.CheckViolationError) as reserved:
                await PgIntake(pool).reserve(j.job_id, j.doc_id, uploader=j.uploader, new_doc=True, trace_id=j.trace_id,
                                             reservation=Reservation(j.intake_id, SOURCE, warnings))
            with pytest.raises(asyncpg.CheckViolationError) as received:
                await pool.execute("INSERT INTO document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)"
                                   " VALUES ($1, $2, 'x', 'x', $3)", j.doc_id, SOURCE, warnings)
            assert (reserved.value.constraint_name, received.value.constraint_name) == (
                "chk_pipeline_job_reservation_warnings_items", "chk_document_intake_warnings_items")
            assert not await db.owner.fetchval("SELECT EXISTS (SELECT FROM pipeline_job WHERE doc_lineage_key = $1)", j.doc_id)

    asyncio.run(go())
