import math
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from rag_shared.embedding import EMBED_DIM, OpenAIEmbeddingClient, embed_text


class FakeOpenAI:
    """`client.embeddings.create(...)` 만 흉내 냄. 받은 인자를 남기고 정한 벡터를 돌려줌."""

    def __init__(self, dim=2048):
        self.dim = dim
        self.calls = []
        self.embeddings = self

    def create(self, **kw):
        self.calls.append(kw)
        # i 번째 벡터: 앞 1,024 중 i 자리만 2.0, 뒤는 99. 역순으로 돌려줘 index 로 다시 맞추는지 봄
        data = [SimpleNamespace(index=i, embedding=[2.0 if j == i else 99.0 if j >= EMBED_DIM else 0.0
                                                    for j in range(self.dim)])
                for i in range(len(kw["input"]))]
        return SimpleNamespace(data=data[::-1])


def make(dim=2048):
    fake = FakeOpenAI(dim)
    return OpenAIEmbeddingClient("http://unused", "kure", 0.5, client=fake), fake


def test_query_prefix_once_and_nfc():
    client, fake = make()
    client.embed_query("연차는가?")  # ᄀ+ᅡ 나뉜 자모 → 가
    assert fake.calls == [{"model": "kure", "input": ["query: 연차는가?"], "encoding_format": "float"}]


def test_passages_prefix_once_and_order():
    client, fake = make()
    texts = [embed_text("규정", "ch01", "인사", "제1조", "본문"), embed_text("규정", None, None, "제2조", "둘째")]
    vecs = client.embed_passages(texts)
    assert fake.calls == [{"model": "kure", "input": ["passage: " + t for t in texts], "encoding_format": "float"}]
    assert [v.index(1.0) for v in vecs] == [0, 1]  # 역순 응답을 index 로 맞춤
    assert client.embed_passages([]) == [] and len(fake.calls) == 1


def test_truncate_to_1024_and_unit_length():
    client, _ = make(2048)
    v = client.embed_query("q")
    assert len(v) == EMBED_DIM
    assert math.isclose(math.hypot(*v), 1.0, rel_tol=1e-9)
    assert v[0] == 1.0  # 2.0 → 1.0. 뒤쪽 99 가 섞였으면 작아짐


def test_short_vector_is_error():
    client, _ = make(768)
    with pytest.raises(ValueError):
        client.embed_query("q")


def test_embed_text_format():
    assert embed_text("지출결의 규정", "ch03", "재무·회계", "제2장 정산 > 제6조 (정산 기한)", "본문\n둘째 줄") == \
        "[지출결의 규정 | ch03 재무·회계 | 제2장 정산 > 제6조 (정산 기한)]\n본문\n둘째 줄"
    assert embed_text("t", None, None, "p", "c") == "[t | ch00 공통·미분류 | p]\nc"
    # 빈 문자열은 기본값으로 바꾸지 않음(기준 스크립트는 키가 없을 때만 기본값): 장 ID 와 이름 사이 공백은 그대로
    assert embed_text("t", "", "", "p", "c") == "[t |   | p]\nc" and embed_text("t", "", None, "p", "c") == "[t |  공통·미분류 | p]\nc"


@pytest.mark.parametrize("pos, bad", [(5, float("nan")), (5, float("inf")), (EMBED_DIM + 5, float("-inf"))])
def test_non_finite_is_error(pos, bad):
    client, fake = make()
    create = fake.create

    def poisoned(**kw):
        resp = create(**kw)
        resp.data[0].embedding[pos] = bad
        return resp

    fake.create = poisoned
    with pytest.raises(ValueError):
        client.embed_query("q")


def test_passages_over_the_token_limit_are_logged_not_blocked(kure, caplog):
    fake = FakeOpenAI()
    client = OpenAIEmbeddingClient("http://unused", "kure", 0.5, client=fake, tokenizer=kure, max_tokens=30)
    texts = [embed_text("규정", None, None, "제1조", "짧음"), embed_text("규정", None, None, "제2조", "나" * 50)]
    assert len(client.embed_passages(texts)) == 2  # 넘어도 보냄(서버가 자르지 않게 쪼개기가 막는 것, 3.4)
    assert [r.getMessage() for r in caplog.records] == ["임베딩 입력이 30 토큰을 넘는 조각 1개"]  # 24 토큰짜리는 안 셈


