"""D1 tests with two API instances, pipeline and the v2.3 service roles."""
import asyncio
import hashlib
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import SplitResult, urlsplit

import asyncpg
import httpx
import pytest
import yaml
from fakes import records_saved
from fastapi import Request
from integration_accounts import ISOLATED_LOGIN
from integration_common import apply_increment, keep_process_dictionary
from openapi_check import check, sse_items
from storage_fakes import MemoryOriginalStore

from rag_api import main as api_main
from rag_api.adapters.rest import routes
from rag_api.contracts.common import Status
from rag_api.contracts.qa import InsufficientEvidence
from rag_api.contracts.search import SearchResponse
from rag_api.qa import service as qa_service
from rag_api.search import archive as archive_search, service as search_service
from rag_api.settings import departments as api_departments
from rag_pipeline import ingestion, main as pipeline_main
from rag_pipeline.main import Config, create_app as pipeline_app
from rag_shared import metrics, rate_limits as rate, tokenize
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.errors import ApiError
from rag_shared.rate_settings import (
    DEFAULT_PATH, RateSettings, startup_settings,
)
from rag_shared.logs import JsonFormatter
from test_pipeline_worker import doc

__all__ = ["keep_process_dictionary"]

KEY = bytes(range(32))
SEARCH = "/api/v1/search/documents"
ARCHIVE = "/api/v1/search/archive"
QA = "/api/v1/qa/answers"
DOCUMENT = "/api/v1/documents/"
UPLOAD = "/admin/v1/ingestion/uploads"
FIN = uuid.UUID(int=2001)
HR = uuid.UUID(int=2002)
NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)


def user(uid=FIN, role="DEPT_MANAGER", status="ACTIVE", dept="FIN"):
    return AuthContext(principal_type="user", user_id=uid, status=status, role=role, dept_code=dept,
                       active_pack="it_service", snapshot_at=NOW)


def sample(version=2, burst=2, day=50, enabled=True, policy_sync_timeout_ms=1000, **changes):
    data = yaml.safe_load(DEFAULT_PATH.read_bytes())
    data["version"] = version
    data["policy_sync_timeout_ms"] = policy_sync_timeout_ms
    for profile in data["rate"]["limits"].values():
        for name in profile:
            profile[name] = {"minute": burst, "day": day}
    data["rate"].update(enabled=enabled, **changes)
    return RateSettings.model_validate(data)


@asynccontextmanager
async def isolated_db(increments=(
    "20261208_03_api_rate_limits",
    "20261208_01_ingest_reservation_recovery",
    "20261208_04_pipeline_intake_audit",
    "20261209_03_settings",
    "20261210_01_document_workflow_review",
    "20261220_01_ingest_accepted_scope",
    "20261220_02_audit_policy_ojt_actions",
    "20261223_01_retention_policy",
    "20261223_02_system_setting_checks",
    "20261223_05_stored_value_checks",
    "20261225_01_request_limits_check",
    "20261225_02_scheduled_jobs",
    "20261225_03_law_sync",
    "20261226_01_upload_formats",
    "20261226_03_narrow_document_access",
    "20261226_04_answer_record",
    "20261227_01_document_permissions",
    "20261227_02_upload_review_permissions",
    "20261227_03_admin_without_extra_depts",
    "20261227_04_document_view_permissions",
    "20261227_05_account_roles",
    "20261227_06_doc_align",
    "20261227_07_feature_permissions",
    "20261227_08_answer_rules",
    "20261227_09_lineage_tables",
    "20261227_10_search_tuning",
    "20261227_11_original_gone",
    "20261228_01_quarter_kst",
    "20261228_02_batch_checkpoint",
    "20261228_03_model_artifact",
    "20261228_04_answer_label",
    "20261228_05_model_gate",
    "20261228_06_training_data",
    "20261229_01_offboarding_purge",
    "20261230_01_candidate_extraction",
    "20261230_02_llm_term_access",
    "20261231_01_embedding_swap",
    "20261231_02_account_end_date",
    "20261231_03_archive_pin_intake_read",
    "20261231_04_account_access",
    "20261231_05_knowledge",
    "20261231_06_document_entry",
    "20261231_07_answer_llm_version",
    "20261231_08_capture",
    "20261231_09_scan",
    "20261231_10_company_words",
    "20261231_11_index_profile",
    "20261231_12_pii_review",
    "20261231_13_pii_and_copy_ban",
)):
    """기준 DB(RAG_INIT_SQL) + 없는 증분. 이 브랜치의 접수 예약은 20261208_01 을 씀. 증분 전 DB 를 보는 시험은 increments 를 줄여 부름"""
    url, path = os.environ.get("RAG_TEST_DATABASE_URL"), os.environ.get("RAG_INIT_SQL")
    if not url or not path:
        pytest.skip("D1 integration requires the isolated v2.3 PostgreSQL test environment")
    name = f"d1_rate_{uuid.uuid4().hex[:12]}"
    root = urlsplit(url)
    admin = await asyncpg.connect(url)
    try:
        for role in ("rag_app", "rag_pipeline", "rag_batch"):
            if not await admin.fetchval("SELECT EXISTS(SELECT FROM pg_roles WHERE rolname = $1)", role):
                await admin.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE")
        await admin.execute(f'CREATE DATABASE "{name}"')
        owner = await asyncpg.connect(root._replace(path="/" + name).geturl())
        try:
            await owner.execute(Path(path).read_text())
            assert await owner.fetchval(
                "SELECT EXISTS(SELECT FROM information_schema.columns WHERE table_name='document_intake' AND column_name='warnings')")
            for increment in increments:
                await apply_increment(owner, increment)
            await owner.execute("""
                GRANT SELECT (dept_code,is_active) ON department TO rag_pipeline;
                GRANT SELECT ON document,document_version TO rag_pipeline;
                GRANT SELECT,INSERT ON document_intake,pipeline_job_result TO rag_pipeline;
                GRANT SELECT,INSERT,UPDATE,DELETE ON pipeline_job TO rag_pipeline;
                GRANT INSERT (action,actor_user_id,target_user_id,detail_json,ip_address),
                      SELECT (log_id) ON auth_audit_log TO rag_pipeline;
            """)
            await owner.executemany(
                "INSERT INTO user_account (user_id,login_id,name,requested_dept_code,dept_code,role,status,approved_at)"
                " VALUES ($1,$2,$2,$3,$3,'dept_manager','active',now())",
                [(FIN, ISOLATED_LOGIN["d1_fin"], "FIN"), (HR, ISOLATED_LOGIN["d1_hr"], "HR")])
            yield Database(owner, root, name)
        finally:
            await owner.close()
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        await admin.close()


