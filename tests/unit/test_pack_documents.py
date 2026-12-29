"""지식 팩의 문서 파일(rag_pipeline.pack_documents_input)과 회사 문서를 막는 함수(rag_pipeline.pack_guard)."""
import hashlib
import json

import pytest
from fakes import tiny_tokenizer_path
from fakes_pack import concept, document, write_lines, write_pack

from rag_pipeline.pack_guard import COMPANY_PREFIXES, is_company_id, refuse_company_document
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_knowledge import _units
from rag_pipeline.pack_model import PackRejected
from rag_shared.embed_tokens import load_tokenizer

OTHER_TEXT = "^STD-FIN-901: the chunks were not made from this text by this release: .* Build it again with this release.$"
STANDARD = {"doc_type": "standard_template", "source_tier": 2, "doc_id": "STD-FIN-901"}


def load(root):
    return load_pack(root, tokenizer=load_tokenizer(tiny_tokenizer_path()))


def test_documents_and_terms_are_read_together(tmp_path):
    docs = [document("STD-FIN-901", step_next=["BM-FIN-001"]), document("BM-FIN-001", doc_type="benchmark_reference", knowledge_pack="benchmark", doc_version="v1.2")]
    pack = load(write_pack(tmp_path, "knowledge", concepts=[concept(source_doc_id="STD-FIN-901", related_doc_ids=["BM-FIN-001"])], docs=docs))
    assert [(d.doc_id, d.doc_version, len(d.chunks), d.links) for d in pack.docs] == [("STD-FIN-901", "v1.0", 1, ["BM-FIN-001"]), ("BM-FIN-001", "v1.2", 1, [])]
    assert [str(d.version_id) for d in pack.docs] == [row["version_id"] for row, _ in docs] and len(pack.concepts) == 1
    assert load(write_pack(tmp_path / "docs", "knowledge", docs=docs)).concepts == ()


def test_the_highest_number_of_each_prefix_goes_in_first(tmp_path):
    ids = ("STD-LGL-999", "STD-LGL-1000", "STD-LGL-X", "STD-FIN-002", "STD-FIN-010", "BM-FIN-001")
    pack = load(write_pack(tmp_path, "knowledge", docs=[document(i, knowledge_pack="base" if i.startswith("STD") else "benchmark") for i in ids]))
    units = list(_units(pack))
    assert sorted(units[:2]) == ["STD-FIN-010", "STD-LGL-1000"] and sorted(units) == sorted(ids)


def _change(root, name, edit):
    """파일 하나를 고치고 manifest 의 해시만 맞춤."""
    path, listed = root / name, root / "manifest.json"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    edit(rows)
    write_lines(path, rows)
    manifest = json.loads(listed.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    listed.write_text(json.dumps(manifest))


@pytest.mark.parametrize("name,edit,message", [
    ("documents.jsonl", lambda rows: rows[0].update(markdown=rows[0]["markdown"].replace("본문", "본뭄")), "content hash"),
    ("documents.jsonl", lambda rows: rows[0].update(content_hash="0" * 64), "content hash"),
    ("documents.jsonl", lambda rows: rows[0].update(doc_version="v9.9"), "another document or version|version ID|chunk"),
    ("documents.jsonl", lambda rows: rows.append(dict(rows[0])), "doc_id"),
    ("documents.jsonl", lambda rows: rows.append(document("STD-FIN-902")[0]), "missing chunks"),
    ("chunks.jsonl", lambda rows: rows[0].update(content="다른 글"), OTHER_TEXT),
    ("chunks.jsonl", lambda rows: rows[0].update(document(body="## 제1조\n사규의 글")[1][0] | {"version_id": rows[0]["version_id"]}), OTHER_TEXT),
    ("chunks.jsonl", lambda rows: rows[0].update(chunk_id="STD-FIN-901::v1.0::c1"), OTHER_TEXT),
    ("chunks.jsonl", lambda rows: rows[0].update(chunk_index=2), "chunk_index"),
])
def test_a_file_that_does_not_fit_the_others_is_refused(tmp_path, name, edit, message):
    root = write_pack(tmp_path, "knowledge", docs=[document()])
    assert load(root)
    _change(root, name, edit)
    with pytest.raises(ValueError, match=message):
        load(root)


@pytest.mark.parametrize("meta,message", [
    ({"doc_type": "official_policy", "effective_from": "2026-01-01"}, "only standard templates"),
    ({"doc_type": "ojt_guide", "effective_from": "2026-01-01"}, "only standard templates"),
    ({"source_tier": 1}, "only standard templates"),
    ({"doc_id": "IT-FIN-901"}, "only standard templates"),
    ({"doc_id": "EC-FIN-901"}, "only standard templates"),
    ({"security_level": "A", "allowed_depts": ["FIN"]}, "grade A"),
    ({"version_status": "archived"}, "current version"),
    ({"step_prev": ["STD-HR-001"]}, "outside the pack: STD-HR-001"),
    ({"required_form_id": "IT-HR-001"}, "outside the pack: IT-HR-001"),
    ({"knowledge_pack": "finance"}, "DATA:INVALID_VALUE:knowledge_pack"),
    ({"dept_owner": None}, "DATA:MISSING_FIELD:dept_owner"),
])
def test_a_document_that_must_not_be_packed_is_refused(tmp_path, meta, message):
    meta = dict(meta)
    with pytest.raises(PackRejected, match=message):
        load(write_pack(tmp_path, "knowledge", docs=[document(meta.pop("doc_id", "STD-FIN-901"), **meta)]))


@pytest.mark.parametrize("links", [{"source_doc_id": "IT-COMMON-002"}, {"related_doc_ids": ["STD-FIN-901", "EC-SLS-004"]}])
def test_a_term_linked_to_a_company_document_is_refused(tmp_path, links):
    with pytest.raises(PackRejected, match="TEST-PACK-1: linked to company documents (IT-COMMON-002|EC-SLS-004)$"):
        load(write_pack(tmp_path, "knowledge", concepts=[concept(**links)]))


def test_the_company_prefixes_follow_the_upload_numbering():
    assert COMPANY_PREFIXES == ("EC-", "IT-")
    assert [is_company_id(i) for i in ("IT-HR-006", "EC-HR-011", "ENT-IT-053", "DOM-IT-0020", "STD-FIN-001")] == [True, True, False, False, False]
    refuse_company_document(STANDARD)
    for change in ({"doc_type": "ojt_guide"}, {"source_tier": 1}, {"doc_id": "IT-FIN-901"}):
        with pytest.raises(PackRejected):
            refuse_company_document(STANDARD | change)


def test_a_chunk_file_without_the_tokenizer_is_refused(tmp_path):
    with pytest.raises(ValueError, match="tokenizer"):
        load_pack(write_pack(tmp_path, "knowledge", docs=[document()]))
