"""`expire_due`: 종료일이 지난 현행 판만 닫고 종료마다 감사 한 줄(실제 PG · `rag_pipeline` 계정)."""
import asyncio
import json
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest
from jobs_common import caller, wait_blocked
from storage_fakes import MemoryOriginalStore
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_rate_limits import http, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, one, outcome, prepare, tokenizer, upload
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import worker
from rag_pipeline.jobs import __main__ as jobs, expiry
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.current_version import today_kst
from rag_shared.dictionary_lock import lock_dictionary

__all__ = ["tokenizer"]
STATE_SQL = """
SELECT v.version_status, d.current_version_id IS NOT NULL AS has_current,
       (SELECT count(*) FROM chunk c WHERE c.version_id = v.version_id) AS chunks,
       (SELECT count(*) FROM chunk_history c WHERE c.version_id = v.version_id) AS history
FROM document_version v JOIN document d USING (doc_id) WHERE v.version_id = $1
"""
AUDITS_SQL = "SELECT actor_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action = 'doc_expire' ORDER BY created_at, log_id"
OPEN, CLOSED = ("active", True, 1, 0), ("archived", False, 0, 1)


async def _seed(owner, doc_id, end):
    await _seed_users(owner)  # 시험 토큰화가 쓰는 사전도 올림
    await _insert_doc(owner, doc_id, doc_id)
    return await _insert_ver(owner, doc_id, "v1.0", "active", head=f"---\ndoc_id: {doc_id}\ntitle: {doc_id}\nsecurity_level: C\nallowed_depts: [ALL_EMP]\n---\n",
                             end=end, current=True, chunk_table="chunk")


async def _state(owner, vid):
    return tuple(await owner.fetchrow(STATE_SQL, vid))


def _later(monkeypatch, days):
    day = today_kst() + timedelta(days=days)
    monkeypatch.setattr(expiry, "today_kst", lambda: day)


