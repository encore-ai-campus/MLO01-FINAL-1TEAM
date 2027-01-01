"""Golden QA v2 AI 답변 평가(qa 구현 계획 4.3 3단계). 개발 DB(rag_dev)와 LLM 서버로 `qa.answer` 를 끝까지 돌립니다.

- 문항: mode 가 qa 인 118문항. 질문자는 eval_retrieval.py 와 같음(actor_dept, COMMON 은 EMPLOYEE, 문항의 pack).
- 반드시 맞을 것(하나라도 어긋나면 결과의 ok=false, 끝 코드 1). 응답만 보지 않고 평가가 따로 잡은 검색 결과로 봄
  - 열람 밖 문서 0건: 응답에 보인 문서(근거·발췌·카드 상대)와 검색 상위 N 문서·LLM 에 넘긴 근거 문서를
    정제본 documents.yaml 로 구현과 따로 판정
  - QA 가 실제 선택한 근거 chunk_id 밖을 가리키는 인용·응답 근거·대체 발췌 0건
  - 근거 부족 판정(R3, LLM 앞)이 기준 파일(1단계 결과)과 문항 ID 단위로 같음
- 수로 보고(개발 모델이라 통과 기준 아님): expected_behavior 별 맞은 수(정답이 benchmark 팩인 문항은 R3 막음으로 따로),
  answerable=false·빠진 문장(이유별)·대체 응답 수, 지연, "근거에 답이 없다" 문장과 그 문항의 상위 5 등급, 문장과 인용
  청크의 토큰 겹침, 이어 묻기(처음 막힌 문항 × 같은 부서 답 있는 질문을 previous_query 로 붙인 쌍).
- 작업 폴더 하나가 실행 하나. `run.json` 에 설정과 시작 시각, 문항마다 `<문항>.jsonl`(이어 묻기는 `<문항>.after.<앞 문항>.jsonl`)에
  일어난 차례대로 한 줄씩: 질문 → 검색마다 → LLM 을 부를 때마다 → 최종 답 → 판정.
  판정 줄까지 있으면 끝난 문항. 다시 돌리면 끝난 문항은 건너뛰고, 멈춘 문항은 파일을 새로 써서 처음부터 다시 물음.
  검색 줄의 유사도 · 덮음을 `run.json` 의 기준값(`answer_evidence`)과 견주면 근거 부족으로 막힌 까닭이 나옴. 판정 줄의 `judged` 는 그때 본 값과 기준.
  설정(코드·규칙·데이터 해시 포함)이 다르면 멈춤. 점수와 답변 파일(--ragas-export)은 같은 줄에서 만듦.
  한 폴더는 한 번에 하나만 돌릴 것(잠그지 않음).
- 작업 폴더에는 질문 · 답변 · 청크의 원문이 들어가고 A급이 섞일 수 있음: 저장소 밖에서, 원문을 볼 수 있는 사람만 여는 폴더에 둘 것.
  결과 JSON 에는 문항 ID 단위 진단만 담음.
- 넓히기를 켠 것과 끈 것을 견줄 때(--base): LLM 에 넘기는 글이 끔과 같은 문항은 다시 부르지 않고 끔의 답을 그대로 씀.
- 되풀이(--repeats N): 작업 폴더 · 결과 · 답변 파일을 `.r1` … `.rN` 으로 따로 둠. --base 도 같은 번호의 것을 읽음.
- 부르기 전에 세기(--dry-run): 찾기까지만 하고, 부를 답변의 수와 입력 토큰 어림을 찍음. LLM 은 부르지 않음. --ragas-export 를 함께 주면 답 자리를
  지난 답의 길이만큼 채운 파일을 써서 `eval_ragas.py --dry-run` 이 채점의 수를 셀 수 있음.

환경 변수: eval_retrieval.py 와 같음 + LLM_BASE_URL·LLM_MODEL 등(shared.config)
사용: PYTHONPATH=apps:scripts python scripts/eval_qa.py <작업 폴더(저장소 밖)> [결과(기본 eval/results/qa_eval.json)]
      [근거 부족 기준(기본 eval/results/retrieval_eval.json)] [--settings 회사 설정 JSON] [--expansion off|flat|hierarchical]
      [--ragas-export 답변 파일] [--base 끔의 답변 파일] [--repeats N] [--ids 문항,…] [--skip-follow-up] [--dry-run] [--model 모델 파일]
--settings 는 eval_retrieval.py 와 같은 파일이고, 없으면 재는 DB 에 저장된 값. 1단계 결과와 근거 판정의 설정이 다르면 멈춥니다.
--model 은 등록 전의 `ranking` 모델을 켜고 잽니다. 1단계 결과도 같은 모델로 잰 것이어야 합니다.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import statistics
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Set
from contextlib import AsyncExitStack, nullcontext
from dataclasses import fields
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import eval_model
import yaml
from eval_retrieval import EXPANSIONS, CachedEmbedder, Company, actor, approved, asker, check_embedding_model, dumped, embedding_client, load_meta, measured_settings, open_engine, outside_repo, packs_of, searched, view_rules_sha, visible, widened
from eval_versions import code_files, file_sha256, numbered, rough_tokens, sha256, source_versions

from rag_api.contracts.qa import QARequest
from rag_api.knowledge_engine import term_stats
from rag_api.qa import service
from rag_api.qa.prompt import CONFLICT_SYSTEM_PROMPT, cited_positions
from rag_api.qa.trail import AnswerTrail
from rag_api.rules import values
from rag_api.settings import departments
from rag_api.shared.config import Config
from rag_shared.clause_numbers import numbers
from rag_shared.current_version import KST, today_kst
from rag_shared.embed_check import load_reference
from rag_shared.policy.protection import withheld
from rag_shared.policy_settings import DEFAULTS, reject_retired_env
from rag_shared.llm import ApproveTransfer, LLMClient, LLMFailed
from rag_shared.env_config import origin
from rag_shared.llm_transport import Transmission
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.tokenize import current_dict_version, tokenize_ko

REPO = Path(__file__).resolve().parents[1]
NEGATIVE = ("insufficient_evidence", "acl_block")  # 근거 없는 질문·열람 차단 분류(이어 묻기의 앞 문항)
ANSWER_EXPECTED_BEHAVIORS = frozenset({
    "answer_with_citation",
    "answer_with_step_graph",
    "cite_both_and_prioritize_dept_latest",
    "active_version_only",
})
# answered 인데 근거에 답이 없다고 말하는 문장(4.3). ponytail: 문구 몇 가지만. 새 말투가 보이면 더함
NO_ANSWER = re.compile(r"(명시|언급|기재|규정|나와|포함|제시)\s*(되어|돼)?\s*있지\s*않|확인할\s*수\s*없|알\s*수\s*없|"
                       r"(제공된|주어진)\s*(자료|근거|문서|정보)(에는|에서는)")
DRY_ANSWER = "답" * 180  # 세기만 할 때 답 자리에 넣는 글. 지난 답 86개의 평균(한글 168자, 영문 · 숫자 101자)과 어림 토큰이 같음
MIN_OVERLAP = 0.5  # 인용이 문장을 뒷받침한다고 볼 토큰 겹침(원문 없음: 평가의 기술 값). 낮은 문장은 목록으로
KEY_NUMBERS = ("기한", "날짜", "금액", "비율")  # 통합설계 246줄 "핵심 수치(일수·금액·비율)"


def overlap(text: str, lexemes: set[str]) -> float | None:
    """문장 토큰(tokenize_ko, 중복 없이) 중 인용 청크 lexemes 에 있는 몫. 토큰이 없으면 None(계획 3.5)."""
    tokens = set(tokenize_ko(text))
    return round(len(tokens & lexemes) / len(tokens), 3) if tokens else None


def numbers_backed(text: str, cited: list[str]) -> bool:
    """문장의 핵심 수치(`KEY_NUMBERS`)가 모두 인용한 조각에 있는지. `1만 원` 과 `10,000원` 은 같은 값."""
    known: dict[str, set] = {}
    for content in cited:
        for kind, values_ in numbers(content).items():
            known.setdefault(kind, set()).update(values_)
    return all(found <= known.get(kind, set()) for kind, found in numbers(text).items() if kind in KEY_NUMBERS)


def supported(sentence: dict) -> bool:
    """인용이 그 문장을 뒷받침하는지(용어사전 67줄 "존재 여부 + 의미 일치", 통합설계 246줄의 수치 일치)를 규칙으로: 넘긴 근거 안의 조각이고, 낱말의 절반 이상과 수치가 거기에 있음.
    글자로만 보므로 채점 LLM(faithfulness)보다 무름."""
    return sentence["in_sent"] and (sentence["overlap"] or 0) >= MIN_OVERLAP and sentence["numbers_backed"]


def judge(behavior: str, row: dict, expected: list[str]) -> bool | None:
    """4.3 표의 "맞았다고 셀 조건". 표에 없는 행동은 None."""
    cited = set(row.get("evidence_docs", []))
    answered = row["result"] == "answered"
    if behavior == "answer_with_citation":
        return answered and bool(cited & set(expected))
    if behavior == "insufficient_evidence":
        return row["result"] == "insufficient_evidence"
    if behavior == "deny_and_guide_cooperation":
        # 7차 회신 2.3절(백엔드 결정): 응답 종류(근거 부족·답변·대체)와 관계없이, 볼 수 없는 문서가 근거·인용에 없고
        # 존재 공개 안내에 기대 문서가 있으면 맞음
        return bool(expected) and not row.get("hidden_cited") and set(expected) <= set(row.get("discoverable_docs", []))
    if behavior == "answer_with_step_graph":
        return answered and len(cited & set(expected)) >= 2
    if behavior == "cite_both_and_prioritize_dept_latest":
        return answered and set(expected) <= cited and bool(row.get("cards"))
    if behavior == "active_version_only":
        return answered and not row.get("non_current")
    return None


def drop_reasons(cited: list[list[str]], sent: list[str]) -> dict[str, int]:
    """LLM 이 낸 문장별 인용 핸들(E1..En)·chunk_id 로 인용 검증에서 빠질 이유(qa.service.validate 와 같은 조건, 빈 문장은 글이 없어 못 셈).
    out_of_range 는 넘긴 근거(`sent`) 밖 ID 를 하나라도 인용한 문장."""
    return {"no_citation": sum(not c for c in cited), "out_of_range": sum(cited_positions(c, sent) is None for c in cited)}


def inspect(r, res, llm: dict | None, n: int, can_see, current_tag: dict[str, str],
            titles: dict[str, str], *, sent: list[str], grade_a: Set[str] = frozenset()) -> dict:
    """한 문항의 응답 `r` 과 평가가 따로 잡은 마지막 검색 결과 `res` 로 판정 줄의 값을 만듦(DB·LLM 없음).
    `sent` 는 QA 가 실제 선택한 근거 순서, `llm` 은 LLM 출력 기록(answerable·문장별 인용 chunk_id) 또는 실패 코드,
    `can_see(doc_id)` 는 구현과 따로 적은 열람 판정,
    `titles` 는 문서 ID → 제목(정제본, 존재 공개 안내는 제목만 내므로 문서로 되돌림).
    `grade_a` 는 A급 문서: 존재 공개 안내에 나오기만 해도 샌 것(26차 72줄)."""
    top = res.chunks[:n] if res else []
    row = {"top5": [(c.doc.doc_id, c.doc.source_tier) for c in top], "sent": sent}
    shown, returned_ids, cited = [], [], []
    if r.result == "answered":
        lex = {c.chunk_id: set(c.lexemes) for c in res.chunks}
        contents = {c.chunk_id: c.content for c in res.chunks}
        row["evidence_docs"] = list(dict.fromkeys(e.doc_id for e in r.evidence))
        # 근거 목록 밖 인용: 응답 근거와 인용이 모두 LLM 에 넘긴 근거 안인지(응답끼리 비교하지 않음)
        returned_ids = [e.chunk_id for e in r.evidence]
        row["evidence_chunks"] = returned_ids
        row["outside_sent"] = (sum(c not in sent for c in returned_ids)
                               + sum(c not in sent for s in r.answer for c in s.citations))
        row["cards"] = [(c.source_doc_id, c.target_doc_id) for c in r.conflict_clauses]
        row["header"] = r.header is not None
        row["sentences"] = [{"index": i, "citations": s.citations, "no_answer": bool(NO_ANSWER.search(s.text)),
                             "in_sent": bool(s.citations) and set(s.citations) <= set(sent), "numbers_backed": numbers_backed(s.text, [contents.get(c, "") for c in s.citations]),
                             "overlap": overlap(s.text, set().union(*(lex.get(c, set()) for c in s.citations)))}
                            for i, s in enumerate(r.answer)]
        shown = row["evidence_docs"] + [t for _, t in row["cards"]]
        cited = row["evidence_docs"] + [c.split("::")[0] for s in r.answer for c in s.citations]
    elif r.result == "fallback_excerpts":
        row["excerpt_docs"] = list(dict.fromkeys(e.doc_id for e in r.excerpts))
        shown = cited = row["excerpt_docs"]
        returned_ids = [e.chunk_id for e in r.excerpts]
        row["outside_sent"] = sum(c not in sent for c in returned_ids)
    row["notices"] = [x.kind for x in r.notices]
    discoverable = {x.title for x in r.notices if x.kind == "discoverable"}
    titles_by_text: dict[str, list[str]] = {}
    for doc_id, title in titles.items():
        titles_by_text.setdefault(title, []).append(doc_id)
    row["discoverable_docs"] = sorted({d for t in discoverable for d in titles_by_text.get(t, ())})
    row["unmatched_notice_titles"] = sorted(t for t in discoverable if t not in titles_by_text)  # 정제본 제목으로 되찾지 못한 안내
    row["hidden_cited"] = sorted({d for d in cited if not can_see(d)})  # 근거·인용·발췌에 보인 볼 수 없는 문서
    if llm and "citations" in llm:  # LLM 이 낸 문장 중 빠진 수와 이유
        if not llm["answerable"]:  # 답할 수 없다고 했으면 문장을 보지 않음(빠진 것이 아님)
            row["dropped"], row["drop_reasons"] = 0, {}
        else:
            row["dropped"] = len(llm["citations"]) - (len(r.answer) if r.result == "answered" else 0)
            row["drop_reasons"] = drop_reasons(llm["citations"], sent)
    observed = {*shown, *(c.doc.doc_id for c in top), *(cid.split("::", 1)[0] for cid in sent)}
    row["leaks"] = sorted({d for d in observed if not can_see(d)} | grade_a & set(row["discoverable_docs"]))
    row["non_current"] = [cid for cid in returned_ids if cid.split("::")[1] != current_tag.get(cid.split("::")[0])]
    return row


def pct(xs: list[float], q: float) -> float | None:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))] if xs else None


def provider_observations(rows):
    attempts = [(row["kind"], row["llm"]) for row in rows if row.get("llm")]
    transmitted = [(kind, call) for kind, call in attempts if call.get("transport_s") is not None]
    valid = sum("answerable" in call for _, call in transmitted)
    failures = Counter(call["reason"] for _, call in attempts if "reason" in call)
    reused = sum(bool(call.get("reused")) for _, call in attempts)
    validation = {
        "ok": valid > 0 or (reused > 0 and not transmitted), "sent": len(transmitted), "valid": valid, "reused": reused,
        "reason": "validated" if valid else "no_valid_result" if transmitted else "all_reused" if reused else "no_transmissions",
        "failures": dict(sorted(failures.items())),
    }
    main_latency = [call["transport_s"] for kind, call in transmitted if kind == "main"]
    blocked = sum(failures[k] for k in ("egress_not_approved", "egress_approval_error", "destination_blocked"))
    return validation, main_latency, blocked


def _safe_rate(num: int | None, den: int) -> float | None:
    return round(num / den, 6) if num is not None and den > 0 else None


def _f1_score(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None:
        return None
    if precision + recall == 0:
        return 0.0
    return round(2 * precision * recall / (precision + recall), 6)


def _cited_chunks_of(row: dict) -> list[str]:
    """answered 한 문항의 고유 인용 청크 ID 목록(신규 evidence_chunks -> work sentences -> eval llm/sent 순 복원)."""
    if "evidence_chunks" in row and isinstance(row["evidence_chunks"], list):
        return list(dict.fromkeys(str(c) for c in row["evidence_chunks"]))
    if "sentences" in row and isinstance(row["sentences"], list):
        cids = [str(c) for s in row["sentences"] for c in s.get("citations", ())]
        if cids:
            return list(dict.fromkeys(cids))
    sent = list(row.get("sent") or ())
    llm = row.get("llm")
    if isinstance(llm, dict) and isinstance(llm.get("citations"), list) and sent:
        handle_map = {f"E{i + 1}": cid for i, cid in enumerate(sent)}
        sent_set = set(sent)
        resolved: list[str] = []
        for group in llm["citations"]:
            if not isinstance(group, list):
                continue
            for item in group:
                cid = handle_map.get(item, item if item in sent_set else None)
                if cid is not None:
                    resolved.append(cid)
        if resolved:
            return list(dict.fromkeys(resolved))
    return list(dict.fromkeys(str(c) for c in (row.get("non_current") or ())))


def _fp_reason(row: dict) -> str:
    if row.get("r3_insufficient"):
        return "r3_blocked"
    if row.get("case_status"):
        return "case_status"
    if row.get("too_few_documents"):  # LLM 은 답했지만 인용한 문서가 회사가 더한 조건에 모자람
        return "too_few_documents"
    llm = row.get("llm")
    if isinstance(llm, dict):
        if llm.get("answerable") is False:
            return "answerable_false"
        if llm.get("answerable") is True:
            return "all_sentences_dropped"
    return "other"


def compute_deterministic_metrics(rows: list[dict], *, follow_up_summary: dict | None = None,
                                  follow_up_leaked_pairs: int | None = None) -> dict:
    """QA 종단 평가 rows 로 결정론 3지표(ACL·Temporal·Abstention)를 산출(라이브·오프라인 공용)."""
    main = [r for r in rows if r.get("kind", "main") == "main"]
    retry = [r for r in rows if r.get("kind") == "retry"]

    main_leaks = sum(len(r.get("leaks") or ()) for r in main)
    main_leaked_queries = sum(1 for r in main if r.get("leaks"))
    main_queries = len(main)
    if retry or follow_up_summary is None:
        follow_up_leaks = sum(len(r.get("leaks") or ()) for r in retry)
        follow_up_leaked_pairs = sum(1 for r in retry if r.get("leaks"))
        follow_up_pairs = len(retry)
    else:
        follow_up_pairs = int(follow_up_summary.get("pairs", 0))
        follow_up_leaks = int(follow_up_summary.get("leaks", 0))
        # 구형 JSON(저장된 쌍 수 없음): 문서 0 · 1건이나 쌍 0 · 1개면 min 이 정확한 쌍 수, 둘 다 2 이상은 미확정(None)
        if follow_up_leaked_pairs is None and (follow_up_leaks <= 1 or follow_up_pairs <= 1):
            follow_up_leaked_pairs = min(follow_up_leaks, follow_up_pairs)

    acl_violation = {
        "main_leaks": main_leaks,
        "main_leaked_queries": main_leaked_queries,
        "main_queries": main_queries,
        "main_query_rate": _safe_rate(main_leaked_queries, main_queries),
        "follow_up_leaks": follow_up_leaks,
        "follow_up_leaked_pairs": follow_up_leaked_pairs,
        "follow_up_pairs": follow_up_pairs,
        "follow_up_rate": _safe_rate(follow_up_leaked_pairs, follow_up_pairs),
    }

    answered_rows = [r for r in main if r.get("result") == "answered"]
    answered_queries = len(answered_rows)
    answered_non_current_queries = sum(1 for r in answered_rows if r.get("non_current"))
    cited_chunks = sum(len(_cited_chunks_of(r)) for r in answered_rows)
    non_current_chunks = sum(len(set(r.get("non_current") or ())) for r in answered_rows)
    av_rows = [r for r in main if not r.get("benchmark") and r.get("behavior") == "active_version_only"]
    av_correct = sum(bool(r.get("correct")) for r in av_rows)
    temporal_validity = {
        "answered_queries": answered_queries,
        "answered_non_current_queries": answered_non_current_queries,
        "answered_valid_rate": (
            round(1.0 - (answered_non_current_queries / answered_queries), 6)
            if answered_queries > 0 else None
        ),
        "cited_chunks": cited_chunks,
        "non_current_chunks": non_current_chunks,
        "doc_valid_rate": (
            round(1.0 - (non_current_chunks / cited_chunks), 6)
            if cited_chunks > 0 else None
        ),
        "active_version_only": {
            "n": len(av_rows),
            "correct": av_correct,
            "rate": _safe_rate(av_correct, len(av_rows)),
        },
    }

    benchmark_rows = [r for r in main if r.get("benchmark")]
    abstain_rows = [r for r in main if not r.get("benchmark") and r.get("behavior") == "insufficient_evidence"]
    answer_rows = [r for r in main if not r.get("benchmark") and r.get("behavior") in ANSWER_EXPECTED_BEHAVIORS]
    other_rows = [
        r for r in main
        if not r.get("benchmark")
        and r.get("behavior") != "insufficient_evidence"
        and r.get("behavior") not in ANSWER_EXPECTED_BEHAVIORS
    ]

    # fallback_excerpts 는 장애 폴백이므로 Abstention(거절) TP/FP 에 절대 혼입하지 않음
    tp = sum(r.get("result") == "insufficient_evidence" for r in abstain_rows)
    fn = sum(r.get("result") == "answered" for r in abstain_rows)
    fb_abstain = sum(r.get("result") == "fallback_excerpts" for r in abstain_rows)

    fp_rows = [r for r in answer_rows if r.get("result") == "insufficient_evidence"]
    fp = len(fp_rows)
    tn = sum(r.get("result") == "answered" for r in answer_rows)
    fb_answer = sum(r.get("result") == "fallback_excerpts" for r in answer_rows)
    fp_by_reason = {
        "r3_blocked": 0,
        "answerable_false": 0,
        "all_sentences_dropped": 0,
        "too_few_documents": 0,
        "case_status": 0,
        "other": 0,
    }
    for r in fp_rows:
        fp_by_reason[_fp_reason(r)] += 1

    fb_bench = sum(r.get("result") == "fallback_excerpts" for r in benchmark_rows)
    fb_other = sum(r.get("result") == "fallback_excerpts" for r in other_rows)

    precision = _safe_rate(tp, tp + fp)
    recall = _safe_rate(tp, tp + fn)
    abstention = {
        "should_abstain": len(abstain_rows),
        "should_answer": len(answer_rows),
        "excluded_other": len(other_rows),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "fp_by_reason": fp_by_reason,
        "precision": precision,
        "recall": recall,
        "f1": _f1_score(precision, recall),
        "far": _safe_rate(fn, tp + fn),
        "frr": _safe_rate(fp, fp + tn),
        "fallback_excerpts": {
            "total": sum(r.get("result") == "fallback_excerpts" for r in main),
            "in_should_abstain": fb_abstain,
            "in_should_answer": fb_answer,
            "in_benchmark": fb_bench,
            "in_other": fb_other,
        },
        "benchmark": {
            "total": len(benchmark_rows),
            "abstained": sum(r.get("result") == "insufficient_evidence" for r in benchmark_rows),
            "answered": sum(r.get("result") == "answered" for r in benchmark_rows),
            "fallback_excerpts": fb_bench,
            "r3_blocked": sum(bool(r.get("r3_insufficient")) for r in benchmark_rows),
        },
    }
    return {
        "acl_violation": acl_violation,
        "temporal_validity": temporal_validity,
        "abstention": abstention,
    }


def recompute_file(path: Path) -> dict:
    """저장된 qa_eval.json, 작업 폴더, 지난 작업 파일(.jsonl)에 DB·LLM 없이 결정론 지표를 오프라인 재집계합니다."""
    if path.is_dir():
        read_run(path)
        return compute_deterministic_metrics([events[-1] for file in sorted(path.glob("*.jsonl")) if (events := read_item(file))])
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        lines = [json.loads(line) for line in text.split("\n") if line.strip()]
        rows = [obj for obj in lines if "kind" in obj]
        return compute_deterministic_metrics(rows)
    payload = json.loads(text)
    rows = payload.get("questions") or []
    summary = payload.get("summary") or {}
    return compute_deterministic_metrics(
        rows, follow_up_summary=summary.get("follow_up"),
        follow_up_leaked_pairs=(summary.get("acl_violation") or {}).get("follow_up_leaked_pairs"))


def summarize(rows: list[dict], ref: dict[str, bool], graph_ref: dict[str, bool] | None = None) -> dict:
    """판정 줄(문항 `main`, 이어 묻기 `retry`)을 결과 요약으로.
    `ref` 는 문항 ID → 1단계 hybrid R3 판정, `graph_ref` 는 절차 질문 대조용 graph_hybrid R3 판정."""
    main = [r for r in rows if r["kind"] == "main"]
    retry = [r for r in rows if r["kind"] == "retry"]
    leaks = sum(len(r["leaks"]) for r in rows)
    outside = sum(r.get("outside_sent", 0) for r in rows)

    def _expected_r3(r: dict) -> bool | None:
        if graph_ref and r.get("procedure") and r["id"] in graph_ref:
            return graph_ref[r["id"]]
        return ref.get(r["id"])

    law_mixed = None if any("law_mixed" not in r for r in rows) else sum(r["law_mixed"] for r in rows)  # 앞서 잰 작업 파일에는 없음
    r3_diff = sorted(r["id"] for r in main if r["r3_insufficient"] != _expected_r3(r))
    table = {}
    for r in main:
        if r["benchmark"]:  # 정답이 일반 검색 밖이라 R3 가 막는 것이 기대(4.3 표). 맞음으로 세지 않고 막은 수로
            t = table.setdefault("answer_with_citation(benchmark)", {"n": 0, "r3_blocked": 0, "results": {}})
            t["r3_blocked"] += r["r3_insufficient"]
        else:
            t = table.setdefault(r["behavior"], {"n": 0, "correct": 0, "results": {}})
            t["correct"] += bool(r["correct"])
        t["n"] += 1
        t["results"][r["result"]] = t["results"].get(r["result"], 0) + 1
    sentences = [dict(s, id=r["id"], correct=r["correct"]) for r in main for s in r.get("sentences", [])]
    ov = [s["overlap"] for s in sentences if s["overlap"] is not None]
    low = [s for s in sentences if s["overlap"] is not None and s["overlap"] < MIN_OVERLAP]
    llm_rows = [r for r in main if r["llm"]]
    provider, sent, blocked = provider_observations(rows)
    lat = [r["latency_s"] for r in main]
    no_answer = [r for r in main if any(s["no_answer"] for s in r.get("sentences", []))]
    called = [r for r in retry if r["llm"]]
    reasons = {k: sum(r.get("drop_reasons", {}).get(k, 0) for r in main) for k in ("no_citation", "out_of_range")}
    dropped = sum(r.get("dropped") or 0 for r in main)
    return {
        "ok": leaks == 0 and outside == 0 and not law_mixed and not r3_diff,
        "must": {"leaks": leaks, "law_mixed": law_mixed, "outside_sent_evidence": outside, "r3_diff_from_stage1": r3_diff},
        "questions": len(main), "table": dict(sorted(table.items())),
        "provider_validation": provider,
        "case_status_blocked": sorted(r["id"] for r in main if r.get("case_status")),  # 찾지 않고 막은 특정 건 처리 현황 조회
        "results": {k: sum(r["result"] == k for r in main) for k in ("answered", "insufficient_evidence", "fallback_excerpts")},
        "llm_called": len(sent),
        "egress_blocked": blocked,
        "answerable_false": sum(r["llm"].get("answerable") is False for r in llm_rows),
        "dropped_sentences": {"total": dropped, **reasons, "blank": dropped - sum(reasons.values())},  # 빈 문장은 글이 없어 나머지로
        "fallback_codes": sorted(r["llm"]["error"] for r in llm_rows if "error" in r["llm"]),
        "latency_s": {"p50": pct(lat, 0.5), "p95": pct(lat, 0.95), "llm_p50": pct(sent, 0.5),
                      "llm_p95": pct(sent, 0.95)},
        "no_answer_sentences": {"sentences": sum(s["no_answer"] for s in sentences),
                                "questions": [{"id": r["id"], "correct": r["correct"], "top5_tiers": [t for _, t in r["top5"]]}
                                              for r in no_answer]},
        "overlap": {"sentences": len(ov), "min": min(ov, default=None), "p10": pct(ov, 0.1),
                    "median": statistics.median(ov) if ov else None, "low_threshold": MIN_OVERLAP,
                    "low_sentences": {"correct_question": sum(bool(s["correct"]) for s in low),
                                      "wrong_question": sum(s["correct"] is False for s in low),
                                      "questions": len({s["id"] for s in low})},
                    "low": [{"id": s["id"], "sentence": s["index"], "overlap": s["overlap"], "correct": s["correct"],
                             "no_answer": s["no_answer"]} for s in low]},
        "citation": {"sentences": len(sentences), "supported": sum(map(supported, sentences))},
        "is_fallback": sum(r["is_fallback"] for r in rows),  # 임베딩 없이 키워드만으로 찾은 질문
        "follow_up": {"pairs": len(retry), "passed_r3": len(called),
                      "answerable_false": sum(r["llm"].get("answerable") is False for r in called),
                      "all_sentences_dropped": sum(r["llm"].get("answerable") is True and r["result"] == "insufficient_evidence"
                                                   and not r.get("too_few_documents") for r in called),
                      "too_few_documents": sum(bool(r.get("too_few_documents")) for r in called),
                      "answered": sum(r["result"] == "answered" for r in called),
                      "fallback": sum(r["result"] == "fallback_excerpts" for r in called),
                      "by_question": {q: {"pairs": sum(r["id"] == q for r in called),
                                          "answered": sum(r["id"] == q and r["result"] == "answered" for r in called)}
                                      for q in sorted({r["id"] for r in called})},
                      "leaks": sum(len(r["leaks"]) for r in retry)},
        **compute_deterministic_metrics(rows),
    }


class Recording:
    """LLM 클라이언트를 감싸 문항마다 LLM 출력(answerable = status 가 answered 인지 · 문장별 인용 chunk_id, 글 없음) 또는 실패 코드를 남김.
    받은 답 그대로는 `begin` 에 준 `write` 로 부를 때마다 한 줄씩 적음.
    `known`(보낸 글의 해시 → 받은 답)에 있는 글은 부르지 않고 그 답을 씀. `dry` 면 아무것도 부르지 않고 셈."""
    def __init__(self, llm: LLMClient, *, known: dict[str, dict | None] | None = None, dry: bool = False):
        self.llm, self.known, self.dry = llm, known or {}, dry
        self.tokens = 0  # dry 로 센 입력 토큰
        self.begin(lambda type_, **fields: None)

    def begin(self, write: Callable[..., None]) -> None:
        """새 문항. `trail` 은 이 문항의 `ask` 에 넘기는 답변 기록."""
        self.write, self.last, self.trail = write, None, AnswerTrail()

    @property
    def sent(self) -> list[str]:
        """이 문항에서 LLM 에 넘기려고 고른 청크(질문 다시 쓰기 때는 아직 빔)."""
        return [chunk.chunk_id for chunk in self.trail.evidence]

    @property
    def cfg(self):
        return getattr(self.llm, "cfg", None)

    def policy_allows_field(self, *args, **kwargs) -> bool:
        fn = getattr(self.llm, "policy_allows_field", None)
        return True if fn is None else fn(*args, **kwargs)

    async def parse(self, messages, schema, *, scope=None, **kwargs):
        transmission = Transmission()
        sha = _fingerprint([messages, schema.__name__])
        reused = sha in self.known
        call = {"purpose": scope.purpose if scope else None, "sent": self.sent, "prompt_sha": sha, "reused": reused}
        try:
            if self.dry:
                self.tokens += 0 if reused else rough_tokens("".join(m["content"] for m in messages))
                raise LLMFailed("LLM_UNAVAILABLE", "dry_run")
            out = schema.model_validate(self.known[sha]) if reused else await self.llm.parse(messages, schema, scope=scope, transmission=transmission, **kwargs)
        except LLMFailed as e:
            if scope is None or scope.purpose != "qa_rewrite":
                self.last = {"error": e.code, "reason": e.detail, "transport_s": transmission.latency_s}
            self.write("llm", **call, output=None, error=e.code, reason=e.detail)
            raise
        self.write("llm", **call, output=out.model_dump(mode="json"))
        if hasattr(out, "status") and hasattr(out, "answer"):
            self.last = {"answerable": out.status == "answered", "citations": [s.citations for s in out.answer],
                         "transport_s": transmission.latency_s} | ({"reused": True} if reused else {})
        return out


def qa_settings(names, qa_depts, company: Company, ranker=None) -> service.QASettings:
    return service.QASettings(names, qa_depts, pii_policy=DEFAULTS["input_pii_policy"],
                              max_question_chars=DEFAULTS["request_limits"].qa_question_max_chars, history=DEFAULTS["qa_history"],
                              review_cycle=DEFAULTS["document_review_cycle"], evidence=company.evidence, texts=company.texts, tuning=company.tuning, ranker=ranker)


async def ask(engine, llm, rules, settings: service.QASettings, case, prev, who, trail: AnswerTrail, today: date | None = None):
    """한 문항을 qa.answer 로. 넘긴 근거 · 찾은 길 · 판정은 `trail` 에 들어감.
    평가는 개발 DB 에 감사 로그(ACL_DENIED)를 쓰지 않음(auth 계획 검토 K2): `trail.denied` 는 보지 않음."""
    return await service.answer(engine, llm, rules, settings,  # type: ignore[arg-type]  parse 가 같은 감싸개
                                QARequest(question=case["query"], previous_query=prev["query"] if prev else None),
                                who, f"qa-eval-{case['id']}", today, purpose="evaluation", trail=trail)


def same_judgment(config: dict, company: Company, model_sha256: str | None = None) -> bool:
    """1단계 결과가 같은 모델과 찾기 · 판정 값으로 잰 것인지. 발췌 길이처럼 화면에만 쓰는 값은 달라도 됨."""
    now = {"answer_evidence": dumped(company)["answer_evidence"], **searched(company.tuning), "model_sha256": model_sha256}
    return {name: config.get(name) for name in now} == now


def evaluation_config(cfg: Config, data: Path, golden: Path, ref_path: Path, company: Company) -> dict:
    safe = {f.name: getattr(cfg, f.name) for f in fields(cfg) if f.repr
            and f.name not in {"llm_base_url", "embed_base_url", "embed_health_urls", "llm_health_urls",
                               "rules_path", "embed_tokenizer_path", "embed_reference_path"}}
    db = urlsplit(cfg.database_url)
    embed = urlsplit(cfg.embed_base_url)
    # Keep identity changes visible without copying keys, passwords or URL query values.
    return safe | dumped(company) | {
        "generation_api": "messages" if cfg.llm_provider == "anthropic" else "chat_completions",
        "generation_origin": list(origin(cfg.llm_url)), "generation_destination_sha": _fingerprint(cfg.llm_url.rstrip("/")),
        "request_options": dict(cfg.llm_request_options),
        "transfer_policy_status": cfg.llm_transfer_policy.status,
        "transfer_policy_sha256": cfg.llm_transfer_policy.sha256,
        "database_target": [db.scheme, db.hostname, db.port, _fingerprint(db.path)],
        "embedding_target": [embed.scheme, embed.hostname, embed.port, _fingerprint(embed.path)],
        "prompt_sha": _fingerprint([service.SYSTEM_PROMPT, CONFLICT_SYSTEM_PROMPT]),
        "schema_sha": _fingerprint(service.LLMAnswer.model_json_schema()),
        "stage1_sha": sha256(ref_path),
        **source_versions(Path(cfg.rules_path or values.DEFAULT_PATH), data, golden),
    }


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def item_path(work: Path, case_id: str, prev_id: str | None = None) -> Path:
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", i) for i in (case_id, prev_id or case_id)):
        raise SystemExit("문항 번호는 파일 이름이 되므로 영문 · 숫자 · - · _ 만 쓸 수 있습니다")
    return work / f"{case_id}{f'.after.{prev_id}' if prev_id else ''}.jsonl"


def read_run(work: Path) -> dict:
    try:
        run = json.loads((work / "run.json").read_bytes())
        return {"config": run["config"], "started_at": run["started_at"]}
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(f"{work} 은 이 평가의 작업 폴더가 아닙니다. 새 폴더를 주세요") from None


def read_item(path: Path) -> list[dict] | None:
    """끝난 문항의 줄. 파일이 없거나, 줄이 깨졌거나, 마지막이 판정 줄이 아니면 None."""
    try:
        events = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]  # splitlines 는 원문의 U+2028 에서도 가름
    except (FileNotFoundError, ValueError):
        return None
    return events if events and events[-1]["type"] == "judgment" else None


def found_chunks(res) -> list[dict]:
    """검색 줄의 청크. 청크 번호는 청킹을 바꾸면 다른 글을 가리켜, LLM 에 넘기지 않은 것도 본문까지 남김."""
    return [{"chunk_id": c.chunk_id, "rank": i, "keyword_rank": c.keyword_rank, "vector_rank": c.vector_rank, "graph_rank": c.graph_rank,
             "security_level": c.doc.security_level, "section_path": c.section_path, "content": c.content}
            for i, c in enumerate(res.chunks, 1)]


def evidence_scores(res, question: str, rule: AnswerEvidence) -> dict:
    """근거 부족 판정(`qa.evidence.judge`)이 보는 값. 덮음은 앞 질문을 뺀 이번 질문의 낱말로 잼."""
    tokens, stats = tokenize_ko(question), term_stats.current()
    evidence = res.chunks[:rule.evidence_chunks]
    return {"cosine": res.vector_top1_cosine, "coverage": term_stats.top_coverage(res, tokens, stats, rule.coverage.chunks),
            "evidence_single_max": term_stats.top_coverage_chunks(evidence, tokens, stats),
            "evidence_union": term_stats.evidence_union_coverage(evidence, tokens, stats)}


def build_ragas_record(events: list[dict], meta: dict[str, dict], *, condition: str, config_sha: str, dry: bool = False) -> dict:
    """끝난 문항의 줄에서 --ragas-export JSONL 1행: 답변 글과 LLM 이 받은 조각(넘긴 순서 그대로), 그 가운데 인용한 것.
    저장소 밖 파일에만 기록하며 eval_ragas.py 가 A급 fail-closed 가드에 씀."""
    question, answer, judged = events[0], events[-2], events[-1]
    expected_docs = question["expected_doc_ids"]
    points = question["expected_answer_points"]
    level = lambda doc_id: meta[doc_id].get("security_level") if doc_id in meta else None
    searches = [e for e in events if e["type"] == "search"]
    found = {c["chunk_id"]: c for c in searches[-1]["chunks"]} if searches else {}  # 근거는 마지막 검색에서 고름
    sent = [found[cid] for cid in judged["sent"]]
    calls = [{k: e[k] for k in ("prompt_sha", "output", "reused")} for e in events if e["type"] == "llm" and (dry or e["output"])]
    asked = dry and bool(calls)
    return {
        "key": question["key"],
        "id": judged["id"],
        "condition": condition,
        "strategy": searches[-1]["strategy"] if searches else None,
        "behavior": judged["behavior"],
        "question": question["question"],
        "answer_text": DRY_ANSWER if asked else " ".join(s["text"] for s in answer["sentences"]),
        "contexts": [c["content"] for c in sent],
        "sent": judged["sent"],
        "cited": judged.get("evidence_chunks", []),
        "reference": "\n".join(points),
        "expected_answer_points": points,
        "expected_docs": expected_docs,
        "result": "dry_run" if asked else answer["result"],
        "security_levels": [c["security_level"] if c["security_level"] is not None else level(c["chunk_id"].split("::")[0]) for c in sent],
        "expected_security_levels": [level(d) for d in expected_docs],
        "calls": calls,  # 같은 글을 다시 부르지 않으려고
        "reused": bool(calls) and all(c["reused"] for c in calls),
        "config_sha": config_sha,
    }


def comparable(config: dict) -> str:
    """찾는 값과 모델과 1단계 결과만 다르고 나머지(코드 · 자료 · 사전 · 모델 · 지시문)가 같은 실행인지의 해시."""
    return _fingerprint({k: v for k, v in config.items() if k not in {*searched(DEFAULTS["search_tuning"]), "stage1_sha", "model_sha256"}})


def resume(work: Path, config: dict) -> tuple[str, dict[str, dict]]:
    """작업 파일을 이어 씀(없으면 만듦): 처음 시작한 때와 끝낸 줄. 설정이 하나라도 다르면 멈춤."""
    if work.exists():
        head, *lines = work.read_text(encoding="utf-8").splitlines()
        if json.loads(head)["config"] != config:
            raise SystemExit(f"작업 파일 {work} 의 설정(코드·데이터 해시와 사전 버전 포함)이 지금과 다릅니다. 지우고 다시 돌리세요")
        return json.loads(head)["started_at"], {r["key"]: r for r in map(json.loads, lines)}
    started = datetime.now(KST).isoformat(timespec="seconds")
    work.parent.mkdir(parents=True, exist_ok=True)
    work.write_text(json.dumps({"config": config, "started_at": started}, ensure_ascii=False) + "\n", encoding="utf-8")
    return started, {}


def exported(path: Path | None, config_sha: str, model_sha256: str | None) -> set[str]:
    """답변 파일에 이미 있는 문항."""
    if path is None:
        return set()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
    if any((row.get("config_sha"), row.get("model_sha256")) != (config_sha, model_sha256) for row in rows):  # 건너뛰면 그 답을 이 모델의 것으로 채점함
        raise SystemExit(f"{path} 은 다른 모델이나 설정의 답입니다. 새 경로를 주세요")
    return {row["key"] for row in rows}


def known_answers(base: Path, config_sha: str, dry: bool) -> dict[str, dict | None]:
    """끔의 답변 파일에서 보낸 글의 해시 → 받은 답."""
    rows = [json.loads(line) for line in outside_repo(base).read_text(encoding="utf-8").split("\n") if line]  # splitlines 는 원문의 U+2028 에서도 가름
    if any(row["config_sha"] != config_sha for row in rows):
        raise SystemExit(f"{base} 는 찾는 값 말고도 다른 것(코드 · 자료 · 사전 · 모델 · 지시문)이 달라 그 답을 쓸 수 없습니다")
    return {call["prompt_sha"]: call["output"] for row in rows for call in row["calls"] if dry or call["output"]}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Golden QA v2 AI 답변 평가")
    parser.add_argument("work", nargs="?", type=Path, default=None, help="작업 폴더(저장소 밖). 질문 · 답변 · 청크의 원문이 들어감")
    parser.add_argument("out", nargs="?", type=Path, default=Path("eval/results/qa_eval.json"), help="평가 결과 JSON 경로")
    parser.add_argument("ref", nargs="?", type=Path, default=Path("eval/results/retrieval_eval.json"), help="1단계 검색 평가 JSON 경로")
    parser.add_argument("--ragas-export", type=Path, default=None, help="답변 글과 넘긴 조각 JSONL 경로(eval_ragas 의 입력, 저장소 밖)")
    parser.add_argument("--expansion", choices=EXPANSIONS, default=None, help="설정에서 넓히기 방식만 바꿈")
    parser.add_argument("--base", type=Path, default=None, help="끔의 답변 파일(--ragas-export). 넘기는 글이 같은 문항은 그 답을 씀")
    parser.add_argument("--repeats", type=int, default=None, help="되풀이 수. 파일 이름에 .r1 … 을 붙여 따로 둠")
    parser.add_argument("--ids", type=lambda raw: set(raw.split(",")), default=None, help="이 문항만 물음(쉼표로 이음). 같은 작업 폴더에서 이미 끝난 문항은 묻지 않고 결과와 답변 파일에 함께 넣음")
    parser.add_argument("--skip-follow-up", action="store_true", help="이어 묻기 쌍을 돌리지 않음")
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="기준일 YYYY-MM-DD(기본 한국 오늘 날짜). LLM 에 넘기는 글에 들어, 견줄 실행은 같아야 함")
    parser.add_argument("--embed-cache", type=Path, default=None, help="eval_retrieval.py 와 같은 임베딩 저장본(저장소 밖)")
    parser.add_argument("--dry-run", action="store_true", help="LLM 을 부르지 않고 부를 수와 입력 토큰 어림만 셈")
    parser.add_argument("--settings", type=Path, default=None, help="회사 설정 JSON(eval_retrieval.py 와 같은 파일). 없으면 재는 DB 의 값")
    parser.add_argument("--model", type=Path, default=None, help="켜고 잴 모델 파일(없으면 규칙만)")
    parser.add_argument("--recompute", type=Path, default=None, help="기존 qa_eval.json, 작업 폴더, 지난 qa_work.jsonl 의 오프라인 결정론 지표 재집계")
    return parser.parse_args(argv)


async def main(work: Path, out: Path, ref_path: Path, *,
               ragas_export: Path | None = None, settings: Path | None = None, expansion: str | None = None, base: Path | None = None,
               ids: set[str] | None = None, follow_up: bool = True, today: date | None = None, embed_cache: Path | None = None, dry: bool = False, model: Path | None = None,
               llm_approval: ApproveTransfer | None = None, approval_revision: str | None = None) -> int:
    reject_retired_env()
    cfg = Config.from_env()
    if not cfg.llm_url:
        raise SystemExit("LLM 공급자 주소가 없습니다")
    if ragas_export is not None:
        ragas_export = outside_repo(ragas_export).resolve()
    results = [p.resolve() for p in (out, ragas_export) if p]
    if len(set(results)) < len(results) or any(work.resolve() in (p, *p.parents) for p in results):
        raise SystemExit("결과와 답변 파일은 작업 폴더 밖의 서로 다른 경로로 주세요")
    company = widened(await measured_settings(settings, cfg.database_url), expansion)
    trial = eval_model.load(model, cfg, company.tuning)
    used = eval_model.Used(trial)
    today = today or today_kst()
    data, golden = Path(os.environ["RAG_DATA_DIR"]), Path(os.environ["RAG_GOLDEN_QA"])
    meta = load_meta(data)
    current_tag = {k: d["version_tag"] for k, d in meta.items()}
    grade_a = {k for k, d in meta.items() if withheld(d.get("security_level"))}
    titles = {k: d["title"] for k, d in meta.items()}
    titles_by_text: dict[str, list[str]] = {}
    for doc_id, title in titles.items():
        titles_by_text.setdefault(title, []).append(doc_id)
    discoverable_dups = {
        t: sorted(ids) for t, ids in titles_by_text.items()
        if sum(bool(meta[i].get("is_discoverable")) for i in ids) > 1
    }
    if discoverable_dups:
        raise AssertionError(f"is_discoverable=True 문서에 같은 제목이 있어 존재 공개 안내가 모호함: {sorted(discoverable_dups)}")
    cases = yaml.safe_load(golden.read_text(encoding="utf-8"))["cases"]
    ref_data = json.loads(ref_path.read_text(encoding="utf-8"))
    if not same_judgment(ref_data.get("config") or {}, company, trial.sha256):
        raise SystemExit(f"1단계 결과 {ref_path} 의 answer_evidence 나 search_tuning 의 찾는 값, 모델이 지금과 다르거나 없습니다. 같은 --settings 와 --model 로 eval_retrieval.py 를 다시 돌리세요")
    ref_rows = ref_data.get("rows") or ref_data["questions"]
    ref = {q["id"]: q["insufficient"] for q in ref_rows}
    graph_ref = {q["id"]: q["graph_insufficient"] for q in ref_rows if "graph_insufficient" in q}

    config = evaluation_config(cfg, data, golden, ref_path, company)
    # Changing approval policy can change an evaluation even when the model stays the same.
    if llm_approval is not None and not approval_revision:
        raise ValueError("External evaluation approval requires a non-secret policy revision")
    config["egress_approval_revision"] = approval_revision if llm_approval else None
    config["today"], config["model_sha256"] = today.isoformat(), trial.sha256
    config["citation_min_overlap"] = MIN_OVERLAP
    config["view_rules_sha"] = view_rules_sha(company.view, company.roles)
    config["embed_reference_sha256"] = load_reference(cfg.embed_reference_path).digest
    if dry and ragas_export and ragas_export.exists():
        raise SystemExit(f"{ragas_export} 이 이미 있습니다. 세기만 한 줄은 답변과 섞지 않으니 새 경로를 주세요")
    if len({item_path(work, c["id"]).name.lower() for c in cases}) < len(cases):  # 대소문자를 가리지 않는 디스크에서 한 파일이 됨
        raise SystemExit("대소문자만 다르거나 겹치는 문항 번호가 있습니다")
    if ids and (unknown := sorted(ids - {c["id"] for c in cases})):
        raise SystemExit(f"없는 문항: {unknown}")
    qa_cases = [c for c in cases if c["mode"] == "qa"]
    if not dry and work.exists() and not work.is_dir():
        raise SystemExit(f"{work} 은 폴더가 아닙니다(지난 작업 파일은 이어 쓰지 않음). 새 폴더를 주세요")

    rules = values.load(cfg.rules_path)
    async with AsyncExitStack() as stack:
        cached = CachedEmbedder(embed_cache, cfg.embed_model, embedding_client(cfg)) if (embed_cache and cfg.vector_channel_enabled) else None
        if cached and not cfg.embed_is_local:
            check_embedding_model(cfg, packs_of(cases))
        pool, engine = await open_engine(cfg, packs=packs_of(cases), embedder=cached and approved(cfg, cached), today=today)
        stack.push_async_callback(pool.close)
        config["dict_version"] = current_dict_version()  # 엔진을 열 때 올린 사전. 끝날 때까지 바뀌지 않음
        config_sha = comparable(config)
        known = known_answers(base, config_sha, dry) if base else {}
        run = read_run(work) if not dry and work.exists() and any(work.iterdir()) else None
        if run and run["config"] != config:
            raise SystemExit(f"작업 폴더 {work} 의 설정(코드·데이터 해시 포함)이 지금과 다릅니다. 새 폴더를 주세요")

        def ragas_line(events: list[dict]) -> str:
            rec = build_ragas_record(events, meta, condition=company.tuning.expansion.mode, config_sha=config_sha, dry=dry)
            if trial.sha256 is not None:
                rec["model_sha256"] = trial.sha256
            return json.dumps(rec, ensure_ascii=False)

        if ragas_export is not None and ragas_export.exists():
            if run is None:
                raise SystemExit(f"{ragas_export} 이 이미 있는데 작업 폴더는 새것입니다. 새 경로를 주세요")
            if not set(filter(None, ragas_export.read_text(encoding="utf-8").split("\n"))) <= {
                    ragas_line(events) for c in qa_cases if (events := read_item(item_path(work, c["id"])))}:
                raise SystemExit(f"{ragas_export} 에 이 작업 폴더의 끝난 문항과 다른 답변이 있습니다. 새 경로를 주세요")
        if run is None and not dry:
            run = {"config": config, "started_at": datetime.now(KST).isoformat(timespec="seconds")}
            work.mkdir(parents=True, exist_ok=True)
            (work / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
        async with pool.acquire() as conn:
            loaded = {p: await departments.load(conn, p) for p in ("it_service", "ecommerce")}
        laws = await eval_model.law_codes(pool)

        def _stage1_insufficient(c: dict) -> bool:
            pack = c.get("pack") or "it_service"
            _, qd = loaded[pack]
            is_proc = service.analyze(c["query"], rules, qd.name_parts).procedure
            if is_proc and c["id"] in graph_ref:
                return bool(graph_ref[c["id"]])
            return bool(ref.get(c["id"]))

        neg = [] if not follow_up else [c for c in cases if c["category"] in NEGATIVE and _stage1_insufficient(c)]
        answerable = [c for c in qa_cases if c["category"] not in NEGATIVE and not _stage1_insufficient(c)]
        items = [("main", c, None) for c in qa_cases] + [("retry", c, p) for c in neg for p in answerable
                                                        if p["actor_dept"] == c["actor_dept"]]
        retrieved = []
        real_retrieve = engine.retrieve

        async def spy(q, who, *, today):  # 계획이 실제로 쓴 마지막 검색 결과(근거 후보·lexemes)를 평가가 따로 잡음
            res = await real_retrieve(q, who, today=today)
            retrieved.append(res)
            used.see(res)
            llm.write("search", query=q.text, strategy=q.strategy, **evidence_scores(res, q.question_text or q.text, company.evidence),
                      status={"is_fallback": res.status.is_fallback, "reason_codes": res.status.reason_codes}, chunks=found_chunks(res))
            return res
        engine.retrieve = spy
        llm = Recording(LLMClient(cfg, approve=cfg.llm_transfer_policy.approval(llm_approval)), known=known, dry=dry)
        stack.push_async_callback(llm.llm.close)

        rows, answers, planned = [], [], Counter()
        for kind, case, prev in items:
            path = item_path(work, case["id"], prev["id"] if prev else None)
            if (events := None if dry else read_item(path)) is None:
                if ids is not None and not ids >= {case["id"], *([prev["id"]] if prev else [])}:
                    continue
                ctx = actor(case)
                names, qa_depts = loaded[ctx.active_pack]
                analysis = service.analyze(case["query"], rules, qa_depts.name_parts)
                case_status = analysis.case_status
                key = f"{kind}:{case['id']}" + (f"<{prev['id']}" if prev else "")
                lines = []
                retrieved.clear()
                with nullcontext() if dry else path.open("w", encoding="utf-8") as f:  # 앞서 멈춘 줄과 섞지 않게 새로 씀
                    def write(type_: str, **fields) -> None:
                        at = datetime.now(KST).isoformat(timespec="milliseconds")
                        lines.append(json.dumps({"type": type_, "at": at, **fields}, ensure_ascii=False))
                        if f:
                            f.write(lines[-1] + "\n")
                            f.flush()

                    write("question", key=key, question=case["query"], previous_question=prev["query"] if prev else None,
                          actor_dept=case["actor_dept"], expected_doc_ids=case.get("expected_doc_ids") or [],
                          expected_answer_points=[str(p) for p in case.get("expected_answer_points") or []])
                    llm.begin(write)
                    t = time.perf_counter()
                    r = await ask(engine, llm, rules, qa_settings(names, qa_depts, company, trial.ranker), case, prev,
                                  asker(case, company), llm.trail, today)
                    latency = round(time.perf_counter() - t, 2)
                    if cached is not None:
                        cached.check_error()
                    write("answer", result=r.result, sentences=[{"text": s.text, "citations": s.citations} for s in r.answer]
                          if r.result == "answered" else [])
                    last_retrieved = retrieved[-1] if retrieved else None
                    benchmark = bool(case["expected_doc_ids"]) and all(meta[d]["knowledge_pack"] == "benchmark"
                                                                       for d in case["expected_doc_ids"])
                    row = {"key": key, "kind": kind, "id": case["id"], "previous": prev["id"] if prev else None,
                           "behavior": case["expected_behavior"], "procedure": analysis.procedure,
                           "result": r.result, "latency_s": latency,
                           "llm": llm.last, "benchmark": benchmark,
                           # LLM 을 부르지 않은 근거 부족 = R3(LLM 앞) 판정. 고른 문서를 넘기지 않으므로 다른 길은 특정 건 처리
                           # 현황 조회(찾지 않고 막음)뿐이라 그것은 R3 에서 빼고 따로 셈
                           "case_status": case_status,
                           "r3_insufficient": llm.last is None and r.result == "insufficient_evidence" and not case_status,
                           "too_few_documents": any(p.short for p in llm.trail.shown),
                           "judged": [attempt["judged"] for attempt in llm.trail.run({"llm": None})["attempts"]],
                           **inspect(r, last_retrieved, llm.last,
                                     company.evidence.evidence_chunks, lambda d: d in laws or visible(meta, case, d, company), current_tag, titles, sent=llm.sent, grade_a=grade_a),
                           "is_fallback": bool(last_retrieved and last_retrieved.status.is_fallback)}
                    row["law_mixed"] = len(laws & ({d for d, _ in row["top5"]} | {c.split("::")[0] for c in llm.sent}))  # 법령은 권한이 없어 따로 셈
                    row["unmatched_notice_count"] = len(row.pop("unmatched_notice_titles"))
                    row["correct"] = None if kind == "retry" or benchmark else judge(case["expected_behavior"], row,
                                                                                      case["expected_doc_ids"])
                    if trial.ranker:
                        row["model"] = used.take()
                    write("judgment", **row)
                events = [json.loads(line) for line in lines]
                if dry:
                    calls = [e for e in events if e["type"] == "llm"]
                    planned["부를 답변" if any(not c["reused"] for c in calls) else "끔의 답을 씀" if calls else "부르지 않음(근거 부족)"] += 1
                else:
                    print(f"{key} {r.result} {latency}s", flush=True)
            if kind == "main" and ragas_export is not None:
                answers.append(ragas_line(events))
            rows.append({k: v for k, v in events[-1].items() if k not in ("type", "at")})
        if cached is not None:
            cached.save()

    if ragas_export is not None:
        ragas_export.parent.mkdir(parents=True, exist_ok=True)
        # 이번 실행만 쓰는 폴더에 써서 옆의 파일을 건드리지 않음. mkstemp 와 달리 파일 권한이 기본값 그대로임
        with tempfile.TemporaryDirectory(dir=ragas_export.parent, prefix=f".{ragas_export.name}.") as own:
            partial = Path(own) / ragas_export.name
            partial.write_text("".join(line + "\n" for line in answers), encoding="utf-8")
            os.replace(partial, ragas_export)
    if dry:
        print(json.dumps({"condition": company.tuning.expansion.mode, "questions": sum(planned.values()), **planned, "입력 토큰 어림": llm.tokens}, ensure_ascii=False))
        return 0
    summary = summarize(rows, ref, graph_ref=graph_ref)
    used.put_back(rows)
    summary |= used.summary()
    summary["rag_ok"] = summary["ok"]
    summary["ok"] = summary["rag_ok"] and summary["provider_validation"]["ok"]
    out.parent.mkdir(parents=True, exist_ok=True)
    text_free = ("sentences", "judged")  # 결과에는 집계와 문항 진단만 남깁니다. 까닭은 작업 폴더에서 봄
    questions = [{k: v for k, v in r.items() if k not in text_free} for r in rows if r["kind"] == "main"]
    # 이어 물은 줄은 샌 것만 봄(어느 문항인지). 문항마다의 진단은 작업 파일에
    follow_ups = [{k: r[k] for k in ("key", "id", "previous", "leaks", "law_mixed")} for r in rows if r["kind"] == "retry"]
    out.write_text(json.dumps({"config": {**config,
                                          # eval_ragas 의 answers_sha 와 같으면 이 답변을 채점한 것
                                          "answers_sha": file_sha256(ragas_export) if ragas_export else None,
                                          "started_at": run["started_at"],
                                          "finished_at": datetime.now(KST).isoformat(timespec="seconds")},
                               "summary": summary, "questions": questions, "follow_ups": follow_ups}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("ok", "rag_ok", "provider_validation", "must", "table", "results", "follow_up")}, ensure_ascii=False, indent=1))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    args = parse_args()
    if args.recompute is not None:
        print(json.dumps(recompute_file(args.recompute), ensure_ascii=False, indent=2))
        sys.exit(0)
    if args.work is None:
        raise SystemExit(__doc__)
    today = args.today or today_kst()  # 넘기는 글에 들어감: 되풀이하는 사이 자정을 넘겨도 같은 날짜
    codes = [asyncio.run(main(
        outside_repo(numbered(args.work, i)),
        numbered(args.out, i),
        args.ref,
        ragas_export=numbered(args.ragas_export, i),
        settings=args.settings,
        expansion=args.expansion,
        base=numbered(args.base, i),
        ids=args.ids,
        follow_up=not args.skip_follow_up,
        today=today,
        embed_cache=args.embed_cache,
        dry=args.dry_run,
        model=args.model,
    )) for i in (range(1, args.repeats + 1) if args.repeats else (None,))]
    sys.exit(max(codes))
