"""scripts/eval_ragas.py 단위 시험 (네트워크·ragas 패키지 없이 mock 스코어러로 검증)."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

try:
    import pytest
except ImportError:  # tools/eval-venv(Python 3.12) 는 unittest 만으로 실 ragas 연동 시험 실행
    pytest = None  # type: ignore[assignment]
import yaml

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


def _cfg(*, model: str = "claude-test-judge", llm_thinking: str = "disabled") -> eval_ragas.JudgeConfig:
    return eval_ragas.JudgeConfig(
        provider="anthropic",
        model=model,
        api_key="sk-secret-do-not-leak",
        embed_base_url="http://127.0.0.1:11535/v1",
        embed_model="kure-v3-q8",
        embed_api_key="embed-secret-do-not-leak",
        llm_thinking=llm_thinking,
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

    # 채점 모델을 따로 정하면 답변 모델의 생각 모드를 물려받지 않음: 끌 수 없는 모델은 disabled 를 거절함
    thinking = lambda **more: eval_ragas.resolve_judge_config({**env, "LLM_THINKING": "disabled", **more}).llm_thinking
    assert [thinking(), thinking(RAGAS_LLM_MODEL="claude-sonnet-5-6"), thinking(RAGAS_LLM_MODEL="claude-sonnet-5-6", RAGAS_LLM_THINKING="adaptive")] == ["disabled", "", "adaptive"]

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
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, metrics=eval_ragas.LEGACY_METRICS, concurrency=2, cfg=_cfg(), scorer=mock_scorer
        )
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
    assert summary["meta"]["answers_sha"] == hashlib.sha256(inp.read_bytes()).hexdigest()
    assert summary["meta"]["code_sha"] and summary["meta"]["golden_sha"] is None

    # 출력 JSON 에 원문·비밀키 0건
    raw_out = out.read_text(encoding="utf-8")
    for forbidden in (secret_q, secret_a, secret_ctx, "핵심포인트1", "sk-secret-do-not-leak", "embed-secret-do-not-leak"):
        assert forbidden not in raw_out

    # 동일 입력 재실행 시 캐시 100% 적중(스코어러 0회 호출)
    called.clear()
    summary2 = asyncio.run(
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, metrics=eval_ragas.LEGACY_METRICS, limit=1, cfg=_cfg(), scorer=mock_scorer
        )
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


def test_parse_metrics_defaults_subset_and_rejects_unknown():
    assert eval_ragas.parse_metrics(None) == eval_ragas.ALL_METRICS
    assert eval_ragas.parse_metrics("all") == eval_ragas.ALL_METRICS
    assert eval_ragas.parse_metrics("answer_point_coverage,factual_correctness_f1") == (
        "factual_correctness_f1",
        "answer_point_coverage",
    )
    with pytest.raises(ValueError, match="알 수 없는"):
        eval_ragas.parse_metrics("faithfulness,bogus_metric")
    with pytest.raises(ValueError, match="최소 1개"):
        eval_ragas.parse_metrics([])


def test_factual_correctness_single_pass_and_empty_reference():
    """FactualCorrectness 단일 패스(decompose 2 + verify 2)로 f1·recall 동시 산출 및 빈 reference None."""
    calls: list[tuple[str, str]] = []

    class _MockFC:
        async def decompose_claims(self, text: str, callbacks):
            calls.append(("decompose", text))
            if text == "답변 원문":
                return ["주장1", "주장2", "부연1", "부연2"]
            return ["기준1", "기준2"]

        async def verify_claims(self, *, premise: str, hypothesis_list: list[str], callbacks):
            calls.append(("verify", premise))
            if premise == "기준 원문":
                # 4개 답변 주장 중 2개만 reference 와 직접 대응(부연 2개는 FP), TP=2, FP=2
                return [True, True, False, False]
            # 2개 reference 주장 모두 답변이 포함 -> FN=0
            return [True, True]

    scores = asyncio.run(eval_ragas.score_factual_correctness_pair(_MockFC(), "답변 원문", "기준 원문"))
    assert len(calls) == 4  # 추가 LLM 호출 0회
    assert scores["factual_correctness_recall"] == 1.0
    assert scores["factual_correctness_f1"] == round(2 * 0.5 * 1.0 / 1.5, 6)

    # reference 가 비어 있으면 LLM 호출 0회, 둘 다 None
    calls.clear()
    empty = asyncio.run(eval_ragas.score_factual_correctness_pair(_MockFC(), "답변 원문", "   "))
    assert calls == []
    assert empty == {"factual_correctness_f1": None, "factual_correctness_recall": None}


def test_answer_point_coverage_golden_mapping_retries_and_validation(tmp_path):
    """AnswerPointCoverage: --golden 우선 매핑 · JSON 엄격 검증 · 3회 재시도 · 조용한 0.0 금지."""
    golden = tmp_path / "golden.yaml"
    golden.write_text(yaml.safe_dump({
        "cases": [
            {"id": "Q1", "expected_answer_points": ["골든 포인트 A", "골든 포인트 B"]},
            {"id": "Q-EMPTY", "expected_answer_points": []},
        ]
    }, allow_unicode=True), encoding="utf-8")
    gmap = eval_ragas.load_golden_answer_points(golden)

    # 1) 레코드 expected_answer_points 최우선, 2) 없으면 --golden ID, 3) 없으면 reference 줄바꿈
    assert eval_ragas.resolve_answer_points({"id": "Q1", "expected_answer_points": ["직접1"], "reference": "r1\nr2"}, gmap) == ["직접1"]
    assert eval_ragas.resolve_answer_points({"id": "Q1", "reference": "r1\nr2"}, gmap) == ["골든 포인트 A", "골든 포인트 B"]
    assert eval_ragas.resolve_answer_points({"id": "Q-NO-GOLD", "reference": "폴백1\n폴백2"}, gmap) == ["폴백1", "폴백2"]
    assert eval_ragas.resolve_answer_points({"id": "Q-EMPTY", "reference": ""}, gmap) == []

    # 엄격 파싱: 순서 뒤섞여도 0..N-1 유일하면 정렬 복원, 코드펜스 허용
    assert eval_ragas.parse_point_coverage_response(
        '```json\n{"results": [{"index": 1, "covered": false}, {"index": 0, "covered": true}]}\n```', 2
    ) == [True, False]
    for bad in (
        '{"results": [{"index": 0, "covered": true}]}',                                     # 길이 불일치
        '{"results": [{"index": 0, "covered": true}, {"index": 0, "covered": false}]}',     # 중복 index
        '{"results": [{"index": 1, "covered": true}, {"index": 2, "covered": false}]}',     # 범위 밖 1-based
        '{"results": [{"index": true, "covered": true}, {"index": 0, "covered": false}]}',  # bool index
        '{"results": [{"index": 0, "covered": "yes"}, {"index": 1, "covered": false}]}',    # 비-bool covered
        "not json at all",
    ):
        with pytest.raises((ValueError, json.JSONDecodeError)):
            eval_ragas.parse_point_coverage_response(bad, 2)

    # 1~2회 불일치 후 3회차 성공(Anthropic thinking+text 블록 형식 포함)
    attempts = 0

    async def flaky_llm(_prompt: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return SimpleNamespace(content='{"results": [{"index": 0, "covered": true}]}')  # 길이 부족
        if attempts == 2:
            return SimpleNamespace(content="malformed")
        return SimpleNamespace(content=[
            {"type": "thinking", "thinking": "internal"},
            {"type": "text", "text": '{"results": [{"index": 0, "covered": true}, {"index": 1, "covered": false}]}'},
        ])

    cov, hits = asyncio.run(
        eval_ragas.score_answer_point_coverage(flaky_llm, "질문", "답변", ["P1", "P2"], retry_delay_s=0.0)
    )
    assert attempts == 3 and cov == 0.5 and hits == [True, False]

    # 3회 연속 실패 시 조용한 0.0 금지 -> RuntimeError
    always_bad_calls = 0

    async def always_bad(_prompt: str):
        nonlocal always_bad_calls
        always_bad_calls += 1
        return SimpleNamespace(content='{"results": []}')

    with pytest.raises(RuntimeError, match="answer_point_coverage"):
        asyncio.run(eval_ragas.score_answer_point_coverage(always_bad, "질문", "답변", ["P1"], retry_delay_s=0.0))
    assert always_bad_calls == 3

    # 포인트 0개 시 LLM 미호출, (None, [])
    zero_calls = 0

    async def should_not_call(_prompt: str):
        nonlocal zero_calls
        zero_calls += 1
        return ""

    assert asyncio.run(eval_ragas.score_answer_point_coverage(should_not_call, "질문", "답변", [], retry_delay_s=0.0)) == (None, [])
    assert zero_calls == 0


def test_incremental_cache_merge_and_judge_invalidation(tmp_path):
    """증분 캐시 병합: 저장된 4지표는 부르지 않고 빠진 지표만 부름 + Judge 변경 시 무효화 + 결과에 원문 0건."""
    inp = tmp_path / "ragas_input.jsonl"
    out = tmp_path / "ragas_summary.json"
    cache = tmp_path / "ragas_cache.jsonl"
    golden = tmp_path / "golden.yaml"

    secret_pt = "비밀-기대포인트-원문-노출금지"
    rec1 = _record("Q-OK-1", reference=f"{secret_pt}\n두번째포인트")
    rec_grade_a = _record("Q-GRADE-A", security_levels=["A"], reference=secret_pt)
    inp.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in (rec1, rec_grade_a)) + "\n",
        encoding="utf-8",
    )
    golden.write_text(yaml.safe_dump({
        "cases": [{"id": "Q-OK-1", "expected_answer_points": [secret_pt, "두번째포인트"]}]
    }, allow_unicode=True), encoding="utf-8")

    cfg_disabled = _cfg(model="claude-haiku-5-5", llm_thinking="disabled")
    # 4지표만 잰 저장본
    saved_entry = {
        "key": "main:Q-OK-1",
        "id": "Q-OK-1",
        "behavior": "answer_with_citation",
        "fingerprint": eval_ragas.record_fingerprint(rec1, cfg_disabled, answer_points=[secret_pt, "두번째포인트"]),
        "scores": {
            "faithfulness": 0.9,
            "answer_relevancy": 0.8,
            "context_precision": 1.0,
            "context_recall": 0.7,
        },
        "error": None,
    }
    cache.write_text(json.dumps(saved_entry, ensure_ascii=False) + "\n", encoding="utf-8")

    seen_calls: list[tuple[str, tuple[str, ...]]] = []

    async def incremental_scorer(rec, needed_metrics):
        seen_calls.append((rec["id"], tuple(needed_metrics)))
        assert rec["id"] != "Q-GRADE-A"
        assert rec["expected_answer_points"] == [secret_pt, "두번째포인트"]
        out_scores = {}
        for m in needed_metrics:
            if m == "factual_correctness_f1":
                out_scores[m] = 0.75
            elif m == "factual_correctness_recall":
                out_scores[m] = 1.0
            elif m == "answer_point_coverage":
                out_scores[m] = 0.5
                out_scores["point_hits"] = [True, False]
            else:
                out_scores[m] = 0.6
        return out_scores

    # 1) 동일 Judge(disabled): 기존 4지표 미호출, 신규 3지표만 호출해 병합 저장
    s1 = asyncio.run(
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, golden_path=golden, cfg=cfg_disabled, scorer=incremental_scorer
        )
    )
    assert seen_calls == [("Q-OK-1", ("factual_correctness_f1", "factual_correctness_recall", "answer_point_coverage"))]
    assert s1["counts"]["partial_cache_hits"] == 1
    assert s1["counts"]["cached_hits"] == 0
    assert s1["counts"]["grade_a_or_unknown_excluded_count"] == 1
    assert s1["overall"] == {
        "faithfulness": 0.9,
        "answer_relevancy": 0.8,
        "context_precision": 1.0,
        "context_recall": 0.7,
        "factual_correctness_f1": 0.75,
        "factual_correctness_recall": 1.0,
        "answer_point_coverage": 0.5,
    }
    assert s1["items"][0]["point_hits"] == [True, False]
    # 요약 JSON·캐시 모두 기대 포인트 원문 0건
    assert secret_pt not in out.read_text(encoding="utf-8")
    assert secret_pt not in cache.read_text(encoding="utf-8")

    # 2) 동일 Judge 재실행: 7지표 전체 100% 캐시 적중 (스코어러 0회 호출)
    seen_calls.clear()
    s2 = asyncio.run(
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, golden_path=golden, cfg=cfg_disabled, scorer=incremental_scorer
        )
    )
    assert seen_calls == []
    assert s2["counts"]["cached_hits"] == 1
    assert s2["items"][0]["point_hits"] == [True, False]

    # 3) Judge llm_thinking 변경(disabled -> adaptive): 기존 캐시 절대 재사용 금지, 7지표 전체 재계산
    seen_calls.clear()
    cfg_adaptive = _cfg(model="claude-haiku-5-5", llm_thinking="adaptive")
    asyncio.run(
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, golden_path=golden, cfg=cfg_adaptive, scorer=incremental_scorer
        )
    )
    assert seen_calls == [("Q-OK-1", eval_ragas.ALL_METRICS)]

    # 4) Judge 모델 변경: 기존 캐시 절대 재사용 금지, 7지표 전체 재계산
    seen_calls.clear()
    cfg_other_model = _cfg(model="claude-sonnet-test", llm_thinking="disabled")
    asyncio.run(
        eval_ragas.evaluate_file(
            inp, out, cache_path=cache, golden_path=golden, cfg=cfg_other_model, scorer=incremental_scorer
        )
    )
    assert seen_calls == [("Q-OK-1", eval_ragas.ALL_METRICS)]


def test_failed_new_metric_does_not_write_zero_or_poison_cache(tmp_path):
    """신규 지표 3회 실패 시 조용한 0.0 금지, failed=1 기록, 캐시 오염 없이 기존 4지표 보존."""
    inp = tmp_path / "ragas_input.jsonl"
    out = tmp_path / "ragas_summary.json"
    cache = tmp_path / "ragas_cache.jsonl"
    rec1 = _record("Q-FAIL-1", reference="포인트1\n포인트2")
    inp.write_text(json.dumps(rec1, ensure_ascii=False) + "\n", encoding="utf-8")

    cfg = _cfg(model="claude-haiku-5-5", llm_thinking="disabled")
    saved_entry = {
        "key": "main:Q-FAIL-1",
        "id": "Q-FAIL-1",
        "behavior": "answer_with_citation",
        "fingerprint": eval_ragas.record_fingerprint(rec1, cfg, answer_points=["포인트1", "포인트2"]),
        "scores": {"faithfulness": 0.9, "answer_relevancy": 0.8, "context_precision": 1.0, "context_recall": 0.7},
        "error": None,
    }
    cache_before = json.dumps(saved_entry, ensure_ascii=False) + "\n"
    cache.write_text(cache_before, encoding="utf-8")

    async def failing_scorer(rec, needed_metrics):
        assert "answer_point_coverage" in needed_metrics
        await eval_ragas.score_answer_point_coverage(
            lambda _p: asyncio.sleep(0, result=SimpleNamespace(content='{"results": []}')),
            rec["question"],
            rec["answer_text"],
            rec["expected_answer_points"],
            retry_delay_s=0.0,
        )
        return {}

    s = asyncio.run(eval_ragas.evaluate_file(inp, out, cache_path=cache, cfg=cfg, scorer=failing_scorer))
    assert s["counts"]["failed"] == 1
    assert s["items"][0]["error"] == "RuntimeError"
    assert s["items"][0]["scores"]["answer_point_coverage"] is None  # 조용한 0.0 금지
    assert s["items"][0]["scores"]["faithfulness"] == 0.9
    # 실패 항목은 캐시에 추가되지 않아 기존 캐시 파일 불변
    assert cache.read_text(encoding="utf-8") == cache_before


def test_a_question_that_kept_the_answer_of_off_keeps_its_score(tmp_path):
    """넘긴 글과 답이 끔과 같으면 끔의 점수와 까닭을 그대로 쓰고, 이 조건의 저장본에도 적음. 하나라도 다르면 다시 채점."""
    called = []

    async def scorer(rec, needed):
        called.append(rec["id"])
        return {"faithfulness": 0.5 + len(called) / 10, "reasons": {"faithfulness": [{"verdict": 1, "reason": "근거에 있음"}]}}

    def score(name, records, **more):
        path = tmp_path / f"{name}.answers.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        summary = asyncio.run(eval_ragas.evaluate_file(path, tmp_path / f"{name}.json", cache_path=tmp_path / f"{name}.jsonl", metrics="faithfulness", cfg=_cfg(), scorer=scorer, concurrency=1, **more))
        assert "근거에 있음" not in (tmp_path / f"{name}.json").read_text(encoding="utf-8")
        return {i["id"]: i["scores"]["faithfulness"] for i in summary["items"]}, [json.loads(line) for line in (tmp_path / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]
    off, _ = score("off", [_record("Q1"), _record("Q2")])
    flat, saved = score("flat", [_record("Q1"), _record("Q2", contexts=["다른 조각"])], base_cache=tmp_path / "off.jsonl")
    assert called == ["Q1", "Q2", "Q2"] and flat["Q1"] == off["Q1"] and flat["Q2"] != off["Q2"]
    assert {e["id"]: bool(e.get("reused")) for e in saved} == {"Q1": True, "Q2": False} and all(e["reasons"]["faithfulness"] for e in saved)


def test_the_words_of_the_judge_are_kept_as_json_or_as_they_are():
    assert eval_ragas.judged('```json\n{"verdict": 1}\n```') == eval_ragas.judged('{"verdict": 1}') == {"verdict": 1}
    assert eval_ragas.judged("모르겠음") == "모르겠음"


class TestTheRealJudge(unittest.TestCase):
    """tools/eval-venv 에서 실제 ragas · langchain-anthropic 으로: 보내는 요청의 칸과 남는 까닭. 서버는 이 컴퓨터의 가짜."""

    def test_requests_fit_a_model_that_always_thinks_and_reasons_are_kept(self):
        try:
            import langchain_anthropic  # noqa: F401
            import ragas  # noqa: F401
        except ImportError:
            self.skipTest("ragas 미설치 환경(CI)")
        import os
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest import mock
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(body)
                prompt = json.dumps(body["messages"], ensure_ascii=False)
                if "strict factual evaluator" in prompt:
                    text = {"results": [{"index": 0, "reason": "답에 있음", "covered": True}]}
                elif "classifications" in prompt:
                    text = {"classifications": [{"statement": "s", "reason": "조각에 있음", "attributed": 1}]}
                elif "NLIStatementOutput" in prompt or "judge the faithfulness" in prompt:
                    text = {"statements": [{"statement": "s", "reason": "조각에 있음", "verdict": 1}]}
                else:
                    text = {"statements": ["s"]}
                out = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": body["model"], "stop_reason": "end_turn", "stop_sequence": None,
                                  "usage": {"input_tokens": 1, "output_tokens": 1},
                                  "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": json.dumps(text, ensure_ascii=False)}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        metrics = ("faithfulness", "context_recall", "answer_point_coverage")

        async def go():
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "RAGAS_DO_NOT_TRACK": "true"}):
                score, close = eval_ragas._build_live_scorer(_cfg(model="claude-sonnet-5-6", llm_thinking=""))
                try:
                    return await score(_record(), metrics)
                finally:
                    await close()
        try:
            out = asyncio.run(go())
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([out[m] for m in metrics], [1.0, 1.0, 1.0])
        self.assertEqual(out["reasons"]["answer_point_coverage"][0]["results"][0]["reason"], "답에 있음")
        self.assertEqual(out["reasons"]["faithfulness"][1]["statements"][0]["reason"], "조각에 있음")
        self.assertEqual(out["reasons"]["context_recall"][0]["classifications"][0]["attributed"], 1)
        self.assertEqual(len(seen), 4)
        for body in seen:  # 온도 · 강제 도구 · 생각 끄기는 claude-sonnet-5-6 이 400 으로 거절함
            self.assertFalse(body.keys() & {"temperature", "top_p", "top_k", "tool_choice", "tools", "thinking"})
            self.assertEqual((body["model"], body["max_tokens"], body["messages"][-1]["role"]), ("claude-sonnet-5-6", 16000, "user"))


class TestRealRagasFactualCorrectness(unittest.TestCase):
    """tools/eval-venv(ragas 0.2.15 설치 환경)에서 실 FactualCorrectness 클래스와 mock BaseRagasLLM 연동 검증."""

    def test_real_ragas_factual_correctness_single_pass_mock_llm(self):
        try:
            from langchain_core.outputs import Generation, LLMResult
            from ragas.llms.base import BaseRagasLLM
            from ragas.metrics import FactualCorrectness
        except ImportError:
            self.skipTest("ragas 미설치 환경(CI)")

        calls: list[str] = []

        class _FakeRagasLLM(BaseRagasLLM):
            def generate_text(self, prompt, n=1, temperature=1e-8, stop=None, callbacks=None):
                raise NotImplementedError

            async def agenerate_text(self, prompt, n=1, temperature=1e-8, stop=None, callbacks=None):
                idx = len(calls)
                calls.append(prompt.to_string())
                if idx == 0:
                    # decompose_claims(response) -> 3 claims
                    body = json.dumps({"claims": ["C1", "C2", "C3"]})
                elif idx == 1:
                    # verify_claims(premise=reference, hypothesis=response_claims) -> TP=2, FP=1
                    body = json.dumps({"statements": [
                        {"statement": "C1", "reason": "ok", "verdict": 1},
                        {"statement": "C2", "reason": "ok", "verdict": 1},
                        {"statement": "C3", "reason": "extra", "verdict": 0},
                    ]})
                elif idx == 2:
                    # decompose_claims(reference) -> 2 claims
                    body = json.dumps({"claims": ["R1", "R2"]})
                else:
                    # verify_claims(premise=response, hypothesis=reference_claims) -> FN=0
                    body = json.dumps({"statements": [
                        {"statement": "R1", "reason": "ok", "verdict": 1},
                        {"statement": "R2", "reason": "ok", "verdict": 1},
                    ]})
                return LLMResult(generations=[[Generation(text=body)]])

            def is_finished(self, response):
                return True

        fc = FactualCorrectness(llm=_FakeRagasLLM(), mode="f1", beta=1.0)
        res = asyncio.run(eval_ragas.score_factual_correctness_pair(fc, "응답 문장", "기준 포인트"))
        self.assertEqual(len(calls), 4)
        self.assertEqual(res["factual_correctness_recall"], 1.0)
        self.assertAlmostEqual(res["factual_correctness_f1"], round(2 * (2 / 3) * 1.0 / ((2 / 3) + 1.0), 6), places=6)
