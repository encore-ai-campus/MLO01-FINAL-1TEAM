"""Run the evaluation entry point against the real generation client and synthetic inputs."""
import asyncio
import dataclasses
import json
from contextlib import asynccontextmanager

import httpx
import pytest

import eval_qa
from rag_api.shared.llm import LLMClient
from test_external_llm import config, response
from test_qa import DEPTS, QA_DEPTS, FakeEngine, chunk, result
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

    def capture(cfg):
        return eval_qa.evaluation_config(cfg, data, golden, reference)

    cfg = config("compatible", llm_base_url="https://a.example.test/v1",
                 database_url="postgresql://db_user:db-secret@db.example.test/db?token=db-secret",
                 embed_base_url="https://embed_user:embed-secret@embed.example.test/v1?token=embed-secret",
                 embed_api_key="embed-secret")
    current = capture(cfg)
    assert all(s not in json.dumps(current) for s in ("db-secret", "embed-secret", "synthetic-provider-key"))
    for change in ({"llm_base_url": "https://b.example.test/v1"},
                   {"llm_base_url": "https://a.example.test/other"},
                   {"llm_top_p": .8}, {"llm_model": "other-model"}, {"qa_evidence_chunks": 4},
                   {"llm_provider": "openai", "llm_base_url": "", "llm_model": "gpt-4.1-mini"}):
        assert capture(dataclasses.replace(cfg, **change)) != current
    assert capture(dataclasses.replace(cfg, llm_api_key="other-secret")) == current
    assert {"prompt_sha", "schema_sha", "golden_sha", "stage1_sha", "data_sha", "request_options"} <= current.keys()
    packed.write_text("[1]")
    assert capture(cfg)["data_sha"] != current["data_sha"]


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("allow", [False, True])
def test_eval_entrypoint_uses_shared_egress_and_resume(provider, allow, tmp_path, monkeypatch):
    load_dictionary([], "v1.0")
    monkeypatch.setattr(eval_qa.service.term_stats, "_current", eval_qa.service.term_stats.TermStats(100, {}))
    d, golden, reference, work, output = (tmp_path / x for x in ("data", "gold.json", "ref.json", "work.jsonl", "out.json"))
    d.mkdir()
    (d / "documents.yaml").write_text(json.dumps([{"doc_id": "A", "title": "합성 문서",
        "version_status": "active", "version_tag": "v1.0", "allowed_depts": ["ALL_EMP"], "knowledge_pack": "it_service"}]))
    question, answer = "정산 방법에 관한 합성 질문", "기록하지 않을 합성 답변"
    golden.write_text(json.dumps({"cases": [{"id": "Q", "query": question, "mode": "qa", "category": "test",
        "actor_dept": "FIN", "expected_doc_ids": ["A"], "expected_behavior": "answer_with_citation"}]}))
    reference.write_text(json.dumps({"rows": [{"id": "Q", "insufficient": False}]}))
    for key, value in {"RAG_DATA_DIR": str(d), "RAG_GOLDEN_QA": str(golden), "DATABASE_URL": "postgresql://fake@127.0.0.1:1/unit",
                       "LLM_PROVIDER": provider, "LLM_MODEL": config(provider).llm_model, "LLM_API_KEY": "synthetic-key"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            pass

    evidence = chunk("A")
    evidence.lexemes = tokenize_ko(question)

    evidence.doc = dataclasses.replace(evidence.doc, security_level="D")
    seen, approval_scopes = [], []

    async def open_engine(cfg):
        return Pool(), FakeEngine(result([evidence]))

    async def load(_conn, _pack):
        return DEPTS, QA_DEPTS

    async def handler(request):
        seen.append(request)
        body = json.dumps({"status": "answered", "answer": [{"text": answer, "citations": [evidence.chunk_id]}]})
        return response(provider, body)

    def approve(transfer):
        approval_scopes.append(transfer.scope)
        return transfer.scope.purpose == "evaluation" and transfer.scope.grades == ("D",)

    monkeypatch.setattr(eval_qa, "open_engine", open_engine)
    monkeypatch.setattr(eval_qa.departments, "load", load)
    monkeypatch.setattr(eval_qa, "LLMClient", lambda cfg, **kw: LLMClient(cfg, transport=httpx.MockTransport(handler), **kw))
    approval = {"llm_approval": approve, "approval_revision": "synthetic-approval-v1"} if allow else {}
    assert asyncio.run(eval_qa.main(work, output, reference, **approval)) == 0
    data = json.loads(output.read_text())
    assert data["summary"]["llm_called"] == int(allow) and data["summary"]["egress_blocked"] == int(not allow)
    assert data["questions"][0]["result"] == ("answered" if allow else "fallback_excerpts")
    assert len(seen) == len(approval_scopes) == int(allow)
    assert all(value not in work.read_text() + output.read_text() for value in (question, answer, "synthetic-key"))
    assert asyncio.run(eval_qa.main(work, output, reference, **approval)) == 0 and len(seen) == int(allow)
    monkeypatch.setenv("LLM_MAX_TOKENS", "200")
    with pytest.raises(SystemExit, match="설정"):
        asyncio.run(eval_qa.main(work, output, reference, **approval))
    assert len(seen) == int(allow)
