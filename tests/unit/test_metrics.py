"""지표(`rag_shared/metrics.py`): 이름과 라벨, 두 앱의 `/metrics`, 시계열 수, 세다가 난 오류."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from asgi_client import request
from prometheus_client.parser import text_string_to_metric_families

from rag_api import main as api_main
from rag_api.contracts import audit_logs
from rag_pipeline import main as pipe_main
from rag_shared import audit, metrics

HTTP = {"http_requests_total": {"status"}, "http_request_duration_seconds": set()}
AUDIT = {"rag_audit_events_total": {"action"}, "rag_audit_write_failures_total": {"action"}}
DENIED = {"rag_acl_denied_requests_total": {"reason"}, "rag_rate_limit_alerts_total": {"kind"}}
SERVERS = {"rag_dependency_up": {"dependency"}}
API = HTTP | AUDIT | DENIED | SERVERS | {
    "rag_search_latency_seconds": set(), "rag_qa_latency_seconds": set(), "rag_embed_latency_seconds": set(),
    "rag_ke_stage_duration_seconds": {"stage"}, "rag_search_fallback_total": {"reason"}, "rag_qa_fallback_total": {"reason"},
    "rag_search_llm_calls_total": set(), "rag_search_over_min_total": set(), "rag_qa_insufficient_total": set(), "rag_qa_citations_dropped_total": set(),
    "rag_feedback_link_failures_total": set(), "rag_feedback_received_total": {"type"}, "rag_qa_llm_slot_wait_seconds": set(),
    "rag_model_info": {"slot"}, "rag_model_shadow_total": {"slot", "agree"}, "rag_model_skipped_total": {"slot", "reason"},
    "rag_text_reading_latency_seconds": set(), "rag_capture_total": {"outcome"}}
WORKER = AUDIT | SERVERS | {
    "pipeline_documents_total": {"outcome"}, "pipeline_last_success_timestamp_seconds": set(), "rag_ingest_duration_seconds": set(),
    "rag_ingest_embed_slot_wait_seconds": set(), "rag_reconcile_diff_total": {"kind"}, "rag_ingest_queue_items": {"status"},
    "rag_ingest_queue_oldest_pending_seconds": set(), "rag_ingest_processing_stuck_items": set(),
    "rag_pipeline_checkpoint_age_seconds": {"pipeline"}, "rag_documents_pending_review_items": set(),
    "rag_documents_unverified_items": set(), "rag_documents_consistency_errors": set(), "rag_review_tasks_pending_items": {"type"},
    "rag_embedding_swap_stopped_seconds": set(), "rag_conflict_check_unfinished_total": set(), "rag_reconcile_held_items": set(), "rag_reconcile_unregistered_items": set()}
COUNTS = {"queue": {"pending": 2}, "oldest_pending_s": 3.5, "stuck": 0, "checkpoint_age_s": {"retag": 60.0},
          "pending_review": 1, "review_tasks": {"doc_classify": 1}, "inconsistent": 0, "originals_held": 0, "originals_unknown": 0, "swap_s": 60.0}


def samples(text: str) -> list:
    return [s for family in text_string_to_metric_families(text) for s in family.samples]


def shape(text: str) -> dict[str, set[str]]:
    """지표 이름 → 라벨 이름(히스토그램의 조각은 한 이름으로)."""
    return {re.sub(r"_(bucket|sum|count)$", "", s.name): set(s.labels) - {"le"} for s in samples(text)}


def value(text: str, name: str, **labels) -> float:
    return sum(s.value for s in samples(text) if s.name == name and s.labels == labels)


@pytest.fixture(params=[(api_main, API), (pipe_main, HTTP | AUDIT | DENIED | SERVERS)], ids=["api", "pipe"])
def app_and_names(request):
    module, names = request.param
    return module.create_app(), names


def test_each_app_shows_only_its_own_metrics_without_login(app_and_names):
    app, names = app_and_names
    request(app, "GET", "/no-such-path")  # 상태는 처음 난 뒤부터 나옴
    metrics.dependency_up("db", True)
    response = request(app, "GET", metrics.PATH)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain; version=")
    assert shape(response.text) == names
    assert metrics.PATH not in app.openapi()["paths"]


def test_the_swap_metric_is_there_only_while_a_swap_is_under_way():
    for age in (None, 60.0):
        metrics.db_counts.put(COUNTS | {"swap_s": age}, 60)
        text = metrics.generate_latest(metrics.registry(metrics.WORKER)).decode()
        metrics.db_counts.forget()
        assert ("rag_embedding_swap_stopped_seconds" in shape(text)) is (age is not None)


def test_worker_metrics_and_monitoring_names():
    metrics.db_counts.put(COUNTS, 60)
    metrics.unverified.put({"unverified": 0}, 60)
    metrics.job_ended("done", 12.0)
    metrics.dependency_up("db", True)
    text = metrics.generate_latest(metrics.registry(metrics.WORKER)).decode()
    metrics.db_counts.forget()
    metrics.unverified.forget()
    assert shape(text) == WORKER
    allowed = re.compile(r"http_requests_total|http_request_duration_seconds_(bucket|count|sum)|pipeline_documents_total"  # infra/monitoring/render.py:17
                         r"|pipeline_last_success_timestamp_seconds")
    both = {s.name for s in samples(text + metrics.generate_latest(metrics.registry(metrics.PIPE)).decode())}
    assert {n for n in both if not n.startswith("rag_")} == {n for n in both if allowed.fullmatch(n)}


def test_series_stay_under_the_scrape_limit():
    """`infra/monitoring/render.py` 의 `sample_limit` 700. 날 수 있는 상태 코드가 모두 난 때로 셈."""
    for code in metrics._known[metrics.HTTP_REQUESTS]:
        metrics._request_done(int(code), 0.1)
    for collectors in (metrics.API, metrics.PIPE, metrics.WORKER):
        assert len(samples(metrics.generate_latest(metrics.registry(collectors)).decode())) < 700
    metrics.HTTP_REQUESTS.clear()


def test_responses_are_counted_by_status_but_scrapes_are_not(app_and_names):
    app, _ = app_and_names

    @app.get("/boom")
    async def boom():
        raise RuntimeError
    before = request(app, "GET", metrics.PATH).text
    for path in ("/boom", "/no-such-path", "/no-such-path"):
        request(app, "GET", path)
    after = request(app, "GET", metrics.PATH).text
    grew = lambda name, **labels: value(after, name, **labels) - value(before, name, **labels)
    assert (grew("http_requests_total", status="500"), grew("http_requests_total", status="404")) == (1, 2)
    assert grew("http_requests_total", status="200") == 0 and grew("http_request_duration_seconds_count") == 3


def test_server_errors_are_shown_before_the_first_one():
    """다시 뜬 뒤 처음 난 5xx 도 늘어난 것으로 보이게. 앞 시험이 센 것이 없는 새 프로세스에서 봄."""
    show = "from rag_shared import metrics as m; print(m.generate_latest(m.registry(m.PIPE)).decode())"
    env = {**os.environ, "PYTHONPATH": str(Path(metrics.__file__).parents[1])}  # 새 프로세스는 pytest 의 pythonpath 를 모름
    text = subprocess.run([sys.executable, "-W", "ignore", "-c", show], env=env, capture_output=True, text=True, check=True).stdout
    assert {s.labels["status"]: s.value for s in samples(text) if s.name == "http_requests_total"}.items() >= {"500": 0, "503": 0}.items()


def test_the_reasons_for_refusal_are_one_list():
    assert audit_logs.DENIAL_REASONS is audit.DENIAL_REASONS
    assert metrics._known[metrics.ACL_DENIED] == set(audit.DENIAL_REASONS)


def test_values_outside_the_list_become_other():
    before = metrics.QA_FALLBACKS.labels("other")._value.get()
    metrics.answer_finished(1.0, None, "SOMETHING_NEW")
    assert metrics.QA_FALLBACKS.labels("other")._value.get() == before + 1
    assert "SOMETHING_NEW" not in metrics.generate_latest(metrics.registry(metrics.API)).decode()


def test_old_database_counts_are_not_shown_as_new():
    shown = lambda: "rag_ingest_queue_items" in metrics.generate_latest(metrics.registry(metrics.WORKER)).decode()
    metrics.db_counts.put(COUNTS, 60)
    assert shown()
    metrics.db_counts.forget()
    assert not shown()
    metrics.db_counts.put(COUNTS, -1)  # 읽는 일이 멈춰 새로 오지 않음
    assert not shown()


def broken(*args, **kwargs):
    raise RuntimeError("지표가 고장남")


def test_a_broken_metric_never_reaches_the_caller(monkeypatch):
    for kind in (metrics.Counter, metrics.Histogram, metrics.Gauge):
        for method in ("labels", "inc", "observe", "set", "set_to_current_time"):
            if hasattr(kind, method):
                monkeypatch.setattr(kind, method, broken)
    with metrics.search(), metrics.embedding():
        metrics.llm_called()
    metrics.stages({"total": 5})
    metrics.search_fallback("embedding")
    metrics.answer_finished(1.0, "insufficient_evidence", "LLM_TIMEOUT")
    metrics.citations_dropped(1)
    metrics.feedback_received("like")
    metrics.llm_slot_waited(1.0)
    metrics.feedback_link_failed()
    metrics.model_in_use("ranking", 1)
    metrics.model_shadow("ranking", True)
    metrics.model_skipped("ranking", "slow")
    metrics.audit_written("acl_denied", "not_found")
    metrics.audit_lost("doc_view")
    metrics.job_ended("done", 1.0)
    metrics.embed_slot_waited(1.0)
    metrics.reconcile_found("reservation")
    assert request(api_main.create_app(), "GET", "/health").status_code == 503  # 앱의 답 그대로(DB 없음)


def test_llm_calls_count_only_inside_a_search():
    calls = metrics.SEARCH_LLM_CALLS._value.get
    before = calls()
    metrics.llm_called()
    assert calls() == before
    with metrics.search():
        metrics.llm_called()
    metrics.llm_called()
    assert calls() == before + 1
