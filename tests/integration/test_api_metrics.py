"""서버의 지표: 실제 앱에서 그 일이 일어나면 늘고, 아무 일도 없으면 그대로이고, 고장 나도 답이 같음. 번호 · 사람 · 글은 없음."""
import asyncio
import json
import re
import socket
from dataclasses import replace

import pytest
from fakes import FakeLLM
from integration_accounts import LOGIN
from integration_common import DOCS, FakeEmbedder
from prometheus_client.parser import text_string_to_metric_families
from requester import headers
from test_answer_record import QUESTION, app_account, ask  # noqa: F401
from test_api_search import _requester, search  # noqa: F401  (autouse 고정물)

from rag_api import main
from rag_api.audit.later import drain
from rag_api.documents import service as documents
from rag_api.knowledge_engine import pg_backend
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.qa import trail_store
from rag_api.qa.prompt import LLMAnswer
from rag_api.shared.llm import LLMClient
from rag_shared import audit, metrics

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


def test_another_embedding_model_counts_a_fallback_for_every_search(app_account, monkeypatch):
    """시작할 때 모델이 다르면 서버가 꺼진 것과 같은 길이라 검색마다 셈: 같은 알림으로 드러남."""
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: False)

    async def run(client, conn):
        async def act():
            for _ in range(2):
                assert (await search(client, LOGIN["fin"], query="출장비 정산 기준")).json()["status"]["is_fallback"]
        assert (await grown(client, act))[("rag_search_fallback_total", "embedding")] == 2
    app_account(run)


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
    ({"reply": lambda ids: {"status": "answered", "answer": [{"text": "맞음.", "citations": ids}, {"text": "인용 없음.", "citations": []}]}},
     {("rag_qa_citations_dropped_total",): 1}),
    ({"reply": lambda ids: {"status": "insufficient", "answer": [{"text": "근거가 모자람.", "citations": ids}]}}, {("rag_qa_insufficient_total",): 1})],
    ids=["answered", "fallback", "insufficient", "dropped", "insufficient_with_a_sentence"])
def test_an_answer_counts_how_it_ended(app_account, llm, more):
    async def run(client, conn):
        async def act():
            await ask(client)
        assert without_stages(await grown(client, act)) == ANSWERED | more
    app_account(run, llm=lambda cfg, *, approve=None: FakeLLM(cfg=cfg, **llm))


def answered(*sentences):
    """(글, 인용) 문장들. 인용이 None 이면 넘긴 근거 모두."""
    return lambda ids: {"status": "answered", "answer": [{"text": text, "citations": ids if cited is None else cited} for text, cited in sentences]}


WRONG, REFUSED = answered(("맞음.", None), ("없는 근거.", ["X::v1::c001"]), ("인용 없음.", [])), lambda ids: {"status": "insufficient", "answer": []}


@pytest.mark.parametrize("replies, more", [
    ((WRONG, answered(("맞음.", None))), {}),
    ((WRONG, answered(("맞음.", None), ("인용 없음.", []))), {("rag_qa_citations_dropped_total",): 1}),
    ((WRONG, REFUSED), {("rag_qa_insufficient_total",): 1}),
    ((WRONG, WRONG), {("rag_qa_fallback_total", "LLM_UNAVAILABLE"): 1})],
    ids=["corrected", "corrected_with_one_uncited", "refused", "wrong_again"])
def test_an_answer_made_twice_is_counted_once(app_account, monkeypatch, replies, more):
    """넘기지 않은 근거를 인용해 LLM 을 두 번 부른 답변: 끝난 모양은 한 번만, 버린 첫 답의 문장은 세지 않음. 자리는 부른 때마다 기다림."""
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    left = list(replies)

    async def plays(self, messages, schema, *args, **kwargs):
        return LLMAnswer(**left.pop(0)(["E1"])), None, None, None
    monkeypatch.setattr(LLMClient, "_parse", plays)

    async def run(client, conn):
        async def act():
            await ask(client)
        assert without_stages(await grown(client, act)) == ANSWERED | more | {("rag_qa_llm_slot_wait_seconds_count",): 2} and not left
    app_account(run, llm=LLMClient)


@pytest.mark.parametrize("when, error, more", [
    ("after_sending", None, {}),
    ("after_sending", "LLM_TIMEOUT", {("rag_qa_fallback_total", "LLM_TIMEOUT"): 1}),
    ("while_waiting", None, {("rag_qa_fallback_total", "LLM_UNAVAILABLE"): 1})], ids=["answer", "excerpts", "not_sent"])
