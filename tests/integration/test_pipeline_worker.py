"""문서 처리 워커(pipeline.md §4)를 실제 스키마(v2.2)에서: 가져오기 · 원본 읽기 · 계획 · 임베딩 · 게시 · 끝내기 · 다시 시도, 인수 시험
T1 · T5 · T11 · T12 · T14 · T16 · T18(§12), 끝까지 잇기(업로드 접수 → 워커 → published → 검색).
원천 버킷은 판을 매기는 가짜(메모리), 임베딩은 가짜(바깥 연결 없음)."""
import asyncio
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import asyncpg
import httpx
import openai
import pytest
from company_rules import ADMIN_PUBLISHES, MANAGER_PUBLISHES
from integration_accounts import LOGIN
from integration_common import FakeEmbedder, intake_basis
from fakes import real_tokenizer_path
from openapi_check import check, sse_items
from requester import headers, install, requester
from storage_fakes import MemoryOriginalStore

from rag_pipeline import worker as W
from rag_pipeline.config import Config as PipelineConfig
from rag_pipeline.ingestion import Job, PgIntake, Reservation, pg_lookup
from rag_pipeline.main import create_app
from rag_pipeline.settings_snapshot import load_pipe_snapshot
from rag_pipeline.storage import (
    OriginalStore,
    S3Storage,
    StorageAccessError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
)
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_check import EmbeddingModelMismatch, require_model
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

FIN = f"SELECT user_id FROM user_account WHERE login_id = '{LOGIN['fin']}'"


def doc(doc_id, *, title="외주 대금 정산 안내", body="## 제1조 (목적)\n외주 대금 정산 절차를 정한다.\n\n## 제2조 (기한)\n대금은 검수 후 30일 안에 정산한다.\n",
        doc_type="official_policy", dept="FIN", start="2026-12-01", extra="") -> str:
    return (f'---\ndoc_id: {doc_id}\ntitle: "{title}"\ndoc_type: {doc_type}\nsource_tier: 1\nknowledge_pack: it_service\n'
            f'dept_owner: {dept}\nallowed_depts: [{dept}]\neffective_from: "{start}"\n{extra}---\n# {title}\n\n{body}')


def imported(doc_id, body, *, reason="low_confidence", confidence=0.4, extra="", **kw) -> str:
    """이관 명령이 분류를 적은 원본. 이 판은 검수를 기다림(`upload(..., is_batch=True)`)."""
    return doc(doc_id, body=body, extra=f'classification_method: "auto_dict_rule"\nconfidence_score: "{confidence}"\nreview_reason: "{reason}"\n{extra}', **kw)


REPLACES_WAITING = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_copy(update={"block_overwrite_pending_review": False})  # 새 판이 앞의 대기 판을 밀어내는 회사


class CountingEmbedder(FakeEmbedder):
    def __init__(self, fail=None):
        super().__init__()
        self.calls, self.fail_passages = [], fail

    def embed_passages(self, texts):
        self.calls.append(list(texts))
        if self.fail_passages:
            raise self.fail_passages
        return super().embed_passages(texts)


@pytest.fixture(scope="module")
def tok():
    return load_tokenizer(real_tokenizer_path())


MINE = "IT-FIN-8%"  # 이 파일이 만드는 문서 · 계보


@pytest.fixture(scope="module", autouse=True)
def _own_rows(test_dsn):
    """세션 DB 를 다른 시험과 나눠 씀: 앞 시험이 남긴 작업은 워커가 가져가지 않게 비우고, 끝나면 이 파일이 만든 문서 · 판 · 조각 · 엣지 ·
    접수 기록 · 결과를 지워 뒤 시험(검색 셈 등)에 섞이지 않게 함."""
    async def sql(*stmts):
        conn = await asyncpg.connect(test_dsn)
        try:
            for q in stmts:
                await conn.execute(q, *(() if "$1" not in q else (MINE,)))
        finally:
            await conn.close()
    asyncio.run(sql("DELETE FROM pipeline_job"))
    async def set_policy():
        conn = await asyncpg.connect(test_dsn)
        try:
            await conn.execute(
                "INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', $1::jsonb)"
                " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value",
                MANAGER_PUBLISHES.model_dump_json(),
            )
        finally:
            await conn.close()
    asyncio.run(set_policy())
    yield
    asyncio.run(sql("DELETE FROM system_setting WHERE setting_key = 'upload_review_permissions'",
                    "DELETE FROM pipeline_job", "DELETE FROM knowledge_assertion WHERE source_doc_id LIKE $1",
                    "DELETE FROM pipeline_job_result WHERE doc_lineage_key LIKE $1", "DELETE FROM document WHERE doc_id LIKE $1",
                    "DELETE FROM document_intake WHERE doc_lineage_key LIKE $1"))


async def upload(pool, store: MemoryOriginalStore, text: str, doc_id: str, *, is_batch: bool = False) -> Job:
    """업로드 접수(B1 의 PgIntake)와 같은 길: 예약 → 저장소 판 → 확정."""
    uploader, intake = str(await pool.fetchval(FIN)), PgIntake(pool)
    data = text.encode()
    job = Job(str(uuid.uuid4()), uploader, doc_id, f"s3://{store.bucket}/{doc_id}.md", None, hashlib.sha256(data).hexdigest(), str(uuid.uuid4()),
              trace_id="adm-w", requires_review=is_batch)
    if is_batch:
        job.intake_id = str(uuid.uuid5(uuid.NAMESPACE_URL, job.job_id))
    basis = await intake_basis(pool, uploader, doc_id)
    async with intake.upload_session(job.job_id) as session:
        await session.reserve(job.job_id, doc_id, uploader=uploader, new_doc=False, trace_id="adm-w",
                              reservation=Reservation(job.intake_id, "official_policy", job.warnings, requires_review=is_batch, **basis))
        await session.prepare_put(job.job_id, job.sha256, len(data))
        ref = store.put(doc_id, data, intake_id=job.intake_id, uploaded_by=uploader)
        job.object_uri, job.object_version = ref.uri, ref.version_id
        await session.record_intake(job, source_type="official_policy", detail={"intake_id": job.intake_id}, ip=None)
    return job


async def run_all(pool, w: W.Worker) -> int:
    n = 0
    async with pool.acquire() as conn:
        while await w.run_once(conn):
            n += 1
    return n


async def result(pool, job: Job):
    return await pool.fetchrow("SELECT * FROM pipeline_job_result WHERE job_id = $1", uuid.UUID(job.job_id))


def make(pool, store, tok, embedder=None, **kw) -> W.Worker:
    return W.Worker(pool, store, embedder or CountingEmbedder(), tok, **kw)