def test_verified_tokenizer_checks_the_file_hash_and_hides_path_and_content(tmp_path):
    import hashlib

    from fakes import tiny_tokenizer_path
    from rag_shared.embed_tokens import load_verified_tokenizer
    path = tiny_tokenizer_path()
    good = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    tok = load_verified_tokenizer(path, good)
    assert tok.encode("a b").ids == [0, 0] and load_verified_tokenizer(path, f" {good.upper()} ") is not None  # 대소문자·공백 무시
    with pytest.raises(ValueError) as e:
        load_verified_tokenizer(path, "ab" * 32)
    assert str(e.value) == f"EMBED_TOKENIZER_SHA256: 토크나이저 파일의 SHA-256 이 기대값과 다릅니다 (기대 abababab…, 실제 {good[:8]}…)"  # 앞 8자만
    assert path not in str(e.value) and good not in str(e.value)


SECRET = "비밀내용-9876"


def _read_fails(d, monkeypatch):
    """파일은 있는데 읽기가 OSError(권한 없음). CI 가 루트로 돌 수 있어 파일 권한 대신 `read_bytes` 를 바꿔 끼움(예외 글에 경로가 듦)."""
    path = _write(d / "읽기실패.json", b"x")

    def boom(self):
        raise PermissionError(13, "Permission denied", str(self))
    monkeypatch.setattr(Path, "read_bytes", boom)
    return path


@pytest.mark.parametrize("make, error, name", [
    (lambda d, mp: "", FileNotFoundError, "EMBED_TOKENIZER_PATH"),                                    # 빈 경로
    (lambda d, mp: d / "없음.json", FileNotFoundError, "EMBED_TOKENIZER_PATH"),                         # 없는 파일
    (lambda d, mp: d, FileNotFoundError, "EMBED_TOKENIZER_PATH"),                                      # 폴더
    (lambda d, mp: _write(d / "빈파일.json", b""), ValueError, "EMBED_TOKENIZER_PATH"),                 # 빈 파일(해시보다 먼저)
    (lambda d, mp: _write(d / "다른글.json", SECRET.encode()), ValueError, "EMBED_TOKENIZER_SHA256"),   # 해시 다름(해석 전에 멈춤)
    (_read_fails, ValueError, "EMBED_TOKENIZER_PATH"),                                                # 읽기 실패(OSError)
])
def test_verified_tokenizer_stops_with_setting_name_and_without_path_or_content(tmp_path, monkeypatch, make, error, name):
    from rag_shared.embed_tokens import load_verified_tokenizer
    path = make(tmp_path, monkeypatch)
    with pytest.raises(error, match=name) as e:
        load_verified_tokenizer(path, "ab" * 32)
    text = str(e.value)
    assert str(tmp_path) not in text and "없음.json" not in text and "다른글" not in text and "읽기실패" not in text and SECRET not in text
    assert e.value.__cause__ is None and e.value.__context__ is None  # `from None` 이 아니라 원인 예외 자체가 안 달림(경로가 든 원인이 `__context__` 에 남지 않음)


def test_verified_tokenizer_with_matching_hash_but_unparsable_content(tmp_path):
    """해시가 맞아도(기대값을 그 파일로 맞춘 경우) 토크나이저로 해석되지 않으면 멈춤. 해석기 메시지·내용은 글에 없음."""
    import hashlib

    from rag_shared.embed_tokens import load_verified_tokenizer
    data = f'{{"not": "{SECRET}"}}'.encode()
    path = _write(tmp_path / "깨짐.json", data)
    with pytest.raises(ValueError, match="EMBED_TOKENIZER_PATH") as e:
        load_verified_tokenizer(path, hashlib.sha256(data).hexdigest())
    assert str(e.value) == "EMBED_TOKENIZER_PATH: 토크나이저 파일을 해석할 수 없습니다"
    assert e.value.__cause__ is None and e.value.__context__ is None  # 해석기 예외(내용이 든 글)가 달리지 않음


