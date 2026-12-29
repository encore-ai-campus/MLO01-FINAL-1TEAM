"""팩이 담아 온 벡터 파일(rag_pipeline.pack_vectors)과 manifest 의 벡터 정보."""
import hashlib
import json
import struct

import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from fakes_pack import law, write_pack

from rag_pipeline import install_pack
from rag_pipeline.pack_input import PackRejected, load_pack
from rag_pipeline.pack_vectors import input_digest, read_vectors, vector_text
from rag_shared.embed_tokens import load_tokenizer

ROW = struct.pack("<1024e", 0.6, -0.8, *[0.0] * 1022)
SHA = tiny_tokenizer_sha256()


def texts(root):
    return [json.loads(line)["embed_text"] for line in (root / "law_chunk_v2_1.jsonl").read_text().splitlines()] if (root / "law_chunk_v2_1.jsonl").exists() else []


def add_vectors(root, raw, **info):
    (root / "vectors.f16").write_bytes(raw)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["files"]["vectors.f16"] = hashlib.sha256(raw).hexdigest()
    manifest["vectors"] = {"file": "vectors.f16", "model": "m", "revision": "r", "tokenizer_sha256": SHA, "input_sha256": input_digest(texts(root)),
                           "dimension": 1024, "dtype": "float16"} | info
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root


def load(root):
    return load_pack(root, tokenizer=load_tokenizer(tiny_tokenizer_path()), tokenizer_sha256=SHA)


def test_every_half_precision_value_survives_the_text_form():
    values = [v for (v,) in struct.iter_unpack("<e", struct.pack("<65536H", *range(65536))) if v == v and abs(v) != float("inf")]
    values += [0.5] * (-len(values) % 1024)
    raw = struct.pack(f"<{len(values)}e", *values)
    for row in read_vectors(raw, range(len(values) // 1024)).values():
        back = struct.pack("<1024e", *map(float, vector_text(row)[1:-1].split(",")))
        assert back == row


def test_vectors_follow_the_order_of_the_chunk_file(tmp_path):
    second = struct.pack("<1024e", *[0.0] * 1023, 1.0)
    pack = load(add_vectors(write_pack(tmp_path, "law", laws=[law("LAW-A"), law("LAW-B", content="다른 본문")]), ROW + second))
    assert list(pack.vectors.items()) == list(zip(texts(tmp_path), (ROW, second)))


@pytest.mark.parametrize("raw,info", [
    (ROW[:-2], {}), (ROW * 2, {}), (b"", {}), (bytes(2048), {}), (struct.pack("<1024e", *[float("nan")] * 1024), {}),
    (struct.pack("<1024e", float("inf"), *[0.0] * 1023), {}), (ROW, {"dimension": 768}), (ROW, {"dtype": "float32"}),
    (ROW, {"tokenizer_sha256": "0" * 64}), (ROW, {"file": "other.f16"}), (ROW, {"file": "law_chunk_v2_1.jsonl"}), (ROW, {"typo": 1})])
def test_a_vector_file_that_does_not_fit_is_refused(tmp_path, raw, info):
    with pytest.raises(ValueError):
        load(add_vectors(write_pack(tmp_path, "law", laws=[law()]), raw, **info))


def test_vectors_of_other_texts_are_refused(tmp_path):
    """청크 글 한 자를 바꾸고 파일의 해시만 맞춘 팩."""
    root = add_vectors(write_pack(tmp_path, "law", laws=[law()]), ROW)
    assert load(root).vectors
    chunks = root / "law_chunk_v2_1.jsonl"
    chunks.write_text(chunks.read_text().replace("합성 법령 본문", "합성 법령 본뭄"))
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["files"][chunks.name] = hashlib.sha256(chunks.read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(PackRejected, match="other chunk texts"):
        load(root)


@pytest.mark.parametrize("extra", ["notes.txt", ".DS_Store", "old/", "old/law_reference_v2_1.jsonl", "link"])
def test_files_the_manifest_does_not_list_are_refused(tmp_path, extra, capsys, monkeypatch):
    root = write_pack(tmp_path / "pack", "law", laws=[law()])
    assert load(root)
    path = root / extra
    if extra == "link":
        path.symlink_to(tmp_path)
    elif extra.endswith("/"):
        path.mkdir()
    else:
        path.parent.mkdir(exist_ok=True)
        path.write_text("고객에게 가면 안 되는 글")
    with pytest.raises(PackRejected, match="does not list"):
        load(root)
    monkeypatch.setenv("RAG_PACK_TOKENIZER_PATH", tiny_tokenizer_path())
    monkeypatch.setenv("RAG_PACK_TOKENIZER_SHA256", SHA)
    assert install_pack.main(["--check", "--pack-dir", str(root)]) == 1
    assert extra.split("/")[0] in capsys.readouterr().err


def test_listed_files_may_be_in_a_folder(tmp_path):
    root = write_pack(tmp_path, "law", laws=[law()])
    (root / "data").mkdir()
    manifest = json.loads((root / "manifest.json").read_text())
    for name in manifest["files"]:
        (root / name).rename(root / "data" / name)
    manifest["files"] = {f"data/{name}": sha for name, sha in manifest["files"].items()}
    (root / "manifest.json").write_text(json.dumps(manifest))
    assert len(load(root).laws) == 1


def test_an_unlisted_vector_file_and_vectors_of_a_pack_without_chunks_are_refused(tmp_path):
    from fakes_pack import concept
    root = add_vectors(write_pack(tmp_path / "law", "law", laws=[law()]), ROW)
    manifest = json.loads((root / "manifest.json").read_text())
    del manifest["vectors"]
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        load(root)
    with pytest.raises(ValueError):
        load(add_vectors(write_pack(tmp_path / "terms", "knowledge", concepts=[concept()]), ROW))


def test_a_pack_without_vectors_keeps_its_old_fingerprint(tmp_path):
    """이미 설치한 팩의 확인 기록에 적힌 지문과 같아야 "이미 넣음"으로 봄."""
    root = write_pack(tmp_path, "law", laws=[law()])
    manifest = json.loads((root / "manifest.json").read_text())
    old = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert load(root).sha256 == old
