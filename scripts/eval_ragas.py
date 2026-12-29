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
- 7대 지표(ragas v0.2+ 및 1단계 확장):
  - 기존 4대: `Faithfulness` (`faithfulness`), `ResponseRelevancy` (`answer_relevancy`),
    `LLMContextPrecisionWithReference` (`context_precision`), `LLMContextRecall` (`context_recall`).
  - 신규 2종(3필드): `FactualCorrectness` 단일 패스(`factual_correctness_f1`, `factual_correctness_recall`),
    `AnswerPointCoverage` (`answer_point_coverage` + `point_hits`).
  `reference` 는 `golden_qa_v2.yaml` 의 `expected_answer_points` 줄바꿈 결합을 사용하므로
  자유서술 기준 답안이 아닌 핵심 포인트 목록 대비 재현율·정밀도임을 메타에 명시합니다.
- `--metrics` 선택 및 증분 캐시 병합:
  동일 문항·동일 Judge 설정(`provider`, `model`, `embed_model`, `llm_thinking`)이면 기존 캐시 점수를 재사용하고
  누락된 지표만 호출해 병합 저장합니다(기존 `20261210`/`20261211` `disabled` 캐시 호환).
- 출력(`--output`): 문항 ID 단위 점수·`point_hits`(boolean 배열)·`behavior` 별 집계·저득점 상위 문항 ID 만 기록(질문·답변·근거·포인트 원문 0건).
  원문 기반 캐시(`--cache`) 및 입력(`--input`)은 모두 저장소 밖 경로만 허용합니다.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import ipaddress
import json
import math
import os
import re
import statistics
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from eval_versions import REPO, SCRIPTS, file_sha256, sha256

KST = timezone(timedelta(hours=9))
ALLOWED_EGRESS_GRADES = frozenset({"B", "C", "D"})
COMMERCIAL_PROVIDERS = frozenset({"anthropic", "openai"})
FORBIDDEN_EMBED_PORTS = frozenset({11434})
EMBED_DIM = 1024
LEGACY_METRICS = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
FACTUAL_CORRECTNESS_METRICS = ("factual_correctness_f1", "factual_correctness_recall")
STAGE1_NEW_METRICS = (*FACTUAL_CORRECTNESS_METRICS, "answer_point_coverage")
ALL_METRICS = (*LEGACY_METRICS, *STAGE1_NEW_METRICS)
METRICS = ALL_METRICS
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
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


