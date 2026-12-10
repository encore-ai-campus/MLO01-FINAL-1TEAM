"""Golden QA v2 검색 평가(knowledge_engine 구현 계획 4.4). 개발 DB(scripts/seed_dev_db.py)에 `retrieve` 를 돌립니다.

- 지표는 `docs/research/최신 데이터 재측정.md` 와 같게 셉니다. 청크 순위를 문서 순위로 바꿔
  Recall@5 = 정답 문서 중 상위 5문서에 든 비율, MRR@10 = 상위 10문서 중 첫 정답 순위의 역수.
  평가 문항은 열람 차단·근거 없는 질문·이전 버전 보기를 뺀 것, "닿는 문항"은 정답 문서가 모두 질문자 열람·팩 안인 것.
- 질문자: actor_dept 가 PUBLIC 이면 비로그인, 아니면 그 부서의 ACTIVE 직원. 팩은 문항 pack(없으면 it_service).
- 근거 부족 판정 재측정(`docs/research/근거 부족 판정 실측.md`): 후보 상위 10 청크의 IDF 덮음 최댓값 < 0.40 또는
  벡터 1위 코사인 < 0.21 이면 근거 부족. 질의 토큰이 없으면 코사인만. 기준값은 rules.md 의 값이고 바꾸지 않습니다.
- 벡터 1위 코사인은 엔진이 따로 넘기는 값(`RetrievalResult.vector_top1_cosine`)을 씁니다. 결과 상한은 설정 기본값입니다.
- 권한 밖 결과는 정제본 documents.yaml 의 열람·팩으로 따로 셉니다(구현과 다른 판정으로 확인).

환경 변수: DATABASE_URL(개발 DB), RAG_GOLDEN_QA(golden_qa_v2.yaml), RAG_DATA_DIR(rag_ready 폴더),
EMBED_BASE_URL·EMBED_MODEL·EMBED_TIMEOUT_S 등(shared.config)
사용: PYTHONPATH=apps python scripts/eval_retrieval.py [결과 경로(기본 eval/results/retrieval_eval.json)]
      [--snapshot 경로] [--embed-cache 경로] [--bench N] [--today YYYY-MM-DD]
결과·캐시·스냅샷에는 집계와 문항 ID 단위 값만 담습니다(질의·본문 없음). 캐시·스냅샷은 저장소 밖 경로만 허용합니다.
"""
import argparse
import asyncio
import json
import os
import statistics
import time
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path

import asyncpg
import yaml

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.age_backend import verify_age_ready
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.pg_backend import build_search
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared.current_version import today_kst
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_shared.tokenize import tokenize_ko

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 21)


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
        self._current_id: str | None = None
        self._current_text: str | None = None
        self._fatal: BaseException | None = None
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
        self._current_id = case_id
        self._current_text = query_text
        self._fatal = None

    def check_error(self) -> None:
        """엔진 `_embed` 가 삼킨 캐시 오류(예상 외 호출 등)를 `retrieve` 직후 즉시 중단으로 되살립니다."""
        if self._fatal is not None:
            raise SystemExit(str(self._fatal))

    def embed_query(self, text: str) -> list[float]:
        if self._current_id is None or text != self._current_text:
            err = RuntimeError(f"예상하지 않은 질의 임베딩 호출(current_id={self._current_id})")
            self._fatal = err
            raise err
        if self._current_id in self._vectors:
            return self._vectors[self._current_id]
        if self._readonly or self._live is None:
            err = RuntimeError(f"임베딩 캐시 미스(실서버 폴백 금지): {self._current_id}")
            self._fatal = err
            raise err
        vec = [float(x) for x in self._live.embed_query(text)]
        self._vectors[self._current_id] = vec
        return vec

    def save(self) -> None:
        if self._readonly:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"model": self.model, "vectors": {k: self._vectors[k] for k in sorted(self._vectors)}}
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


def mean(xs) -> float | None:
    xs = list(xs)
    return round(statistics.mean(xs), 3) if xs else None


def load_meta(data: Path) -> dict[str, dict]:
    """정제본 documents.yaml: 문서 ID → 현행(active) 판, 없으면 첫 판. eval_qa 도 씀."""
    meta = {}
    for d in sorted(yaml.safe_load((data / "documents.yaml").read_text(encoding="utf-8")),
                    key=lambda d: d["version_status"] != "active"):
        meta.setdefault(d["doc_id"], d)
    return meta


def visible(meta: dict[str, dict], case: dict, doc_id: str) -> bool:
    """구현과 따로 적은 열람·팩 판정(재측정 문서 1절). eval_qa 도 씀."""
    d, a = meta[doc_id], case["actor_dept"]
    groups = {"PUBLIC"} if a == "PUBLIC" else {"PUBLIC", "ALL_EMP", a}
    return bool(set(d["allowed_depts"]) & groups) and d["knowledge_pack"] in ("base", case.get("pack") or "it_service")


def _snapshot_strategy(res, tokens: list[str], stats, cfg: Config) -> dict:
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
        "insufficient": term_stats.insufficient(res, tokens, stats, cfg),
        "is_fallback": res.status.is_fallback,
    }


