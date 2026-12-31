"""검수로 넘긴 판의 할 일(`doc_classify`)과 분기 점검 할 일, 그 요약인 문서의 검수 표시(ERD 372줄, 경계 계약 4.16. 실제 PG · S3 · 두 서비스 계정)."""
import asyncio

import pytest
from fakes import real_tokenizer_path
from test_api_documents_admin import ADMIN_UID, DOCS, _as, _ctx, _make_app
from test_api_rate_limits import http, isolated_db, role_pool
from test_document_workflow_e2e import _prepare_both
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import one, upload, versions
from test_pipeline_worker import CountingEmbedder, doc as published_doc

from rag_pipeline import worker
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.review_tasks import refresh_flags

DOC = "IT-FIN-951"
TASKS_SQL = """
SELECT v.doc_version, t.target_dept_owner, t.reason, t.status, t.decided_by, t.decision_note
FROM review_task t JOIN document_version v ON t.target_type = 'document_version' AND t.target_id = v.version_id::text
WHERE t.task_type = 'doc_classify' AND v.doc_id = $1 ORDER BY v.doc_version, t.created_at
"""


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


async def flags(owner):
    return tuple(await owner.fetchrow("SELECT is_admin_review_needed, review_reason FROM document WHERE doc_id = $1", DOC))


async def tasks(owner):
    return [tuple(r) for r in await owner.fetch(TASKS_SQL, DOC)]


def test_a_waiting_version_has_one_open_task_until_it_is_decided_or_replaced(tokenizer):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _prepare_both(owner)
            app = _make_app(app_pool)
            app.dependency_overrides[get_auth_context] = lambda: _ctx(ADMIN_UID, "ADMIN", "FIN")
            task = worker.Worker(pipe, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            reason = "sensitive_dept"

            async def classify(job, source):
                return {"doc_id": DOC, "title": "검수 제안", "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "it_service",
                        "dept_owner": "FIN", "allowed_depts": ["FIN"], "security_level": "B", "review_reason": reason,
                        "confidence_score": 0.2, "effective_from": "2020-01-01"}
            task.hooks["classify"] = classify

            async def wait(text):
                await upload(pipe, s3, raw, f"## 제1조\n{text}\n", doc_id=DOC)
                await one(task, pipe)

            async def vid(tag):
                return (await versions(owner, DOC))[tag]["version_id"]

            async with http(app) as client:
                await wait("새 문서")
                assert await tasks(owner) == [("v1.0", "FIN", reason, "pending", None, None)]
                assert await flags(owner) == (True, reason)

                reason = "low_confidence"  # 새 판이 앞의 대기 판을 밀어냄
                await wait("다시 올린 판")
                closed = ("v1.0", "FIN", "sensitive_dept", "revoked", None, None)
                assert await tasks(owner) == [closed, ("v1.1", "FIN", reason, "pending", None, None)]
                assert await flags(owner) == (True, reason)

                rejected = await client.post(f"{DOCS}/{DOC}/versions/{await vid('v1.1')}/reject", json={"reason": "근거 보완"}, headers=_as("company_admin"))
                assert rejected.status_code == 200 and rejected.json()["review_reason"] is None
                assert (await tasks(owner))[1] == ("v1.1", "FIN", reason, "rejected", ADMIN_UID, "근거 보완")
                assert await flags(owner) == (False, None)
                await owner.execute("UPDATE review_task SET status = 'pending' WHERE status = 'rejected'")  # 끝난 판에 남은 할 일은 표시에 세지 않음
                await refresh_flags(owner, DOC)
                assert await flags(owner) == (False, None)
                await owner.execute("UPDATE review_task SET status = 'rejected' WHERE status = 'pending'")
                abandoned = await client.post(f"{DOCS}/{DOC}/abandon", headers=_as("admin"))
                assert abandoned.status_code == 200 and "pending" not in [t[3] for t in await tasks(owner)]

                await wait("버린 뒤 다시")
                approved = await client.post(f"{DOCS}/{DOC}/versions/{await vid('v1.2')}/approve", headers=_as("company_admin"))
                assert approved.status_code == 202, approved.text
                await one(task, pipe)
                assert (await tasks(owner))[2] == ("v1.2", "FIN", reason, "approved", ADMIN_UID, None)
                assert await flags(owner) == (False, None)

                await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner)"  # 분기 점검도 함께 열림
                                    " VALUES ('quarterly_overdue', 'document', $1, 'FIN')", DOC)
                await wait("개정")
                assert [t[3] for t in await tasks(owner)][3:] == ["pending"] and await flags(owner) == (True, reason)
                verified = await client.post(f"{DOCS}/{DOC}/verify", headers=_as("admin"))
                assert verified.status_code == 200 and verified.json()["review_reason"] == reason  # 분류 할 일이 남음
                await owner.execute("UPDATE review_task SET status = 'pending' WHERE task_type = 'quarterly_overdue'")

                await upload(pipe, s3, raw, published_doc(DOC, dept="FIN", start="2022-01-01", body="## 제1조\n바로 게시"), doc_id=DOC)
                await one(task, pipe)  # 즉시 게시가 대기 판을 밀어냄
                assert (await versions(owner, DOC))["v1.4"]["version_status"] == "active"
                assert (await tasks(owner))[3:] == [("v1.3", "FIN", reason, "revoked", None, None)]
                assert await flags(owner) == (True, "quarterly_overdue")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_a_failed_publication_leaves_no_task(tokenizer):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            await _prepare_both(db.owner)
            task = worker.Worker(pipe, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)

            async def classify(job, source):
                return {"doc_id": DOC, "title": "검수 제안", "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "it_service",
                        "dept_owner": "FIN", "allowed_depts": ["FIN"], "security_level": "B", "review_reason": "low_confidence",
                        "confidence_score": 0.2, "effective_from": "2020-01-01"}
            task.hooks["classify"] = classify
            finish = task._finish

            async def broken(conn, job, outcome, code, version):
                if outcome == "done":
                    raise OSError("fixture")
                await finish(conn, job, outcome, code, version)
            task._finish = broken
            await upload(pipe, s3, raw, "## 제1조\n되돌려질 판\n", doc_id=DOC)
            await one(task, pipe)
            assert await db.owner.fetchval("SELECT count(*) FROM review_task") == 0
            assert await db.owner.fetchval("SELECT count(*) FROM document WHERE doc_id = $1", DOC) == 0

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
