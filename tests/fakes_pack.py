"""Synthetic external pack rows shared by file and PostgreSQL checks."""
import hashlib
import json
from uuid import uuid5, NAMESPACE_URL

import yaml

from rag_pipeline.pack_input import READERS
from rag_shared.embedding import embed_text


def concept(key="TEST-PACK-1", term="팩검증표식", **changes):
    return {"concept_id": key, "dict_version": "v-test", "schema_version": "v2.3",
            "canonical_term": term, "synonyms": [], "term_type": "jargon",
            "dept_owner": "COMMON", "parent_concept_id": None, "related_doc_ids": [],
            "description": "합성 사전 항목", "knowledge_pack": "base", "source_type": "pack",
            "source_doc_id": None, "security_level": "C", "allowed_depts": ["ALL_EMP"],
            "status": "approved", "is_active": True, **changes}


def law(code="LAW-API-TEST-A", version="2026", start="2026-01-01", end="", content="합성 법령 본문"):
    return {"law_version_id": str(uuid5(NAMESPACE_URL, f"pack-fixture:{code}:{version}")),
            "doc_code": code, "law_version": version, "title": "합성 법령", "category": "labor_law",
            "source_org": "", "promulgated_date": "", "effective_from": start, "effective_to": end,
            "source_type": "pack", "raw_uri": "", "content_markdown": content,
            "content_hash": hashlib.sha256(content.encode()).hexdigest(),
            "status": "active", "collected_at": "2026-01-01T00:00:00+09:00"}


def law_chunk(version, content=None):
    content = content or version["content_markdown"]
    section = "제1조"
    code, tag = version["doc_code"], version["law_version"]
    return {"law_chunk_id": f"{code}::{tag}::c001", "law_version_id": version["law_version_id"],
            "doc_code": code, "law_version": tag, "chunk_index": 1, "section_path": section,
            "content": content, "embed_text": embed_text(version["title"], "ch01", "총칙", section, content)}


def manifest(root, kind, pack_id):
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in sorted(set().union(*READERS[kind].file_sets))
             if (root / name).is_file()}
    (root / "manifest.json").write_text(json.dumps({"pack_id": pack_id, "version": "1", "kind": kind,
                                                  "target_schema": "v2.3", "files": files}))


def write_pack(root, kind, pack_id="fixture", *, concepts=(), laws=(), chunks=None):
    root.mkdir(parents=True, exist_ok=True)
    if kind == "knowledge":
        (root / "ontology_concepts_v2.yaml").write_text(yaml.safe_dump(list(concepts), allow_unicode=True))
    else:
        for name, rows in (("law_reference_v2_1.jsonl", laws),
                           ("law_chunk_v2_1.jsonl", chunks if chunks is not None else map(law_chunk, laws))):
            (root / name).write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    manifest(root, kind, pack_id)
    return root
