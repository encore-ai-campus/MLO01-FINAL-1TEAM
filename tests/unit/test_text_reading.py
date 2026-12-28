"""글자 읽기 서버를 부르는 쪽: 어디에만 보내는지, 무엇을 보내는지, 실패가 코드로만 나오는지."""
import asyncio
import base64
import json
import traceback

import pytest
from reading_server import certificate, reading_server

from rag_shared.text_reading import FAILURES, Cell, ReadFailed, Table, Text
from rag_shared.text_reading import client as client_module
from rag_shared.text_reading.client import text_reader
from rag_shared.text_reading.settings import TextReadingSettings

MARK = "유출표시-ERR-SECRET"


def read(origin: str, **settings):
    """한 번 읽은 글과 표, 또는 `ReadFailed`."""
    async def go():
        reader = text_reader(TextReadingSettings(text_reading_origin=origin, **settings))
        try:
            return await reader.read(b"picture")
        finally:
            await reader.close()
    return asyncio.run(go())


def failure(origin: str, **settings) -> str:
    with pytest.raises(ReadFailed) as failed:
        read(origin, **settings)
    assert MARK not in "".join(traceback.format_exception(failed.value))
    assert failed.value.code in FAILURES
    return failed.value.code


BODY = {"file": base64.b64encode(b"picture").decode(), "fileType": 1, "visualize": False}


def test_the_picture_goes_in_the_body_and_lines_come_back():
    with reading_server() as server:
        server.says("오류 창", "ERR-403")
        assert read(server.url) == [Text("오류 창"), Text("ERR-403")]
        assert server.received == [("/ocr", BODY)]


