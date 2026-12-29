"""시험이 실제 서버의 포트와 이 컴퓨터 밖에 닿지 못하는지(tests/conftest.py)."""
import asyncio
import socket

import asyncpg
import httpx
import pytest

from rag_pipeline.config import Config
from rag_pipeline.server_check import briefly, store_probe
from rag_pipeline.storage import build_original_store
from rag_shared.server_state import ServerState


def _httpx():
    try:
        httpx.get("http://127.0.0.1:11434/v1", trust_env=False)
    except Exception:  # 앱이 하듯 삼켜도 지나가지 못함
        pass


def _connect_ex():
    with socket.socket() as s:
        s.connect_ex(("127.0.0.1", 5432))


@pytest.mark.parametrize("call", [
    _httpx, _connect_ex,
    lambda: asyncio.run(asyncpg.connect("postgresql://nobody@127.0.0.1:5432/none")),
    lambda: asyncio.run(asyncpg.connect("postgresql://nobody@/none?host=/nowhere")),  # 유닉스 소켓
], ids=["httpx", "connect_ex", "asyncpg", "asyncpg-unix"])
def test_a_real_server_port_is_refused_and_says_which_test_called(refused_connections, call):
    with pytest.raises(pytest.fail.Exception, match="실제 서버"):
        call()
    assert refused_connections and all("test_real_servers_refused.py" in line for line in refused_connections)
    refused_connections.clear()


def _store_check():
    """저장소를 가짜로 바꾸지 않은 채 상태를 묻는 연결을 만든 시험. 주소를 안 적으면 AWS 의 S3."""
    env = {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": "us-east-1"}
    with pytest.MonkeyPatch.context() as patched:
        for name, value in env.items():
            patched.setenv(name, value)
        store = build_original_store(briefly(Config("x", "raw")), max_attempts=1)
        asyncio.run(ServerState("original_store", [store_probe(store)]).confirm())


def _outside():
    with socket.socket() as s:
        s.settimeout(0.1)
        s.connect_ex(("192.0.2.1", 443))


@pytest.mark.parametrize("call", [_store_check, _outside], ids=["s3", "connect_ex"])
def test_an_address_outside_this_machine_fails_the_test(refused_connections, call):
    with pytest.raises(pytest.fail.Exception, match="밖의 주소"):
        call()
    assert refused_connections
    refused_connections.clear()


def test_other_ports_still_work(refused_connections):
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()):
        assert refused_connections == []
