"""Offline synthetic input export and result verification for LLM evaluation modes.

PYTHONPATH=apps python scripts/eval_llm_modes.py emit MODE > inputs.json
PYTHONPATH=apps python scripts/eval_llm_modes.py check MODE result.json [--turn EVENT_ID]

OpenAI batch inputs and both batch result files use JSONL. Other modes use JSON.
Use the same synthetic system/user text and schema in the provider's Playground.
In an isolated OpenAI Agents SDK environment, construct Agent with instructions,
model and tools from the export, output_type=LLMAnswer, and call Runner.run with
the exported input and RunConfig(tracing_disabled=True). Export final_output as
JSON. For Claude Agent SDK pass the exported prompt and ClaudeAgentOptions in an
empty working directory with an isolated account environment and SDK support
for empty setting_sources (Python SDK newer than 0.1.59), and export the final
ResultMessage as JSON. For Managed
Agents use a dedicated session with the exported tool-free agent options. Capture
complete events for that session, including the acknowledged user.message and
terminal session event. Pass that user.message ID as --turn. Sessions and batch
artifacts use the evaluation account's retention and deletion process.
This command only
generates synthetic files and validates saved results.
"""
import argparse
import json
from datetime import date
from pathlib import Path
from uuid import UUID

from anthropic import transform_schema
from openai.lib._parsing import type_to_response_format_param

from rag_api.knowledge_engine.types import DocMeta, RetrievedChunk
from rag_api.qa.service import LLMAnswer, messages, validate
from rag_api.shared.config import Config
from rag_api.shared.llm import anthropic_messages
from rag_api.shared.llm_options import request_options

OPENAI_MODEL = "gpt-4.1-mini"
CLAUDE_MODEL = "claude-sonnet-4-5"
CASES = {"synthetic-amber": "호박색", "synthetic-blue": "파란색"}
MODES = ("openai-batch", "claude-batch", "openai-playground", "claude-playground",
         "openai-agent", "claude-agent", "claude-managed")


class InvalidResult(ValueError):
    pass


def chunk_id(case: str) -> str:
    return f"{case}::v1.0::c001"


def example(case: str) -> list[dict]:
    today = date(2026, 1, 1)
    meta = DocMeta(case, "가상의 신호 규칙", "v1.0", "official_policy", 1, "COMMON", today, UUID(int=1), "D")
    evidence = [RetrievedChunk(chunk_id(case), "제1조", f"모의 신호등의 점검 색상은 {CASES[case]}입니다.", [], meta)]
    return messages(evidence, "모의 신호등의 점검 색상은 무엇인가요?", today, [], [])


def provider_body(mode: str, prompt: list[dict]) -> dict:
    claude = mode.startswith("claude")
    cfg = Config(database_url="synthetic", llm_provider="anthropic" if claude else "openai",
                 llm_options_profile="sampling", llm_model=CLAUDE_MODEL if claude else OPENAI_MODEL, llm_api_key="synthetic-fixture")
    opts = request_options(cfg)
    if claude:
        system, turns = anthropic_messages(prompt)
        return dict(model=cfg.llm_model, system=system, messages=turns, **opts,
                    output_config={"format": {"type": "json_schema", "schema": transform_schema(LLMAnswer)}})
    return dict(model=cfg.llm_model, messages=prompt, **opts,
                response_format=type_to_response_format_param(LLMAnswer))


