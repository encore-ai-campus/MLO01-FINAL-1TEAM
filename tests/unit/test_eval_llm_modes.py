"""Synthetic exports and local adjudication for each supported evaluation mode."""
import json

import pytest

import eval_llm_modes as modes


def answer(case):
    return {"status": "answered", "answer": [{"text": "합성 답변", "citations": [modes.chunk_id(case)]}]}


def text(case):
    return {"type": "text", "text": json.dumps(answer(case), ensure_ascii=False)}


@pytest.mark.parametrize("mode", modes.MODES)
def test_export_uses_synthetic_inputs_and_shared_schema(mode):
    data = modes.emit(mode)
    material = json.dumps(data, ensure_ascii=False)
    assert "모의 신호등의 점검 색상" in material and "synthetic-amber::v1.0::c001" in material
    assert "LLMAnswer" in material or "json_schema" in material
    if mode == "openai-batch":
        assert all(set(row) == {"custom_id", "method", "url", "body"} and row["url"] == "/v1/chat/completions"
                   and row["body"]["store"] is False for row in data)
        assert {row["custom_id"] for row in data} == set(modes.CASES)
    if mode == "claude-batch":
        assert {row["custom_id"] for row in data["requests"]} == set(modes.CASES)
        assert all(row["params"]["messages"][0]["role"] == "user" for row in data["requests"])
    if mode == "openai-agent":
        assert data["tools"] == [] and data["run_config"]["tracing_disabled"] is True
    if mode == "claude-agent":
        assert data["options"]["tools"] == data["options"]["setting_sources"] == []
        assert data["options"]["mcp_servers"] == {}
    if mode == "claude-managed":
        assert data["agent"]["tools"] == [] and data["agent"]["mcp_servers"] == []


def batch_result(mode, case):
    if mode == "claude-batch":
        return {"custom_id": case, "result": {"type": "succeeded",
                "message": {"stop_reason": "end_turn", "content": [text(case)]}}}
    return {"custom_id": case, "response": {"status_code": 200, "body": {
        "choices": [{"finish_reason": "stop", "message": {"content": text(case)["text"], "refusal": None}}]}},
            "error": None}


@pytest.mark.parametrize("mode", ("openai-batch", "claude-batch"))
def test_batch_reorders_results_and_records_failure_missing_and_duplicates(mode):
    amber, blue = modes.CASES
    a, b = (batch_result(mode, case) for case in modes.CASES)
    out = modes.check_batch(mode, [b, a])
    assert out == {"cases": {amber: "ok", blue: "ok"}, "unexpected": 0}
    if mode == "openai-batch":
        failed = {"custom_id": amber, "error": {"code": "batch_expired", "message": "synthetic raw error"}}
    else:
        failed = {"custom_id": amber, "result": {"type": "expired"}}
    out = modes.check_batch(mode, [failed, {"custom_id": "other"}])
    assert out == {"cases": {amber: "expired", blue: "missing"}, "unexpected": 1}
    assert modes.check_batch(mode, [failed, a, b])["cases"][amber] == "duplicate"
    a["custom_id"] = blue
    assert modes.check_batch(mode, [a])["cases"][blue] == "invalid_citations"


@pytest.mark.parametrize("mode", ("openai-playground", "claude-playground", "openai-agent", "claude-agent"))
def test_playground_and_sdk_result_check(mode):
    payload = answer(next(iter(modes.CASES)))
    data = ({"subtype": "success", "is_error": False, "structured_output": payload}
            if mode == "claude-agent" else payload)
    assert modes.check_single(mode, data) == "ok"
    payload["answer"][0]["citations"] = ["not-in-input"]
    assert modes.check_single(mode, data) == "invalid_citations"
    if mode == "claude-agent":
        assert modes.check_single(mode, data | {"is_error": True}) == "incomplete"


def test_managed_requires_the_acknowledged_turn_and_terminal_event():
    case = next(iter(modes.CASES))
    start = {"type": "user.message", "id": "user-event"}
    answer_event = {"type": "agent.message", "content": [text(case)]}
    terminal = {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}}
    assert modes.check_single("claude-managed", [terminal, start, answer_event, terminal], "user-event") == "ok"
    assert modes.check_single("claude-managed", [start, answer_event], "user-event") == "missing_terminal"
    assert modes.check_single("claude-managed", [start, answer_event, terminal], "wrong-event") == "missing_turn"
    assert modes.check_single("claude-managed", [start, answer_event, {"type": "session.error"}], "user-event") == "session_failed"
    assert modes.check_single("claude-managed", [start, answer_event, {"type": "agent.custom_tool_use"}, terminal],
                              "user-event") == "tool_activity"
    pending = {"type": "session.status_idle", "stop_reason": {"type": "requires_action"}}
    assert modes.check_single("claude-managed", [start, answer_event, pending], "user-event") == "incomplete"
