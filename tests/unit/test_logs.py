"""운영 로그 JSON 한 줄(architecture.md 7.4): 공통 필드, 예외, 넣지 않은 필드는 없음."""
import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI, Request

from rag_api import main as api_main
from rag_api.audit import later
from rag_api.auth import account_operations
from rag_pipeline import main as pipe_main
from rag_shared import logs
from rag_shared.logs import JsonFormatter

PERSON = "8d5a3582-4f16-4298-91f7-25b4e95123ba"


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


@pytest.mark.parametrize("asked, written", [
    ("/api/v1/laws?q=%EC%97%B0%EC%B0%A8", "/api/v1/laws"), ("/admin/v1/accounts?q=%ED%99%8D", "/admin/v1/accounts"),
    (f"/admin/v1/accounts/{PERSON}/role", "/admin/v1/accounts/{user_id}/role"), (f"/api/v1/auth/applications/{PERSON}/approve?x=1", "/api/v1/auth/applications/{user_id}/approve"),
    *((f"/admin/v1/accounts/{same}/role", "/admin/v1/accounts/{user_id}/role") for same in (PERSON.upper(), PERSON.replace("-", ""), f"%7B{PERSON}%7D", f"urn:uuid:{PERSON}")),
    ("/api/v1/auth/applications/status", "/api/v1/auth/applications/status"),
    (f"/admin/v1/feedback/{PERSON}", f"/admin/v1/feedback/{PERSON}"), ("/admin/v1/documents/IT-FIN-008/acl", "/admin/v1/documents/IT-FIN-008/acl"),  # 신고 · 문서의 번호는 사람이 아님
])
def test_access_log_has_no_search_words_and_no_person(caplog, monkeypatch, asked, written):
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "filters", [])
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.NOTSET)
    logs.setup("test")
    logs.setup("test")
    assert logging.getLogger("httpx").level == logging.WARNING  # 서버 상태를 묻는 줄이 쌓이지 않게
    access.addHandler(caplog.handler)
    try:
        access.warning('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", asked, "1.1", 200)
    finally:
        access.removeHandler(caplog.handler)
    assert caplog.messages[0] == f'127.0.0.1:1 - "GET {written} HTTP/1.1" 200' and len(access.filters) == 1


THINGS = {"doc_id", "version_id", "feedback_id", "job_id", "task_id", "grant_id", "concept_id", "dept_code", "key", "law_id", "assertion_id", "conflict_id", "relation_type"}  # 사람이 아닌 것의 번호


def test_every_address_with_a_person_in_it_is_on_the_list():
    """주소에 새 자리가 생기면 사람의 번호인지 여기서 정하게 함. 로그인 모듈의 주소는 그 모듈의 라우터에서 읽음."""
    login = FastAPI()
    login.include_router(account_operations.router)
    paths = [path for app in (api_main.create_app(), pipe_main.create_app(), login) for path in app.openapi()["paths"]]
    people = [path for path in paths if set(re.findall(r"{(\w+)}", path)) - THINGS]
    assert len(people) >= 2
    for path in people:
        filled = re.sub(r"{(\w+)}", lambda name: "thing" if name[1] in THINGS else PERSON, path)
        assert PERSON in filled and PERSON not in logs._USER_ID.sub("", filled), path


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


@pytest.mark.parametrize("create_app", [api_main.create_app, pipe_main.create_app], ids=["api", "pipe"])
def test_the_number_of_the_web_server_is_written_only_in_its_own_shape(written, create_app):
    """바깥이 보낸 머리글을 그대로 로그에 쓰지 않음. 우리 번호(`trace_id`)와 응답은 그대로."""
    app, log, number = create_app(), logging.getLogger("numbers"), "0af1" * 8

    @app.get("/numbers")
    async def numbers(request: Request):
        log.info("요청")

        async def write(conn):
            log.info("응답 뒤")
        later.write_later(NoPool(), "doc_view", "-", write)
        return request.state.trace_id

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for sent, kept in (([number], number), ([f"web-{number}"], f"web-{number}"), ([], None), ([number.upper()], None), ([number[1:]], None), ([number + "0"], None),
                               ([f"{number}\tevil"], None), ([f"x{number}"], None), ([number, number], None), (["web-"], None), ([""], None)):
                written.clear()
                answer = await client.get("/numbers", headers=[("X-Request-Id", value) for value in sent])
                await later.drain()
                assert [(l["msg"], l.get("proxy_request_id"), l["trace_id"]) for l in written] == [("요청", kept, answer.json()), ("응답 뒤", kept, answer.json())], sent
                assert number not in answer.text and answer.headers.get("x-request-id") is None
        written.clear()
        log.info("요청 밖")
        assert "proxy_request_id" not in written[0]
    asyncio.run(go())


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
