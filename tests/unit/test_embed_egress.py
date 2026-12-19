"""온라인 질의 임베딩의 원격 전송 경계(`PolicyCheckedEmbedder` · `_warm_up` 로컬 제한) 단위 시험."""
import asyncio
from datetime import datetime
import json
import logging

import pytest

from rag_api import main
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.shared.config import Config
from rag_api.shared.embed_egress import EmbeddingTransferBlocked, PolicyCheckedEmbedder
from rag_api.shared.llm_options import origin
from rag_api.shared.llm_policy import load_transfer_policy
from test_app import startup_runner
from test_engine import D1, FakePorts, row, use_dictionary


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
    assert checked.embed_query("연차", pack="it_service", trace_id="tr-1") == [1.0, 0.0]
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
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결"), HR, today=D1))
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
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결 정산", with_laws=True, law_text="원본 법령 질문"), HR, today=D1))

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

    # 원격 임베딩 미승인: _warm_up 호출 0건 + startup.embed_egress 경고 1건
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
    assert warmed == []  # 정책이 승인해도 원격 임베딩은 기동 시 무차별 워밍업을 하지 않음
    assert not any(getattr(r, "event", None) == "startup.embed_egress" for r in caplog.records)
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        app2.state.on_pack_change("ecommerce")
    assert any(getattr(r, "event", None) == "startup.embed_egress" and getattr(r, "code", None) == "loaded"
               for r in caplog.records)
