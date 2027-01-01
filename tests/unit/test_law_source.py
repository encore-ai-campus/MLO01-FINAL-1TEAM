"""법제처 연결(rag_pipeline.law.source): 목록의 온전함, 이상한 답, 그리고 어느 길로도 인증키가 나가지 않는지."""
import asyncio
import logging
import traceback
from datetime import date
from pathlib import Path

import httpcore
import httpx
import pytest

from rag_pipeline.law.ports import Entry, LawSourceError
from rag_pipeline.law.source import LawGoKrSource

KEY = "te st+key/1"  # 주소에서 모양이 바뀌는 글자를 넣음
FIXTURES = Path(__file__).parents[1] / "fixtures" / "law"


def _row(day, serial, state="현행", kind="일부개정", number="001872"):
    return {"법령ID": number, "시행일자": day, "공포일자": day, "법령일련번호": str(serial), "현행연혁코드": state, "제개정구분명": kind,
            "법령상세링크": f"/DRF/lawService.do?OC={KEY}&MST={serial}"}


def _list(rows, total=None):
    law = rows[0] if len(rows) == 1 else rows  # 하나면 목록이 아닌 꼴로 옴
    return httpx.Response(200, json={"LawSearch": {"totalCnt": str(len(rows) if total is None else total)} | ({"law": law} if rows else {})})


def _call(handler, ask):
    """`ask(source)` 의 결과와 받은 요청들."""
    seen = []

    async def answer(request):
        seen.append(request)
        result = handler(request)
        if isinstance(result, Exception):
            raise result
        return result

    async def go():
        source = LawGoKrSource(KEY, interval_s=0, transport=httpx.MockTransport(answer))
        try:
            return await ask(source)
        finally:
            await source.aclose()
    return asyncio.run(go()), seen


def _versions(handler, since=None):
    return _call(handler, lambda s: s.versions("001872", since))


def test_versions_reads_every_page():
    rows = [_row(f"20{y:02d}0101", y, "연혁") for y in range(130)][:-31] + [_row("20270101", 500, "시행예정"), _row("20280101", 501, "시행예정", "폐지")]

    def handler(request):
        page = int(request.url.params["page"])
        return _list(rows[(page - 1) * 100:page * 100], len(rows))
    entries, seen = _versions(handler, date(2026, 10, 8))
    assert len(entries) == 101 and len(seen) == 2
    assert entries[0] == Entry(date(2000, 1, 1), date(2000, 1, 1), 0) and entries[-1].repeals and entries[-2].state == "scheduled"
    params = seen[0].url.params
    assert (params["LID"], params["nw"], params["efYd"]) == ("001872", "1,2,3", "20261008~20991231")
    assert set(params) == {"OC", "target", "type", "LID", "nw", "display", "efYd", "page"}  # 나가는 것은 번호와 날짜뿐


def test_no_such_law_is_an_empty_list():
    assert _versions(lambda _: _list([]))[0] == []


def test_new_law_after_repeal_is_not_a_repeal():
    assert not _versions(lambda _: _list([_row("20270101", 1, kind="폐지제정")]))[0][0].repeals


@pytest.mark.parametrize("answer, code", [
    (_list([_row("20270101", 1)], 3), "INCOMPLETE_LIST"),
    (_list([_row("20270101", 1), _row("20270101", 1)]), "INCOMPLETE_LIST"),
    (_list([_row("20270101", 1, number="000001")]), "OTHER_LAW"),
    (_list([_row("20270101", 1, state="모름")]), "BAD_LIST"),
    (_list([_row("20270101", 1) | {"법령명한글": f"x{KEY}x"}]), "KEY_IN_ANSWER"),
    (httpx.Response(200, html="<!DOCTYPE html><html>미신청된 목록</html>"), "BAD_LIST"),
    (httpx.Response(200, text='{"LawSearch": "' + KEY), "BAD_LIST"),
    (httpx.Response(500, text=KEY), "HTTP_500"),
    (httpx.Response(302, headers={"Location": f"https://elsewhere.invalid/?OC={KEY}"}), "HTTP_302"),
    (httpx.ConnectError(f"GET https://x/?OC={KEY}"), "ConnectError"),
    (httpx.ReadTimeout(KEY), "ReadTimeout"),
    (RuntimeError(KEY), "RuntimeError"),
])
def test_failures_name_the_reason_and_never_the_key(answer, code, caplog, capsys):
    logging.getLogger("httpx").setLevel(logging.INFO)
    served = []

    def handler(request):  # 같은 응답 객체를 두 번 쓰지 않음: 둘째 쪽은 빈 목록
        served.append(request)
        return answer if len(served) == 1 else _list([], 3)
    with caplog.at_level(logging.DEBUG), pytest.raises(LawSourceError) as caught:
        _versions(handler)
    error = caught.value
    assert error.code == code and len({r.url.host for r in served}) == 1
    assert error.__cause__ is None and error.__context__ is None
    out = capsys.readouterr()
    shown = "".join(traceback.format_exception(error)) + caplog.text + out.out + out.err
    assert not any(form in shown for form in (KEY, "te+st", "te%20st", "OC="))