def parse_metrics(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """--metrics 인자를 정규화된 지표 튜플로 변환(기본값: 전체 7지표)."""
    if raw is None:
        return ALL_METRICS
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text.lower() == "all":
            return ALL_METRICS
        names = [part.strip() for part in text.split(",") if part.strip()]
    else:
        names = [str(part).strip() for part in raw if str(part).strip()]
    if not names:
        raise ValueError("최소 1개 이상의 평가 지표를 지정해야 합니다")
    unknown = [n for n in names if n not in ALL_METRICS]
    if unknown:
        raise ValueError(f"알 수 없는 평가 지표입니다: {', '.join(unknown)} (허용: {', '.join(ALL_METRICS)})")
    selected = set(names)
    return tuple(m for m in ALL_METRICS if m in selected)


def load_golden_answer_points(golden_path: Path) -> dict[str, list[str]]:
    """golden_qa_v2.yaml 에서 문항 ID -> expected_answer_points 목록을 읽습니다(지연 import)."""
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    data = yaml.load(golden_path.read_text(encoding="utf-8"), Loader=loader)
    cases = data.get("cases") if isinstance(data, dict) else data
    out: dict[str, list[str]] = {}
    for case in cases or ():
        cid = str(case["id"])
        pts = [str(p).strip() for p in (case.get("expected_answer_points") or ()) if str(p).strip()]
        out[cid] = pts
    return out


def resolve_answer_points(
    record: Mapping[str, Any],
    golden_points: Mapping[str, list[str]] | None = None,
) -> list[str]:
    """입력 레코드 expected_answer_points -> --golden ID 조회 -> reference 줄바꿈 분리 순으로 복원."""
    raw_points = record.get("expected_answer_points")
    if isinstance(raw_points, list):
        return [str(p).strip() for p in raw_points if str(p).strip()]
    if golden_points is not None:
        cid = str(record.get("id") or "")
        if cid in golden_points:
            return list(golden_points[cid])
    ref = str(record.get("reference") or "")
    return [line.strip() for line in ref.splitlines() if line.strip()]


def legacy_record_fingerprint(record: Mapping[str, Any], cfg: JudgeConfig) -> str:
    """기존 4지표 캐시(20261210/20261211, RAGAS_LLM_THINKING=disabled) 호환 지문."""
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


def record_fingerprint(
    record: Mapping[str, Any],
    cfg: JudgeConfig,
    *,
    answer_points: Sequence[str] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "question": record.get("question", ""),
        "answer_text": record.get("answer_text", ""),
        "contexts": record.get("contexts", []),
        "reference": record.get("reference", ""),
        "provider": cfg.provider,
        "model": cfg.model,
        "embed_model": cfg.embed_model,
        "llm_thinking": cfg.llm_thinking,
    }
    if answer_points is not None:
        payload["expected_answer_points"] = list(answer_points)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def _clean_point_hits(value: Any) -> list[bool] | None:
    if value is None:
        return None
    if isinstance(value, list) and all(isinstance(v, bool) for v in value):
        return list(value)
    return None


def _extract_llm_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    raise ValueError(f"예상하지 않은 Judge 응답 형식: {type(content).__name__}")


def parse_point_coverage_response(raw_text: str, expected_count: int) -> list[bool]:
    """{"results": [{"index": int, "covered": bool}]} 응답의 개수·유일성·타입을 엄격 검증."""
    text = str(raw_text or "").strip()
    fenced = _JSON_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("JSON에 results 배열이 없습니다")
    results = data["results"]
    if len(results) != expected_count:
        raise ValueError(f"results 길이 불일치: {len(results)} != {expected_count}")
    by_index: dict[int, bool] = {}
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("results 원소가 객체가 아닙니다")
        idx = item.get("index")
        covered = item.get("covered")
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise ValueError(f"잘못된 index 타입: {idx!r}")
        if idx < 0 or idx >= expected_count:
            raise ValueError(f"범위 밖 index: {idx} (기대 0..{expected_count - 1})")
        if idx in by_index:
            raise ValueError(f"중복 index: {idx}")
        if not isinstance(covered, bool):
            raise ValueError(f"잘못된 covered 타입: {covered!r}")
        by_index[idx] = covered
    return [by_index[i] for i in range(expected_count)]


def _build_point_coverage_prompt(question: str, answer_text: str, points: Sequence[str]) -> str:
    numbered = "\n".join(f"{i}. {pt}" for i, pt in enumerate(points))
    return (
        "You are a strict factual evaluator for enterprise RAG answers.\n"
        "For each numbered expected answer point below, judge whether the Answer factually covers/entails that point.\n"
        "Return ONLY a single JSON object with no extra prose, matching exactly:\n"
        '{"results": [{"index": 0, "covered": true}]}\n'
        f"Include every index from 0 to {len(points) - 1} exactly once, with boolean covered (true or false).\n\n"
        f"Question:\n{question}\n\n"
        f"Answer:\n{answer_text}\n\n"
        f"Expected Points (0..{len(points) - 1}):\n{numbered}"
    )


async def score_factual_correctness_pair(
    fc_metric: Any,
    response: str,
    reference: str,
) -> dict[str, float | None]:
    """ragas FactualCorrectness(decompose_claims + verify_claims) 단일 패스로 f1·recall 동시 산출."""
    resp_text = str(response or "").strip()
    ref_text = str(reference or "").strip()
    if not resp_text or not ref_text:
        return {"factual_correctness_f1": None, "factual_correctness_recall": None}

    response_claims = [str(c).strip() for c in (await fc_metric.decompose_claims(resp_text, [])) if str(c).strip()]
    if response_claims:
        ref_verdicts = await fc_metric.verify_claims(
            premise=ref_text, hypothesis_list=response_claims, callbacks=[]
        )
        tp = sum(1 for v in ref_verdicts if bool(v))
        fp = sum(1 for v in ref_verdicts if not bool(v))
    else:
        tp, fp = 0, 0

    reference_claims = [str(c).strip() for c in (await fc_metric.decompose_claims(ref_text, [])) if str(c).strip()]
    if reference_claims:
        resp_verdicts = await fc_metric.verify_claims(
            premise=resp_text, hypothesis_list=reference_claims, callbacks=[]
        )
        fn = sum(1 for v in resp_verdicts if not bool(v))
    else:
        fn = 0

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "factual_correctness_f1": _clean_score(f1),
        "factual_correctness_recall": _clean_score(recall),
    }


