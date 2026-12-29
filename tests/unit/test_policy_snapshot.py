"""정책 키 스냅샷 읽기(계획 0.2): 키별 검증 · 실패 격리, 요청 하나는 한 판, 워커는 작업마다 한 행."""
import asyncio
import json
import logging
import uuid
from types import SimpleNamespace

import pytest

from old_workflow_policy import DEFAULT_WORKFLOW_POLICY

from rag_pipeline.worker import JobError, Worker, _review_is_on
from rag_shared.policy_settings import DEFAULTS, read_policies, used_versions
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, from_workflow_policy
from rag_shared.workflow_policy import upload_review_policy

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


KEY, OLD_KEY = "upload_review_permissions", "document_workflow_policy"


def test_the_old_row_is_read_in_its_new_shape_until_the_new_one_is_saved(caplog):
    old = DEFAULT_WORKFLOW_POLICY.model_copy(update={"review": DEFAULT_WORKFLOW_POLICY.review.model_copy(update={"block_self_approval_roles": ()})})
    rows = {OLD_KEY: (old.model_dump_json(), 7)}
    read = read_policies(rows, [KEY])
    assert read == {KEY: from_workflow_policy(old)} and read[KEY].deny == ()
    assert used_versions(rows, [KEY], read) == {KEY: 0}  # 이 이름으로는 저장한 적이 없음
    both = rows | {KEY: (DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump_json(), 2)}
    assert read_policies(both, [KEY]) == {KEY: DEFAULT_UPLOAD_REVIEW_PERMISSIONS} and used_versions(both, [KEY], read_policies(both, [KEY])) == {KEY: 2}
    assert read_policies(both | {OLD_KEY: ("{}", 8)}, [KEY]) == {KEY: DEFAULT_UPLOAD_REVIEW_PERMISSIONS}  # 새 행이 있으면 옛 값은 검사하지 않음
    with pytest.raises(RuntimeError, match=r"system_setting\('document_workflow_policy'\).*판 8"):
        read_policies({OLD_KEY: ("{}", 8)}, [KEY])
    with caplog.at_level(logging.WARNING):
        assert read_policies({OLD_KEY: ("{}", 8)}, [KEY], SimpleNamespace(**read)) == read
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "settings.refresh_failed"]
    assert (rec.key, rec.version) == (OLD_KEY, 8)


def test_one_request_keeps_the_snapshot_it_pinned():
    first = SimpleNamespace(active_pack="p", upload_review_permissions="첫 판")
    app = SimpleNamespace(state=SimpleNamespace(settings_snapshot=first))
    request = SimpleNamespace(app=app, state=SimpleNamespace())
    assert upload_review_policy(request) == "첫 판"
    app.state.settings_snapshot = SimpleNamespace(active_pack="p", upload_review_permissions="새 판")
    assert upload_review_policy(request) == "첫 판"
    assert upload_review_policy(SimpleNamespace(app=app, state=SimpleNamespace())) == "새 판"
    app.state.upload_review_policy = "시험 통로"
    assert upload_review_policy(SimpleNamespace(app=app, state=SimpleNamespace())) == "시험 통로"


class _Conn:
    """설정 행: `new` 는 새 이름, `old` 는 옮기기 전 이름."""

    def __init__(self, new=None, old=None):
        self.rows = {"upload_review_permissions": new, "document_workflow_policy": old}
        self.calls = 0

    async def fetch(self, sql, names):
        assert names == ["upload_review_permissions", "document_workflow_policy"]  # 한 문장으로: 사이에 첫 저장이 끼어도 섞이지 않게
        self.calls += 1
        return [{"setting_key": key, "val": val, "version": 1} for key, val in self.rows.items() if val is not None]


def _worker(**kw):
    return Worker(pool=None, original_store=None, embedder=None, tok=None, **kw)


