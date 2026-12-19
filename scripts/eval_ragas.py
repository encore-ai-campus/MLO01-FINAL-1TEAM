"""Golden QA v2 RAGAS v0.2+ 평가 스크립트 (Track ① 묶음 1).

- 입력(`--input`): `scripts/eval_qa.py --ragas-export` 가 만든 저장소 밖 JSONL.
- A급 보안 가드 (fail-closed 이중 검사):
  `result == "answered"` 인 문항 중
  1) `security_levels` 가 비어 있지 않고 전량 `{"B", "C", "D"}` 에 속함 AND
  2) `expected_docs` 가 존재할 때 `expected_security_levels` 도 같은 길이로 전량 `{"B", "C", "D"}` 에 속함
  두 조건을 모두 만족한 문항만 상용 Judge LLM 으로 전송합니다. A급·미상·누락 문항은 즉시 제외하고
  건수와 문항 ID 만 리포트에 기록합니다.
- Judge LLM: 상용 API (`RAGAS_LLM_PROVIDER`/`RAGAS_LLM_MODEL`/`RAGAS_LLM_API_KEY`, 미설정 시 `LLM_*` 폴백).
  키 원문은 로그·출력·파일 어디에도 남기지 않습니다.
- Judge Embedding: 로컬 전용 루프백(`EMBED_BASE_URL`, 예: `http://127.0.0.1:11535/v1`, 포트 `11434` 금지).
- 4대 지표(ragas v0.2+):
  `Faithfulness` (`faithfulness`), `ResponseRelevancy` (`answer_relevancy`),
  `LLMContextPrecisionWithReference` (`context_precision`), `LLMContextRecall` (`context_recall`).
  `reference` 는 `golden_qa_v2.yaml` 의 `expected_answer_points` 줄바꿈 결합을 사용하므로
  자유서술 기준 답안이 아닌 핵심 포인트 목록 대비 재현율·정밀도임을 메타에 명시합니다.
- 출력(`--output`): 문항 ID 단위 점수·`behavior` 별 집계·저득점 상위 문항 ID 만 기록(질문·답변·근거 원문 0건).
  원문 기반 캐시(`--cache`) 및 입력(`--input`)은 모두 저장소 밖 경로만 허용합니다.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import math
import os
import statistics
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
KST = timezone(timedelta(hours=9))
ALLOWED_EGRESS_GRADES = frozenset({"B", "C", "D"})
COMMERCIAL_PROVIDERS = frozenset({"anthropic", "openai"})
FORBIDDEN_EMBED_PORTS = frozenset({11434})
EMBED_DIM = 1024
METRICS = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
REFERENCE_BASIS = "expected_answer_points"
REFERENCE_NOTE = (
    "golden_qa_v2.yaml의 expected_answer_points 목록을 줄바꿈 결합해 RAGAS reference로 사용함. "
    "자유서술 기준 답안이 아니라 핵심 포인트 목록 대비 정밀도·재현율 지표이므로 해석 시 유의 필요."
)


def outside_repo(path: Path) -> Path:
    """원문 포함 입력·캐시 파일은 저장소 밖 경로만 허용(대소문자 무시 디스크 포함 samefile 판정)."""
    resolved = path.resolve()
    if any(p.exists() and p.samefile(REPO) for p in (resolved, *resolved.parents)):
        raise SystemExit(f"파일 {path} 이 저장소 안입니다. 민감한 자료이므로 저장소 밖 경로를 주세요")
    return path


@dataclass(frozen=True)
class JudgeConfig:
    provider: str
    model: str
    api_key: str = field(repr=False)
    embed_base_url: str
    embed_model: str
    embed_api_key: str = field(default="unused", repr=False)
    llm_thinking: str = ""
    embed_timeout_s: float = 30.0
    llm_timeout_s: float = 60.0


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def resolve_judge_config(env: Mapping[str, str] = os.environ) -> JudgeConfig:
    """Judge LLM(상용 API, RAGAS_LLM_* -> LLM_* 폴백)과 로컬 전용 임베딩 설정 검증."""
    provider = (env.get("RAGAS_LLM_PROVIDER") or env.get("LLM_PROVIDER") or "").strip().lower()
    if provider not in COMMERCIAL_PROVIDERS:
        raise ValueError(f"RAGAS Judge LLM 공급자는 {sorted(COMMERCIAL_PROVIDERS)} 중 하나여야 합니다 ({provider!r})")
    model = (env.get("RAGAS_LLM_MODEL") or env.get("LLM_MODEL") or "").strip()
    if not model:
        raise ValueError("RAGAS_LLM_MODEL 또는 LLM_MODEL 이 필요합니다")
    api_key = (env.get("RAGAS_LLM_API_KEY") or env.get("LLM_API_KEY") or "").strip()
    if not api_key or api_key == "unused":
        raise ValueError("RAGAS_LLM_API_KEY 또는 LLM_API_KEY 가 필요합니다")

    embed_base_url = (env.get("RAGAS_EMBED_BASE_URL") or env.get("EMBED_BASE_URL") or "").strip()
    if not embed_base_url:
        raise ValueError("EMBED_BASE_URL(로컬 전용 루프백, 예: http://127.0.0.1:11535/v1) 이 필요합니다")
    parsed = urlsplit(embed_base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or not _is_loopback_host(parsed.hostname):
        raise ValueError("RAGAS Judge 임베딩 주소는 루프백(로컬 전용)이어야 합니다")
    if parsed.port in FORBIDDEN_EMBED_PORTS:
        raise ValueError(f"금지된 로컬 임베딩 포트입니다: {parsed.port}")

    embed_model = (env.get("RAGAS_EMBED_MODEL") or env.get("EMBED_MODEL") or "kure-v3-q8").strip()
    if not embed_model:
        raise ValueError("EMBED_MODEL 이 필요합니다")
    embed_api_key = (env.get("RAGAS_EMBED_API_KEY") or env.get("EMBED_API_KEY") or "unused").strip()
    llm_thinking = (env.get("RAGAS_LLM_THINKING") or env.get("LLM_THINKING") or "").strip().lower()
    return JudgeConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        embed_base_url=embed_base_url,
        embed_model=embed_model,
        embed_api_key=embed_api_key,
        llm_thinking=llm_thinking,
    )


def _all_allowed_grades(values: Any, *, require_nonempty: bool) -> bool:
    if not isinstance(values, list):
        return False
    if require_nonempty and not values:
        return False
    return all(isinstance(lv, str) and lv in ALLOWED_EGRESS_GRADES for lv in values)


def check_egress_eligibility(record: Mapping[str, Any]) -> tuple[bool, str | None]:
    """fail-closed A급 이중 보안 가드.

    통과 조건:
    1. result == "answered"
    2. security_levels 가 비어 있지 않고 전량 {"B", "C", "D"}
    3. expected_docs 가 존재하면 expected_security_levels 길이 일치 및 전량 {"B", "C", "D"}
       (expected_docs 가 비어 있더라도 expected_security_levels 에 비허용 값이 있으면 차단)
    4. question, answer_text, contexts 가 비어 있지 않음
    """
    if record.get("result") != "answered":
        return False, "not_answered"

    if not _all_allowed_grades(record.get("security_levels"), require_nonempty=True):
        return False, "grade_a_or_unknown"

    expected_docs = record.get("expected_docs")
    expected_sec = record.get("expected_security_levels")
    if isinstance(expected_docs, list) and expected_docs:
        if not isinstance(expected_sec, list) or len(expected_sec) != len(expected_docs):
            return False, "grade_a_or_unknown"
        if not _all_allowed_grades(expected_sec, require_nonempty=True):
            return False, "grade_a_or_unknown"
    elif expected_sec is not None:
        if not _all_allowed_grades(expected_sec, require_nonempty=False):
            return False, "grade_a_or_unknown"

    question = record.get("question")
    answer_text = record.get("answer_text")
    contexts = record.get("contexts")
    if (
        not isinstance(question, str) or not question.strip()
        or not isinstance(answer_text, str) or not answer_text.strip()
        or not isinstance(contexts, list) or not contexts
        or not all(isinstance(c, str) and c.strip() for c in contexts)
    ):
        return False, "missing_payload"

    return True, None


def record_fingerprint(record: Mapping[str, Any], cfg: JudgeConfig) -> str:
    payload = {
        "question": record.get("question", ""),
        "answer_text": record.get("answer_text", ""),
        "contexts": record.get("contexts", []),
        "reference": record.get("reference", ""),
        "provider": cfg.provider,
        "model": cfg.model,
        "embed_model": cfg.embed_model,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def _clean_score(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 6)


def _to_unit_vector(vec: list[float]) -> list[float]:
    if len(vec) < EMBED_DIM:
        raise ValueError(f"임베딩 차원 {len(vec)} < {EMBED_DIM}")
    if not all(math.isfinite(x) for x in vec):
        raise ValueError("임베딩 벡터에 NaN/inf 포함")
    sliced = vec[:EMBED_DIM]
    norm = math.hypot(*sliced)
    if norm == 0:
        raise ValueError("임베딩 벡터 길이가 0")
    return [x / norm for x in sliced]


def _build_live_scorer(cfg: JudgeConfig) -> tuple[Callable[[Mapping[str, Any]], Awaitable[dict[str, float | None]]], Callable[[], Awaitable[None]]]:
    """ragas v0.2+ 실평가 스코어러 생성(지연 import: CI 무설치 환경 보호)."""
    import httpx
    from ragas.dataset_schema import SingleTurnSample
    from ragas.embeddings import BaseRagasEmbeddings
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import (
        Faithfulness,
        LLMContextPrecisionWithReference,
        LLMContextRecall,
        ResponseRelevancy,
    )

    if cfg.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        anthropic_kw: dict[str, Any] = {
            "model": cfg.model,
            "api_key": cfg.api_key,
            "timeout": cfg.llm_timeout_s,
            "max_retries": 2,
            "max_tokens": 4096,
        }
        if cfg.llm_thinking in ("disabled", "adaptive"):
            anthropic_kw["thinking"] = {"type": cfg.llm_thinking}
        lc_llm = ChatAnthropic(**anthropic_kw)
    else:
        from langchain_openai import ChatOpenAI

        openai_kw: dict[str, Any] = {
            "model": cfg.model,
            "api_key": cfg.api_key,
            "timeout": cfg.llm_timeout_s,
            "max_retries": 2,
        }
        if not cfg.model.startswith(("gpt-5", "o1", "o3", "o4")):
            openai_kw["temperature"] = 0.0
        lc_llm = ChatOpenAI(**openai_kw)

    class _SafeLangchainLLMWrapper(LangchainLLMWrapper):
        """temperature=None 모델에 ragas 기본 temperature 강제 주입을 방지(Anthropic/GPT-5 호환)."""

        def generate_text(self, prompt, n=1, temperature=None, stop=None, callbacks=None):
            if getattr(self.langchain_llm, "temperature", None) is not None:
                return super().generate_text(prompt, n=n, temperature=temperature, stop=stop, callbacks=callbacks)
            result = self.langchain_llm.generate_prompt(prompts=[prompt] * n, stop=stop, callbacks=callbacks)
            if n > 1 and len(result.generations) == n:
                result.generations = [[g[0] for g in result.generations]]
            return result

        async def agenerate_text(self, prompt, n=1, temperature=None, stop=None, callbacks=None):
            if getattr(self.langchain_llm, "temperature", None) is not None:
                return await super().agenerate_text(prompt, n=n, temperature=temperature, stop=stop, callbacks=callbacks)
            result = await self.langchain_llm.agenerate_prompt(prompts=[prompt] * n, stop=stop, callbacks=callbacks)
            if n > 1 and len(result.generations) == n:
                result.generations = [[g[0] for g in result.generations]]
            return result

    judge_llm = _SafeLangchainLLMWrapper(lc_llm)
    embed_endpoint = cfg.embed_base_url.rstrip("/") + "/embeddings"
    headers = {"Authorization": f"Bearer {cfg.embed_api_key}"} if cfg.embed_api_key else {}
    sync_http = httpx.Client(timeout=cfg.embed_timeout_s, headers=headers)
    async_http = httpx.AsyncClient(timeout=cfg.embed_timeout_s, headers=headers)

    class LocalOpenAICompatEmbeddings(BaseRagasEmbeddings):
        """로컬 전용 KURE-v3(/v1/embeddings) RAGAS 임베딩 래퍼."""

        def _prep(self, texts: list[str]) -> list[str]:
            return ["query: " + unicodedata.normalize("NFC", t) for t in texts]

        def _parse(self, data: dict[str, Any], expected: int) -> list[list[float]]:
            rows = sorted(data["data"], key=lambda item: item["index"])
            if len(rows) != expected:
                raise ValueError(f"임베딩 응답 수 불일치: {len(rows)} != {expected}")
            return [_to_unit_vector([float(x) for x in r["embedding"]]) for r in rows]

        def embed_query(self, text: str) -> list[float]:
            return self.embed_documents([text])[0]

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            if not texts:
                return []
            resp = sync_http.post(
                embed_endpoint,
                json={"model": cfg.embed_model, "input": self._prep(texts), "encoding_format": "float"},
            )
            resp.raise_for_status()
            return self._parse(resp.json(), len(texts))

        async def aembed_query(self, text: str) -> list[float]:
            return (await self.aembed_documents([text]))[0]

        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            if not texts:
                return []
            resp = await async_http.post(
                embed_endpoint,
                json={"model": cfg.embed_model, "input": self._prep(texts), "encoding_format": "float"},
            )
            resp.raise_for_status()
            return self._parse(resp.json(), len(texts))

    judge_emb = LocalOpenAICompatEmbeddings()
    metrics_map = {
        "faithfulness": Faithfulness(llm=judge_llm),
        "answer_relevancy": ResponseRelevancy(llm=judge_llm, embeddings=judge_emb),
        "context_precision": LLMContextPrecisionWithReference(llm=judge_llm),
        "context_recall": LLMContextRecall(llm=judge_llm),
    }

    async def _score_one_metric(name: str, metric: Any, sample: SingleTurnSample) -> float | None:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                val = await metric.single_turn_ascore(sample)
                return _clean_score(val)
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"{name}:{type(last_err).__name__}")

    async def score_record(record: Mapping[str, Any]) -> dict[str, float | None]:
        ref = str(record.get("reference") or "").strip()
        sample = SingleTurnSample(
            user_input=str(record["question"]),
            response=str(record["answer_text"]),
            retrieved_contexts=[str(c) for c in record["contexts"]],
            reference=ref or None,
        )
        out: dict[str, float | None] = {}
        for name in METRICS:
            if name in ("context_precision", "context_recall") and not ref:
                out[name] = None
                continue
            out[name] = await _score_one_metric(name, metrics_map[name], sample)
        return out

    async def close() -> None:
        sync_http.close()
        await async_http.aclose()

    return score_record, close


def summarize_results(
    items: list[dict[str, Any]],
    *,
    meta: dict[str, Any],
    counts: dict[str, int],
    excluded_ids: list[str],
    low_k: int = 10,
) -> dict[str, Any]:
    """문항 ID 단위 점수·behavior 별 집계·저득점 상위 문항 ID 요약(원문·비밀값 0건)."""
    overall: dict[str, float | None] = {}
    valid_counts: dict[str, int] = {}
    for m in METRICS:
        vals = [s for it in items if (s := _clean_score(it.get("scores", {}).get(m))) is not None]
        valid_counts[m] = len(vals)
        overall[m] = round(statistics.mean(vals), 4) if vals else None

    by_beh_raw: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_beh_raw[str(it.get("behavior") or "unknown")].append(it)
    by_behavior: dict[str, dict[str, Any]] = {}
    for beh, group in sorted(by_beh_raw.items()):
        entry: dict[str, Any] = {"n": len(group)}
        for m in METRICS:
            vals = [s for it in group if (s := _clean_score(it.get("scores", {}).get(m))) is not None]
            entry[m] = round(statistics.mean(vals), 4) if vals else None
        by_behavior[beh] = entry

    low_scoring: dict[str, list[dict[str, Any]]] = {}
    for m in METRICS:
        scored = [
            {"id": it["id"], "behavior": it["behavior"], "score": s}
            for it in items
            if (s := _clean_score(it.get("scores", {}).get(m))) is not None
        ]
        scored.sort(key=lambda x: (x["score"], x["id"]))
        low_scoring[m] = scored[:low_k]

    safe_items = [
        {
            "key": it["key"],
            "id": it["id"],
            "behavior": it["behavior"],
            "scores": {m: _clean_score(it.get("scores", {}).get(m)) for m in METRICS},
            "error": it.get("error"),
        }
        for it in items
    ]
    return {
        "meta": meta,
        "counts": counts,
        "grade_a_or_unknown_excluded_ids": sorted(excluded_ids),
        "overall": overall,
        "valid_counts": valid_counts,
        "by_behavior": by_behavior,
        "low_scoring": low_scoring,
        "items": safe_items,
    }


async def evaluate_file(
    input_path: Path,
    output_path: Path,
    *,
    cache_path: Path | None = None,
    limit: int | None = None,
    concurrency: int = 2,
    cfg: JudgeConfig | None = None,
    scorer: Callable[[Mapping[str, Any]], Awaitable[dict[str, float | None]]] | None = None,
) -> dict[str, Any]:
    """JSONL 입력을 fail-closed 가드로 거른 뒤 RAGAS 4지표 평가 및 요약 JSON 저장."""
    if concurrency < 1:
        raise ValueError("concurrency 는 1 이상이어야 합니다")
    if limit is not None and limit < 1:
        raise ValueError("limit 은 1 이상이어야 합니다")

    resolved_input = outside_repo(input_path).resolve()
    resolved_cache = outside_repo(cache_path).resolve() if cache_path is not None else None
    judge_cfg = cfg or resolve_judge_config()

    raw_records = [
        json.loads(line)
        for line in resolved_input.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    eligible: list[dict[str, Any]] = []
    excluded_ids: list[str] = []
    not_answered = 0
    missing_payload = 0
    for rec in raw_records:
        ok, reason = check_egress_eligibility(rec)
        if ok:
            eligible.append(rec)
        elif reason == "grade_a_or_unknown":
            excluded_ids.append(str(rec.get("id") or rec.get("key") or "unknown"))
        elif reason == "not_answered":
            not_answered += 1
        else:
            missing_payload += 1

    target = eligible[:limit] if limit is not None else eligible

    cache_map: dict[tuple[str, str], dict[str, Any]] = {}
    if resolved_cache is not None and resolved_cache.exists():
        for line in resolved_cache.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if not entry.get("error"):
                cache_map[(str(entry["key"]), str(entry["fingerprint"]))] = entry

    close_fn: Callable[[], Awaitable[None]] | None = None
    active_scorer = scorer
    if active_scorer is None:
        active_scorer, close_fn = _build_live_scorer(judge_cfg)

    started_at = datetime.now(KST).isoformat(timespec="seconds")
    sem = asyncio.Semaphore(concurrency)
    cache_lock = asyncio.Lock()
    if resolved_cache is not None:
        resolved_cache.parent.mkdir(parents=True, exist_ok=True)
    cache_file = resolved_cache.open("a", encoding="utf-8") if resolved_cache is not None else None

    results_by_idx: list[dict[str, Any] | None] = [None] * len(target)
    cached_hits = 0
    failed = 0

    async def _run_one(idx: int, rec: dict[str, Any]) -> None:
        nonlocal cached_hits, failed
        key = str(rec.get("key") or f"main:{rec['id']}")
        fp = record_fingerprint(rec, judge_cfg)
        hit = cache_map.get((key, fp))
        if hit is not None:
            cached_hits += 1
            results_by_idx[idx] = {
                "key": key,
                "id": str(rec["id"]),
                "behavior": str(rec.get("behavior") or "unknown"),
                "scores": hit.get("scores", {}),
                "error": None,
            }
            return

        async with sem:
            try:
                scores = await active_scorer(rec)
                entry = {
                    "key": key,
                    "id": str(rec["id"]),
                    "behavior": str(rec.get("behavior") or "unknown"),
                    "fingerprint": fp,
                    "scores": {m: _clean_score(scores.get(m)) for m in METRICS},
                    "error": None,
                }
            except Exception as exc:
                failed += 1
                entry = {
                    "key": key,
                    "id": str(rec["id"]),
                    "behavior": str(rec.get("behavior") or "unknown"),
                    "fingerprint": fp,
                    "scores": {m: None for m in METRICS},
                    "error": type(exc).__name__,
                }

        if cache_file is not None and entry["error"] is None:
            async with cache_lock:
                cache_file.write(json.dumps(entry, ensure_ascii=False) + "\n")
                cache_file.flush()
        results_by_idx[idx] = entry
        print(
            f"[ragas] {idx + 1}/{len(target)} {entry['id']} "
            + (f"ERR={entry['error']}" if entry["error"] else " ".join(
                f"{m}={entry['scores'][m]}" for m in METRICS
            )),
            flush=True,
        )

    try:
        await asyncio.gather(*(_run_one(i, rec) for i, rec in enumerate(target)))
    finally:
        if cache_file is not None:
            cache_file.close()
        if close_fn is not None:
            await close_fn()

    finished_at = datetime.now(KST).isoformat(timespec="seconds")
    items = [it for it in results_by_idx if it is not None]
    meta = {
        "judge_provider": judge_cfg.provider,
        "judge_model": judge_cfg.model,
        "embed_model": judge_cfg.embed_model,
        "metrics": list(METRICS),
        "reference_basis": REFERENCE_BASIS,
        "reference_note": REFERENCE_NOTE,
        "concurrency": concurrency,
        "limit": limit,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    counts = {
        "total_records": len(raw_records),
        "eligible": len(eligible),
        "evaluated": len(items),
        "cached_hits": cached_hits,
        "not_answered_skipped": not_answered,
        "grade_a_or_unknown_excluded_count": len(excluded_ids),
        "missing_payload_skipped": missing_payload,
        "failed": failed,
    }
    summary = summarize_results(items, meta=meta, counts=counts, excluded_ids=excluded_ids)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("counts", "overall", "by_behavior")}, ensure_ascii=False, indent=2))
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Golden QA v2 RAGAS v0.2+ 평가")
    parser.add_argument("--input", type=Path, required=True, help="eval_qa --ragas-export JSONL 경로(저장소 밖)")
    parser.add_argument("--output", type=Path, required=True, help="요약 결과 JSON 경로(원문·비밀 미포함)")
    parser.add_argument("--cache", type=Path, default=None, help="문항별 점수 캐시 JSONL 경로(저장소 밖)")
    parser.add_argument("--limit", type=int, default=None, help="평가할 적격 문항 수 상한")
    parser.add_argument("--concurrency", type=int, default=2, help="동시 Judge 호출 수(기본 2)")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(
        evaluate_file(
            args.input,
            args.output,
            cache_path=args.cache,
            limit=args.limit,
            concurrency=args.concurrency,
        )
    )
