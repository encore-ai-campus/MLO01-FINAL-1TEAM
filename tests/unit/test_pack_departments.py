"""부서 대응표 읽기와 AGE 설정(설치 명령의 환경 값)."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from rag_pipeline import pack_store
from rag_pipeline.age_sync import AgeGraphSync
from rag_pipeline.graph_sync import PgGraphSync
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_departments import parse_map
from rag_pipeline.pack_store import _graph_sync_from_env


def test_the_map_is_a_json_object_of_codes():
    assert parse_map("") == {} and parse_map('{"ENG": "DEV", "CX": "CS"}') == {"ENG": "DEV", "CX": "CS"}


@pytest.mark.parametrize("raw", ["ENG=DEV", "[]", '{"ENG": 1}', '{"ENG": ""}', '{"ENG": " DEV"}', '{"ENG": "ALL_EMP"}', '{"PUBLIC": "ENG"}', '{"ENG": "' + "X" * 33 + '"}'])
def test_a_map_that_is_not_one_is_refused(raw):
    with pytest.raises(InstallError, match="RAG_PACK_DEPT_MAP"):
        parse_map(raw)


class NoAge:
    async def fetchval(self, *_):
        return False


def test_the_graph_backend_follows_the_worker_settings(monkeypatch):
    monkeypatch.delenv("GRAPH_BACKEND", raising=False)
    assert isinstance(asyncio.run(_graph_sync_from_env(None)), PgGraphSync)
    for backend, message in (("neo4j", "GRAPH_BACKEND"), ("age", "Apache AGE")):
        monkeypatch.setenv("GRAPH_BACKEND", backend)
        with pytest.raises(InstallError, match=message):
            asyncio.run(_graph_sync_from_env(NoAge()))
    monkeypatch.setenv("AGE_GRAPH_NAME", "company_graph")
    monkeypatch.setattr(pack_store, "verify_age_ready", ready := AsyncMock())
    sync = asyncio.run(_graph_sync_from_env(None))
    assert isinstance(sync, AgeGraphSync) and sync.graph_name == "company_graph"
    ready.assert_awaited_once_with(None, "company_graph")
