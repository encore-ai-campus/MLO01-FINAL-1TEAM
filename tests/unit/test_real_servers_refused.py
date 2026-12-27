"""시험이 실제 서버의 포트에 닿지 못하는지(tests/conftest.py)."""
import asyncio
import socket

import asyncpg
import httpx
import pytest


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


def test_other_ports_still_work(refused_connections):
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()):
        assert refused_connections == []
