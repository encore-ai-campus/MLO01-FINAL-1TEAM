"""사전 잠금을 rag_shared 로 옮김(9경로 계획 v0.2 0.3 절): 같은 잠금 키 · 같은 문장, 옛 자리는 다시 내보냄."""
import asyncio

from rag_pipeline import index_dictionary
from rag_shared import dictionary_lock


class Conn:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))


def test_pipeline_reexports_the_shared_lock():
    assert index_dictionary.lock_dictionary is dictionary_lock.lock_dictionary
    assert index_dictionary.DICTIONARY_LOCK == dictionary_lock.DICTIONARY_LOCK == "pack-index-dictionary"


def test_shared_and_exclusive_statements():
    conn = Conn()
    asyncio.run(dictionary_lock.lock_dictionary(conn))
    asyncio.run(dictionary_lock.lock_dictionary(conn, shared=False))
    assert conn.calls == [
        ("SELECT pg_advisory_xact_lock_shared(1, hashtext($1))", ("pack-index-dictionary",)),
        ("SELECT pg_advisory_xact_lock(1, hashtext($1))", ("pack-index-dictionary",)),
    ]