async def open_engine(cfg: Config, *, embedder=None, warmup: bool = True,
                      today: date | None = None) -> tuple[asyncpg.Pool, KnowledgeEngine]:
    """개발 DB 풀, 온톨로지 사전·검색 통계 적재, 임베딩 예열, KnowledgeEngine. eval_qa 도 씀."""
    pool = await asyncpg.create_pool(cfg.database_url)
    need_warmup = embedder is None and warmup
    if embedder is None:
        embedder = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key)
    search = build_search(pool, embedder, cfg)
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
    parser.add_argument("--today", type=str, default=None, help="기준일 YYYY-MM-DD(기본 한국 오늘 날짜)")
    return parser.parse_args(argv)


async def main(out: Path, *, snapshot: Path | None = None, embed_cache: Path | None = None,
               bench: int = 0, today: date | None = None) -> None:
    cfg = Config.from_env()
    meta = load_meta(Path(os.environ["RAG_DATA_DIR"]))
    cases = yaml.safe_load(Path(os.environ["RAG_GOLDEN_QA"]).read_text(encoding="utf-8"))["cases"]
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

    pool, engine = await open_engine(cfg, embedder=embedder, warmup=warmup, today=today)
    stats = term_stats.current()

    rows = []
    snap_questions = []
    try:
        for case in cases:
            ctx = actor(case)
            if cached is not None:
                cached.set_case(case["id"], case["query"])
            row = {"id": case["id"], "category": case["category"], "mode": case["mode"], "actor": case["actor_dept"],
                   "pack": ctx.active_pack, "expected": case["expected_doc_ids"]}
            tokens = tokenize_ko(case["query"])
            snap_row = {"id": case["id"], "actor": case["actor_dept"], "pack": ctx.active_pack}
            for strategy in ("hybrid", "graph_hybrid"):
                t = time.perf_counter()
                res = await engine.retrieve(RetrievalQuery(case["query"], strategy=strategy), ctx, today=today)
                if cached is not None:
                    cached.check_error()
                ms = (time.perf_counter() - t) * 1000
                if snapshot is not None:
                    snap_row[strategy] = _snapshot_strategy(res, tokens, stats, cfg)
                docs = doc_order([c.chunk_id for c in res.chunks])
                key = "" if strategy == "hybrid" else "graph_"
                row[key + "top_docs"] = docs[:10]
                if case["expected_doc_ids"]:
                    row[key + "recall5"], row[key + "rr10"] = recall_rr(case["expected_doc_ids"], docs)
                if strategy != "hybrid":
                    continue
                coverage = term_stats.top_coverage(res, tokens, stats, cfg.insufficient_coverage_chunks)
                cosine = res.vector_top1_cosine
                row.update(
                    latency_ms=round(ms, 1), is_fallback=res.status.is_fallback, chunks=len(res.chunks),
                    leaks=sum(not visible(meta, case, c.doc.doc_id) for c in res.chunks),
                    # 정제본의 현행 버전 태그와 다른 버전의 청크(구현과 따로 판정)
                    non_current_chunks=sum(c.chunk_id.split("::")[1] != meta[c.doc.doc_id]["version_tag"] for c in res.chunks),
                    coverage=None if coverage is None else round(coverage, 3),
                    cosine=None if cosine is None else round(cosine, 3),
                    insufficient=term_stats.insufficient(res, tokens, stats, cfg))  # qa 와 같은 판정 함수
            if snapshot is not None:
                law_res = await engine.retrieve(
                    RetrievalQuery(case["query"], strategy="hybrid", with_laws=True), ctx, today=today)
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
                    }
                    for law in law_res.related_laws
                ]
            if case["id"] == "GQA-ACL-003":
                hints = [h.doc_id for h in await engine.discoverable_hints(case["query"], ctx, today=today)]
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
            bench_summary = {}
            for strategy in ("hybrid", "graph_hybrid"):
                samples = []
                for _ in range(bench):
                    for case in cases:
                        cached.set_case(case["id"], case["query"])
                        t = time.perf_counter()
                        await engine.retrieve(RetrievalQuery(case["query"], strategy=strategy), actor(case), today=today)
                        cached.check_error()
                        samples.append((time.perf_counter() - t) * 1000)
                samples.sort()
                bench_summary[strategy] = {
                    "runs": bench,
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
        **{s: {name: {"recall5": mean(r[key + "recall5"] for r in rs), "mrr10": mean(r[key + "rr10"] for r in rs)}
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
        "r3": {"thresholds": {"coverage": cfg.insufficient_coverage_min, "cosine": cfg.insufficient_cosine_min},
               "should_block": len(neg), "blocked": sum(r["insufficient"] for r in neg),
               "answered": len(answered), "wrongly_blocked": sum(r["insufficient"] for r in answered),
               "missed": [r["id"] for r in neg if not r["insufficient"]],
               "wrong": [r["id"] for r in answered if r["insufficient"]]},
        "term_stats": {"n": stats.n, "vocabulary": len(stats.df)},
    }
    if bench_summary is not None:
        summary["bench"] = bench_summary
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"config": {"keyword_top_k": cfg.keyword_top_k, "vector_top_k": cfg.vector_top_k,
                                          "rrf_k": cfg.rrf_k, "result_top_n": cfg.result_top_n,
                                          "embed_model": cfg.embed_model, "expansion": cfg.ontology_expansion_enabled,
                                          "insufficient_coverage_chunks": cfg.insufficient_coverage_chunks},
                               "summary": summary, "questions": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(main(
        Path(args.out),
        snapshot=args.snapshot,
        embed_cache=args.embed_cache,
        bench=args.bench,
        today=date.fromisoformat(args.today) if args.today else None,
    ))
