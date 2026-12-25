"""팩 파일 읽기 · 검사(rag_pipeline.pack_input)의 거절 갈래와 오류 글 — 설치 CLI 가 그대로 보여 주는 글이라 문구까지 고정."""
import hashlib
import json
import os

import pytest
import yaml

from fakes_pack import concept, law, law_chunk, write_pack
from rag_pipeline import install_pack, pack_input
from rag_pipeline.pack_model import PackRejected

ONTOLOGY = "ontology_concepts_v2.yaml"


def _manifest(root, files, kind="knowledge"):
    digests = {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in files}
    (root / "manifest.json").write_text(json.dumps({"pack_id": "fixture", "version": "1", "kind": kind,
                                                    "target_schema": "v2.3", "files": digests}))


def _ontology(root, rows):
    root.mkdir(parents=True, exist_ok=True)
    (root / ONTOLOGY).write_text(yaml.safe_dump(rows, allow_unicode=True))
    _manifest(root, [ONTOLOGY])
    return root


def test_file_in_subfolder_is_read(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ONTOLOGY).write_text(yaml.safe_dump([concept()], allow_unicode=True))
    _manifest(tmp_path, [f"sub/{ONTOLOGY}"])
    assert [c["concept_id"] for c in pack_input.load_pack(tmp_path).concepts] == ["TEST-PACK-1"]


def test_symlinked_subfolder_is_not_followed(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / ONTOLOGY).write_text(yaml.safe_dump([concept()], allow_unicode=True))
    root = tmp_path / "pack"
    root.mkdir()
    (root / "sub").symlink_to(real)
    _manifest(root, [f"sub/{ONTOLOGY}"])
    with pytest.raises(OSError):
        pack_input.load_pack(root)


def test_fifo_is_not_a_regular_file(tmp_path):
    os.mkfifo(tmp_path / ONTOLOGY)
    (tmp_path / "manifest.json").write_text(json.dumps({"pack_id": "fixture", "version": "1", "kind": "knowledge",
                                                        "target_schema": "v2.3", "files": {ONTOLOGY: "0" * 64}}))
    with pytest.raises(ValueError, match="^expected a regular file$"):
        pack_input.load_pack(tmp_path)


@pytest.mark.parametrize("name", ["", "a//b", "./a", "../a", "a\\b", "a\x00b"])
def test_invalid_relative_path(tmp_path, name):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ValueError, match="^invalid relative file path$"):
            pack_input._read(fd, name)
    finally:
        os.close(fd)


@pytest.mark.parametrize("rows, message", [
    ({}, "expected a nonempty ontology list"),
    ([], "expected a nonempty ontology list"),
    ([concept(), concept("TEST-PACK-2", "둘째표식", dict_version="v-other")], "expected one dictionary version"),
    ([concept(allowed_depts=[])], "invalid concept ACL"),
    ([concept(allowed_depts=["ALL_EMP", "ALL_EMP"])], "invalid concept ACL"),
    ([concept(security_level="B", allowed_depts=["FIN", "PUBLIC"])], "invalid B concept ACL"),
    ([concept(security_level="B", allowed_depts=["ALL_EMP"])], "invalid B concept ACL"),
    ([concept(security_level="C", allowed_depts=["FIN"])], "invalid C concept ACL"),
    ([concept(security_level="D", allowed_depts=["ALL_EMP"])], "invalid D concept ACL"),
], ids=["mapping", "empty", "two-versions", "acl-empty", "acl-duplicate", "b-public", "b-all", "c", "d"])
def test_concept_rejections(tmp_path, rows, message):
    with pytest.raises(ValueError, match=f"^{message}$"):
        pack_input.load_pack(_ontology(tmp_path, rows))


def test_b_concept_with_department_acl_is_kept(tmp_path):
    rows = [concept(security_level="B", allowed_depts=["FIN"]), concept("TEST-D", "공개표식", security_level="D",
                                                                        allowed_depts=["PUBLIC"])]
    assert [c["security_level"] for c in pack_input.load_pack(_ontology(tmp_path, rows)).concepts] == ["B", "D"]


def test_manifest_listing_other_files_is_rejected(tmp_path):
    root = _ontology(tmp_path, [concept()])
    (root / "extra.yaml").write_text("[]")
    _manifest(root, [ONTOLOGY, "extra.yaml"])
    with pytest.raises(ValueError, match="^manifest does not list exactly the required files$"):
        pack_input.load_pack(root)


