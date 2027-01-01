"""Run the evaluation entry point against the real generation client and synthetic inputs."""
import asyncio
import dataclasses
import hashlib
import runpy
import sys
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

import eval_qa
import eval_retrieval
from fakes import records_saved
from rag_shared import llm
from rag_shared.llm import LLMClient
from test_external_llm import config, response
from test_qa import DEPTS, QA_DEPTS, FakeEngine, chunk, result
from rag_shared.policy_settings import DEFAULTS
from rag_shared.tokenize import load_dictionary, tokenize_ko


def test_fingerprint_covers_effective_destination_request_and_input(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "documents.yaml").write_text("[]")
    packed = data / "chunks.yaml"
    packed.write_text("[]")
    golden, reference = tmp_path / "golden.yaml", tmp_path / "reference.json"
    golden.write_text("cases: []")
    reference.write_text("{}")

    def capture(cfg, company=eval_retrieval.company_settings(None)):
        return eval_qa.evaluation_config(cfg, data, golden, reference, company)

    cfg = config("compatible", llm_base_url="https://a.example.test/v1",
                 database_url="postgresql://db_user:db-secret@db.example.test/db?token=db-secret",
                 vector_channel_enabled=False,
                 embed_base_url="https://embed_user:embed-secret@embed.example.test/v1?token=embed-secret",
                 embed_api_key="embed-secret")
    current = capture(cfg)
    assert all(s not in json.dumps(current) for s in ("db-secret", "embed-secret", "synthetic-provider-key"))
    for change in ({"llm_base_url": "https://b.example.test/v1"},
                   {"llm_base_url": "https://a.example.test/other"},
                   {"llm_top_p": .8}, {"llm_model": "other-model"},
                   {"llm_provider": "openai", "llm_base_url": "", "llm_model": "gpt-4.1-mini"}):
        assert capture(dataclasses.replace(cfg, **change)) != current
    assert capture(dataclasses.replace(cfg, llm_api_key="other-secret")) == current
    stricter = tmp_path / "settings.json"
    stricter.write_text(json.dumps({"answer_evidence": DEFAULTS["answer_evidence"].model_dump(mode="json") | {"similarity_min": 0.55}}))
    assert capture(cfg, eval_retrieval.company_settings(stricter)) != current  # 다른 기준의 작업 파일에 이어 돌지 않음
    stricter.write_text(json.dumps({"answer_texts": {"insufficient": "근거 없음"}}))
    other = capture(cfg, eval_retrieval.company_settings(stricter))
    assert other != current and "근거 없음" not in json.dumps(other, ensure_ascii=False)
    stricter.write_text(json.dumps({"qa_history": {}}))
    with pytest.raises(SystemExit, match="qa_history"):
        eval_retrieval.company_settings(stricter)
    assert {"prompt_sha", "schema_sha", "golden_sha", "stage1_sha", "data_sha", "request_options"} <= current.keys()
    packed.write_text("[1]")
    assert capture(cfg)["data_sha"] != current["data_sha"]


@pytest.mark.parametrize("ref", [{"rows": []}, {"config": {"answer_evidence": DEFAULTS["answer_evidence"].model_dump(mode="json") | {"similarity_min": 0.55}}, "rows": []},
                                 {"config": eval_retrieval.dumped(eval_retrieval.company_settings(None)) | {"vector_top_k": 7}, "rows": []}])
def test_the_first_stage_must_have_used_the_same_settings(tmp_path, monkeypatch, ref):
    """1단계의 근거 판정이나 찾는 값이 다르면 견주지 않고 멈춤(기준이 적히지 않은 옛 결과도)."""
    (tmp_path / "documents.yaml").write_text("[]")
    golden, reference = tmp_path / "golden.yaml", tmp_path / "ref.json"
    golden.write_text("cases: []")
    reference.write_text(json.dumps(ref))
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    for key, value in {"RAG_DATA_DIR": str(tmp_path), "RAG_GOLDEN_QA": str(golden), "DATABASE_URL": "x", "LLM_BASE_URL": "http://127.0.0.1:1/v1", "LLM_MODEL": "m"}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit, match="answer_evidence"):
        asyncio.run(eval_qa.main(tmp_path / "work.jsonl", tmp_path / "out.json", reference, settings=settings))


