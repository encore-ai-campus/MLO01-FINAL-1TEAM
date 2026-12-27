"""커넥터 설정 `connector.json` 을 `activate.sql` 의 발행에서 만듦: `python -m rag_stream.connector > connector.json`"""
import json
import re
from pathlib import Path

HERE = Path(__file__).parent
DAY_MS = 86_400_000
# 표 → 토픽 `rag.cdc.<이름>.v1`
TOPICS = {"auth_audit_log": "audit", "document_intake": "intake", "pipeline_job_result": "job_result", "document_version": "version",
          "data_sync_log": "data_sync", "answer_feedback": "feedback", "answer_run": "answer_run", "doc_lineage_event": "lineage_outbox",
          "cdc_heartbeat": "heartbeat"}
# 토픽 → 두는 날. 감사 토픽에만 사람과 사유의 글이 있어 가장 짧게. 답변 기록은 회사가 정할 수 있는 가장 짧은 보관(answer_record.keep_days 7)을 넘지 않게
KEEP_DAYS = {"audit": 7, "answer_run": 7, "job_result": 14}
KEEP_DAYS_DEFAULT = 30
# Kafka 는 줄이 아니라 파일 조각째 지우고 조각은 기본 7일마다 닫힘: 날수를 지켜야 하는 토픽은 하루마다 닫음
CLOSE_DAILY = ("audit", "answer_run")
_NAMES = r"([a-z0-9_]+(?:,\s*[a-z0-9_]+)*)"


def _names(text: str) -> list[str]:
    return re.split(r",\s*", text)


def published(sql: str) -> dict[str, list[str]]:
    """표 → 보내는 칸."""
    body = sql[sql.index("CREATE PUBLICATION"):sql.index("WITH (publish")]
    return {table: _names(columns) for table, columns in re.findall(rf"public\.(\w+) \({_NAMES}\)", body)}


def withheld(sql: str) -> dict[str, list[str]]:
    """표 → 보내지 않기로 한 칸(머리 주석)."""
    return {table: _names(columns) for table, columns in re.findall(rf"^--   (\w+): {_NAMES}$", sql, re.M)}


def audit_filter(sql: str) -> str:
    """감사의 줄 거름. 첫 스냅샷은 발행의 거름을 따르지 않아 커넥터의 SELECT 에도 같은 조건을 넣음."""
    return re.sub(r"\s+", " ", re.search(r"WHERE \((action::text IN \([^)]*\))\)", sql)[1])


def config(sql: str) -> dict[str, str]:
    columns = published(sql)
    made = {
        "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
        "tasks.max": "1",
        "plugin.name": "pgoutput",
        "database.hostname": "${env:RAG_CDC_HOST}",
        "database.port": "${env:RAG_CDC_PORT}",
        "database.dbname": "${env:RAG_CDC_DB}",
        "database.user": "rag_cdc",
        "database.password": "${env:RAG_CDC_PASSWORD}",
        "slot.name": "rag_cdc",
        "publication.name": "pub_rag_cdc",
        "publication.autocreate.mode": "disabled",
        "topic.prefix": "rag.cdc",
        "snapshot.mode": "initial",
        "table.include.list": ",".join(f"public.{table}" for table in columns),
        "column.include.list": ",".join(f"public.{table}.{name}" for table, names in columns.items() for name in names),
        "message.key.columns": "public.document_intake:doc_lineage_key;public.pipeline_job_result:doc_lineage_key;"
                               "public.document_version:doc_id;public.doc_lineage_event:doc_lineage_key",
        "snapshot.select.statement.overrides": "public.auth_audit_log",
        "snapshot.select.statement.overrides.public.auth_audit_log":
            f"SELECT {', '.join(columns['auth_audit_log'])} FROM public.auth_audit_log WHERE {audit_filter(sql)}",
        "heartbeat.interval.ms": "10000",
        "heartbeat.action.query": "INSERT INTO public.cdc_heartbeat (id, last_beat_at) VALUES (1, now())"
                                  " ON CONFLICT (id) DO UPDATE SET last_beat_at = excluded.last_beat_at",
        "tombstones.on.delete": "false",
        "key.converter": "org.apache.kafka.connect.json.JsonConverter",
        "key.converter.schemas.enable": "false",
        "value.converter": "org.apache.kafka.connect.json.JsonConverter",
        "value.converter.schemas.enable": "false",
        "topic.creation.default.replication.factor": "${env:RAG_CDC_REPLICATION}",
        "topic.creation.default.partitions": "1",
        "topic.creation.default.retention.ms": str(KEEP_DAYS_DEFAULT * DAY_MS),
        "topic.creation.groups": ",".join(KEEP_DAYS),
        "transforms": ",".join(TOPICS[table] for table in columns),
    }
    for topic, days in KEEP_DAYS.items():
        made |= {f"topic.creation.{topic}.include": rf"rag\.cdc\.{topic}\.v1", f"topic.creation.{topic}.retention.ms": str(days * DAY_MS)}
    made |= {f"topic.creation.{topic}.segment.ms": str(DAY_MS) for topic in CLOSE_DAILY}
    for table in columns:
        topic = TOPICS[table]
        made |= {f"transforms.{topic}.type": "org.apache.kafka.connect.transforms.RegexRouter",
                 f"transforms.{topic}.regex": rf"rag\.cdc\.public\.{table}", f"transforms.{topic}.replacement": f"rag.cdc.{topic}.v1"}
    return made


def dumps() -> str:
    return json.dumps(config((HERE / "activate.sql").read_text(encoding="utf-8")), indent=2, ensure_ascii=False)


if __name__ == "__main__":
    print(dumps())
