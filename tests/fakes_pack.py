"""Synthetic external pack rows shared by file and PostgreSQL checks."""
import hashlib
import json
import struct
from dataclasses import asdict
from uuid import uuid5, NAMESPACE_URL

import yaml
from fakes import cut_by, tiny_tokenizer_path

from rag_pipeline.pack_input import READERS
from rag_pipeline.pack_vectors import input_digest
from rag_shared.chunking import chunk_markdown
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_tokenizer
from rag_shared.embedding import embed_text
from rag_shared.version_header import content_hash, parse_source, version_id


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


def markdown(doc_id, body="## 제1조\n합성 서식 본문", **meta):
    """머리말까지 든 원문. 값이 None 인 칸은 뺌."""
    head = {"doc_id": doc_id, "title": f"합성 서식 {doc_id}", "doc_type": "standard_template", "source_tier": 2, "knowledge_pack": "base",
            "chapter_id": "ch08", "chapter_name": "합성 장", "dept_owner": "FIN", "allowed_depts": ["ALL_EMP"], "step_prev": [], "step_next": [],
            "effective_from": "", "doc_version": "v1.0", "version_status": "active"} | meta
    lines = (f"{k}: [{', '.join(v)}]" if isinstance(v, list) else f"{k}: {v}" if isinstance(v, int) else f'{k}: "{v}"'
             for k, v in head.items() if v is not None)
    return "---\n" + "\n".join(lines) + f"\n---\n{body}\n"


def document(doc_id="STD-FIN-901", body="## 제1조\n합성 서식 본문", **meta):
    """(documents.jsonl 한 줄, 그 청크들). 청크는 시험용 토크나이저로 쪼갬."""
    text = markdown(doc_id, body, **meta)
    head, body = parse_source(text)
    digest, version = content_hash(head, body), str(head.get("doc_version"))
    row = {"doc_id": doc_id, "doc_version": version, "version_id": version_id(doc_id, version, digest), "content_hash": digest, "markdown": text}
    return row, [{"version_id": row["version_id"], "doc_id": doc_id, "chunk_index": n, **asdict(chunk)}
                 for n, chunk in enumerate(chunk_markdown(head, body, cut_by(load_tokenizer(tiny_tokenizer_path()))), 1)]


def write_lines(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def manifest(root, kind, pack_id):
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in sorted(set().union(*READERS[kind].file_sets))
             if (root / name).is_file()}
    (root / "manifest.json").write_text(json.dumps({"pack_id": pack_id, "version": "1", "kind": kind,
                                                  "target_schema": "v2.3", "files": files}))


def write_pack(root, kind, pack_id="fixture", *, concepts=(), docs=(), laws=(), chunks=None):
    root.mkdir(parents=True, exist_ok=True)
    if concepts:
        (root / "ontology_concepts_v2.yaml").write_text(yaml.safe_dump(list(concepts), allow_unicode=True))
    if docs:
        write_lines(root / "documents.jsonl", [row for row, _ in docs])
        write_lines(root / "chunks.jsonl", [chunk for _, made in docs for chunk in made])
    if laws:
        write_lines(root / "law_reference_v2_1.jsonl", laws)
        write_lines(root / "law_chunk_v2_1.jsonl", chunks if chunks is not None else map(law_chunk, laws))
    manifest(root, kind, pack_id)
    return root


def add_vectors(root, chunk_file, vectors, tokenizer_sha256=KURE_V3_TOKENIZER_SHA256):
    """벡터 파일을 더하고 manifest 에 적음. 입력 글의 지문은 청크 파일에서."""
    raw = b"".join(struct.pack("<1024e", *v) for v in vectors)
    (root / "vectors.f16").write_bytes(raw)
    texts = [json.loads(line)["embed_text"] for line in (root / chunk_file).read_text().splitlines()]
    listed = json.loads((root / "manifest.json").read_text())
    listed["files"]["vectors.f16"] = hashlib.sha256(raw).hexdigest()
    listed["vectors"] = {"file": "vectors.f16", "model": "m", "revision": "r", "tokenizer_sha256": tokenizer_sha256,
                         "input_sha256": input_digest(texts), "dimension": 1024, "dtype": "float16"}
    (root / "manifest.json").write_text(json.dumps(listed))
