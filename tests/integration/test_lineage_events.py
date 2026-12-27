"""사전이나 열람 값이 바뀌어 청크를 다시 매긴 것의 기록(`doc_lineage_event`, 로그 · 이벤트 파이프라인 설계 v0.4 165줄)과, 적지 못할 때 원래 일이 그대로인지.
실제 PG · 실제 계정. 새 코드를 증분 20261227_09 앞의 DB 에 먼저 올린 때도 봄(문서 이력 설계 2절의 배포 차례)."""
import asyncio
import json

import asyncpg
import pytest
from integration_common import INCREMENTS, apply_increment
from jobs_common import caller
from test_api_documents_admin import _seed_users
from test_api_rate_limits import isolated_db, role_pool
from test_jobs_cleanup import prepare_release
from test_jobs_retag import HIT, _add_term, _rows, _seed_doc, _seed_law, _ticks

from rag_pipeline import dictionary_watch
from rag_pipeline.dictionary_watch import follow_dictionary
from rag_pipeline.index_dictionary import dictionary_fingerprint, index_concepts
from rag_pipeline.jobs import __main__ as jobs, retag

LINEAGE = "20261227_09_lineage_tables"
SKIPPED = ("20261208_02_document_archive_pin", "20261209_01_review_task_update_grant", "20261209_02_pipeline_job_result_select_grant",
           "20261221_01_rag_app_feedback_ontology_update", LINEAGE, "20261228_01_quarter_kst")
OLD_DB = tuple(name for name in INCREMENTS if name not in SKIPPED)


@pytest.fixture
def scenario(monkeypatch, capsys):
    """`run(fn, *증분)`: `await fn(db, 워커 계정 풀, 작업 부르기)`. 사전은 비어 있음."""
    def run(fn, *increments):
        async def go():
            async with isolated_db(*increments) as db, role_pool(db, "rag_pipeline", max_size=2) as pipe:
                await _seed_users(db.owner)
                await db.owner.execute("DELETE FROM ontology_concept")
                await fn(db, pipe, caller(db, monkeypatch, capsys))
        asyncio.run(go())
    return run


async def _events(owner) -> list[tuple]:
    """(결과, 계기, 청크, 문서, 못 고침) 들. 정한 칸 말고는 비어 있는지도 봄."""
    rows = await owner.fetch("SELECT *, metrics_json::text AS metrics FROM doc_lineage_event ORDER BY occurred_at")
    out = []
    for row in rows:
        metrics = json.loads(row["metrics"])
        assert (row["doc_lineage_key"], row["stage"]) == ("system/retag", "retagged_batch")
        assert not any(row[name] for name in ("trace_id", "causation_id", "doc_id", "version_id", "intake_id", "job_id", "code"))
        assert set(metrics) == {"trigger", "dict_version", "chunks_updated", "docs_affected", "failed"}
        out.append((row["outcome"], metrics["trigger"], metrics["chunks_updated"], metrics["docs_affected"], metrics["failed"]))
    return out


async def _versions(owner) -> list[str]:
    return [r[0] for r in await owner.fetch("SELECT metrics_json->>'dict_version' FROM doc_lineage_event ORDER BY occurred_at")]


async def _fingerprint(owner) -> str:
    return dictionary_fingerprint(await index_concepts(owner))


def test_one_line_per_run_that_changed_something(scenario, monkeypatch):
    async def go(db, pipe, call):
        owner = db.owner
        for doc_id in ("L-1", "L-2"):
            await _seed_doc(owner, doc_id)
        await _seed_law(owner, "LAW-ON")
        await follow_dictionary(pipe)
        assert await _events(owner) == []
        assert await call("retag") == (jobs.OK, 10, 0)
        assert await _events(owner) == [("ok", "nightly", 10, 2, 0)]  # 지금 판 · 지난 판의 청크 여덟과 법령 둘. 문서 수에 법령은 없음
        assert await call("retag") == (jobs.OK, 0, 0)
        await _add_term(owner, "CON-1", "시험결재문서")
        assert await follow_dictionary(pipe) == 3 and await follow_dictionary(pipe) == 0
        assert await call("retag") == (jobs.OK, 2, 0)
        assert await _events(owner) == [("ok", "nightly", 10, 2, 0), ("ok", "dictionary_changed", 3, 2, 0), ("ok", "nightly", 2, 2, 0)]
        assert (await _versions(owner))[1:] == [await _fingerprint(owner)] * 2
        await _add_term(owner, "CON-2", "무관한낱말")
        assert await follow_dictionary(pipe) == 0 and await call("retag") == (jobs.OK, 0, 0)
        assert len(await _events(owner)) == 3 and "시험결재문서" not in str(await owner.fetch("SELECT metrics_json::text FROM doc_lineage_event"))
        # 시간이 다 된 밤은 그 밤의 몫
        await _add_term(owner, "CON-3", "연차")
        _ticks(monkeypatch, 3)
        assert await call("retag") == (jobs.OK, 2, 0)
        assert [event[:3] for event in (await _events(owner))[3:]] == [("ok", "nightly", 2)]
    scenario(go)