def test_the_other_model_is_only_a_setting():
    with reading_server() as server:
        blocks = [{"block_label": "text", "block_content": "오류 창", "block_bbox": [1, 2, 3, 4]}, {"block_label": "table", "block_content": "<table><tr><td>코드</td><td>ERR-403</td></tr></table>"}]
        server.answer = json.dumps({"result": {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": blocks}}]}}).encode()
        assert read(server.url, text_reading_api="layout") == [Text("오류 창", "paragraph"), Table((Cell(0, 0, 1, 1, "코드"), Cell(0, 1, 1, 1, "ERR-403")))]
        assert server.received == [("/layout-parsing", BODY | {"useChartRecognition": True, "useSealRecognition": True, "returnMarkdownImages": False})]
        assert failure(server.url) == "BAD_ANSWER"  # 고른 모델과 띄운 모델이 다름


def test_no_origin_turns_it_off():
    assert text_reader(TextReadingSettings.from_env({})) is None


@pytest.mark.parametrize("env", [
    {"TEXT_READING_ORIGIN": "http://reader.example.com"},  # 다른 컴퓨터는 http 로 부르지 않음
    {"TEXT_READING_ORIGIN": "http://127.0.0.1.example.com:8080"}, {"TEXT_READING_ORIGIN": "http://127.0.0.1:8080/read"},
    {"TEXT_READING_ORIGIN": "https://reader.example.com"},  # 회사 인증서가 없음
    {"TEXT_READING_ORIGIN": "https://reader.example.com/x", "TEXT_READING_CA_FILE": "ca.pem"},
    {"TEXT_READING_ORIGIN": "https://user:made-up@reader.example.com", "TEXT_READING_CA_FILE": "ca.pem"},
    {"TEXT_READING_ORIGIN": "reader.example.com"}, {"TEXT_READING_ORIGIN": " "},
    {"TEXT_READING_API": "vl"}, {"TEXT_READING_API": ""}, {"TEXT_READING_API": "OCR"},  # 주소가 비어 있어도
    {"TEXT_READING_TIMEOUT_S": "0"}, {"TEXT_READING_TIMEOUT_S": "nan"}, {"TEXT_READING_MAX_CONCURRENCY": "0"},
], ids=lambda env: " ".join(env.values()))
def test_wrong_settings_stop_the_start(env):
    with pytest.raises(ValueError):
        TextReadingSettings.from_env(env)


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8080", "http://localhost", "http://[::1]:8080/"])
def test_http_is_for_the_same_computer(origin):
    assert TextReadingSettings(text_reading_origin=origin).is_local_http


def test_only_a_server_with_the_company_certificate_gets_the_picture(tmp_path):
    company, stranger = certificate(tmp_path, "company"), certificate(tmp_path, "stranger")
    with reading_server(cert=company) as server:
        server.says("줄")
        assert read(server.url, text_reading_ca_file=company[0]) == [Text("줄")]
    with reading_server(cert=stranger) as server:
        assert failure(server.url, text_reading_ca_file=company[0]) == "CERTIFICATE"
        assert server.received == []


def test_a_trusted_certificate_of_another_name_does_not_get_the_picture(tmp_path):
    other = certificate(tmp_path, "other", host="other.example.com")
    with reading_server(cert=other) as server:
        assert failure(server.url, text_reading_ca_file=other[0]) == "CERTIFICATE"
        assert server.received == []


@pytest.mark.parametrize("content", [None, "not a certificate"])
def test_a_certificate_file_that_cannot_be_read_stops_the_start(tmp_path, content):
    path = tmp_path / "ca.pem"
    if content is not None:
        path.write_text(content)
    with pytest.raises(ValueError, match="TEXT_READING_CA_FILE"):
        TextReadingSettings(text_reading_origin="https://reader.example.com", text_reading_ca_file=str(path))


def test_a_redirect_is_not_followed():
    with reading_server() as elsewhere, reading_server() as server:
        server.status, server.headers = 307, {"Location": elsewhere.url + "/read"}
        assert failure(server.url) == "REFUSED"
        assert len(server.received) == 1 and elsewhere.received == []


@pytest.mark.parametrize("secure", [False, True])
def test_proxy_variables_are_not_read(monkeypatch, tmp_path, secure):
    cert = certificate(tmp_path, "company") if secure else None
    with reading_server() as proxy, reading_server(cert) as server:
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, proxy.url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        read(server.url, text_reading_ca_file=cert[0] if cert else "")
        assert len(server.received) == 1 and proxy.received == []


def test_a_server_that_drips_its_answer_is_cut_too():
    """바이트 사이의 끝(httpx)만으로는 끝나지 않는 답."""
    with reading_server() as server:
        server.says("가" * 20)
        server.drip_s = 0.05
        assert failure(server.url, text_reading_timeout_s=0.3) == "TIMEOUT"


def test_a_dead_or_slow_server():
    with reading_server() as server:
        dead = server.url
        server.go.clear()
        assert failure(server.url, text_reading_timeout_s=0.2) == "TIMEOUT"
    assert failure(dead) == "UNREACHABLE"


@pytest.mark.parametrize("answer", [
    MARK, f'{{"text": "{MARK}"}}', f'["{MARK}"]', f'"{MARK}"', f'{{"errorCode": 500, "errorMsg": "{MARK}"}}', f'{{"result": {{"ocrResults": ["{MARK}"]}}}}'])
def test_an_answer_of_another_shape_leaves_only_a_code(answer):
    with reading_server() as server:
        server.answer = answer.encode()
        assert failure(server.url) == "BAD_ANSWER"
        server.answer = b"\xff\xfe" + answer.encode()
        assert failure(server.url) == "BAD_ANSWER"


@pytest.mark.parametrize("texts, corners", [
    ([MARK, 1], [[[0, 0], [9, 0], [9, 9], [0, 9]]] * 2), ([MARK], []), ([MARK], [[["가", 0]] * 4]), (MARK, None)])
def test_pieces_of_another_shape_leave_only_a_code(texts, corners):
    with reading_server() as server:
        server.finds(texts, corners)
        assert failure(server.url) == "BAD_ANSWER"


def test_a_refusal_leaves_only_a_code():
    with reading_server() as server:
        for status, code, job in ((500, "SERVER_ERROR", "TEMP"), (503, "SERVER_ERROR", "TEMP"), (422, "REFUSED", "OPS"), (404, "REFUSED", "OPS")):
            server.status, server.answer = status, MARK.encode()
            assert failure(server.url) == code and ReadFailed(code).job_code == f"{job}:TEXT_READING_{code}"
    assert {code for code in FAILURES if ReadFailed(code).job_code.startswith("TEMP:")} == {"BUSY", "TIMEOUT", "UNREACHABLE", "SERVER_ERROR"}


def test_an_endless_answer_is_cut():
    with reading_server() as server:
        server.says("가" * client_module.ANSWER_MAX)
        assert failure(server.url) == "BAD_ANSWER"


def test_a_picture_waits_for_a_slot_only_so_long():
    async def go():
        with reading_server() as server:
            reader = text_reader(TextReadingSettings(text_reading_origin=server.url, text_reading_timeout_s=0.1, text_reading_max_concurrency=1))
            async with reader.slot(), asyncio.timeout(1):
                with pytest.raises(ReadFailed, match="BUSY"):
                    async with reader.slot():
                        pass
            async with reader.slot():  # 돌려받은 자리
                pass
            await reader.close()
    asyncio.run(go())


def asked(origin: str) -> str | None:
    """답하는지 물은 결과의 코드."""
    async def go():
        reader = text_reader(TextReadingSettings(text_reading_origin=origin))
        try:
            await reader.check()
        finally:
            await reader.close()
    try:
        asyncio.run(go())
    except ReadFailed as failed:
        return failed.code


@pytest.mark.parametrize("status, code", [(200, None), (404, None), (302, None), (401, None), (500, "SERVER_ERROR"), (503, "SERVER_ERROR")])
def test_asking_whether_the_server_answers_sends_no_picture(status, code):
    with reading_server() as server:
        server.health = status
        assert asked(server.url) == code and server.received == [] and server.asked == ["/health"]
    assert asked(server.url) == "UNREACHABLE"