def test_worker_reads_the_setting_row_for_each_job():
    job = SimpleNamespace(trace_id="t-1", job_id=uuid.uuid4())
    assert asyncio.run(_worker()._upload_review_policy(_Conn(), job)) == DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    raw = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json") | {"block_overwrite_pending_review": False}
    conn = _Conn(json.dumps(raw))
    assert asyncio.run(_worker()._upload_review_policy(conn, job)).block_overwrite_pending_review is False
    assert conn.calls == 1
    override = _Conn("not read")
    assert asyncio.run(_worker(upload_review_policy=DEFAULT_UPLOAD_REVIEW_PERMISSIONS)._upload_review_policy(override, job)) is DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    assert override.calls == 0


def test_worker_reads_the_old_row_until_the_new_one_is_saved():
    job = SimpleNamespace(trace_id="t-5", job_id=uuid.uuid4())
    old = DEFAULT_WORKFLOW_POLICY.model_copy(update={"upload": DEFAULT_WORKFLOW_POLICY.upload.model_copy(update={"block_overwrite_pending_review": False})})
    new = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump_json()
    assert asyncio.run(_worker()._upload_review_policy(_Conn(old=old.model_dump_json()), job)) == from_workflow_policy(old)
    assert asyncio.run(_worker()._upload_review_policy(_Conn(new=new, old=old.model_dump_json()), job)) == DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    assert asyncio.run(_worker()._upload_review_policy(_Conn(new=new, old='{"upload": {}}'), job)) == DEFAULT_UPLOAD_REVIEW_PERMISSIONS  # 얼린 옛 값은 검사하지 않음


def test_worker_marks_the_job_temporary_on_a_wrong_setting(caplog):
    job = SimpleNamespace(trace_id="t-2", job_id=uuid.uuid4())
    with caplog.at_level(logging.WARNING), pytest.raises(JobError) as err:
        asyncio.run(_worker()._upload_review_policy(_Conn(json.dumps({"rules": []})), job))
    assert err.value.code == "TEMP:SETTING_INVALID"
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "worker.setting_invalid"]
    assert rec.key == "upload_review_permissions" and rec.trace_id == "t-2"


def test_worker_keeps_the_last_good_value_when_the_setting_turns_wrong(caplog):
    job = SimpleNamespace(trace_id="t-3", job_id=uuid.uuid4())
    raw = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json") | {"block_overwrite_pending_review": False}
    w = _worker()
    good = asyncio.run(w._upload_review_policy(_Conn(json.dumps(raw)), job))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(w._upload_review_policy(_Conn("[1, 2]"), job)) is good
        assert asyncio.run(_worker(last_policy=w.last_policy)._upload_review_policy(_Conn("null"), job)) is good  # 같은 프로세스의 다른 워커
    recs = [r for r in caplog.records if getattr(r, "event", None) == "worker.setting_invalid"]
    assert len(recs) == 2 and all(r.key == "upload_review_permissions" and not hasattr(r, "user_id") for r in recs)


@pytest.mark.parametrize("source_format, stored, on", [
    ("pdf", None, True), ("pdf", {"review": ["pdf"]}, True), ("pdf", {"review": ["docx"]}, False),
    ("pdf", {"allowed": ["md", "docx"], "review": ["docx"]}, True), ("pdf", [1], True), ("md", {"review": ["md"]}, False), ("md", [1], False)])
def test_worker_asks_again_whether_a_converted_format_is_reviewed(source_format, stored, on):
    """기본값 · 켬 · 끔 · 받지 않게 된 형식 · 틀린 값. Markdown 은 접수할 때 정한 대로."""
    class Conn:
        async def fetch(self, sql, names):
            assert names == ["upload_formats"]
            value = DEFAULTS["upload_formats"].model_dump(mode="json") | stored if isinstance(stored, dict) else stored
            return [] if stored is None else [{"setting_key": "upload_formats", "val": json.dumps(value), "version": 1}]
    assert asyncio.run(_review_is_on(Conn(), SimpleNamespace(source_format=source_format, trace_id="t-5"))) is on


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