@pytest.mark.parametrize(("doc_id", "body", "limit", "reason", "expected_chunks"), [
    ("IT-FIN-855", "## 재무 장\n" + "다" * 600, 128, None, None),  # 851 은 판 목록 쪽 넘기기 시험이 씀
    ("IT-FIN-852", f"## {'나' * 1100}\n| 값 |\n|---|\n| {'다' * 4096} |", 1024, "DATA:EMBED_TOKEN_LIMIT", None),
    ("IT-FIN-853", "".join(f"## 장 {i}\n본문.\n" for i in range(1000)), 1024, "DATA:TOO_MANY_CHUNKS", None),
    ("IT-FIN-854", f"## {'나' * 1001}\n켰다가나{'다' * 6}", 1024, None, ["켰다", "가", "나다"] + ["다"] * 5),
])
def test_upload_worker_token_limit_is_visible_in_get_and_sse(with_pool, tok, doc_id, body, limit, reason, expected_chunks):
    async def go(pool):
        store = MemoryOriginalStore()
        app = create_app()
        app.dependency_overrides[get_auth_context] = requester
        app.state.pool = pool
        app.state.active_pack, app.state.upload_review_policy = "it_service", ADMIN_PUBLISHES
        app.state.cfg = PipelineConfig("unused", "raw", embed_max_tokens=limit)
        app.state.departments = {"FIN": True}
        app.state.lookup_doc = pg_lookup(pool)
        app.state.intake = PgIntake(pool)
        app.state.original_store = store
        warning = ["WARN:UNKNOWN_KEY:redacted"]
        source = doc(doc_id, title="시험 규정", body=body,
                     extra="chapter_id: ch01\nchapter_name: 시험 장\nextra_field: synthetic\n").encode()
        published = []

        async def before_publish(conn, job, processed):
            published.append(processed.version_id)

        w = make(pool, store, tok, embed_max_tokens=app.state.cfg.embed_max_tokens, hooks={"before_publish": before_publish})
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers(LOGIN["admin"])) as client:
            response = await client.post("/admin/v1/ingestion/uploads", data={"mode": "new", "doc_id": doc_id},
                                         files={"file": ("test.md", source, "text/markdown")})
            check(app, response)
            assert response.status_code == 202, response.text
            accepted = response.json()
            assert accepted["status"] == "accepted" and accepted["warnings"] == warning
            pending = (await client.get(accepted["status_url"])).json()
            assert pending["status"] == "accepted" and pending["warnings"] == warning and pending["errors"] == []
            assert store.raw_bytes(doc_id) == source

            assert await run_all(pool, w) == 1
            polling = await client.get(accepted["status_url"])
            events = await client.get(accepted["events_url"])
            check(app, polling)
            check(app, events)
            assert polling.status_code == events.status_code == 200
            terminal = polling.json()
            (event,) = sse_items(events.text)
            assert (event["event"], json.loads(event["data"])) == ("status", terminal)
            assert terminal["warnings"] == warning

        row = await pool.fetchrow("SELECT outcome, result_code, version_id, attempt_count FROM pipeline_job_result WHERE job_id = $1",
                                  uuid.UUID(accepted["job_id"]))
        assert row["attempt_count"] == 0
        if reason:
            assert terminal["status"] == "failed" and terminal["errors"] == [reason] and terminal["version_id"] is None
            assert (row["outcome"], row["result_code"], row["version_id"]) == ("failed", reason, None)
            assert w.embedder.calls == published == []
            for table in ("document", "document_version", "chunk"):
                assert not await pool.fetchval(f"SELECT EXISTS (SELECT FROM {table} WHERE doc_id = $1)", doc_id)
        else:
            assert terminal["status"] == "published" and terminal["errors"] == []
            assert (row["outcome"], row["result_code"]) == ("done", None) and published == [str(row["version_id"])]
            passages = [text for call in w.embedder.calls for text in call]
            assert len(passages) > 1 and max(len(tok.encode("passage: " + text).ids) for text in passages) <= limit
            stored = await pool.fetch("SELECT content FROM chunk WHERE version_id = $1 ORDER BY chunk_index", row["version_id"])
            assert len(stored) == len(passages)
            if expected_chunks is not None:
                assert [chunk["content"] for chunk in stored] == expected_chunks
                assert [len(tok.encode("passage: " + text).ids) for text in passages] == [limit] * len(stored)

    with_pool(go)


