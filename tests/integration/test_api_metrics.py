"""서버의 지표: 실제 앱에서 그 일이 일어나면 늘고, 아무 일도 없으면 그대로이고, 고장 나도 답이 같음. 번호 · 사람 · 글은 없음."""
import json
import re
import socket

import pytest
from fakes import FakeLLM
from integration_accounts import LOGIN
from integration_common import DOCS, FakeEmbedder
from prometheus_client.parser import text_string_to_metric_families
from requester import headers
from test_answer_record import QUESTION, app_account, ask  # noqa: F401
from test_api_search import _requester, search  # noqa: F401  (autouse 고정물)

from rag_api.audit.later import drain
from rag_api.documents import service as documents
from rag_api.knowledge_engine import pg_backend
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.qa import trail_store
from rag_api.shared.llm import LLMClient
from rag_shared import metrics

NUMBERED = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}|\d+\.\d+\.\d+\.\d+|https?:")  # 요청 · 판 · 작업 번호, 주소


async def scrape(client) -> dict[tuple, float]:
    await drain()
    text = (await client.get(metrics.PATH)).text
    return {(s.name, *s.labels.values()): s.value for family in text_string_to_metric_families(text) for s in family.samples
            if not s.name.endswith(("_bucket", "_sum"))}


async def grown(client, act) -> dict[tuple, float]:
    """`act` 하는 동안 는 것만. 요청 수는 따로 보므로 뺌."""
    before = await scrape(client)
    await act()
    after = await scrape(client)
    return {key: value - before.get(key, 0) for key, value in after.items()
            if value != before.get(key, 0) and not key[0].startswith("http_")}


def without_stages(growth: dict) -> dict:
    return {key: value for key, value in growth.items() if key[0] != "rag_ke_stage_duration_seconds_count"}


def test_nothing_grows_when_nothing_happens(app_account):
    async def run(client, conn):
        async def nothing():
            await client.get("/health")
        assert await grown(client, nothing) == {}
    app_account(run)


def test_a_search_is_timed_and_calls_no_llm(app_account):
    async def run(client, conn):
        async def act():
            assert (await search(client, LOGIN["fin"], query="출장비 정산 기준")).status_code == 200
        growth = await grown(client, act)
        assert without_stages(growth) == {("rag_search_latency_seconds_count",): 1, ("rag_embed_latency_seconds_count",): 1}
        assert {key[1] for key in growth if len(key) == 2} >= {"embed", "keyword", "vector", "hydrate", "total"}
        assert (await scrape(client))[("rag_search_llm_calls_total",)] == 0
    app_account(run)


def test_search_without_embedding_counts_a_fallback(app_account):
    async def run(client, conn):
        async def act():
            assert (await search(client, LOGIN["fin"], query="출장비 정산 기준")).json()["status"]["is_fallback"]
        assert (await grown(client, act))[("rag_search_fallback_total", "embedding")] == 1
    app_account(run, embedder=FakeEmbedder(fail=TimeoutError()))


@pytest.mark.parametrize("method, reason", [(pg_backend.PgVectorIndex, "vector"), (pg_backend.PgKeywordIndex, "keyword")])
def test_a_dead_index_counts_a_fallback(app_account, monkeypatch, method, reason):
    async def dead(*args, **kwargs):
        raise IndexUnavailable
    monkeypatch.setattr(method, "search", dead)

    async def run(client, conn):
        async def act():
            assert (await search(client, LOGIN["fin"], query="출장비 정산 기준")).status_code == 200
        assert (await grown(client, act))[("rag_search_fallback_total", reason)] >= 1
    app_account(run)


ANSWERED = {("rag_qa_latency_seconds_count",): 1, ("rag_embed_latency_seconds_count",): 1, ("rag_audit_events_total", "qa_answer"): 1}


