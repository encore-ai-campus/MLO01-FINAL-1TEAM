"""색인 하나나 관계를 못 읽을 때의 검색 · 답변 · 원문 보기를 실제 PG 의 고장으로. 고장 낸 것은 시험마다 되돌림."""
import asyncio
import logging
from contextlib import asynccontextmanager

import asyncpg
import pytest
from fakes import tuned
from integration_accounts import LOGIN
from integration_common import FakeEmbedder
from requester import headers
from test_api_search import _requester  # noqa: F401  (autouse 고정물)
from test_retrieve import REQUESTERS, TODAY, cfg

from readers import default_reader
from rag_api.knowledge_engine import pg_backend, pg_graph
from rag_api.knowledge_engine.pg_backend import build_search
from rag_api.knowledge_engine.types import GraphQuery, RetrievalQuery, Status
from rag_api.qa.evidence import Judged
from rag_shared.policy.protection import Gate

PLAIN, PROCEDURE = "출장비 정산 기준", "출장비 정산 절차 기준"
# 색인 파일이 사라진 것과 같은 모양: 카탈로그가 없는 파일을 가리킴(58P01)
LOSE_FILE = "UPDATE pg_class SET relfilenode = {} WHERE relname = 'idx_chunk_bm25'"


@asynccontextmanager
async def dropped(conn, index="idx_chunk_bm25"):
    ddl = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", index)
    await conn.execute(f"DROP INDEX {index}")
    try:
        yield
    finally:
        await conn.execute(ddl)


@asynccontextmanager
async def locked_relations(dsn):
    """관계 표를 잠가 관계 조회가 시간 상한에 끊기게(57014). 검색 · 원문은 이 표를 읽지 않음."""
    holder = await asyncpg.connect(dsn)
    tx = holder.transaction()
    await tx.start()
    await holder.execute("LOCK TABLE knowledge_assertion IN ACCESS EXCLUSIVE MODE")
    try:
        yield
    finally:
        await tx.rollback()
        await holder.close()