def test_an_answer_thrown_away_because_a_document_closed_is_insufficient(app_account, when, error, more):
    """LLM 이 답했어도 내보내기 직전에 버렸으면 근거 부족. 발췌까지 다 닫혔으면 LLM 의 실패도 그대로 셈(LLM 을 살피는 수라서)."""
    async def run(client, conn):
        class Closing(FakeLLM):
            async def parse(self, *args, scope, **kwargs):
                if when == "after_sending":
                    await scope.before_send()
                    scope = replace(scope, before_send=None)
                await conn.execute("UPDATE document SET current_version_id = NULL")
                return await super().parse(*args, scope=scope, **kwargs)
        client._transport.app.state.llm = Closing(answered(("맞음.", None)), error)
        before = await conn.fetch("SELECT doc_id, current_version_id FROM document")
        edges = [r[0] for r in await conn.fetch("SELECT assertion_id FROM knowledge_assertion WHERE is_active")]

        async def act():
            assert (await ask(client))["result"] == "insufficient_evidence"
        try:
            assert without_stages(await grown(client, act)) == ANSWERED | more | {("rag_qa_insufficient_total",): 1}
        finally:
            await conn.executemany("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", [tuple(r) for r in before])
            await conn.execute("UPDATE knowledge_assertion SET is_active = TRUE WHERE assertion_id = ANY($1)", edges)
    app_account(run)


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


@pytest.mark.parametrize("saved", [True, False])
def test_the_time_of_an_answer_includes_saving_its_record(app_account, monkeypatch, saved):
    """저장이 응답 앞이라 사용자는 그만큼 더 기다림. 답변 기록의 `ms.total` 은 답을 만든 시간 그대로."""
    save, made = trail_store._save, []

    async def slow(conn, versions, trail, asked):
        made.append(trail.ms["total"] / 1000)
        await asyncio.sleep(0.5)
        if not saved:
            raise OSError
        await save(conn, versions, trail, asked)
    monkeypatch.setattr(trail_store, "_save", slow)
    spent = lambda: metrics.QA_SECONDS._sum.get()

    async def run(client, conn):
        before = spent()
        response = await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        assert response.status_code == (200 if saved else 503)
        assert spent() - before >= made[0] + 0.49
        if saved:
            assert await conn.fetchval("SELECT (run->'ms'->>'total')::int FROM answer_run") == round(made[0] * 1000)
    app_account(run)


def test_an_answer_is_recorded_before_it_is_counted(app_account, monkeypatch):
    async def run(client, conn):
        def broken(*args):
            raise RuntimeError
        monkeypatch.setattr(metrics, "answer_finished", broken)
        await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        await drain()
        assert await conn.fetchval("SELECT count(*) FROM answer_run") == 1
    app_account(run)


@pytest.mark.parametrize("llm, more", [
    ({"reply": lambda ids: {"status": "insufficient", "answer": []}}, {}),
    ({"error": "LLM_TIMEOUT"}, {("rag_qa_fallback_total", "LLM_TIMEOUT"): 1})], ids=["insufficient", "fallback"])
def test_an_answer_that_could_not_be_recorded_is_not_counted_as_given(app_account, monkeypatch, llm, more):
    """기록을 못 써 503 이면 답하지 않은 것. LLM 의 실패는 그대로 셈."""
    async def run(client, conn):
        async def fail(*args):
            raise OSError
        monkeypatch.setattr(trail_store, "_save", fail)

        async def act():
            assert (await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))).status_code == 503
        assert without_stages(await grown(client, act)) == {
            ("rag_qa_latency_seconds_count",): 1, ("rag_embed_latency_seconds_count",): 1, ("rag_audit_write_failures_total", "qa_answer"): 1} | more
    app_account(run, llm=lambda cfg, *, approve=None: FakeLLM(cfg=cfg, **llm))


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


def test_records_lost_at_shutdown_are_counted_one_by_one():
    count = lambda action: metrics.AUDIT_FAILURES.labels(action)._value.get()
    before = {action: count(action) for action in ("doc_view", "qa_answer", "other")}
    audit.writes_lost([("doc_view", "doc-1"), ("doc_view", "doc-2"), ("qa_answer", "doc-2")])
    assert {action: count(action) - n for action, n in before.items()} == {"doc_view": 2, "qa_answer": 1, "other": 0}


async def report(client, answer_trace_id) -> None:
    body = {"feedback_type": "error_report", "question": QUESTION, "answer_trace_id": answer_trace_id}
    assert (await client.post("/api/v1/feedback", json=body, headers=headers(LOGIN["fin"]))).status_code == 201


def test_a_report_turned_away_because_it_cannot_be_linked_is_counted(app_account, monkeypatch):
    async def run(client, conn):
        answered = (await ask(client))["trace_id"]
        await drain()

        async def fail(*args):
            raise OSError
        monkeypatch.setattr(trail_store, "got_answer", fail)

        async def act():
            body = {"feedback_type": "error_report", "question": QUESTION, "answer_trace_id": answered}
            assert (await client.post("/api/v1/feedback", json=body, headers=headers(LOGIN["fin"]))).status_code == 503
        assert await grown(client, act) == {("rag_feedback_link_failures_total",): 1}  # 받지 않은 신고는 받은 수에 없음
        assert await conn.fetchval("SELECT count(*) FROM answer_feedback") == 0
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