def test_closes_only_versions_past_their_end_date_and_only_once(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            ends = {"EXP-LONG": today - timedelta(days=40), "EXP-YESTERDAY": today - timedelta(days=1), "EXP-TODAY": today, "EXP-NONE": None}
            vids = {doc_id: await _seed(owner, doc_id, end) for doc_id, end in ends.items()}
            pending = await _insert_ver(owner, "EXP-YESTERDAY", "v1.1", "pending_review", chunk_table="chunk_history")
            await owner.execute("INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, status)"
                                " SELECT 'quarterly_overdue', 'document', d, 'HR', 'pending' FROM unnest($1::text[]) d", ["EXP-YESTERDAY", "EXP-TODAY"])
            assert await call("expire_due") == (jobs.OK, 2, 0)
            assert [await _state(owner, vids[d]) for d in ends] == [CLOSED, CLOSED, OPEN, OPEN]
            assert await _state(owner, pending) == ("pending_review", False, 0, 1)
            # 끝난 문서의 분기 점검은 함께 닫힘: 볼 현행 판이 없음
            assert [r[0] for r in await owner.fetch("SELECT target_id FROM review_task WHERE task_type = 'quarterly_overdue' AND status = 'pending'")] == ["EXP-TODAY"]
            audits = await owner.fetch(AUDITS_SQL)
            assert [a["actor_user_id"] for a in audits] == [None, None]
            assert [json.loads(a["detail"]) for a in audits] == [
                {"doc_id": d, "version_id": str(vids[d]), "effective_to": ends[d].isoformat(), "trigger": "scheduled_expire"}
                for d in ("EXP-LONG", "EXP-YESTERDAY")]
            assert await call("expire_due") == (jobs.OK, 0, 0)
    asyncio.run(go())


def test_each_end_leaves_one_audit_through_extend_and_reactivate(tokenizer, monkeypatch, capsys):
    """사람이 누른 종료 · 연장 · 되살리기를 실제 API 와 워커로 섞어도 끝날 때마다 한 줄."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            await prepare(owner)
            vid = await _seed(owner, "EXP-001", today + timedelta(days=5))
            await _seed(owner, "EXP-002", today + timedelta(days=5))
            task = worker.Worker(pipe, MemoryOriginalStore(), CountingEmbedder(), tokenizer)

            async def count(doc_id="EXP-001"):
                return sum(json.loads(a["detail"])["doc_id"] == doc_id for a in await owner.fetch(AUDITS_SQL))

            async with http(_make_app(app)) as client:
                async def post(path, body=None, who="fin"):
                    r = await client.post(f"{DOCS}/{path}", json=body or {}, headers=_as(who))
                    assert r.status_code in (200, 202), r.text

                # 오늘 종료만 누른 문서: 사람이 남긴 한 줄로 충분
                await post("EXP-002/expire")
                # 오늘 종료 → 같은 날 연장 → 나중에 진짜 끝남
                await post("EXP-001/expire")
                await post("EXP-001/extend", {"effective_to": (today + timedelta(days=10)).isoformat()})
                _later(monkeypatch, 1)
                assert await call("expire_due") == (jobs.OK, 1, 0)  # EXP-002 만
                assert (await count(), await count("EXP-002")) == (1, 1)
                _later(monkeypatch, 11)
                assert await call("expire_due") == (jobs.OK, 1, 0)
                assert await count() == 2 and await _state(owner, vid) == CLOSED
                # 되살린 뒤 다시 끝남
                await post("EXP-001/reactivate", {"version_id": str(vid), "effective_to": (today + timedelta(days=30)).isoformat()}, "admin")
                await one(task, pipe)
                assert await _state(owner, vid) == OPEN
                assert await call("expire_due") == (jobs.OK, 0, 0)
                _later(monkeypatch, 31)
                assert await call("expire_due") == (jobs.OK, 1, 0)
                assert await count() == 3 and await call("expire_due") == (jobs.OK, 0, 0)
    asyncio.run(go())


def test_extension_committed_while_waiting_keeps_the_document_open(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            vid = await _seed(owner, "EXP-WAIT", today - timedelta(days=1))
            other = await asyncpg.connect(db.dsn("postgres"))
            try:
                async with other.transaction():
                    await other.execute("SELECT 1 FROM document WHERE doc_id = 'EXP-WAIT' FOR UPDATE")
                    job = asyncio.create_task(call("expire_due"))
                    await wait_blocked(owner, "expire_due", job)
                    await other.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vid, today + timedelta(days=9))
                assert await job == (jobs.OK, 0, 0) and await _state(owner, vid) == OPEN
                # 사전 편집 중에도 기다렸다가 끝남
                await owner.execute("UPDATE document_version SET effective_to = $2 WHERE version_id = $1", vid, today - timedelta(days=1))
                async with other.transaction():
                    await lock_dictionary(other, shared=False)
                    job = asyncio.create_task(call("expire_due"))
                    await wait_blocked(owner, "expire_due", job)
                assert await job == (jobs.OK, 1, 0) and await _state(owner, vid) == CLOSED
            finally:
                await other.close()
    asyncio.run(go())


def test_a_document_held_by_someone_is_left_for_the_next_run(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            held, free = [await _seed(owner, d, today - timedelta(days=1)) for d in ("EXP-A", "EXP-B")]
            monkeypatch.setattr(jobs, "LOCK_TIMEOUT", "300ms")
            other = await asyncpg.connect(db.dsn("postgres"))
            try:
                async with asyncio.timeout(20), other.transaction():
                    await other.execute("SELECT 1 FROM document WHERE doc_id = 'EXP-A' FOR UPDATE")
                    assert await call("expire_due") == (jobs.FAILED, 1, 1)
                    assert (await _state(owner, held), await _state(owner, free)) == (OPEN, CLOSED)
            finally:
                await other.close()
            assert await call("expire_due") == (jobs.OK, 1, 0) and await _state(owner, held) == CLOSED
    asyncio.run(go())


def test_extending_at_the_same_moment_ends_open_or_closed_but_never_between(monkeypatch, capsys):
    """담당자의 연장 API 와 종료 작업이 같은 문서를 기다리다 차례로 들어감: 먼저 온 쪽이 이김."""
    async def go():
        async with isolated_db() as db, role_pool(db, "rag_app") as app:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            await prepare(owner)
            _later(monkeypatch, 1)  # 작업은 자정이 지난 뒤, 연장은 자정 앞에 누른 것
            other = await asyncpg.connect(db.dsn("postgres"))

            async def waiting(n):
                async with asyncio.timeout(10):
                    while await owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                               " AND wait_event_type = 'Lock'") < n:
                        await asyncio.sleep(0.02)
            try:
                async with http(_make_app(app)) as client:
                    for doc_id, job_first in (("EXP-JOB", True), ("EXP-API", False)):
                        vid = await _seed(owner, doc_id, today)

                        def extend():
                            return client.post(f"{DOCS}/{doc_id}/extend", json={"effective_to": (today + timedelta(days=9)).isoformat()},
                                               headers=_as("fin"))
                        async with other.transaction():
                            await other.execute("SELECT 1 FROM document WHERE doc_id = $1 FOR UPDATE", doc_id)
                            first = asyncio.create_task(call("expire_due") if job_first else extend())
                            await waiting(1)
                            second = asyncio.create_task(extend() if job_first else call("expire_due"))
                            await waiting(2)
                        got = await asyncio.gather(first, second)
                        job, response = got if job_first else reversed(got)
                        assert (job, response.status_code, await _state(owner, vid)) == (
                            ((jobs.OK, 1, 0), 409, CLOSED) if job_first else ((jobs.OK, 0, 0), 200, OPEN))
            finally:
                await other.close()
    asyncio.run(go())


def test_one_failing_document_rolls_back_alone(monkeypatch, capsys):
    async def go():
        async with isolated_db() as db:
            owner, call, today = db.owner, caller(db, monkeypatch, capsys), today_kst()
            bad, good = [await _seed(owner, d, today - timedelta(days=1)) for d in ("EXP-A", "EXP-B")]
            await owner.execute("""
                CREATE FUNCTION stop_a() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'stop'; END $f$;
                CREATE TRIGGER stop_a BEFORE INSERT ON chunk_history FOR EACH ROW WHEN (NEW.doc_id = 'EXP-A') EXECUTE FUNCTION stop_a()""")
            assert await call("expire_due") == (jobs.FAILED, 1, 1)
            assert (await _state(owner, bad), await _state(owner, good)) == (OPEN, CLOSED)
            assert len(await owner.fetch(AUDITS_SQL)) == 1
    asyncio.run(go())


@pytest.mark.parametrize("job_first", [True, False])
def test_publishing_a_new_version_at_the_same_time_finishes_both(tokenizer, monkeypatch, capsys, job_first):
    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool:
            owner, call = db.owner, caller(db, monkeypatch, capsys)
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            await upload(pool, s3, raw, doc(DOC, start="2024-01-01"))
            await one(task, pool)
            await owner.execute("UPDATE document_version SET effective_to = $1", today_kst() - timedelta(days=1))
            new = await upload(pool, s3, raw, doc(DOC, start="2025-01-01", body="## 제1조\n새 판 본문입니다.\n"))
            steps = [call("expire_due"), one(task, pool)]
            async with asyncio.timeout(30):
                results = await asyncio.gather(*(steps if job_first else reversed(steps)))
            assert (jobs.OK in [r[0] for r in results if r]) and (await outcome(owner, UUID(new.job_id)))["outcome"] == "done"
            rows = await owner.fetch("SELECT version_status FROM document_version ORDER BY effective_from")
            assert [r[0] for r in rows] == ["archived", "active"]
            assert await owner.fetchval("SELECT count(*) FROM chunk c JOIN document d ON d.current_version_id <> c.version_id") == 0
    with rustfs() as fixture:
        asyncio.run(go(*fixture))
