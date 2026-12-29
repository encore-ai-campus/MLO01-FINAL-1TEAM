"""법령 팩 더하기(rag_pipeline.pack_law)의 판정 갈래 — 저장된 판과 견주기 · 임베딩 응답 검사. DB 대신 가짜 연결."""
import asyncio
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fakes_pack import law, write_pack
from rag_pipeline import pack_input
from rag_pipeline.law.store import CHUNK, LAW, embed_law
from rag_pipeline.pack_checkpoint import _completed
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_law import pending_laws


class _Conn:
    """fetch 는 정해 둔 행을 차례로 돌려주고, 임베딩 자리 잠금은 늘 잡힘."""

    def __init__(self, *results):
        self.results = list(results)

    async def fetch(self, *_):
        return self.results.pop(0)

    async def fetchval(self, *_):
        return True

    async def execute(self, *_):
        return None


def _pack(tmp_path, monkeypatch, *rows):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    return pack_input.load_pack(write_pack(tmp_path, "law", laws=rows), tokenizer=object())


def _stored(pack):
    law_rows = [{k: row[k] for k in LAW} for row in pack.laws]
    chunk_rows = [{k: c[k] for k in CHUNK} for group in pack.chunks.values() for c in group]
    return law_rows, chunk_rows


def test_new_law_is_pending(tmp_path, monkeypatch):
    pack = _pack(tmp_path, monkeypatch, law())
    assert asyncio.run(pending_laws(_Conn([], []), pack)) == list(pack.laws)


def test_same_stored_law_is_not_pending(tmp_path, monkeypatch):
    pack = _pack(tmp_path, monkeypatch, law())
    assert asyncio.run(pending_laws(_Conn(*_stored(pack)), pack)) == []


@pytest.mark.parametrize("change", ["law", "chunk"])
def test_stored_law_with_other_content_conflicts(tmp_path, monkeypatch, change):
    pack = _pack(tmp_path, monkeypatch, law())
    laws, chunks = _stored(pack)
    if change == "law":
        laws[0]["title"] += "-다름"
    else:
        chunks[0]["content"] += "-다름"
    with pytest.raises(InstallError, match="^law version or chunks conflict with stored content$"):
        asyncio.run(pending_laws(_Conn(laws, chunks), pack))


def test_same_identity_with_other_uuid(tmp_path, monkeypatch):
    pack = _pack(tmp_path, monkeypatch, law())
    other = _pack(tmp_path / "other", monkeypatch, law(version="2026"))
    laws, _ = _stored(other)
    laws[0]["law_version_id"] = law("ELSEWHERE")["law_version_id"]
    with pytest.raises(InstallError, match="^law identity already exists with a different UUID$"):
        asyncio.run(pending_laws(_Conn(laws, []), pack))


def test_new_law_with_taken_chunk_identifier(tmp_path, monkeypatch):
    pack = _pack(tmp_path, monkeypatch, law())
    _, chunks = _stored(pack)
    chunks[0]["law_version_id"] = law("ELSEWHERE")["law_version_id"]
    with pytest.raises(InstallError, match="^law chunk identifier already exists$"):
        asyncio.run(pending_laws(_Conn([], chunks), pack))


def test_overlap_with_stored_active_law(tmp_path, monkeypatch):
    pack = _pack(tmp_path, monkeypatch, law(version="2027", start="2026-06-01"))
    old = _pack(tmp_path / "old", monkeypatch, law())
    laws, _ = _stored(old)
    with pytest.raises(InstallError, match="^overlapping active law periods in target$"):
        asyncio.run(pending_laws(_Conn(laws, []), pack))


class _Embedder:
    def __init__(self, vectors):
        self.vectors = vectors

    def embed_passages(self, texts):
        if isinstance(self.vectors, Exception):
            raise self.vectors
        return self.vectors


GOOD = [0.5] * 1024
CHUNKS = [{"embed_text": "가"}, {"embed_text": "나"}]


def test_vectors_are_returned():
    assert asyncio.run(embed_law(_Conn(), CHUNKS, _Embedder([GOOD, GOOD]), 1)) == [GOOD, GOOD]


@pytest.mark.parametrize("vectors", [
    [None],  # 개수가 다르면 각 벡터를 보지 않음
    [GOOD, ["x"]],  # 길이가 다르면 값을 보지 않음
    [GOOD, [0.5] * 1023],
    [GOOD, [math.nan] + [0.5] * 1023],
    [GOOD, [0.0] * 1024],
], ids=["count", "short-unread", "dimension", "nan", "zero"])
def test_vectors_outside_the_contract(vectors):
    with pytest.raises(InstallError, match="^law embedding response does not match the 1024-dimensional contract$"):
        asyncio.run(embed_law(_Conn(), CHUNKS, _Embedder(vectors), 1))


def test_embedder_failure_is_hidden():
    with pytest.raises(InstallError, match="^law embedding failed$"):
        asyncio.run(embed_law(_Conn(), CHUNKS, _Embedder(RuntimeError("secret")), 1))


def test_pack_install_does_not_load_the_law_service():
    """팩 설치는 바깥에 나가지 않는 명령: 법제처 연결과 HTTP 라이브러리를 부르는 우리 모듈을 읽지 않음(openai 가 쓰는 httpx 는 별개)."""
    code = ("import sys; import rag_pipeline.install_pack, rag_pipeline.pack_store; ours = {n: m for n, m in sys.modules.items() if n.startswith('rag_pipeline')};"
            " print([n for n, m in ours.items() if hasattr(m, 'httpx') or n in ('rag_pipeline.law.source', 'rag_pipeline.law.convert')], 'rag_pipeline.law.store' in ours)")
    env = {**os.environ, "PYTHONPATH": str(Path(pack_input.__file__).parents[1])}  # 새 프로세스는 pytest 의 pythonpath 를 모름
    out = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    assert out.split() == ["[]", "True"]


UNITS = ["가", "나", "다"]


@pytest.mark.parametrize("saved,done", [(0, 0), (2, 2), (3, 3), ([], 0), (["가", "나"], 2), (UNITS, 3)])
def test_progress_is_a_count_and_older_law_records_list_the_finished_units(saved, done):
    assert _completed(saved, UNITS) == done


@pytest.mark.parametrize("saved", [None, -1, 4, True, "2", ["나"], ["가", "다"], [*UNITS, "라"]])
def test_progress_that_does_not_fit_the_pack_is_refused(saved):
    with pytest.raises(InstallError, match="disagree"):
        _completed(saved, UNITS)
