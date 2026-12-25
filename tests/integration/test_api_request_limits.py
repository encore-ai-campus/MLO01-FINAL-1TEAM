"""요청 한도 · 답변 설정을 재시작 없이 바꾸기: 실제 PG · rag_app · rag_pipeline 으로 떠 있는 APP · PIPE 에 `PUT` 한 뒤 다음 요청."""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import pytest
from test_api_policy_settings import POLICIES_URL, _memory_store, _policy_audits, _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import SYNC_TOKEN, _base_app_env, _base_pipe_env, _seed_base

from rag_api import main as api_main
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_pipeline import main as pipe_main
from rag_shared.policy_settings import DEFAULTS

QA, SEARCH, UPLOAD = "/api/v1/qa/answers", "/api/v1/search/documents", "/admin/v1/ingestion/uploads"
RAW = {key: DEFAULTS[key].model_dump(mode="json") for key in ("request_limits", "qa_history")}
ADMIN = {"x-actor": "admin"}
FOUR_QUESTIONS = ("qa_question_max_chars", "qa_previous_query_max_chars", "qa_history_item_max_chars")


@asynccontextmanager
async def running(monkeypatch, **app_options):
    """떠 있는 APP · PIPE 하나씩(주기 갱신은 길게: 저장이 바로 반영되는지 보기 위함)."""
    async with isolated_db() as db:
        await _seed_base(db.owner)
        for k, v in _base_app_env(db.dsn("rag_app"), {"SETTINGS_REFRESH_S": "60"}).items():
            monkeypatch.setenv(k, v)
        app = api_main.create_app(auth_resolver=_resolver(), **app_options)
        async with app.router.lifespan_context(app), http(app) as client:
            for k, v in _base_pipe_env(db.dsn("rag_pipeline"), {"SETTINGS_REFRESH_S": "60"}).items():
                monkeypatch.setenv(k, v)
            pipe = pipe_main.create_app(auth_resolver=_resolver())
            with patch.object(pipe_main, "build_original_store", side_effect=_memory_store):
                async with pipe.router.lifespan_context(pipe), http(pipe) as uploads, httpx.AsyncClient(
                        base_url="https://pipe.internal", transport=httpx.ASGITransport(app=pipe)) as internal:
                    app.state.pipe_sync_client = PipeSyncClient(internal, token=SYNC_TOKEN, timeout_s=1.0)
                    yield db.owner, app, client, uploads


class Setting:
    """한 키를 `PUT` 으로 저장(판은 이어 감)."""

    def __init__(self, client, key):
        self.client, self.key, self.version = client, key, 0

    async def put(self, status=200, value=None, **changes):
        r = await self.client.put(f"{POLICIES_URL}/{self.key}", headers=ADMIN, json={
            "version": self.version, "value": RAW[self.key] | changes if value is None else value, "reason": "한도 변경"})
        assert r.status_code == status, r.text
        if status == 200:
            self.version = r.json()["version"]
        return r.json()


def test_question_length_changes_on_the_running_app_and_the_next_question_carries_it(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, _, client, _):
            limits = Setting(client, "request_limits")
            ask = lambda **body: client.post(QA, headers=ADMIN, json=body)
            long = "가" * 600
            assert (await ask(question=long)).status_code == 422
            saved = await limits.put(**dict.fromkeys(FOUR_QUESTIONS, 1000))
            assert saved["sync_details"] == {"app": "synced", "pipe": "synced"}
            assert (await ask(question=long)).status_code == 200
            for carried in ({"previous_query": long}, {"history": [{"role": "user", "content": long}]}):
                assert (await ask(question="그럼 예외는?", **carried)).status_code == 200
            assert (await ask(question="가" * 1001)).status_code == 422
            shown = (await client.get("/api/v1/ui/context")).json()["request_limits"]
            assert shown["qa_question_max_chars"] == 1000

            await limits.put(qa_question_max_chars=300, ojt_question_max_chars=300)
            refused = await ask(question="가" * 400)
            assert (refused.status_code, refused.json()["error"]["message"]) == (
                422, "body.question: String should have at most 300 characters")
            assert (await ask(question="가" * 300)).status_code == 200
            audits = await _policy_audits(owner)  # 한도를 바꾼 일마다 이벤트 로그 한 줄, 바꾸기 전 · 뒤 값
            assert [(a["key"], a["before"]["qa_question_max_chars"], a["after"]["qa_question_max_chars"]) for a in audits] == [
                ("request_limits", 500, 1000), ("request_limits", 1000, 300)]

    asyncio.run(run())