def test_new_document_is_published_in_one_transaction_with_its_result(with_pool, tok):
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-801", extra="step_next: [T-FIN]\nrequired_form_id: T-HR\n"), "IT-FIN-801")
        w = make(pool, s3, tok)
        assert await run_all(pool, w) == 1
        d = await pool.fetchrow("SELECT * FROM document WHERE doc_id = 'IT-FIN-801'")
        v = await pool.fetchrow("SELECT * FROM document_version WHERE doc_id = 'IT-FIN-801'")
        chunks = await pool.fetch("SELECT chunk_id, chunk_index, section_path, content, tsv::text AS tsv, embedding::text AS e,"
                                  " applied_dict_version FROM chunk WHERE version_id = $1 ORDER BY chunk_index", v["version_id"])
        edges = await pool.fetch("SELECT relation_type, subject_key, object_key, object_name, evidence_version_id, security_level, allowed_depts,"
                                 " is_active FROM knowledge_assertion WHERE source_doc_id = 'IT-FIN-801' ORDER BY relation_type")
        left = await pool.fetchval("SELECT count(*) FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        return d, v, chunks, edges, await result(pool, j), left, (await PgIntake(pool).get(j.job_id)), w.embedder.calls
    d, v, chunks, edges, r, left, status, calls = with_pool(go)
    assert (d["current_version_id"], d["title"], d["dept_owner"], list(d["allowed_depts"]), d["security_level"]) == (
        v["version_id"], "외주 대금 정산 안내", "FIN", ["FIN"], "B")
    assert (v["doc_version"], v["version_status"], v["effective_from"], v["effective_to"], v["source_origin"]) == (
        "v1.0", "active", date(2026, 12, 1), None, "pipeline")
    assert str(v["source_intake_id"]) == r["intake_id"].__str__() and v["uploaded_by"] is not None
    assert v["raw_markdown"].startswith("---\ndoc_id: IT-FIN-801\n") and "security_level: B" in v["raw_markdown"]
    assert [c["chunk_id"] for c in chunks] == ["IT-FIN-801::v1.0::c001", "IT-FIN-801::v1.0::c002"]
    assert [c["chunk_index"] for c in chunks] == [1, 2] and all(c["tsv"] and len(json.loads(c["e"])) == 1024 for c in chunks)
    assert sum(len(c) for c in calls) == 2  # 새 문서는 모두 계산
    assert [(e["relation_type"], e["subject_key"], e["object_key"], e["object_name"]) for e in edges] == [  # 다른 문서의 제목은 적지 않음
        ("precedes", "IT-FIN-801", "T-FIN", "T-FIN"), ("requiresForm", "IT-FIN-801", "T-HR", "T-HR")]
    assert all(e["evidence_version_id"] == v["version_id"] and e["is_active"] and e["security_level"] == "B" for e in edges)
    assert (r["outcome"], r["result_code"], r["version_id"], r["attempt_count"], r["trace_id"]) == ("done", None, v["version_id"], 0, "adm-w")
    assert r["started_at"] is not None and left == 0
    assert (status.status, status.doc_version, status.version_id) == ("published", "v1.0", str(v["version_id"]))


def test_new_version_archives_the_old_rejects_pending_reuses_embeddings_and_changes_doc_type(with_pool, tok):
    """개정(4.3): 이전 현행 archived · 종료일 = 새 시행일 - 1일, 검수 대기 rejected, 같은 조각은 임베딩 재사용(3.5),
    문서 종류가 바뀐 새 판은 같은 키의 다음 판으로 게시되고 document.doc_type 이 바뀜(T18), 규칙 엣지는 새 판으로."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-802", extra="step_next: [T-FIN]\n"), "IT-FIN-802")
        w = make(pool, s3, tok)
        await run_all(pool, w)
        old = await pool.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'IT-FIN-802'")
        pending = await pool.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                      " VALUES ('IT-FIN-802', 'v1.1', '-', $1, 'pending_review') RETURNING version_id", "1" * 64)
        w.embedder.calls.clear()
        body = "## 제1조 (목적)\n외주 대금 정산 절차를 정한다.\n\n## 제2조 (기한)\n대금은 검수 후 20일 안에 정산한다.\n"
        j = await upload(pool, s3, doc("IT-FIN-802", body=body, doc_type="ojt_guide", start="2027-01-01", extra="step_next: [T-HR]\n"),
                         "IT-FIN-802")
        await run_all(pool, w)
        d = await pool.fetchrow("SELECT doc_type, current_version_id FROM document WHERE doc_id = 'IT-FIN-802'")
        vs = {r["doc_version"]: r for r in await pool.fetch("SELECT * FROM document_version WHERE doc_id = 'IT-FIN-802'")}
        edges = await pool.fetch("SELECT object_key, is_active FROM knowledge_assertion WHERE source_doc_id = 'IT-FIN-802' ORDER BY object_key")
        return old, pending, d, vs, edges, w.embedder.calls, await result(pool, j)
    old, pending, d, vs, edges, calls, r = with_pool(go)
    assert (vs["v1.0"]["version_id"], vs["v1.0"]["version_status"], vs["v1.0"]["effective_to"]) == (old, "archived", date(2026, 12, 31))
    assert vs["v1.1"]["version_id"] == pending and vs["v1.1"]["version_status"] == "rejected"
    assert vs["v1.2"]["version_status"] == "active" and d["current_version_id"] == vs["v1.2"]["version_id"] == r["version_id"]
    assert d["doc_type"] == "ojt_guide"
    assert sum(len(c) for c in calls) == 1  # 제1조는 같은 입력 글이라 재사용, 제2조만 계산
    assert [(e["object_key"], e["is_active"]) for e in edges] == [("T-FIN", False), ("T-HR", True)]


def test_same_content_again_is_skipped(with_pool, tok):
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-803"), "IT-FIN-803")
        w = make(pool, s3, tok)
        await run_all(pool, w)
        j = await upload(pool, s3, doc("IT-FIN-803").replace("\n", "\r\n").encode().decode(), "IT-FIN-803")  # 바이트는 달라도 내용 같음(4.7)
        await run_all(pool, w)
        return await result(pool, j), await pool.fetchval("SELECT count(*) FROM document_version WHERE doc_id = 'IT-FIN-803'"), \
            (await PgIntake(pool).get(j.job_id)).status
    r, n, status = with_pool(go)
    assert (r["outcome"], r["result_code"], n, status) == ("skipped", "SKIP:UNCHANGED", 1, "skipped")


def test_older_source_version_committed_late_is_skipped_as_superseded(with_pool, tok, caplog):
    """T1: 같은 키의 두 판에서 새 판이 먼저 처리되면, 늦게 온 옛 판은 현행이 되지 않음(SKIP:SUPERSEDED, 불변식 8)."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        old = await upload(pool, s3, doc("IT-FIN-804", title="옛 판"), "IT-FIN-804")
        new = await upload(pool, s3, doc("IT-FIN-804", title="새 판"), "IT-FIN-804")
        # 옛 판 접수가 늦게 커밋된 것처럼: 옛 작업을 뒤로 미뤄 새 판이 먼저 처리되게
        await pool.execute("UPDATE pipeline_job SET created_at = now() + interval '1 hour' WHERE job_id = $1", uuid.UUID(old.job_id))
        with caplog.at_level("INFO"):
            await run_all(pool, make(pool, s3, tok))
        title = await pool.fetchval("SELECT title FROM document WHERE doc_id = 'IT-FIN-804'")
        return await result(pool, new), await result(pool, old), title, old.object_version, new.object_version
    new, old, title, old_ver, new_ver = with_pool(go)
    assert (new["outcome"], new["result_code"]) == ("done", None)
    assert (old["outcome"], old["result_code"]) == ("skipped", "SKIP:SUPERSEDED") and title == "새 판"
    recs = [r for r in caplog.records if getattr(r, "event", None) == "worker.superseded"]
    assert len(recs) == 1 and getattr(recs[0], "code", None) == "SKIP:SUPERSEDED"
    assert f"version={old_ver}" in recs[0].getMessage() and f"prior={new_ver}" in recs[0].getMessage()


def test_document_created_by_someone_else_meanwhile_makes_the_worker_plan_again(with_pool, tok):
    """T5: 같은 새 문서를 다른 쪽(워커 · 팩)이 먼저 만들면, 이 워커는 잠근 뒤 계획이 틀림을 보고 다시 계획(문서 행 하나)."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-805"), "IT-FIN-805")
        seen = []

        async def other(conn, job, p):
            seen.append(p.branch.kind)
            if len(seen) == 1:
                await pool.execute("INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, allowed_depts, security_level)"
                                   " VALUES ('IT-FIN-805', '팩 문서', 'official_policy', 'it_service', 'FIN', '{FIN}', 'B')")
        await run_all(pool, make(pool, s3, tok, hooks={"before_publish": other}))
        return seen, await result(pool, j), await pool.fetchval("SELECT count(*) FROM document WHERE doc_id = 'IT-FIN-805'")
    seen, r, n = with_pool(go)
    assert seen == ["new_doc", "version_up"] and r["outcome"] == "done" and n == 1


class Picky(CountingEmbedder):
    """살아 있는 서버: 다시 하기 전의 짧은 물음에는 답하고, 문서의 조각에서만 실패."""
    def embed_passages(self, texts):
        return FakeEmbedder.embed_passages(self, texts) if texts == ["확인"] else super().embed_passages(texts)


def test_embedding_timeout_retries_later_then_gives_up_and_wrong_dimension_fails_at_once(with_pool, tok):
    """T11: 시간 초과는 pending + 시도 수 + 다음 시각으로 되돌리고, 상한을 넘으면 TEMP:RETRY_EXHAUSTED. 차원 오류는 OPS 로 바로 끝. 현행 그대로."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        timeout = openai.APITimeoutError(request=None)
        j = await upload(pool, s3, doc("IT-FIN-806"), "IT-FIN-806")
        w = make(pool, s3, tok, Picky(fail=timeout))
        await run_all(pool, w)
        after_one = await pool.fetchrow("SELECT job_status, attempt_count, next_run_at - now() AS wait, locked_by FROM pipeline_job"
                                        " WHERE job_id = $1", uuid.UUID(j.job_id))
        ready = "UPDATE pipeline_job SET next_run_at = now() WHERE job_id = $1"
        for _ in range(4):
            await pool.execute(ready, uuid.UUID(j.job_id))
            await run_all(pool, w)
        k = await upload(pool, s3, doc("IT-FIN-807"), "IT-FIN-807")
        await run_all(pool, make(pool, s3, tok, CountingEmbedder(fail=ValueError("임베딩 차원 512 < 1024"))))
        return after_one, await result(pool, j), await result(pool, k), \
            await pool.fetchval("SELECT count(*) FROM document WHERE doc_id IN ('IT-FIN-806', 'IT-FIN-807')")
    after_one, r, k, docs = with_pool(go)
    assert (after_one["job_status"], after_one["attempt_count"], after_one["locked_by"]) == ("pending", 1, None)
    assert timedelta(seconds=5) < after_one["wait"] <= timedelta(seconds=10)
    assert (r["outcome"], r["result_code"], r["attempt_count"]) == ("failed", "TEMP:RETRY_EXHAUSTED:TEMP:EMBED_TIMEOUT", 4)
    assert (k["outcome"], k["result_code"]) == ("failed", "OPS:EMBED_RESPONSE") and docs == 0


def test_no_permission_on_s3_or_pg_fails_without_retry(with_pool, tok):
    """T12: 권한 없음은 OPS 로 바로 끝(다시 하지 않음)."""
    async def go(pool):
        store = MemoryOriginalStore()
        a = await upload(pool, store, doc("IT-FIN-808"), "IT-FIN-808")
        store.fail["open"] = StorageAccessError("AccessDenied")
        await run_all(pool, make(pool, store, tok))
        store.fail.clear()
        b = await upload(pool, store, doc("IT-FIN-809"), "IT-FIN-809")

        async def denied(conn, job, p):
            raise asyncpg.InsufficientPrivilegeError("permission denied for table chunk")
        await run_all(pool, make(pool, store, tok, hooks={"before_publish": denied}))
        return await result(pool, a), await result(pool, b)
    a, b = with_pool(go)
    assert (a["outcome"], a["result_code"], a["attempt_count"]) == ("failed", "OPS:STORE_ACCESS", 0)
    assert (b["outcome"], b["result_code"]) == ("failed", "OPS:PG_PERMISSION")


@pytest.mark.parametrize("body, code", [("", "DATA:EMPTY_BODY"), ("   \n", "DATA:EMPTY_BODY")])
def test_title_only_document_is_not_published(with_pool, tok, body, code):
    """T14: 제목만 있는 문서(청크 0)는 게시하지 않음."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        doc_id = f"IT-FIN-81{len(body)}"
        j = await upload(pool, s3, doc(doc_id, body=body), doc_id)
        await run_all(pool, make(pool, s3, tok))
        return await result(pool, j), await pool.fetchval("SELECT count(*) FROM document WHERE doc_id = $1", doc_id)
    r, n = with_pool(go)
    assert (r["outcome"], r["result_code"], n) == ("failed", code, 0)


def test_checksum_mismatch_and_missing_source_fail(with_pool, tok):
    async def go(pool):
        store = MemoryOriginalStore()
        a = await upload(pool, store, doc("IT-FIN-820"), "IT-FIN-820")
        await pool.execute("UPDATE document_intake SET file_hash = $1 WHERE intake_id = $2", "0" * 64, uuid.UUID(a.intake_id))
        b = await upload(pool, store, doc("IT-FIN-821"), "IT-FIN-821")
        store.clear_versions("IT-FIN-821")
        await run_all(pool, make(pool, store, tok))
        return await result(pool, a), await result(pool, b)
    a, b = with_pool(go)
    assert a["result_code"] == "DATA:CHECKSUM_MISMATCH" and b["result_code"] == "DATA:SOURCE_MISSING"


def test_dept_owner_changed_by_the_admin_screen_fails_the_new_version(with_pool, tok):
    """경계 계약 1.2: 소관 부서는 관리 화면만 바꿈. 처리하는 동안 바뀌었으면 DATA:DEPT_OWNER_CHANGED, 현행 그대로."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-822"), "IT-FIN-822")
        await run_all(pool, make(pool, s3, tok))
        await pool.execute("UPDATE document SET dept_owner = 'HR' WHERE doc_id = 'IT-FIN-822'")
        j = await upload(pool, s3, doc("IT-FIN-822", title="새 제목"), "IT-FIN-822")
        await run_all(pool, make(pool, s3, tok))
        return await result(pool, j), await pool.fetchval("SELECT title FROM document WHERE doc_id = 'IT-FIN-822'")
    r, title = with_pool(go)
    assert (r["outcome"], r["result_code"], title) == ("failed", "DATA:DEPT_OWNER_CHANGED", "외주 대금 정산 안내")


