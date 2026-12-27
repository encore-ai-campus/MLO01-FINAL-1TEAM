"""스트리밍이 DB 에서 무엇을 내보내는지(apps/rag_stream/activate.sql). 보낼 칸은 그 파일에만 적혀 있음."""
import json
import re

from rag_stream import connector

SQL = (connector.HERE / "activate.sql").read_text(encoding="utf-8")
SENT = connector.published(SQL)
TEXTS = {"document_version": {"raw_markdown", "source_url", "source_org"}, "document_intake": {"object_uri"}, "pipeline_job_result": {"error_message"},
         "answer_feedback": {"query_text", "answer_snapshot", "comment", "resolution_note"}, "data_sync_log": {"raw_uri"}}
PEOPLE = {"actor_user_id", "target_user_id", "ip_address", "uploaded_by", "executed_by", "user_id", "resolved_by", "dept_code"}


def test_connector_file_is_made_from_the_publication():
    assert (connector.HERE / "connector.json").read_text(encoding="utf-8") == connector.dumps() + "\n", \
        "PYTHONPATH=apps python -m rag_stream.connector > apps/rag_stream/connector.json"


def test_no_text_leaves_and_people_only_in_the_audit_topic():
    assert set(SENT) == set(connector.TOPICS)
    for table, columns in SENT.items():
        assert not TEXTS.get(table, set()) & set(columns), table
        assert table == "auth_audit_log" or not PEOPLE & set(columns), table


def test_the_connector_reads_only_what_is_published():
    made = connector.config(SQL)
    assert made["column.include.list"].split(",") == [f"public.{t}.{c}" for t, columns in SENT.items() for c in columns]
    assert made["publication.autocreate.mode"] == "disabled"
    # 첫 스냅샷은 발행의 줄 거름을 따르지 않으므로 SELECT 에 같은 조건이 있어야 함
    actions = set(re.findall(r"'(\w+)'", connector.audit_filter(SQL)))
    snapshot = made["snapshot.select.statement.overrides.public.auth_audit_log"]
    assert actions == set(re.findall(r"'(\w+)'", snapshot)) and {"doc_view", "acl_denied", "qa_answer", "offboarding_purge", "original_mark"} < actions
    assert not actions & {"dict_update", "policy_update", "doc_upload", "login"}


def test_people_stay_the_shortest_time():
    made = connector.config(SQL)
    keep = {topic: int(made[f"topic.creation.{topic}.retention.ms"]) for topic in connector.KEEP_DAYS}
    # 조각째 지우므로, 조각을 하루마다 닫아야 7일이 지나고 하루 안에 지워짐
    assert [made[f"topic.creation.{topic}.segment.ms"] for topic in ("audit", "answer_run")] == [str(connector.DAY_MS)] * 2
    assert keep["audit"] == min(keep.values()) == 7 * connector.DAY_MS < int(made["topic.creation.default.retention.ms"])


def test_no_password_in_the_files():
    made = json.loads((connector.HERE / "connector.json").read_text(encoding="utf-8"))
    assert made["database.password"] == "${env:RAG_CDC_PASSWORD}"
    for line in (connector.HERE / "compose.yml").read_text(encoding="utf-8").splitlines():
        if re.search(r"PASSWORD|SECRET|access-key|secret-key", line) and ":" in line and not line.lstrip().startswith("#"):
            assert "${" in line, line
