"""Golden QA v2 검색 평가(knowledge_engine 구현 계획 4.4). 개발 DB(scripts/seed_dev_db.py)에 `retrieve` 를 돌립니다.

- 지표는 `docs/research/최신 데이터 재측정.md` 와 같게 셉니다. 청크 순위를 문서 순위로 바꿔
  Recall@5 = 정답 문서 중 상위 5문서에 든 비율, MRR@10 = 상위 10문서 중 첫 정답 순위의 역수.
  평가 문항은 열람 차단·근거 없는 질문·이전 버전 보기를 뺀 것, "닿는 문항"은 정답 문서가 모두 질문자 열람·팩 안인 것.
- 질문자: actor_dept 가 PUBLIC 이면 비로그인, 아니면 그 부서의 ACTIVE 직원. 팩은 문항 pack(없으면 it_service).
- 근거 부족 판정 재측정(`docs/research/근거 부족 판정 실측.md`): 후보 상위 10 청크의 IDF 덮음 최댓값 < 0.40 또는
  벡터 1위 코사인 < 0.21 이면 근거 부족(기본값). 질의 토큰이 없으면 코사인만. 기준값은 회사 설정 `answer_evidence`, 찾는 값은 `search_tuning`(--settings).
- 벡터 1위 코사인은 엔진이 따로 넘기는 값(`RetrievalResult.vector_top1_cosine`)을 씁니다. 찾기의 최소 시간(`min_ms`)은 걸린 시간을 재려고 끕니다.
- 권한 밖 결과는 정제본 documents.yaml 의 열람·팩으로 따로 셉니다(구현과 다른 판정으로 확인).

환경 변수: DATABASE_URL(개발 DB), RAG_GOLDEN_QA(golden_qa_v2.yaml), RAG_DATA_DIR(rag_ready 폴더),
EMBED_BASE_URL·EMBED_MODEL·EMBED_TIMEOUT_S 등(shared.config)
사용: PYTHONPATH=apps python scripts/eval_retrieval.py [결과 경로(기본 eval/results/retrieval_eval.json)]
      [--snapshot 경로] [--embed-cache 경로] [--bench N] [--today YYYY-MM-DD] [--settings 경로]
--settings 는 회사 설정 파일({"answer_evidence": {…}, "answer_texts": {…}, "search_tuning": {…}}, 안 적은 설정은 기본값). 없으면 재는 DB 에 저장된 값을 씁니다.
결과의 config 에 값과 어디서 읽었는지(`settings_from`)를 적습니다.
결과·캐시·스냅샷에는 집계와 문항 ID 단위 값만 담습니다(질의·본문 없음). 캐시·스냅샷은 저장소 밖 경로만 허용합니다.
"""
import argparse
import asyncio
import contextvars
import hashlib
import json
import math
import os
import statistics
import time
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple

import asyncpg
import yaml
from eval_versions import source_versions

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.age_backend import verify_age_ready
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.pg_backend import build_search, law_current
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa.evidence import Question, judge
from rag_api.rules import values
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.current_version import KST, today_kst
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_shared.policy.document_view import reader
from rag_shared.policy_settings import DEFAULTS, parse_setting, read_policy, reject_retired_env
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS
from rag_shared.policy_settings.roles import DEFAULT_ROLES
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.policy.protection import Gate
from rag_shared.sql import render
from rag_shared.tokenize import current_dict_version, tokenize_ko

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 21)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


SETTINGS = ("answer_evidence", "answer_texts", "search_tuning")  # 평가가 회사 값으로 받는 설정


class Company(NamedTuple):
    evidence: AnswerEvidence
    texts: AnswerTexts
    tuning: SearchTuning
    source: str  # file(--settings) · database(재는 DB) · default(DB 를 쓰지 않음)


def company_settings(path: Path | None) -> Company:
    """회사 설정 파일. 앱과 같은 검증을 거치고, 없거나 안 적은 설정은 기본값."""
    raw = json.loads(path.read_text(encoding="utf-8")) if path else {}
    if unknown := sorted(raw.keys() - set(SETTINGS)):
        raise SystemExit(f"--settings 에 쓸 수 없는 설정: {unknown}")
    return Company(*(parse_setting(key, raw[key]) if key in raw else DEFAULTS[key] for key in SETTINGS), "file" if path else "default")


async def measured_settings(path: Path | None, database_url: str) -> Company:
    """재는 설정: 파일을 주면 그것, 아니면 앱처럼 그 DB 에 저장된 값(저장한 적이 없으면 기본값). eval_qa 도 씀."""
    if path:
        return company_settings(path)
    conn = await asyncpg.connect(database_url)
    try:
        return Company(*[await read_policy(conn, key) for key in SETTINGS], "database")
    finally:
        await conn.close()


