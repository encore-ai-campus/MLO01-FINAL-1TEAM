"""찾기 채널의 DB 오류를 가르는 표(`failures.index_failure`): 고장만 폴백하고, DB 장애와 우리 잘못은 그대로 올림."""
import asyncio
from datetime import date
from uuid import UUID

import asyncpg
import pytest

from readers import default_reader
from test_engine import HR
from rag_api.knowledge_engine import pg_graph
from rag_api.knowledge_engine.acl import access_filter
from rag_api.knowledge_engine.pg_backend import DocumentStore, PgKeywordIndex, PgVectorIndex
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_shared.errors import DB_UNAVAILABLE
from rag_shared.policy.protection import Gate

BROKEN = ("42P01", "42704", "42883", "58P01", "55000", "XX000", "XX001", "XX002", "53100", "53200", "57014", "54000", "P0001")  # 남은 채널로
DOWN = ("08000", "08003", "08006", "57P01", "57P02", "57P03", "53300")  # 503
OURS = ("42601", "42703", "42P02", "42804", "42501", "22000", "22P02", "25000", "25P02")  # 500
FLT = access_filter(default_reader(HR), ["base"], date(2026, 12, 1), gate=Gate.READ)


class Pool:
    """빌리는 자리에서 오류를 내는 풀."""

    def __init__(self, error):
        self.error = error

    def acquire(self):
        raise self.error

    async def fetch(self, *args):
        raise self.error


READS = {
    "keyword": lambda pool: PgKeywordIndex(pool).search(FLT, "출장비", 5),
    "representative": lambda pool: PgKeywordIndex(pool).representative(FLT, ["D-1"], "출장비"),
    "first_chunk": lambda pool: PgKeywordIndex(pool).representative(FLT, ["D-1"], ""),
    "vector": lambda pool: PgVectorIndex(pool).search(FLT, [0.0], 5),
    "graph": lambda pool: pg_graph.PgGraphStore(pool).step_edges(FLT, ["D-1"], relation_type="precedes", direction="out", limit=5),
    "verify": lambda pool: DocumentStore(pool).verify_assertions(FLT, [UUID(int=1)]),
}


def error(sqlstate: str) -> asyncpg.PostgresError:
    made = asyncpg.PostgresError.new({"C": sqlstate, "M": "x"})
    assert made.sqlstate == sqlstate
    return made


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("sqlstate", (*BROKEN, *DOWN, *OURS))
def test_only_a_broken_index_becomes_a_fallback(read, sqlstate):
    raised = error(sqlstate)
    with pytest.raises(IndexUnavailable if sqlstate in BROKEN else type(raised)) as caught:
        asyncio.run(READS[read](Pool(raised)))
    assert (caught.value.__cause__ if sqlstate in BROKEN else caught.value) is raised
    assert isinstance(raised, DB_UNAVAILABLE) is (sqlstate in DOWN)


@pytest.mark.parametrize("raised", [OSError("x"), TimeoutError(), RuntimeError("x")])
def test_other_errors_pass_through(raised):
    with pytest.raises(type(raised)):
        asyncio.run(READS["keyword"](Pool(raised)))