def test_same_file_name_in_two_folders_is_rejected(tmp_path):
    root = _ontology(tmp_path, [concept()])
    (root / "sub").mkdir()
    (root / "sub" / ONTOLOGY).write_bytes((root / ONTOLOGY).read_bytes())
    _manifest(root, [ONTOLOGY, f"sub/{ONTOLOGY}"])
    with pytest.raises(ValueError, match="^manifest does not list exactly the required files$"):
        pack_input.load_pack(root)


def test_checksum_mismatch(tmp_path):
    root = _ontology(tmp_path, [concept()])
    (root / ONTOLOGY).write_text(yaml.safe_dump([concept(term="바뀐표식")], allow_unicode=True))
    with pytest.raises(PackRejected, match=f"^checksum mismatch: {ONTOLOGY}$"):
        pack_input.load_pack(root)


def test_law_pack_requires_tokenizer(tmp_path):
    root = write_pack(tmp_path, "law", laws=[law()])
    with pytest.raises(ValueError, match="^packs with chunks require the verified KURE tokenizer$"):
        pack_input.load_pack(root)


DATES = "invalid law dates, collection timezone or content hash"


@pytest.mark.parametrize("changes", [
    {"collected_at": "2026-01-01T00:00:00"},
    {"effective_from": "2026-02-01", "effective_to": "2026-01-31"},
    {"content_hash": "0" * 64},
], ids=["naive-collected", "reversed-period", "content-hash"])
def test_law_row_rejections(tmp_path, monkeypatch, changes):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    row = law() | changes
    root = write_pack(tmp_path, "law", laws=[row], chunks=[law_chunk(law())])
    with pytest.raises(ValueError, match=f"^{DATES}$"):
        pack_input.load_pack(root, tokenizer=object())


@pytest.mark.parametrize("end", ["", "2026-12-31", "2026-01-01"], ids=["current", "closed", "one-day"])
def test_law_periods_that_pass(tmp_path, monkeypatch, end):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    root = write_pack(tmp_path, "law", laws=[law(end=end)])
    assert len(pack_input.load_pack(root, tokenizer=object()).laws) == 1


def test_law_chunk_identifier_must_follow_code_version_index(tmp_path, monkeypatch):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    row = law()
    chunk = law_chunk(row) | {"law_chunk_id": "LAW-API-TEST-A::2026::c1"}
    root = write_pack(tmp_path, "law", laws=[row], chunks=[chunk])
    with pytest.raises(ValueError, match="^invalid law chunk identifier$"):
        pack_input.load_pack(root, tokenizer=object())


def test_law_version_without_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    row, other = law(), law("OTHER")
    root = write_pack(tmp_path, "law", laws=[row, other], chunks=[law_chunk(row)])
    with pytest.raises(ValueError, match="^law version missing chunks$"):
        pack_input.load_pack(root, tokenizer=object())


def test_the_retired_ontology_kind_is_refused(tmp_path):
    root = _ontology(tmp_path, [concept()])
    _manifest(root, [ONTOLOGY], kind="ontology")
    with pytest.raises(ValueError):
        pack_input.load_pack(root)


def test_the_command_names_the_missing_file(tmp_path, capsys):
    root = _ontology(tmp_path, [concept()])
    (root / ONTOLOGY).unlink()
    assert install_pack.main(["--check", "--pack-dir", str(root)]) == 1
    assert f"missing file: {ONTOLOGY}" in capsys.readouterr().err


@pytest.mark.parametrize("code,version,fits", [
    ("LAW-API-001872", "v1.0", False), ("LAW-API-001872", "20261340-100", False), ("LAW-API-ADM-777", "v1.0", False),
    ("LAW-API-001872", "20261210-100", True), ("LAW-API-ADM-777", "20261101-1.2", True), ("LAW-API-291447-P01", "v1.0", True)])
def test_numbered_laws_need_a_version_name_the_sync_can_read(tmp_path, monkeypatch, code, version, fits):
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 8)
    root = write_pack(tmp_path, "law", laws=[law(code, version=version)])
    if fits:
        return pack_input.load_pack(root, tokenizer=object())
    with pytest.raises(PackRejected, match=f"^{code}: version name"):
        pack_input.load_pack(root, tokenizer=object())
