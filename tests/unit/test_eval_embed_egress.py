"""평가 스크립트가 사외 임베딩 서버를 부를 때도 앱과 같은 전송 승인을 지나는지."""
import asyncio
import json
from datetime import date

import eval_retrieval
import pytest
from test_embed_egress import EMBED_URL, MIXED, QUESTION, embed_rule
from test_eval_compare import folder  # noqa: F401 (평가 한 벌의 자료)

import eval_qa
from rag_api.knowledge_engine.ports import EmbedEgress
from rag_api.shared.config import Config
from rag_shared.embed_check import load_reference

TODAY = date(2026, 12, 26)
REFERENCE = load_reference()


class Server:
    """임베딩 서버. 기준 글에는 기준 벡터로 답하고 받은 글을 적음."""

    def __init__(self):
        self.texts = []

    def embed_query(self, text):
        self.texts.append(text)
        return list(dict(zip(REFERENCE.texts, REFERENCE.vectors)).get(text, [1.0] + [0.0] * 1023))

    @property
    def questions(self):
        return [text for text in self.texts if text not in REFERENCE.texts]


@pytest.fixture
def server(monkeypatch):
    made = Server()
    for module in (eval_retrieval, eval_qa):
        monkeypatch.setattr(module, "embedding_client", lambda *args: made)
    return made


def policy(tmp_path, *rules) -> str:
    (tmp_path / "policy.json").write_text(json.dumps({"rules": list(rules)}), encoding="utf-8")
    return str(tmp_path / "policy.json")


def config(url=EMBED_URL, file="") -> Config:
    return Config(database_url="x", embed_base_url=url, llm_transfer_policy_file=file)


@pytest.mark.parametrize("url, rules, packs, passes", [
    (EMBED_URL, None, {"it_service"}, False),  # 정책 파일 없음
    (EMBED_URL, [embed_rule(purposes=("evaluation",))], {"it_service"}, False),  # 답변 평가의 승인은 임베딩의 승인이 아님
    (EMBED_URL, [embed_rule()], {"it_service"}, True),
    (EMBED_URL, [embed_rule()], {"it_service", "ecommerce"}, False),  # 재는 팩 하나라도 빠지면
    ("http://127.0.0.1:11535/v1", None, {"it_service", "ecommerce"}, True),
])
def test_the_check_before_measuring_needs_the_approval_of_every_pack(tmp_path, server, url, rules, packs, passes):
    cfg = config(url, policy(tmp_path, *rules) if rules else "")
    if passes:
        eval_retrieval.check_embedding_model(cfg, packs)
        assert server.texts == list(REFERENCE.texts) * len(packs)
    else:
        with pytest.raises(SystemExit, match="LLM_TRANSFER_POLICY_FILE"):
            eval_retrieval.check_embedding_model(cfg, packs)


def test_saved_vectors_belong_to_the_text_that_was_sent(tmp_path, server):
    """이력을 뺀 질문의 벡터를 섞인 글의 것으로 저장하면, 뒤에 이력까지 승인해도 옛 벡터로 재게 됨."""
    cached = eval_retrieval.CachedEmbedder(tmp_path / "embed.json", "m", server)
    asked = EmbedEgress(pack="it_service", question_text=QUESTION)
    eval_retrieval.approved(config(file=policy(tmp_path, embed_rule())), cached).embed_query(MIXED, egress=asked)
    eval_retrieval.approved(config(file=policy(tmp_path, embed_rule(grades=("B", "D"), fields=("question", "history")))), cached).embed_query(MIXED, egress=asked)
    assert server.texts == [QUESTION, MIXED]


@pytest.mark.parametrize("script", ["retrieval", "qa"])
def test_no_question_leaves_without_approval(tmp_path, monkeypatch, server, folder, script):  # noqa: F811
    def measure():
        cache = tmp_path / "cache" / "embed.json"
        if script == "retrieval":
            return eval_retrieval.main(tmp_path / "r.json", embed_cache=cache, today=TODAY)
        return eval_qa.main(tmp_path / "work.jsonl", tmp_path / "qa.json", folder / "off.retrieval.json", expansion="off", embed_cache=cache, today=TODAY, follow_up=False)
    monkeypatch.setenv("EMBED_BASE_URL", EMBED_URL)
    with pytest.raises(SystemExit, match="LLM_TRANSFER_POLICY_FILE"):
        asyncio.run(measure())
    assert server.texts == []
    monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", policy(tmp_path, embed_rule()))
    asyncio.run(measure())
    assert bool(server.questions) == (script == "retrieval")  # 답변 평가의 엔진은 가짜라 질문을 보내지 않음
