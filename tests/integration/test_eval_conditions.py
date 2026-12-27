"""평가의 채널 조건(W3-R1-02B Exp-1 · Exp-3): 벡터만 잴 때의 길과, 접속 주소로 준 훑는 양이 DB 에 닿는지. 실제 색인."""
import asyncio

import eval_retrieval
from integration_common import FakeEmbedder

from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.shared.config import Config
from rag_shared.current_version import today_kst
from rag_shared.policy.document_view import reader
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS


def test_vector_only_is_the_path_of_a_broken_keyword_index(test_dsn):
    case = {"actor_dept": "FIN"}
    who = reader(eval_retrieval.actor(case), DEFAULTS["document_view_permissions"], DEFAULTS["roles"])

    async def go():
        pool, engine = await eval_retrieval.open_engine(Config(database_url=test_dsn + "?hnsw.max_scan_tuples=10000"), embedder=FakeEmbedder())
        try:
            assert await pool.fetchval("SELECT current_setting('hnsw.max_scan_tuples') FROM (SELECT '[1]'::vector) loaded") == "10000"
            found = {}
            for name in ("both", "vector"):
                if name == "vector":
                    engine.keyword = eval_retrieval.NoKeyword()
                for strategy in ("hybrid", "graph_hybrid"):
                    with eval_retrieval.lanes_seen() as lanes:
                        res = await engine.retrieve(RetrievalQuery("출장비 정산 기준", strategy=strategy, gate=Gate.READ, tuning=DEFAULTS["search_tuning"]), who, today=today_kst())
                    found[name, strategy] = (res.status.is_fallback, bool(lanes["keyword"]), bool(lanes["vector"]), bool(res.chunks))
            return found
        finally:
            await pool.close()
    found = asyncio.run(go())
    assert {found["both", s] for s in ("hybrid", "graph_hybrid")} == {(False, True, True, True)}
    assert {found["vector", s] for s in ("hybrid", "graph_hybrid")} == {(True, False, True, True)}