def test_body_and_upload_size_change_on_both_running_apps(monkeypatch):
    async def run():
        async with running(monkeypatch) as (_, _, client, uploads):
            limits = Setting(client, "request_limits")

            async def upload(size):
                r = await uploads.post(UPLOAD, headers=ADMIN, data={"mode": "new"}, files={"file": ("wrong.txt", b"x" * size)})
                return r.status_code

            async def search(size):
                r = await client.post(SEARCH, headers=ADMIN | {"content-type": "application/json"}, content=b'{"query": ""}' + b" " * size)
                return r.status_code
            assert (await upload(30_000), await upload(3_000_000), await search(20_000)) == (422, 413, 422)
            await limits.put(upload_max_bytes=20_000, max_body_bytes=16_384)
            assert (await upload(10_000), await upload(30_000), await search(10_000), await search(20_000)) == (422, 413, 422, 413)
            await limits.put(upload_max_bytes=4_000_000)
            assert (await upload(3_000_000), await search(20_000)) == (422, 422)

    asyncio.run(run())


def test_wrong_limits_are_refused_by_the_api_before_the_db(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, app, client, _):
            limits, history = Setting(client, "request_limits"), Setting(client, "qa_history")
            missing = {k: v for k, v in RAW["request_limits"].items() if k != "qa_question_max_chars"}
            for value, field in ((missing, "value.qa_question_max_chars"), (RAW["request_limits"] | {"typo": 1}, "value.typo"),
                                 (RAW["request_limits"] | {"qa_question_max_chars": 0}, "value.qa_question_max_chars"),
                                 (RAW["request_limits"] | {"qa_question_max_chars": "500"}, "value.qa_question_max_chars"),
                                 (RAW["request_limits"] | {"concept_term_max_chars": 129}, "value.concept_term_max_chars"),
                                 (RAW["request_limits"] | {"search_limit_default": 31}, "value")):
                assert (await limits.put(422, value))["error"]["field"] == field
            alone = await limits.put(422, qa_question_max_chars=1000)
            assert "qa_question_max_chars must not exceed qa_previous_query_max_chars" in alone["error"]["message"]
            await history.put(422, rewrite_mode="sometimes")
            assert not await owner.fetchval("SELECT count(*) FROM system_setting WHERE setting_key IN ('request_limits', 'qa_history')")
            assert await _policy_audits(owner) == [] and app.state.settings_snapshot.request_limits == DEFAULTS["request_limits"]

    asyncio.run(run())


def test_answer_settings_change_on_the_running_app(monkeypatch):
    """대화 이력 설정 셋이 저장 바로 다음 답변부터 쓰임(답변 본체가 받는 값)."""
    from rag_api.qa import service
    real, seen = service.answer, []

    async def answer(*args, history_policy, **kwargs):
        seen.append(history_policy.model_dump())
        return await real(*args, history_policy=history_policy, **kwargs)

    async def run():
        async with running(monkeypatch) as (_, _, client, _):
            monkeypatch.setattr(service, "answer", answer)
            changed = {"prompt_turns": 0, "include_assistant": False, "rewrite_mode": "off"}
            body = {"question": "정산 기한은?", "history": [{"role": "user", "content": "법인카드"}]}
            assert (await client.post(QA, headers=ADMIN, json=body)).status_code == 200
            saved = await Setting(client, "qa_history").put(**changed)
            assert saved["sync_details"] == {"app": "synced", "pipe": None}  # APP 만 읽는 키
            assert (await client.post(QA, headers=ADMIN, json=body)).status_code == 200
            assert seen == [RAW["qa_history"], changed]

    asyncio.run(run())


def test_mcp_follows_the_same_saved_limits(monkeypatch):
    pytest.importorskip("mcp")
    from mcp_fixture import QA_TOOL, URL, authenticate, wire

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
                await limits.put(**dict.fromkeys(FOUR_QUESTIONS, 1000), max_body_bytes=16_384)
                assert await ask(600) == (200, False)
                assert await ask(10, padding=20_000) == (413, None)

    asyncio.run(run())