@dataclass
class Database:
    owner: asyncpg.Connection
    root: SplitResult
    name: str

    def dsn(self, role):
        host = self.root.netloc.rsplit("@", 1)[-1]
        return self.root._replace(netloc=f"{role}@{host}", path=f"/{self.name}").geturl()


@asynccontextmanager
async def role_pool(db, role, *, max_size=12):
    async with asyncpg.create_pool(db.dsn(role), min_size=1, max_size=max_size) as pool:
        assert await pool.fetchval("SELECT session_user") == role
        yield pool


def app_state(app, limiter):
    app.state.rate_limiter = limiter
    app.state.active_pack = "it_service"

    async def auth(request: Request):
        mode = request.headers.get("x-test-context", "fin")
        if mode == "invalid":
            raise ApiError(401, "UNAUTHENTICATED", "invalid token")
        if mode in {"system", "anonymous"}:
            return AuthContext(principal_type=mode, active_pack="it_service", snapshot_at=NOW)
        return {
            "fin": user(), "employee": user(role="EMPLOYEE"), "pending": user(status="PENDING"),
            "hr": user(HR, dept="HR"), "bad": user(uid=None), "admin": user(role="ADMIN"),
        }[mode]

    app.dependency_overrides[get_auth_context] = auth
    return app


def http(app, ip="192.0.2.4"):
    async def validate(response):
        await response.aread()
        check(app, response)

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, 1)), base_url="http://test",
                             event_hooks={"response": [validate]})


def as_context(mode):
    return {"X-Test-Context": mode}


def assert_429(response):
    assert response.status_code == 429, response.text
    assert int(response.headers["Retry-After"]) >= 1
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json()["error"]) == {"code", "message", "trace_id"}
    assert response.json()["error"]["code"] == "RATE_LIMITED"


