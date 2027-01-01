"""정해진 시각 작업의 정리와 `maintain`: 실제 PG 와 실제 계정(`rag_batch`)으로 명령을 그대로 부름."""
import asyncio
from datetime import date

import pytest
from integration_common import MIGRATIONS, drop_setting_checks
from jobs_common import caller
from test_api_rate_limits import isolated_db
from test_retention_policy import FIXTURE_SQL, picks

from rag_pipeline.jobs import __main__ as jobs, cleanup
from rag_shared.policy_settings import DEFAULTS

SUNDAY, MONDAY = date(2026, 12, 27), date(2026, 12, 28)
PREPARE = MIGRATIONS.parents[1] / "releases" / "rag-v2.4.8.prepare.sql"


async def prepare_release(owner) -> None:
    """릴리스 준비 파일을 배포 도구처럼 관리자로 돌림(시험 DB 이름만 맞춤)."""
    name = await owner.fetchval("SELECT current_database()")
    await owner.execute("CREATE FUNCTION pg_temp.fingerprint(layout jsonb) RETURNS jsonb LANGUAGE sql AS 'SELECT layout'")
    await owner.execute(PREPARE.read_text(encoding="utf-8").replace("rag_v21_teamdev", name))


@pytest.fixture
def scenario(monkeypatch, capsys):
    """`scenario(async fn(owner, call))`: `call(이름)` 은 그 작업 명령을 `rag_batch` 로 돌려 (종료 코드, done, failed)."""
    def run(fn):
        async def go():
            async with isolated_db() as db:
                await fn(db.owner, caller(db, monkeypatch, capsys))
        asyncio.run(go())
    return run


def test_purge_chunks_does_what_the_function_does_then_nothing(scenario):
    async def go(owner, call):
        await owner.execute(FIXTURE_SQL)
        deleted, left, _ = await picks(owner)
        assert await call("purge_chunks") == (jobs.OK, sum(deleted.values()), 0) and sum(deleted.values()) > 0
        assert [r[0] for r in await owner.fetch("SELECT chunk_id FROM chunk_history WHERE doc_id LIKE 'ret-%' ORDER BY 1")] == left
        assert await call("purge_chunks") == (jobs.OK, 0, 0)
    scenario(go)


def test_purge_chunks_also_clears_a_rejected_version_left_in_the_current_table(scenario):
    async def go(owner, call):
        await owner.execute(FIXTURE_SQL)
        await owner.execute("DELETE FROM chunk_history")
        await owner.execute("""
            INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
            SELECT doc_id || '::' || version_status, doc_id, version_id, 1, 's', 'c', '', ('[' || repeat('0,', 1023) || '0]')::halfvec
            FROM document_version WHERE doc_id = 'ret-c' AND version_status IN ('active', 'rejected')""")
        assert await call("purge_chunks") == (jobs.OK, 1, 0)
        assert await owner.fetchval("SELECT string_agg(chunk_id, ',') FROM chunk") == "ret-c::active"
    scenario(go)


def test_one_failing_document_does_not_stop_the_others(scenario):
    async def go(owner, call):
        await owner.execute(FIXTURE_SQL)
        deleted, _, _ = await picks(owner)
        assert deleted["ret-a"] and deleted["ret-c"]
        await owner.execute("""
            CREATE FUNCTION stop_ret_a() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN RAISE EXCEPTION 'marker-ret-a'; END $f$;
            CREATE TRIGGER stop_ret_a BEFORE DELETE ON chunk_history FOR EACH ROW WHEN (OLD.doc_id = 'ret-a') EXECUTE FUNCTION stop_ret_a()""")
        assert await call("purge_chunks") == (jobs.FAILED, sum(deleted.values()) - deleted["ret-a"], 1)
    scenario(go)