def searched(tuning: SearchTuning) -> dict:
    """찾기와 근거 판정을 바꾸는 값. 이름은 결과와 MLflow 에 적어 온 그대로: 앞서 잰 것과 이름으로 견줌."""
    found, fusion, expansion = tuning.candidates, tuning.fusion, tuning.expansion
    return {"keyword_top_k": found.keyword, "vector_top_k": found.vector, "result_top_n": found.results, "rrf_k": fusion.rrf_k,
            "rrf_weight_keyword": fusion.keyword, "rrf_weight_vector": fusion.vector, "rrf_weight_graph": fusion.graph,
            "rrf_weight_expansion": fusion.expansion, "rrf_weight_related_docs": fusion.related_documents,
            "ontology_expansion_enabled": expansion.mode != "off", "ontology_expansion_mode": expansion.mode,
            "ontology_expansion_limit": expansion.concepts, "ontology_expansion_max_tokens": expansion.tokens,
            "graph_seed_docs": tuning.graph.seed_documents, "graph_max_hops": tuning.graph.hops}


def tuned(tuning: SearchTuning) -> dict:
    """찾는 값에 화면에 보이는 수까지."""
    show = tuning.display
    return {**searched(tuning), "snippet_chars": show.snippet_chars, "snippets_per_doc": show.snippets_per_document, "reference_templates_max": show.references,
            "related_laws_max": show.related_laws, "discover_hint_limit": show.hidden_notices}


def dumped(company: Company) -> dict:
    """결과의 `config` 에 적는 모양. 문구는 해시만: 결과에는 글을 담지 않음."""
    return {**tuned(company.tuning), "answer_evidence": company.evidence.model_dump(mode="json"), "settings_from": company.source,
            "answer_texts_sha": hashlib.sha256(company.texts.model_dump_json().encode()).hexdigest()[:16]}


def outside_repo(path: Path) -> Path:
    """민감한 진단·캐시·스냅샷 파일은 저장소 밖에만. 같은 디렉터리인지는 samefile(대소문자를 가리지 않는 디스크에서도)."""
    resolved = path.resolve()
    if any(p.exists() and p.samefile(REPO) for p in (resolved, *resolved.parents)):
        raise SystemExit(f"파일 {path} 이 저장소 안입니다. 민감한 자료이므로 저장소 밖 경로를 주세요")
    return path


class CachedEmbedder:
    """문항 ID 만 키로 쓰는 질의 임베딩 캐시(질의 원문 미저장). 읽기 모드에서 미스면 바로 멈춥니다."""

    def __init__(self, path: Path, model: str, live: OpenAIEmbeddingClient | None):
        self.path = outside_repo(path).resolve()
        self.model = model
        self._live = live
        self._readonly = self.path.exists()
        self._vectors: dict[str, list[float]] = {}
        self._current: tuple[str, str] | None = None
        self._fatal: BaseException | None = None
        self._ctx_case: contextvars.ContextVar[list | None] = contextvars.ContextVar("cached_embedder_case", default=None)
        if self._readonly:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("model") != model:
                raise SystemExit(f"임베딩 캐시 모델 불일치: 기대={model}, 파일={data.get('model')}")
            self._vectors = {k: [float(x) for x in v] for k, v in data["vectors"].items()}

    @property
    def readonly(self) -> bool:
        return self._readonly

    def require_cases(self, case_ids: Iterable[str]) -> None:
        """읽기 모드에서 문항을 돌기 전에 모든 문항 ID 가 캐시에 있는지 확인해 없으면 즉시 멈춥니다."""
        if not self._readonly:
            return
        missing = sorted({cid for cid in case_ids if cid not in self._vectors})
        if missing:
            raise SystemExit(f"임베딩 캐시 미스(실서버 폴백 금지): {', '.join(missing)}")

    def set_case(self, case_id: str, query_text: str) -> None:
        if self._readonly and case_id not in self._vectors:
            raise SystemExit(f"임베딩 캐시 미스(실서버 폴백 금지): {case_id}")
        self._current = (case_id, query_text)
        self._fatal = None
        self._ctx_case.set([case_id, query_text, None])

    def check_error(self) -> None:
        """엔진 `_embed` 가 삼킨 캐시 오류(예상 외 호출 등)를 `retrieve` 직후 즉시 중단으로 되살립니다."""
        slot = self._ctx_case.get()
        fatal = slot[2] if slot is not None else self._fatal
        if fatal is not None:
            raise SystemExit(str(fatal))

    def embed_query(self, text: str) -> list[float]:
        slot = self._ctx_case.get()
        current = self._current if slot is None else (slot[0], slot[1])
        current_id, current_text = current if current is not None else (None, None)
        if current_id is None or text != current_text:
            err = RuntimeError(f"예상하지 않은 질의 임베딩 호출(current_id={current_id})")
            self._fatal = err
            if slot is not None:
                slot[2] = err
            raise err
        if current_id in self._vectors:
            return self._vectors[current_id]
        if self._readonly or self._live is None:
            err = RuntimeError(f"임베딩 캐시 미스(실서버 폴백 금지): {current_id}")
            self._fatal = err
            if slot is not None:
                slot[2] = err
            raise err
        vec = [float(x) for x in self._live.embed_query(text)]
        return self._vectors.setdefault(current_id, vec)

    def save(self) -> None:
        if self._readonly:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        vectors = dict(self._vectors)
        payload = {"model": self.model, "vectors": {k: vectors[k] for k in sorted(vectors)}}
        self.path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def actor(case: dict) -> AuthContext:
    pack = case.get("pack") or "it_service"
    if case["actor_dept"] == "PUBLIC":
        return AuthContext(principal_type="anonymous", active_pack=pack, snapshot_at=NOW)
    return AuthContext(principal_type="user", status="ACTIVE", dept_code=case["actor_dept"], role="EMPLOYEE",
                       active_pack=pack, snapshot_at=NOW)


