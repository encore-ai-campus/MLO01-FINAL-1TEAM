"""Golden QA v2 검색 평가(knowledge_engine 구현 계획 4.4). 개발 DB(scripts/seed_dev_db.py)에 `retrieve` 를 돌립니다. LLM 은 부르지 않습니다.

- 대표 숫자(`served`)는 서버가 고르는 길로 잽니다: 절차 질문은 graph_hybrid, 나머지는 hybrid(`qa.service.answer` 와 같은 판정).
  두 길을 모든 문항에 돌린 값도 남깁니다(eval_qa 가 판정을 견줄 때 씀).
- 지표: 청크 순위를 문서 순위로 바꿔 Recall@5 = 정답 문서 중 상위 5문서에 든 비율, MRR@10 = 상위 10문서 중 첫 정답 순위의 역수.
  `evidence_recall` 은 정답 문서 중 LLM 에 넘기는 조각(`answer_evidence.evidence_chunks` 개)에 든 비율.
- 나눠 셈: 핵심과 벤치마크(W3-R1-01B 1.1 · W3-R1-02B 1절 3번, 벤치마크는 외부 참고 사례를 켜고 따로 찾음), 거절은 근거 없는 질문과 열람 차단
  (W3-R1-01B 2절). 질문자가 볼 수 없는 정답이 있는 문항은 0점으로 섞지 않고 `unreachable` 에 번호를 적음.
- 질문자: actor_dept 가 PUBLIC 이면 비로그인, 아니면 그 부서의 ACTIVE 직원(`EMPLOYEE`). 볼 수 있는 문서는 회사 설정 `document_view_permissions` · `roles` 로. 팩은 문항 pack(없으면 it_service).
- 근거 부족 판정(`docs/research/근거 부족 판정 실측.md`)은 qa 와 같은 함수. 기준값은 회사 설정 `answer_evidence`, 찾는 값은 `search_tuning`.
- 찾기의 최소 시간(`min_ms`)은 끕니다. 권한 밖 결과는 정제본 documents.yaml 의 등급 · 열람 부서 · 팩을 앱의 파이썬 판정(`document_view.can_view`)에 물어 셉니다(찾기는 SQL 로 거름).

환경 변수: DATABASE_URL(개발 DB), RAG_GOLDEN_QA(golden_qa_v2.yaml), RAG_DATA_DIR(rag_ready 폴더),
EMBED_BASE_URL·EMBED_MODEL·EMBED_TIMEOUT_S 등(shared.config)
사용: PYTHONPATH=apps python scripts/eval_retrieval.py [결과 경로(기본 eval/results/retrieval_eval.json)]
      [--trace 경로] [--without-keyword] [--expansion off|flat|hierarchical] [--embed-cache 경로] [--bench N] [--today YYYY-MM-DD] [--settings 경로] [--model 모델 파일]
--settings 는 회사 설정 파일({"answer_evidence": {…}, "answer_texts": {…}, "search_tuning": {…}, "document_view_permissions": {…}, "roles": {…}}, 안 적은 설정은 기본값). 없으면 재는 DB 에 저장된 값을 씁니다.
--expansion 은 그 설정에서 넓히기 방식만 바꿉니다. 결과의 config 에 값과 어디서 읽었는지(`settings_from`)를 적습니다.
--model 은 등록 전의 `ranking` 모델을 켜고 잽니다(DB 의 설정과 표는 보지 않음). 결과에 그 파일의 SHA-256 과 계산 시간, 규칙으로 돌아간 수를 적습니다.
채널 하나만 재기(장애 때 남는 것과 같은 길, W3-R1-02B 의 Exp-0 · Exp-1): 키워드만은 환경 변수 VECTOR_CHANNEL_ENABLED=false, 벡터만은 --without-keyword.
벡터 색인을 훑는 양(Exp-3)은 접속 주소 뒤에 `?hnsw.max_scan_tuples=10000` 을 붙이고, 쓴 값은 결과의 config 에 적힙니다. 볼 수 있는 판이 적은 질문자는
벡터 색인을 쓰지 않아(`pg_backend.FEW_VERSIONS`) 이 값을 바꿔도 점수가 같습니다.
--trace 는 문항마다 한 줄(JSONL): 질문 글, 더한 낱말, 조각마다 채널의 순위 · 점수 · RRF 몫. 질문과 본문이 들어 저장소 밖 경로만 받습니다.
결과와 임베딩 저장본에는 집계 · 문항 번호 · 질문 글의 해시만 담습니다.
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import time
from collections import defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import NamedTuple

import asyncpg
import eval_model
import yaml
from eval_versions import source_versions

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import engine as engine_module
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.age_backend import verify_age_ready
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.pg_backend import build_search, law_current
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa import service
from rag_api.qa.evidence import Judged, Question, judge
from rag_api.rules import values
from rag_api.settings import departments, ontology
from rag_api.shared.config import Config
from rag_api.shared.embed_egress import EmbeddingTransferBlocked, PolicyCheckedEmbedder
from rag_shared.current_version import KST, today_kst
from rag_shared.embed_check import MISMATCH, load_reference, same_model
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_shared.policy.document_view import Reader, can_view, reader
from rag_shared.policy_settings import DEFAULTS, parse_setting, read_policy, reject_retired_env
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.roles import RolesPolicy
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.policy.protection import Gate
from rag_shared.sql import render
from rag_shared.tokenize import current_dict_version, tokenize_ko

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 21)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


SETTINGS = ("answer_evidence", "answer_texts", "search_tuning", "document_view_permissions", "roles")  # 평가가 회사 값으로 받는 설정


EXPANSIONS = ("off", "flat", "hierarchical")


class Company(NamedTuple):
    evidence: AnswerEvidence
    texts: AnswerTexts
    tuning: SearchTuning
    view: DocumentViewPermissions
    roles: RolesPolicy
    source: str  # file(--settings) · database(재는 DB) · default(DB 를 쓰지 않음)


def widened(company: Company, mode: str | None) -> Company:
    """넓히기 방식만 바꾼 설정. 한 설정에서 켠 것과 끈 것을 견주려고."""
    if mode is None:
        return company
    tuning = company.tuning.model_dump(mode="json")
    return company._replace(tuning=parse_setting("search_tuning", tuning | {"expansion": tuning["expansion"] | {"mode": mode}}))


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
    """질문 글의 해시로 찾는 질의 임베딩 저장본(글은 남기지 않음). 같은 글이면 늘 같은 벡터로 재고, 글이 바뀌면 다시 만듦."""

    def __init__(self, path: Path, model: str, live):
        self.path, self.model, self.live = outside_repo(path).resolve(), model, live
        self.made, self.failed = 0, None
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"model": model, "key": "text_sha256", "vectors": {}}
        if data.get("key") != "text_sha256":
            raise SystemExit(f"{path} 는 문항 번호로 저장한 옛 임베딩입니다. 질문 글이 바뀌어도 알 수 없으니 새 경로를 주세요")
        if data["model"] != model:
            raise SystemExit(f"임베딩 저장본의 모델이 다릅니다: 기대={model}, 파일={data['model']}")
        self.vectors: dict[str, list[float]] = data["vectors"]

    def embed_query(self, text: str) -> list[float]:
        key = hashlib.sha256(text.encode()).hexdigest()
        if key not in self.vectors:
            try:
                made = [float(x) for x in self.live.embed_query(text)]
            except Exception as e:
                self.failed = type(e).__name__
                raise
            self.vectors.setdefault(key, made)
            self.made += 1
        return self.vectors[key]

    def check_error(self) -> None:
        """엔진은 임베딩이 실패하면 키워드만으로 찾음: 그 결과를 잰 값으로 쓰지 않게 멈춤."""
        if self.failed:
            raise SystemExit(f"질의 임베딩을 만들지 못했습니다({self.failed})")

    def save(self) -> None:
        if self.made:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"model": self.model, "key": "text_sha256", "vectors": dict(sorted(self.vectors.items()))}) + "\n", encoding="utf-8")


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


def evidence_recall(expected: list[str], chunks, n: int) -> float | None:
    """정답 문서 가운데 LLM 에 넘기는 조각 `n` 개에 든 비율."""
    return len(set(expected) & {c.doc.doc_id for c in chunks[:n]}) / len(set(expected)) if expected else None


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


def asker(case: dict, company: Company) -> Reader:
    """질문자와, 이 회사의 규칙으로 볼 수 있는 범위."""
    return reader(actor(case), company.view, company.roles)


def visible(meta: dict[str, dict], case: dict, doc_id: str, company: Company) -> bool:
    """이 회사의 질문자가 볼 수 있는 문서인지. eval_qa 도 씀."""
    d = meta[doc_id]
    return _readable(d, case, company) and d["knowledge_pack"] in ("base", case.get("pack") or "it_service")


def _readable(doc: dict, case: dict, company: Company) -> bool:
    return can_view(asker(case, company).view, {"security_level": doc.get("security_level"), "allowed_depts": doc["allowed_depts"], "doc_type": doc.get("doc_type")})


def reachable(meta: dict[str, dict], case: dict, expected: list[str], company: Company) -> bool:
    """질문자가 정답을 모두 볼 수 있는 문항."""
    return all(e in meta and visible(meta, case, e, company) for e in expected)


def view_rules_sha(view: DocumentViewPermissions, roles: RolesPolicy) -> str:
    """무엇이 보이는지를 정하는 값의 해시: 보기 규칙과 역할마다의 A급. 누수 0건은 이 값이 같은 회사에서만 뜻이 있음."""
    seen = [view.model_dump(mode="json", include={"rules"}), {key: role.grade_a for key, role in roles.roles.items()}]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()[:16]


def evaluated(rows: list[dict]) -> list[dict]:
    """점수를 매기는 문항: 정답 문서가 있고 지금 문서를 묻는 것."""
    return [r for r in rows if r["category"] not in ("acl_block", "insufficient_evidence") and r["mode"] != "history_view" and r.get("expected")]


def document_levels(meta: dict[str, dict]) -> dict[str, dict[str, int]]:
    """잰 자료의 팩 · 등급마다 문서 수. A · B급이 없는 자료의 누수 0건은 권한을 재지 못한 것이라 함께 적음."""
    counts: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys("ABCD", 0))
    for doc in meta.values():
        if doc.get("security_level"):
            counts[doc["knowledge_pack"]][doc["security_level"]] += 1
    return dict(counts)


def is_benchmark(meta: dict[str, dict], case: dict) -> bool:
    """원문이 핵심과 따로 재라고 한 벤치마크 · 업종전환 문항(W3-R1-01B 1.1). 원문에 번호가 없어, 정답에 참고 사례가 있거나 업종을 바꿔 묻는 문항으로 고름."""
    return case["category"] == "domain_switching" or any(meta[d]["knowledge_pack"] == "benchmark" for d in case["expected_doc_ids"])


def served(row: dict, name: str):
    """서버가 고르는 길로 잰 값."""
    return row.get(f"graph_{name}") if row.get("procedure") else row.get(name)


def leaked(row: dict) -> int:
    """한 문항에서 샌 조각의 수. 절차 질문은 서버가 그래프로 찾으므로 두 길을 모두 봄."""
    return int(row.get("leaks", 0)) + int(row.get("graph_leaks", 0))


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
    for line in path.read_text(encoding="utf-8").split("\n"):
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


def _unreachable_reason(meta: dict[str, dict] | None, row: dict, company: Company) -> str:
    if meta is None:
        return "other"
    actor_dept = row.get("actor") or row.get("actor_dept") or "PUBLIC"
    pack = row.get("pack") or "it_service"
    has_acl_hidden = False
    for doc_id in row.get("expected") or ():
        doc = meta.get(doc_id)
        if doc is None:
            continue
        pack_ok = doc["knowledge_pack"] in ("base", pack)
        dept_ok = _readable(doc, {"actor_dept": actor_dept}, company)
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
    company: Company | None = None,
) -> dict:
    """검색 평가 rows 로 결정론 4지표(ACL·Temporal·Abstention·Unreachable)를 산출(라이브·오프라인 공용)."""
    company = company or company_settings(None)
    total_queries = len(rows)
    total_chunks = sum(int(r.get("chunks", 0)) for r in rows)
    searched_chunks = total_chunks + sum(int(r.get("graph_chunks", 0)) for r in rows)  # 두 길을 모두 셈. 앞서 잰 결과에는 그래프의 수가 없음
    leaked_chunks = sum(leaked(r) for r in rows)
    leaked_queries = sum(1 for r in rows if leaked(r))
    acl_violation = {
        "leaked_chunks": leaked_chunks,
        "total_chunks": searched_chunks,
        "chunk_rate": _safe_rate(leaked_chunks, searched_chunks),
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

    ev = evaluated(rows)
    neg = [r for r in rows if r["category"] == "insufficient_evidence"]
    denied = [r for r in rows if r["category"] == "acl_block"]
    if meta is not None:
        hidden = {r["id"] for r in ev if not reachable(meta, {"actor_dept": r["actor"], "pack": r.get("pack")}, r["expected"], company)}
    else:
        hidden = set((summary or {}).get("unreachable", ()))
    unreachable_rows, answerable = [r for r in ev if r["id"] in hidden], [r for r in ev if r["id"] not in hidden]
    tp = sum(bool(served(r, "insufficient")) for r in neg)
    fn = len(neg) - tp
    fp = sum(bool(served(r, "insufficient")) for r in answerable)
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
        "frr": _safe_rate(fp, len(answerable)),
        "acl_block": {"n": len(denied), "blocked": sum(bool(served(r, "insufficient")) for r in denied)},
    }

    by_reason = {"benchmark_pack": 0, "acl_hidden": 0, "other": 0}
    for r in unreachable_rows:
        by_reason[_unreachable_reason(meta, r, company)] += 1
    unreachable_count = len(unreachable_rows)
    unreachable_metrics = {
        "evaluated": len(ev),
        "reachable": len(answerable),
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
    trace_path: Path | None = None,
    today: date | None = None,
    settings: Path | None = None,
) -> dict:
    """저장된 retrieval_eval.json 에 DB 재기동 없이 결정론 4지표를 오프라인 재집계합니다. 기본 규칙이 아닌 회사의 결과면 잴 때의 설정 파일도."""
    company = company_settings(settings)
    payload = json.loads(eval_path.read_text(encoding="utf-8"))
    rows = payload.get("questions") or payload.get("rows") or []
    summary = payload.get("summary") or {}
    meta = load_meta(data_dir) if data_dir is not None else None
    measured = (payload.get("config") or {}).get("view_rules_sha")
    if meta is not None and measured not in (None, view_rules_sha(company.view, company.roles)):
        raise SystemExit("잰 때의 문서 보기 규칙이나 역할이 다릅니다. 잴 때의 회사 설정 파일을 --settings 로 주세요")
    law_meta = load_law_meta(data_dir) if data_dir is not None else None
    related_laws: dict[str, list[dict]] | None = None
    if trace_path is not None:
        traced = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").split("\n") if line.strip()]
        today = today or date.fromisoformat(traced[0]["today"])
        related_laws = {q["id"]: q["related_laws"] for q in traced}
    return compute_deterministic_metrics(
        rows,
        meta=meta,
        summary=summary,
        related_laws=related_laws,
        law_meta=law_meta,
        today=today,
        company=company,
    )


@contextmanager
def lanes_seen() -> Iterator[dict[str, list[tuple[str, float | None]]]]:
    """엔진이 마지막으로 합친 채널마다의 (조각, 점수) 목록을 순위대로. 합친 결과에는 넓힌 채널과 대표 사규의 순위가 남지 않아 합치기 앞에서 받음."""
    seen: dict[str, list[tuple[str, float | None]]] = {}
    real = engine_module.fuse

    def fuse(keyword_rows, vector_rows, kw_tokens, tuning, graph_rows=None, *, expansion_rows=None, related_rows=None):
        for lane, rows, score in (("keyword", keyword_rows, lambda r: r["bm25"]), ("vector", vector_rows, lambda r: 1 - r["distance"]), ("graph", graph_rows, lambda r: None),
                                  ("expansion", expansion_rows, lambda r: r["bm25"]), ("related_documents", related_rows, lambda r: r["bm25"])):
            seen[lane] = [(r["chunk_id"], score(r)) for r in rows or ()]
        return real(keyword_rows, vector_rows, kw_tokens, tuning, graph_rows, expansion_rows=expansion_rows, related_rows=related_rows)
    engine_module.fuse = fuse
    try:
        yield seen
    finally:
        engine_module.fuse = real


def trace_chunks(res, lanes: dict, tuning: SearchTuning, sent: list[str], expected: list[str]) -> list[dict]:
    """조각마다 채널의 순위 · 점수 · RRF 몫과 그 합. BM25 점수는 낱말이 늘면 커져, 넓히기를 켠 것과 끈 것은 순위로 견줄 것."""
    ranks = {lane: {chunk_id: (rank, score) for rank, (chunk_id, score) in enumerate(rows, 1)} for lane, rows in lanes.items()}
    out = []
    for c in res.chunks:
        found = {lane: {"rank": at[c.chunk_id][0], "score": at[c.chunk_id][1], "share": round(getattr(tuning.fusion, lane) / (tuning.fusion.rrf_k + at[c.chunk_id][0]), 8)}
                 for lane, at in ranks.items() if c.chunk_id in at}
        out.append({"chunk_id": c.chunk_id, "doc_id": c.doc.doc_id, "title": c.doc.title, "section": c.section_path, "head": c.content[:200], "tier": c.doc.source_tier,
                    "lanes": found, "rrf": round(c.rrf, 8), "sent": sent.index(c.chunk_id) + 1 if c.chunk_id in sent else None, "expected": c.doc.doc_id in expected})
    return out


def trace_row(case: dict, row: dict, res, judged: Judged, lanes: dict, company: Company, today: date) -> dict:
    """문항 하나를 서버가 고르는 길로 찾은 과정."""
    tokens = tokenize_ko(case["query"])
    said = lambda term: bool(cut := tokenize_ko(term)) and set(cut) <= set(tokens)
    sent = [] if judged.lacking else [c.chunk_id for c in service.select_evidence(res.chunks, company.evidence.evidence_chunks)]
    return {
        "id": case["id"], "question": case["query"], "condition": company.tuning.expansion.mode, "strategy": "graph_hybrid" if row["procedure"] else "hybrid",
        "today": today.isoformat(), **{k: row[k] for k in ("category", "mode", "actor", "pack", "expected", "benchmark", "reachable")}, "behavior": case.get("expected_behavior"),
        "tokens": tokens,
        "concepts": [{"concept_id": m.concept_id, "term": m.canonical_term, "said": [t for t in (m.canonical_term, *m.synonyms) if said(t)]} for m in res.matched_concepts],
        "added": [{"token": t.token, "source": t.source, "concept_id": t.concept_id} for t in res.trace.keyword_tokens if t.source != "query"],
        "lacking": judged.lacking, "pieces": [asdict(p) for p in judged.pieces],
        "metrics": {name: served(row, name) for name in ("recall5", "rr10", "ndcg5", "evidence_recall")},
        "chunks": trace_chunks(res, lanes, company.tuning, sent, case["expected_doc_ids"]),
    }


async def procedures(pool, rules, cases: list[dict]) -> set[str]:
    """서버가 그래프로 찾는(절차를 묻는) 문항의 번호."""
    async with pool.acquire() as conn:
        names = {pack: (await departments.load(conn, pack))[1].name_parts for pack in {c.get("pack") or "it_service" for c in cases}}
    return {c["id"] for c in cases if service.analyze(c["query"], rules, names[c.get("pack") or "it_service"]).procedure}


def embedding_client(cfg: Config, timeout_s: float = 60) -> OpenAIEmbeddingClient:
    return OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, timeout_s, cfg.embed_api_key)


def approved(cfg: Config, inner) -> PolicyCheckedEmbedder:
    """앱과 같은 전송 승인을 지나는 임베더. 저장본(`CachedEmbedder`)은 안쪽에 둠: 이력을 뺀 글의 벡터가 섞인 글의 것으로 남지 않게."""
    return PolicyCheckedEmbedder(inner, cfg, approve=cfg.llm_transfer_policy.approval())


def packs_of(cases: list[dict]) -> set[str]:
    return {actor(case).active_pack for case in cases}


def check_embedding_model(cfg: Config, packs: Collection[str]) -> None:
    """임베딩 서버가 기준 파일(`EMBED_REFERENCE_PATH`)의 모델인지. 결과에 적는 모델이 실제로 잰 모델이게. 재는 팩 가운데 하나라도 전송 승인이
    없으면 멈춤: 엔진은 막히면 키워드만으로 찾아, 그 결과가 잰 값으로 남음."""
    if not cfg.vector_channel_enabled:
        return
    embedder = approved(cfg, embedding_client(cfg))
    for pack in sorted(packs):
        try:
            same = same_model(partial(embedder.embed_query, pack=pack), load_reference(cfg.embed_reference_path))
        except EmbeddingTransferBlocked:
            raise SystemExit(f"전송 정책(LLM_TRANSFER_POLICY_FILE)이 원격 임베딩을 허용하지 않아 재지 않았습니다(쓰임새 embedding, 팩 {pack})") from None
        if not same:
            raise SystemExit(MISMATCH)


async def open_engine(cfg: Config, *, packs: Collection[str] = ("it_service",), embedder=None, warmup: bool = True,
                      today: date | None = None) -> tuple[asyncpg.Pool, KnowledgeEngine]:
    """개발 DB 풀, 온톨로지 사전·검색 통계 적재, 임베딩 예열, KnowledgeEngine. eval_qa 도 씀."""
    pool = await asyncpg.create_pool(cfg.database_url, min_size=cfg.db_pool_size, max_size=cfg.db_pool_size)
    need_warmup = embedder is None and warmup
    if embedder is None:
        embedder = approved(cfg, embedding_client(cfg, cfg.embed_timeout_s))
    search = build_search(pool, embedder, cfg, waits=False)  # 걸린 시간을 재므로 찾기의 최소 시간을 끔
    async with pool.acquire() as conn:
        if cfg.graph_backend == "age":
            await verify_age_ready(conn, cfg.age_graph_name)
        await ontology.reload_if_changed(conn)
    await term_stats.refresh(search.keyword, today=today)
    if need_warmup:
        # 모델을 올리는 첫 호출(약 1초)이 질의 시간 제한(EMBED_TIMEOUT_S)에 걸리지 않게 미리 부름
        check_embedding_model(cfg, packs)
    return pool, search.engine


class NoKeyword:
    """벡터만 잴 때의 키워드 포트: 키워드 색인이 고장 난 것과 같은 길로 답하게 함."""

    async def search(self, *_):
        raise IndexUnavailable("keyword channel is off for this evaluation")

    representative = search


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Golden QA v2 검색 평가")
    parser.add_argument("out", nargs="?", default="eval/results/retrieval_eval.json", help="평가 결과 JSON 경로")
    parser.add_argument("--trace", type=Path, default=None, help="문항마다 찾은 과정 JSONL 경로(질문과 본문이 듦, 저장소 밖)")
    parser.add_argument("--without-keyword", action="store_true", help="키워드 채널 없이 벡터만으로 잼")
    parser.add_argument("--expansion", choices=EXPANSIONS, default=None, help="설정에서 넓히기 방식만 바꿈")
    parser.add_argument("--embed-cache", type=Path, default=None, help="질문 글의 해시로 찾는 질의 임베딩 저장본(저장소 밖)")
    parser.add_argument("--bench", type=int, default=0, help="임베딩 제외 retrieve 반복 측정 횟수(strategy 별)")
    parser.add_argument("--bench-concurrency", type=int, default=1, help="--bench 동시 요청 수(기본 1)")
    parser.add_argument("--bench-with-laws", action="store_true", help="--bench 측정 시 관련 법령 채널 포함")
    parser.add_argument("--today", type=str, default=None, help="기준일 YYYY-MM-DD(기본 한국 오늘 날짜)")
    parser.add_argument("--settings", type=Path, default=None, help="회사 설정 JSON(안 적은 설정은 기본값). 없으면 재는 DB 의 값")
    parser.add_argument("--model", type=Path, default=None, help="켜고 잴 모델 파일(없으면 규칙만)")
    parser.add_argument("--recompute", type=Path, default=None, help="기존 retrieval_eval.json 오프라인 결정론 지표 재집계(DB 불필요)")
    parser.add_argument("--data-dir", type=Path, default=None, help="--recompute 시 정제본 메타 디렉터리(미지정 시 RAG_DATA_DIR)")
    return parser.parse_args(argv)


async def main(out: Path, *, trace: Path | None = None, expansion: str | None = None, embed_cache: Path | None = None,
               bench: int = 0, bench_concurrency: int = 1, bench_with_laws: bool = False,
               today: date | None = None, settings: Path | None = None, model: Path | None = None, without_keyword: bool = False) -> None:
    reject_retired_env()  # 옛 이름으로 준 기준이 말없이 빠진 채 재지 않게
    cfg = Config.from_env()
    if without_keyword and not cfg.vector_channel_enabled:
        raise SystemExit("--without-keyword 와 VECTOR_CHANNEL_ENABLED=false 를 함께 쓰면 찾을 채널이 없습니다")
    data_dir, golden = Path(os.environ["RAG_DATA_DIR"]), Path(os.environ["RAG_GOLDEN_QA"])
    started = datetime.now(KST).isoformat(timespec="seconds")
    versions = source_versions(Path(cfg.rules_path or values.DEFAULT_PATH), data_dir, golden)
    meta = load_meta(data_dir)
    cases = yaml.safe_load(golden.read_text(encoding="utf-8"))["cases"]
    today = today or today_kst()  # 평가가 자정을 넘겨도 한 실행 안에서는 같은 날짜
    trace = outside_repo(trace).resolve() if trace else None

    cached: CachedEmbedder | None = None
    if embed_cache is not None and cfg.vector_channel_enabled:
        cached = CachedEmbedder(embed_cache, cfg.embed_model, embedding_client(cfg))
        if not cfg.embed_is_local:  # 질문을 보내기 앞에
            check_embedding_model(cfg, packs_of(cases))
        for case in cases:  # 먼저 모두 만들어 둠: 첫 호출이 느려도 질의의 시간 제한에 걸리지 않게
            approved(cfg, cached).embed_query(case["query"], pack=actor(case).active_pack)
        if cached.made and cfg.embed_is_local:
            check_embedding_model(cfg, packs_of(cases))
        cached.save()

    company = widened(await measured_settings(settings, cfg.database_url), expansion)
    evidence, tuning = company.evidence, company.tuning
    trial = eval_model.load(model, cfg, tuning)
    used = eval_model.Used(trial)
    pool, engine = await open_engine(cfg, packs=packs_of(cases), embedder=cached and approved(cfg, cached), warmup=cached is None, today=today)
    if without_keyword:
        engine.keyword = NoKeyword()
    stats = term_stats.current()
    in_force = await laws_in_force(pool, today) if trace else set()
    laws = await eval_model.law_codes(pool)
    by_graph = await procedures(pool, values.load(cfg.rules_path), cases)
    # 확장을 먼저 불러야(vector 형 변환) 서버 기본값도 읽힘
    hnsw_max_scan_tuples = await pool.fetchval(
        "SELECT current_setting('hnsw.max_scan_tuples', true) FROM (SELECT '[1]'::vector) loaded")

    rows, traced = [], []
    try:
        for case in cases:
            ctx = actor(case)
            who = asker(case, company)
            row = {"id": case["id"], "category": case["category"], "mode": case["mode"], "actor": case["actor_dept"],
                   "pack": ctx.active_pack, "expected": case["expected_doc_ids"], "procedure": case["id"] in by_graph, "benchmark": is_benchmark(meta, case),
                   "reachable": reachable(meta, case, case["expected_doc_ids"], company)}
            tokens = tokenize_ko(case["query"])
            for strategy in ("hybrid", "graph_hybrid"):
                t = time.perf_counter()
                with lanes_seen() as lanes:
                    res = await engine.retrieve(RetrievalQuery(case["query"], strategy=strategy, gate=Gate.READ, tuning=tuning, ranker=trial.ranker), who, today=today)
                if cached is not None:
                    cached.check_error()
                ms = (time.perf_counter() - t) * 1000
                used.see(res)
                own = [c for c in res.chunks if c.doc.doc_id not in laws]  # 정제본에 있는 사내 문서
                row["law_mixed"] = row.get("law_mixed", 0) + len(res.chunks) - len(own)
                judged = judge(res, Question(tokens, strategy == "graph_hybrid"), stats, evidence)  # qa 와 같은 판정 함수
                if row["procedure"] == (strategy == "graph_hybrid"):
                    taken = (res, judged, lanes)
                docs = doc_order([c.chunk_id for c in res.chunks])
                key = "" if strategy == "hybrid" else "graph_"
                row[key + "chunks"], row[key + "leaks"] = len(res.chunks), sum(not visible(meta, case, c.doc.doc_id, company) for c in own)
                row[key + "top_docs"] = docs[:10]
                if case["expected_doc_ids"]:
                    row[key + "recall5"], row[key + "rr10"] = recall_rr(case["expected_doc_ids"], docs)
                    row[key + "evidence_recall"] = evidence_recall(case["expected_doc_ids"], res.chunks, evidence.evidence_chunks)
                    row[key + "ndcg5"] = round(ndcg_at_5(case["expected_doc_ids"], docs), 6)
                top5_single, top5_union = _top_chunk_coverages(res.chunks, tokens, stats, evidence.evidence_chunks)
                if strategy == "graph_hybrid":
                    row["graph_top5_single_max"] = None if top5_single is None else round(top5_single, 3)
                    row["graph_top5_union_coverage"] = None if top5_union is None else round(top5_union, 3)
                    row["graph_insufficient"] = judged.lacking
                    continue
                coverage = term_stats.top_coverage(res, tokens, stats, evidence.coverage.chunks)
                cosine = res.vector_top1_cosine
                row.update(
                    latency_ms=round(ms, 1), is_fallback=res.status.is_fallback,
                    # 정제본의 현행 버전 태그와 다른 버전의 청크(구현과 따로 판정)
                    non_current_chunks=sum(c.chunk_id.split("::")[1] != meta[c.doc.doc_id]["version_tag"] for c in own),
                    coverage=None if coverage is None else round(coverage, 3),
                    top5_single_max=None if top5_single is None else round(top5_single, 3),
                    top5_union_coverage=None if top5_union is None else round(top5_union, 3),
                    cosine=None if cosine is None else round(cosine, 3),
                    insufficient=judged.lacking)
            if row["benchmark"] and case["expected_doc_ids"]:
                res = await engine.retrieve(RetrievalQuery(case["query"], strategy="graph_hybrid" if row["procedure"] else "hybrid", include_benchmark=True, gate=Gate.READ, tuning=tuning, ranker=trial.ranker), who, today=today)
                row["with_benchmark"] = {"recall5": recall_rr(case["expected_doc_ids"], doc_order([c.chunk_id for c in res.chunks]))[0],
                                         "evidence_recall": evidence_recall(case["expected_doc_ids"], res.chunks, evidence.evidence_chunks)}
            if trace:
                law_res = await engine.retrieve(
                    RetrievalQuery(case["query"], strategy="hybrid", law_min=evidence.similarity_min, gate=Gate.READ, tuning=tuning), who, today=today)
                line = trace_row(case, row, *taken, company, today)
                line["related_laws"] = [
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
                traced.append(line)
            if case["id"] == "GQA-ACL-003":
                hints = [h.doc_id for h in await engine.discoverable_hints(case["query"], who, today=today, tuning=tuning)]
                row["discoverable_hints"] = hints
            rows.append(row)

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
                            t = time.perf_counter()
                            await engine.retrieve(
                                RetrievalQuery(case["query"], strategy=strategy, law_min=evidence.similarity_min if bench_with_laws else None, gate=Gate.READ, tuning=tuning, ranker=trial.ranker),
                                asker(case, company), today=today,
                            )
                            cached.check_error()
                            samples.append((time.perf_counter() - t) * 1000)
                else:
                    sem = asyncio.Semaphore(bench_concurrency)

                    async def _one(case):
                        async with sem:
                            t = time.perf_counter()
                            await engine.retrieve(
                                RetrievalQuery(case["query"], strategy=strategy, law_min=evidence.similarity_min if bench_with_laws else None, gate=Gate.READ, tuning=tuning, ranker=trial.ranker),
                                asker(case, company), today=today,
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

    if trace:
        trace.parent.mkdir(parents=True, exist_ok=True)
        trace.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in traced), encoding="utf-8")

    ev = evaluated(rows)
    reach = [r for r in ev if r["reachable"]]
    core, bench = [r for r in reach if not r["benchmark"]], [r for r in ev if r["benchmark"]]
    neg = [r for r in rows if r["category"] in ("insufficient_evidence", "acl_block")]
    points = {"recall5": "recall5", "mrr10": "rr10", "ndcg5": "ndcg5", "evidence_recall": "evidence_recall"}
    scored = lambda rs, read: {"n": len(rs)} | {name: mean(read(r, column) for r in rs) for name, column in points.items()}
    lat = sorted(r["latency_ms"] for r in rows)
    by_cat = defaultdict(list)
    for r in reach:
        by_cat[r["category"]].append(served(r, "recall5"))
    summary = {
        "today": today.isoformat(),
        "evaluated": len(ev), "reachable": len(reach),
        "served": {  # 서버가 고르는 길. 닿는(정답을 모두 볼 수 있는) 문항만
            "reachable": scored(reach, served), "core": scored(core, served),
            "benchmark": {"n": len(bench)} | {name: mean(r["with_benchmark"][name] for r in bench) for name in ("recall5", "evidence_recall")},  # 참고 사례를 켜고 찾음
            "procedure_questions": sum(r["procedure"] for r in reach)},
        "hybrid": {"reachable": scored(reach, lambda r, column: r[column])},
        "graph_hybrid": {"reachable": scored(reach, lambda r, column: r["graph_" + column])},
        "recall5_by_category": {k: mean(v) for k, v in sorted(by_cat.items())},
        "unreachable": [r["id"] for r in ev if not r["reachable"]],
        "reachable_misses": [r["id"] for r in reach if served(r, "recall5") < 1],
        "latency_ms": {"p50": lat[len(lat) // 2], "p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))], "max": lat[-1]},
        "is_fallback": sum(r["is_fallback"] for r in rows),
        "leaks": sum(map(leaked, rows)), "law_mixed": sum(r["law_mixed"] for r in rows), "non_current_chunks": sum(r["non_current_chunks"] for r in rows),
        "acl_003": next(({k: r[k] for k in ("leaks", "chunks", "top_docs", "discoverable_hints")}
                         for r in rows if r["id"] == "GQA-ACL-003"), None),
        "r3": {"thresholds": {"coverage": evidence.coverage.min, "cosine": evidence.similarity_min},
               **{kind: {"n": len(rs), "blocked": sum(served(r, "insufficient") for r in rs), "missed": [r["id"] for r in rs if not served(r, "insufficient")]}
                  for kind in ("insufficient_evidence", "acl_block") for rs in [[r for r in neg if r["category"] == kind]]},
               "answerable": len(reach), "wrongly_blocked": [r["id"] for r in reach if served(r, "insufficient")]},
        "term_stats": {"n": stats.n, "vocabulary": len(stats.df)},
        "document_levels": document_levels(meta),
        **compute_deterministic_metrics(
            rows,
            meta=meta,
            related_laws=(
                {q["id"]: q["related_laws"] for q in traced} if trace else None
            ),
            today=today,
            company=company,
        ),
    }
    summary |= used.summary()
    if bench_summary is not None:
        summary["bench"] = bench_summary
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"config": {"embed_model": cfg.embed_model, "embed_reference_sha256": load_reference(cfg.embed_reference_path).digest,
                                          **dumped(company), "model_sha256": trial.sha256,
                                          "view_rules_sha": view_rules_sha(company.view, company.roles),
                                          "vector_channel_enabled": cfg.vector_channel_enabled,
                                          "channel_mode": "vector" if without_keyword else None,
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
            recompute_file(args.recompute, data_dir=data_dir, trace_path=args.trace, today=eval_today, settings=args.settings),
            ensure_ascii=False, indent=2,
        ))
    else:
        asyncio.run(main(
            Path(args.out),
            trace=args.trace,
            expansion=args.expansion,
            embed_cache=args.embed_cache,
            bench=args.bench,
            bench_concurrency=args.bench_concurrency,
            bench_with_laws=args.bench_with_laws,
            today=eval_today,
            settings=args.settings,
            model=args.model,
            without_keyword=args.without_keyword,
        ))
