import json

import pytest

from fakes_pack import concept, law, law_chunk, manifest, write_pack
from rag_pipeline import install_pack, pack_input


def test_check_validates_and_orders_concepts_without_apply(tmp_path, monkeypatch, capsys):
    parent = concept()
    child = concept("TEST-CHILD", "자식표식", parent_concept_id=parent["concept_id"])
    root = write_pack(tmp_path, "knowledge", concepts=[child, parent])
    monkeypatch.delenv("RAG_PACK_DATABASE_URL", raising=False)
    monkeypatch.delenv("RAG_PACK_EMBED_BASE_URL", raising=False)
    assert install_pack.main(["--check", "--pack-dir", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["concepts"] == 2
    pack = pack_input.load_pack(root)
    assert [c["concept_id"] for c in pack.concepts] == [parent["concept_id"], child["concept_id"]]


def test_same_term_can_have_separate_concepts_for_different_readers(tmp_path):
    general = concept()
    private = concept("TEST-PRIVATE", general["canonical_term"], security_level="B", allowed_depts=["FIN"],
                      source_doc_id="PACK-PRIVATE")
    root = write_pack(tmp_path, "knowledge", concepts=[general, private])
    assert [(c["concept_id"], c["allowed_depts"]) for c in pack_input.load_pack(root).concepts] == [
        (general["concept_id"], ["ALL_EMP"]), (private["concept_id"], ["FIN"])]


@pytest.mark.parametrize("owner", [None, "", " \t ", "FIN\x00OPS"])
def test_check_rejects_invalid_department_owner(tmp_path, capsys, owner):
    root = write_pack(tmp_path, "knowledge", concepts=[concept(dept_owner=owner)])
    assert install_pack.main(["--check", "--pack-dir", str(root)]) == 1
    assert "Pack validation failed" in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["digest", "missing", "escape", "symlink", "cycle", "duplicate-yaml"])
def test_reject_unsafe_pack_files(tmp_path, fault):
    row = concept()
    root = write_pack(tmp_path / "pack", "knowledge", concepts=[row])
    source = root / "ontology_concepts_v2.yaml"
    if fault == "digest":
        source.write_bytes(source.read_bytes() + b"# edited\n")
    if fault == "missing":
        source.unlink()
    if fault == "escape":
        path = root / "manifest.json"
        value = json.loads(path.read_text())
        value["files"] = {"../" + k: v for k, v in value["files"].items()}
        path.write_text(json.dumps(value))
    if fault == "symlink":
        extra = root.parent / source.name
        source.rename(extra)
        source.symlink_to(extra)
    if fault == "cycle":
        write_pack(root, "knowledge", concepts=[row | {"parent_concept_id": row["concept_id"]}])
    if fault == "duplicate-yaml":
        source.write_text(source.read_text() + "  canonical_term: previously-ignored\n")
        manifest(root, "knowledge", "fixture")
    with pytest.raises((ValueError, OSError)):
        pack_input.load_pack(root)


@pytest.mark.parametrize("fault", ["missing-version", "no-chunks", "overlap", "body", "too-long"])
def test_law_pack_checks_references_bodies_dates_and_final_input(tmp_path, monkeypatch, fault):
    row = law()
    chunk = law_chunk(row)
    rows, chunks = [row], [chunk]
    if fault == "missing-version":
        chunk["law_version_id"] = law("OTHER")["law_version_id"]
    if fault == "no-chunks":
        rows.append(law("OTHER"))
    if fault == "overlap":
        other = law(version="2027", start="2027-01-01")
        rows.append(other)
        chunks.append(law_chunk(other))
    if fault == "body":
        chunk["embed_text"] += "변조"
    monkeypatch.setattr(pack_input, "count_embed_tokens", lambda tok, text: 1025 if fault == "too-long" else 8)
    root = write_pack(tmp_path, "law", laws=rows, chunks=chunks)
    with pytest.raises(ValueError):
        pack_input.load_pack(root, tokenizer=object())