def doc_order(chunk_ids: list[str]) -> list[str]:
    return list(dict.fromkeys(c.split("::")[0] for c in chunk_ids))


def recall_rr(expected: list[str], docs: list[str]) -> tuple[float, float]:
    e = set(expected)
    first = next((i for i, d in enumerate(docs[:10], 1) if d in e), None)
    return len(e & set(docs[:5])) / len(e), (1 / first if first else 0.0)


def ndcg_at_5(expected: list[str], docs: list[str]) -> float:
    """이진 관련성(rel in {0, 1}) 기준 NDCG@5 = DCG@5 / IDCG@5. 기대 문서 0건이면 0.0."""
    e = set(expected)
    if not e:
        return 0.0
    dcg = sum(1.0 / math.log2(i + 1) for i, d in enumerate(docs[:5], 1) if d in e)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, min(5, len(e)) + 1))
    return dcg / idcg if idcg > 0 else 0.0


def _top_chunk_coverages(chunks, tokens: list[str], stats: term_stats.TermStats, top_n: int) -> tuple[float | None, float | None]:
    """상위 `top_n` 청크의 개별 최대 IDF 덮음(`single_max`)과 합집합 IDF 덮음(`union_cov`)."""
    selected = list(chunks[:top_n])
    return term_stats.top_coverage_chunks(selected, tokens, stats), term_stats.evidence_union_coverage(selected, tokens, stats)


def mean(xs) -> float | None:
    xs = list(xs)
    return round(statistics.mean(xs), 3) if xs else None


