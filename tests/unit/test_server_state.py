"""기대는 서버의 상태: 뒤에서 묻는 법과, 그 상태를 읽는 자리. 실제 DB · 저장소로는 통합 시험 `test_health_db.py` · `test_server_outage.py`."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import asyncpg
import httpx
import openai
import pydantic
import pytest
from asgi_client import request
from engine_server import ask_now, engines, until, watched
from reading_server import reading_server

from rag_api import main as api_main
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_api.shared.config import Config
from rag_pipeline import main as pipe_main
from rag_pipeline.auth import ask_app
from rag_pipeline.config import Config as PipeConfig
from rag_shared import metrics, server_state
from rag_shared.database_gate import DatabaseCheck
from rag_shared.engine_health import EMBEDDING, LLM, TEXT_READING, Engines
from rag_shared.llm import LLMClient, LLMFailed
from rag_shared.server_state import InThread, Probe, ServerState, ServerStates
from rag_shared.text_reading import ReadFailed
from rag_shared.text_reading.client import text_reader
from rag_shared.text_reading.settings import TextReadingSettings


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(server_state, "EVERY_S", 0.03)
    monkeypatch.setattr(server_state, "LIMIT_S", 0.15)


def events(caplog) -> list[tuple[str, str]]:
    return [(r.event, r.code) for r in caplog.records if getattr(r, "event", "").startswith(("dependency.", "startup.dependency"))]


def state_of(*alive: bool) -> ServerState:
    state = ServerState("x", [Probe(None) for _ in alive])
    state.alive = all(alive)
    return state


class Answers:
    """정한 차례대로 답하거나 실패함."""
    def __init__(self, *results):
        self.results, self.asked = list(results), 0

    async def __call__(self):
        self.asked += 1
        if self.results and (error := self.results.pop(0)):
            raise error


# --- 묻기 --------------------------------------------------------------------------------------------------------
def test_one_miss_is_not_a_death_and_a_change_is_told_once(caplog):
    caplog.set_level("INFO")
    down = ConnectionRefusedError("10.0.0.7:5432 rag_app")

    async def go():
        ask = Answers(down, None, down, down, down, down)
        states = ServerStates()
        states.add("db", Probe(ask))
        probe = states["db"].probes[0]
        await probe.look()
        assert states.alive("db") and ask.asked == 2  # 한 번 놓치고 바로 다시 물어 답을 받음
        for _ in range(2):
            await probe.look()
            assert not states.alive("db")
        await probe.look()
        assert states.alive("db") and ask.asked == 7
    asyncio.run(go())
    assert events(caplog) == [("startup.dependency", "db"), ("dependency.down", "db"), ("dependency.up", "db")]
    assert "10.0.0.7" not in caplog.text and "ConnectionRefusedError" in caplog.text
    assert metrics.DEPENDENCY_UP.labels("db")._value.get() == 1


def test_asking_goes_on_after_any_error_and_stops_when_cancelled():
    async def go():
        ask = Answers(*[ValueError("뜻밖")] * 6)
        states = ServerStates()
        states.add("db", Probe(ask))
        async with watched(states):
            await until(lambda: not states.alive("db"))
            await until(lambda: states.alive("db"))
        asked = ask.asked
        await asyncio.sleep(0.1)
        assert ask.asked == asked
    asyncio.run(go())


def test_a_failed_request_makes_it_ask_at_once(monkeypatch):
    monkeypatch.setattr(server_state, "EVERY_S", 60)

    async def go():
        ask = Answers(None, OSError(), OSError())
        states = ServerStates()
        states.add("llm", Probe(ask))
        async with watched(states):
            await until(lambda: ask.asked == 1)
            states.suspect("llm")
            states.suspect("모르는 서버")
            await until(lambda: not states.alive("llm"), 1)
    asyncio.run(go())


def test_a_thread_that_does_not_come_back_is_the_only_one():
    """기다리기를 그만두어도 스레드는 남음. 답 없는 저장소에 5초마다 새 스레드를 쓰면 바닥남."""
    go_on, running, most = threading.Event(), [], []

    def call():
        running.append(1)
        most.append(len(running))
        go_on.wait(10)
        running.pop()

    async def go():
        states = ServerStates()
        states.add("store", Probe(InThread(call)))
        async with watched(states):
            await until(lambda: not states.alive("store"))
            await asyncio.sleep(0.5)
            assert most == [1]
            go_on.set()
            await until(lambda: states.alive("store"))
        assert max(most) == 1 and len(most) > 1
    asyncio.run(go())


def test_a_store_is_not_dead_because_the_other_threads_are_busy():
    """큰 업로드들이 공용 스레드를 다 써도."""
    async def go():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        busy = asyncio.create_task(asyncio.to_thread(time.sleep, 0.6))
        assert await ask_now(ServerState("store", [Probe(InThread(lambda: None))]))
        await busy
    asyncio.run(go())


def test_the_starting_line_waits_for_every_address(caplog):
    caplog.set_level("INFO")

    async def go():
        state = ServerState("text_reading", [Probe(Answers()), Probe(Answers(*[OSError()] * 2))])
        await state.probes[0].look()
        assert events(caplog) == []
        await state.probes[1].look()
    asyncio.run(go())
    assert [r.getMessage() for r in caplog.records if getattr(r, "event", "") == "startup.dependency"] == ["서버 상태 확인을 시작함: text_reading 살아 있음=False"]


def test_the_loop_stays_free_while_a_thread_waits():
    async def go():
        states = ServerStates()
        states.add("store", Probe(InThread(lambda: time.sleep(0.4))))
        async with watched(states):
            slowest = 0.0
            for _ in range(40):
                started = time.monotonic()
                await asyncio.sleep(0.01)
                slowest = max(slowest, time.monotonic() - started)
        assert slowest < 0.15
    asyncio.run(go())


class Connection:
    def __init__(self):
        self.broken, self.ended, self.listener = False, False, None

    def add_termination_listener(self, listener):
        self.listener = listener

    async def fetchval(self, sql):
        if self.broken:
            raise asyncpg.InterfaceError("connection is closed")

    def terminate(self):
        self.ended = True
        self.listener(self)  # asyncpg 는 우리가 닫을 때도 부름


def test_a_broken_connection_is_replaced_and_is_not_a_death(caplog, monkeypatch):
    made = []

    async def connect(*args, **kw):
        made.append(Connection())
        return made[-1]
    monkeypatch.setattr(asyncpg, "connect", connect)

    async def go():
        ask = DatabaseCheck("x", {})
        states = ServerStates()
        states.add("db", ask.probe)
        probe = states["db"].probes[0]
        for _ in range(3):
            await probe.look()
        assert len(made) == 1  # 붙어 있는 것을 이어 씀
        made[0].broken = True
        await probe.look()
        assert states.alive("db") and len(made) == 2 and made[0].ended
        await ask.close()
        assert made[1].ended
    asyncio.run(go())
    assert "dependency.down" not in {name for name, _ in events(caplog)}


def test_a_connection_ended_by_the_other_side_is_asked_about_at_once_and_our_own_closing_is_not(monkeypatch):
    monkeypatch.setattr(server_state, "EVERY_S", 60)
    made = []

    async def connect(*args, **kw):
        if made and made[0].broken:
            raise ConnectionRefusedError
        made.append(Connection())
        return made[-1]
    monkeypatch.setattr(asyncpg, "connect", connect)

    async def go():
        ask = DatabaseCheck("x", {})
        states = ServerStates()
        states.add("db", ask.probe)
        async with watched(states):
            await until(lambda: ask._conn)
            made[0].broken = True
            made[0].listener(made[0])
            await until(lambda: not states.alive("db"), 1)
        await ask.probe.look()
        made[0].broken = False
        await ask.probe.look()
        ask.probe._hurry.clear()
        await ask.close()
        assert made[-1].ended and not ask.probe._hurry.is_set()
    asyncio.run(go())


@pytest.mark.parametrize("error, alive", [(asyncpg.TooManyConnectionsError("sorry"), True), (asyncpg.CannotConnectNowError("starting"), False),
                                          (ConnectionRefusedError(), False)])
def test_a_full_database_has_answered_and_a_starting_one_has_not(error, alive, monkeypatch):
    async def connect(*args, **kw):
        raise error
    monkeypatch.setattr(asyncpg, "connect", connect)

    async def go():
        state = ServerState("db", [DatabaseCheck("x", {}).probe])
        assert await ask_now(state) is alive
    asyncio.run(go())


# --- 모델 서버의 엔진 --------------------------------------------------------------------------------------------
def watching(cfg: Config, reading: TextReadingSettings) -> ServerStates:
    states, asks = ServerStates(), Engines()
    states.add(EMBEDDING, *asks.probes(cfg.embed_health))
    states.add(LLM, *asks.probes(cfg.llm_health))
    states.add(TEXT_READING, *asks.probes(reading.health))
    return states


def dead(states) -> set[str]:
    return {name for name in states if not states.alive(name)}


def test_one_machine_dies_together_and_one_engine_dies_alone():
    async def go():
        async with engines(3) as (ollama, front, behind):
            cfg = Config(database_url="x", embed_base_url=ollama.url("/v1"), llm_base_url=ollama.url("/v1"), llm_model="m", llm_api_key="secret-key")
            reading = TextReadingSettings(text_reading_origin=front.url(), text_reading_health_urls=f"{front.url('/health')}, {behind.url('/health')}")
            states = watching(cfg, reading)
            async with watched(states):
                await until(lambda: all(engine.asked for engine in (ollama, front, behind)))
                assert dead(states) == set()
                before = len(ollama.asked)
                await ollama.off()
                await until(lambda: dead(states) == {EMBEDDING, LLM})
                await ollama.on()
                await until(lambda: not dead(states))
                behind.status = 503  # 앞단은 살고 뒤의 엔진만 죽음
                await until(lambda: dead(states) == {TEXT_READING})
                behind.status = 200
                await until(lambda: not dead(states))
                for engine in (ollama, front, behind):
                    await engine.off()
                await until(lambda: dead(states) == {EMBEDDING, LLM, TEXT_READING})
                for engine in (ollama, front, behind):
                    await engine.on()
                await until(lambda: not dead(states))
            assert before and ollama.paths() == {"/v1/models"} and front.paths() == behind.paths() == {"/health"}  # 모델에 간 요청 0
            assert {method for engine in (ollama, front, behind) for method, *_ in engine.asked} == {"GET"}
            assert not [headers for _, _, headers in ollama.asked if "authorization" in headers or "secret-key" in str(headers)]
    asyncio.run(go())


def test_the_llm_on_another_machine_dies_alone():
    async def go():
        async with engines(2) as (here, there):
            cfg = Config(database_url="x", embed_base_url=here.url("/v1"), llm_base_url=there.url("/v1"), llm_model="m", llm_health_urls=there.url("/health"))
            states = watching(cfg, TextReadingSettings(text_reading_origin=here.url()))
            async with watched(states):
                await until(lambda: there.asked and here.asked)
                there.silent = True  # 붙기는 되고 답이 없음
                await until(lambda: dead(states) == {LLM})
                there.silent = False
                await until(lambda: not dead(states))
    asyncio.run(go())


@pytest.mark.parametrize("status, alive", [(200, True), (401, True), (403, True), (404, True), (302, True), (500, False), (503, False)])
def test_only_a_5xx_answer_is_a_death(status, alive):
    async def go():
        async with engines() as (engine,):
            engine.status = status
            state = ServerState(LLM, Engines().probes([engine.url("/health")]))
            assert await ask_now(state) is alive and (alive or state.probes[0].code == f"HTTP_{status}")
    asyncio.run(go())


def test_two_uses_of_one_address_ask_it_once():
    asks = Engines()
    assert asks.probes(["http://m/v1/models"]) == asks.probes(["http://m/v1/models"])


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_a_paid_server_outside_is_never_asked(provider):
    cfg = Config(database_url="x", llm_provider=provider, llm_model="m", llm_api_key="key", llm_health_urls="https://api.example.com/health",
                 llm_reasoning_effort="none" if provider == "openai" else "", vector_channel_enabled=False)
    states = api_main.app_states(cfg, TextReadingSettings(), None)
    assert cfg.llm_health == () and set(states) == {"db"}


def test_the_addresses_come_from_the_model_addresses_unless_given():
    cfg = Config(database_url="x", embed_base_url="http://m:8000/v1/", llm_base_url="http://m:8001/v1", llm_model="m", llm_health_urls=" http://m:8001/health , http://n/health")
    assert cfg.embed_health == ("http://m:8000/v1/models",) and cfg.llm_health == ("http://m:8001/health", "http://n/health")
    assert TextReadingSettings(text_reading_origin="http://localhost:8080").health == ("http://localhost:8080/health",)
    for wrong in ("m:8000/health", "http://u:p@m/health", "http://m/health,"):
        with pytest.raises(ValueError, match="EMBED_HEALTH_URLS"):
            Config(database_url="x", embed_health_urls=wrong)
    with pytest.raises(ValueError, match="TEXT_READING_ORIGIN"):  # 틀린 것은 모델 주소
        TextReadingSettings(text_reading_origin="ocr.internal:8443")
    assert PipeConfig("x", "raw", embed_base_url="").embed_health == ("/models",)  # 접수 앱은 쓰지 않는 값이라 막지 않음


# --- 상태를 읽는 자리 --------------------------------------------------------------------------------------------
class Out(pydantic.BaseModel):
    text: str


def ask_llm(handler, alive=True, **options):
    """(실패의 이름, LLM 에 간 요청 수, 바로 묻게 했는지)."""
    sent = []

    async def record(req):
        sent.append(req)
        return await handler(req)

    async def go():
        llm = LLMClient(Config(database_url="x", llm_base_url="http://127.0.0.1:1/v1", llm_model="m", llm_timeout_s=0.1, qa_rewrite_timeout_s=0.1), transport=httpx.MockTransport(record))
        llm.server = state = state_of(alive)
        with pytest.raises(LLMFailed) as failed:
            await llm.parse([{"role": "user", "content": "q"}], Out, **options)
        await llm.close()
        return str(failed.value), len(sent), state.probes[0]._hurry.is_set()
    return asyncio.run(go())


async def hangs(req):
    await asyncio.sleep(5)


async def refuses(req):
    raise httpx.ConnectError("refused")


def answers(status):
    async def answer(req):
        return httpx.Response(status, json={"error": {"message": "x"}})
    return answer


def test_a_dead_llm_is_not_called():
    assert ask_llm(hangs, alive=False) == ("LLM_UNAVAILABLE: server_down", 0, False)


@pytest.mark.parametrize("handler, options, suspects", [
    (hangs, {}, True), (refuses, {}, True), (answers(500), {}, True), (answers(400), {}, False), (answers(429), {}, False),
    (hangs, {"timeout_s": 0.05}, False)], ids=["timeout", "refused", "500", "400", "429", "rewrite timeout"])
def test_what_makes_the_llm_suspect(handler, options, suspects):
    _, sent, hurried = ask_llm(handler, **options)
    assert sent == 1 and hurried is suspects


def test_a_dead_reading_server_is_not_sent_the_picture():
    async def go(server):
        reader = text_reader(TextReadingSettings(text_reading_origin=server.url, text_reading_timeout_s=1))
        reader.server = state_of(False)
        with pytest.raises(ReadFailed, match="DOWN"):
            async with reader.slot():
                raise AssertionError("자리를 내주지 않음")
        reader.server = state_of(True)
        server.status = 500
        async with reader.slot():
            with pytest.raises(ReadFailed, match="SERVER_ERROR"):
                await reader.read(b"x")
        assert reader.server.probes[0]._hurry.is_set()
        await reader.close()
    with reading_server() as server:
        asyncio.run(go(server))
        assert len(server.pictures) == 1


def test_a_dead_intake_app_is_not_called_when_a_setting_is_saved():
    calls = []

    def reply(req):
        calls.append(req)
        return httpx.Response(502)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="https://pipe") as http:
            client = PipeSyncClient(http, token="t")
            client.server = state_of(False)
            assert await client.sync("reload", 1) == "unreachable" and not calls
            client.server = state_of(True)
            assert await client.sync("reload", 1) == "unreachable" and len(calls) == 1 and client.server.probes[0]._hurry.is_set()
            assert await ask_now(ServerState("pipe", [Probe(client.ask)])) is False
    asyncio.run(go())


@pytest.mark.parametrize("status, alive", [(401, True), (503, False)])
def test_the_app_is_asked_without_a_cookie(status, alive):
    seen = []

    async def go():
        def reply(req):
            seen.append(req)
            return httpx.Response(status)
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="https://app") as http:
            assert await ask_now(ServerState("app", [Probe(lambda: ask_app(http))])) is alive
    asyncio.run(go())
    assert {(req.method, req.url.path, "cookie" in req.headers) for req in seen} == {("GET", "/api/v1/auth/me", False)}


class Embedder:
    def __init__(self, error=None):
        self.error, self.asked = error, 0

    def embed_query(self, text):
        self.asked += 1
        if self.error:
            raise self.error
        time.sleep(0.3)
        return [1.0]


@pytest.mark.parametrize("alive, error, calls, suspects", [
    (False, None, 0, False), (True, None, 1, True), (True, openai.APIConnectionError(request=None), 1, True), (True, ValueError("차원"), 1, False)],
    ids=["dead", "slow", "refused", "wrong answer"])
def test_a_dead_embedding_server_is_not_waited_for(alive, error, calls, suspects):
    embedder = Embedder(error)
    engine = KnowledgeEngine(None, None, None, None, None, embedder, Config(database_url="x", embed_timeout_s=0.1))
    engine.server = state_of(alive)
    started = time.monotonic()

    async def go():
        assert await engine._embed("출장비", []) is None
        return time.monotonic() - started
    waited = asyncio.run(go())
    assert embedder.asked == calls and engine.server.probes[0]._hurry.is_set() is suspects and (alive or waited < 0.05)


# --- 두 앱의 입구 ------------------------------------------------------------------------------------------------
@pytest.fixture(params=[(api_main, "/health"), (pipe_main, "/healthz")], ids=["api", "pipe"])
def app_and_path(request):
    module, path = request.param
    app = module.create_app()
    app.state.servers = ServerStates()
    app.state.servers.add("db", Probe(Answers()))
    return app, path


def test_the_health_address_reads_what_is_known(app_and_path):
    app, path = app_and_path
    probe = app.state.servers["db"].probes[0]
    for _ in range(100):
        assert (request(app, "GET", path).status_code, request(app, "GET", path).json()) == (200, {"status": "ok"})
    app.state.servers["db"].alive = False
    response = request(app, "GET", path)
    assert (response.status_code, response.json(), response.headers["cache-control"]) == (503, {"status": "unavailable", "reason": ["db"]}, "no-store")
    assert probe._ask.asked == 0


def test_only_the_intake_app_says_that_the_original_store_is_down():
    for module, path, expected in ((api_main, "/health", 200), (pipe_main, "/healthz", 503)):
        app = module.create_app()
        app.state.servers = SimpleNamespace(alive=lambda name: name != "original_store")
        response = request(app, "GET", path)
        assert response.status_code == expected and (expected == 200 or response.json()["reason"] == ["original_store"])


def test_without_the_database_every_other_request_ends_at_the_door(app_and_path, caplog):
    app, path = app_and_path
    entered = False

    @app.get("/slow")
    async def slow():
        nonlocal entered
        entered = True
        await asyncio.sleep(30)
    assert request(app, "GET", path).status_code == 200  # ASGI 초기화 시간을 뺀 측정
    caplog.clear()
    app.state.servers["db"].alive = False
    started = time.monotonic()
    response = request(app, "GET", "/slow")
    assert response.status_code == 503 and not entered and time.monotonic() - started < 5.0
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE" and error["trace_id"] and response.headers["cache-control"] == "no-store"
    assert [(r.event, r.trace_id) for r in caplog.records if getattr(r, "event", "") == "request.error"] == [("request.error", error["trace_id"])]
    caplog.clear()
    probe_path = "/api/v1/auth/me" if path == "/health" else "/internal/v1/settings/sync"
    assert request(app, "GET", probe_path, headers={metrics.CHECK: "1"}).status_code == 503 and not caplog.records  # 상대 앱의 확인은 막기만 함
    assert request(app, "GET", "/slow", headers={metrics.CHECK: "1"}).status_code == 503 and len(caplog.records) == 1
    assert request(app, "GET", metrics.PATH).status_code == 200  # 감시는 DB 가 죽은 동안에도 읽음
    app.state.servers["db"].alive = True
    assert request(app, "GET", "/no-such-path").status_code == 404


def test_the_other_apps_checks_are_not_counted_as_requests(app_and_path):
    app, path = app_and_path
    count = lambda: sum(child._value.get() for child in metrics.HTTP_REQUESTS._metrics.values())  # noqa: E731
    before = count()
    probe_path = "/api/v1/auth/me" if path == "/health" else "/internal/v1/settings/sync"
    request(app, "GET", probe_path, headers={metrics.CHECK: "1"})
    assert count() == before
    request(app, "GET", "/no-such-path", headers={metrics.CHECK: "1"})
    assert count() == before + 1
    request(app, "GET", "/no-such-path")
    assert count() == before + 2
    assert metrics.RequestMetrics._is_check({"path": f"/prefix{metrics.PATH}", "root_path": "/prefix", "headers": []})
    assert metrics.RequestMetrics._is_check({"path": "/prefix/api/v1/auth/me", "root_path": "/prefix", "headers": [(b"x-server-check", b"1")]})


def test_probe_and_server_states_close_are_idempotent():
    closed = []

    async def close():
        closed.append(1)

    async def go():
        probe = Probe(Answers(), close)
        states = ServerStates()
        states.add("a", probe)
        states.add("b", probe)
        await states.close()
        await states.close()
        await probe.close()
    asyncio.run(go())
    assert closed == [1]


def test_leftover_text_reading_ca_file_does_not_affect_embedding_or_llm():
    cfg = Config(database_url="x", embed_base_url="http://127.0.0.1:1/v1", llm_base_url="http://127.0.0.1:2/v1", llm_model="m")
    reading = TextReadingSettings(text_reading_origin="", text_reading_ca_file="/nonexistent/ca.pem")
    states = api_main.app_states(cfg, reading, None)
    assert {EMBEDDING, LLM} <= set(states)
    asyncio.run(states.close())


def test_briefly_clamps_downwards_and_store_probe_defers_close(tmp_path):
    from botocore.exceptions import ClientError
    from rag_pipeline.server_check import STORE_ANSWER_S, briefly, store_probe
    from rag_pipeline.storage import OriginalStore
    from rag_pipeline.storage.folder import FolderStorage
    from rag_pipeline.storage.s3 import S3Storage
    from storage_fakes import prepare_folder

    assert STORE_ANSWER_S == 5.0
    tight = PipeConfig("x", "raw", s3_connect_timeout_s=1.0, s3_read_timeout_s=1.0, reconcile_stale_minutes=1)
    assert (briefly(tight).s3_connect_timeout_s, briefly(tight).s3_read_timeout_s) == (1.0, 1.0)
    wide = PipeConfig("x", "raw", s3_connect_timeout_s=5.0, s3_read_timeout_s=15.0)
    assert (briefly(wide).s3_connect_timeout_s, briefly(wide).s3_read_timeout_s) == (2, 2)

    listed = []

    class FakeS3:
        def __init__(self, error=None):
            self.error = error

        def head_object(self, **kw):
            if self.error:
                raise self.error
            return {}

        def get_paginator(self, name):
            listed.append(name)
            raise AssertionError("must not list")

    not_found = ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
    S3Storage(FakeS3(not_found), "b").ping()
    assert listed == []
    server_err = ClientError({"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "HeadObject")
    with pytest.raises(Exception) as exc:
        S3Storage(FakeS3(server_err), "b").ping()
    assert getattr(exc.value, "kind", None) == "transient"

    folder = FolderStorage(prepare_folder(tmp_path / "f", "original"), "original", versioned=True)
    folder.ping()
    (tmp_path / "f" / ".rag-store").unlink()
    with pytest.raises(Exception) as exc2:
        folder.ping()
    assert getattr(exc2.value, "kind", None) == "transient"

    events_order = []
    started = threading.Event()
    release = threading.Event()

    class SlowStore:
        def __init__(self):
            self.storage = self

        def ping(self):
            events_order.append("ping_start")
            started.set()
            release.wait(5)
            events_order.append("ping_end")

        def close(self):
            events_order.append("close")

    async def run_close():
        probe = store_probe(SlowStore())
        task = asyncio.create_task(probe.look())
        await asyncio.to_thread(started.wait, 5)
        await probe.close()
        assert "close" not in events_order
        release.set()
        await task
        await until(lambda: "close" in events_order, 2)
    asyncio.run(run_close())
    assert events_order == ["ping_start", "ping_end", "close"]