@pytest.mark.parametrize("first, second, state, claimed", [
    ("ingest", "ingest", "later", "second"), ("ingest", "ingest", "due", "first"), ("ingest", "ingest", "processing", None),
    ("restore", "ingest", "later", None), ("ingest", "restore", "later", None), ("delete", "ingest", "later", None), ("ingest", "delete", "later", None)])
def test_only_an_upload_passes_an_earlier_upload_that_waits_to_be_tried_again(with_pool, tok, first, second, state, claimed):
    """같은 계보는 한 번에 하나이고 온 차례대로(불변식 9, §4.6). 다시 할 때를 기다리는 올리기를 뒤의 올리기가 지나가는 것만 예외."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        jobs = [await upload(pool, s3, doc("IT-FIN-823", title=title), "IT-FIN-823") for title in ("첫째", "둘째")]
        ids = {name: uuid.UUID(j.job_id) for name, j in zip(("first", "second"), jobs)}
        async with pool.acquire() as conn:
            change = conn.transaction()
            await change.start()
            await conn.execute("ALTER TABLE pipeline_job DISABLE TRIGGER USER; ALTER TABLE pipeline_job DROP CONSTRAINT chk_pipeline_job_type_refs")  # 종류만 바꿔 차례를 봄
            for name, kind in (("first", first), ("second", second)):
                await conn.execute("UPDATE pipeline_job SET job_type = $2 WHERE job_id = $1", ids[name], kind)
            await conn.execute("UPDATE pipeline_job SET next_run_at = now() + $2 * interval '1 hour', job_status = $3 WHERE job_id = $1", ids["first"],
                               1 if state == "later" else 0, "processing" if state == "processing" else "pending")
            row = await conn.fetchrow(W.CLAIM_SQL, [], True, "md")
            await change.rollback()
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key = 'IT-FIN-823'")
        return next((name for name, job_id in ids.items() if row and row["job_id"] == job_id), None)
    assert with_pool(go) == claimed


def test_claim_waits_for_a_due_earlier_job_and_skips_a_locked_lineage(with_pool, tok):
    """먼저 온 작업의 계보 잠금을 다른 세션이 쥐고 있으면 뒤 작업도 가져가지 않고 넘어감."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        first = await upload(pool, s3, doc("IT-FIN-823"), "IT-FIN-823")
        second = await upload(pool, s3, doc("IT-FIN-823", title="둘째"), "IT-FIN-823")
        await pool.execute("UPDATE pipeline_job SET job_status = 'processing' WHERE job_id = $1", uuid.UUID(first.job_id))
        other = await upload(pool, s3, doc("IT-FIN-824"), "IT-FIN-824")
        w = make(pool, s3, tok)
        async with pool.acquire() as holder, pool.acquire() as conn:
            await holder.execute("SELECT pg_advisory_lock(4, hashtext('IT-FIN-824'))")
            got = await w.claim(conn)
            partial = await conn.fetchval(ADVISORY)  # 작업 잠금만 잡고 계보 잠금을 못 잡은 경우 작업 잠금을 풂
            await holder.execute("SELECT pg_advisory_unlock(4, hashtext('IT-FIN-824'))")
            if got:
                await pool.execute("UPDATE pipeline_job SET job_status = 'pending' WHERE job_id = $1", got.job_id)
                await w.release(conn, got)
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key IN ('IT-FIN-823', 'IT-FIN-824')")
        return got, partial
    got, partial = with_pool(go)
    assert got is None and partial == 0  # 둘째는 첫째를 기다리고, IT-FIN-824 는 계보 잠금이 잡혀 있음