async def score_answer_point_coverage(
    invoke_llm: Callable[[str], Awaitable[Any]],
    question: str,
    answer_text: str,
    points: Sequence[str],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 2.0,
) -> tuple[float | None, list[bool]]:
    """expected_answer_points 대비 문항당 1회 구조화 JSON Judge. 실패·불일치 시 3회 재시도 후 예외(조용한 0.0 금지)."""
    cleaned = [str(p).strip() for p in points if str(p).strip()]
    if not cleaned:
        return None, []
    prompt = _build_point_coverage_prompt(question, answer_text, cleaned)
    last_err: Exception | None = None
    for attempt in range(max_attempts):
        try:
            raw_resp = await invoke_llm(prompt)
            hits = parse_point_coverage_response(_extract_llm_text(raw_resp), len(cleaned))
            return _clean_score(sum(hits) / len(hits)), hits
        except Exception as exc:
            last_err = exc
            if attempt < max_attempts - 1 and retry_delay_s > 0:
                await asyncio.sleep(retry_delay_s * (attempt + 1))
    raise RuntimeError(f"answer_point_coverage:{type(last_err).__name__}")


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


def _build_live_scorer(
    cfg: JudgeConfig,
) -> tuple[Callable[[Mapping[str, Any], Sequence[str]], Awaitable[dict[str, Any]]], Callable[[], Awaitable[None]]]:
    """ragas v0.2+ 실평가 스코어러 생성(지연 import: CI 무설치 환경 보호)."""
    import httpx
    from ragas.dataset_schema import SingleTurnSample
    from ragas.embeddings import BaseRagasEmbeddings
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import (
        FactualCorrectness,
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
    fc_metric = FactualCorrectness(llm=judge_llm, mode="f1", beta=1.0)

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

    async def _score_factual_pair(response_text: str, ref_text: str) -> dict[str, float | None]:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return await score_factual_correctness_pair(fc_metric, response_text, ref_text)
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"factual_correctness:{type(last_err).__name__}")

    async def _invoke_point_judge(prompt: str) -> Any:
        return await lc_llm.ainvoke([("user", prompt)])

    async def score_record(record: Mapping[str, Any], needed_metrics: Sequence[str] = ALL_METRICS) -> dict[str, Any]:
        needed = set(needed_metrics)
        ref = str(record.get("reference") or "").strip()
        sample = SingleTurnSample(
            user_input=str(record["question"]),
            response=str(record["answer_text"]),
            retrieved_contexts=[str(c) for c in record["contexts"]],
            reference=ref or None,
        )
        out: dict[str, Any] = {}
        for name in LEGACY_METRICS:
            if name not in needed:
                continue
            if name in ("context_precision", "context_recall") and not ref:
                out[name] = None
                continue
            out[name] = await _score_one_metric(name, metrics_map[name], sample)
        if needed & set(FACTUAL_CORRECTNESS_METRICS):
            out.update(await _score_factual_pair(str(record["answer_text"]), ref))
        if "answer_point_coverage" in needed:
            points = resolve_answer_points(record)
            cov_score, point_hits = await score_answer_point_coverage(
                _invoke_point_judge,
                str(record["question"]),
                str(record["answer_text"]),
                points,
            )
            out["answer_point_coverage"] = cov_score
            out["point_hits"] = point_hits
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
    metrics: Sequence[str] | None = None,
    low_k: int = 10,
) -> dict[str, Any]:
    """문항 ID 단위 점수·point_hits·behavior 별 집계·저득점 상위 문항 ID 요약(원문·비밀값 0건)."""
    active_metrics = parse_metrics(metrics if metrics is not None else meta.get("metrics"))
    include_point_hits = "answer_point_coverage" in active_metrics
    overall: dict[str, float | None] = {}
    valid_counts: dict[str, int] = {}
    for m in active_metrics:
        vals = [s for it in items if (s := _clean_score(it.get("scores", {}).get(m))) is not None]
        valid_counts[m] = len(vals)
        overall[m] = round(statistics.mean(vals), 4) if vals else None

    by_beh_raw: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_beh_raw[str(it.get("behavior") or "unknown")].append(it)
    by_behavior: dict[str, dict[str, Any]] = {}
    for beh, group in sorted(by_beh_raw.items()):
        entry: dict[str, Any] = {"n": len(group)}
        for m in active_metrics:
            vals = [s for it in group if (s := _clean_score(it.get("scores", {}).get(m))) is not None]
            entry[m] = round(statistics.mean(vals), 4) if vals else None
        by_behavior[beh] = entry

    low_scoring: dict[str, list[dict[str, Any]]] = {}
    for m in active_metrics:
        scored = [
            {"id": it["id"], "behavior": it["behavior"], "score": s}
            for it in items
            if (s := _clean_score(it.get("scores", {}).get(m))) is not None
        ]
        scored.sort(key=lambda x: (x["score"], x["id"]))
        low_scoring[m] = scored[:low_k]

    safe_items = []
    for it in items:
        safe_row: dict[str, Any] = {
            "key": it["key"],
            "id": it["id"],
            "behavior": it["behavior"],
            "scores": {m: _clean_score(it.get("scores", {}).get(m)) for m in active_metrics},
            "error": it.get("error"),
        }
        if include_point_hits:
            safe_row["point_hits"] = _clean_point_hits(it.get("point_hits"))
        safe_items.append(safe_row)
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