def test_http_routes_share_admission_and_keep_upload_order(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool, role_pool(db, "rag_app") as other_pool, (
            role_pool(db, "rag_pipeline")
        ) as pipeline_pool:
            data = sample(minute_seconds=3600).model_dump(mode="json")
            data["rate"]["limits"]["manager"]["document"]["day"] = 2
            policy = RateSettings.model_validate(data)
            first = rate.RateLimiter(pool, KEY, policy)
            second = rate.RateLimiter(other_pool, KEY, policy)
            pipeline = rate.RateLimiter(pipeline_pool, KEY, policy)
            await first.publish(policy)
            assert (await pipeline.verify()).enabled

            status = Status(complete=True, is_fallback=False, reason_codes=[])
            search = AsyncMock(return_value=SearchResponse(
                total=0, active_pack="it_service", documents=[], reference_templates=[], reference_cases=[], notices=[],
                term_cards=[], concepts=[], related_laws=[], next_cursor=None, status=status, trace_id="srch-fixture"))
            qa = AsyncMock(return_value=InsufficientEvidence(message="시험 응답", notices=[], suggested_questions=[],
                                                              related_laws=[], status=status, trace_id="qa-fixture"))
            document = AsyncMock(side_effect=ApiError(404, "NOT_FOUND", "없는 문서입니다."))
            monkeypatch.setattr(search_service, "search_documents", search)
            monkeypatch.setattr(qa_service, "answer", qa)
            records_saved(monkeypatch)
            monkeypatch.setattr(routes.documents, "view", document)

            def api(limiter):
                app = app_state(api_main.create_app(), limiter)
                app.state.engine = app.state.rules = app.state.departments = None
                app.state.llm = app.state.qa_departments = app.state.pool = None
                return app

            alerts = metrics.RATE_LIMIT_ALERTS.labels("document_daily")._value.get
            alerted = alerts()
            app, other_app = api(first), api(second)
            pipe = app_state(pipeline_app(), pipeline)
            pipe.state.cfg = Config(db.dsn("rag_pipeline"), "raw")
            pipe.state.departments = {"FIN": True, "HR": True}
            pipe.state.lookup_doc = ingestion.pg_lookup(pipeline_pool)
            pipe.state.intake = ingestion.PgIntake(pipeline_pool)
            pipe.state.original_store = MemoryOriginalStore("raw")

            async with http(app) as client, http(other_app) as other, http(pipe) as uploads:
                assert (await client.post(SEARCH, json={"query": "x"}, headers=as_context("invalid"))).status_code == 401
                assert (await client.post(SEARCH, json={"query": ""})).status_code == 422
                assert (await client.post(SEARCH, json={"query": "x"}, headers=as_context("bad"))).status_code == 503
                assert (await client.post(SEARCH, json={"query": "x"})).status_code == 200
                assert (await other.post(SEARCH, json={"query": "x"}, headers=as_context("employee"))).status_code == 200
                assert_429(await client.post(SEARCH, json={"query": "x"}))
                assert search.await_count == 2
                assert (await client.post(QA, json={"question": "x"}, headers=as_context("pending"))).status_code == 403
                assert (await client.post(QA, json={"question": "x"}, headers=as_context("system"))).status_code == 401
                for _ in range(2):
                    assert (await client.post(QA, json={"question": "x"})).status_code == 200
                assert_429(await other.post(QA, json={"question": "x"}))
                assert qa.await_count == 2
                assert (await client.get(DOCUMENT + "T?version_tag=v1")).status_code == 422
                for suffix in ("T1", "T2"):
                    assert (await client.get(DOCUMENT + suffix)).status_code == 404
                for suffix in ("T1", "T3"):
                    assert_429(await other.get(DOCUMENT + suffix))
                assert document.await_count == 2

                async def upload(doc_id, dept="FIN", mode="new", actor="fin"):
                    return await uploads.post(UPLOAD, data={"mode": mode, "doc_id": doc_id},
                                              files={"file": ("doc.md", doc(doc_id, dept=dept))}, headers=as_context(actor))

                await db.owner.execute(
                    "INSERT INTO document (doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,security_level)"
                    " VALUES ('IT-HR-900','existing','official_policy',1,'it_service','HR',ARRAY['HR'],'B')")
                before = await db.owner.fetchval("SELECT count(*) FROM auth_audit_log")
                assert (await upload("IT-FIN-900", actor="bad")).status_code == 503
                assert await db.owner.fetchval("SELECT count(*) FROM auth_audit_log") == before
                assert (await upload("IT-HR-901", dept="HR")).status_code == 403
                assert (await upload("IT-HR-900", dept="HR", mode="new_version")).status_code == 404
                assert (await upload("IT-HR-900", dept="HR")).status_code == 409  # registered ID: before charging
                assert await db.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='acl_denied'") == 2

                accepted = await upload("IT-FIN-901")
                assert accepted.status_code == 202, accepted.text
                assert await db.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='doc_upload'") == 1
                assert (await upload("IT-FIN-901")).status_code == 409  # reserved/pending conflict: charged
                assert_429(await upload("IT-FIN-901"))
                assert_429(await upload("IT-FIN-902"))
                assert len(pipe.state.original_store.stored) == 1
                assert await db.owner.fetchval("SELECT count(*) FROM document_intake WHERE doc_lineage_key LIKE 'IT-FIN-90%'") == 1
                response = accepted.json()
                assert (await uploads.get(response["status_url"])).status_code == 200
                jid = uuid.UUID(response["job_id"])
                await db.owner.execute("INSERT INTO pipeline_job_result (job_id,job_type,intake_id,doc_lineage_key,outcome)"
                                       " SELECT job_id,job_type,intake_id,doc_lineage_key,'skipped' FROM pipeline_job WHERE job_id=$1", jid)
                await db.owner.execute("DELETE FROM pipeline_job WHERE job_id=$1", jid)
                stream = await uploads.get(response["events_url"])
                assert stream.status_code == 200 and json.loads(sse_items(stream.text)[0]["data"])["status"] == "skipped"

            assert not await db.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='doc_view'")
            blocked = [r for r in caplog.records if getattr(r, "event", None) == "rate_limit.blocked"]
            assert {r.api_path for r in blocked} == {SEARCH, QA, DOCUMENT + "{doc_id}", UPLOAD}
            assert all(r.subject_kind == "user" and r.reset_at.endswith("+09:00") for r in blocked)
            assert any(getattr(r, "event", None) == "rate_limit.repeated" for r in caplog.records)
            daily = [r for r in caplog.records if getattr(r, "event", None) == "rate_limit.document_daily"]
            assert len(daily) == 1 and daily[0].api_path == "/api/v1/documents/{doc_id}" and alerts() == alerted + 1
            log_line = JsonFormatter("test").format(blocked[0])
            assert str(FIN) not in log_line and "IT-FIN" not in log_line

    asyncio.run(run())



def test_versioned_reload_is_shared_and_preserves_live_usage(tmp_path, monkeypatch, caplog):
    async def run():
        path = tmp_path / "limits.yaml"
        initial = sample(burst=4, day=4)

        def install(settings):
            temporary = path.with_suffix(".tmp")
            temporary.write_text(yaml.safe_dump(settings.model_dump(mode="json")))
            temporary.replace(path)

        install(initial)
        monkeypatch.setattr(rate, "startup_settings", lambda: initial)
        monkeypatch.setattr(rate, "rate_key", lambda: KEY)
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_pipeline") as pipe:
            with pytest.raises(rate.PolicyUnavailable, match="APP 을 먼저"):
                await rate.create_limiter(pipe, publisher=False)
            writer = await rate.create_limiter(api, publisher=True)
            reader = await rate.create_limiter(pipe, publisher=False)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await reader.publish(sample(3))
            await writer.publish(initial)  # idempotent
            for limits in (sample(1), sample(2, burst=3)):
                with pytest.raises(rate.PolicyRejected):
                    await writer.publish(limits)

            together = await asyncio.gather(*(
                (writer if i % 2 else reader).consume("search", user(), "192.0.2.4") for i in range(14)))
            assert sum(d.retry_after is None for d, _ in together) == 4
            assert sum(d.repeated_alert for d, _ in together) == 1
            state = json.loads(await api.fetchval("SELECT state FROM api_rate.counter"))
            assert state["usage"]["search"]["minute"][1] == state["usage"]["search"]["day"][1] == 4
            manager_to_employee = await reader.consume("search", user(role="EMPLOYEE"), None)
            assert manager_to_employee[0].retry_after >= 1

            task = asyncio.create_task(rate.watch_settings(writer, path, initial))

            async def version(want):
                async with asyncio.timeout(2):
                    while await api.fetchval("SELECT version FROM api_rate.policy") != want:
                        await asyncio.sleep(0.03)

            try:
                install(sample(3, enabled=False))
                await version(3)
                assert (await reader.consume("search", user(), None))[1] is None
                install(sample(4, burst=1, day=1, daily_reset="07:00", minute_seconds=120, alert_count=2))
                await version(4)
                assert (await reader.verify()).daily_reset == (await writer.verify()).daily_reset == "07:00"
                blocked, _ = await reader.consume("search", user(), None)
                assert blocked.retry_at == state["usage"]["search"]["day"][0]
                invalid = yaml.safe_dump(sample(5, enabled=False).model_dump(mode="json"))
                invalid = invalid.replace("  enabled: false\n", "  enabled: false\n  enabled: true\n")
                temporary = path.with_suffix(".tmp")
                temporary.write_text(invalid)
                temporary.replace(path)
                async with asyncio.timeout(2):
                    while not any(getattr(r, "event", None) == "rate_limit.reload_failed" for r in caplog.records):
                        await asyncio.sleep(0.03)
                assert await api.fetchval("SELECT version FROM api_rate.policy") == 4
                assert (await reader.verify()).enabled
                exemption = {"user_id": str(FIN), "purpose": "demo",
                             "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}
                install(sample(5, burst=1, day=1, exemptions=[exemption]))
                await version(5)
                assert (await reader.consume("search", user(), None))[0].retry_after is None
                row = json.loads(await api.fetchval("SELECT state FROM api_rate.counter"))
                assert row["usage"]["search"]["day"] == state["usage"]["search"]["day"]
                expiry = {**exemption, "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
                install(sample(6, burst=1, day=1, exemptions=[expiry]))
                await version(6)
                assert (await reader.consume("search", user(), None))[0].retry_after >= 1
                log_start = len(caplog.records)
                install(sample(7, timeout_ms=700, policy_sync_timeout_ms=1300))
                async with asyncio.timeout(2):
                    while not any(getattr(r, "event", None) == "rate_limit.reload_failed"
                                  for r in caplog.records[log_start:]):
                        await asyncio.sleep(0.03)
                assert await api.fetchval("SELECT version FROM api_rate.policy") == 6
                assert writer.policy_sync_timeout_ms == reader.policy_sync_timeout_ms == 1000
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            other_key = rate.RateLimiter(pipe, b"!" * 32, initial)
            with pytest.raises(rate.PolicyUnavailable, match="등록된 열쇠와 다릅니다"):
                await other_key.consume("search", user(HR), None)
            with pytest.raises(rate.PolicyUnavailable, match="등록된 열쇠와 다릅니다"):
                await rate.RateLimiter(api, b"!" * 32, initial).publish(sample(7))
            assert await api.fetchval("SELECT version FROM api_rate.policy") == 6
            keys = await api.fetch("SELECT subject_key FROM api_rate.counter")
            assert len(keys) == 1 and len(keys[0]["subject_key"]) == 64 and str(FIN) not in keys[0]["subject_key"]

    asyncio.run(run())


def test_pipeline_and_api_use_the_same_keys_but_distinct_feature_budgets():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_pipeline") as pipe:
            policy = sample(burst=1, day=1, minute_seconds=3600)
            a, b = (rate.RateLimiter(pool, KEY, policy) for pool in (api, pipe))
            await a.publish(policy)
            public = AuthContext(principal_type="anonymous", active_pack="base", snapshot_at=NOW)
            system = AuthContext(principal_type="system", active_pack="base", snapshot_at=NOW)
            document, _ = await a.consume("document", user(), None)
            assert document.daily_alert and document.retry_after is None
            next_document, _ = await b.consume("document", user(), None)
            assert next_document.retry_after > 0 and not next_document.daily_alert
            assert (await b.consume("upload", user(), None))[0].retry_after is None
            assert (await a.consume("upload", user(), None))[0].retry_after > 0
            assert (await a.consume("search", public, "192.0.2.4"))[0].retry_after is None
            assert (await b.consume("search", public, "::ffff:192.0.2.4"))[0].retry_after > 0
            assert (await b.consume("search", public, "192.0.2.5"))[0].retry_after is None
            assert (await b.consume("search", system, "192.0.2.4"))[0].retry_after is None
            with pytest.raises(rate.PolicyUnavailable):
                await a.consume("search", public, None)
            assert await api.fetchval("SELECT count(*) FROM api_rate.counter") == 4
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pipe.execute("DELETE FROM api_rate.counter WHERE false")

    asyncio.run(run())


class LoseCommitResponse:
    """Commit on the real connection, then hide the successful reply."""

    def __init__(self, pool):
        self.pool = pool
        self.commits = 0

    @asynccontextmanager
    async def acquire(self):
        async with self.pool.acquire() as conn:
            yield self.Connection(conn, self)

    class Connection:
        def __init__(self, conn, wrapper):
            self.conn = conn
            self.wrapper = wrapper

        def __getattr__(self, name):
            return getattr(self.conn, name)

        @asynccontextmanager
        async def transaction(self):
            async with self.conn.transaction():
                yield
            self.wrapper.commits += 1
            raise ConnectionResetError("synthetic lost commit response")


def test_exemption_uses_db_time_and_preserves_counter_on_clock_failure(monkeypatch):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            clock_reads = 0
            fail_clock = False
            original = asyncpg.pool.PoolConnectionProxy.fetchval

            async def fetchval(conn, query, *args, **kwargs):
                nonlocal clock_reads
                if query == "SELECT clock_timestamp()":
                    clock_reads += 1
                    if fail_clock:
                        raise asyncpg.PostgresConnectionError("synthetic clock read failure")
                    return await original(conn, "SELECT $1::timestamptz", NOW)
                return await original(conn, query, *args, **kwargs)

            monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, "fetchval", fetchval)
            exemption = {"user_id": str(FIN), "purpose": "smoke"}
            policy = sample(burst=1, day=1, exemptions=[exemption])
            limiter = rate.RateLimiter(pool, KEY, policy)
            await limiter.publish(policy)
            assert (await limiter.consume("search", user(), None))[0].retry_after is None
            assert clock_reads == 1 and await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0

            fail_clock = True
            app = app_state(api_main.create_app(), limiter)
            async with http(app) as client:
                result = await client.post(SEARCH, json={"query": "x"})
                assert result.status_code == 503 and result.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
            assert clock_reads == 2 and await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0

            fail_clock = False
            await limiter.publish(sample(3, burst=1, day=1,
                                         exemptions=[{**exemption, "expires_at": NOW + timedelta(microseconds=1)}]))
            assert (await limiter.consume("search", user(), None))[0].retry_after is None
            assert clock_reads == 3 and await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0
            await limiter.publish(sample(4, burst=1, day=1, exemptions=[{**exemption, "expires_at": NOW}]))
            assert (await limiter.consume("search", user(), None))[0].retry_after is None
            assert clock_reads == 5
            assert (await limiter.consume("search", user(), None))[0].retry_after > 0
            assert clock_reads == 7
            assert (await limiter.consume("search", user(HR), None))[0].retry_after is None
            assert clock_reads == 8
            counts = await db.owner.fetch("SELECT (state->'usage'->'search'->'day'->>1)::int AS used FROM api_rate.counter")
            assert [row["used"] for row in counts] == [1, 1]

    asyncio.run(run())


def test_lock_deadline_and_lost_commit_return_503_without_retry(monkeypatch):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            policy = sample(burst=3, timeout_ms=100)
            real = rate.RateLimiter(pool, KEY, policy)
            await real.publish(policy)
            app = app_state(api_main.create_app(), real)
            app.state.engine = app.state.rules = app.state.departments = None
            search = AsyncMock()
            monkeypatch.setattr(search_service, "search_documents", search)

            await real.consume("search", user(), None)
            async with http(app) as client:
                async with db.owner.transaction():
                    await db.owner.execute("SELECT subject_key FROM api_rate.counter FOR UPDATE")
                    result = await asyncio.wait_for(client.post(SEARCH, json={"query": "x"}), 2)
                    assert result.status_code == 503
                wrapper = LoseCommitResponse(pool)
                app.state.rate_limiter = rate.RateLimiter(wrapper, KEY, policy)
                result = await client.post(SEARCH, json={"query": "x"})
                assert result.status_code == 503 and result.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
                app.state.rate_limiter = rate.RateLimiter(pool, b"x" * 32, policy)
                assert (await client.post(SEARCH, json={"query": "x"})).status_code == 503
            persisted = json.loads(await pool.fetchval("SELECT state FROM api_rate.counter"))
            assert persisted["usage"]["search"]["day"][1] == 2 and wrapper.commits == 1
            search.assert_not_awaited()

    asyncio.run(run())


def test_lock_crosses_existing_windows_and_cleanup_rechecks_live_row():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_batch") as batch:
            policy = sample(burst=1, day=1, timeout_ms=2000, policy_sync_timeout_ms=2500)
            limiter = rate.RateLimiter(api, KEY, policy)
            await limiter.publish(policy)
            await limiter.consume("search", user(), None)
            owner = db.owner
            clock = await owner.fetchval("SELECT clock_timestamp()")
            elapsed_end = (clock + timedelta(milliseconds=200)).timestamp()
            state = {"usage": {"search": {"minute": [elapsed_end, 1], "day": [elapsed_end, 1]}}}
            # Seed a window close to its boundary so the real PostgreSQL lock outlasts it.
            await owner.execute(
                "UPDATE api_rate.counter SET state=$1, last_seen=clock_timestamp()-interval '3 days',retain_until=$2",
                json.dumps(state), datetime.fromtimestamp(elapsed_end, UTC))
            async with owner.transaction():
                await owner.execute("SELECT subject_key FROM api_rate.counter FOR UPDATE")
                request = asyncio.create_task(limiter.consume("search", user(), None))
                await asyncio.sleep(0.27)
                clean = asyncio.create_task(batch.fetchval("SELECT api_rate.purge_expired_counters()"))
                await asyncio.sleep(0.03)
            decision, _ = await request
            assert decision.retry_after is None
            assert await clean == 0  # rechecks the committed last_seen/deadlines after the request releases its lock
            updated = json.loads(await owner.fetchval("SELECT state FROM api_rate.counter"))
            assert updated["usage"]["search"]["day"][0] > elapsed_end
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await batch.execute("DELETE FROM api_rate.counter WHERE false")
            await owner.execute(
                "UPDATE api_rate.counter SET last_seen=clock_timestamp()-interval '3 days',retain_until=clock_timestamp()")
            assert await batch.fetchval("SELECT api_rate.purge_expired_counters()") == 1

    asyncio.run(run())


def test_request_waiting_on_cleanup_recreates_counter_and_charges_once():
    async def run():
        async with (isolated_db() as db, role_pool(db, "rag_app", max_size=1) as api,
                    role_pool(db, "rag_batch") as batch):
            policy = sample(burst=1, day=1, timeout_ms=2000, policy_sync_timeout_ms=2500)
            limiter = rate.RateLimiter(api, KEY, policy)
            await limiter.publish(policy)
            await limiter.consume("search", user(), None)
            await db.owner.execute(
                "UPDATE api_rate.counter SET last_seen=clock_timestamp()-interval '3 days',retain_until=clock_timestamp()")
            api_pid = await api.fetchval("SELECT pg_backend_pid()")

            async with asyncio.TaskGroup() as requests:
                async with batch.acquire() as cleanup, cleanup.transaction():
                    assert await cleanup.fetchval("SELECT api_rate.purge_expired_counters()") == 1
                    cleanup_pid = cleanup.get_server_pid()
                    request = requests.create_task(limiter.consume("search", user(), None))
                    async with asyncio.timeout(1):
                        while not await db.owner.fetchval("SELECT $1 = ANY(pg_blocking_pids($2))", cleanup_pid, api_pid):
                            await asyncio.sleep(0.01)
            decision, _ = request.result()
            assert decision.retry_after is None
            rows = await api.fetch("SELECT state FROM api_rate.counter")
            assert len(rows) == 1
            usage = json.loads(rows[0]["state"])["usage"]["search"]
            assert usage["minute"][1] == usage["day"][1] == 1

    asyncio.run(run())



def test_cleanup_preserves_legacy_results_when_retention_cutoff_underflows():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_batch") as batch:
            policy = sample(idle_retention_seconds=1_000_000_000_000)
            limiter = rate.RateLimiter(api, KEY, policy)
            await limiter.publish(policy)
            await db.owner.execute(
                "INSERT INTO api_rate.counter(subject_key,last_seen,retain_until) VALUES ('ordinary',$1,'-infinity')", NOW)
            assert await batch.fetchval("SELECT api_rate.purge_expired_counters()") == 0
            assert await db.owner.fetchval("SELECT subject_key FROM api_rate.counter") == "ordinary"

            await db.owner.execute(
                "INSERT INTO api_rate.counter(subject_key,last_seen,retain_until) VALUES ('expired','-infinity','-infinity')")
            assert await batch.fetchval("SELECT api_rate.purge_expired_counters()") == 1
            assert await db.owner.fetchval("SELECT array_agg(subject_key) FROM api_rate.counter") == ["ordinary"]

            # An unrepresentable interval must be evaluated only for a deletion candidate.
            await limiter.publish(sample(3, idle_retention_seconds=10**18))
            await db.owner.execute("UPDATE api_rate.counter SET retain_until='infinity'")
            assert await batch.fetchval("SELECT api_rate.purge_expired_counters()") == 0
            await db.owner.execute("UPDATE api_rate.counter SET retain_until='-infinity'")
            with pytest.raises(asyncpg.DatetimeFieldOverflowError):
                await batch.fetchval("SELECT api_rate.purge_expired_counters()")

    asyncio.run(run())


def test_app_lifespans_publish_and_load_policy_and_use_asgi_peer(monkeypatch, tmp_path):
    async def run():
        async with isolated_db() as db:
            policy = sample(burst=1, day=1, minute_seconds=3600)
            path = tmp_path / "limits.yaml"
            path.write_text(yaml.safe_dump(policy.model_dump(mode="json")))
            monkeypatch.setattr(rate, "startup_settings", lambda: policy)
            # The application watcher uses the same explicit policy source as the startup loader.
            monkeypatch.setenv("RAG_API_LIMITS_FILE", str(path))
            monkeypatch.setattr(api_main, "startup_settings", lambda: policy)
            monkeypatch.setenv("RAG_RATE_LIMIT_KEY", KEY.hex())
            monkeypatch.setenv("ACTIVE_PACKS", "base,it_service")
            monkeypatch.setenv("VECTOR_CHANNEL_ENABLED", "false")
            monkeypatch.setenv("LLM_BASE_URL", "")
            monkeypatch.setenv("RAW_BUCKET", "test-raw")
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            monkeypatch.setattr(api_main, "load_verified_tokenizer", Mock())
            monkeypatch.setattr(pipeline_main, "load_verified_tokenizer", Mock())
            monkeypatch.setattr(api_main.ontology, "reload_if_changed", AsyncMock())
            monkeypatch.setattr(api_departments, "load", AsyncMock(return_value=({}, {})))
            monkeypatch.setattr(api_main.term_stats, "refresh", AsyncMock())
            monkeypatch.setattr(api_main, "OpenAIEmbeddingClient", Mock())
            monkeypatch.setattr(pipeline_main, "build_original_store", lambda cfg, **kw: MemoryOriginalStore(cfg.raw_bucket))
            # Admissions are charged even when the downstream service fails.
            monkeypatch.setattr(search_service, "search_documents", AsyncMock(
                side_effect=ApiError(503, "SERVICE_UNAVAILABLE", "downstream fixture")))
            api_tasks, pipeline_tasks = [], []

            def track(tasks):
                async def watch(limiter):
                    tasks.append(asyncio.current_task())
                    await rate.watch_policy(limiter)
                return watch

            monkeypatch.setattr(api_main, "watch_policy", track(api_tasks))
            monkeypatch.setattr(pipeline_main, "watch_policy", track(pipeline_tasks))
            api = app_state(api_main.create_app(), None)
            pipe = app_state(pipeline_main.create_app(), None)
            async with api.router.lifespan_context(api):
                monkeypatch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))
                async with pipe.router.lifespan_context(pipe):
                    assert await api.state.rate_limiter.pool.fetchval("SELECT session_user") == "rag_app"
                    assert await pipe.state.rate_limiter.pool.fetchval("SELECT session_user") == "rag_pipeline"
                    assert (await pipe.state.rate_limiter.verify()).limits == policy.rate.limits
                    async with http(api, "192.0.2.4") as client, http(api, "192.0.2.5") as second:
                        anon = as_context("anonymous")
                        first = await client.post(SEARCH, json={"query": "test"}, headers={**anon, "X-Forwarded-For": "192.0.2.5"})
                        assert first.status_code == 503 and first.json()["error"]["message"] == "downstream fixture"
                        forged = await client.post(SEARCH, json={"query": "test"}, headers={**anon, "X-Forwarded-For": "192.0.2.6"})
                        assert_429(forged)
                        distinct = await second.post(SEARCH, json={"query": "test"}, headers=anon)
                        assert distinct.status_code == 503 and distinct.json()["error"]["message"] == "downstream fixture"
                        assert search_service.search_documents.await_count == 2
                    changed = sample(3, timeout_ms=700, burst=1, day=1)
                    temporary = path.with_suffix(".tmp")
                    temporary.write_text(yaml.safe_dump(changed.model_dump(mode="json")))
                    temporary.replace(path)
                    async with asyncio.timeout(4):
                        while pipe.state.rate_limiter.timeout_ms != 700:
                            await asyncio.sleep(0.05)
                    assert api.state.rate_limiter.timeout_ms == 700
                assert len(pipeline_tasks) == 1 and pipeline_tasks[0].cancelled()
            assert len(api_tasks) == 1 and api_tasks[0].cancelled()

    asyncio.run(run())