@pytest.mark.parametrize("name", ["purge_chunks", "purge_job_results"])
def test_wrong_retention_value_is_a_configuration_error(scenario, name):
    async def go(owner, call):
        await owner.execute(FIXTURE_SQL)
        await drop_setting_checks(owner, "retention_policy")
        await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy', '{\"chunk_keep_years\": 0}')")
        assert await call(name) == (jobs.MISCONFIGURED, 0, 0)
    scenario(go)


def test_job_results_and_rate_counters_older_than_the_limit_are_removed_once(scenario):
    async def go(owner, call):
        await owner.execute("""
            INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, finished_at)
            SELECT gen_random_uuid(), 'ingest', 'job-' || days, 'done', NOW() - make_interval(days => days) FROM unnest(ARRAY[89, 91, 400]) days;
            INSERT INTO api_rate.policy (singleton, version, digest, settings) VALUES (true, 1, 'x', '{"idle_retention_seconds": 86400}');
            INSERT INTO api_rate.counter (subject_key, last_seen) VALUES ('old', NOW() - interval '3 days'), ('new', NOW())""")
        assert await call("purge_job_results") == (jobs.OK, 2, 0)
        assert await call("purge_job_results") == (jobs.OK, 0, 0)
        assert await owner.fetchval("SELECT string_agg(doc_lineage_key, ',') FROM pipeline_job_result") == "job-89"
        assert await call("purge_rate_counters") == (jobs.OK, 1, 0)
        assert await call("purge_rate_counters") == (jobs.OK, 0, 0)
    scenario(go)


RUN = ('{"attempts": [], "evidence": [], "rewrite": "none", "sentences": null, "llm_error": null, "ms": {},'
       ' "versions": {"code": "0123456789abcdef", "prompt": "0123456789abcdef", "dictionary": null, "embedding": null, "data": null, "policy": {}}}')
EVENT = """jsonb_build_object('trace_id', t, 'answered_at', '2026-12-26T09:00:00.000+09:00', 'result', 'insufficient', 'llm', 'none', 'docs', '[]'::jsonb)"""


async def add_answers(owner, runs_days, pending_hours) -> None:
    await owner.execute("TRUNCATE answer_run, answer_pending")
    await owner.execute("INSERT INTO answer_run SELECT 'qa-' || md5(random()::text), now() - make_interval(days => d), $2::jsonb"
                        " FROM unnest($1::int[]) d", runs_days, RUN)
    await owner.execute(f"INSERT INTO answer_pending SELECT t, (SELECT user_id FROM user_account LIMIT 1), NULL, now() - make_interval(hours => h), {EVENT},"
                        " $2::jsonb FROM (SELECT h, 'qa-' || md5(random()::text) AS t FROM unnest($1::int[]) h) p", pending_hours, RUN)


def test_answer_records_go_after_the_time_the_company_set(scenario):
    default = DEFAULTS["answer_record"]

    async def go(owner, call):
        # 설정이 없으면 DB 함수의 기본값 = 코드의 기본값
        await add_answers(owner, [0, default.keep_days - 1, default.keep_days + 1], [0, default.pending_hours - 1, default.pending_hours + 1])
        assert await call("purge_answer_runs") == (jobs.OK, 1, 0) and await call("purge_answer_pending") == (jobs.OK, 1, 0)
        assert await call("purge_answer_runs") == (jobs.OK, 0, 0) and await call("purge_answer_pending") == (jobs.OK, 0, 0)
        for value, gone in (('{"mode": "feedback_only", "pending_hours": 2, "keep_days": 7}', (1, 1)), ('{"mode": "off", "pending_hours": 2, "keep_days": 7}', (1, 3))):
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('answer_record', $1::jsonb)"
                                " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", value)
            await add_answers(owner, [0, 6, 8], [0, 1, 3])
            assert (await call("purge_answer_runs"), await call("purge_answer_pending")) == ((jobs.OK, gone[0], 0), (jobs.OK, gone[1], 0))
    scenario(go)