@pytest.mark.parametrize("trigger", ["dictionary_changed", "nightly"])
def test_the_part_done_before_the_dictionary_changed_again_has_its_own_line(scenario, monkeypatch, trigger):
    async def go(db, pipe, call):
        owner = db.owner
        for i in range(3):
            await _seed_doc(owner, f"L-{i}")
        await follow_dictionary(pipe)
        await call("retag")
        await owner.execute("TRUNCATE doc_lineage_event")
        await _add_term(owner, "CON-1", "시험결재문서")
        first = await _fingerprint(owner)
        real, seen = dictionary_watch.retag_one, []

        async def edited_meanwhile(conn, dictionary, stage, row):
            seen.append(row["id"])
            if len(seen) == 2:
                side = await asyncpg.connect(db.dsn("postgres"))
                await _add_term(side, "CON-2", "연차")
                await side.close()
            return await real(conn, dictionary, stage, row)
        monkeypatch.setattr(retag if trigger == "nightly" else dictionary_watch, "retag_one", edited_meanwhile)
        if trigger == "nightly":
            code, done, _ = await call("retag")
            assert code == jobs.OK
        else:
            assert await follow_dictionary(pipe) == 0
            done = 1 + await follow_dictionary(pipe)
        events = await _events(owner)
        assert [(e[0], e[1]) for e in events] == [("ok", trigger)] * 2 and events[0][2:] == (1, 1, 0)
        assert sum(e[2] for e in events) == done
        assert await _versions(owner) == [first, await _fingerprint(owner)]
    scenario(go)


def test_a_version_that_could_not_be_written_makes_the_line_failed(scenario):
    async def go(db, pipe, call):
        owner = db.owner
        for doc_id in ("L-1", "L-STOP"):
            await _seed_doc(owner, doc_id)
        await follow_dictionary(pipe)
        await call("retag")  # 시험이 비워 둔 청크를 채움
        await owner.execute("TRUNCATE doc_lineage_event")
        await owner.execute("""
            CREATE FUNCTION stop_1() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'stop'; END $f$;
            CREATE TRIGGER stop_1 BEFORE UPDATE ON chunk FOR EACH ROW WHEN (NEW.doc_id = 'L-STOP') EXECUTE FUNCTION stop_1()""")
        await _add_term(owner, "CON-1", "시험결재문서")
        assert await follow_dictionary(pipe) == 1
        assert await _events(owner) == [("failed", "dictionary_changed", 1, 1, 1)]
        await owner.execute("DELETE FROM chunk WHERE doc_id = 'L-1'; DELETE FROM chunk_history")
        assert await call("retag") == (jobs.FAILED, 0, 1)
        assert (await _events(owner))[1:] == [("failed", "nightly", 0, 0, 1)]  # 고친 것이 없어도 못 고친 것이 있으면 적음
    scenario(go)


@pytest.mark.parametrize("broken", ["old_db", "no_right", "locked"])
def test_chunks_follow_the_dictionary_even_when_the_line_cannot_be_written(scenario, monkeypatch, caplog, broken):
    async def go(db, pipe, call):
        owner = db.owner
        await _seed_doc(owner, "L-1")
        await follow_dictionary(pipe)
        assert await call("retag") == (jobs.OK, 4, 0)
        if broken != "old_db":
            await owner.execute("TRUNCATE doc_lineage_event")
        caplog.clear()
        if broken == "no_right":
            await owner.execute("REVOKE INSERT ON doc_lineage_event FROM rag_pipeline")
        monkeypatch.setattr(dictionary_watch, "LOCK_TIMEOUT", "300ms")
        monkeypatch.setattr(jobs, "LOCK_TIMEOUT", "300ms")
        await _add_term(owner, "CON-1", "시험결재문서")
        holder = await asyncpg.connect(db.dsn("postgres"))
        try:
            async with holder.transaction():
                if broken == "locked":
                    await holder.execute("LOCK TABLE doc_lineage_event IN ACCESS EXCLUSIVE MODE")
                assert await follow_dictionary(pipe) == 1
                assert await call("retag") == (jobs.OK, 1, 0)
        finally:
            await holder.close()
        assert await follow_dictionary(pipe) == 0  # 마친 것으로 적힘
        assert all(r["concept_ids"] == (["CON-1"] if r["content"] == HIT else []) for r in (await _rows(owner)).values())
        if broken != "old_db":
            assert await _events(owner) == []
        code = {"old_db": "42P01", "no_right": "42501", "locked": "55P03"}[broken]
        assert [r.code for r in caplog.records if getattr(r, "event", None) == "lineage.write_failed"] == [code] * 2
    scenario(go, *([OLD_DB] if broken == "old_db" else []))


def test_the_nightly_jobs_on_a_db_without_the_increment_still_make_the_audit_partitions(scenario, caplog):
    async def go(db, pipe, call):
        owner = db.owner
        await prepare_release(owner)
        await call("ensure_partitions")
        # 이 DB 의 함수는 증분 20261228_01 앞이라 UTC 로 셈
        label = await owner.fetchval("SELECT to_char(NOW() AT TIME ZONE 'UTC' + interval '6 months', 'YYYY\"_q\"Q')")
        await owner.execute(f"DROP TABLE auth_audit_log_{label}; DROP TABLE answer_feedback_{label}")
        assert await call("ensure_partitions") == (jobs.FAILED, 2, 1)  # 감사의 칸은 만들고, 문서 이력의 칸만 실패로 셈
        failed = [r for r in caplog.records if getattr(r, "event", None) == "job.item_failed"][-1]
        assert (failed.getMessage(), failed.code) == ("doc_lineage_event 의 다음 분기 칸을 처리하지 못함", "42883")
        assert await owner.fetchval("SELECT count(*) FROM pg_inherits WHERE inhrelid IN ($1::text::regclass, $2::text::regclass)",
                                    f"auth_audit_log_{label}", f"answer_feedback_{label}") == 2
        assert await call("purge_ops_incidents") == (jobs.FAILED, 0, 0)
        await apply_increment(owner, LINEAGE)
        assert await call("ensure_partitions") == (jobs.OK, 0, 0) and await call("purge_ops_incidents") == (jobs.OK, 0, 0)
    scenario(go, OLD_DB)