class ObservedPool:
    def __init__(self, pool):
        self.pool = pool
        self.acquiring = asyncio.Event()

    @asynccontextmanager
    async def acquire(self):
        self.acquiring.set()
        async with self.pool.acquire() as conn:
            yield conn


@pytest.mark.parametrize("reader_role", ["rag_app", "rag_pipeline"])
@pytest.mark.parametrize("sync_ms, new_admission_ms", [(700, 500), (200, 180)])
def test_budget_refresh_is_independent_of_successful_requests(reader_role, sync_ms, new_admission_ms, caplog):
    async def run():
        async with (isolated_db() as db, role_pool(db, "rag_app") as publisher,
                    role_pool(db, reader_role, max_size=1) as reader):
            initial = sample(burst=1, day=1, timeout_ms=30, policy_sync_timeout_ms=sync_ms)
            writer = rate.RateLimiter(publisher, KEY, initial)
            await writer.publish(initial)
            observed = ObservedPool(reader)
            consumer = rate.RateLimiter(observed, KEY, initial)
            async with reader.acquire():
                with pytest.raises(TimeoutError):
                    await consumer.consume("search", user(), None)
            assert consumer.timeout_ms == 30
            assert await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0

            with pytest.raises(rate.PolicyRejected, match="fixed at startup"):
                await writer.publish(sample(3, timeout_ms=500, policy_sync_timeout_ms=1000))
            assert await db.owner.fetchval("SELECT version FROM api_rate.policy") == initial.version
            changed = sample(3, burst=1, day=1, timeout_ms=new_admission_ms, policy_sync_timeout_ms=sync_ms)
            await writer.publish(changed)
            observed.acquiring.clear()
            task = None
            try:
                async with reader.acquire():
                    task = asyncio.create_task(rate.watch_policy(consumer))
                    async with asyncio.timeout(3):
                        await observed.acquiring.wait()
                    await asyncio.sleep(0.12)
                    assert consumer.timeout_ms == 30
                async with asyncio.timeout(3):
                    while consumer.timeout_ms != new_admission_ms:
                        await asyncio.sleep(0.02)
                assert not any(getattr(r, "event", None) == "rate_limit.sync_failed" for r in caplog.records)
                consumer._observe(initial.version, initial.rate)
                assert consumer.timeout_ms == new_admission_ms  # a late old read cannot roll back the budget
                assert consumer.policy_sync_timeout_ms == sync_ms
                assert await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0
                assert not await db.owner.fetchval("SELECT settings ? 'policy_sync_timeout_ms' FROM api_rate.policy")
                first, _ = await consumer.consume("search", user(), None)
                second, _ = await consumer.consume("search", user(), None)
                assert first.retry_after is None and second.retry_after > 0
                assert await db.owner.fetchval(
                    "SELECT (state->'usage'->'search'->'day'->>1)::int FROM api_rate.counter") == 1

                async with reader.acquire():
                    async with asyncio.timeout(3):
                        while not any(getattr(r, "event", None) == "rate_limit.sync_failed" for r in caplog.records):
                            await asyncio.sleep(0.02)
                assert consumer.timeout_ms == new_admission_ms
            finally:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled() and reader.get_idle_size() == 1

    asyncio.run(run())