def test_processing_job_without_a_live_owner_is_taken_over(with_pool, tok):
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-825"), "IT-FIN-825")
        w = make(pool, s3, tok)
        async with pool.acquire() as owner:
            held = await w.claim(owner)
            kept = await w.take_over()  # 주인 세션이 살아 있으면 그대로
            await owner.execute("SELECT pg_advisory_unlock_all()")  # 주인이 죽은 것처럼
        freed = await w.take_over()
        status = await pool.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        await run_all(pool, w)
        return held is not None, kept, freed, status, await result(pool, j)
    held, kept, freed, status, r = with_pool(go)
    assert held and kept == 0 and freed == 1 and status == "pending" and r["outcome"] == "done"


def test_finishing_a_job_that_was_taken_over_writes_nothing(with_pool, tok):
    """불변식 6: 결과는 한 번. 작업 행이 이미 processing 이 아니면 게시 트랜잭션을 되돌림."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-826"), "IT-FIN-826")

        async def stolen(conn, job, p):
            await pool.execute("UPDATE pipeline_job SET job_status = 'pending' WHERE job_id = $1", job.job_id)
        w = make(pool, s3, tok, hooks={"before_publish": stolen})
        async with pool.acquire() as conn:
            job = await w.claim(conn)
            try:
                await w.process(conn, job)
            except RuntimeError:
                pass
            await w.release(conn, job)
        return await result(pool, j), await pool.fetchval("SELECT count(*) FROM document WHERE doc_id = 'IT-FIN-826'")
    r, n = with_pool(go)
    assert r is None and n == 0


def test_server_account_can_only_insert_restore_jobs(with_pool):
    """T16: 서버 계정(rag_app)이 작업 표에 ingest · delete 를 넣으면 가드 트리거가 막음(restore 만, 16차 3절 보충 #2)."""
    async def go(pool):
        async with pool.acquire() as conn:
            await conn.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_app') THEN CREATE ROLE rag_app; END IF; END $$")
            await conn.execute("GRANT SELECT, INSERT ON pipeline_job TO rag_app")
            v = await conn.fetchrow("SELECT doc_id, version_id FROM document_version WHERE version_status = 'archived' LIMIT 1")
            out = []
            for job_type, intake, target in [("ingest", None, None), ("delete", None, None), ("restore", None, v["version_id"])]:
                try:
                    async with conn.transaction():
                        await conn.execute("SET LOCAL ROLE rag_app")
                        await conn.execute("INSERT INTO pipeline_job (job_type, doc_lineage_key, doc_id, target_version_id) VALUES ($1, $2, $3, $4)",
                                           job_type, v["doc_id"], v["doc_id"] if job_type == "restore" else None, target)
                        raise asyncio.CancelledError  # 넣은 행은 되돌림
                except asyncio.CancelledError:
                    out.append("ok")
                except asyncpg.InsufficientPrivilegeError:
                    # The reviewed v2.2 role guard uses SQLSTATE 42501.
                    out.append("blocked")
            return out
    assert with_pool(go) == ["blocked", "blocked", "ok"]


def test_upload_to_worker_to_published_to_search(api, monkeypatch, tok, test_dsn):
    """끝까지 잇기: 업로드 접수 → 워커 → published → 검색 결과에 그 문서가 나옴(임베딩 가짜)."""
    install(monkeypatch)

    async def run(client, conn):
        pool = await asyncpg.create_pool(test_dsn)
        try:
            s3 = MemoryOriginalStore()
            j = await upload(pool, s3, doc("IT-FIN-830", title="시연 소모품 정산 안내",
                                           body="## 제1조 (정산)\n소모품 구매 비용은 구매일로부터 10영업일 안에 정산한다.\n"), "IT-FIN-830")
            before = (await client.post("/api/v1/search/documents", json={"query": "소모품 정산", "limit": 30},
                                        headers=headers(LOGIN["fin"]))).json()
            await run_all(pool, make(pool, s3, tok))
            status = (await PgIntake(pool).get(j.job_id)).status
            after = (await client.post("/api/v1/search/documents", json={"query": "소모품 정산", "limit": 30},
                                       headers=headers(LOGIN["fin"]))).json()
            return before, status, after
        finally:
            await pool.close()
    before, status, after = api(run)
    assert "IT-FIN-830" not in [d["doc_id"] for d in before["documents"]]
    assert status == "published" and "IT-FIN-830" in [d["doc_id"] for d in after["documents"]]


def test_new_document_without_a_pack_is_found_in_an_ecommerce_company(api, monkeypatch, tok, test_dsn):
    """이커머스를 켠 회사가 업무 팩을 보내지 않고 새 문서를 올림 → 게시 → 검색에 나옴."""
    install(monkeypatch)

    async def switch(pack):
        conn = await asyncpg.connect(test_dsn)
        try:
            await conn.execute("UPDATE system_setting SET setting_value = $1::jsonb, version = version + 1 WHERE setting_key = 'active_packs'",
                               json.dumps({"active_pack": pack, "active_packs": ["base", pack]}))
        finally:
            await conn.close()

    async def run(client, conn):
        async with asyncpg.create_pool(test_dsn) as pool:
            store, pipe = MemoryOriginalStore(), create_app()
            pipe.dependency_overrides[get_auth_context] = requester
            pipe.state.pool, pipe.state.cfg, pipe.state.original_store = pool, PipelineConfig("unused", "raw"), store
            pipe.state.lookup_doc, pipe.state.intake = pg_lookup(pool), PgIntake(pool)
            pipe.state.settings_snapshot, pipe.state.upload_review_policy = await load_pipe_snapshot(conn), ADMIN_PUBLISHES
            transport = httpx.ASGITransport(app=pipe, client=("127.0.0.1", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers(LOGIN["admin"])) as uploader:
                res = await uploader.post("/admin/v1/ingestion/uploads", files={"file": (
                    "a.md", "## 제1조 (포장)\n상품권 포장 상자는 월말에 센다.\n".encode(), "text/markdown")}, data={
                    "mode": "new", "doc_id": "IT-FIN-880", "title": "상품권 포장 안내", "doc_type": "official_policy", "source_tier": "1",
                    "dept_owner": "FIN", "allowed_depts": "ALL_EMP", "effective_from": "2026-12-01"})
            assert res.status_code == 202, res.text
            await run_all(pool, make(pool, store, tok))
            found = (await client.post("/api/v1/search/documents", json={"query": "상품권 포장", "limit": 30},
                                       headers=headers(LOGIN["fin"]))).json()
            return found, await conn.fetchval("SELECT knowledge_pack FROM document WHERE doc_id = 'IT-FIN-880'")
    asyncio.run(switch("ecommerce"))
    try:
        found, pack = api(run)
    finally:
        asyncio.run(switch("it_service"))
    assert pack == "ecommerce" and "IT-FIN-880" in [d["doc_id"] for d in found["documents"]]


def test_state_changed_after_planning_makes_the_worker_plan_again(with_pool, tok):
    """§4.4 ⑤-2: 처리하는 동안 서버가 상태를 바꾸면(여기서는 검수 대기 판이 생김) 잠근 뒤 다르다는 것을 보고 다시 계획."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-831"), "IT-FIN-831")
        await run_all(pool, make(pool, s3, tok))
        j = await upload(pool, s3, doc("IT-FIN-831", title="개정"), "IT-FIN-831")
        seen = []

        async def server(conn, job, p):
            seen.append(p.doc_version)
            if len(seen) == 1:
                await pool.execute("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                   " VALUES ('IT-FIN-831', 'v1.1', '-', $1, 'pending_review')", "2" * 64)
        await run_all(pool, make(pool, s3, tok, hooks={"before_publish": server}))
        vs = dict(await pool.fetch("SELECT doc_version, version_status FROM document_version WHERE doc_id = 'IT-FIN-831'"))
        return seen, vs, await result(pool, j)
    seen, vs, r = with_pool(go)
    assert seen == ["v1.1", "v1.2"] and vs == {"v1.0": "archived", "v1.1": "rejected", "v1.2": "active"} and r["outcome"] == "done"


def test_new_version_keeps_the_documents_acl_and_grade_a_gets_no_edges(with_pool, tok):
    """열람 값은 문서 값(16차 4절 #8): 관리 화면이 넓힌 값을 새 판이 되돌리지 않고, 판 머리말에도 문서 값을 적음. A급은 규칙 엣지 없음."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-832"), "IT-FIN-832")
        w = make(pool, s3, tok)
        await run_all(pool, w)
        await pool.execute("UPDATE document SET allowed_depts = '{ALL_EMP}', security_level = 'C' WHERE doc_id = 'IT-FIN-832'")
        await upload(pool, s3, doc("IT-FIN-832", title="개정"), "IT-FIN-832")
        await run_all(pool, w)
        d = await pool.fetchrow("SELECT allowed_depts, security_level, current_version_id FROM document WHERE doc_id = 'IT-FIN-832'")
        raw = await pool.fetchval("SELECT raw_markdown FROM document_version WHERE version_id = $1", d["current_version_id"])
        a = await upload(pool, s3, doc("IT-FIN-833", extra="security_level: A\nstep_next: [T-FIN]\n"), "IT-FIN-833")
        await run_all(pool, w)
        edges = await pool.fetchval("SELECT count(*) FROM knowledge_assertion WHERE source_doc_id = 'IT-FIN-833'")
        da = await pool.fetchrow("SELECT security_level, is_discoverable FROM document WHERE doc_id = 'IT-FIN-833'")
        return d, raw, await result(pool, a), edges, da
    d, raw, a, edges, da = with_pool(go)
    assert (list(d["allowed_depts"]), d["security_level"]) == (["ALL_EMP"], "C")
    assert "allowed_depts: [ALL_EMP]" in raw and "security_level: C" in raw
    assert a["outcome"] == "done" and edges == 0 and (da["security_level"], da["is_discoverable"]) == ("A", False)


def test_a_done_version_missing_from_the_listing_counts_as_newer(with_pool, tok):
    """목록 늦음(직접 열면 존재)은 TEMP:STORE_READ 재시도, 저장소에도 정말 없는 끝난 판은 SKIP:SUPERSEDED(불변식 8 · §2.3)."""
    async def go(pool):
        store = MemoryOriginalStore()
        old = await upload(pool, store, doc("IT-FIN-834", title="옛 판"), "IT-FIN-834")
        new = await upload(pool, store, doc("IT-FIN-834", title="새 판"), "IT-FIN-834")
        await pool.execute("UPDATE pipeline_job SET created_at = now() + interval '1 hour' WHERE job_id = $1", uuid.UUID(old.job_id))
        w = make(pool, store, tok)
        async with pool.acquire() as conn:
            await w.run_once(conn)  # 새 판 게시
        # 1) 끝난 판을 목록에서만 숨김(직접 열면 존재) → 건너뛰지 않고 TEMP:STORE_READ 재시도 대기.
        store.hide_from_listing("IT-FIN-834", new.object_version)
        async with pool.acquire() as conn:
            await w.run_once(conn)
        pending = await pool.fetchrow("SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1", uuid.UUID(old.job_id))
        # 2) 저장소에서도 정말 없어진 경우 → 지금처럼 SKIP:SUPERSEDED.
        store.remove_version("IT-FIN-834", new.object_version)
        await pool.execute("UPDATE pipeline_job SET next_run_at = now() - interval '1 second' WHERE job_id = $1", uuid.UUID(old.job_id))
        await run_all(pool, w)
        return dict(pending), await result(pool, old)
    pending, res = with_pool(go)
    assert (pending["job_status"], pending["attempt_count"]) == ("pending", 1)
    assert (res["outcome"], res["result_code"]) == ("skipped", "SKIP:SUPERSEDED")


def test_new_version_waits_when_head_does_not_confirm_the_done_version_then_publishes(with_pool, tok):
    """끝난 옛 판이 목록에 없고 S3 HEAD 가 판 ID 없이 200 을 주면 새 판은 재시도로 남고, 목록이 돌아오면 현행이 된다."""
    async def go(pool):
        store = MemoryOriginalStore()
        old = await upload(pool, store, doc("IT-FIN-856", title="옛 판"), "IT-FIN-856")
        w = make(pool, store, tok)
        assert await run_all(pool, w) == 1
        new = await upload(pool, store, doc("IT-FIN-856", title="새 판"), "IT-FIN-856")
        store.hide_from_listing("IT-FIN-856", old.object_version)
        # 확인 판정은 실제 S3 어댑터의 것을 쓴다.
        store.has_version = OriginalStore(S3Storage(SimpleNamespace(head_object=lambda **_: {}), "raw")).has_version
        async with pool.acquire() as conn:
            await w.run_once(conn)
        pending = await pool.fetchrow("SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1", uuid.UUID(new.job_id))
        store._held("IT-FIN-856", old.object_version).listed = True
        await pool.execute("UPDATE pipeline_job SET next_run_at = now() - interval '1 second' WHERE job_id = $1", uuid.UUID(new.job_id))
        await run_all(pool, w)
        current = await pool.fetchval("SELECT v.raw_markdown FROM document d JOIN document_version v ON v.version_id = d.current_version_id"
                                    " WHERE d.doc_id = 'IT-FIN-856'")
        return pending and dict(pending), await result(pool, new), current
    pending, res, current = with_pool(go)
    assert pending == {"job_status": "pending", "attempt_count": 1}
    assert res["outcome"] == "done" and "새 판" in current


def test_listing_lag_store_reads_run_outside_the_jobs_transaction(with_pool, tok):
    """목록 늦음 확인(§2.3): read_version · versions · has_version 은 작업 연결의 트랜잭션 밖에서 불린다(저장소 지연이 DB 잠금을 잡지 않음)."""
    async def go(pool):
        store = MemoryOriginalStore()
        old = await upload(pool, store, doc("IT-FIN-839", title="옛 판"), "IT-FIN-839")
        new = await upload(pool, store, doc("IT-FIN-839", title="새 판"), "IT-FIN-839")
        await pool.execute("UPDATE pipeline_job SET created_at = now() + interval '1 hour' WHERE job_id = $1", uuid.UUID(old.job_id))
        w = make(pool, store, tok)
        async with pool.acquire() as conn:
            await w.run_once(conn)  # 새 판 게시
        store.hide_from_listing("IT-FIN-839", new.object_version)
        seen = []  # (불린 함수, 그때 작업 연결이 트랜잭션 안인가)
        async with pool.acquire() as conn:
            for name in ("read_version", "versions", "has_version"):
                real = getattr(store, name)

                def spy(*a, _real=real, _name=name):
                    seen.append((_name, conn.is_in_transaction()))
                    return _real(*a)
                setattr(store, name, spy)
            await w.run_once(conn)  # 옛 판: 끝난 새 판이 목록에 없음 → has_version → TEMP:STORE_READ
        job = await pool.fetchrow("SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1", uuid.UUID(old.job_id))
        return seen, dict(job)
    seen, job = with_pool(go)
    assert seen == [("read_version", False), ("versions", False), ("has_version", False)]
    assert (job["job_status"], job["attempt_count"]) == ("pending", 1)


def test_old_version_on_a_later_listing_page_does_not_skip_the_new_version(with_pool, tok):
    """판 목록은 끝 쪽까지 읽음(팀 리뷰 3): 게시된 옛 판이 뒤쪽에 있어도 새 판은 SKIP:SUPERSEDED 가 아니라 게시됨."""
    async def go(pool):
        store = MemoryOriginalStore()
        old = await upload(pool, store, doc("IT-FIN-851", title="옛 판"), "IT-FIN-851")
        w = make(pool, store, tok)
        assert await run_all(pool, w) == 1
        new = await upload(pool, store, doc("IT-FIN-851", title="새 판"), "IT-FIN-851")
        assert await run_all(pool, w) == 1
        title = await pool.fetchval("SELECT title FROM document WHERE doc_id = 'IT-FIN-851'")
        return await result(pool, old), await result(pool, new), title
    old, new, title = with_pool(go)
    assert old["outcome"] == "done" and (new["outcome"], new["result_code"]) == ("done", None) and title == "새 판"


def test_source_without_header_or_with_another_doc_id_fails(with_pool, tok):
    async def go(pool):
        s3 = MemoryOriginalStore()
        a = await upload(pool, s3, "# 머리말 없는 문서\n\n본문.\n", "IT-FIN-835")
        b = await upload(pool, s3, doc("IT-FIN-899"), "IT-FIN-836")
        c = await upload(pool, s3, doc("IT-FIN-837", doc_type="standard_template", start="").replace('effective_from: ""\n', ""),
                         "IT-FIN-837")
        await run_all(pool, make(pool, s3, tok))
        start = await pool.fetchval("SELECT v.effective_from FROM document d JOIN document_version v ON v.version_id = d.current_version_id"
                                    " WHERE d.doc_id = 'IT-FIN-837'")
        return await result(pool, a), await result(pool, b), await result(pool, c), start
    a, b, c, start = with_pool(go)
    assert a["result_code"] == "DATA:FRONTMATTER_PARSE" and b["result_code"] == "DATA:DOC_ID_CHANGED"
    assert c["outcome"] == "done" and start == datetime.now(timezone(timedelta(hours=9))).date()  # 표준 양식은 시행일이 없으면 적재일(4.4)


def test_a_reserved_job_is_left_alone(with_pool, tok):
    """접수가 끝나지 않은 예약은 대조의 몫."""
    async def go(pool):
        await pool.execute("INSERT INTO pipeline_job (job_type, job_status, doc_lineage_key) VALUES ('ingest', 'reserved', 'IT-FIN-838')")
        async with pool.acquire() as conn:
            got = await make(pool, MemoryOriginalStore(), tok).claim(conn)
        await pool.execute("DELETE FROM pipeline_job WHERE doc_lineage_key = 'IT-FIN-838'")
        return got
    assert with_pool(go) is None


@pytest.mark.parametrize("err, code", [
    (StorageNotFoundError("NoSuchKey"), "DATA:SOURCE_MISSING"),
    (StorageAccessError("AccessDenied"), "OPS:STORE_ACCESS"),
    (StorageTransientError("InternalError"), "TEMP:STORE_READ"),
    (StorageRequestError("InvalidArgument"), "OPS:STORE_REQUEST"),
])
def test_s3_errors_are_sorted_into_data_ops_and_temp(err, code):
    assert W._store_code(err) == code


def test_embedding_and_pg_errors_are_sorted():
    import httpx
    req = httpx.Request("POST", "http://x/v1/embeddings")
    assert W._embed_code(openai.APITimeoutError(request=req)) == "TEMP:EMBED_TIMEOUT"
    assert W._embed_code(openai.APIConnectionError(request=req)) == "TEMP:EMBED_CONNECT"
    assert W._embed_code(openai.InternalServerError("x", response=httpx.Response(502, request=req), body=None)) == "TEMP:EMBED_5XX"
    assert W._embed_code(openai.BadRequestError("x", response=httpx.Response(400, request=req), body=None)) == "OPS:EMBED_REQUEST"
    assert W._embed_code(ValueError("차원")) == "OPS:EMBED_RESPONSE"
    assert W._pg_code(asyncpg.SerializationError("x")) == "TEMP:DB" and W._pg_code(asyncpg.InsufficientPrivilegeError("x")) == "OPS:PG_PERMISSION"
    assert W._pg_code(ValueError("x")) is None


def test_resident_loop_processes_jobs_and_survives_a_bad_one(with_pool, tok, test_dsn, monkeypatch):
    """상주 루프: 전용 연결로 계속 가져와 처리. 한 작업에서 예외가 나도 멈추지 않고 다음 작업을 함."""
    monkeypatch.setattr(W, "POLL_S", 0.05)

    async def go(pool):
        s3 = MemoryOriginalStore()
        a = await upload(pool, s3, doc("IT-FIN-840"), "IT-FIN-840")
        b = await upload(pool, s3, doc("IT-FIN-841"), "IT-FIN-841")
        boom = []

        async def once(conn, job, p):  # 첫 작업은 처리 중에 이어받긴 것처럼: 끝내기가 RuntimeError 로 run_once 밖까지 나감
            if not boom:
                boom.append(job.lineage)
                await pool.execute("UPDATE pipeline_job SET job_status = 'pending' WHERE job_id = $1", job.job_id)
        w, stop = make(pool, s3, tok, hooks={"before_publish": once}), asyncio.Event()
        task = asyncio.create_task(w.loop(test_dsn, stop))
        for _ in range(100):
            if await pool.fetchval("SELECT count(*) FROM pipeline_job_result WHERE doc_lineage_key IN ('IT-FIN-840', 'IT-FIN-841')") == 2:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 5)
        return await result(pool, a), await result(pool, b)
    a, b = with_pool(go)
    assert (a["outcome"], b["outcome"]) == ("done", "done")  # 이어받긴 작업도 다시 가져와 끝냄


def test_older_version_after_a_newer_one_was_skipped_is_superseded(with_pool, tok):
    """더 새 판이 건너뛰어진 경우(skipped)도 '이미 처리됨'(§4.4 ⑤-3). 현행과 같은 내용의 새 판이 건너뛰어진 뒤 늦게 온 옛 판이 현행을 덮지 않음."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-842", title="현행"), "IT-FIN-842")
        w = make(pool, s3, tok)
        await run_all(pool, w)
        old = await upload(pool, s3, doc("IT-FIN-842", title="옛 판"), "IT-FIN-842")
        same = await upload(pool, s3, doc("IT-FIN-842", title="현행"), "IT-FIN-842")
        await pool.execute("UPDATE pipeline_job SET created_at = now() + interval '1 hour' WHERE job_id = $1", uuid.UUID(old.job_id))
        await run_all(pool, w)
        return await result(pool, same), await result(pool, old), await pool.fetchval("SELECT title FROM document WHERE doc_id = 'IT-FIN-842'")
    same, old, title = with_pool(go)
    assert same["result_code"] == "SKIP:UNCHANGED" and old["result_code"] == "SKIP:SUPERSEDED" and title == "현행"


def test_error_message_keeps_only_codes_so_status_errors_are_codes(with_pool, tok):
    """§4.6: 결과의 error_message 에는 코드만. 진행 상태의 errors 는 그 낱말들이라, 글이 섞이면 낱말로 쪼개져 API 에 나감(1차 검토 참고 4)."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-843"), "IT-FIN-843")

        async def wordy(conn, job, p):
            raise W.JobError("DATA:EMPTY_BODY 본문이 비어 있습니다 OPS:X")
        await run_all(pool, make(pool, s3, tok, hooks={"before_publish": wordy}))
        k = await upload(pool, s3, doc("IT-FIN-844"), "IT-FIN-844")

        async def words_only(conn, job, p):
            raise W.JobError("DATA: 사람이 읽는 글")
        await run_all(pool, make(pool, s3, tok, hooks={"before_publish": words_only}))
        return (await result(pool, j))["error_message"], (await PgIntake(pool).get(j.job_id)).errors, (await result(pool, k))["error_message"]
    message, errors, only_words = with_pool(go)
    assert message == "DATA:EMPTY_BODY OPS:X" and errors == ["DATA:EMPTY_BODY", "OPS:X"] and only_words == "OPS:UNEXPECTED"