def test_a_first_stage_that_only_showed_another_amount_still_counts():
    """발췌 길이 · 양식 수는 찾기와 판정을 바꾸지 않아 1단계를 다시 돌리지 않음."""
    company = eval_retrieval.company_settings(None)
    config = eval_retrieval.dumped(company)
    shown = {name: 1 for name in ("snippet_chars", "snippets_per_doc", "reference_templates_max", "related_laws_max", "discover_hint_limit")}
    assert shown.keys() == config.keys() - eval_retrieval.searched(company.tuning).keys() - {"answer_evidence", "answer_texts_sha", "settings_from"}
    assert eval_qa.same_judgment(config | shown, company)
    assert not any(eval_qa.same_judgment(config | {name: -1}, company) for name in eval_retrieval.searched(company.tuning))


@pytest.mark.parametrize("run", [lambda p: eval_qa.main(p / "work.jsonl", p / "out.json", p / "ref.json"), lambda p: eval_retrieval.main(p / "out.json")])
def test_an_old_name_for_a_limit_stops_the_evaluation(tmp_path, monkeypatch, run):
    """옛 환경 변수로 준 기준이 말없이 빠진 채 기본값으로 재지 않음."""
    monkeypatch.setenv("DATABASE_URL", "x")
    monkeypatch.setenv("R3_MODE", "evidence_set")
    with pytest.raises(RuntimeError, match="R3_MODE.*answer_evidence"):
        asyncio.run(run(tmp_path))


def write_policy(tmp, provider, url, purpose, **changes):
    rule = {"provider": provider, "origin": url, "purposes": [purpose], "packs": ["it_service"], "grades": ["D"],
            "fields": ["question", "evidence", "titles", "departments"]}
    tmp.write_text(json.dumps({"rules": [rule | changes]}), encoding="utf-8")
    return tmp