@pytest.mark.parametrize("llm, more", [
    ({}, {}),
    ({"error": "LLM_TIMEOUT"}, {("rag_qa_fallback_total", "LLM_TIMEOUT"): 1}),
    ({"reply": lambda ids: {"status": "insufficient", "answer": []}}, {("rag_qa_insufficient_total",): 1}),
    ({"reply": lambda ids: {"status": "answered", "answer": [{"text": "맞음.", "citations": ids}, {"text": "없는 근거.", "citations": ["X::v1::c001"]}]}},
     {("rag_qa_citations_dropped_total",): 1}),
    ({"reply": lambda ids: {"status": "insufficient", "answer": [{"text": "근거가 모자람.", "citations": ids}]}}, {("rag_qa_insufficient_total",): 1})],
    ids=["answered", "fallback", "insufficient", "dropped", "insufficient_with_a_sentence"])
def test_an_answer_counts_how_it_ended(app_account, llm, more):
    async def run(client, conn):
        async def act():
            await ask(client)
        assert without_stages(await grown(client, act)) == ANSWERED | more
    app_account(run, llm=lambda cfg, *, approve=None: FakeLLM(cfg=cfg, **llm))


def test_a_company_without_an_llm_is_not_a_fallback(app_account, monkeypatch):
    """주소를 비운 것은 기본값이지 장애가 아님(qa.md 6절). 응답은 그대로 대체 응답."""
    monkeypatch.delenv("LLM_BASE_URL")
    monkeypatch.delenv("LLM_MODEL")

    async def run(client, conn):
        async def act():
            assert (await ask(client))["status"]["reason_codes"] == ["LLM_UNAVAILABLE"]
        assert without_stages(await grown(client, act)) == ANSWERED
    app_account(run)


def test_waiting_for_an_llm_place_is_timed(app_account, monkeypatch):
    with socket.socket() as silent:  # 받기만 하고 답하지 않는 LLM
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        for name, value in {"LLM_BASE_URL": f"http://127.0.0.1:{silent.getsockname()[1]}/v1", "LLM_TIMEOUT_S": "0.3", "QA_REWRITE_TIMEOUT_S": "0.3"}.items():
            monkeypatch.setenv(name, value)

        async def run(client, conn):
            async def act():
                await ask(client)
            assert without_stages(await grown(client, act)) == ANSWERED | {
                ("rag_qa_llm_slot_wait_seconds_count",): 1, ("rag_qa_fallback_total", "LLM_TIMEOUT"): 1}
        app_account(run, llm=LLMClient)


def test_an_answer_is_recorded_before_it_is_counted(app_account, monkeypatch):
    async def run(client, conn):
        def broken(*args):
            raise RuntimeError
        monkeypatch.setattr(metrics, "answer_finished", broken)
        await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        await drain()
        assert await conn.fetchval("SELECT count(*) FROM answer_run") == 1
    app_account(run)


def test_feedback_is_counted_by_type(app_account):
    async def run(client, conn):
        async def act():
            for kind in ("like", "error_report", "revision_request"):
                body = {"feedback_type": kind, "question": QUESTION}
                assert (await client.post("/api/v1/feedback", json=body, headers=headers(LOGIN["fin"]))).status_code == 201
            assert (await client.post("/api/v1/feedback", json={"feedback_type": "like"}, headers=headers(LOGIN["fin"]))).status_code == 422
        assert await grown(client, act) == {("rag_feedback_received_total", kind): 1 for kind in ("like", "error_report", "revision_request")}
    app_account(run)


def test_opened_and_refused_documents_are_counted_where_the_audit_is_written(app_account):
    async def run(client, conn):
        async def act():
            assert (await client.get("/api/v1/documents/T-ALL", headers=headers(LOGIN["fin"]))).status_code == 200
            assert (await client.get("/api/v1/documents/T-HR-SAL", headers=headers(LOGIN["fin"]))).status_code in (403, 404)
        last = "SELECT detail_json->>'reason' FROM auth_audit_log WHERE action = 'acl_denied' ORDER BY created_at DESC LIMIT 1"
        growth = await grown(client, act)
        assert growth == {("rag_audit_events_total", "doc_view"): 1, ("rag_audit_events_total", "acl_denied"): 1,
                          ("rag_acl_denied_requests_total", await conn.fetchval(last)): 1}
    app_account(run)