def test_alert_history_is_shared_across_policy_versions():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_pipeline") as pipe:
            initial = sample(burst=1, day=1, alert_count=2, alert_cooldown_seconds=1, alert_window_seconds=1)
            writer = rate.RateLimiter(api, KEY, initial)
            reader = rate.RateLimiter(pipe, KEY, initial)
            await writer.publish(initial)
            assert (await writer.consume("search", user(), None))[0].retry_after is None
            denials = [(await reader.consume("search", user(), None))[0] for _ in range(4)]
            assert [decision.repeated_alert for decision in denials] == [False, True, False, False]
            assert await api.fetchval("SELECT jsonb_array_length(state->'denials') FROM api_rate.counter") == 4
            await asyncio.sleep(1.05)  # prior cooldown and observation window expire
            await writer.publish(sample(3, burst=1, day=1, alert_count=5, alert_cooldown_seconds=1,
                                        alert_window_seconds=300))
            fifth, _ = await reader.consume("search", user(), None)
            assert fifth.retry_after > 0 and fifth.repeated_alert

    asyncio.run(run())



def test_publish_replaces_legacy_policy_without_rewriting_existing_window_pairs():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as api, role_pool(db, "rag_pipeline") as pipe:
            initial = sample(1, burst=1, day=1)
            writer = rate.RateLimiter(api, KEY, initial)
            reader = rate.RateLimiter(pipe, KEY, initial)
            await writer.publish(initial)
            assert (await writer.consume("document", user(), None))[0].retry_after is None
            before = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))
            await db.owner.execute(
                "UPDATE api_rate.policy SET settings = settings -"
                " ARRAY['alert_history_seconds', 'alert_history_max_events']::text[] WHERE singleton")

            await writer.publish(sample(2, burst=1, day=1))
            after_publish = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))
            assert after_publish == before
            blocked, _ = await reader.consume("document", user(), None)
            assert blocked.retry_after > 0 and not blocked.daily_alert
            persisted = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))
            assert persisted["usage"]["document"] == before["usage"]["document"]

    asyncio.run(run())