ADVISORY = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"


def test_run_once_leaves_no_session_lock_behind(with_pool, tok):
    """한 작업이 끝나면(게시 · 실패 · 다시 시도 모두) 전용 연결의 작업 잠금(2) · 계보 잠금(4) · 임베딩 몫(3)이 남지 않음(2차 검토 참고 1)."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-845"), "IT-FIN-845")
        await upload(pool, s3, doc("IT-FIN-846", body=""), "IT-FIN-846")
        out = []
        async with pool.acquire() as conn:
            w = make(pool, s3, tok)
            while await w.run_once(conn):
                out.append(await conn.fetchval(ADVISORY))
            k = await upload(pool, s3, doc("IT-FIN-847"), "IT-FIN-847")
            await make(pool, s3, tok, CountingEmbedder(fail=openai.APITimeoutError(request=None))).run_once(conn)
            out.append(await conn.fetchval(ADVISORY))
            await pool.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(k.job_id))
        return out
    assert with_pool(go) == [0, 0, 0]


def test_job_without_intake_record_fails_and_does_not_keep_locks(with_pool, tok):
    """접수 기록이 없는 ingest 작업(있으면 안 되는 행): 가져오기에서 예외로 멈추지 않고 OPS:INTAKE_MISSING 으로 끝냄. 잠금이 남지 않음(2차 검토 P2-2)."""
    async def go(pool):
        jid = await pool.fetchval("INSERT INTO pipeline_job (job_type, doc_lineage_key) VALUES ('ingest', 'IT-FIN-848') RETURNING job_id")
        async with pool.acquire() as conn:
            did = await make(pool, MemoryOriginalStore(), tok).run_once(conn)
            locks = await conn.fetchval(ADVISORY)
        r = await pool.fetchrow("SELECT outcome, result_code, intake_id FROM pipeline_job_result WHERE job_id = $1", jid)
        return did, locks, r, await pool.fetchval("SELECT count(*) FROM pipeline_job WHERE job_id = $1", jid)
    did, locks, r, left = with_pool(go)
    assert did and locks == 0 and left == 0 and (r["outcome"], r["result_code"], r["intake_id"]) == ("failed", "OPS:INTAKE_MISSING", None)


def test_claim_releases_session_locks_when_a_step_after_locking_fails(with_pool, tok, monkeypatch):
    """잠금을 잡은 뒤 단계(processing 으로 바꾸기 · 작업 읽기)에서 예외가 나면 두 잠금을 풀고 작업은 pending 그대로(2차 검토 P2-2)."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        j = await upload(pool, s3, doc("IT-FIN-849"), "IT-FIN-849")
        monkeypatch.setattr(W, "JOB_SQL", "SELECT 1 / 0 WHERE $1::uuid IS NOT NULL")
        async with pool.acquire() as conn:
            try:
                await make(pool, s3, tok).claim(conn)
            except asyncpg.DivisionByZeroError:
                err = True
            else:
                err = False
            locks = await conn.fetchval(ADVISORY)
        status = await pool.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", uuid.UUID(j.job_id))
        monkeypatch.undo()
        await run_all(pool, make(pool, s3, tok))
        return err, locks, status, await result(pool, j)
    err, locks, status, r = with_pool(go)
    assert err and locks == 0 and status == "pending" and r["outcome"] == "done"