@pytest.mark.parametrize("name", ["purge_answer_runs", "purge_answer_pending"])
def test_wrong_answer_record_value_deletes_nothing(scenario, name):
    async def go(owner, call):
        await add_answers(owner, [400], [400])
        await drop_setting_checks(owner, "answer_record")
        await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('answer_record', '{\"mode\": \"off\"}')")
        assert await call(name) == (jobs.MISCONFIGURED, 0, 0)
        assert await owner.fetchval("SELECT (SELECT count(*) FROM answer_run) + (SELECT count(*) FROM answer_pending)") == 2
    scenario(go)


async def add_incidents(owner, days) -> None:
    await owner.execute("TRUNCATE ops_debug_incident")
    await owner.execute("INSERT INTO ops_debug_incident (rule_name, severity, detected_at) SELECT 'restore_stuck', 'critical', now() - make_interval(days => d)"
                        " FROM unnest($1::int[]) d", days)


def test_incidents_go_after_the_days_the_company_set_and_a_wrong_value_deletes_nothing(scenario):
    default = DEFAULTS["anomaly_rules"]

    async def go(owner, call):
        days = "SELECT array_agg(extract(day FROM now() - detected_at)::int ORDER BY detected_at DESC) FROM ops_debug_incident"
        await add_incidents(owner, [0, default.keep_days - 1, default.keep_days + 1])  # 설정이 없으면 DB 함수의 기본값 = 코드의 기본값
        assert await call("purge_ops_incidents") == (jobs.OK, 1, 0) and await call("purge_ops_incidents") == (jobs.OK, 0, 0)
        for keep, left in ((7, [0, 6]), (365, [0, 6, 8, 364])):
            value = default.model_copy(update={"keep_days": keep}).model_dump_json()
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('anomaly_rules', $1::jsonb)"
                                " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", value)
            await add_incidents(owner, [0, 6, 8, 364, 366])
            assert await call("purge_ops_incidents") == (jobs.OK, 5 - len(left), 0) and await owner.fetchval(days) == left
        await add_incidents(owner, [400])
        await drop_setting_checks(owner, "anomaly_rules")
        await owner.execute("UPDATE system_setting SET setting_value = setting_value - 'feedback_spike' WHERE setting_key = 'anomaly_rules'")
        assert await call("purge_ops_incidents") == (jobs.MISCONFIGURED, 0, 0) and await owner.fetchval(days) == [400]
    scenario(go)


def test_partitions_need_one_owner_and_come_back_after_one_is_removed(scenario):
    async def go(owner, call):
        # 칸이 다 있어도 주인이 다르면 알림
        await owner.execute("ALTER TABLE auth_audit_log OWNER TO postgres")
        assert await call("ensure_partitions") == (jobs.MISCONFIGURED, 0, 0)
        await prepare_release(owner)
        await call("ensure_partitions")  # 받은 덤프의 분기와 오늘이 어긋나도 여기서 다 채워짐
        assert await call("ensure_partitions") == (jobs.OK, 0, 0)
        label = await owner.fetchval("SELECT to_char(NOW() AT TIME ZONE 'Asia/Seoul' + interval '6 months', 'YYYY\"_q\"Q')")
        for table in ("auth_audit_log", "answer_feedback"):
            await owner.execute(f"DROP TABLE {table}_{label}")
        await owner.execute(f"DROP TABLE doc_lineage_event_{label}")
        assert await call("ensure_partitions") == (jobs.OK, 3, 0)
        assert await owner.fetchval("SELECT inhparent = 'doc_lineage_event'::regclass FROM pg_inherits WHERE inhrelid = $1::text::regclass", f"doc_lineage_event_{label}")
        assert await owner.fetchval("SELECT count(*) FROM pg_inherits WHERE inhrelid IN ($1::text::regclass, $2::text::regclass)",
                                    f"auth_audit_log_{label}", f"answer_feedback_{label}") == 2
        await owner.execute(f"ALTER TABLE auth_audit_log_{label} OWNER TO postgres")  # 붙은 칸 하나만 달라도 알림
        assert await call("ensure_partitions") == (jobs.MISCONFIGURED, 0, 0)
    scenario(go)


