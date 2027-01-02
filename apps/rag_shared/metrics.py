"""지표(`architecture.md` 7.5): 이름 · 라벨 · 버킷의 표와, 흐름 코드가 한 줄로 부르는 함수. 지표 이름은 이 파일만 앎.

- 이벤트 로그 · 상태 표 · 요청 처리를 센 수치일 뿐 새 기록이 아님. 라벨은 코드나 DB 에 목록이 정해진 값만이고, 목록에 없는 값은 `other`.
  번호(요청 · 문서 · 판 · 작업) · 사용자 · 부서 · 주소는 라벨에 넣지 않음.
- 세다가 난 오류는 삼킴: 지표 때문에 요청이나 작업이 실패하지 않음.
- 한 프로세스의 값만 냄. 한 앱을 여러 프로세스로 띄우려면(`uvicorn --workers`) `prometheus_client` 의 multiprocess 모드로 바꿔야 함.
"""
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from http import HTTPStatus

from fastapi import FastAPI, Response
from prometheus_client import (CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics,
                               generate_latest, start_http_server)
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_shared.metric_reading import Reading
from rag_shared.models.slots import REASONS, slots_in
from rag_shared.text_reading import FAILURES

PATH = "/metrics"
CHECK = "X-Server-Check"  # 다른 앱이 상태를 물을 때 다는 머리: 2초마다 오는 것이 사람의 요청을 묽게 하지 않게 세지 않음
CHECK_PATHS = frozenset({"/api/v1/auth/me", "/internal/v1/settings/sync", "/health", "/healthz"})
OTHER = "other"
# 목표가 검색 1초 · 답변 5초(요구사항 T4-02)라 1 과 5 가 경계에 있어야 함
LATENCY = (.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 20, 30, 60)
REFLECTED = (1, 2.5, 5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600)  # 반영 목표 10 ~ 15초(pipeline.md 4.8)
SLOT_WAIT = (.1, .5, 1, 2.5, 5, 10, 30, 60, 300)
disable_created_metrics()  # 시계열마다 하나씩 더 나오는 `_created` 는 쓰는 곳이 없음

_known: dict[object, frozenset[str]] = {}  # 라벨이 있는 지표 → 받는 값


def _allow(metric, values: Iterable[str], preset: Iterable[str] | None = None) -> None:
    """`preset`(안 주면 모두)은 0 부터 내보냄: 처음 난 한 건도 늘어난 것으로 보이게(없던 시계열이 1 로 나타나면 `increase()` 는 0)."""
    _known[metric] = frozenset(values)
    for value in (*values, OTHER) if preset is None else preset:
        metric.labels(value)

def _labelled(kind, name: str, label: str, values: Iterable[str], **options):
    metric = kind(name, name, [label], registry=None, **options)
    _allow(metric, values)
    return metric


def _per_slot(kind, name: str, label: str | None = None, values: Iterable[str] = ()):
    """모델 자리마다. 서버가 부르는 자리만: 지금 여는 것이 그것뿐."""
    metric = kind(name, name, ["slot", *([label] if label else [])], registry=None)
    for slot in slots_in("server"):
        for value in values if label else (None,):
            metric.labels(slot, *([value] if label else []))
    return metric


def _plain(kind, name: str, **options):
    return kind(name, name, registry=None, **options)


# 앞의 넷은 인프라의 모니터링이 받기로 한 이름(infra/monitoring/README.md)
HTTP_REQUESTS = Counter("http_requests_total", "http_requests_total", ["status"], registry=None)
_allow(HTTP_REQUESTS, [str(code.value) for code in HTTPStatus], preset=("500", "503"))
HTTP_SECONDS = _plain(Histogram, "http_request_duration_seconds", buckets=LATENCY)
JOBS_ENDED = _labelled(Counter, "pipeline_documents_total", "outcome", ("done", "skipped", "failed"))
LAST_SUCCESS = _plain(Gauge, "pipeline_last_success_timestamp_seconds")

SEARCH_SECONDS = _plain(Histogram, "rag_search_latency_seconds", buckets=LATENCY)
QA_SECONDS = _plain(Histogram, "rag_qa_latency_seconds", buckets=LATENCY)
EMBED_SECONDS = _plain(Histogram, "rag_embed_latency_seconds", buckets=LATENCY)
STAGE_SECONDS = _labelled(Histogram, "rag_ke_stage_duration_seconds", "stage",
                          ("embed", "versions", "keyword", "vector", "hydrate", "graph", "total"), buckets=LATENCY)