def test_new_version_of_an_abandoned_document_clears_the_abandoned_mark(with_pool, tok):
    """경계 계약 4.5 · 16차 4절 #7: 버린 문서(is_abandoned)도 같은 문서 ID 의 새 판이 게시되면 is_abandoned = false · abandoned_at = NULL."""
    async def go(pool):
        s3 = MemoryOriginalStore()
        await upload(pool, s3, doc("IT-FIN-850"), "IT-FIN-850")
        w = make(pool, s3, tok)
        await run_all(pool, w)
        await pool.execute("UPDATE document SET is_abandoned = TRUE, abandoned_at = now() WHERE doc_id = 'IT-FIN-850'")
        await upload(pool, s3, doc("IT-FIN-850", title="다시 다듬은 판"), "IT-FIN-850")
        await run_all(pool, w)
        return await pool.fetchrow("SELECT is_abandoned, abandoned_at, title FROM document WHERE doc_id = 'IT-FIN-850'")
    d = with_pool(go)
    assert (d["is_abandoned"], d["abandoned_at"], d["title"]) == (False, None, "다시 다듬은 판")


def test_a_worker_that_finds_another_model_later_stops_and_leaves_the_job(with_pool, tok, test_dsn):
    """시작할 때 임베딩 서버가 꺼져 있던 워커: 서버가 없으면 다시 시도, 다른 모델이면 아무것도 저장하지 않고 멈춤. 작업은 실패로 끝나지 않음."""
    class Server(CountingEmbedder):
        up = False

        def embed_query(self, text):
            if not self.up:
                raise openai.APIConnectionError(request=None)
            return [1.0] + [0.0] * 1023

        def embed_mixed(self, texts, queries=()):
            return [self.embed_query(text) for text in (*texts, *queries)]

    async def go(pool):
        store, server = MemoryOriginalStore(), Server()
        job = await upload(pool, store, doc("IT-FIN-883"), "IT-FIN-883")
        w = make(pool, store, tok, require_model(server), retry_delays_s=(0.01, 0.01, 0.01), poll_s=0.01)
        async with pool.acquire() as conn:
            assert await w.run_once(conn)
        row = await pool.fetchrow("SELECT job_status, attempt_count FROM pipeline_job WHERE job_id = $1", uuid.UUID(job.job_id))
        assert tuple(row) == ("pending", 1)
        await asyncio.sleep(0.05)
        server.up = True
        with pytest.raises(EmbeddingModelMismatch):
            await asyncio.wait_for(w.loop(test_dsn, asyncio.Event()), 10)
        assert server.calls == [] and await result(pool, job) is None
        assert await w.take_over() == 1  # 다음 워커가 이어받음
        await run_all(pool, make(pool, store, tok))
        assert (await result(pool, job))["outcome"] == "done"
    with_pool(go)
