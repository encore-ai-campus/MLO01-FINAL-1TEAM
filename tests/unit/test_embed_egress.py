"""온라인 질의 임베딩의 원격 전송 경계(`PolicyCheckedEmbedder` · 시작할 때의 확인) 단위 시험."""
import asyncio
from datetime import datetime
import json
import logging

import pytest

from fakes import TUNING
from readers import default_reader
from rag_api import main
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.ports import EmbedEgress
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.shared.config import Config
from rag_api.shared.embed_egress import EmbeddingTransferBlocked, PolicyCheckedEmbedder, widest
from rag_shared.env_config import origin
from rag_shared.llm_policy import REWRITE_FIELDS, load_transfer_policy
from rag_shared.embed_check import load_reference
from rag_shared.policy.protection import Gate
from rag_shared.tokenize import tokenize_ko
from test_app import startup_runner
from test_engine import D1, Embedder, FakePorts, row, use_dictionary


HR = AuthContext(principal_type="user", status="ACTIVE", dept_code="HR", role="EMPLOYEE", active_pack="it_service",
                 snapshot_at=datetime(2026, 12, 10))


def _write_embed_policy(path, origin_url: str, *, packs=("it_service",), purposes=("embedding",),
                        grades=("D",), fields=("question",)):
    rule = {
        "provider": "compatible",
        "origin": origin_url,
        "purposes": list(purposes),
        "packs": list(packs),
        "grades": list(grades),
        "fields": list(fields),
    }
    path.write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    return path


EMBED_URL = "https://embed.example.test/v1"
REMOTE = Config(database_url="x", embed_base_url=EMBED_URL)
QUESTION_SCOPE = (("D",), frozenset({"question"}))
HISTORY_SCOPE = (("B",), REWRITE_FIELDS)
PREV_MARK = "출장비정산이전질문"
QUESTION = "그럼 예외는?"
MIXED = f"{PREV_MARK} 기한 {QUESTION}"


def embed_rule(purposes=("embedding",), grades=("D",), fields=("question",)):
    return {"provider": "compatible", "origin": "https://embed.example.test", "purposes": list(purposes),
            "packs": ["it_service"], "grades": list(grades), "fields": list(fields)}


def embed_policy_spy(tmp_path, *rules):
    """정책 파일 승인 + 확인에 넘어간 (등급, 필드, 글) 기록."""
    path = tmp_path / "embed_policy.json"
    path.write_text(json.dumps({"rules": list(rules)}), encoding="utf-8")
    policy = load_transfer_policy(str(path))
    assert policy.status == "loaded"
    approve, checks = policy.approval(), []

    def spy(transfer) -> bool:
        checks.append((transfer.scope.grades, transfer.scope.fields, transfer.messages[0][1]))
        return approve(transfer)
    return spy, checks


def remote_embedder(approve, cfg=REMOTE):
    """`PolicyCheckedEmbedder` 뒤 기록용 임베더(네트워크 없음). 닿은 글은 embedded."""
    embedded = []

    class RecordingEmbedder:
        def embed_query(self, text: str) -> list[float]:
            embedded.append(text)
            return [1.0] * 4
    return PolicyCheckedEmbedder(RecordingEmbedder(), cfg, approve=approve), embedded


def test_origin_uses_env_name_and_embed_is_local_distinguishes_loopback():
    with pytest.raises(ValueError, match="^EMBED_BASE_URL must be"):
        origin("https://u:p@embed.example.test/v1", env_name="EMBED_BASE_URL")
    with pytest.raises(ValueError, match="^LLM_BASE_URL must be"):
        origin("ftp://bad.example.test")

    for local_url in ("http://localhost:11434/v1", "http://127.0.0.1:11434/v1", "http://[::1]:11434/v1"):
        assert Config(database_url="x", embed_base_url=local_url).embed_is_local is True
    assert Config(database_url="x", embed_base_url="https://embed.example.test/v1").embed_is_local is False

    # P3-4 fail-fast: VECTOR_CHANNEL_ENABLED=true 이면 잘못된 EMBED_BASE_URL 을 __post_init__ 에서 즉시 거부
    for bad_url in ("https://u:p@embed.example.test/v1", "https://embed.example.test/v1?token=secret", "ftp://bad.test"):
        with pytest.raises(ValueError, match="^EMBED_BASE_URL must be"):
            Config(database_url="x", vector_channel_enabled=True, embed_base_url=bad_url)
        assert Config(database_url="x", vector_channel_enabled=False, embed_base_url=bad_url).embed_base_url == bad_url