@asynccontextmanager
async def slow_check():
    """간선은 찾지만 원본에서 다시 확인하는 문장만 건 시간 상한(200ms)에 끊기게(57014). 기본 상한(2초)보다는 짧게 멈춤."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg_backend, "VERIFY_ASSERTIONS_SQL", pg_backend.VERIFY_ASSERTIONS_SQL.replace("WHERE ", "WHERE (SELECT pg_sleep(1)) IS NOT NULL AND ", 1))
        yield


async def find(client, query=PLAIN):
    return await client.post("/api/v1/search/documents", json={"query": query}, headers=headers(LOGIN["hr"]))


async def ask(client, question=PLAIN, **body):
    return await client.post("/api/v1/qa/answers", json={"question": question, **body}, headers=headers(LOGIN["hr"]))


def events(caplog, name):
    return [r.code for r in caplog.records if getattr(r, "event", None) == name]


def test_without_the_keyword_index_the_other_channel_answers(api, caplog):
    async def run(client, conn):
        async with dropped(conn):
            for question in (PLAIN, PROCEDURE):
                caplog.clear()
                found, answer = await find(client, question), await ask(client, question)
                assert found.status_code == answer.status_code == 200
                assert found.json()["documents"] and answer.json()["result"] == "answered"
                for body in (found.json(), answer.json()):
                    assert body["status"] == {"complete": True, "is_fallback": True, "reason_codes": []}
                assert set(events(caplog, "search.keyword_fallback")) == {"UndefinedObjectError"}  # 실제로 오는 것은 42704
        assert not (await find(client)).json()["status"]["is_fallback"]
    api(run)


def test_a_lost_index_file_stops_every_read_of_the_chunks(api):
    """표를 읽는 문장은 계획을 짤 때 색인마다 파일을 열어, 파일 하나가 없으면(58P01) 두 채널이 함께 막힘: 근거 부족이 아니라 503."""
    async def run(client, conn):
        node = await conn.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'idx_chunk_bm25'")
        await conn.execute(LOSE_FILE.format(4000000000))
        try:
            with pytest.raises(asyncpg.UndefinedFileError):
                await conn.fetch("SELECT chunk_id FROM chunk WHERE chunk_id = 'x'")
            replies = await find(client), await ask(client)
        finally:
            await conn.execute(LOSE_FILE.format(node))
        assert [(r.status_code, r.json()["error"]["code"]) for r in replies] == [(503, "SERVICE_UNAVAILABLE")] * 2
        assert not (await find(client)).json()["status"]["is_fallback"]
    api(run)


@pytest.mark.parametrize("mode", ["off", "flat", "hierarchical"])
def test_the_fallback_does_not_inherit_a_broken_transaction(test_dsn, mode):
    """연결 하나짜리 풀: 키워드가 실패한 바로 그 연결로 벡터를 읽음. 되돌리지 않고 이어 쓰면 25P02."""
    async def run():
        pool, owner = await asyncpg.create_pool(test_dsn, min_size=1, max_size=1), await asyncpg.connect(test_dsn)
        try:
            async with dropped(owner):
                query = RetrievalQuery(PROCEDURE, strategy="graph_hybrid", gate=Gate.READ, tuning=tuned(expansion__mode=mode))
                found = await build_search(pool, FakeEmbedder(), cfg(), waits=False).engine.retrieve(query, default_reader(REQUESTERS["hr"]), today=TODAY)
            assert found.chunks and found.status == Status(True, ()) and found.trace.graph_hits == found.trace.keyword_hits == 0
        finally:
            await pool.close()
            await owner.close()
    asyncio.run(run())


@pytest.mark.parametrize("backend", ["pg", "age"])
def test_unread_relations_mark_the_search_and_are_not_an_empty_graph(test_dsn, backend, caplog):
    async def run():
        pool = await asyncpg.create_pool(test_dsn)
        try:
            engine = build_search(pool, FakeEmbedder(), cfg(graph_backend=backend, graph_timeout_ms=200), waits=False).engine
            who, query = default_reader(REQUESTERS["hr"]), RetrievalQuery(PROCEDURE, strategy="graph_hybrid", gate=Gate.READ, tuning=tuned())
            related = lambda: engine.procedure_graph(GraphQuery(["T-PUB"], gate=Gate.READ, hops=5), who, today=TODAY)
            assert (await engine.retrieve(query, who, today=TODAY)).status == Status() and await related()
            assert await engine.procedure_graph(GraphQuery(["T-PUB-SAL"], gate=Gate.READ, hops=5), who, today=TODAY) == []  # 관계가 없는 문서
            caplog.clear()
            async with locked_relations(test_dsn):
                found = await engine.retrieve(query, who, today=TODAY)
                assert found.chunks and found.status == Status(True, ()) and found.trace.graph_hits == 0 and found.trace.keyword_hits
                assert await related() is None
            assert events(caplog, "search.fallback") == ["QueryCanceledError"] * 2
        finally:
            await pool.close()
    asyncio.run(run())


@pytest.mark.parametrize("broken", ["find", "check"])
def test_unread_relations_stop_neither_the_answer_nor_the_document(api, monkeypatch, test_dsn, broken):
    monkeypatch.setenv("GRAPH_TIMEOUT_MS", "200")
    monkeypatch.setattr("rag_api.qa.service.judge", lambda *a, **kw: Judged(False, 10))

    async def run(client, conn):
        async def see():
            return [await ask(client, question, doc_ids=["T-PUB"]) for question in (PLAIN, PROCEDURE)], await client.get("/api/v1/documents/T-PUB", headers=headers(LOGIN["hr"]))
        answers, document = await see()
        assert all(a.json()["conflict_clauses"] and not a.json()["status"]["is_fallback"] for a in answers) and document.json()["workflow"]
        async with locked_relations(test_dsn) if broken == "find" else slow_check():
            answers, document = await see()
        for answer in answers:
            body = answer.json()
            assert (answer.status_code, body["result"], body["conflict_clauses"]) == (200, "answered", [])
            assert body["status"] == {"complete": True, "is_fallback": True, "reason_codes": []}
        assert document.status_code == 200 and document.json()["workflow"] is None and document.json()["law_references"] == [] and document.json()["body"]
    api(run)


def test_a_lost_connection_while_reading_relations_is_503(api, monkeypatch):
    def cut(*args, **kwargs):
        raise asyncpg.ConnectionFailureError("x")
    monkeypatch.setattr(pg_graph, "isolated_tx", cut)

    async def run(client, conn):
        for reply in (await ask(client), await ask(client, PROCEDURE), await client.get("/api/v1/documents/T-PUB")):
            assert (reply.status_code, reply.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    api(run)


def test_a_mistake_in_our_sql_is_not_hidden_by_a_fallback(api, monkeypatch, caplog):
    monkeypatch.setattr(pg_backend, "KEYWORD_SQL", pg_backend.KEYWORD_SQL.replace("d.doc_id,", "d.no_such_column,", 1))

    async def run(client, conn):
        with caplog.at_level(logging.ERROR):
            reply = await find(client)
        assert (reply.status_code, reply.json()["error"]["code"]) == (500, "INTERNAL_ERROR") and not events(caplog, "search.keyword_fallback")
    api(run)
