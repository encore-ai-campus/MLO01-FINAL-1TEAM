"""저장한 요청 한도가 떠 있는 APP 의 MCP 에도 다음 요청부터 적용되는지(REST 는 test_api_request_limits)."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp_fixture import QA_TOOL, URL, authenticate, wire
from test_api_request_limits import QUESTION_LIMITS, Setting, running


def test_mcp_follows_the_same_saved_limits(monkeypatch):
    async def run():
        async with running(monkeypatch, mcp_auth_resolver=authenticate) as (_, app, client, _):
            limits = Setting(client, "request_limits")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                                         base_url="http://127.0.0.1:9000") as mcp:
                async def ask(length, padding=0):
                    body, headers = wire(tool=QA_TOOL, token="fin", arguments={"question": "가" * length})
                    r = await mcp.post(URL, content=json.dumps(body).encode() + b" " * padding, headers=headers)
                    return r.status_code, r.json()["result"]["isError"] if r.status_code == 200 else None
                assert await ask(600) == (200, True)
                assert await ask(10, padding=20_000) == (200, False)
                await limits.put(**dict.fromkeys(QUESTION_LIMITS, 1000), max_body_bytes=16_384)
                assert await ask(600) == (200, False)
                assert await ask(10, padding=20_000) == (413, None)

    asyncio.run(run())