# 찾는 데(이전 자료도) 걸린 시간이 `search_tuning.min_ms` 를 넘은 횟수: 넘은 만큼은 걸린 시간이 가려지지 않으므로, 늘면 그 값을 다시 재야 함
SEARCH_OVER_MIN = _plain(Counter, "rag_search_over_min_total")
SEARCH_FALLBACKS = _labelled(Counter, "rag_search_fallback_total", "reason", ("embedding", "vector", "keyword", "law", "graph"))
QA_FALLBACKS = _labelled(Counter, "rag_qa_fallback_total", "reason", ("LLM_UNAVAILABLE", "LLM_TIMEOUT", "LLM_SATURATED"))
SEARCH_LLM_CALLS = _plain(Counter, "rag_search_llm_calls_total")
# 아래 셋의 값은 `audit_lists` 가 받음
ACL_DENIED = Counter("rag_acl_denied_requests_total", "rag_acl_denied_requests_total", ["reason"], registry=None)
QA_INSUFFICIENT = _plain(Counter, "rag_qa_insufficient_total")
LLM_SLOT_WAIT_SECONDS = _plain(Histogram, "rag_qa_llm_slot_wait_seconds", buckets=LATENCY)
CITATIONS_DROPPED = _plain(Counter, "rag_qa_citations_dropped_total")
FEEDBACK_RECEIVED = Counter("rag_feedback_received_total", "rag_feedback_received_total", ["type"], registry=None)  # 값은 `feedback_types`
FEEDBACK_LINK_FAILURES = _plain(Counter, "rag_feedback_link_failures_total")
AUDIT_EVENTS = Counter("rag_audit_events_total", "rag_audit_events_total", ["action"], registry=None)
AUDIT_FAILURES = Counter("rag_audit_write_failures_total", "rag_audit_write_failures_total", ["action"], registry=None)
MODEL_INFO = _per_slot(Gauge, "rag_model_info")  # 지금 쓰는 모델의 판. 0 이면 규칙
MODEL_SHADOW = _per_slot(Counter, "rag_model_shadow_total", "agree", ("true", "false"))  # 그림자가 LLM 에 넘길 조각을 똑같이 골랐는지
MODEL_SKIPPED = _per_slot(Counter, "rag_model_skipped_total", "reason", [f"{role}{reason}" for role in ("", "shadow_") for reason in REASONS])
# 운영 경보를 보낼 호출 한도의 두 일: 한 주체가 되풀이해 막힘 · 원문 보기의 하루 한도에 닿음
RATE_LIMIT_ALERTS = _labelled(Counter, "rag_rate_limit_alerts_total", "kind", ("repeated", "document_daily"))
TEXT_READING_SECONDS = _plain(Histogram, "rag_text_reading_latency_seconds", buckets=LATENCY)  # 글자 읽기 서버를 부른 시간
CAPTURES = _labelled(Counter, "rag_capture_total", "outcome", ("read", "ALREADY_READING", "NOT_AN_IMAGE", "NOT_RECEIVED", *FAILURES))

# 기대는 서버(`server_state.py`)가 살아 있으면 1. 이 프로세스가 보는 서버만 나옴
DEPENDENCY_UP = Gauge("rag_dependency_up", "rag_dependency_up", ["dependency"], registry=None)

REFLECTED_SECONDS = _plain(Histogram, "rag_ingest_duration_seconds", buckets=REFLECTED)
SLOT_WAIT_SECONDS = _plain(Histogram, "rag_ingest_embed_slot_wait_seconds", buckets=SLOT_WAIT)
RECONCILE_FOUND = _labelled(Counter, "rag_reconcile_diff_total", "kind", ("reservation", "noncurrent_chunks", "archive", "original_removed"))
CONFLICT_CHECK_UNFINISHED = _plain(Counter, "rag_conflict_check_unfinished_total")  # 올린 문서와 부딪치는 조항 찾기를 끝내지 못함
# DB 에서 읽은 수: 이름 → (지표, 라벨)
_DB_COUNTS = {
    "queue": ("rag_ingest_queue_items", "status"),
    "oldest_pending_s": ("rag_ingest_queue_oldest_pending_seconds", None),
    "stuck": ("rag_ingest_processing_stuck_items", None),
    "checkpoint_age_s": ("rag_pipeline_checkpoint_age_seconds", "pipeline"),
    "pending_review": ("rag_documents_pending_review_items", None),
    "review_tasks": ("rag_review_tasks_pending_items", "type"),
    "inconsistent": ("rag_documents_consistency_errors", None),
    "originals_held": ("rag_reconcile_held_items", None),  # 원본이 없는데 내리지 않고 사람을 기다리는 문서. 대조가 돈 적이 없으면 None
    "originals_unknown": ("rag_reconcile_unregistered_items", None),  # 접수하지 않고 저장소에 놓인 원본
    "swap_s": ("rag_embedding_swap_stopped_seconds", None),  # 임베딩 모델을 바꾸느라 적재가 멈춘 지. 진행 중이 아니면 None
}