def emit(mode):
    if mode.endswith("-batch"):
        rows = []
        for case in CASES:
            body = provider_body(mode, example(case))
            if mode == "openai-batch":
                rows.append(dict(custom_id=case, method="POST", url="/v1/chat/completions", body=body))
            else:
                rows.append(dict(custom_id=case, params=body))
        return rows if mode == "openai-batch" else {"requests": rows}
    prompt = example(next(iter(CASES)))
    if mode.endswith("-playground"):
        return provider_body(mode, prompt)
    system, turns = anthropic_messages(prompt)
    user = turns[0]["content"]
    schema = LLMAnswer.model_json_schema()
    if mode == "openai-agent":
        return {"instructions": system, "input": user, "model": OPENAI_MODEL, "tools": [],
                "output_schema": schema, "run_config": {"tracing_disabled": True}}
    if mode == "claude-agent":
        return {"prompt": user, "options": {"system_prompt": system, "model": CLAUDE_MODEL,
                "output_format": {"type": "json_schema", "schema": schema}, "max_turns": 1,
                "tools": [], "setting_sources": [], "mcp_servers": {}, "permission_mode": "dontAsk",
                "env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "0"}}}
    return {"agent": {"name": "Synthetic answer format check", "model": CLAUDE_MODEL, "system": system,
                      "tools": [], "mcp_servers": [], "skills": []},
            "events": [{"type": "user.message", "content": [{"type": "text",
                        "text": f"{user}\nReturn only JSON matching {json.dumps(schema, ensure_ascii=False)}"}]}]}


def answer_status(payload, case) -> str:
    answer = LLMAnswer.model_validate_json(payload) if isinstance(payload, str) else LLMAnswer.model_validate(payload)
    if answer.status != "answered":
        return "insufficient"
    kept = validate(answer.answer, [chunk_id(case)])
    return "ok" if kept and len(kept) == len(answer.answer) else "invalid_citations"


def text_blocks(content):
    if not content or any(block["type"] != "text" for block in content):
        raise InvalidResult("invalid_content")
    return "".join(block["text"] for block in content)


def batch_status(mode, row, case):
    if mode == "claude-batch":
        result = row["result"]
        status = result["type"]
        if status != "succeeded":
            return status if status in {"errored", "canceled", "expired"} else "invalid_result"
        message = result["message"]
        if message["stop_reason"] != "end_turn":
            return "incomplete"
        return answer_status(text_blocks(message["content"]), case)
    if row.get("error") is not None:
        code = row["error"].get("code")
        return {"batch_expired": "expired", "batch_cancelled": "canceled"}.get(code, "provider_failed")
    response = row["response"]
    status = response["status_code"]
    if status != 200:
        return f"provider_http_{status}" if isinstance(status, int) else "invalid_result"
    choice = response["body"]["choices"][0]
    if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
        return "incomplete"
    return answer_status(choice["message"]["content"], case)


def check_batch(mode, rows):
    result, unexpected = {}, 0
    for row in rows:
        case = row.get("custom_id") if isinstance(row, dict) else None
        if not isinstance(case, str) or case not in CASES:
            unexpected += 1
        elif case in result:
            result[case] = "duplicate"
        else:
            result[case] = checked(lambda: batch_status(mode, row, case))
    return {"cases": {case: result.get(case, "missing") for case in CASES}, "unexpected": unexpected}


def managed_payload(events, turn):
    active, final = False, None
    for event in events:
        kind = event["type"]
        if kind == "user.message":
            if active:
                raise InvalidResult("overlapping_turn")
            active = event["id"] == turn
        if not active:
            continue
        if kind in {"session.error", "user.interrupt", "session.status_terminated"}:
            raise InvalidResult("session_failed")
        if kind in {"agent.tool_use", "agent.custom_tool_use", "agent.mcp_tool_use", "agent.tool_confirmation"}:
            raise InvalidResult("tool_activity")
        if kind == "agent.message":
            final = event["content"]
        if kind == "session.status_idle":
            if event["stop_reason"]["type"] != "end_turn" or final is None:
                raise InvalidResult("incomplete")
            return text_blocks(final)
    raise InvalidResult("missing_terminal" if active else "missing_turn")


def checked(check):
    try:
        return check()
    except InvalidResult as exc:
        return str(exc)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return "invalid_result"


def check_single(mode, result, turn=None):
    def evaluate():
        payload = result
        if mode == "claude-managed":
            payload = managed_payload(result, turn)
        if mode == "claude-agent":
            if result["subtype"] != "success" or result["is_error"] or result.get("structured_output") is None:
                return "incomplete"
            payload = result["structured_output"]
        return answer_status(payload, next(iter(CASES)))
    return checked(evaluate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("emit", "check"))
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("result", nargs="?", type=Path)
    parser.add_argument("--turn", help="acknowledged user.message ID for a Managed Agents session")
    args = parser.parse_args()
    if args.command == "emit":
        data = emit(args.mode)
        if args.mode == "openai-batch":
            for row in data:
                print(json.dumps(row, ensure_ascii=False))
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if args.result is None or (args.mode == "claude-managed" and not args.turn):
        parser.error("check requires a result file; claude-managed also requires --turn")
    try:
        raw = args.result.read_text(encoding="utf-8")
        if args.mode.endswith("-batch"):
            result = check_batch(args.mode, [json.loads(line) for line in raw.splitlines() if line.strip()])
            ok = not result["unexpected"] and all(status == "ok" for status in result["cases"].values())
        else:
            result = {"status": check_single(args.mode, json.loads(raw), args.turn)}
            ok = result["status"] == "ok"
    except (ValueError, OSError):
        result, ok = {"status": "invalid_input_file"}, False
    print(json.dumps(result))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
