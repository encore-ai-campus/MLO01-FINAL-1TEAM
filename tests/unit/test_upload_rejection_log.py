"""올리기의 형식 검증 오류는 운영 로그에 한 줄만 남기고 감사에는 남기지 않음(16차 회신 2절 #1)."""
import json
import logging

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from test_ingestion import DOC, URL, act_as, make_app, who

from rag_pipeline.config import Config
from rag_shared.errors import ApiError, install_error_handlers
from rag_shared.internal_http import SETTINGS_SYNC_PATH, SETTINGS_SYNC_TOKEN_HEADER
from rag_shared.logs import JsonFormatter

OVER = b"a" * (11 * 1024 * 1024)  # 기본 상한 10MiB 를 넘김
NAME = "secret-name.md"


@pytest.fixture
def app():
    app = make_app()
    act_as(app, who())
    return app


def rejected(caplog) -> list[dict]:
    return [json.loads(JsonFormatter("rag_pipeline").format(r)) for r in caplog.records if getattr(r, "event", None) == "ingest.rejected"]


def send(app, data: bytes, **form):
    return TestClient(app).post(URL, files={"file": (NAME, data)}, data={"mode": "new", **form})


@pytest.mark.parametrize("data, form, status, code", [
    (DOC.replace("dept_owner: FIN\n", "").replace("source_tier: 1\n", "").encode(), {}, 422,
     "DATA:MISSING_FIELD:dept_owner DATA:MISSING_FIELD:source_tier"),
    (DOC.encode(), {"mode": "sideways"}, 422, "DATA:INVALID_VALUE:mode"),
    (DOC.encode(), {"reason": "카드 4111-1111-1111-1111"}, 400, "DATA:PII_IN_REASON:card_number"),
    (b"\xff\xfe", {}, 422, "DATA:INVALID_VALUE:file"),
    (OVER, {}, 413, "VALIDATION_FAILED"),
])
def test_one_line_with_the_trace_id_the_status_and_the_codes_only(app, caplog, data, form, status, code):
    caplog.set_level(logging.INFO)
    res = send(app, data, **form)
    assert res.status_code == status, res.text
    (line,) = rejected(caplog)
    assert (line["code"], line["level"], str(status) in line["msg"]) == (code, "info", True)
    assert line["trace_id"].startswith("adm-") and (status == 413 or line["trace_id"] == res.json()["error"]["trace_id"])
    assert set(line) == {"ts", "level", "app", "logger", "msg", "event", "trace_id", "code"}
    text = json.dumps(line, ensure_ascii=False)
    assert not any(value in text for value in (NAME, "지출결의서", "4111-1111", str(who().user_id)))
    assert app.state.intake.denied == []


def test_a_body_sent_in_pieces_over_the_limit_is_logged_too(app, caplog):
    caplog.set_level(logging.INFO)
    head = (b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.md"\r\n\r\n')
    pieces = (part for part in (head, *(OVER[i:i + 2 ** 20] for i in range(0, len(OVER), 2 ** 20))))
    res = TestClient(app).post(URL, content=pieces, headers={"content-type": "multipart/form-data; boundary=x"})
    assert res.status_code == 413 and [line["code"] for line in rejected(caplog)] == ["VALIDATION_FAILED"]


def test_a_broken_form_is_logged(app, caplog):
    caplog.set_level(logging.INFO)
    res = TestClient(app).post(URL, content=b"x", headers={"content-type": "multipart/form-data"})
    assert res.status_code == 400 and len(rejected(caplog)) == 1


def test_accepted_refused_and_other_paths_are_not_logged(app, caplog):
    caplog.set_level(logging.INFO)
    assert send(app, DOC.encode()).status_code == 409  # 있는 문서 ID
    assert send(app, DOC.replace("IT-FIN-008", "IT-FIN-010").encode()).status_code == 202
    act_as(app, who("DEPT_MANAGER", "HR"))
    assert send(app, DOC.replace("IT-FIN-008", "IT-FIN-011").encode()).status_code == 403
    assert TestClient(app).get(f"{URL}/none").status_code in (403, 404)
    assert rejected(caplog) == []


def test_the_shared_handler_only_tells_the_app_that_an_error_went_out(caplog):
    """무엇을 남길지는 앱이 정함. 알릴 곳을 주지 않은 앱(APP)은 전과 같음."""
    caplog.set_level(logging.INFO)
    told = []
    for listen in ({}, {"on_error": lambda request, status, codes: told.append((request.url.path, status, codes))}):
        app = FastAPI()
        install_error_handlers(app, lambda request: "t-1", **listen)

        @app.post("/a")
        async def refuse():
            raise ApiError(422, "VALIDATION_FAILED", "글", {"issues": ["DATA:X", "DATA:Y"]})
        assert [TestClient(app).post(p).status_code for p in ("/a", "/none")] == [422, 404]
    assert told == [("/a", 422, ["DATA:X", "DATA:Y"]), ("/none", 404, ["NOT_FOUND"])] and rejected(caplog) == []


def test_the_internal_path_of_the_same_app_is_not_logged(app, caplog):
    caplog.set_level(logging.INFO)
    app.state.cfg = Config("x", "raw", pipe_settings_sync_token="t" * 40)
    res = TestClient(app).post(SETTINGS_SYNC_PATH, json={"op": "wrong"}, headers={SETTINGS_SYNC_TOKEN_HEADER: "t" * 40})
    assert res.status_code == 422 and rejected(caplog) == []
