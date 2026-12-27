"""임베딩 서버가 약속한 모델인지 시작할 때 확인(12차 S-3 `revision 5b0494e8`): 저장하는 쪽은 멈추고, 서버는 뜨되 벡터 채널만 닫음."""
import asyncio
import json
import logging
import math
from datetime import date

import openai
import pytest
from fakes import embed_reference, tiny_tokenizer_path, tiny_tokenizer_sha256, TUNING
from readers import default_reader
from test_app import startup  # noqa: F401  (고정물)
from test_engine import HR, FakePorts, use_dictionary

from rag_api import main
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.shared.embed_egress import ClosedEmbedder, EmbeddingTransferBlocked
from rag_pipeline import embedding_slots, pack_store
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.pack_database import InstallError
from rag_shared.embed_check import DEFAULT_PATH, EmbeddingModelMismatch, load_reference, lowest_cosine, require_model, same_model_at_start
from rag_shared.embedding import EMBED_DIM
from rag_shared.policy.protection import Gate

REFERENCE = load_reference()


def promised(text: str) -> list[float]:
    """기준 글에는 기준 벡터를 내는 서버."""
    return list(dict(zip(REFERENCE.texts, REFERENCE.vectors)).get(text, REFERENCE.vectors[0]))


def turned(cosine: float):
    """기준 벡터에서 그만큼 돌아간 벡터를 내는 서버(바탕 모델이나 다른 판)."""
    def embed(text):
        vector = promised(text)
        i, j = sorted(range(EMBED_DIM), key=lambda n: abs(vector[n]))[-2:]
        other = [0.0] * EMBED_DIM
        size = math.hypot(vector[i], vector[j])
        other[i], other[j] = -vector[j] / size, vector[i] / size  # 기준 벡터와 직각
        return [cosine * a + math.sqrt(1 - cosine * cosine) * b for a, b in zip(vector, other)]
    return embed


def test_the_packaged_reference_is_two_unit_vectors_of_the_promised_model():
    raw = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))
    assert (raw["model"], raw["revision"]) == ("nlpai-lab/KURE-v3", "5b0494e801cd5cc21234012df1b83cfdb42b2065")
    assert len(REFERENCE.texts) == 2 and all(len(v) == EMBED_DIM and math.isclose(math.hypot(*v), 1, abs_tol=1e-3) for v in REFERENCE.vectors)


@pytest.mark.parametrize("cosine, passes", [(1.0, True), (0.9999, True), (0.983, True), (0.956, False), (0.924, False), (0.0, False)])
def test_quantized_weights_pass_and_the_base_model_does_not(cosine, passes):
    assert math.isclose(lowest_cosine(turned(cosine), REFERENCE), cosine, abs_tol=1e-4)
    if passes:
        server = client(turned(cosine))()
        assert require_model(server).embed_passages(["글"])
    else:
        with pytest.raises(EmbeddingModelMismatch, match="기준과 다릅니다"):
            require_model(client(turned(cosine))())


def down(text):
    raise openai.APIConnectionError(request=None)


def test_no_answer_is_not_judged_and_a_wrong_shape_is_another_model(caplog):
    def small(text):
        raise ValueError("임베딩 차원 768 < 1024")
    assert same_model_at_start(down, REFERENCE) is None
    assert {(r.event, r.code) for r in caplog.records} == {("startup.embed_unchecked", "APIConnectionError")}
    assert lowest_cosine(small, REFERENCE) == -1.0


@pytest.mark.parametrize("text", ["", "{}", '{"items": []}', '{"items": [{"text": "a"}]}', '{"items": [{"text": "a", "vector": []}]}',
                                  '{"items": [{"text": "a", "vector": [0, 0]}]}', '{"items": [{"text": "a", "vector": [NaN]}]}'])
def test_a_broken_reference_file_stops_the_start(tmp_path, text):
    (tmp_path / "secret-name.json").write_text(text)
    for path in (tmp_path / "secret-name.json", tmp_path / "missing.json"):
        with pytest.raises(ValueError, match="EMBED_REFERENCE_PATH") as e:
            load_reference(path)
        assert "secret-name" not in str(e.value) and "missing" not in str(e.value)


class Client:
    embed = staticmethod(promised)

    def __init__(self, *args, **kwargs):
        pass

    def embed_query(self, text):
        return self.embed(text)

    def embed_mixed(self, texts, queries=()):
        return [self.embed(text) for text in (*texts, *queries)]


def test_the_packaged_reference_does_not_change():
    """저장된 벡터가 어느 모델의 것인지를 이 지문으로 견줌(`swap_gate`). 글이나 값이 바뀐 릴리스가 나가면, 모델을 바꾼 적이 있는 회사의
    워커 · 법령 동기화 · 팩 설치 · 벡터 검색이 모두 멈추고 풀 길이 없음. 기본 모델을 바꾸려면 새 파일을 더하고 이 파일은 둘 것."""
    assert REFERENCE.digest == "59f7cf7d40e0a66e4913db9181bb39bb06aa58c8d743595bc4265365d2cdb795"


