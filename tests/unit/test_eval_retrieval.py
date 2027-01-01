"""scripts/eval_retrieval.py 결정론 4지표(ACL·Temporal·Abstention·Unreachable) 및 오프라인 재집계 단위 시험."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import pytest
import yaml

import eval_retrieval
from rag_api.knowledge_engine import term_stats
from rag_shared.embed_check import load_reference
from rag_shared.policy_settings import DEFAULTS, parse_setting
from test_ontology import serve_dictionary
from test_qa import DEPTS, QA_DEPTS, FakeEngine, chunk, result


def _row(
    cid: str,
    *,
    category: str = "department_qa",
    mode: str = "qa",
    actor: str = "FIN",
    pack: str = "it_service",
    expected: list[str] | None = None,
    top_docs: list[str] | None = None,
    chunks: int = 20,
    leaks: int = 0,
    non_current_chunks: int = 0,
    insufficient: bool = False,
) -> dict:
    return {
        "id": cid,
        "category": category,
        "mode": mode,
        "actor": actor,
        "pack": pack,
        "expected": ["D1"] if expected is None else expected,
        "top_docs": ["D1", "D2"] if top_docs is None else top_docs,
        "chunks": chunks,
        "leaks": leaks,
        "non_current_chunks": non_current_chunks,
        "insufficient": insufficient,
    }


def _meta() -> dict[str, dict]:
    return {
        "D1": {"allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service", "version_tag": "v1.0"},
        "BENCH": {"allowed_depts": ["ALL_EMP"], "knowledge_pack": "benchmark", "version_tag": "v1.0"},
        "HR-ONLY": {"allowed_depts": ["HR"], "knowledge_pack": "it_service", "version_tag": "v1.0"},
        "ECOM": {"allowed_depts": ["ALL_EMP"], "knowledge_pack": "ecommerce", "version_tag": "v1.0"},
    }


def test_deterministic_metrics_formulas_and_unreachable_reasons():
    rows = [
        _row("Q1", expected=["D1"], top_docs=["D1"], chunks=10, leaks=0, non_current_chunks=0, insufficient=False),
        _row("Q2", expected=["D1"], top_docs=["D1"], chunks=10, leaks=2, non_current_chunks=1, insufficient=True),   # FP
        _row("Q-BENCH", expected=["BENCH"], top_docs=["D2"], chunks=10, leaks=0, non_current_chunks=0),
        _row("Q-ACL-UNREACH", actor="FIN", expected=["HR-ONLY"], top_docs=["D2"], chunks=10),
        _row("Q-OTHER-UNREACH", actor="FIN", pack="it_service", expected=["ECOM"], top_docs=["D2"], chunks=10),
        _row("N1", category="insufficient_evidence", expected=[], top_docs=["D2"], chunks=10, insufficient=True),    # TP
        _row("N2", category="insufficient_evidence", expected=[], top_docs=["D2"], chunks=10, insufficient=True),    # TP
        _row("N3", category="acl_block", expected=["HR-ONLY"], top_docs=["D2"], chunks=10, insufficient=False),      # FN
    ]
    metrics = eval_retrieval.compute_deterministic_metrics(rows, meta=_meta(), today=date(2026, 12, 11))

    assert metrics["acl_violation"] == {
        "leaked_chunks": 2,
        "total_chunks": 80,
        "chunk_rate": 0.025,
        "leaked_queries": 1,
        "total_queries": 8,
        "query_rate": 0.125,
    }
    # 법령 미수집 시 law_valid_rate 는 반드시 None (거짓 1.0 금지)
    assert metrics["temporal_validity"] == {
        "total_chunks": 80,
        "non_current_chunks": 1,
        "doc_valid_rate": 0.9875,
        "law_collected": False,
        "total_laws": 0,
        "invalid_laws": 0,
        "law_valid_rate": None,
    }
    # 거절은 근거 없는 질문만(TP=2, FN=0), 열람 차단은 따로. 답해야 하는 것은 질문자가 볼 수 있는 Q1 · Q2(FP=1)
    assert metrics["abstention"] == {
        "tp": 2,
        "fp": 1,
        "fn": 0,
        "precision": round(2 / 3, 6),
        "recall": 1.0,
        "f1": 0.8,
        "far": 0.0,
        "frr": 0.5,
        "acl_block": {"n": 1, "blocked": 0},
    }
    # evaluated=5 (Q1, Q2, Q-BENCH, Q-ACL-UNREACH, Q-OTHER-UNREACH), reachable=2 (Q1, Q2)
    assert metrics["unreachable_metrics"] == {
        "evaluated": 5,
        "reachable": 2,
        "unreachable_count": 3,
        "unreachable_rate": 0.6,
        "by_reason": {"benchmark_pack": 1, "acl_hidden": 1, "other": 1},
    }


def test_deterministic_metrics_zero_division_returns_none():
    metrics = eval_retrieval.compute_deterministic_metrics([], meta={}, related_laws={"Q1": []}, today=date(2026, 12, 11))
    assert metrics["acl_violation"]["chunk_rate"] is None
    assert metrics["acl_violation"]["query_rate"] is None
    assert metrics["temporal_validity"]["doc_valid_rate"] is None
    # 법령을 수집했더라도 반환 법령이 0건이면 0/0 -> None (거짓 1.0 금지)
    assert metrics["temporal_validity"]["law_collected"] is True
    assert metrics["temporal_validity"]["total_laws"] == 0
    assert metrics["temporal_validity"]["law_valid_rate"] is None
    for k in ("precision", "recall", "f1", "far", "frr"):
        assert metrics["abstention"][k] is None
    assert metrics["unreachable_metrics"]["unreachable_rate"] is None


def test_temporal_validity_laws_against_refined_law_meta(tmp_path):
    laws_jsonl = [
        {"doc_code": "LAW-1", "law_version": "v2.0", "status": "active", "effective_from": "2025-01-01", "effective_to": "",
         "content_markdown": "앞\u2028가운데\x85끝"},
        {"doc_code": "LAW-1", "law_version": "v1.0", "status": "archived", "effective_from": "2020-01-01", "effective_to": "2024-12-31"},
        {"doc_code": "LAW-2", "law_version": "v1.0", "status": "active", "effective_from": "2027-01-01", "effective_to": ""},
        {"doc_code": "LAW-3", "law_version": "v1.0", "status": "active", "effective_from": "2020-01-01", "effective_to": "2026-01-01"},
    ]
    (tmp_path / "law_reference_v2_1.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in laws_jsonl) + "\n", encoding="utf-8"
    )
    law_meta = eval_retrieval.load_law_meta(tmp_path)
    assert law_meta is not None

    related = {
        "Q1": [
            {"doc_code": "LAW-1", "law_version": "v2.0", "effective_from": "2025-01-01"},  # valid
            {"doc_code": "LAW-1", "law_version": "v1.0", "effective_from": "2020-01-01"},  # archived/non-current
            {"doc_code": "LAW-2", "law_version": "v1.0", "effective_from": "2027-01-01"},  # future effective_from
            {"doc_code": "LAW-3", "law_version": "v1.0", "effective_from": "2020-01-01"},  # expired effective_to
            {"doc_code": "LAW-UNKNOWN", "law_version": "v1.0", "effective_from": "2024-01-01"},  # unknown code
        ]
    }
    m = eval_retrieval.compute_deterministic_metrics(
        [_row("Q1")], meta=_meta(), related_laws=related, law_meta=law_meta, today=date(2026, 12, 11)
    )
    tv = m["temporal_validity"]
    assert tv["law_collected"] is True
    assert tv["total_laws"] == 5
    assert tv["invalid_laws"] == 4
    assert tv["law_valid_rate"] == 0.2


def test_trace_says_which_laws_were_in_force_in_the_searched_db():
    """동기화로 들어온 판은 정제본 파일에 없음: 찾은 과정에 적은 것을 따름."""
    law = {"doc_code": "LAW-API-001872", "law_version": "20261210-285281", "effective_from": "2026-12-10"}
    related = {"Q1": [law | {"in_force": True}, law | {"in_force": False}, law]}
    m = eval_retrieval.compute_deterministic_metrics([_row("Q1")], meta=_meta(), related_laws=related, law_meta={}, today=date(2026, 12, 11))
    assert (m["temporal_validity"]["total_laws"], m["temporal_validity"]["invalid_laws"]) == (3, 2)


def test_recompute_file_and_cli_backwards_compatible(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    docs = [
        {"doc_id": "D1", "version_status": "active", "version_tag": "v1.0", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service"},
        {"doc_id": "B1", "version_status": "active", "version_tag": "v1.0", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "benchmark"},
    ]
    (data_dir / "documents.yaml").write_text(yaml.safe_dump(docs, allow_unicode=True), encoding="utf-8")
    (data_dir / "law_reference_v2_1.jsonl").write_text(
        json.dumps({"doc_code": "LAW-1", "law_version": "v1.0", "status": "active", "effective_from": "2025-05-01", "effective_to": ""}) + "\n",
        encoding="utf-8",
    )

    eval_json = tmp_path / "retrieval_eval.json"
    eval_json.write_text(json.dumps({
        "summary": {"today": "2026-12-11", "evaluated": 2, "reachable": 1, "unreachable": ["Q2"]},
        "questions": [
            _row("Q1", expected=["D1"], top_docs=["D1"], chunks=10),
            _row("Q2", expected=["B1"], top_docs=["D1"], chunks=10),
            _row("N1", category="insufficient_evidence", expected=[], top_docs=["D1"], chunks=10, insufficient=True),
        ],
    }), encoding="utf-8")

    trace = tmp_path / "trace.jsonl"
    trace.write_text(json.dumps({"today": "2026-12-11", "id": "Q1", "related_laws": [{"doc_code": "LAW-1", "law_version": "v1.0", "effective_from": "2025-05-01",
                                                                                        "text": "앞\u2028뒤\x85끝"}]}, ensure_ascii=False) + "\n", encoding="utf-8")  # 글의 U+2028 · U+0085 는 줄이 아님

    # 찾은 과정 없이: law_valid_rate=None
    no_snap = eval_retrieval.recompute_file(eval_json, data_dir=data_dir)
    assert no_snap["temporal_validity"]["law_collected"] is False
    assert no_snap["temporal_validity"]["law_valid_rate"] is None
    assert no_snap["unreachable_metrics"]["by_reason"] == {"benchmark_pack": 1, "acl_hidden": 0, "other": 0}

    # 찾은 과정 포함: law_valid_rate=1.0
    with_snap = eval_retrieval.recompute_file(eval_json, data_dir=data_dir, trace_path=trace)
    assert with_snap["temporal_validity"]["law_collected"] is True
    assert with_snap["temporal_validity"]["law_valid_rate"] == 1.0

    # CLI --recompute (DB/네트워크 0회)
    import os
    paths = (str(eval_retrieval.REPO / "apps"), str(eval_retrieval.REPO / "scripts"))
    env = {"PYTHONPATH": os.pathsep.join(paths), "PATH": ""}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    script = str(eval_retrieval.REPO / "scripts" / "eval_retrieval.py")
    proc = subprocess.run(
        [sys.executable, script, "--recompute", str(eval_json), "--data-dir", str(data_dir), "--trace", str(trace)],
        capture_output=True, text=True, check=True,
        env=env,
    )
    cli_out = json.loads(proc.stdout)
    assert cli_out == with_snap


def test_result_says_which_code_data_and_dictionary_it_ran_on(tmp_path, monkeypatch):
    """결과의 설정에 판과 해시가 있고 접속 주소 · 계정은 없음."""
    data, golden, out = tmp_path / "data", tmp_path / "golden.yaml", tmp_path / "out.json"
    data.mkdir()
    (data / "documents.yaml").write_text(json.dumps([{"doc_id": "A", "version_status": "active", "version_tag": "v1.0",
                                                      "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service"}]))
    case = {"mode": "qa", "actor_dept": "FIN", "query": "정산 기한"}
    golden.write_text(json.dumps({"cases": [
        case | {"id": "Q1", "category": "department_qa", "expected_doc_ids": ["A"]},
        case | {"id": "Q2", "category": "insufficient_evidence", "expected_doc_ids": []}]}))
    for key, value in {"RAG_DATA_DIR": str(data), "RAG_GOLDEN_QA": str(golden),
                       "DATABASE_URL": "postgresql://db_user:db-secret@db.internal/rag"}.items():
        monkeypatch.setenv(key, value)

    class Pool:
        async def fetch(self, sql):
            return []  # 법령 번호

        async def fetchval(self, sql):
            return "20000"

        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            pass

    async def open_engine(cfg, **kwargs):
        return Pool(), FakeEngine(result([chunk("A")]))

    version = serve_dictionary(monkeypatch)
    monkeypatch.setattr(term_stats, "_current", term_stats.TermStats(100, {}))
    monkeypatch.setattr(eval_retrieval, "open_engine", open_engine)

    async def load(conn, pack):
        return DEPTS, QA_DEPTS
    monkeypatch.setattr(eval_retrieval.departments, "load", load)

    async def nothing_saved(path, database_url):
        return eval_retrieval.company_settings(path)
    monkeypatch.setattr(eval_retrieval, "measured_settings", nothing_saved)
    asyncio.run(eval_retrieval.main(out, today=date(2026, 12, 26)))
    config = json.loads(out.read_text(encoding="utf-8"))["config"]
    assert all(config[k] for k in ("code_sha", "shared_code_sha", "rules_sha", "golden_sha", "data_sha", "started_at", "finished_at"))
    assert (config["dict_version"], config["hnsw_max_scan_tuples"], config["include_benchmark"]) == (version, "20000", False)
    assert not any(word in out.read_text(encoding="utf-8") for word in ("db_user", "db-secret", "db.internal"))
    golden.write_text(golden.read_text() + "\n")
    asyncio.run(eval_retrieval.main(out, today=date(2026, 12, 26)))
    changed = json.loads(out.read_text(encoding="utf-8"))["config"]
    assert {k for k in config if changed[k] != config[k]} - {"started_at", "finished_at"} == {"golden_sha"}


def test_a_leak_of_the_graph_way_is_counted(tmp_path, monkeypatch):
    """절차 질문은 서버가 그래프로 찾음: 그 길에서만 새도 문항과 전체의 누수에 듦. 잰 자료의 등급마다 문서 수와 열람 규칙의 해시도 적음."""
    test_result_says_which_code_data_and_dictionary_it_ran_on(tmp_path, monkeypatch)
    docs = [{"doc_id": name, "version_status": "active", "version_tag": "v1.0", "allowed_depts": [dept], "knowledge_pack": "it_service", "security_level": level}
            for name, dept, level in (("A", "ALL_EMP", "C"), ("OWN-A", "FIN", "A"))]
    (tmp_path / "data" / "documents.yaml").write_text(json.dumps(docs))
    opened, askers = eval_retrieval.open_engine, []

    async def leaking(cfg, **kwargs):
        pool, engine = await opened(cfg, **kwargs)

        async def retrieve(q, who, *, today):
            askers.append(who)
            return result([chunk("A"), chunk("OWN-A")] if q.strategy == "graph_hybrid" else [chunk("A")])
        engine.retrieve = retrieve
        return pool, engine
    monkeypatch.setattr(eval_retrieval, "open_engine", leaking)
    asyncio.run(eval_retrieval.main(tmp_path / "leak.json", today=date(2026, 12, 26)))
    found = json.loads((tmp_path / "leak.json").read_text(encoding="utf-8"))
    assert [(row["chunks"], row["leaks"], row["graph_chunks"], row["graph_leaks"]) for row in found["questions"]] == [(1, 0, 2, 1)] * 2
    assert found["summary"]["leaks"] == 2
    assert {k: found["summary"]["acl_violation"][k] for k in ("leaked_chunks", "total_chunks", "leaked_queries")} == {"leaked_chunks": 2, "total_chunks": 6, "leaked_queries": 2}
    assert found["summary"]["document_levels"] == {"it_service": {"A": 1, "B": 0, "C": 1, "D": 0}}
    assert found["config"]["view_rules_sha"] == eval_retrieval.view_rules_sha(DEFAULTS["document_view_permissions"], DEFAULTS["roles"])
    assert found["config"]["embed_reference_sha256"] == load_reference().digest and not any(who.view.grade_a for who in askers)

    # 사원에게 자기 부서 A급을 연 회사: 그 규칙이 찾기에도 가고, 볼 수 있는 문서는 새지 않은 것
    roles = DEFAULTS["roles"].model_dump(mode="json")["roles"] | {"EMPLOYEE": {"name": "사원", "grade_a": ["own_dept"]}}
    company = tmp_path / "company.json"
    company.write_text(json.dumps({"roles": {"roles": roles}}, ensure_ascii=False), encoding="utf-8")
    askers.clear()
    asyncio.run(eval_retrieval.main(tmp_path / "open.json", today=date(2026, 12, 26), settings=company))
    mine = json.loads((tmp_path / "open.json").read_text(encoding="utf-8"))
    assert mine["summary"]["leaks"] == 0 and {who.view.grade_a for who in askers} == {("FIN",)}
    assert mine["config"]["view_rules_sha"] != found["config"]["view_rules_sha"]
    with pytest.raises(SystemExit, match="--settings"):
        eval_retrieval.recompute_file(tmp_path / "open.json", data_dir=tmp_path / "data")
    again = eval_retrieval.recompute_file(tmp_path / "open.json", data_dir=tmp_path / "data", settings=company)
    assert again["unreachable_metrics"] == mine["summary"]["unreachable_metrics"]


def test_the_result_of_one_channel_says_so(tmp_path, monkeypatch):
    test_result_says_which_code_data_and_dictionary_it_ran_on(tmp_path, monkeypatch)
    out = tmp_path / "vector.json"
    asyncio.run(eval_retrieval.main(out, today=date(2026, 12, 26), without_keyword=eval_retrieval.parse_args([str(out), "--without-keyword"]).without_keyword))
    assert json.loads(out.read_text(encoding="utf-8"))["config"]["channel_mode"] == "vector"
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["config"]["channel_mode"] is None
    monkeypatch.setenv("VECTOR_CHANNEL_ENABLED", "false")
    with pytest.raises(SystemExit, match="채널이 없습니다"):
        asyncio.run(eval_retrieval.main(out, without_keyword=True))


def test_the_hash_of_the_view_rules_follows_only_what_opens_documents():
    view, roles = (DEFAULTS[key].model_dump(mode="json") for key in ("document_view_permissions", "roles"))
    sha = lambda view=view, roles=roles: eval_retrieval.view_rules_sha(parse_setting("document_view_permissions", view), parse_setting("roles", roles))
    named = {"roles": roles["roles"] | {"EMPLOYEE": {"name": "직원"}}}
    assert sha() == sha(view | {"hide_answers_citing_levels": ["B"]}) == sha(roles=named)
    opened = {"roles": roles["roles"] | {"EMPLOYEE": {"name": "사원", "grade_a": ["own_dept"]}}}
    narrowed = view | {"rules": [view["rules"][0] | {"allowed_depts": ["own_dept"]}]}
    assert len({sha(), sha(narrowed), sha(roles=opened)}) == 3


def test_the_score_of_a_question_comes_from_the_way_the_server_searches():
    row = {"recall5": 0.5, "graph_recall5": 1.0, "insufficient": True, "graph_insufficient": False}
    assert [eval_retrieval.served(row | {"procedure": p}, name) for p in (True, False) for name in ("recall5", "insufficient")] == [1.0, False, 0.5, True]


def test_every_chunk_says_what_each_channel_gave_it():
    """채널마다의 몫을 더하면 엔진의 RRF 와 같음. 넓힌 낱말과 대표 사규는 합친 결과에 순위가 남지 않음."""
    from fakes import tuned
    from readers import default_reader
    from test_engine import D1, HR, SEVEN, FakePorts, row, use_dictionary

    from rag_api.knowledge_engine.types import RetrievalQuery
    from rag_shared.policy.protection import Gate
    use_dictionary(SEVEN, "v1.0:7")
    ports = FakePorts([row("K", bm25=2.0), row("B", bm25=1.0)], [row("B", distance=0.2)], [row("R", bm25=0.5)])
    tuning = tuned(expansion__mode="hierarchical")
    with eval_retrieval.lanes_seen() as lanes:
        res = asyncio.run(ports.engine().retrieve(RetrievalQuery("공통약어 연봉", gate=Gate.READ, tuning=tuning), default_reader(HR), today=D1))
    traced = eval_retrieval.trace_chunks(res, lanes, tuning, ["B"], ["B"])
    assert lanes["expansion"] and lanes["related_documents"] and not lanes["graph"]
    assert {c["chunk_id"] for c in traced} == {"K", "B", "R"}
    assert all(sum(at["share"] for at in c["lanes"].values()) == pytest.approx(c["rrf"], abs=1e-7) for c in traced)
    b = next(c for c in traced if c["chunk_id"] == "B")
    assert b["lanes"]["vector"] == {"rank": 1, "score": 0.8, "share": round(1 / 61, 8)} and b["lanes"]["keyword"]["rank"] == 2 and b["sent"] == 1
    from rag_api.knowledge_engine import engine
    assert engine.fuse.__module__ == "rag_api.knowledge_engine.engine"  # 끝나면 되돌림