def test_policy_checked_embedder_bypasses_for_loopback_and_enforces_for_remote(tmp_path):
    calls = []

    class RecordingEmbedder:
        def embed_query(self, text: str) -> list[float]:
            calls.append(text)
            return [1.0, 0.0]

    # 1. 로컬(루프백)은 승인 콜백 없이 통과
    local_cfg = Config(database_url="x", embed_base_url="http://127.0.0.1:11434/v1")
    local = PolicyCheckedEmbedder(RecordingEmbedder(), local_cfg, approve=None)
    assert local.embed_query("연차", pack="it_service") == [1.0, 0.0]
    assert calls == ["연차"]

    # 2. 비-루프백 원격은 미승인(unconfigured) 시 차단
    calls.clear()
    remote_cfg = Config(database_url="x", embed_base_url="https://embed.example.test/v1")
    blocked = PolicyCheckedEmbedder(RecordingEmbedder(), remote_cfg, approve=None)
    with pytest.raises(EmbeddingTransferBlocked):
        blocked.embed_query("연차", pack="it_service")
    assert calls == []

    # 3. 잘못된 정책 파일(invalid)도 차단
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{broken", encoding="utf-8")
    bad_policy = load_transfer_policy(str(bad_file))
    assert bad_policy.status == "invalid"
    with pytest.raises(EmbeddingTransferBlocked):
        PolicyCheckedEmbedder(RecordingEmbedder(), remote_cfg, approve=bad_policy.approval()).embed_query(
            "연차", pack="it_service"
        )

    # 4. 로드된 정책: 일치하는 (origin, embedding, pack, D, question) 은 허용, 다른 팩은 차단
    ok_file = _write_embed_policy(tmp_path / "ok.json", "https://embed.example.test")
    ok_policy = load_transfer_policy(str(ok_file))
    assert ok_policy.status == "loaded"
    checked = PolicyCheckedEmbedder(RecordingEmbedder(), remote_cfg, approve=ok_policy.approval())
    assert checked.embed_query("연차", egress=EmbedEgress(pack="it_service", trace_id="tr-1")) == [1.0, 0.0]
    assert calls == ["연차"]
    with pytest.raises(EmbeddingTransferBlocked):
        checked.embed_query("연차", pack="ecommerce")
    with pytest.raises(EmbeddingTransferBlocked):
        checked.embed_query("연차", pack=None)


def test_engine_falls_back_to_keyword_when_remote_embedder_blocked():
    use_dictionary((), "v1.0:0")
    called = []

    class RecordingEmbedder:
        def embed_query(self, text: str) -> list[float]:
            called.append(text)
            return [1.0] * 4

    remote_cfg = Config(database_url="x", embed_base_url="https://embed.example.test/v1")
    checked = PolicyCheckedEmbedder(RecordingEmbedder(), remote_cfg, approve=None)
    ports = FakePorts(keyword_rows=[row("A", doc_id="D1", bm25=2.0)], vector_rows=[row("B", doc_id="D2", distance=0.1)])
    eng = ports.engine(embedder=checked, config=remote_cfg)
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))
    assert called == []
    assert [c.chunk_id for c in res.chunks] == ["A"]
    assert res.status.is_fallback is True and res.status.reason_codes == ("EMBEDDING_UNAVAILABLE",)


def test_engine_passes_active_pack_to_both_main_and_law_remote_embeddings(tmp_path):
    use_dictionary((), "v1.0:0")
    embedded: list[str] = []
    transfers: list[tuple[str, str, tuple[str | None, ...], frozenset[str], str]] = []

    class RecordingEmbedder:
        def embed_query(self, text: str) -> list[float]:
            embedded.append(text)
            return [1.0] * 4

    remote_cfg = Config(database_url="x", embed_base_url="https://embed.example.test/v1")
    policy_path = _write_embed_policy(tmp_path / "embed_ok.json", "https://embed.example.test", packs=("it_service",))
    policy = load_transfer_policy(str(policy_path))
    assert policy.status == "loaded"

    def spy_approve(transfer) -> bool:
        transfers.append((transfer.scope.purpose, transfer.scope.pack, transfer.scope.grades,
                          transfer.scope.fields, transfer.messages[0][1]))
        return True

    checked = PolicyCheckedEmbedder(RecordingEmbedder(), remote_cfg, approve=policy.approval(spy_approve))
    ports = FakePorts(keyword_rows=[row("A", doc_id="D1", bm25=2.0)], vector_rows=[row("B", doc_id="D2", distance=0.1)])
    eng = ports.engine(embedder=checked, config=remote_cfg)
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결 정산", law_min=0.21, law_text="원본 법령 질문", gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))

    assert res.status.is_fallback is False and res.status.reason_codes == ()
    assert set(embedded) == {"지결 정산", "원본 법령 질문"}
    assert len(transfers) == 2
    assert {t[4] for t in transfers} == {"지결 정산", "원본 법령 질문"}
    assert all(purpose == "embedding" and pack == "it_service" and grades == ("D",) and fields == frozenset({"question"})
               for purpose, pack, grades, fields, _ in transfers)


