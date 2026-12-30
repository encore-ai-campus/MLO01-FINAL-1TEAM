"""운영 로그 JSON 한 줄(architecture.md 7.4): 공통 필드, 예외, 넣지 않은 필드는 없음."""
import json
import logging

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