def test_an_audit_that_cannot_be_written_is_counted_as_lost(app_account, monkeypatch):
    async def run(client, conn):
        async def fail(*args):
            raise OSError
        monkeypatch.setattr(documents.audit, "record", fail)

        async def act():
            assert (await client.get("/api/v1/documents/T-ALL", headers=headers(LOGIN["fin"]))).status_code == 200
        assert await grown(client, act) == {("rag_audit_write_failures_total", "doc_view"): 1}
    app_account(run)


async def report(client, answer_trace_id) -> None:
    body = {"feedback_type": "error_report", "question": QUESTION, "answer_trace_id": answer_trace_id}
    assert (await client.post("/api/v1/feedback", json=body, headers=headers(LOGIN["fin"]))).status_code == 201


def test_a_report_that_cannot_be_linked_is_counted(app_account, monkeypatch):
    async def run(client, conn):
        answered = (await ask(client))["trace_id"]
        await drain()

        async def fail(*args):
            raise OSError
        monkeypatch.setattr(trail_store, "got_answer", fail)

        async def act():
            await report(client, answered)
        assert await grown(client, act) == {("rag_feedback_link_failures_total",): 1, ("rag_feedback_received_total", "error_report"): 1}
    app_account(run)


def test_metrics_carry_no_number_person_department_or_text(app_account):
    async def run(client, conn):
        for who in ("fin", "hr", "admin"):
            await ask(client, who)
            await search(client, LOGIN[who], query="출장비 정산 기준")
            for doc in ("T-ALL", "T-HR-SAL"):
                await client.get(f"/api/v1/documents/{doc}", headers=headers(LOGIN[who]))
        await drain()
        text = (await client.get(metrics.PATH)).text
        names = "\n".join(line.rsplit(" ", 1)[0] for line in text.splitlines())  # 잰 값(소수)을 뺀 나머지
        labels = {v for family in text_string_to_metric_families(text) for s in family.samples for k, v in s.labels.items() if k != "le"}
        departments = {r["dept_code"] for r in await conn.fetch("SELECT dept_code FROM department")}
        assert not NUMBERED.search(names) and not re.search("[가-힣]", text)
        assert not labels & (departments | set(LOGIN.values()) | {d["doc_id"] for d in DOCS})
        assert not [d["doc_id"] for d in DOCS if d["doc_id"] in text]
    app_account(run)


def _same(body: dict) -> str:
    return re.sub(r'"trace_id": "[^"]+"', "", json.dumps(body, ensure_ascii=False))


def test_answers_are_the_same_when_metrics_are_broken(app_account, monkeypatch):
    async def use(client) -> list:
        answer = await ask(client)
        await report(client, answer["trace_id"])
        found = await search(client, LOGIN["fin"], query="출장비 정산 기준")
        opened = await client.get("/api/v1/documents/T-ALL", headers=headers(LOGIN["fin"]))
        await drain()
        return [_same(answer), _same(found.json()), opened.status_code, _same(opened.json())]

    async def run(client, conn):
        working = await use(client)

        def broken(*args, **kwargs):
            raise RuntimeError("지표가 고장남")
        for kind, names in ((metrics.Counter, ("labels", "inc")), (metrics.Histogram, ("labels", "observe"))):
            for name in names:
                monkeypatch.setattr(kind, name, broken)
        assert await use(client) == working
        audits = "SELECT count(*) FROM auth_audit_log WHERE action = 'qa_answer'"
        assert await conn.fetchval(audits) == 2
    app_account(run)
