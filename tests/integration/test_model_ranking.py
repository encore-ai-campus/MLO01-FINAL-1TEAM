"""등록된 모델을 정책 API 로 켜고 끔: 답변의 차례만 바뀌는 것, 되돌리면 처음과 같은 것, 표를 못 읽을 때의 시작."""
import asyncio
import json

import asyncpg
import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_answer_record import app_account, ask, rows, set_mode, set_policy  # noqa: F401
from test_api_request_limits import SEARCH
from test_api_search import _requester  # noqa: F401  (autouse 고정물)
from trial_model import chosen, model_text, open_slot, register

from rag_api.audit.later import drain
from rag_api.settings import models
from rag_shared import metrics

# 그림자가 다른 조각을 골랐을 답변(근거 $1 개 기준). 운영 문서에 적을 조회문
SPLIT_SQL = """
WITH ranked AS (
    SELECT r.trace_id, r.answered_at, c.value ->> 'chunk_id' AS chunk_id, c.ordinality AS used_rank,
           row_number() OVER (PARTITION BY r.trace_id ORDER BY (c.value ->> 'shadow_ranking')::numeric DESC, c.ordinality) AS shadow_rank
    FROM answer_run r CROSS JOIN LATERAL jsonb_array_elements(r.run #> '{attempts,-1,candidates}') WITH ORDINALITY AS c
    WHERE c.value ? 'shadow_ranking')
SELECT trace_id, answered_at, count(*) AS differing FROM ranked
WHERE (used_rank <= $1) <> (shadow_rank <= $1) GROUP BY trace_id, answered_at ORDER BY differing DESC, answered_at DESC LIMIT 100
"""


@pytest.fixture
def clean_models(app_account, test_dsn):  # noqa: F811
    async def clear():
        conn = await asyncpg.connect(test_dsn)
        await conn.execute("DELETE FROM system_setting WHERE setting_key = 'model_ranking'; TRUNCATE model_artifact")
        await conn.close()
    asyncio.run(clear())
    yield app_account
    asyncio.run(clear())


async def choose(client, conn, value):
    """저장하고 앱이 그 모델들을 읽을 때까지."""
    state = client._transport.app.state
    await set_policy(client, conn, "model_ranking", **value)
    async with asyncio.timeout(5):
        while len(state.models) != len({str(ref) for ref in value.values() if ref}):
            await asyncio.sleep(0.02)


def of_answer(body):
    """요청마다 다른 번호를 뺀 응답."""
    return {k: v for k, v in body.items() if k != "trace_id"}


def test_the_chosen_model_orders_the_answer_but_not_the_search_and_going_back_restores_it(clean_models, monkeypatch):
    open_slot(monkeypatch)

    async def run(client, conn):
        app = client._transport.app
        chosen_ids = []
        real = app.state.engine.retrieve

        async def watched(q, who, *, today):
            found = await real(q, who, today=today)
            chosen_ids.append(([c.chunk_id for c in found.chunks], found.ranked_by, q.ranker is not None))
            return found
        monkeypatch.setattr(app.state.engine, "retrieve", watched)
        search = lambda: client.post(SEARCH, json={"query": "출장비 정산 기준"})
        before, seen = of_answer(await ask(client)), of_answer((await search()).json())
        made = await register(conn, model_text(app.state.cfg.embed_model))
        assert of_answer(await ask(client)) == before  # 등록만으로는 바뀌지 않음
        await choose(client, conn, chosen(made))
        chosen_ids.clear()
        await ask(client)
        assert of_answer((await search()).json()) == seen
        (by_model, version, asked), (by_rule, none, searched) = chosen_ids
        assert version == 1 and asked and (none, searched) == (None, False) and len(by_model) > 1
        await choose(client, conn, chosen())
        chosen_ids.clear()
        assert of_answer(await ask(client)) == before
        rule_order = chosen_ids[0][0]
        assert by_model != rule_order and sorted(by_model) == sorted(rule_order)
    clean_models(run)


def shadowed(kept):
    return [c.get("shadow_ranking") for a in kept["attempts"] for c in a["candidates"]]