def _scorer_accepts_metrics(fn: Callable[..., Any]) -> bool:
    params = list(inspect.signature(fn).parameters.values())
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    return has_varargs or len(positional) >= 2


async def evaluate_file(
    input_path: Path,
    output_path: Path,
    *,
    cache_path: Path | None = None,
    golden_path: Path | None = None,
    metrics: Sequence[str] | str | None = None,
    limit: int | None = None,
    concurrency: int = 2,
    cfg: JudgeConfig | None = None,
    scorer: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """JSONL 입력을 fail-closed 가드로 거른 뒤 선택 지표 평가(증분 캐시 병합) 및 요약 JSON 저장."""
    if concurrency < 1:
        raise ValueError("concurrency 는 1 이상이어야 합니다")
    if limit is not None and limit < 1:
        raise ValueError("limit 은 1 이상이어야 합니다")

    active_metrics = parse_metrics(metrics)
    resolved_input = outside_repo(input_path).resolve()
    resolved_cache = outside_repo(cache_path).resolve() if cache_path is not None else None
    judge_cfg = cfg or resolve_judge_config()
    golden_points = load_golden_answer_points(golden_path) if golden_path is not None else None

    answers_sha = file_sha256(resolved_input)  # 채점한 답변 실행 파일
    raw_records = [
        json.loads(line)
        for line in resolved_input.read_text(encoding="utf-8").split("\n")  # splitlines 는 원문의 U+2028 에서도 가름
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
    legacy_cache_map: dict[tuple[str, str], dict[str, Any]] = {}
    if resolved_cache is not None and resolved_cache.exists():
        for line in resolved_cache.read_text(encoding="utf-8").split("\n"):
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("error"):
                continue
            ckey = (str(entry["key"]), str(entry["fingerprint"]))
            target_map = legacy_cache_map if "llm_thinking" not in entry else cache_map
            prev = target_map.get(ckey)
            if prev is None:
                target_map[ckey] = {**entry, "scores": dict(entry.get("scores") or {})}
            else:
                merged_scores = {**prev.get("scores", {}), **(entry.get("scores") or {})}
                merged = {**prev, **entry, "scores": merged_scores}
                if "point_hits" not in entry and "point_hits" in prev:
                    merged["point_hits"] = prev["point_hits"]
                target_map[ckey] = merged

    close_fn: Callable[[], Awaitable[None]] | None = None
    active_scorer = scorer
    if active_scorer is None:
        active_scorer, close_fn = _build_live_scorer(judge_cfg)
    pass_metrics = _scorer_accepts_metrics(active_scorer)

    started_at = datetime.now(KST).isoformat(timespec="seconds")
    sem = asyncio.Semaphore(concurrency)
    cache_lock = asyncio.Lock()
    if resolved_cache is not None:
        resolved_cache.parent.mkdir(parents=True, exist_ok=True)
    cache_file = resolved_cache.open("a", encoding="utf-8") if resolved_cache is not None else None

    results_by_idx: list[dict[str, Any] | None] = [None] * len(target)
    cached_hits = 0
    partial_cache_hits = 0
    failed = 0

    async def _run_one(idx: int, rec: dict[str, Any]) -> None:
        nonlocal cached_hits, partial_cache_hits, failed
        key = str(rec.get("key") or f"main:{rec['id']}")
        points = resolve_answer_points(rec, golden_points)
        enriched_rec = {**rec, "expected_answer_points": points}
        fp = record_fingerprint(rec, judge_cfg, answer_points=points)
        legacy_fp = legacy_record_fingerprint(rec, judge_cfg)

        cached_scores: dict[str, float | None] = {}
        cached_point_hits: list[bool] | None = None
        has_point_hits_cached = False
        # 기존 20261210/20261211 캐시(llm_thinking 미기록)는 RAGAS_LLM_THINKING=disabled 일 때만 호환 재사용
        if judge_cfg.llm_thinking == "disabled":
            legacy_hit = legacy_cache_map.get((key, legacy_fp))
            if legacy_hit is not None:
                cached_scores.update(legacy_hit.get("scores") or {})
                if "point_hits" in legacy_hit:
                    cached_point_hits = _clean_point_hits(legacy_hit.get("point_hits"))
                    has_point_hits_cached = True
        exact_hit = cache_map.get((key, fp))
        if exact_hit is not None:
            cached_scores.update(exact_hit.get("scores") or {})
            if "point_hits" in exact_hit:
                cached_point_hits = _clean_point_hits(exact_hit.get("point_hits"))
                has_point_hits_cached = True

        missing_metrics = [
            m for m in active_metrics
            if (m not in cached_scores) or (m == "answer_point_coverage" and not has_point_hits_cached)
        ]
        if not missing_metrics:
            cached_hits += 1
            results_by_idx[idx] = {
                "key": key,
                "id": str(rec["id"]),
                "behavior": str(rec.get("behavior") or "unknown"),
                "scores": {m: _clean_score(cached_scores.get(m)) for m in active_metrics},
                "point_hits": cached_point_hits,
                "error": None,
            }
            return

        if any(m in cached_scores for m in active_metrics):
            partial_cache_hits += 1

        async with sem:
            try:
                raw_scores = (
                    await active_scorer(enriched_rec, tuple(missing_metrics))
                    if pass_metrics
                    else await active_scorer(enriched_rec)
                )
                merged_scores = dict(cached_scores)
                for m in ALL_METRICS:
                    if m in raw_scores:
                        merged_scores[m] = _clean_score(raw_scores.get(m))
                for m in missing_metrics:
                    merged_scores.setdefault(m, None)
                point_hits = (
                    _clean_point_hits(raw_scores.get("point_hits"))
                    if "answer_point_coverage" in missing_metrics
                    else cached_point_hits
                )
                entry: dict[str, Any] = {
                    "key": key,
                    "id": str(rec["id"]),
                    "behavior": str(rec.get("behavior") or "unknown"),
                    "fingerprint": fp,
                    "llm_thinking": judge_cfg.llm_thinking,
                    "scores": merged_scores,
                    "error": None,
                }
                if "answer_point_coverage" in missing_metrics or has_point_hits_cached:
                    entry["point_hits"] = point_hits
            except Exception as exc:
                failed += 1
                entry = {
                    "key": key,
                    "id": str(rec["id"]),
                    "behavior": str(rec.get("behavior") or "unknown"),
                    "fingerprint": fp,
                    "llm_thinking": judge_cfg.llm_thinking,
                    "scores": {m: _clean_score(cached_scores.get(m)) if m in cached_scores else None for m in active_metrics},
                    "point_hits": cached_point_hits,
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
                f"{m}={entry['scores'].get(m)}" for m in active_metrics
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
        "judge_thinking": judge_cfg.llm_thinking,
        "embed_model": judge_cfg.embed_model,
        "metrics": list(active_metrics),
        "golden_points_used": golden_points is not None,
        "reference_basis": REFERENCE_BASIS,
        "reference_note": REFERENCE_NOTE,
        "concurrency": concurrency,
        "limit": limit,
        "code_sha": sha256(SCRIPTS / "eval_ragas.py", SCRIPTS / "eval_versions.py"),  # 채점에는 앱 코드가 쓰이지 않음
        "golden_sha": sha256(golden_path) if golden_path is not None else None,
        "answers_sha": answers_sha,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    counts = {
        "total_records": len(raw_records),
        "eligible": len(eligible),
        "evaluated": len(items),
        "cached_hits": cached_hits,
        "partial_cache_hits": partial_cache_hits,
        "not_answered_skipped": not_answered,
        "grade_a_or_unknown_excluded_count": len(excluded_ids),
        "missing_payload_skipped": missing_payload,
        "failed": failed,
    }
    summary = summarize_results(items, meta=meta, counts=counts, excluded_ids=excluded_ids, metrics=active_metrics)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("counts", "overall", "by_behavior")}, ensure_ascii=False, indent=2))
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Golden QA v2 RAGAS v0.2+ 평가")
    parser.add_argument("--input", type=Path, required=True, help="eval_qa --ragas-export JSONL 경로(저장소 밖)")
    parser.add_argument("--output", type=Path, required=True, help="요약 결과 JSON 경로(원문·비밀 미포함)")
    parser.add_argument("--cache", type=Path, default=None, help="문항별 점수 캐시 JSONL 경로(저장소 밖)")
    parser.add_argument("--golden", type=Path, default=None, help="golden_qa_v2.yaml 경로(expected_answer_points 보조 매핑)")
    parser.add_argument("--metrics", type=str, default=None, help=f"쉼표 구분 지표 목록 또는 all (기본: {','.join(ALL_METRICS)})")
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
            golden_path=args.golden,
            metrics=args.metrics,
            limit=args.limit,
            concurrency=args.concurrency,
        )
    )
