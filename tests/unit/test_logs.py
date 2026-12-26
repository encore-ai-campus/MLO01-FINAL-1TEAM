"""운영 로그 JSON 한 줄(architecture.md 7.4): 공통 필드, 예외, 넣지 않은 필드는 없음."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Request

from rag_api import main as api_main
from rag_api.audit import later
from rag_pipeline import main as pipe_main
from rag_shared import logs
from rag_shared.logs import JsonFormatter


def line(**kw) -> dict:
    rec = logging.LogRecord("rag_api.qa.service", logging.WARNING, __file__, 1, "LLM 실패 %s", ("TIMEOUT",), kw.pop("exc_info", None))
    for k, v in kw.items():
        setattr(rec, k, v)
    return json.loads(JsonFormatter("rag_api").format(rec))


def test_one_json_line_with_common_fields():
    out = line(event="qa.fallback", trace_id="req-1", code="LLM_TIMEOUT", user_id="nope")
    assert out["level"] == "warning" and out["app"] == "rag_api" and out["msg"] == "LLM 실패 TIMEOUT"
    assert (out["event"], out["trace_id"], out["code"]) == ("qa.fallback", "req-1", "LLM_TIMEOUT")
    assert out["ts"].endswith("+09:00"), out["ts"]  # 한국 시간(서비스 시간대 Asia/Seoul 하나)
    assert "user_id" not in out  # 정한 필드만(사용자는 이벤트 로그에서 trace_id 로)


def test_exception_logs_type_and_place_but_not_its_text():
    """예외 글에는 값(DB 행 · 본문 조각)이 들 수 있어 종류와 위치만(pipeline.md §4.9)."""
    try:
        raise ValueError("주민번호 900101-1234567 이 든 행")
    except ValueError:
        import sys
        out = line(exc_info=sys.exc_info())
    assert out["exc"]["type"] == "ValueError" and out["exc"]["at"][0].startswith("test_logs.py:")
    assert "900101" not in json.dumps(out, ensure_ascii=False) and "event" not in out


def test_setting_and_audit_action_diagnostics_reach_the_json_line():
    """W0-1 의 기술 진단(settings.refresh_failed · worker.setting_invalid · db.privilege_missing)이 키 · 판 · 액션 이름을 JSON 에 냄."""
    out = line(event="settings.refresh_failed", key="admin_features", version=3, actor="nope")
    assert (out["key"], out["version"]) == ("admin_features", 3) and "actor" not in out
    assert line(event="db.privilege_missing", action="policy_update", code="42501")["action"] == "policy_update"


def test_access_log_has_no_search_words(caplog, monkeypatch):
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "filters", [])
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    logs.setup("test")
    logs.setup("test")
    access.addHandler(caplog.handler)
    try:
        access.warning('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", "/api/v1/laws?q=%EC%97%B0%EC%B0%A8", "1.1", 200)
    finally:
        access.removeHandler(caplog.handler)
    assert caplog.messages[0] == '127.0.0.1:1 - "GET /api/v1/laws HTTP/1.1" 200' and len(access.filters) == 1


def test_the_number_being_handled_fills_an_empty_place_only():
    token = logs.current_trace.set("qa-now")
    try:
        assert line(event="search.fallback")["trace_id"] == "qa-now"
        assert line(trace_id=None)["trace_id"] == "qa-now"
        assert line(trace_id="qa-given")["trace_id"] == "qa-given"  # 부르는 쪽이 준 값이 이김
    finally:
        logs.current_trace.reset(token)
    assert "trace_id" not in line(event="ontology.refresh_failed")  # 요청도 작업도 아닌 주기 일


class Lines(logging.Handler):
    """붙은 때의 번호로 만든 JSON 줄."""

    def __init__(self):
        super().__init__()
        self.setFormatter(JsonFormatter("test"))
        self.lines = []

    def emit(self, record):
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def written():
    handler, log = Lines(), logging.getLogger("numbers")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    yield handler.lines
    log.removeHandler(handler)


class NoPool:
    @asynccontextmanager
    async def acquire(self):
        yield None


@pytest.mark.parametrize("create_app, prefix", [(api_main.create_app, "req-"), (pipe_main.create_app, "adm-")], ids=["api", "pipe"])
def test_each_line_has_the_number_of_its_own_request_even_after_the_response(written, create_app, prefix):
    app, log = create_app(), logging.getLogger("numbers")

    @app.get("/numbers/{n}")
    async def numbers(n: int, request: Request):
        await asyncio.sleep(0.01 * (n % 3))
        log.info("%d 요청", n)
        await asyncio.to_thread(log.info, "%d 스레드", n)

        async def write(conn):
            await asyncio.sleep(0.02)
            log.info("%d 응답 뒤", n)
        later.write_later(NoPool(), "doc_view", "-", write)
        return request.state.trace_id

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            answers = await asyncio.gather(*(client.get(f"/numbers/{n}") for n in range(30)))
        await later.drain()
        log.info("30 요청 밖")
        return [a.json() for a in answers]
    numbers = asyncio.run(go())
    assert len(set(numbers)) == 30 and all(n.startswith(prefix) for n in numbers)
    assert sorted((l["msg"], l.get("trace_id")) for l in written) == sorted(
        [(f"{n} {where}", number) for n, number in enumerate(numbers) for where in ("요청", "스레드", "응답 뒤")] + [("30 요청 밖", None)])
