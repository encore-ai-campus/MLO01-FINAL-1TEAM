"""CSV 도우미(9경로 계획 v0.2 0.3 절): BOM · 인용 · 수식 방어 · 상한 + 1 · 파일 닫기."""
import asyncio
import csv
import io
import tempfile

import pytest

from rag_api.shared import csv_export
from rag_api.shared.csv_export import MEDIA_TYPE, CsvResponse, RowLimitExceeded, write_csv


async def rows(items):
    for item in items:
        yield item


def written(items, max_rows=10):
    return asyncio.run(write_csv(("a", "b"), rows(items), max_rows))


def test_bom_quoting_and_formula_cells():
    file = written([("쉼표,\"따옴표\"\n줄", None), ("=SUM(A1)", "+1"), ("-2", "@x"), ("\tx", 3)])
    data = file.read()
    file.close()
    assert data.startswith(b"\xef\xbb\xbf")
    parsed = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))
    assert parsed == [["a", "b"], ["쉼표,\"따옴표\"\n줄", ""], ["'=SUM(A1)", "'+1"], ["'-2", "'@x"], ["'\tx", "3"]]


def test_row_limit_allows_exact_and_rejects_limit_plus_one():
    file = written([("1", "x")] * 2, max_rows=2)
    assert file.read().count(b"\r\n") == 3
    file.close()
    with pytest.raises(RowLimitExceeded):
        written([("1", "x")] * 3, max_rows=2)


def test_empty_result_keeps_header():
    file = written([])
    assert file.read() == b"\xef\xbb\xbfa,b\r\n"
    file.close()


def call(response, messages, spec="2.4"):
    sent = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": spec}, "method": "GET", "path": "/"}
    asyncio.run(response(scope, receive, send))
    return sent


def test_response_streams_and_closes_file():
    file = written([("x", "y")])
    response = CsvResponse(file, "audit_2026-01-01_2026-01-31.csv")
    sent = call(response, [{"type": "http.request", "body": b"", "more_body": False}])
    headers = dict(sent[0]["headers"])
    assert headers[b"content-type"] == MEDIA_TYPE.encode()
    assert headers[b"content-disposition"] == b'attachment; filename="audit_2026-01-01_2026-01-31.csv"'
    assert b"".join(m.get("body", b"") for m in sent[1:]) == b"\xef\xbb\xbfa,b\r\nx,y\r\n"
    assert file.closed


def test_disconnect_closes_file():
    file = written([("x", "y")])
    # ASGI 2.0 servers do not raise on send, so Starlette cancels the stream when it sees the disconnect.
    call(CsvResponse(file, "f.csv"), [], spec="2.0")
    assert file.closed


def test_failed_transfer_closes_file():
    file = written([("x", "y")])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        raise OSError("socket gone")

    with pytest.raises(Exception):  # Starlette turns OSError into ClientDisconnect on ASGI 2.4
        asyncio.run(CsvResponse(file, "f.csv")({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    assert file.closed


@pytest.mark.parametrize("failure", ["cursor", "limit"])
def test_write_failure_closes_file(monkeypatch, failure):
    opened = []
    real = tempfile.TemporaryFile
    monkeypatch.setattr(csv_export.tempfile, "TemporaryFile", lambda: opened.append(real()) or opened[-1])

    async def broken():
        yield ("x", "y")
        yield ("x", "y")
        raise RuntimeError("cursor lost")

    with pytest.raises(RuntimeError if failure == "cursor" else RowLimitExceeded):
        asyncio.run(write_csv(("a", "b"), broken(), 10 if failure == "cursor" else 1))
    assert opened[0].closed