db_counts = Reading(_DB_COUNTS)
unverified = Reading({"unverified": ("rag_documents_unverified_items", None)})  # 읽는 주기가 달라 따로
_AUDIT = (AUDIT_EVENTS, AUDIT_FAILURES)
PIPE = (HTTP_REQUESTS, HTTP_SECONDS, ACL_DENIED, DEPENDENCY_UP, RATE_LIMIT_ALERTS, *_AUDIT)
API = (*PIPE, SEARCH_SECONDS, QA_SECONDS, EMBED_SECONDS, STAGE_SECONDS, SEARCH_OVER_MIN, SEARCH_FALLBACKS, QA_FALLBACKS, SEARCH_LLM_CALLS,
       QA_INSUFFICIENT, CITATIONS_DROPPED, LLM_SLOT_WAIT_SECONDS, FEEDBACK_RECEIVED, FEEDBACK_LINK_FAILURES, MODEL_INFO, MODEL_SHADOW, MODEL_SKIPPED,
       TEXT_READING_SECONDS, CAPTURES)
WORKER = (DEPENDENCY_UP, JOBS_ENDED, LAST_SUCCESS, REFLECTED_SECONDS, SLOT_WAIT_SECONDS, RECONCILE_FOUND, CONFLICT_CHECK_UNFINISHED, db_counts, unverified, *_AUDIT)


def registry(collectors: Iterable) -> CollectorRegistry:
    made = CollectorRegistry()
    for collector in collectors:
        made.register(collector)
    return made


# --- 내보내기 ----------------------------------------------------------------------------------------------------
def is_server_check(scope: Scope) -> bool:
    return scope["path"].removeprefix(scope.get("root_path", "")) in CHECK_PATHS and CHECK in Headers(scope=scope)