def test_graph_job_does_nothing_without_age_and_rejects_a_wrong_backend(scenario, monkeypatch):
    async def go(owner, call):
        monkeypatch.delenv("GRAPH_BACKEND", raising=False)
        assert await call("prune_graph") == (jobs.OK, 0, 0)
        monkeypatch.setenv("GRAPH_BACKEND", "neo4j")
        assert await call("prune_graph") == (jobs.MISCONFIGURED, 0, 0)
        monkeypatch.setenv("GRAPH_BACKEND", "age")  # 시험 DB 에 AGE 가 없음
        assert await call("prune_graph") == (jobs.FAILED, 0, 0)
    scenario(go)


def test_the_nightly_graph_job_also_puts_back_what_a_person_restored(scenario, monkeypatch):
    """지우기만 하면 화면에서 되살린 관계가 AGE 의 흐름도에 돌아오지 않음."""
    async def ready(conn, graph):
        return None

    async def rebuilt(conn, graph):
        assert await conn.fetchval("SELECT session_user") == "rag_batch"
        return {"pruned": 3, "graph": graph}

    async def go(owner, call):
        monkeypatch.setenv("GRAPH_BACKEND", "age")
        monkeypatch.setattr(cleanup, "verify_age_ready", ready)
        monkeypatch.setattr(cleanup, "rebuild_age_graph", rebuilt)
        assert await call("prune_graph") == (jobs.OK, 3, 0)
    scenario(go)


def test_maintain_reindexes_only_on_sunday_and_reports_a_skipped_table(scenario, monkeypatch):
    nodes = "SELECT array_agg(relfilenode ORDER BY relname) FROM pg_class WHERE oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = ANY($1::text[]::regclass[]))"
    tables = list(cleanup.REINDEX_TABLES)

    async def go(owner, call):
        await owner.execute(FIXTURE_SQL)
        before = await owner.fetchval(nodes, tables)
        monkeypatch.setattr(cleanup, "today_kst", lambda: MONDAY)
        assert await call("maintain") == (jobs.OK, 4, 0)
        assert await owner.fetchval(nodes, tables) == before
        assert await owner.fetchval("SELECT last_vacuum IS NOT NULL AND last_analyze IS NOT NULL FROM pg_stat_user_tables WHERE relname = 'chunk_history'")
        monkeypatch.setattr(cleanup, "today_kst", lambda: SUNDAY)
        assert await call("maintain") == (jobs.OK, 4 + len(before), 0)
        after = await owner.fetchval(nodes, tables)
        assert len(after) == len(before) and not set(after) & set(before)
        # 권한이 없으면 VACUUM 은 경고만 내고 성공함
        monkeypatch.setattr(cleanup, "today_kst", lambda: MONDAY)
        await owner.execute("REVOKE MAINTAIN ON chunk_history FROM rag_batch")
        assert await call("maintain") == (jobs.FAILED, 3, 1)
    scenario(go)


def test_maintain_leaves_indexes_alone_when_an_invalid_one_remains(scenario, monkeypatch):
    nodes = "SELECT array_agg(relfilenode ORDER BY relname) FROM pg_class WHERE oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = 'chunk'::regclass)"

    async def go(owner, call):
        await owner.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = (SELECT max(indexrelid) FROM pg_index WHERE indrelid = 'chunk_history'::regclass)")
        before = await owner.fetchval(nodes)
        for day in (MONDAY, SUNDAY):  # 색인을 만들지 않는 날에도 알림
            monkeypatch.setattr(cleanup, "today_kst", lambda: day)
            assert await call("maintain") == (jobs.FAILED, 4, 1)
        assert await owner.fetchval(nodes) == before
    scenario(go)
