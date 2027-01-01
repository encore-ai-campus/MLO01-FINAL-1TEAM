"""Opt-in regression for the 2026-12-03 corpus, separate from the legacy YAML test.

Set RAG_CORPUS_PACK and EMBED_TOKENIZER_PATH to the frozen inputs. Optionally
set RAG_CORPUS_EVIDENCE to a new file outside Git for the per-version hashes.
"""
import hashlib
import json
import os
import sys
import unicodedata
import uuid
from collections import defaultdict
from pathlib import Path

import pytest
import yaml
from fakes import cut_by

from rag_shared.chunking import chunk_markdown
from rag_shared.embed_tokens import PASSAGE_PREFIX, load_verified_tokenizer
from rag_shared.embedding import embed_text
from rag_shared.version_header import content_hash, parse_source, version_id
from seed_dev_db import pair_versions

BASE = "dfa268a024ea2160a95ddaa4cbdf62fd25ef4214"
MANIFEST_SHA = "5013772e0a054df2d39d8e22afab53c5a9a22eab7678bb072f95edc90239e709"
TOKENIZER_SHA = "bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced"
# Canonical JSON of the per-version hashes recorded from the frozen BASE app.
BASELINE_SHA = "d864c99bca8a36298b90b78ff27e41a38eb1aba0fe48c7bf10c50399009cd289"
READY = "rag_ready_v2"
DOCS = "documents_v2.yaml"
VERSIONS = "document_versions_v2.yaml"
CHUNKS = "chunks_v2.yaml"
ARCHIVES = "chunk_archives_v2_1.jsonl"
LAWS = "law_reference_v2_1.jsonl"
LAW_CHUNKS = "law_chunk_v2_1.jsonl"
FIELDS = ("chunk_id", "section_path", "content", "passage_input")
COUNTS = {"active": (3971, 37678), "inactive": (1, 1), "law": (735, 21098)}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha_json(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_pack(pack):
    manifest = pack / "SHA256SUMS.outputs"
    require(file_sha(manifest) == MANIFEST_SHA, "corpus output manifest SHA-256 mismatch")
    entries = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        require(name not in entries, "duplicate manifest path")
        entries[name] = digest

    paths = {}
    for path in pack.rglob("*"):
        require(not path.is_symlink(), "symlink in corpus pack")
        if path.is_file() and path != manifest:
            name = unicodedata.normalize("NFC", path.relative_to(pack).as_posix())
            require(name not in paths, "duplicate corpus path after NFC normalization")
            paths[name] = path
    require(paths.keys() == entries.keys(), "corpus files missing from or extra to the manifest")
    for name, path in paths.items():
        require(file_sha(path) == entries[name], f"corpus file SHA-256 mismatch: {name}")
    return paths


def yaml_rows(path):
    with path.open(encoding="utf-8") as stream:
        return yaml.load(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def json_rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def key_of(row, fields):
    return tuple(row[field] for field in fields)


def unique_rows(rows, *fields):
    keys = set()
    for row in rows:
        key = key_of(row, fields)
        require(key not in keys, f"duplicate {fields}: {key}")
        keys.add(key)


def groups(rows, versions, version_field, id_field, identity):
    unique_rows(rows, id_field)
    by_version = defaultdict(list)
    for row in rows:
        vid = row[version_field]
        require(vid in versions, f"{id_field} references unknown version: {vid}")
        require(key_of(row, identity) == key_of(versions[vid], identity), f"chunk identity mismatch: {vid}")
        by_version[vid].append(row)
    require(by_version.keys() == versions.keys(), f"{id_field} missing chunks for a version")
    return by_version


def published(rows, meta, id_field):
    prefix = f"{meta['doc_id']}::{meta['doc_version']}"
    require(bool(rows), f"missing chunks: {prefix}")
    result = []
    for n, row in enumerate(rows, 1):
        chunk_id = f"{prefix}::c{n:03d}"
        require(row["chunk_index"] == n and row[id_field] == chunk_id, f"chunk ID or order mismatch: {chunk_id}")
        path, body = row["section_path"], row["content"]
        require(bool(path.strip() and body.strip()), f"empty section or content: {chunk_id}")
        expected = embed_text(meta["title"], meta["chapter_id"], meta["chapter_name"], path, body)
        require(row["embed_text"] == expected, f"published embedding input mismatch: {chunk_id}")
        result.append((chunk_id, path, body, PASSAGE_PREFIX + row["embed_text"]))
    return result


def internal_inputs(paths):
    docs = yaml_rows(paths[f"{READY}/{DOCS}"])
    versions = yaml_rows(paths[f"{READY}/{VERSIONS}"])
    unique_rows(docs, "relative_path")
    unique_rows(versions, "version_id")
    unique_rows(versions, "doc_id", "doc_version")
    pairs = pair_versions(docs, versions)
    active = {v["version_id"]: v for v in versions if v["version_status"] == "active"}
    by_version = groups(yaml_rows(paths[f"{READY}/{CHUNKS}"]), active, "version_id", "chunk_id", ("doc_id", "doc_version"))
    archives = list(json_rows(paths[f"{READY}/{ARCHIVES}"]))
    unique_rows(archives, "version_id")
    archive_by_id = {row["version_id"]: row for row in archives}
    require(archive_by_id.keys() == pairs.keys(), "archive missing or extra versions")

    for version in versions:
        vid = version["version_id"]
        doc, archive = pairs[vid], archive_by_id[vid]
        scope = "active" if vid in active else "inactive"
        require(doc["current_version_id"] == (vid if scope == "active" else ""), f"current version mismatch: {vid}")
        name = doc["relative_path"]
        require(name.startswith("refined_docs/") and name.endswith(".md"), f"invalid source reference: {vid}")
        meta, body = parse_source(paths[name].read_text(encoding="utf-8"))
        require(not meta["doc_id"].startswith("LAW-API-") and
                key_of(meta, ("doc_id", "doc_version")) == key_of(version, ("doc_id", "doc_version")) and
                meta["title"] == doc["title"], f"source metadata mismatch: {vid}")
        require(body == version["raw_markdown"], f"raw_markdown mismatch: {vid}")
        require(content_hash(meta, body) == version["content_hash"] and
                vid == version_id(meta["doc_id"], meta["doc_version"], version["content_hash"]), f"version hash or UUID mismatch: {vid}")
        keys = ("doc_id", "doc_version", "content_hash", "chunk_archive_uri")
        require(key_of(archive, keys) == key_of(version, keys) and version["chunk_archive_uri"].endswith(f"/{vid}.json"),
                f"archive reference mismatch: {vid}")
        expected = published(archive["chunks"], meta, "chunk_id")
        require(len(expected) == doc["chunk_count"], f"archive chunk count mismatch: {vid}")
        if scope == "active":
            require(published(by_version[vid], meta, "chunk_id") == expected, f"YAML and archive chunks differ: {vid}")
        yield scope, vid, meta, body, expected


def law_inputs(paths):
    laws = list(json_rows(paths[f"{READY}/{LAWS}"]))
    identity = ("doc_code", "law_version")
    unique_rows(laws, "law_version_id")
    unique_rows(laws, *identity)
    by_id = {law["law_version_id"]: law for law in laws}
    by_version = groups(list(json_rows(paths[f"{READY}/{LAW_CHUNKS}"])), by_id, "law_version_id", "law_chunk_id", identity)
    sources = {}
    for name, path in paths.items():
        if name.startswith("refined_docs/") and path.match("law_API_*.md"):
            meta, body = parse_source(path.read_text(encoding="utf-8"))
            key = key_of(meta, ("doc_id", "doc_version"))
            require(key not in sources, f"duplicate law source: {key}")
            sources[key] = meta, body
    require(sources.keys() == {key_of(law, identity) for law in laws}, "law source and reference versions differ")

    for vid, law in by_id.items():
        code, version = key_of(law, identity)
        meta, body = sources[code, version]
        require(code.startswith("LAW-API-") and meta["title"] == law["title"] and
                meta["effective_from"] == law["effective_from"], f"law metadata mismatch: {vid}")
        require(body == law["content_markdown"], f"law content_markdown mismatch: {vid}")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        expected_id = uuid.uuid5(uuid.NAMESPACE_URL, f"rag-policy://law-reference/{code}::{version}::{digest}")
        require(digest == law["content_hash"] and str(expected_id) == vid, f"law hash or UUID mismatch: {vid}")
        yield "law", vid, meta, body, published(by_version[vid], meta, "law_chunk_id")


def field_hashes(rows):
    return {field: sha_json([row[i] for row in rows]) for i, field in enumerate(FIELDS)}


def compare_corpus(paths, tok):
    versions = {scope: {} for scope in COUNTS}
    for inputs in (internal_inputs, law_inputs):
        for scope, vid, meta, body, exp in inputs(paths):
            chunks = chunk_markdown(meta, body, cut_by(tok))
            require(bool(chunks), f"runtime produced no chunks: {vid}")
            prefix = f"{meta['doc_id']}::{meta['doc_version']}"
            require(all(c.chunk_id == f"{prefix}::c{i:03d}" for i, c in enumerate(chunks, 1)),
                    f"runtime chunk ID or order mismatch: {vid}")
            got = [(c.chunk_id, c.section_path, c.content, PASSAGE_PREFIX + c.embed_text) for c in chunks]
            expected, actual = field_hashes(exp), field_hashes(got)
            versions[scope][vid] = {
                "input_sha256": sha_json([key_of(meta, ("doc_id", "doc_version", "title", "chapter_id", "chapter_name")), body]),
                "published": {"chunks": len(exp), "sha256": expected},
                "runtime": {"chunks": len(got), "sha256": actual},
                "different_fields": [field for field in FIELDS if expected[field] != actual[field]],
            }
    totals = {}
    for scope, rows in versions.items():
        pub_chunks = sum(r["published"]["chunks"] for r in rows.values())
        require((len(rows), pub_chunks) == COUNTS[scope], f"unexpected published {scope} version or chunk count")
        totals[scope] = {
            "versions": len(rows), "published_chunks": pub_chunks,
            "runtime_chunks": sum(r["runtime"]["chunks"] for r in rows.values()),
            "different_versions": sum(bool(r["different_fields"]) for r in rows.values()),
        }
    return {
        "baseline_commit": BASE, "pack_manifest_sha256": MANIFEST_SHA, "tokenizer_sha256": TOKENIZER_SHA,
        "totals": totals, "versions": versions,
    }


@pytest.mark.skipif("RAG_CORPUS_PACK" not in os.environ, reason="RAG_CORPUS_PACK not set")
def test_chunk_markdown_matches_frozen_corpus_runtime():
    require(bool(os.environ["RAG_CORPUS_PACK"]), "RAG_CORPUS_PACK is empty")
    tok = load_verified_tokenizer(os.environ.get("EMBED_TOKENIZER_PATH"), TOKENIZER_SHA)
    report = compare_corpus(verify_pack(Path(os.environ["RAG_CORPUS_PACK"])), tok)
    digest = sha_json(report)
    if evidence := os.environ.get("RAG_CORPUS_EVIDENCE"):
        with Path(evidence).open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, sort_keys=True)
            stream.write("\n")
    print(f"corpus runtime {digest}: {report['totals']}")
    assert digest == BASELINE_SHA, "Corpus runtime differs from dfa268a; compare the per-version evidence"


@pytest.fixture
def corpus_fixture(tmp_path):
    """A current and an archived version of one doc, plus a law with two sections."""
    paths = {}
    tables = defaultdict(list)
    for code, tag, active in (("DOC-T", "v2", True), ("DOC-T", "v1", False), ("LAW-API-T", "v1", True)):
        law = code.startswith("LAW-API-")
        name = f"refined_docs/{'law_API_T' if law else code}-{tag}.md"
        title = "Synthetic"
        body = "## One\nfirst body\n\n## Two\nsecond body"
        source = (
            f"---\ndoc_id: {code}\ndoc_version: {tag}\ntitle: {title}\n"
            f"chapter_id: ch01\nchapter_name: Example\neffective_from: 2026-01-01\n---\n{body}\n"
        )
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source, encoding="utf-8")
        paths[name] = path
        chunks = [
            {"chunk_id": f"{code}::{tag}::c{n:03d}", "chunk_index": n, "section_path": section,
             "content": text, "embed_text": f"[{title} | ch01 Example | {section}]\n{text}"}
            for n, (section, text) in enumerate((("One", "first body"), ("Two", "second body")), 1)
        ]
        if law:
            digest = hashlib.sha256(body.encode()).hexdigest()
            vid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rag-policy://law-reference/{code}::{tag}::{digest}"))
            identity = {"doc_code": code, "law_version": tag, "law_version_id": vid}
            tables[LAWS].append({**identity, "title": title, "effective_from": "2026-01-01",
                                 "content_markdown": body, "content_hash": digest})
            for chunk in chunks:
                tables[LAW_CHUNKS].append({**identity, **chunk, "law_chunk_id": chunk["chunk_id"]})
        else:
            digest = content_hash(*parse_source(source))
            vid = version_id(code, tag, digest)
            keys = {"doc_id": code, "doc_version": tag, "version_id": vid}
            ref = {**keys, "content_hash": digest, "chunk_archive_uri": f"s3://test/content/{vid}.json"}
            tables[DOCS].append({"doc_id": code, "current_version_id": vid if active else "",
                                 "relative_path": name, "title": title, "chunk_count": 2})
            tables[VERSIONS].append({**ref, "raw_markdown": body, "version_status": "active" if active else "archived"})
            tables[ARCHIVES].append({**ref, "chunks": chunks})
            if active:
                tables[CHUNKS].extend({**keys, **chunk} for chunk in chunks)
    return tables, paths, tmp_path


