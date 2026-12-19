"""scripts/eval_ragas.py 단위 시험 (네트워크·ragas 패키지 없이 mock 스코어러로 검증)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import eval_ragas


def _record(
    case_id: str = "GQA-DEP-001",
    *,
    result: str = "answered",
    behavior: str = "answer_with_citation",
    security_levels=None,
    expected_docs=None,
    expected_security_levels=None,
    question: str = "법인카드 정산 기한은 언제인가요?",
    answer_text: str = "매월 5영업일까지 정산해야 합니다.",
    contexts=None,
    reference: str = "매월 5영업일 이내 정산",
) -> dict:
    return {
        "key": f"main:{case_id}",
        "id": case_id,
        "behavior": behavior,
        "question": question,
        "answer_text": answer_text,
        "contexts": ["법인카드 사용분은 매월 5영업일까지 정산합니다."] if contexts is None else contexts,
        "reference": reference,
        "expected_docs": ["IT-FIN-001"] if expected_docs is None else expected_docs,
        "result": result,
        "security_levels": ["C"] if security_levels is None else security_levels,
        "expected_security_levels": ["C"] if expected_security_levels is None else expected_security_levels,
    }


def _cfg() -> eval_ragas.JudgeConfig:
    return eval_ragas.JudgeConfig(
        provider="anthropic",
        model="claude-test-judge",
        api_key="sk-secret-do-not-leak",
        embed_base_url="http://127.0.0.1:11535/v1",
        embed_model="kure-v3-q8",
        embed_api_key="embed-secret-do-not-leak",
    )


def test_fail_closed_grade_a_and_unknown_guard():
    # 정상 B/C/D 문항 통과
    assert eval_ragas.check_egress_eligibility(_record(security_levels=["B", "C", "D"], expected_security_levels=["B"])) == (True, None)
    # expected_docs 가 비어 있을 때 security_levels 만 정상이어도 통과
    assert eval_ragas.check_egress_eligibility(_record(expected_docs=[], expected_security_levels=[])) == (True, None)
    # 비-answered 는 별도 스킵
    assert eval_ragas.check_egress_eligibility(_record(result="insufficient_evidence")) == (False, "not_answered")
    assert eval_ragas.check_egress_eligibility(_record(result="fallback_excerpts")) == (False, "not_answered")

    # A급·빈 배열·None·미상·expected 불일치는 모두 fail-closed 차단
    blocked_cases = [
        _record(security_levels=["A"]),
        _record(security_levels=["C", "A"]),
        _record(security_levels=[]),
        _record(security_levels=[None]),
        _record(security_levels=["UNKNOWN"]),
        _record(expected_docs=["DOC-A"], expected_security_levels=["A"]),
        _record(expected_docs=["DOC-A"], expected_security_levels=[None]),
        _record(expected_docs=["DOC-A", "DOC-B"], expected_security_levels=["C"]),  # 길이 불일치
        _record(expected_docs=["DOC-A"], expected_security_levels=[]),
        _record(expected_docs=[], expected_security_levels=["A"]),
    ]
    for rec in blocked_cases:
        assert eval_ragas.check_egress_eligibility(rec) == (False, "grade_a_or_unknown"), rec


def test_outside_repo_rejects_paths_inside_repository(tmp_path):
    assert eval_ragas.outside_repo(tmp_path / "ragas.jsonl") == tmp_path / "ragas.jsonl"
    with pytest.raises(SystemExit, match="저장소 안"):
        eval_ragas.outside_repo(eval_ragas.REPO / "eval" / "ragas.jsonl")
    with pytest.raises(SystemExit, match="저장소 안"):
        eval_ragas.outside_repo(eval_ragas.REPO)


def test_resolve_judge_config_fallback_and_embed_port_guard():
    env = {
        "LLM_PROVIDER": "anthropic",
        "LLM_MODEL": "claude-haiku-test",
        "LLM_API_KEY": "sk-fallback-secret",
        "EMBED_BASE_URL": "http://127.0.0.1:11535/v1",
        "EMBED_MODEL": "kure-v3-q8",
    }
    cfg = eval_ragas.resolve_judge_config(env)
    assert (cfg.provider, cfg.model, cfg.embed_model) == ("anthropic", "claude-haiku-test", "kure-v3-q8")
    assert "sk-fallback-secret" not in repr(cfg)

    # RAGAS_LLM_* 우선
    override = eval_ragas.resolve_judge_config({
        **env,
        "RAGAS_LLM_PROVIDER": "openai",
        "RAGAS_LLM_MODEL": "gpt-4o-mini",
        "RAGAS_LLM_API_KEY": "sk-override-secret",
    })
    assert (override.provider, override.model) == ("openai", "gpt-4o-mini")
    assert "sk-override-secret" not in repr(override)

    # 11434 포트 · 비-루프백 임베딩 · 비상용 공급자 거부
    with pytest.raises(ValueError, match="11434"):
        eval_ragas.resolve_judge_config({**env, "EMBED_BASE_URL": "http://127.0.0.1:11434/v1"})
    with pytest.raises(ValueError, match="루프백"):
        eval_ragas.resolve_judge_config({**env, "EMBED_BASE_URL": "https://api.openai.com/v1"})
    with pytest.raises(ValueError, match="공급자"):
        eval_ragas.resolve_judge_config({**env, "LLM_PROVIDER": "compatible"})


def test_evaluate_file_excludes_grade_a_caches_and_writes_text_free_summary(tmp_path):
    inp = tmp_path / "ragas_input.jsonl"
    out = tmp_path / "ragas_summary.json"
    cache = tmp_path / "ragas_cache.jsonl"

    secret_q = "비밀-질문-원문-노출금지"
    secret_a = "비밀-답변-원문-노출금지"
    secret_ctx = "비밀-근거-청크-노출금지"
    records = [
        _record("Q-OK-1", behavior="answer_with_citation", question=secret_q, answer_text=secret_a,
                contexts=[secret_ctx], reference="핵심포인트1\n핵심포인트2"),
        _record("Q-OK-2", behavior="answer_with_step_graph", reference="단계1\n단계2"),
        _record("Q-GRADE-A", security_levels=["A"]),
        _record("Q-EXP-A", security_levels=["C"], expected_security_levels=["A"]),
        _record("Q-UNKNOWN", security_levels=[]),
        _record("Q-INSUFF", result="insufficient_evidence", security_levels=[]),
    ]
    inp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    called: list[str] = []

    async def mock_scorer(rec):
        called.append(rec["id"])
        assert "A" not in rec["security_levels"] and "A" not in rec["expected_security_levels"]
        if rec["id"] == "Q-OK-1":
            assert rec["reference"] == "핵심포인트1\n핵심포인트2"
            return {"faithfulness": 0.9, "answer_relevancy": 0.8, "context_precision": 1.0, "context_recall": 0.7}
        return {"faithfulness": 0.5, "answer_relevancy": 0.6, "context_precision": 0.4, "context_recall": 0.3}

    summary = asyncio.run(
        eval_ragas.evaluate_file(inp, out, cache_path=cache, concurrency=2, cfg=_cfg(), scorer=mock_scorer)
    )
    assert sorted(called) == ["Q-OK-1", "Q-OK-2"]
    assert summary["counts"]["total_records"] == 6
    assert summary["counts"]["eligible"] == 2
    assert summary["counts"]["evaluated"] == 2
    assert summary["counts"]["grade_a_or_unknown_excluded_count"] == 3
    assert summary["grade_a_or_unknown_excluded_ids"] == ["Q-EXP-A", "Q-GRADE-A", "Q-UNKNOWN"]
    assert summary["counts"]["not_answered_skipped"] == 1
    assert summary["overall"] == {
        "faithfulness": 0.7,
        "answer_relevancy": 0.7,
        "context_precision": 0.7,
        "context_recall": 0.5,
    }
    assert summary["by_behavior"]["answer_with_citation"]["faithfulness"] == 0.9
    assert summary["by_behavior"]["answer_with_step_graph"]["faithfulness"] == 0.5
    assert summary["low_scoring"]["faithfulness"][0]["id"] == "Q-OK-2"
    assert summary["meta"]["reference_basis"] == "expected_answer_points"

    # 출력 JSON 에 원문·비밀키 0건
    raw_out = out.read_text(encoding="utf-8")
    for forbidden in (secret_q, secret_a, secret_ctx, "핵심포인트1", "sk-secret-do-not-leak", "embed-secret-do-not-leak"):
        assert forbidden not in raw_out

    # 동일 입력 재실행 시 캐시 100% 적중(스코어러 0회 호출)
    called.clear()
    summary2 = asyncio.run(
        eval_ragas.evaluate_file(inp, out, cache_path=cache, limit=1, cfg=_cfg(), scorer=mock_scorer)
    )
    assert called == []
    assert summary2["counts"]["evaluated"] == 1
    assert summary2["counts"]["cached_hits"] == 1


def test_evaluate_file_rejects_in_repo_input_or_cache(tmp_path):
    out = tmp_path / "out.json"
    with pytest.raises(SystemExit, match="저장소 안"):
        asyncio.run(eval_ragas.evaluate_file(eval_ragas.REPO / "bad.jsonl", out, cfg=_cfg()))
    inp = tmp_path / "ok.jsonl"
    inp.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="저장소 안"):
        asyncio.run(eval_ragas.evaluate_file(inp, out, cache_path=eval_ragas.REPO / "cache.jsonl", cfg=_cfg()))
