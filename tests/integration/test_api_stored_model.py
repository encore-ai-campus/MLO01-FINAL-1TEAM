"""서버가 저장된 벡터의 모델을 봄(경계 계약 3.5): 교체 중이거나 다른 모델의 것이면 벡터 채널을 닫고 키워드로만 답하고, 맞으면 저절로 엶."""
import asyncio
import json

import asyncpg
import pytest
from integration_accounts import LOGIN
from integration_common import apply_increment, keep_process_dictionary
from test_api_search import search

from rag_api.shared import stored_model
from rag_pipeline.swap_gate import IN_PROGRESS
from rag_shared.embed_check import load_reference

__all__ = ["keep_process_dictionary"]
FALLBACK = {"complete": True, "is_fallback": True, "reason_codes": ["EMBEDDING_UNAVAILABLE"]}
MINE, OTHER = load_reference().digest, "0" * 64


@pytest.fixture
def fast(monkeypatch):
    """`api` 가 환경 변수를 지운 뒤에 정해지게 `api` 뒤에 씀."""
    monkeypatch.setenv("ONTOLOGY_REFRESH_S", "0.05")


async def answer(client) -> dict:
    body = (await search(client, LOGIN["fin"], query="출장비 정산 기준")).json()
    return {k: v for k, v in body.items() if k not in ("trace_id", "search_id")}


async def record(conn, status: str, current: str = "new", new: str = MINE) -> None:
    value = {"status": status, "current": current, "old": {"reference_sha256": OTHER}, "new": {"reference_sha256": new}}
    await conn.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('embedding-swap', $1::jsonb)"
                       " ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json", json.dumps(value))


async def clear(conn) -> None:
    await conn.execute("DELETE FROM pipeline_checkpoint WHERE pipeline_name = 'embedding-swap'; DROP FUNCTION IF EXISTS fn_stored_embedding_model()")


def events(caplog):
    return [(r.event, getattr(r, "code", None)) for r in caplog.records if getattr(r, "event", "").startswith("search.vector_")]


async def until(caplog, count: int) -> None:
    async with asyncio.timeout(10):
        while len(events(caplog)) < count:
            await asyncio.sleep(0.02)


def test_the_channel_follows_the_stored_vectors_while_the_server_runs(api, fast, caplog):
    async def run(client, conn):
        try:
            before = await answer(client)  # 증분이 없는 DB: 지금처럼 답함
            assert before["status"]["is_fallback"] is False
            await apply_increment(conn, "20261231_01_embedding_swap")
            await asyncio.sleep(0.3)
            assert await answer(client) == before and events(caplog) == []  # 교체한 적이 없으면 글자까지 같음
            closed = []
            for n, status in enumerate(IN_PROGRESS, 1):  # DB 함수의 상태와 코드의 상태가 같은지도
                await record(conn, status)
                await until(caplog, 2 * n - 1)
                closed.append((await answer(client))["status"])
                await record(conn, "finished")
                await until(caplog, 2 * n)
            assert closed == [FALLBACK] * len(IN_PROGRESS)
            assert await answer(client) == before  # 이 서버의 모델로 끝났으면 저절로 엶
            assert events(caplog)[:2] == [("search.vector_closed", stored_model.IN_PROGRESS), ("search.vector_opened", None)]
            caplog.clear()
            await record(conn, "finished", new=OTHER)  # 이 서버의 설정만 고치지 않음
            await until(caplog, 1)
            await asyncio.sleep(0.3)
            assert events(caplog) == [("search.vector_closed", stored_model.OTHER_MODEL)]  # 바뀔 때 한 줄
            assert (await answer(client))["status"] == FALLBACK
        finally:
            await clear(conn)
    api(run)


@pytest.mark.parametrize("channel", ["true", "false"])
def test_a_server_started_with_the_settings_of_the_old_model(api, test_dsn, monkeypatch, caplog, channel):
    monkeypatch.setenv("VECTOR_CHANNEL_ENABLED", channel)

    async def prepare(client, conn):
        await apply_increment(conn, "20261231_01_embedding_swap")
        await record(conn, "closed", new=OTHER)

    async def run(client, conn):
        try:
            assert events(caplog) == ([("search.vector_closed", stored_model.OTHER_MODEL)] if channel == "true" else [])
            status = (await answer(client))["status"]
            assert status["is_fallback"] is True or channel == "false"
        finally:
            await clear(conn)
    api(prepare)
    caplog.clear()
    api(run)


def test_an_unreadable_record_changes_nothing():
    class Broken:
        async def fetchrow(self, sql):
            raise ConnectionError

    class Embedder:
        closed = stored_model.OTHER_MODEL
    embedder = Embedder()
    with pytest.raises(ConnectionError):  # 부르는 주기 읽기가 기록하고 다음에 다시
        asyncio.run(stored_model.follow_stored_model(Broken(), embedder, MINE))
    assert embedder.closed == stored_model.OTHER_MODEL




def test_a_missing_right_is_told_once_at_the_start(caplog):
    class NoRight:
        async def fetchrow(self, sql):
            raise asyncpg.InsufficientPrivilegeError("secret")

    class Embedder:
        closed = None
    for at_start in (True, False, False):
        asyncio.run(stored_model.follow_stored_model(NoRight(), Embedder(), MINE, at_start=at_start))
    line, = [r for r in caplog.records if getattr(r, "event", "") == "startup.stored_model_unreadable"]
    assert line.code == "42501" and "secret" not in line.getMessage() and Embedder.closed is None