class RequestMetrics:
    """응답의 수와 시간. 시간은 응답이 시작될 때까지: 진행 상태(SSE)와 내려받기는 몇 분씩 이어져 응답 시간이 아님. 수집 요청 자신과 다른 앱의 상태 확인은 뺌."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _is_check(scope: Scope) -> bool:
        return scope["path"].removeprefix(scope.get("root_path", "")) == PATH or is_server_check(scope)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._is_check(scope):
            return await self.app(scope, receive, send)
        started, answered = time.monotonic(), False

        async def counted(message) -> None:
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = True
                _request_done(message["status"], time.monotonic() - started)
            await send(message)
        try:
            await self.app(scope, receive, counted)
        except Exception:  # 처리하지 못한 예외의 500 은 이 미들웨어 바깥(ServerErrorMiddleware)에서 나감
            if not answered:
                _request_done(500, time.monotonic() - started)
            raise


def install(app: FastAPI, collectors: Iterable) -> None:
    """`/metrics` 를 엶. 로그인 없이 열리므로 수치만 있음. 앞단이 바깥으로 내보내지 않게 하는 것은 인프라."""
    own = registry(collectors)
    app.add_middleware(RequestMetrics)

    @app.get(PATH, include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(own), media_type=CONTENT_TYPE_LATEST, headers={"Cache-Control": "no-store"})


def serve_worker(port: int, address: str) -> None:
    """HTTP 앱이 아닌 워커의 `/metrics`: 데몬 스레드라 프로세스와 함께 끝남. 포트를 열지 못하면 `OSError`."""
    start_http_server(port, address, registry(WORKER))


# --- 세기 --------------------------------------------------------------------------------------------------------
def _child(metric, label: str | None):
    if label is None:
        return metric
    return metric.labels(label if label in _known[metric] else OTHER)


def _add(metric, label: str | None = None, count: int = 1) -> None:
    with suppress(Exception):
        _child(metric, label).inc(count)


def _observe(metric, seconds: float, label: str | None = None) -> None:
    with suppress(Exception):
        _child(metric, label).observe(seconds)


@contextmanager
def _timed(metric) -> Iterator[None]:
    """실패한 것도 잼: 시간 제한까지 기다린 요청이 빠지지 않게."""
    started = time.monotonic()
    try:
        yield
    finally:
        _observe(metric, time.monotonic() - started)


def _request_done(status: int, seconds: float) -> None:
    _add(HTTP_REQUESTS, str(status))
    _observe(HTTP_SECONDS, seconds)


_searching: ContextVar[bool] = ContextVar("searching", default=False)


@contextmanager
def search() -> Iterator[None]:
    """검색 한 번. 이 안에서 생성 LLM 을 부르면 `llm_called` 가 셈."""
    token = _searching.set(True)
    try:
        with _timed(SEARCH_SECONDS):
            yield
    finally:
        _searching.reset(token)


def llm_called() -> None:
    """생성 LLM 을 부르는 한 자리에서. 검색 도중이면 셈(늘 0 이어야 함)."""
    if _searching.get():
        _add(SEARCH_LLM_CALLS)


def llm_slot_waited(seconds: float) -> None:
    _observe(LLM_SLOT_WAIT_SECONDS, seconds)

def embedding():
    """질문 임베딩 한 번."""
    return _timed(EMBED_SECONDS)

def stages(ms: Mapping[str, int]) -> None:
    for stage, spent in ms.items():
        _observe(STAGE_SECONDS, spent / 1000, stage)

def search_over_min() -> None:
    _add(SEARCH_OVER_MIN)

def search_fallback(reason: str) -> None:
    _add(SEARCH_FALLBACKS, reason)


def answer_finished(seconds: float, result: str | None, llm_error: str | None) -> None:
    """답변 한 번. `result` 가 None 이면 예외로 끝난 것, `llm_error` 는 LLM 을 부르려다 대체 응답이 된 까닭."""
    _observe(QA_SECONDS, seconds)
    if llm_error is not None:
        _add(QA_FALLBACKS, llm_error)
    if result == "insufficient_evidence":
        _add(QA_INSUFFICIENT)


def citations_dropped(count: int) -> None:
    """LLM 이 답했다고 한 문장 가운데 인용 확인에서 빠진 수."""
    _add(CITATIONS_DROPPED, count=count)


def dependency_up(name: str, alive: bool) -> None:
    with suppress(Exception):
        DEPENDENCY_UP.labels(name).set(alive)


def text_reading():
    """그림 한 장에서 글자 읽기."""
    return _timed(TEXT_READING_SECONDS)


def capture_ended(outcome: str) -> None:
    """캡처 한 번: `read` 또는 읽지 못한 까닭."""
    _add(CAPTURES, outcome)


def feedback_types(types: Iterable[str]) -> None:
    """피드백 종류의 목록은 접수 계약에 하나."""
    _allow(FEEDBACK_RECEIVED, types)


def feedback_received(kind: str) -> None:
    _add(FEEDBACK_RECEIVED, kind)


def feedback_link_failed() -> None:
    _add(FEEDBACK_LINK_FAILURES)


def model_in_use(slot: str, version: int) -> None:
    with suppress(Exception):
        MODEL_INFO.labels(slot).set(version)


def model_shadow(slot: str, agree: bool) -> None:
    with suppress(Exception):
        MODEL_SHADOW.labels(slot, str(agree).lower()).inc()


def model_skipped(slot: str, reason: str, *, shadow: bool = False) -> None:
    """고른 모델을 쓰지 못한 답변(찾기마다). `reason` 은 `slots.REASONS`."""
    with suppress(Exception):
        MODEL_SKIPPED.labels(slot, f"{'shadow_' if shadow else ''}{reason}").inc()


def audit_lists(actions: Iterable[str], denial_reasons: Iterable[str]) -> None:
    """감사 종류와 거부 사유의 목록은 `audit.py` 에 하나."""
    for metric in _AUDIT:
        _allow(metric, actions)
    _allow(ACL_DENIED, denial_reasons)


def audit_written(action: str, reason: str | None) -> None:
    _add(AUDIT_EVENTS, action)
    if action == "acl_denied":
        _add(ACL_DENIED, reason or OTHER)


def audit_lost(action: str) -> None:
    _add(AUDIT_FAILURES, action)


def job_ended(outcome: str | None, reflected_s: float | None) -> None:
    """워커가 끝낸 작업 하나. `outcome` 이 None 이면 아직 끝나지 않음(다시 시도). `reflected_s` 는 접수부터 게시까지, 게시한 것이 아니면 None."""
    if outcome is None:
        return
    _add(JOBS_ENDED, outcome)
    if outcome != "failed":
        with suppress(Exception):
            LAST_SUCCESS.set_to_current_time()
    if reflected_s is not None:
        _observe(REFLECTED_SECONDS, reflected_s)


def rate_limit_alert(kind: str) -> None:
    _add(RATE_LIMIT_ALERTS, kind)

def conflict_check_unfinished() -> None:
    _add(CONFLICT_CHECK_UNFINISHED)

def embed_slot_waited(seconds: float) -> None:
    _observe(SLOT_WAIT_SECONDS, seconds)

def reconcile_found(kind: str, count: int = 1) -> None:
    _add(RECONCILE_FOUND, kind, count)