def test_archive_legacy_publication_and_independent_http_quota(monkeypatch, tmp_path, caplog):
    def digest(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    current = sample(version=4).publication_data()
    current["rate"]["limits"]["manager"]["archive"] = {"minute": 1, "day": 10}
    original = yaml.safe_load(DEFAULT_PATH.read_text())
    original["version"] = 2
    original["rate"]["enabled"] = False
    for feature in ("archive", "feedback"):
        del original["rate"]["features"][feature]
        for profile in ("employee", "manager"):
            del original["rate"]["limits"][profile][feature]
    del original["rate"]["limits"]["employee"]["upload"]
    original_digest = digest(original)
    if evidence := os.getenv("RAG_ARCHIVE_LEGACY_EVIDENCE"):
        fixed = json.loads(Path(evidence).read_text())
        assert fixed == {"version": 2, "digest": original_digest, "settings": original["rate"], "digest_input": original}
    assert RateSettings.model_validate(original).publication_data() == original

    tokenize.load_dictionary([], "archive-quota")  # 아래에서 서버의 사전 읽기를 가짜로 바꾸므로 검색이 쓸 사전을 여기서 올림
    monkeypatch.setattr(api_main.ontology, "_current", api_main.ontology.OntologyDictionary(None, ()))
    path = tmp_path / "limits.yaml"
    monkeypatch.setenv("RAG_API_LIMITS_FILE", str(path))
    monkeypatch.setenv("RAG_RATE_LIMIT_KEY", KEY.hex())
    monkeypatch.setenv("ACTIVE_PACKS", "base,it_service")
    monkeypatch.setenv("VECTOR_CHANNEL_ENABLED", "false")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("RAW_BUCKET", "archive-fixture")
    for app in (api_main, pipeline_main):
        monkeypatch.setattr(app, "load_verified_tokenizer", Mock())
    monkeypatch.setattr(api_main.ontology, "reload_if_changed", AsyncMock())
    monkeypatch.setattr(api_departments, "load", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(api_main.term_stats, "refresh", AsyncMock())
    monkeypatch.setattr(api_main, "OpenAIEmbeddingClient", Mock())
    monkeypatch.setattr(pipeline_main, "build_original_store", lambda cfg, **kw: MemoryOriginalStore(cfg.raw_bucket))
    search = AsyncMock(wraps=archive_search.search)
    monkeypatch.setattr(archive_search, "search", search)
    fetchval = asyncpg.pool.PoolConnectionProxy.fetchval

    async def fixed_time(conn, sql, *args, **kwargs):
        if sql == "SELECT clock_timestamp()":
            return NOW
        return await fetchval(conn, sql, *args, **kwargs)

    monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, "fetchval", fixed_time)

    @asynccontextmanager
    async def apps(db, settings):
        path.write_text(yaml.safe_dump(settings))
        startup_settings.cache_clear()
        web, pipe = app_state(api_main.create_app(), None), app_state(pipeline_main.create_app(), None)
        monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
        async with web.router.lifespan_context(web):
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))
            async with pipe.router.lifespan_context(pipe), http(web) as client:
                writer, reader = web.state.rate_limiter, pipe.state.rate_limiter
                roles = [tuple(await limiter.pool.fetchrow(
                    "SELECT session_user, current_user, current_database(), inet_server_port()")) for limiter in (writer, reader)]
                assert roles == [("rag_app", "rag_app", db.name, db.root.port), ("rag_pipeline", "rag_pipeline", db.name, db.root.port)]
                yield writer, reader, client, roles

    async def run():
        async with isolated_db() as db:
            await db.owner.execute("""
                GRANT SELECT ON document, document_version, chunk TO rag_app;
                INSERT INTO document(doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,security_level)
                VALUES ('AR-CURRENT','fixture archive','official_policy',1,'base','FIN',ARRAY['ALL_EMP'],'C');
                INSERT INTO document_version(doc_id,doc_version,raw_markdown,content_hash,effective_from)
                VALUES ('AR-CURRENT','v1.0','accepted archive fixture',repeat('1',64),'2020-01-01');
                UPDATE document SET current_version_id=(SELECT version_id FROM document_version WHERE doc_id='AR-CURRENT')
                WHERE doc_id='AR-CURRENT';
            """)
            await db.owner.execute("INSERT INTO api_rate.policy(singleton,version,digest,settings) VALUES (true,2,$1,$2)",
                                   original_digest, json.dumps(original["rate"]))
            async with apps(db, original) as (writer, reader, client, roles):
                await writer.publish(startup_settings())
                stored = await db.owner.fetchrow("SELECT version,digest,settings FROM api_rate.policy")
                assert (stored["version"], stored["digest"], json.loads(stored["settings"])) == (2, original_digest, original["rate"])
                assert "archive" not in (await reader.verify()).features
                response = await client.post(ARCHIVE, json={"query": "archive"})
                assert response.status_code == 200 and response.json()["results"][0]["doc_id"] == "AR-CURRENT"
                assert not await db.owner.fetchval("SELECT count(*) FROM api_rate.counter")

                active_legacy = json.loads(json.dumps(original))
                active_legacy["version"] = 3
                active_legacy["rate"]["enabled"] = True
                await writer.publish(RateSettings.model_validate(active_legacy))
                assert "archive" not in (await reader.verify()).features
                await writer.consume("search", user(), None)
                before = await db.owner.fetchval("SELECT state FROM api_rate.counter")
                calls = search.await_count
                missing = await client.post(ARCHIVE, json={"query": "archive"})
                assert (missing.status_code, missing.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
                assert search.await_count == calls
                assert await db.owner.fetchval("SELECT state FROM api_rate.counter") == before

            async with apps(db, current) as (writer, reader, client, _):
                policy = await reader.verify()
                assert policy.features["archive"] and policy.limits["manager"]["archive"].minute == 1
                assert await db.owner.fetchval("SELECT version FROM api_rate.policy") == 4
                assert await db.owner.fetchval("SELECT state FROM api_rate.counter") == before
                calls = search.await_count
                invalid = await client.post(ARCHIVE, json={"query": "archive"}, headers=as_context("bad"))
                assert invalid.status_code == 503 and search.await_count == calls
                assert await db.owner.fetchval("SELECT state FROM api_rate.counter") == before
                allowed = await client.post(ARCHIVE, json={"query": "archive"})
                blocked = await client.post(ARCHIVE, json={"query": "archive"})
                assert allowed.status_code == 200 and allowed.json()["trace_id"].startswith("arch-")
                assert_429(blocked)
                assert blocked.headers["retry-after"] == "60" and search.await_count == calls + 1
                assert [(entry.api_path, entry.trace_id) for entry in caplog.records
                        if getattr(entry, "event", None) == "rate_limit.blocked"] == [(ARCHIVE, blocked.json()["error"]["trace_id"])]
                used = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))["usage"]
                assert used["search"] == json.loads(before)["usage"]["search"]
                assert (used["archive"]["minute"][1], used["archive"]["day"][1]) == (1, 1)

                disabled = json.loads(json.dumps(current))
                disabled["version"] = 5
                disabled["rate"]["features"]["archive"] = False
                await writer.publish(RateSettings.model_validate(disabled))
                assert not (await reader.verify()).features["archive"]
                assert (await client.post(ARCHIVE, json={"query": "archive"})).status_code == 200
                assert json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter"))["usage"] == used
                if evidence_out := os.getenv("RAG_ARCHIVE_POLICY_OUT"):
                    Path(evidence_out).write_text(json.dumps(
                        {"legacy_version": 2, "legacy_digest": original_digest, "service_sessions": roles,
                         "policy_versions": [2, 3, 4, 5], "retry_after": blocked.headers["retry-after"], "counters": used},
                        indent=2))

    try:
        asyncio.run(run())
    finally:
        startup_settings.cache_clear()