def test_lifespan_skips_warmup_and_warns_for_unapproved_remote_embedding(monkeypatch, caplog, tmp_path):
    warmed = []

    class SpyEmbedder:
        def __init__(self, base_url, model, timeout_s, api_key):
            self.base_url = base_url

        def embed_query(self, text: str):
            warmed.append((self.base_url, text))
            return [0.0] * 4

    monkeypatch.setattr(main, "OpenAIEmbeddingClient", SpyEmbedder)
    run = startup_runner(monkeypatch, main.create_app)

    # 원격 임베딩 미승인: 미리 부르기 0건 + startup.embed_egress 경고 1건
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        app = run(VECTOR_CHANNEL_ENABLED="true", EMBED_BASE_URL="https://embed.example.test/v1")
    assert warmed == []
    assert any(getattr(r, "event", None) == "startup.embed_egress" and getattr(r, "code", None) == "unconfigured"
               for r in caplog.records)
    assert isinstance(app.state.engine.embedder, PolicyCheckedEmbedder)

    # 팩 전환 시에도 on_pack_change 가 _warn_embed_egress 를 실행
    caplog.clear()
    policy_path = _write_embed_policy(tmp_path / "p.json", "https://embed.example.test", packs=("it_service",))
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        app2 = run(VECTOR_CHANNEL_ENABLED="true", EMBED_BASE_URL="https://embed.example.test/v1",
                   LLM_TRANSFER_POLICY_FILE=str(policy_path))
    assert warmed and {text for _, text in warmed} <= set(load_reference().texts)  # 정책이 승인하면 모델을 확인하는 고정 글만 나감
    assert not any(getattr(r, "event", None) == "startup.embed_egress" for r in caplog.records)
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        app2.state.on_pack_change("ecommerce")
    assert any(getattr(r, "event", None) == "startup.embed_egress" and getattr(r, "code", None) == "loaded"
               for r in caplog.records)


# --- 앞 대화가 섞인 글(question_text)의 원격 임베딩 범위 ------------------------------------------------

def test_question_only_policy_sends_only_this_question_after_history_check(tmp_path):
    spy, checks = embed_policy_spy(tmp_path, embed_rule())
    checked, embedded = remote_embedder(spy)
    assert checked.embed_query(MIXED, egress=EmbedEgress(pack="it_service", question_text=QUESTION)) == [1.0] * 4
    assert embedded == [QUESTION]
    assert checks == [(*HISTORY_SCOPE, MIXED), (*QUESTION_SCOPE, QUESTION)]


@pytest.mark.parametrize("rules, sent", [
    ([embed_rule(grades=("B", "D"), fields=("question", "history"))], MIXED),
    ([embed_rule(), embed_rule(grades=("B",), fields=("question", "history"))], MIXED),
    ([embed_rule(fields=("question", "history"))], QUESTION),  # history 는 있지만 B 없음
    ([embed_rule(), embed_rule(purposes=("qa_rewrite",), grades=("B",), fields=("question", "history"))], QUESTION),
])
def test_history_policy_shapes_decide_mixed_or_question_only(tmp_path, rules, sent):
    spy, checks = embed_policy_spy(tmp_path, *rules)
    checked, embedded = remote_embedder(spy)
    checked.embed_query(MIXED, egress=EmbedEgress(pack="it_service", question_text=QUESTION))
    assert embedded == [sent]
    assert checks[0] == (*HISTORY_SCOPE, MIXED)
    assert len(checks) == (1 if sent == MIXED else 2)


