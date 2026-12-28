"""질문의 개인정보(설정 `input_pii_policy.questions`): 네 길(문서 검색 · 이전 자료 검색 · AI 답변 · MCP)과 앞 대화가 모두 같은 값을 따르고, 떠 있는 앱이 바꾼 값을 다음 요청부터 씀.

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
from integration_common import apply_increment
from mcp_fixture import FIN, QA_TOOL, TOOL, authenticate
from test_mcp_search import app_settings, auth_headers, grant_reads, sdk, serve, set_identity, success  # noqa: F401 (고정물)

from rag_api import main
from rag_api.audit.later import drain
from rag_api.qa import service
from rag_api.qa.evidence import Judged
from rag_api.settings.snapshot import refresh_app_snapshot
from rag_shared.llm import LLMClient

SEARCH, ARCHIVE, QA = "/api/v1/search/documents", "/api/v1/search/archive", "/api/v1/qa/answers"
RRN, PHONE = "900101-1234567", "010-1234-5678"
QUESTION = f"출장비 정산 기준을 알려 주세요 {RRN} {PHONE}"
HIDDEN = "출장비 정산 기준을 알려 주세요 [주민번호] [연락처]"
OLD_RRN, OLD_PHONE = "850505-2345678", "010-8765-4321"  # 앞 대화에만 있는 번호
HISTORY = [{"role": "user", "content": f"출장비 규정이 있나요? {OLD_RRN}"}, {"role": "user", "content": f"영수증도 내나요? {OLD_PHONE}"}]
NUMBERS = (RRN, PHONE, OLD_RRN, OLD_PHONE)
TABLES_SQL = "SELECT oid::regclass::text FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
STORE_SQL = ("INSERT INTO system_setting (setting_key, setting_value) VALUES ('input_pii_policy', $1::jsonb)"
             " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1")


async def tables_holding(conn, text: str) -> list[str]:
    names = [r[0] for r in await conn.fetch(TABLES_SQL)]
    return [name for name in names if await conn.fetchval(f"SELECT EXISTS (SELECT FROM {name} AS t WHERE t::text LIKE '%' || $1 || '%')", text)]


def test_every_way_in_follows_the_setting_without_a_restart(test_dsn, app_settings, monkeypatch, caplog):  # noqa: F811
    for name, value in {"LLM_BASE_URL": "http://provider.invalid/v1", "LLM_MODEL": "synthetic", "LLM_TRANSFER_POLICY_FILE": ""}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 6))
    monkeypatch.setattr(service, "judge", lambda *args: Judged(False, 10))  # 근거가 충분한지는 다른 시험이 봄. 여기서는 LLM 까지 가야 함
    embed, _ = app_settings
    embedded, prompts, archived, rewritten, real = [], [], [], [], embed.embed_query
    monkeypatch.setattr(embed, "embed_query", lambda text: embedded.append(text) or real(text))

    async def provider(request):
        prompt = json.loads(request.content)["messages"][1]["content"]
        prompts.append(prompt)
        ids = SENT_CHUNK.findall(prompt)
        answer = ({"status": "answered", "answer": [{"text": "합성 답변입니다.", "citations": ids[:1]}]} if ids
                  else {"standalone_query": rewritten[-1], "is_followup": True})
        return httpx.Response(200, json={"id": "m", "object": "chat.completion", "created": 0, "model": "synthetic", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": json.dumps(answer)}, "finish_reason": "stop"}]})
    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve: LLMClient(cfg, approve=approve, transport=httpx.MockTransport(provider)))

    async def run():
        parsed = urlsplit(test_dsn)
        monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@127.0.0.1:{parsed.port}").geturl())
        async with asyncpg.create_pool(test_dsn) as owner:
            await grant_reads(owner)
            async with owner.acquire() as conn:
                await apply_increment(conn, "20261231_10_company_words")
            await owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, status) VALUES ($1, 'mcp-fin', 'mcp', 'FIN', 'active') ON CONFLICT DO NOTHING", FIN)
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate)
            app.state.llm_approval = lambda transfer: True
            async with serve(app) as url, sdk(url) as (client, mcp_http, _), httpx.AsyncClient(base_url=url, trust_env=False, headers=auth_headers("fin")) as rest:
                look = app.state.archive.search

                async def archive(body, *args, **kwargs):
                    archived.append(body.query)
                    return await look(body, *args, **kwargs)
                monkeypatch.setattr(app.state.archive, "search", archive)
                set_identity(mcp_http, "fin")

                async def ask_everywhere(asked: str) -> dict:
                    """네 길로 같은 질문을 보냄. `asked` 는 찾고 답하는 데 쓰여야 할 글."""
                    for seen in (embedded, prompts, archived):
                        seen.clear()
                    rewritten.append(asked)
                    sent = {
                        "검색": (await rest.post(SEARCH, json={"query": QUESTION})).raise_for_status().json(),
                        "이전 자료": (await rest.post(ARCHIVE, json={"query": QUESTION})).raise_for_status().json(),
                        "답변": (await rest.post(QA, json={"question": QUESTION})).raise_for_status().json(),
                        "이어 묻기": (await rest.post(QA, json={"question": QUESTION, "history": HISTORY})).raise_for_status().json(),
                        "MCP 검색": success(await client.call_tool(TOOL, {"query": QUESTION})),
                        "MCP 답변": success(await client.call_tool(QA_TOOL, {"question": QUESTION})),
                    }
                    await drain()
                    assert archived == [asked] and set(embedded) == {asked} and len(embedded) == 5
                    assert {name: answer["result"] for name, answer in sent.items() if "result" in answer} == dict.fromkeys(("답변", "이어 묻기", "MCP 답변"), "answered")
                    assert sent["검색"]["documents"] and [d["doc_id"] for d in sent["검색"]["documents"]] == [d["doc_id"] for d in sent["MCP 검색"]["documents"]]
                    assert len(prompts) == 4 and all(asked.removeprefix("출장비 정산 기준을 알려 주세요 ") in prompt for prompt in prompts)
                    return sent

                async def save(value: dict) -> None:
                    await owner.execute(STORE_SQL, json.dumps(value))
                    async with owner.acquire() as conn:
                        assert await refresh_app_snapshot(app, conn)

                plain = await ask_everywhere(QUESTION)  # 저장한 적 없음: 쓰인 그대로
                assert sum(OLD_RRN in p and OLD_PHONE in p for p in prompts) == 2  # 앞 대화도 그대로: 다시 쓰기와 답변
                kept = {number: await tables_holding(owner, number) for number in NUMBERS}
                await save({"questions": "mask"})
                hidden = await ask_everywhere(HIDDEN)
                assert sum("영수증도 내나요? [연락처]" in p for p in prompts) == 2 and not any("출장비 규정이 있나요?" in p for p in prompts)  # 막을 종류가 든 앞 대화는 뺌
                for number in NUMBERS:
                    assert not any(number in text for text in (*embedded, *prompts, json.dumps(hidden, ensure_ascii=False)))
                    assert kept[number] == await tables_holding(owner, number) == []  # 어느 값이든 질문은 DB 에 남지 않음
                assert "auth_audit_log" in " ".join(await tables_holding(owner, hidden["답변"]["trace_id"]))  # 답변은 기록됨: 표를 찾는 방법이 듣는지
                await save({})
                again = await ask_everywhere(QUESTION)
            return [{answer["trace_id"] for answer in sent.values()} for sent in (plain, hidden, again)]
    with caplog.at_level(logging.DEBUG):
        _, traces, _ = asyncio.run(run())
    said = [r for r in caplog.records if getattr(r, "event", None) == "question.pii_hidden"]
    assert {r.trace_id for r in said} == traces and {r.getMessage() for r in said} == {"질문의 개인정보를 가림: kinds=resident_registration_number,phone_number"}
    ours = [r for r in caplog.records if not r.name.startswith("mcp.client")]  # 시험 안의 MCP 클라이언트는 자기가 보낸 요청을 적음
    assert [r.name for r in ours for number in NUMBERS if number in f"{r.getMessage()} {r.__dict__}"] == []