@pytest.mark.parametrize("provider, scenario", [
    ("openai", "approved"), ("anthropic", "approved"), ("compatible", "approved"),
    ("openai", "unconfigured"), ("anthropic", "invalid"), ("compatible", "wrong-scope"),
    ("openai", "provider-429"), ("anthropic", "provider-401"),
])
def test_eval_cli_uses_configured_policy_and_separate_provider_result(provider, scenario, tmp_path, monkeypatch):
    load_dictionary([], "v1.0")
    monkeypatch.setattr(eval_qa.service.term_stats, "_current", eval_qa.service.term_stats.TermStats(100, {}))
    d, golden, reference, work, output, policy = (tmp_path / x for x in
                                                  ("data", "gold.json", "ref.json", "work", "out.json", "policy.json"))
    d.mkdir()
    (d / "documents.yaml").write_text(json.dumps([{"doc_id": "A", "title": "합성 문서",
        "version_status": "active", "version_tag": "v1.0", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service"}]))
    question, answer = "정산 방법에 관한 합성 질문", "기록하지 않을 합성 답변"
    golden.write_text(json.dumps({"cases": [{"id": "Q", "query": question, "mode": "qa", "category": "test",
        "actor_dept": "FIN", "expected_doc_ids": ["A"], "expected_behavior": "answer_with_citation"}]}))
    reference.write_text(json.dumps({"config": eval_retrieval.dumped(eval_retrieval.company_settings(None)), "rows": [{"id": "Q", "insufficient": False}]}))
    origin_by_provider = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com",
                          "compatible": "https://compatible.example.test"}
    base = origin_by_provider[provider] + "/v1" if provider == "compatible" else ""
    for key, value in {"RAG_DATA_DIR": str(d), "RAG_GOLDEN_QA": str(golden), "DATABASE_URL": "postgresql://fake@127.0.0.1:1/unit",
                       "LLM_PROVIDER": provider, "LLM_MODEL": {"openai": "gpt-5.1", "anthropic": "claude-opus-5-5"}.get(provider, "vllm"),
                       "LLM_API_KEY": "synthetic-key", "LLM_TRANSFER_POLICY_FILE": "" if scenario == "unconfigured" else str(policy),
                       "LLM_BASE_URL": base}.items():
        monkeypatch.setenv(key, value)
    if scenario == "invalid":
        policy.write_text('{"rules": [] ,"rules": []}')
    elif scenario != "unconfigured":
        write_policy(policy, provider, origin_by_provider[provider], "qa" if scenario == "wrong-scope" else "evaluation")

    class Pool:
        async def fetch(self, sql):
            return []  # 법령 번호

        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            pass

    evidence = chunk("A")
    evidence.lexemes = tokenize_ko(question)
    evidence.doc = dataclasses.replace(evidence.doc, security_level="D")
    seen = []

    async def open_engine(cfg, **kw):
        return Pool(), FakeEngine(result([evidence]))

    async def load(_conn, _pack):
        return DEPTS, QA_DEPTS

    async def handler(request):
        seen.append(request)
        if scenario.startswith("provider-"):
            return httpx.Response(int(scenario.split("-")[1]), json={"error": {"message": "raw-fixture-error"}})
        body = json.dumps({"status": "answered", "answer": [{"text": answer, "citations": [evidence.chunk_id]}]})
        return response(provider, body)

    async def nothing_saved(path, database_url):
        return eval_retrieval.company_settings(path)

    monkeypatch.setattr(eval_retrieval, "open_engine", open_engine)
    monkeypatch.setattr(eval_retrieval, "measured_settings", nothing_saved)
    monkeypatch.setattr(eval_qa.departments, "load", load)
    monkeypatch.setattr(llm, "LLMClient", lambda cfg, **kw: LLMClient(cfg, transport=httpx.MockTransport(handler), **kw))
    script = str(eval_qa.REPO / "scripts/eval_qa.py")
    monkeypatch.setattr(sys, "argv", [script, str(work), str(output), str(reference)])

    def run():
        with pytest.raises(SystemExit) as finished:
            runpy.run_path(script, run_name="__main__")
        return finished.value.code

    valid = scenario == "approved"
    sent = valid or scenario.startswith("provider-")
    assert run() == (0 if valid else 1)
    data = json.loads(output.read_text())
    summary = data["summary"]
    assert summary["rag_ok"] and summary["ok"] == valid
    expected = "validated" if valid else ("no_valid_result" if sent else "no_transmissions")
    assert summary["provider_validation"]["reason"] == expected
    assert summary["provider_validation"]["sent"] == summary["llm_called"] == int(sent)
    assert summary["provider_validation"]["valid"] == int(valid)
    assert (summary["latency_s"]["llm_p95"] is not None) == sent
    assert summary["egress_blocked"] == int(not sent)
    assert data["questions"][0]["result"] == ("answered" if valid else "fallback_excerpts")
    assert len(seen) == int(sent)
    (tmp_path / "cli-observation.json").write_text(json.dumps({
        "provider": provider, "scenario": scenario, "response": data,
        "request": json.loads(seen[0].content) if sent else None,
    }))
    kept = "".join(f.read_text() for f in work.iterdir())
    assert all(value not in kept + output.read_text() for value in ("synthetic-key", "raw-fixture-error", str(policy)))
    assert question in kept and (answer in kept) == valid  # 글은 작업 폴더에만
    assert question not in output.read_text() and answer not in output.read_text()
    expected_digest = hashlib.sha256(policy.read_bytes()).hexdigest() if policy.exists() else None
    assert data["config"]["transfer_policy_sha256"] == expected_digest
    assert run() == (0 if valid else 1) and len(seen) == int(sent)
    policy.write_text('{"rules":[]}')
    monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", str(policy))
    with pytest.raises(SystemExit, match="설정"):
        runpy.run_path(script, run_name="__main__")
    assert len(seen) == int(sent)


@pytest.mark.parametrize("provider, scenario", [
    ("openai", "approved"), ("anthropic", "approved"), ("compatible", "approved"),
    ("openai", "unconfigured"), ("anthropic", "bad-file"), ("compatible", "wrong-origin"),
])
def test_module_app_lifespan_uses_same_configured_policy(provider, scenario, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from starlette.datastructures import State
    from rag_api import main
    from rag_api.auth.context import get_auth_context
    from test_app import startup_runner
    from test_qa import QA, user

    load_dictionary([], "v1.0")
    evidence = chunk("A")
    evidence.doc = dataclasses.replace(evidence.doc, security_level="D")
    engine = FakeEngine(result([evidence]))
    monkeypatch.setattr(main, "build_search", lambda *args, **options: SimpleNamespace(keyword=object(), archive=None, engine=engine))
    monkeypatch.setattr(main.term_stats, "_current", main.term_stats.TermStats(100, {}))
    monkeypatch.setattr(main, "check_readable", AsyncMock())
    monkeypatch.setattr(main.app, "state", State({"llm_approval": None}))
    monkeypatch.setitem(main.app.dependency_overrides, get_auth_context, user)
    records_saved(monkeypatch)
    hosts = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com",
             "compatible": "https://vllm.example.test"}
    policy = tmp_path / "policy.json"
    if scenario not in ("unconfigured", "bad-file"):
        write_policy(policy, provider, hosts[provider] if scenario == "approved" else "https://other.example.test", "qa")
    seen = []

    async def handler(request):
        seen.append(request)
        payload = {"status": "answered", "answer": [{"text": "합성 답변", "citations": [evidence.chunk_id]}]}
        return response(provider, json.dumps(payload))

    async def during_lifespan(app):
        assert seen == []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post(QA, json={"question": "정산"})
        assert reply.status_code == 200
        (tmp_path / "app-observation.json").write_text(json.dumps({
            "provider": provider, "scenario": scenario, "response": reply.json(),
            "request": json.loads(seen[0].content) if seen else None,
        }))
        assert reply.json()["result"] == ("answered" if scenario == "approved" else "fallback_excerpts")

    run = startup_runner(monkeypatch, lambda: main.app, on_started=during_lifespan,
                         llm_client=lambda cfg, **kw: LLMClient(cfg, transport=httpx.MockTransport(handler), **kw))
    run(LLM_PROVIDER=provider, LLM_MODEL=config(provider).llm_model, LLM_API_KEY="synthetic",
        LLM_BASE_URL=hosts[provider] + "/v1" if provider == "compatible" else None,
        LLM_TRANSFER_POLICY_FILE=None if scenario == "unconfigured" else str(policy))
    assert len(seen) == int(scenario == "approved")


def test_policy_does_not_combine_partial_approvals(tmp_path):
    from rag_shared.llm_policy import Transfer, load_transfer_policy
    from test_external_llm import SCOPE

    file = write_policy(tmp_path / "policy.json", "openai", "https://api.openai.com", "qa")
    policy = load_transfer_policy(str(file))
    approved = Transfer(("https", "api.openai.com", 443), "openai", "synthetic", SCOPE, ())
    assert policy.allows(approved)
    for changes in ({"fields": SCOPE.fields | {"conflicts"}}, {"grades": ("D", "A")}, {"grades": (None,)},
                    {"pack": "ecommerce"}, {"purpose": "evaluation"}):
        assert not policy.allows(dataclasses.replace(approved, scope=dataclasses.replace(SCOPE, **changes)))
    for provider, endpoint in (("anthropic", approved.origin), ("openai", ("https", "api.openai.com", 8443))):
        assert not policy.allows(dataclasses.replace(approved, provider=provider, origin=endpoint))
    obj = json.loads(file.read_text())
    obj["rules"].append(obj["rules"][0] | {"grades": ["C"], "fields": ["conflicts"]})
    file.write_text(json.dumps(obj))
    split = dataclasses.replace(SCOPE, grades=("D", "C"), fields=SCOPE.fields | {"conflicts"})
    assert not load_transfer_policy(str(file)).allows(dataclasses.replace(approved, scope=split))


def test_transfer_policy_accepts_qa_rewrite_and_history_while_keeping_legacy_compat(tmp_path):
    from rag_shared.llm_policy import InputScope, REWRITE_FIELDS, Transfer, load_transfer_policy

    legacy = write_policy(tmp_path / "legacy.json", "openai", "https://api.openai.com", "qa")
    legacy_policy = load_transfer_policy(str(legacy))
    rewrite_scope = InputScope("qa_rewrite", "t-rw", "it_service", ("B",), REWRITE_FIELDS)
    assert not legacy_policy.allows(Transfer(("https", "api.openai.com", 443), "openai", "gpt-5", rewrite_scope, ()))

    multiturn = tmp_path / "mt.json"
    multiturn.write_text(json.dumps({"rules": [
        {
            "provider": "openai",
            "origin": "https://api.openai.com",
            "purposes": ["qa", "qa_rewrite"],
            "packs": ["it_service"],
            "grades": ["B", "C", "D"],
            "fields": ["question", "evidence", "titles", "departments", "history"],
        },
    ]}), encoding="utf-8")
    mt_policy = load_transfer_policy(str(multiturn))
    assert mt_policy.status == "loaded"
    assert mt_policy.allows(Transfer(("https", "api.openai.com", 443), "openai", "gpt-5", rewrite_scope, ()))
    qa_hist_scope = InputScope("qa", "t-qa", "it_service", ("D",),
                               frozenset({"question", "evidence", "titles", "departments", "history"}))
    assert mt_policy.allows(Transfer(("https", "api.openai.com", 443), "openai", "gpt-5", qa_hist_scope, ()))