def test_unapproved_or_approval_error_blocks_without_second_check(tmp_path):
    spy, checks = embed_policy_spy(tmp_path, embed_rule())
    checked, embedded = remote_embedder(spy)
    with pytest.raises(EmbeddingTransferBlocked, match="embed_egress_not_approved"):
        checked.embed_query(MIXED, egress=EmbedEgress(pack="ecommerce", question_text=QUESTION))  # 정책에 없는 팩: 두 확인 모두 거절
    assert len(checks) == 2 and embedded == []

    unconfigured, embedded = remote_embedder(None)
    with pytest.raises(EmbeddingTransferBlocked, match="embed_egress_not_approved"):
        unconfigured.embed_query(MIXED, egress=EmbedEgress(pack="it_service", question_text=QUESTION))
    assert embedded == []

    calls = []

    def boom(transfer):
        calls.append(transfer.scope.grades)
        raise RuntimeError("policy backend down")
    raising, embedded = remote_embedder(boom)
    with pytest.raises(EmbeddingTransferBlocked, match="embed_egress_approval_error"):
        raising.embed_query(MIXED, egress=EmbedEgress(pack="it_service", question_text=QUESTION))
    assert calls == [("B",)] and embedded == []


@pytest.mark.parametrize("rules, pack, question, noted", [
    ([embed_rule(grades=("B", "D"), fields=("question", "history"))], "it_service", QUESTION, "history"),
    ([embed_rule()], "it_service", QUESTION, "question"),
    ([embed_rule(grades=("B", "D"), fields=("question", "history"))], "it_service", None, "question"),  # 이력이 섞이지 않은 글
    ([embed_rule()], "ecommerce", QUESTION, "blocked"),
    ([embed_rule()], None, None, "blocked"),
])
def test_what_leaves_is_noted_before_it_is_sent(tmp_path, rules, pack, question, noted):
    """답변 기록에 적는 말. 보내기 앞에 알리므로 임베딩 서버가 답하지 않아도 나간 것으로 남음."""
    spy, _ = embed_policy_spy(tmp_path, *rules)
    checked, embedded = remote_embedder(spy)
    seen = []

    def note(what):
        assert embedded == []
        seen.append(what)
    try:
        checked.embed_query(MIXED, egress=EmbedEgress(pack=pack, question_text=question, note=note))
    except EmbeddingTransferBlocked:
        assert noted == "blocked"
    assert seen == [noted] and bool(embedded) == (noted != "blocked")


def test_an_approval_that_fails_counts_as_blocked():
    def boom(transfer):
        raise RuntimeError("policy backend down")
    seen = []
    with pytest.raises(EmbeddingTransferBlocked):
        remote_embedder(boom)[0].embed_query(MIXED, egress=EmbedEgress(pack="it_service", note=seen.append))
    assert seen == ["blocked"]


def test_the_widest_of_several_searches_is_recorded():
    order = ["none", "blocked", "question", "history"]
    for n, what in enumerate(order):
        assert widest(order[:n + 1]) == widest(reversed(order[:n + 1])) == what
    assert widest([]) == "none"


def test_loopback_embeds_mixed_text_without_approval(tmp_path):
    spy, checks = embed_policy_spy(tmp_path, embed_rule())
    local, embedded = remote_embedder(spy, Config(database_url="x", embed_base_url="http://127.0.0.1:11434/v1"))
    local.embed_query(MIXED, egress=EmbedEgress(pack="it_service", question_text=QUESTION, note=pytest.fail))  # 밖으로 나간 것이 아님
    assert embedded == [MIXED] and checks == []


def test_engine_embeds_this_question_while_keywords_use_mixed_text(tmp_path):
    use_dictionary((), "v1.0:0")
    spy, _ = embed_policy_spy(tmp_path, embed_rule())
    checked, embedded = remote_embedder(spy)
    ports = FakePorts(keyword_rows=[row("A", doc_id="D1", bm25=2.0)], vector_rows=[row("B", doc_id="D2", distance=0.1)])
    res = asyncio.run(ports.engine(embedder=checked, config=REMOTE).retrieve(
        RetrievalQuery(MIXED, question_text=QUESTION, gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))
    assert embedded == [QUESTION] and res.trace.embedding == ["question"]
    assert ports.calls["keyword"][1][0] == " ".join(tokenize_ko(MIXED))
    assert res.status.is_fallback is False and res.status.reason_codes == ()
    assert {c.chunk_id for c in res.chunks} == {"A", "B"}

    # embed_query(self, text) 만 가진 임베더(평가 스크립트 · 시험용)는 글만 받고 벡터 채널을 그대로 씀
    plain = Embedder()
    ports = FakePorts(keyword_rows=[row("A", doc_id="D1", bm25=2.0)], vector_rows=[row("B", doc_id="D2", distance=0.1)])
    res = asyncio.run(ports.engine(embedder=plain).retrieve(RetrievalQuery(MIXED, question_text=QUESTION, gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))
    assert plain.texts == [MIXED]
    assert res.status.is_fallback is False and "vector" in ports.calls