def load_meta(data: Path) -> dict[str, dict]:
    """정제본 문서 메타: `documents.yaml`(구 호환) 또는 `documents_v2.yaml` + `document_versions_v2.yaml`."""
    legacy = data / "documents.yaml"
    if legacy.exists():
        meta = {}
        for d in sorted(yaml.load(legacy.read_text(encoding="utf-8"), Loader=_YAML_LOADER),
                        key=lambda d: d["version_status"] != "active"):
            meta.setdefault(d["doc_id"], d)
        return meta

    docs_v2 = yaml.load((data / "documents_v2.yaml").read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    vers_v2 = yaml.load((data / "document_versions_v2.yaml").read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    by_vid = {v["version_id"]: v for v in vers_v2}
    by_doc: dict[str, dict] = {}
    for v in sorted(vers_v2, key=lambda item: item.get("version_status") != "active"):
        by_doc.setdefault(v["doc_id"], v)
    meta = {}
    for d in sorted(docs_v2, key=lambda item: not bool(item.get("current_version_id"))):
        cur_vid = d.get("current_version_id")
        v = by_vid.get(cur_vid) if cur_vid else by_doc.get(d["doc_id"])
        raw_status = v.get("version_status") if v else "published"
        norm_status = "published" if raw_status == "active" else (raw_status or "published")
        entry = {
            **d,
            "version_tag": v["doc_version"] if v else d.get("version_tag", ""),
            "version_status": norm_status,
        }
        meta.setdefault(d["doc_id"], entry)
    return meta


def visible(meta: dict[str, dict], case: dict, doc_id: str) -> bool:
    """구현과 따로 적은 열람·팩 판정(재측정 문서 1절). eval_qa 도 씀."""
    d, a = meta[doc_id], case["actor_dept"]
    groups = {"PUBLIC"} if a == "PUBLIC" else {"PUBLIC", "ALL_EMP", a}
    return bool(set(d["allowed_depts"]) & groups) and d["knowledge_pack"] in ("base", case.get("pack") or "it_service")


def _safe_rate(num: int, den: int) -> float | None:
    return round(num / den, 6) if den > 0 else None


def _f1_score(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None:
        return None
    if precision + recall == 0:
        return 0.0
    return round(2 * precision * recall / (precision + recall), 6)


def load_law_meta(data: Path) -> dict[str, list[dict]] | None:
    """정제본 법령 원천(law_reference_v2_1.jsonl)의 현행 판 메타. 파일이 없으면 None."""
    path = data / "law_reference_v2_1.jsonl"
    if not path.is_file():
        return None
    by_code: dict[str, list[dict]] = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        eff_from = date.fromisoformat(raw["effective_from"]) if raw.get("effective_from") else None
        eff_to = date.fromisoformat(raw["effective_to"]) if raw.get("effective_to") else None
        by_code[str(raw["doc_code"])].append({
            "law_version": str(raw.get("law_version") or ""),
            "status": str(raw.get("status") or ""),
            "effective_from": eff_from,
            "effective_to": eff_to,
        })
    return dict(by_code)


async def laws_in_force(pool, today: date) -> set[tuple[str, str]]:
    """검색한 DB 에서 기준일에 시행 중인 (법령 코드, 판). 조건은 앱의 것(`law_current`): 동기화로 들어온 판은 정제본 파일에 없음."""
    sql, args = render("SELECT doc_code, law_version FROM law_reference lr WHERE {where}", where=law_current(today))
    return {(r["doc_code"], r["law_version"]) for r in await pool.fetch(sql, *args)}


def is_law_valid(law: dict, today: date, law_meta: dict[str, list[dict]] | None = None) -> bool:
    """반환된 RelatedLaw 한 건의 시점 유효성. 스냅샷이 적어 둔 `in_force` 를 그대로 쓰고, 그 칸이 없는 옛 스냅샷만 정제본의 현행 판과 견줌."""
    if "in_force" in law:
        return law["in_force"]
    eff_raw = law.get("effective_from")
    if isinstance(eff_raw, date):
        eff_from = eff_raw
    elif isinstance(eff_raw, str) and eff_raw.strip():
        try:
            eff_from = date.fromisoformat(eff_raw.strip())
        except ValueError:
            return False
    else:
        return False
    if eff_from > today:
        return False
    if law_meta is None:
        return True
    candidates = law_meta.get(str(law.get("doc_code") or ""), ())
    ver = str(law.get("law_version") or "")
    return any(
        rec["status"] == "active"
        and rec["law_version"] == ver
        and rec["effective_from"] is not None
        and rec["effective_from"] <= today
        and (rec["effective_to"] is None or rec["effective_to"] >= today)
        and rec["effective_from"] == eff_from
        for rec in candidates
    )


def _unreachable_reason(meta: dict[str, dict] | None, row: dict) -> str:
    if meta is None:
        return "other"
    actor_dept = row.get("actor") or row.get("actor_dept") or "PUBLIC"
    pack = row.get("pack") or "it_service"
    groups = {"PUBLIC"} if actor_dept == "PUBLIC" else {"PUBLIC", "ALL_EMP", actor_dept}
    has_acl_hidden = False
    for doc_id in row.get("expected") or ():
        doc = meta.get(doc_id)
        if doc is None:
            continue
        pack_ok = doc["knowledge_pack"] in ("base", pack)
        dept_ok = bool(set(doc["allowed_depts"]) & groups)
        if pack_ok and dept_ok:
            continue
        if doc["knowledge_pack"] == "benchmark" and not pack_ok:
            return "benchmark_pack"
        if not dept_ok:
            has_acl_hidden = True
    return "acl_hidden" if has_acl_hidden else "other"


def compute_deterministic_metrics(
    rows: list[dict],
    *,
    meta: dict[str, dict] | None = None,
    summary: dict | None = None,
    related_laws: dict[str, list[dict]] | None = None,
    law_meta: dict[str, list[dict]] | None = None,
    today: date | None = None,
) -> dict:
    """검색 평가 rows 로 결정론 4지표(ACL·Temporal·Abstention·Unreachable)를 산출(라이브·오프라인 공용)."""
    total_queries = len(rows)
    total_chunks = sum(int(r.get("chunks", 0)) for r in rows)
    leaked_chunks = sum(int(r.get("leaks", 0)) for r in rows)
    leaked_queries = sum(1 for r in rows if int(r.get("leaks", 0)) > 0)
    acl_violation = {
        "leaked_chunks": leaked_chunks,
        "total_chunks": total_chunks,
        "chunk_rate": _safe_rate(leaked_chunks, total_chunks),
        "leaked_queries": leaked_queries,
        "total_queries": total_queries,
        "query_rate": _safe_rate(leaked_queries, total_queries),
    }

    non_current_chunks = sum(int(r.get("non_current_chunks", 0)) for r in rows)
    doc_valid_rate = round(1.0 - (non_current_chunks / total_chunks), 6) if total_chunks > 0 else None
    eval_today = today
    if eval_today is None and summary and summary.get("today"):
        eval_today = date.fromisoformat(str(summary["today"]))
    law_collected = related_laws is not None
    total_laws = 0
    invalid_laws = 0
    if law_collected:
        check_day = eval_today or today_kst()
        for law_list in related_laws.values():
            for law in law_list:
                total_laws += 1
                if not is_law_valid(law, check_day, law_meta):
                    invalid_laws += 1
    law_valid_rate = (
        round(1.0 - (invalid_laws / total_laws), 6)
        if law_collected and total_laws > 0
        else None
    )
    temporal_validity = {
        "total_chunks": total_chunks,
        "non_current_chunks": non_current_chunks,
        "doc_valid_rate": doc_valid_rate,
        "law_collected": law_collected,
        "total_laws": total_laws,
        "invalid_laws": invalid_laws,
        "law_valid_rate": law_valid_rate,
    }

    ev = [r for r in rows if r["category"] not in ("acl_block", "insufficient_evidence")
          and r["mode"] != "history_view" and r.get("expected")]
    neg = [r for r in rows if r["category"] in ("insufficient_evidence", "acl_block")]
    answered = [r for r in ev if set(r["expected"]) & set(r.get("top_docs", ())[:5])]
    tp = sum(bool(r.get("insufficient")) for r in neg)
    fn = len(neg) - tp
    fp = sum(bool(r.get("insufficient")) for r in answered)
    precision = _safe_rate(tp, tp + fp)
    recall = _safe_rate(tp, tp + fn)
    abstention = {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": _f1_score(precision, recall),
        "far": _safe_rate(fn, tp + fn),
        "frr": _safe_rate(fp, len(answered)),
    }

    if meta is not None:
        unreachable_rows = [
            r for r in ev
            if not all(
                e in meta and visible(meta, {"actor_dept": r["actor"], "pack": r.get("pack")}, e)
                for e in r["expected"]
            )
        ]
        reachable_count = len(ev) - len(unreachable_rows)
    elif summary is not None and "unreachable" in summary:
        unreachable_ids = set(summary["unreachable"])
        unreachable_rows = [r for r in ev if r["id"] in unreachable_ids]
        reachable_count = int(summary.get("reachable", len(ev) - len(unreachable_rows)))
    else:
        unreachable_rows = []
        reachable_count = len(ev)
    by_reason = {"benchmark_pack": 0, "acl_hidden": 0, "other": 0}
    for r in unreachable_rows:
        by_reason[_unreachable_reason(meta, r)] += 1
    unreachable_count = len(unreachable_rows)
    unreachable_metrics = {
        "evaluated": len(ev),
        "reachable": reachable_count,
        "unreachable_count": unreachable_count,
        "unreachable_rate": _safe_rate(unreachable_count, len(ev)),
        "by_reason": by_reason,
    }
    return {
        "acl_violation": acl_violation,
        "temporal_validity": temporal_validity,
        "abstention": abstention,
        "unreachable_metrics": unreachable_metrics,
    }


def recompute_file(
    eval_path: Path,
    *,
    data_dir: Path | None = None,
    snapshot_path: Path | None = None,
    today: date | None = None,
) -> dict:
    """저장된 retrieval_eval.json 에 DB 재기동 없이 결정론 4지표를 오프라인 재집계합니다."""
    payload = json.loads(eval_path.read_text(encoding="utf-8"))
    rows = payload.get("questions") or payload.get("rows") or []
    summary = payload.get("summary") or {}
    meta = load_meta(data_dir) if data_dir is not None else None
    law_meta = load_law_meta(data_dir) if data_dir is not None else None
    related_laws: dict[str, list[dict]] | None = None
    snap_today = today
    if snapshot_path is not None:
        snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
        if snap_today is None and snap.get("today"):
            snap_today = date.fromisoformat(str(snap["today"]))
        related_laws = {str(q["id"]): list(q.get("related_laws") or []) for q in snap.get("questions", ())}
    return compute_deterministic_metrics(
        rows,
        meta=meta,
        summary=summary,
        related_laws=related_laws,
        law_meta=law_meta,
        today=snap_today,
    )


def _snapshot_strategy(res, tokens: list[str], stats, evidence: AnswerEvidence, *, procedure: bool = False) -> dict:
    return {
        "chunks": [
            {
                "chunk_id": c.chunk_id,
                "rrf": round(c.rrf, 12),
                "bm25": c.bm25,
                "cosine": c.cosine,
                "keyword_rank": c.keyword_rank,
                "graph_rank": c.graph_rank,
            }
            for c in res.chunks
        ],
        "vector_top1_cosine": res.vector_top1_cosine,
        "insufficient": judge(res, Question(tokens, procedure), stats, evidence).lacking,
        "is_fallback": res.status.is_fallback,
    }


async def open_engine(cfg: Config, *, embedder=None, warmup: bool = True,
                      today: date | None = None) -> tuple[asyncpg.Pool, KnowledgeEngine]:
    """개발 DB 풀, 온톨로지 사전·검색 통계 적재, 임베딩 예열, KnowledgeEngine. eval_qa 도 씀."""
    pool = await asyncpg.create_pool(cfg.database_url, min_size=cfg.db_pool_size, max_size=cfg.db_pool_size)
    need_warmup = embedder is None and warmup
    if embedder is None:
        embedder = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key)
    search = build_search(pool, embedder, cfg, waits=False)  # 걸린 시간을 재므로 찾기의 최소 시간을 끔
    async with pool.acquire() as conn:
        if cfg.graph_backend == "age":
            await verify_age_ready(conn, cfg.age_graph_name)
        await ontology.reload_if_changed(conn)
    await term_stats.refresh(search.keyword, today=today)
    if need_warmup:
        # 모델을 올리는 첫 호출(약 1초)이 질의 시간 제한(EMBED_TIMEOUT_S)에 걸리지 않게 미리 부름
        OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, 60, cfg.embed_api_key).embed_query("준비")
    return pool, search.engine


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Golden QA v2 검색 평가")
    parser.add_argument("out", nargs="?", default="eval/results/retrieval_eval.json", help="평가 결과 JSON 경로")
    parser.add_argument("--snapshot", type=Path, default=None, help="결정적 비교 스냅샷 JSON 경로(저장소 밖)")
    parser.add_argument("--embed-cache", type=Path, default=None, help="문항 ID 기반 질의 임베딩 캐시 경로(저장소 밖)")
    parser.add_argument("--bench", type=int, default=0, help="임베딩 제외 retrieve 반복 측정 횟수(strategy 별)")
    parser.add_argument("--bench-concurrency", type=int, default=1, help="--bench 동시 요청 수(기본 1)")
    parser.add_argument("--bench-with-laws", action="store_true", help="--bench 측정 시 관련 법령 채널 포함")
    parser.add_argument("--today", type=str, default=None, help="기준일 YYYY-MM-DD(기본 한국 오늘 날짜)")
    parser.add_argument("--settings", type=Path, default=None, help="회사 설정 JSON(안 적은 설정은 기본값). 없으면 재는 DB 의 값")
    parser.add_argument("--recompute", type=Path, default=None, help="기존 retrieval_eval.json 오프라인 결정론 지표 재집계(DB 불필요)")
    parser.add_argument("--data-dir", type=Path, default=None, help="--recompute 시 정제본 메타 디렉터리(미지정 시 RAG_DATA_DIR)")
    return parser.parse_args(argv)


async def main(out: Path, *, snapshot: Path | None = None, embed_cache: Path | None = None,
               bench: int = 0, bench_concurrency: int = 1, bench_with_laws: bool = False,
               today: date | None = None, settings: Path | None = None) -> None:
    reject_retired_env()  # 옛 이름으로 준 기준이 말없이 빠진 채 재지 않게
    cfg = Config.from_env()
    data_dir, golden = Path(os.environ["RAG_DATA_DIR"]), Path(os.environ["RAG_GOLDEN_QA"])
    started = datetime.now(KST).isoformat(timespec="seconds")
    versions = source_versions(Path(cfg.rules_path or values.DEFAULT_PATH), data_dir, golden)
    meta = load_meta(data_dir)
    cases = yaml.safe_load(golden.read_text(encoding="utf-8"))["cases"]
    today = today or today_kst()  # 평가가 자정을 넘겨도 한 실행 안에서는 같은 날짜
    if snapshot is not None:
        snapshot = outside_repo(snapshot).resolve()

    cached: CachedEmbedder | None = None
    embedder = None
    warmup = True
    if embed_cache is not None:
        cache_path = outside_repo(embed_cache).resolve()
        if cache_path.exists():
            warmup = False
            cached = CachedEmbedder(cache_path, cfg.embed_model, None)
            cached.require_cases(c["id"] for c in cases)
        else:
            OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, 60, cfg.embed_api_key).embed_query("준비")
            live = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key)
            cached = CachedEmbedder(cache_path, cfg.embed_model, live)
            warmup = False
        embedder = cached

    company = await measured_settings(settings, cfg.database_url)
    evidence, tuning = company.evidence, company.tuning
    pool, engine = await open_engine(cfg, embedder=embedder, warmup=warmup, today=today)
    stats = term_stats.current()
    in_force = await laws_in_force(pool, today) if snapshot is not None else set()
    # 확장을 먼저 불러야(vector 형 변환) 서버 기본값도 읽힘
    hnsw_max_scan_tuples = await pool.fetchval(
        "SELECT current_setting('hnsw.max_scan_tuples', true) FROM (SELECT '[1]'::vector) loaded")

    rows = []
    snap_questions = []
    try:
        for case in cases:
            ctx = actor(case)
            who = reader(ctx, DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DEFAULT_ROLES)
            if cached is not None:
                cached.set_case(case["id"], case["query"])
            row = {"id": case["id"], "category": case["category"], "mode": case["mode"], "actor": case["actor_dept"],
                   "pack": ctx.active_pack, "expected": case["expected_doc_ids"]}
            tokens = tokenize_ko(case["query"])
            snap_row = {"id": case["id"], "actor": case["actor_dept"], "pack": ctx.active_pack}
            for strategy in ("hybrid", "graph_hybrid"):
                t = time.perf_counter()
                res = await engine.retrieve(RetrievalQuery(case["query"], strategy=strategy, gate=Gate.READ, tuning=tuning), who, today=today)
                if cached is not None:
                    cached.check_error()
                ms = (time.perf_counter() - t) * 1000
                if snapshot is not None:
                    snap_row[strategy] = _snapshot_strategy(res, tokens, stats, evidence, procedure=(strategy == "graph_hybrid"))
                docs = doc_order([c.chunk_id for c in res.chunks])
                key = "" if strategy == "hybrid" else "graph_"
                row[key + "top_docs"] = docs[:10]
                if case["expected_doc_ids"]:
                    row[key + "recall5"], row[key + "rr10"] = recall_rr(case["expected_doc_ids"], docs)
                    row[key + "ndcg5"] = round(ndcg_at_5(case["expected_doc_ids"], docs), 6)
                top5_single, top5_union = _top_chunk_coverages(res.chunks, tokens, stats, evidence.evidence_chunks)
                if strategy == "graph_hybrid":
                    row["graph_top5_single_max"] = None if top5_single is None else round(top5_single, 3)
                    row["graph_top5_union_coverage"] = None if top5_union is None else round(top5_union, 3)
                    row["graph_insufficient"] = judge(res, Question(tokens, True), stats, evidence).lacking
                    continue
                coverage = term_stats.top_coverage(res, tokens, stats, evidence.coverage.chunks)
                cosine = res.vector_top1_cosine
                row.update(
                    latency_ms=round(ms, 1), is_fallback=res.status.is_fallback, chunks=len(res.chunks),
                    leaks=sum(not visible(meta, case, c.doc.doc_id) for c in res.chunks),
                    # 정제본의 현행 버전 태그와 다른 버전의 청크(구현과 따로 판정)
                    non_current_chunks=sum(c.chunk_id.split("::")[1] != meta[c.doc.doc_id]["version_tag"] for c in res.chunks),
                    coverage=None if coverage is None else round(coverage, 3),
                    top5_single_max=None if top5_single is None else round(top5_single, 3),
                    top5_union_coverage=None if top5_union is None else round(top5_union, 3),
                    cosine=None if cosine is None else round(cosine, 3),
                    insufficient=judge(res, Question(tokens), stats, evidence).lacking)  # qa 와 같은 판정 함수
            if snapshot is not None:
                law_res = await engine.retrieve(
                    RetrievalQuery(case["query"], strategy="hybrid", law_min=evidence.similarity_min, gate=Gate.READ, tuning=tuning), who, today=today)
                if cached is not None:
                    cached.check_error()
                snap_row["related_laws"] = [
                    {
                        "doc_code": law.doc_code,
                        "title": law.title,
                        "law_version": law.law_version,
                        "section_path": law.section_path,
                        "text": law.text,
                        "effective_from": law.effective_from.isoformat(),
                        "in_force": (law.doc_code, law.law_version) in in_force,
                    }
                    for law in law_res.related_laws
                ]
            if case["id"] == "GQA-ACL-003":
                hints = [h.doc_id for h in await engine.discoverable_hints(case["query"], who, today=today, tuning=tuning)]
                row["discoverable_hints"] = hints
                if snapshot is not None:
                    snap_row["discoverable_hints"] = hints
            rows.append(row)
            if snapshot is not None:
                snap_questions.append(snap_row)

        if cached is not None:
            cached.save()

        bench_summary = None
        if bench > 0:
            if cached is None:
                raise SystemExit("--bench 는 임베딩 시간을 빼려고 --embed-cache 와 함께 써야 합니다")
            if bench_concurrency < 1:
                raise SystemExit("--bench-concurrency 는 1 이상이어야 합니다")
            bench_summary = {}
            for strategy in ("hybrid", "graph_hybrid"):
                if bench_concurrency == 1:
                    samples = []
                    for _ in range(bench):
                        for case in cases:
                            cached.set_case(case["id"], case["query"])
                            t = time.perf_counter()
                            await engine.retrieve(
                                RetrievalQuery(case["query"], strategy=strategy, law_min=evidence.similarity_min if bench_with_laws else None, gate=Gate.READ, tuning=tuning),
                                reader(actor(case), DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DEFAULT_ROLES), today=today,
                            )
                            cached.check_error()
                            samples.append((time.perf_counter() - t) * 1000)
                else:
                    sem = asyncio.Semaphore(bench_concurrency)

                    async def _one(case):
                        async with sem:
                            cached.set_case(case["id"], case["query"])
                            t = time.perf_counter()
                            await engine.retrieve(
                                RetrievalQuery(case["query"], strategy=strategy, law_min=evidence.similarity_min if bench_with_laws else None, gate=Gate.READ, tuning=tuning),
                                reader(actor(case), DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DEFAULT_ROLES), today=today,
                            )
                            cached.check_error()
                            return (time.perf_counter() - t) * 1000

                    samples = list(await asyncio.gather(*(_one(c) for _ in range(bench) for c in cases)))
                samples.sort()
                bench_summary[strategy] = {
                    "runs": bench,
                    "concurrency": bench_concurrency,
                    "with_laws": bench_with_laws,
                    "samples": len(samples),
                    "p50_ms": round(samples[len(samples) // 2], 3),
                    "p95_ms": round(samples[min(len(samples) - 1, int(len(samples) * 0.95))], 3),
                    "mean_ms": round(statistics.mean(samples), 3),
                    "max_ms": round(samples[-1], 3),
                }
    finally:
        await pool.close()

    if snapshot is not None:
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snap_payload = {
            "today": today.isoformat(),
            "term_stats": {"n": stats.n, "df": dict(sorted(stats.df.items()))},
            "questions": snap_questions,
        }
        snapshot.write_text(json.dumps(snap_payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")

    ev = [r for r in rows if r["category"] not in ("acl_block", "insufficient_evidence")
          and r["mode"] != "history_view" and r["expected"]]
    reach = [r for r in ev if all(visible(meta, next(c for c in cases if c["id"] == r["id"]), e) for e in r["expected"])]
    neg = [r for r in rows if r["category"] in ("insufficient_evidence", "acl_block")]
    answered = [r for r in ev if set(r["expected"]) & set(r["top_docs"][:5])]
    lat = sorted(r["latency_ms"] for r in rows)
    by_cat = defaultdict(list)
    for r in ev:
        by_cat[r["category"]].append(r["recall5"])
    summary = {
        "today": today.isoformat(),
        "evaluated": len(ev), "reachable": len(reach),
        **{s: {name: {"recall5": mean(r[key + "recall5"] for r in rs),
                      "mrr10": mean(r[key + "rr10"] for r in rs),
                      "ndcg5": mean(r[key + "ndcg5"] for r in rs)}
               for name, rs in (("all", ev), ("reachable", reach))}
           for s, key in (("hybrid", ""), ("graph_hybrid", "graph_"))},
        "recall5_by_category": {k: mean(v) for k, v in sorted(by_cat.items())},
        "unreachable": [r["id"] for r in ev if r not in reach],
        "reachable_misses": [r["id"] for r in reach if r["recall5"] < 1],
        "latency_ms": {"p50": lat[len(lat) // 2], "p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))], "max": lat[-1]},
        "is_fallback": sum(r["is_fallback"] for r in rows),
        "leaks": sum(r["leaks"] for r in rows), "non_current_chunks": sum(r["non_current_chunks"] for r in rows),
        "acl_003": next(({k: r[k] for k in ("leaks", "chunks", "top_docs", "discoverable_hints")}
                         for r in rows if r["id"] == "GQA-ACL-003"), None),
        "r3": {"thresholds": {"coverage": evidence.coverage.min, "cosine": evidence.similarity_min},
               "should_block": len(neg), "blocked": sum(r["insufficient"] for r in neg),
               "answered": len(answered), "wrongly_blocked": sum(r["insufficient"] for r in answered),
               "missed": [r["id"] for r in neg if not r["insufficient"]],
               "wrong": [r["id"] for r in answered if r["insufficient"]]},
        "term_stats": {"n": stats.n, "vocabulary": len(stats.df)},
        **compute_deterministic_metrics(
            rows,
            meta=meta,
            related_laws=(
                {str(q["id"]): list(q.get("related_laws") or []) for q in snap_questions}
                if snapshot is not None
                else None
            ),
            today=today,
        ),
    }
    if bench_summary is not None:
        summary["bench"] = bench_summary
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"config": {"embed_model": cfg.embed_model,
                                          **dumped(company),
                                          "vector_channel_enabled": cfg.vector_channel_enabled,
                                          "include_benchmark": RetrievalQuery.include_benchmark,
                                          "hnsw_max_scan_tuples": hnsw_max_scan_tuples,
                                          "graph_backend": cfg.graph_backend,
                                          "embed_tokenizer_sha256": cfg.embed_tokenizer_sha256,
                                          **versions, "dict_version": current_dict_version(),
                                          "started_at": started,
                                          "finished_at": datetime.now(KST).isoformat(timespec="seconds")},
                               "summary": summary, "questions": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    args = parse_args()
    eval_today = date.fromisoformat(args.today) if args.today else None
    if args.recompute is not None:
        data_dir = args.data_dir or (Path(os.environ["RAG_DATA_DIR"]) if os.environ.get("RAG_DATA_DIR") else None)
        print(json.dumps(
            recompute_file(args.recompute, data_dir=data_dir, snapshot_path=args.snapshot, today=eval_today),
            ensure_ascii=False, indent=2,
        ))
    else:
        asyncio.run(main(
            Path(args.out),
            snapshot=args.snapshot,
            embed_cache=args.embed_cache,
            bench=args.bench,
            bench_concurrency=args.bench_concurrency,
            bench_with_laws=args.bench_with_laws,
            today=eval_today,
            settings=args.settings,
        ))
