"""이번 질문의 개인정보: 네 길(문서 검색 · 이전 자료 검색 · AI 답변 · MCP) 모두에서 가린 글만 임베딩 · LLM · DB · 로그로 감.

실제 앱 · `rag_app` · 실제 MCP 클라이언트. LLM 과 임베딩은 받은 글을 적어 두는 가짜이고, 번호는 모두 지어낸 것.
"""
import asyncio
import json
import logging
from datetime import date
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

pytest.importorskip("mcp")

from fakes import SENT_CHUNK
from mcp_fixture import FIN, QA_TOOL, TOOL, authenticate
from test_mcp_search import app_settings, auth_headers, grant_reads, sdk, serve, set_identity, success  # noqa: F401 (고정물)

from rag_api import main
from rag_api.audit.later import drain
from rag_api.qa import service
from rag_api.qa.evidence import Judged
from rag_shared.llm import LLMClient

SEARCH, ARCHIVE, QA = "/api/v1/search/documents", "/api/v1/search/archive", "/api/v1/qa/answers"
RRN, PHONE = "900101-1234567", "010-1234-5678"
QUESTION = f"출장비 정산 기준을 알려 주세요 {RRN} {PHONE}"
HIDDEN = "출장비 정산 기준을 알려 주세요 [주민번호] [연락처]"
TABLES_SQL = "SELECT oid::regclass::text FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"


async def tables_holding(conn, text: str) -> list[str]:
    names = [r[0] for r in await conn.fetch(TABLES_SQL)]
    return [name for name in names if await conn.fetchval(f"SELECT EXISTS (SELECT FROM {name} AS t WHERE t::text LIKE '%' || $1 || '%')", text)]


def test_no_way_in_lets_the_number_out(test_dsn, app_settings, monkeypatch, caplog):  # noqa: F811
    for name, value in {"LLM_BASE_URL": "http://provider.invalid/v1", "LLM_MODEL": "synthetic", "LLM_TRANSFER_POLICY_FILE": ""}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 6))
    monkeypatch.setattr(service, "judge", lambda *args: Judged(False, 10))  # 근거가 충분한지는 다른 시험이 봄. 여기서는 LLM 까지 가야 함
    embed, _ = app_settings
    embedded, prompts, real = [], [], embed.embed_query
    monkeypatch.setattr(embed, "embed_query", lambda text: embedded.append(text) or real(text))

    async def provider(request):
        prompt = json.loads(request.content)["messages"][1]["content"]
        prompts.append(prompt)
        ids = SENT_CHUNK.findall(prompt)
        answer = ({"status": "answered", "answer": [{"text": "합성 답변입니다.", "citations": ids[:1]}]} if ids
                  else {"standalone_query": HIDDEN, "is_followup": True})
        return httpx.Response(200, json={"id": "m", "object": "chat.completion", "created": 0, "model": "synthetic", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": json.dumps(answer)}, "finish_reason": "stop"}]})
    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve: LLMClient(cfg, approve=approve, transport=httpx.MockTransport(provider)))

    async def run():
        parsed = urlsplit(test_dsn)
        monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@127.0.0.1:{parsed.port}").geturl())
        async with asyncpg.create_pool(test_dsn) as owner:
            await grant_reads(owner)
            await owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, status) VALUES ($1, 'mcp-fin', 'mcp', 'FIN', 'active') ON CONFLICT DO NOTHING", FIN)
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate)
            app.state.llm_approval = lambda transfer: True
            async with serve(app) as url, sdk(url) as (client, mcp_http, _), httpx.AsyncClient(base_url=url, trust_env=False, headers=auth_headers("fin")) as rest:
                archived = []
                look = app.state.archive.search

                async def archive(body, *args, **kwargs):
                    archived.append(body.query)
                    return await look(body, *args, **kwargs)
                monkeypatch.setattr(app.state.archive, "search", archive)
                set_identity(mcp_http, "fin")
                history = [{"role": "user", "content": "출장비 규정이 있나요?"}]
                sent = {
                    "검색": (await rest.post(SEARCH, json={"query": QUESTION})).raise_for_status().json(),
                    "이전 자료": (await rest.post(ARCHIVE, json={"query": QUESTION})).raise_for_status().json(),
                    "답변": (await rest.post(QA, json={"question": QUESTION})).raise_for_status().json(),
                    "이어 묻기": (await rest.post(QA, json={"question": QUESTION, "history": history})).raise_for_status().json(),
                    "MCP 검색": success(await client.call_tool(TOOL, {"query": QUESTION})),
                    "MCP 답변": success(await client.call_tool(QA_TOOL, {"question": QUESTION})),
                }
                hidden = (await rest.post(SEARCH, json={"query": HIDDEN})).json()
                await drain()
            assert archived == [HIDDEN]
            assert {name: answer["result"] for name, answer in sent.items() if "result" in answer} == dict.fromkeys(("답변", "이어 묻기", "MCP 답변"), "answered")
            assert [d["doc_id"] for d in sent["검색"]["documents"]] == [d["doc_id"] for d in hidden["documents"]] == [d["doc_id"] for d in sent["MCP 검색"]["documents"]] != []
            assert set(embedded) == {HIDDEN} and len(embedded) == 6
            assert len(prompts) == 4 and all("[주민번호] [연락처]" in prompt for prompt in prompts)
            for number in (RRN, PHONE):
                assert not any(number in text for text in (*embedded, *prompts, json.dumps(sent, ensure_ascii=False)))
                assert await tables_holding(owner, number) == []
            assert "auth_audit_log" in " ".join(await tables_holding(owner, sent["답변"]["trace_id"]))  # 답변은 기록됨: 표를 찾는 방법이 듣는지
            return {answer["trace_id"] for answer in sent.values()}
    with caplog.at_level(logging.DEBUG):
        traces = asyncio.run(run())
    said = [r for r in caplog.records if getattr(r, "event", None) == "question.pii_hidden"]
    assert {r.trace_id for r in said} == traces and {r.getMessage() for r in said} == {"질문의 개인정보를 가림: kinds=resident_registration_number,phone_number"}
    assert not [r for r in caplog.records for number in (RRN, PHONE) if number in f"{r.getMessage()} {r.__dict__}"]