async def kept_run(conn, trace_id):
    _, row = await rows(conn, trace_id)
    return json.loads(row["r"])


def counted() -> dict[str, float]:
    return {s.labels["agree"]: s.value for s in metrics.MODEL_SHADOW.collect()[0].samples}


def test_the_shadow_writes_its_scores_and_changes_nothing_else(clean_models, monkeypatch):
    open_slot(monkeypatch)

    async def run(client, conn):
        app = client._transport.app
        rule = await ask(client)
        made = await register(conn, model_text(app.state.cfg.embed_model))
        await choose(client, conn, chosen(shadow=made))
        before = counted()
        body = await ask(client)
        assert of_answer(body) == of_answer(rule)
        kept, plain = await kept_run(conn, body["trace_id"]), await kept_run(conn, rule["trace_id"])
        scores = shadowed(kept)
        candidates = kept["attempts"][-1]["candidates"]
        assert len(scores) > 1 and scores == [-c["rrf"] for c in candidates] and shadowed(plain) == [None] * len(scores)
        assert kept["versions"]["policy"]["model_ranking_shadow"] == 1 and "model_ranking_champion" not in kept["versions"]["policy"]
        assert sum(counted().values()) == sum(before.values()) + 1
        await choose(client, conn, chosen(made, made))
        body = await ask(client)
        kept = await kept_run(conn, body["trace_id"])
        assert shadowed(kept) == sorted(shadowed(kept), reverse=True)  # 쓰는 모델이 세운 차례
        assert {k: v for k, v in kept["versions"]["policy"].items() if k.startswith("model_ranking_")} == {"model_ranking_champion": 1, "model_ranking_shadow": 1}
        # 어느 답변에서 갈렸는지 보는 조회문(보고서의 것)
        split = await conn.fetch(SPLIT_SQL, 5)
        assert {r["trace_id"] for r in split} <= {r["trace_id"] for r in await conn.fetch("SELECT trace_id FROM answer_run")}
    clean_models(run)


def test_the_shadow_follows_how_the_company_keeps_answers(clean_models, monkeypatch):
    open_slot(monkeypatch)

    async def run(client, conn):
        app = client._transport.app
        made = await register(conn, model_text(app.state.cfg.embed_model))
        await choose(client, conn, chosen(shadow=made))
        await set_mode(client, conn, "feedback_only")
        await ask(client)
        await drain()
        assert all(s is not None for s in shadowed(json.loads(await conn.fetchval("SELECT run::text FROM answer_pending"))))
        await set_mode(client, conn, "off")
        before = counted()
        await ask(client)
        await drain()
        assert counted() == before and await conn.fetchval("SELECT count(*) FROM answer_run") == 0
    clean_models(run)


def test_the_app_starts_and_answers_by_the_rule_when_the_table_cannot_be_read(clean_models, monkeypatch, test_dsn):
    """앞 판의 DB 처럼 표를 읽지 못해도: 시작 · 다른 설정 · 답변은 그대로."""
    open_slot(monkeypatch)

    async def prepare(sql):
        conn = await asyncpg.connect(test_dsn)
        made = await register(conn, model_text()) if "REVOKE" in sql else None
        if made:
            await conn.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('model_ranking', $1::jsonb)", json.dumps(chosen(made)))
        await conn.execute(sql)
        await conn.close()
    asyncio.run(prepare("REVOKE SELECT ON model_artifact FROM rag_app"))
    try:
        async def run(client, conn):
            state = client._transport.app.state
            assert [h.reason for h in state.models.values()] == [models.UNREADABLE]
            assert (await ask(client))["result"] == "answered"
            await set_policy(client, conn, "search_tuning", min_ms=300)  # 다른 설정은 계속 따라감
            assert state.settings_snapshot.search_tuning.min_ms == 300
            await conn.execute("DELETE FROM system_setting WHERE setting_key = 'search_tuning'")
        clean_models(run)
    finally:
        asyncio.run(prepare("GRANT SELECT ON model_artifact TO rag_app"))