def test_verified_tokenizer_compares_the_hash_before_parsing(tmp_path, monkeypatch):
    """해시가 다르면 토크나이저 해석기를 부르지 않음(맞을 때만 해석)."""
    from rag_shared import embed_tokens
    calls = []
    monkeypatch.setattr(embed_tokens.Tokenizer, "from_buffer", lambda data: calls.append(data))
    path = _write(tmp_path / "x.json", b"{}")
    with pytest.raises(ValueError, match="EMBED_TOKENIZER_SHA256"):
        embed_tokens.load_verified_tokenizer(path, "ab" * 32)
    assert calls == []


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_default_expected_hash_is_the_pinned_kure_v3_revision():
    """기본 기대값은 revision 5b0494e8 의 tokenizer.json(CI 가 받는 그 파일)의 해시. CI 에서는 매번 확인(경로가 없으면 실패),
    로컬은 `EMBED_TOKENIZER_PATH` 가 있을 때만(없으면 건너뜀)."""
    from fakes import real_tokenizer_path
    from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer
    assert load_verified_tokenizer(real_tokenizer_path(), KURE_V3_TOKENIZER_SHA256) is not None


def outcome(fn):
    """`fn()` 이 낸 pytest 결과 종류. 가드가 빠지면 skip 이 나오는데, 그것을 `pytest.raises(fail)` 로 받으면 시험이 "건너뜀"으로 끝나 실패를 못 잡으므로
    `BaseException` 으로 받아 종류를 값으로 확인함."""
    try:
        return fn()
    except BaseException as e:  # noqa: BLE001  (Failed·Skipped 는 BaseException)
        return type(e)


@pytest.mark.parametrize("ci, expected", [
    ("true", pytest.fail.Exception), ("TRUE", pytest.fail.Exception), ("1", pytest.fail.Exception), ("yes", pytest.fail.Exception),
    (" True ", pytest.fail.Exception),
    (None, pytest.skip.Exception), ("", pytest.skip.Exception), ("false", pytest.skip.Exception), ("0", pytest.skip.Exception),
    ("no", pytest.skip.Exception)])
def test_real_tokenizer_path_fails_in_ci_and_skips_locally_without_the_path(monkeypatch, ci, expected):
    """`CI` 가 1·true·yes(대소문자 무시)일 때만 CI 로 봄: CI=false·0 은 로컬."""
    from fakes import real_tokenizer_path
    monkeypatch.delenv("EMBED_TOKENIZER_PATH", raising=False)
    monkeypatch.delenv("CI", raising=False) if ci is None else monkeypatch.setenv("CI", ci)
    assert outcome(real_tokenizer_path) is expected


def test_real_tokenizer_path_returns_the_path_when_given(monkeypatch):
    from fakes import real_tokenizer_path
    monkeypatch.setenv("EMBED_TOKENIZER_PATH", "/x/tokenizer.json")
    monkeypatch.setenv("CI", "true")
    assert real_tokenizer_path() == "/x/tokenizer.json"


def test_count_embed_tokens_counts_the_prefix_like_the_spec(kure, tmp_path):
    from rag_shared.embed_tokens import count_body_tokens, count_embed_tokens, load_tokenizer
    assert count_embed_tokens(kure, "본문\n") == count_embed_tokens(kure, "본문") == len(kure.encode("passage: 본문").ids)
    assert count_body_tokens(kure, "passage: 본문") == 5  # KURE-v3 tokenizer.json 은 특수 토큰을 붙이지 않음(후처리 special_tokens 비어 있음)
    with pytest.raises(FileNotFoundError, match="EMBED_TOKENIZER_PATH"):
        load_tokenizer(tmp_path / "없음.json")
    with pytest.raises(FileNotFoundError):
        load_tokenizer("")