def test_every_batch_is_judged_in_the_same_request(caplog):
    """시작할 때 답이 없던 서버도, 떠 있는 동안 바뀐 서버도 그 묶음의 답으로 앎. 답이 없으면 그 예외 그대로(다시 시도), 다른 모델이면 아무것도 내지 않음."""
    server = client(down)()
    checked = require_model(server)
    with pytest.raises(openai.APIConnectionError):
        checked.embed_passages(["글"])
    server.embed = turned(0.92)
    with pytest.raises(EmbeddingModelMismatch):
        checked.embed_passages(["글"])
    asked = []
    server.embed = lambda text: asked.append(text) or promised(text)
    assert len(checked.embed_passages(["글"])) == 1 and checked.embed_passages(["둘"])
    assert asked == ["글", *REFERENCE.texts, "둘", *REFERENCE.texts]
    server.embed = turned(0.92)
    with pytest.raises(EmbeddingModelMismatch):
        checked.embed_passages(["셋"])
    assert checked.embed_passages([]) == []
    assert events(caplog) == [(logging.WARNING, "startup.embed_unchecked"), *[(logging.ERROR, "startup.embed_mismatch")] * 2]


def client(embed):
    return type("Client", (Client,), {"embed": staticmethod(embed)})


def test_worker_and_installers_stop_on_another_model(monkeypatch, tmp_path):
    cfg = PipeConfig("postgresql://unused", "raw", embed_tokenizer_path=tiny_tokenizer_path(), embed_tokenizer_sha256=tiny_tokenizer_sha256())
    monkeypatch.setenv("RAG_PACK_EMBED_BASE_URL", "http://embed.invalid/v1")
    for embed, error in ((promised, None), (turned(0.92), "기준과 다릅니다")):
        monkeypatch.setattr(embedding_slots, "OpenAIEmbeddingClient", client(embed))
        monkeypatch.setattr(pack_store, "OpenAIEmbeddingClient", client(embed))
        if error is None:
            assert embedding_slots.load_embedder(cfg)[1] and pack_store._embedding_from_env(None)
            continue
        with pytest.raises(EmbeddingModelMismatch, match=error):
            embedding_slots.load_embedder(cfg)
        with pytest.raises(InstallError, match=error):
            pack_store._embedding_from_env(None)
    # 모델을 바꾼 회사: 자기 기준 파일이면 같은 서버가 통과
    own = embed_reference(turned(0.92), tmp_path)
    monkeypatch.setenv("RAG_PACK_EMBED_REFERENCE_PATH", own)
    assert pack_store._embedding_from_env(None)
    assert embedding_slots.load_embedder(PipeConfig("postgresql://unused", "raw", embed_tokenizer_path=tiny_tokenizer_path(),
                                                    embed_tokenizer_sha256=tiny_tokenizer_sha256(), embed_reference_path=own))


def events(caplog):
    return [(r.levelno, r.event) for r in caplog.records if getattr(r, "event", "").startswith("startup.embed")]


def test_the_server_starts_and_only_closes_the_vector_channel(startup, monkeypatch, caplog):  # noqa: F811
    for embed, closed in ((promised, False), (turned(0.92), True)):
        caplog.clear()
        monkeypatch.setattr(main, "OpenAIEmbeddingClient", client(embed))
        app = startup(VECTOR_CHANNEL_ENABLED="true")
        assert isinstance(app.state.engine.embedder, ClosedEmbedder) is closed
        assert events(caplog) == ([(logging.ERROR, "startup.embed_mismatch")] if closed else [])
    line, = [r for r in caplog.records if getattr(r, "event", "") == "startup.embed_mismatch"]
    assert "0.9200" in line.getMessage() and not any(t in line.getMessage() for t in REFERENCE.texts)


def test_a_server_that_is_down_or_not_allowed_is_not_judged(startup, monkeypatch, caplog):  # noqa: F811
    asked = []

    def embed(text):
        asked.append(text)
        return turned(0.1)(text)
    monkeypatch.setattr(main, "OpenAIEmbeddingClient", client(embed))
    app = startup(VECTOR_CHANNEL_ENABLED="true", EMBED_BASE_URL="https://embed.example.com/v1")  # 전송 정책이 막음: 아무것도 보내지 않음
    assert asked == [] and not isinstance(app.state.engine.embedder, ClosedEmbedder)
    assert events(caplog)[0] == (logging.WARNING, "startup.embed_unchecked") and [r.code for r in caplog.records if getattr(r, "event", "") == "startup.embed_unchecked"] == [EmbeddingTransferBlocked.__name__]
    startup(VECTOR_CHANNEL_ENABLED="false")  # 벡터 채널을 끈 설치는 임베딩을 부르지 않음
    assert asked == []


def test_the_closed_channel_answers_by_keywords():
    use_dictionary([], "f")
    engine = FakePorts().engine()
    engine.embedder, engine._embedder_accepts_pack = ClosedEmbedder(), False
    found = asyncio.run(engine.retrieve(RetrievalQuery("정산", gate=Gate.READ, tuning=TUNING), default_reader(HR), today=date(2026, 12, 1)))
    assert found.status.is_fallback and list(found.status.reason_codes) == ["EMBEDDING_UNAVAILABLE"]