def test_successful_call_does_not_log_the_address(caplog):
    with caplog.at_level(logging.DEBUG):
        _versions(lambda _: _list([_row("20270101", 1)]))
        logging.getLogger("httpx").info("다른 연결의 기록")
    assert "OC=" not in caplog.text and KEY not in caplog.text and "다른 연결의 기록" in caplog.text


def test_connection_log_does_not_show_the_key_at_debug(caplog, monkeypatch):
    """실제 httpcore 를 지나게 함(소켓만 가짜). 넘기는 답의 머리에 키가 든 주소가 있음."""
    raw = f"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.invalid/?OC={KEY}\r\nContent-Length: 0\r\n\r\n".encode()
    transport = httpx.AsyncHTTPTransport()
    transport._pool = httpcore.AsyncConnectionPool(network_backend=httpcore.AsyncMockBackend([raw]))
    monkeypatch.setattr(logging.getLogger("httpcore"), "level", logging.NOTSET)

    async def go():
        source = LawGoKrSource(KEY, interval_s=0, transport=transport)
        await source.versions("001872", None)
    with caplog.at_level(logging.DEBUG), pytest.raises(LawSourceError, match="HTTP_302"):
        asyncio.run(go())
    assert not any(form in caplog.text for form in (KEY, "te+st", "te%20st", "OC="))


def test_law_body_is_asked_by_serial_and_day():
    raw = (FIXTURES / "law_labor.json").read_bytes()
    body, seen = _call(lambda _: httpx.Response(200, content=raw), lambda s: s.law(285279, date(2026, 12, 8)))
    assert (body.raw, body.suffix, body.text.number) == (raw, "json", "001872")
    assert (seen[0].url.params["MST"], seen[0].url.params["efYd"]) == ("285279", "20261208")


def test_rule_is_asked_as_xml_and_missing_rule_is_none():
    raw = (FIXTURES / "rule_roman.xml").read_bytes()
    body, seen = _call(lambda _: httpx.Response(200, content=raw), lambda s: s.rule("36989"))
    assert (body.raw, body.suffix, seen[0].url.params["type"], seen[0].url.params["LID"]) == (raw, "xml", "XML", "36989")
    none = '<?xml version="1.0" encoding="utf-8"?><Law>일치하는 행정규칙이 없습니다.  행정규칙명을 확인하여 주십시오.</Law>'
    assert _call(lambda _: httpx.Response(200, text=none), lambda s: s.rule("34699"))[0] is None
    assert _call(lambda _: httpx.Response(200, text=none), lambda s: s.rule_version(1))[0] is None


@pytest.mark.parametrize("answer, code", [
    (httpx.Response(200, html="<!DOCTYPE html><html></html>"), "NOT_LAW_JSON"),
    (httpx.Response(200, content=(FIXTURES / "law_labor.json").read_bytes() + KEY.encode()), "KEY_IN_ANSWER"),
])
def test_unusable_body(answer, code):
    with pytest.raises(LawSourceError, match=f"^1: {code}$"):
        _call(lambda _: answer, lambda s: s.law(1, date(2026, 12, 8)))


def test_answer_that_never_ends_is_cut(monkeypatch):
    """조금씩 계속 오는 답은 읽기 시간 제한에 걸리지 않으므로 전체 시간으로 끊음."""
    monkeypatch.setattr("rag_pipeline.law.source.REQUEST_TIMEOUT_S", 0.02)

    async def slow(_):
        await asyncio.sleep(0.3)
        return _list([_row("20270101", 1)])
    with pytest.raises(LawSourceError, match="TimeoutError"):
        asyncio.run(LawGoKrSource(KEY, interval_s=0, transport=httpx.MockTransport(slow)).versions("001872", None))


def test_calls_are_paced(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
    monkeypatch.setattr("rag_pipeline.law.source.asyncio.sleep", sleep)
    source = LawGoKrSource(KEY, transport=httpx.MockTransport(lambda _: _list([])))

    async def twice():
        await source.versions("001872", None)
        await source.versions("001872", None)
    asyncio.run(twice())
    assert waits[0] == 0 and 0.9 < waits[1] <= 1


@pytest.mark.parametrize("env, name", [({}, "LAW_API_OC"), ({"LAW_API_OC": " "}, "LAW_API_OC"),
                                       ({"LAW_API_OC": "k", "LAW_API_BASE_URL": "http://www.law.go.kr/DRF/"}, "LAW_API_BASE_URL")])
def test_settings_are_required(monkeypatch, env, name):
    for key in ("LAW_API_OC", "LAW_API_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=name):
        LawGoKrSource.from_env()


def test_the_official_short_name_is_read():
    rows = [_row("20260101", 1) | {"법령약칭명": " 청탁금지법 "}, _row("20270101", 2, "시행예정") | {"법령약칭명": ""}, _row("20280101", 3, "시행예정")]
    entries, _ = _versions(lambda request: _list(rows), None)
    assert [entry.alias for entry in entries] == ["청탁금지법", None, None]