def write_corpus_fixture(tables, paths, root):
    for filename, rows in tables.items():
        path = root / filename
        body = yaml.safe_dump(rows) if path.suffix == ".yaml" else "".join(json.dumps(r) + "\n" for r in rows)
        path.write_text(body, encoding="utf-8")
        paths[f"{READY}/{filename}"] = path


@pytest.mark.parametrize("missing_law_tail", [False, True])
def test_synthetic_corpus_counts_and_matches_both_versions_and_law(corpus_fixture, kure, monkeypatch, missing_law_tail):
    tables, paths, _ = corpus_fixture
    if missing_law_tail:
        tables[LAW_CHUNKS].pop()
    write_corpus_fixture(*corpus_fixture)
    monkeypatch.setattr(sys.modules[__name__], "COUNTS", {scope: (1, 2) for scope in COUNTS})
    if missing_law_tail:
        with pytest.raises(ValueError, match="unexpected published law version or chunk count"):
            compare_corpus(paths, kure)
    else:
        report = compare_corpus(paths, kure)
        assert all(t["runtime_chunks"] == 2 and t["different_versions"] == 0 for t in report["totals"].values())


@pytest.mark.parametrize(("filename", "defect", "message"), [
    (DOCS, "duplicate", "duplicate"),
    (DOCS, "missing", "짝지을 수 없음"),
    (VERSIONS, "duplicate", "duplicate"),
    (VERSIONS, "wrong_doc_version", "duplicate"),
    (VERSIONS, "wrong_body", "raw_markdown mismatch"),
    (ARCHIVES, "duplicate", "duplicate"),
    (ARCHIVES, "missing", "archive missing"),
    (ARCHIVES, "wrong_archive_uri", "archive reference mismatch"),
    (ARCHIVES, "empty_chunks", "missing chunks"),
    (ARCHIVES, "duplicate_chunk", "chunk ID or order mismatch"),
    (CHUNKS, "duplicate", "duplicate"),
    (CHUNKS, "missing", "chunk ID or order mismatch"),
    (CHUNKS, "orphan", "unknown version"),
    (CHUNKS, "reverse", "chunk ID or order mismatch"),
    (LAWS, "duplicate", "duplicate"),
    (LAWS, "missing", "unknown version"),
    (LAWS, "no_source", "law source and reference versions differ"),
    (LAWS, "wrong_body", "law content_markdown mismatch"),
    (LAW_CHUNKS, "duplicate", "duplicate"),
    (LAW_CHUNKS, "empty_chunks", "missing chunks"),
    (LAW_CHUNKS, "embed_chapter", "published embedding input mismatch"),
    (LAW_CHUNKS, "wrong_section", "published embedding input mismatch"),
])
def test_corpus_rejects_inconsistent_assets(corpus_fixture, filename, defect, message):
    tables, paths, _ = corpus_fixture
    rows = tables[filename]
    if defect == "duplicate":
        rows.append(rows[0])
    elif defect == "missing":
        rows.pop(0)
    elif defect == "wrong_doc_version":
        rows[1]["doc_version"] = rows[0]["doc_version"]
    elif defect == "wrong_body":
        rows[0]["raw_markdown" if filename == VERSIONS else "content_markdown"] += " modified"
    elif defect == "wrong_archive_uri":
        rows[0]["chunk_archive_uri"] += " modified"
    elif defect == "empty_chunks":
        (rows[1]["chunks"] if filename == ARCHIVES else rows).clear()
    elif defect == "duplicate_chunk":
        rows[1]["chunks"].append(rows[1]["chunks"][0])
    elif defect == "orphan":
        rows[0]["version_id"] = "unknown"
    elif defect == "reverse":
        rows.reverse()
    elif defect == "no_source":
        del paths[next(name for name in paths if name.startswith("refined_docs/law_"))]
    elif defect == "embed_chapter":
        rows[0]["embed_text"] = rows[0]["embed_text"].replace("ch01 Example", "ch99 Different")
    elif defect == "wrong_section":
        rows[0]["section_path"] = "Different"
    write_corpus_fixture(*corpus_fixture)
    read = law_inputs if filename in (LAWS, LAW_CHUNKS) else internal_inputs
    with pytest.raises(ValueError, match=message):
        list(read(paths))


def test_corpus_manifest_rejects_changed_or_missing_asset(tmp_path, monkeypatch):
    asset = tmp_path / "required"
    asset.write_bytes(b"original")
    manifest = tmp_path / "SHA256SUMS.outputs"
    manifest.write_text(f"{file_sha(asset)}  required\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "MANIFEST_SHA", file_sha(manifest))
    assert verify_pack(tmp_path) == {"required": asset}
    asset.write_bytes(b"changed")
    with pytest.raises(ValueError, match="file SHA-256 mismatch"):
        verify_pack(tmp_path)
    asset.unlink()
    with pytest.raises(ValueError, match="corpus files missing"):
        verify_pack(tmp_path)