def test_the_bundled_file_replaces_the_v6_policy_and_an_old_app_cannot_bring_it_back():
    """옛 앱(v6, `request` 묶음이 든 게시 지문)과 새 앱이 섞여 돌 때: 호출 한도 값은 같고, 옛 판의 다시 게시는 거부."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            new = RateSettings.model_validate(yaml.safe_load(DEFAULT_PATH.read_bytes()))
            rate_json = new.rate.model_dump(mode="json")
            old_digest = hashlib.sha256(json.dumps({"version": 6, "policy_sync_timeout_ms": 1000, "rate": rate_json,
                                                    "request": {"qa_question_max_chars": 500}}, sort_keys=True).encode()).hexdigest()
            await db.owner.execute("INSERT INTO api_rate.policy(singleton,version,digest,settings) VALUES (true,6,$1,$2)",
                                   old_digest, json.dumps(rate_json))
            limiter = rate.RateLimiter(pool, KEY, new)
            await limiter.publish(new)
            row = await db.owner.fetchrow("SELECT version, settings FROM api_rate.policy")
            assert (row["version"], json.loads(row["settings"])) == (new.version, rate_json)  # 옛 앱도 읽는 값은 rate 뿐
            with pytest.raises(rate.PolicyRejected):
                await limiter.publish(new.model_copy(update={"version": 6}))
            assert (await limiter.verify()) == new.rate

    asyncio.run(run())
