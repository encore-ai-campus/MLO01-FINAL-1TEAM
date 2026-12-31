"""Flink SQL 파일의 모양(돌려 보는 것은 tests/streaming)."""
import re

from rag_pipeline.storage.lineage_lake import ANSWER_RUNS, DAY
from rag_stream.connector import HERE, TOPICS

READ = {name: (HERE / name).read_text(encoding="utf-8") for name in ("events.sql", "lineage.sql")}


def test_the_lineage_job_reads_every_topic_but_the_heartbeat():
    pattern = re.search(r"'topic-pattern' = '([^']+)'", READ["lineage.sql"])[1]
    assert {t for t in TOPICS.values() if re.fullmatch(pattern, f"rag.cdc.{t}.v1")} == set(TOPICS.values()) - {"heartbeat"}
    for table in set(TOPICS) - {"cdc_heartbeat"}:
        assert f"WHEN '{table}' THEN" in READ["lineage.sql"], table  # 기본 키를 정한 표


def test_the_audit_goes_to_the_lake_without_its_text():
    body = READ["lineage.sql"]
    assert "JSON_OBJECT(KEY 'action' VALUE" in body and not re.search(r"actor_user_id|ip_address|reason", body)


def test_the_cleanup_looks_where_the_lake_is_written():
    table = READ["events.sql"]
    root = re.search(r"'path' = '\$\{LINEAGE_LAKE_URL\}/(\w+)'", table)[1]
    parts = re.search(r"PARTITIONED BY \((\w+), (\w+)\)", table)
    assert ANSWER_RUNS == f"{root}/{parts[1]}=answer_run/"
    assert DAY.fullmatch(f"{ANSWER_RUNS}{parts[2]}=2026-12-27/part-0.parquet")


def test_lineage_sql_handles_exact_second_timestamps():
    body = READ["lineage.sql"]
    assert "'yyyy-MM-dd HH:mm:ss.SSS'" in body and "'yyyy-MM-dd HH:mm:ss'" in body
