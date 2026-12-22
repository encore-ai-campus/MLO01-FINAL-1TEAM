"""정책 키 스냅샷 읽기(계획 0.2): 키별 검증 · 실패 격리, 요청 하나는 한 판, 워커는 작업마다 한 행."""
import asyncio
import json
import logging
import uuid
from types import SimpleNamespace

import pytest

from rag_pipeline.worker import JobError, Worker
from rag_shared.packs import read_active_pack
from rag_shared.policy_settings import DEFAULTS, read_policies
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY, request_workflow_policy

BAD_FEATURES = json.dumps({"audit_logs": {"roles": ["DEPT_MANAGER"]}})
GOOD_ONTOLOGY = json.dumps({"create_defaults": {"term_type": "form"}})


def test_missing_keys_use_defaults():
    assert read_policies({}, ("admin_features", "ontology_policy")) == {
        "admin_features": DEFAULTS["admin_features"], "ontology_policy": DEFAULTS["ontology_policy"]}


def test_startup_refuses_a_wrong_key_by_name():
    with pytest.raises(RuntimeError, match=r"system_setting\('admin_features'\).*판 3"):
        read_policies({"admin_features": (BAD_FEATURES, 3), "ontology_policy": (GOOD_ONTOLOGY, 1)},
                      ("admin_features", "ontology_policy"))


def test_refresh_keeps_only_the_wrong_key_and_logs_key_and_version(caplog):
    previous = SimpleNamespace(admin_features="이전 값", ontology_policy="이전 사전 값")
    with caplog.at_level(logging.WARNING):
        out = read_policies({"admin_features": (BAD_FEATURES, 4), "ontology_policy": (GOOD_ONTOLOGY, 2)},
                            ("admin_features", "ontology_policy"), previous)
    assert out["admin_features"] == "이전 값"
    assert out["ontology_policy"].create_defaults.term_type == "form"
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "settings.refresh_failed"]
    assert (rec.key, rec.version) == ("admin_features", 4)
    assert not hasattr(rec, "user_id") and "DEPT_MANAGER" not in caplog.text


WRONG_PACKS = '{"active_pack": "base"}'


def test_active_pack_stops_startup_but_only_the_pack_keeps_its_previous_value_on_refresh(caplog):
    for rows in ({}, {"active_packs": (WRONG_PACKS, 4)}):
        with pytest.raises((RuntimeError, ValueError), match="active_pack"):
            read_active_pack(rows)
    previous = SimpleNamespace(active_pack="ecommerce", active_packs_version=3)
    with caplog.at_level(logging.WARNING):
        assert read_active_pack({"active_packs": (WRONG_PACKS, 4)}, previous) == ("ecommerce", 3)
        assert read_active_pack({}, previous) == ("ecommerce", 3)
    recs = [r for r in caplog.records if getattr(r, "event", None) == "settings.refresh_failed"]
    assert [(r.key, r.version) for r in recs] == [("active_packs", 4), ("active_packs", None)]
    assert "base" not in caplog.text  # 값은 남기지 않음
    good = json.dumps({"active_pack": "it_service", "active_packs": ["base", "it_service"]})
    assert read_active_pack({"active_packs": (good, 5)}, previous) == ("it_service", 5)


def test_one_request_keeps_the_snapshot_it_pinned():
    first = SimpleNamespace(active_pack="p", document_workflow_policy="첫 판")
    app = SimpleNamespace(state=SimpleNamespace(settings_snapshot=first))
    request = SimpleNamespace(app=app, state=SimpleNamespace())
    assert request_workflow_policy(request) == "첫 판"
    app.state.settings_snapshot = SimpleNamespace(active_pack="p", document_workflow_policy="새 판")
    assert request_workflow_policy(request) == "첫 판"
    assert request_workflow_policy(SimpleNamespace(app=app, state=SimpleNamespace())) == "새 판"
    app.state.workflow_policy = "시험 통로"
    assert request_workflow_policy(SimpleNamespace(app=app, state=SimpleNamespace())) == "시험 통로"


class _Conn:
    def __init__(self, value):
        self.value, self.calls = value, 0

    async def fetchval(self, sql, *args):
        assert "document_workflow_policy" in sql
        self.calls += 1
        return self.value


def _worker(**kw):
    return Worker(pool=None, s3=None, embedder=None, tok=None, **kw)


def test_worker_reads_the_setting_row_for_each_job():
    job = SimpleNamespace(trace_id="t-1", job_id=uuid.uuid4())
    assert asyncio.run(_worker()._workflow_policy(_Conn(None), job)) == DEFAULT_WORKFLOW_POLICY
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["block_overwrite_pending_review"] = False
    conn = _Conn(json.dumps(raw))
    assert asyncio.run(_worker()._workflow_policy(conn, job)).upload.block_overwrite_pending_review is False
    assert conn.calls == 1
    override = _Conn("not read")
    assert asyncio.run(_worker(workflow_policy=DEFAULT_WORKFLOW_POLICY)._workflow_policy(override, job)) is DEFAULT_WORKFLOW_POLICY
    assert override.calls == 0


def test_worker_marks_the_job_temporary_on_a_wrong_setting(caplog):
    job = SimpleNamespace(trace_id="t-2", job_id=uuid.uuid4())
    with caplog.at_level(logging.WARNING), pytest.raises(JobError) as err:
        asyncio.run(_worker()._workflow_policy(_Conn(json.dumps({"upload": {}})), job))
    assert err.value.code == "TEMP:SETTING_INVALID"
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "worker.setting_invalid"]
    assert rec.key == "document_workflow_policy" and rec.trace_id == "t-2"


def test_worker_keeps_the_last_good_value_when_the_setting_turns_wrong(caplog):
    job = SimpleNamespace(trace_id="t-3", job_id=uuid.uuid4())
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["block_overwrite_pending_review"] = False
    w = _worker()
    good = asyncio.run(w._workflow_policy(_Conn(json.dumps(raw)), job))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(w._workflow_policy(_Conn("[1, 2]"), job)) is good
        assert asyncio.run(_worker(last_policy=w.last_policy)._workflow_policy(_Conn("null"), job)) is good  # 같은 프로세스의 다른 워커
    recs = [r for r in caplog.records if getattr(r, "event", None) == "worker.setting_invalid"]
    assert len(recs) == 2 and all(r.key == "document_workflow_policy" and not hasattr(r, "user_id") for r in recs)


class _QueueConn:
    def __init__(self):
        self.executed = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


def test_a_wrong_setting_requeues_the_job_without_using_a_retry():
    job = SimpleNamespace(trace_id="t-4", job_id=uuid.uuid4(), attempt_count=5)  # 재시도 간격 수(3)를 넘음
    conn = _QueueConn()
    asyncio.run(_worker(retry_delays_s=(10, 60, 300))._retry(conn, job, "TEMP:SETTING_INVALID"))
    [(sql, args)] = conn.executed
    assert "attempt_count = attempt_count + $3" in sql and args == (job.job_id, 300, 0)
