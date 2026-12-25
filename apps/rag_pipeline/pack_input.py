"""Read and validate the external pack before creating any service client."""
import hashlib
import json
import os
import stat
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime
from operator import itemgetter
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from rag_pipeline.pack_vectors import VectorInfo, input_digest, read_vectors
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, count_embed_tokens
from rag_shared.pack_validation import LAW_CHUNK_KEYS, checked_embed_text, group_chunks, law_header, unique_index
from rag_shared.source_check import _grade_fits_depts

Nonempty = Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]+$")]
Id = Annotated[Nonempty, Field(max_length=64)]
Version = Annotated[Nonempty, Field(max_length=32)]
Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Grade = Literal["B", "C", "D"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Manifest(Input):
    pack_id: Id
    kind: Literal["ontology", "law"]
    version: Version
    target_schema: Literal["v2.3"]
    files: dict[str, Sha]
    vectors: VectorInfo | None = None  # 없으면 설치할 때 계산


class Concept(Input):
    concept_id: Id
    dict_version: Version
    schema_version: Version
    canonical_term: Annotated[Nonempty, Field(max_length=128)]
    synonyms: list[Nonempty]
    term_type: Literal["policy", "form", "process", "jargon"]
    dept_owner: Version
    parent_concept_id: Id | Literal[""] | None
    related_doc_ids: list[Id]
    description: Nonempty
    knowledge_pack: Literal["base", "it_service", "ecommerce", "benchmark"]
    source_type: Literal["pack"]
    source_doc_id: Id | Literal[""] | None
    security_level: Grade
    allowed_depts: list[Version]
    status: Literal["candidate", "approved", "revoked"]
    is_active: bool

    @field_validator("dept_owner")
    @classmethod
    def validate_dept_owner(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("dept_owner must not be blank")
        return value


class LawVersion(Input):
    law_version_id: Id
    doc_code: Id
    law_version: Version
    title: Annotated[Nonempty, Field(max_length=255)]
    category: Id
    source_org: Annotated[str, Field(max_length=128)] | None
    promulgated_date: str | None
    effective_from: Nonempty
    effective_to: str | None
    source_type: Literal["pack"]
    raw_uri: str | None
    content_markdown: Nonempty
    content_hash: Sha
    status: Literal["active", "scheduled", "repealed"]
    collected_at: Nonempty


class LawChunk(Input):
    law_chunk_id: Annotated[Nonempty, Field(max_length=128)]
    law_version_id: Id
    doc_code: Id
    law_version: Version
    chunk_index: Annotated[int, Field(ge=1, le=2147483647)]
    section_path: Nonempty
    content: Nonempty
    embed_text: Nonempty


REQUIRED = {
    "ontology": {"ontology_concepts_v2.yaml"},
    "law": {"law_reference_v2_1.jsonl", "law_chunk_v2_1.jsonl"},
}


@dataclass(frozen=True)
class Pack:
    manifest: Manifest
    sha256: str
    concepts: tuple[dict, ...] = ()
    laws: tuple[dict, ...] = ()
    chunks: dict[UUID, list[dict]] | None = None
    dictionary_sha256: str | None = None
    vectors: dict[str, bytes] | None = None  # 청크 ID → 담아 온 벡터


class PackRejected(ValueError):
    """팩을 받지 않는 까닭. 글에는 파일 이름까지만(팩의 내용은 넣지 않음)."""


def _unique(pairs):
    pairs = tuple(pairs)
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate object key")
    return obj


class PackYaml(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        return _unique((self.construct_object(k, deep=deep), self.construct_object(v, deep=True))
                       for k, v in node.value)


def _read(root: int, name: str) -> bytes:
    """Open descendants under the mounted directory without following symlinks."""
    parts = name.split("/")
    if any(_is_bad_part(p) for p in parts):
        raise ValueError("invalid relative file path")
    with ExitStack() as stack:
        fd = root
        for parent in parts[:-1]:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        return _read_regular(fd, parts[-1])


def _is_bad_part(part: str) -> bool:
    if part in ("", ".", ".."):
        return True
    return "\\" in part or "\x00" in part


def _read_regular(dir_fd: int, name: str) -> bytes:
    """`dir_fd` 바로 아래 일반 파일만(심볼릭 링크 · FIFO 등 거절)."""
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("expected a regular file")
        return f.read()


def _jsonl(raw, schema):
    rows = [schema.model_validate(json.loads(line, object_pairs_hook=_unique)).model_dump()
            for line in raw.decode("utf-8").split("\n") if line.strip()]
    if not rows:
        raise ValueError("required JSONL must contain rows")
    return rows


def _check_concept_acl(level: str, acl: list[str]) -> None:
    if not acl or len(set(acl)) != len(acl):
        raise ValueError("invalid concept ACL")
    if not _grade_fits_depts(level, acl):  # 등급은 모델이 B · C · D 로 거름
        raise ValueError(f"invalid {level} concept ACL")


def _concepts(raw):
    source = yaml.load(raw.decode("utf-8"), Loader=PackYaml)
    if not isinstance(source, list) or not source:
        raise ValueError("expected a nonempty ontology list")
    rows = [Concept.model_validate(r).model_dump() for r in source]
    by_id = unique_index(rows, itemgetter("concept_id"), "concept_id")
    if len({r["dict_version"] for r in rows}) != 1:
        raise ValueError("expected one dictionary version")
    for row in rows:
        for key in ("source_doc_id", "parent_concept_id"):
            row[key] = row[key] or None
        _check_concept_acl(row["security_level"], row["allowed_depts"])
    order = []
    while by_id:
        ready = [r for r in by_id.values() if r["parent_concept_id"] not in by_id]
        if not ready:
            raise ValueError("cycle in concept parent references")
        order.extend(ready)
        for r in ready:
            del by_id[r["concept_id"]]
    return tuple(order)


def check_active_periods(laws):
    ends = {}
    for row in sorted((r for r in laws if r["status"] == "active"), key=lambda r: r["effective_from"]):
        code, start = row["doc_code"], row["effective_from"]
        if code in ends and start <= ends[code]:
            raise ValueError("overlapping active law periods")
        ends[code] = row["effective_to"] or date.max


def _read_listed(fd: int, names: dict[str, str], digests: dict[str, str]) -> dict[str, bytes]:
    data = {}
    for name, path in names.items():
        data[name] = _read(fd, path)
        if hashlib.sha256(data[name]).hexdigest() != digests[path]:
            raise ValueError("pack file checksum mismatch")
    return data


def _has_valid_law_fields(row: dict) -> bool:
    """수집 시각에 시간대가 있고, 시행 기간이 뒤집히지 않았고(끝이 없으면 현행), 본문 해시가 맞음."""
    if row["collected_at"].utcoffset() is None:
        return False
    if row["effective_to"] and row["effective_from"] > row["effective_to"]:
        return False
    return hashlib.sha256(row["content_markdown"].encode()).hexdigest() == row["content_hash"]


def _refuse_extra_files(root: Path, listed: Iterable[str]) -> None:
    """`manifest.json` 과 적힌 파일만: 폴더를 통째로 담는 이미지에 다른 것이 딸려 가지 않게(숨은 파일 · 빈 폴더 · 링크도)."""
    known = {Path("manifest.json"), *map(Path, listed)}
    known |= {folder for path in known for folder in path.parents}
    extra = sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.relative_to(root) not in known)
    if extra:
        raise PackRejected(f"files that the manifest does not list: {', '.join(extra[:5])}")


def _read_packed(manifest: Manifest, data: dict[str, bytes], chunks: list[dict]) -> dict[str, bytes] | None:
    if (info := manifest.vectors) is None:
        return None
    if input_digest(c["embed_text"] for c in chunks) != info.input_sha256:
        raise PackRejected("the vectors were made from other chunk texts")
    return read_vectors(data[Path(info.file).name], [c["law_chunk_id"] for c in chunks])


def _check_files(manifest: Manifest, names: dict[str, str], tokenizer_sha256: str) -> None:
    """종류가 요구하는 파일과, 벡터 정보가 있으면 그 파일까지만."""
    required = set(REQUIRED[manifest.kind])
    if vectors := manifest.vectors:
        if manifest.kind != "law" or vectors.file not in manifest.files:
            raise ValueError("vectors must name a listed file of a law pack")
        if vectors.tokenizer_sha256 != tokenizer_sha256:
            raise PackRejected("the vectors were made with another tokenizer")
        required.add(Path(vectors.file).name)
    if set(names) != required or len(manifest.files) != len(names):
        raise ValueError("manifest does not list exactly the required files")


def load_pack(root: Path, *, tokenizer=None, max_tokens=1024, tokenizer_sha256=KURE_V3_TOKENIZER_SHA256) -> Pack:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        manifest = Manifest.model_validate(json.loads(_read(fd, "manifest.json"), object_pairs_hook=_unique))
        names = {Path(path).name: path for path in manifest.files}
        _check_files(manifest, names, tokenizer_sha256)
        _refuse_extra_files(root, manifest.files)
        data = _read_listed(fd, names, manifest.files)
    finally:
        os.close(fd)
    # 벡터가 없는 팩의 지문은 이 칸이 생기기 전과 같아야 함: 이미 설치한 팩을 다른 팩으로 보지 않게
    digest = hashlib.sha256(json.dumps(manifest.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if manifest.kind == "ontology":
        raw = data["ontology_concepts_v2.yaml"]
        return Pack(manifest, digest, concepts=_concepts(raw), dictionary_sha256=hashlib.sha256(raw).hexdigest())
    if tokenizer is None:
        raise ValueError("law packs require the verified KURE tokenizer")
    laws = _jsonl(data["law_reference_v2_1.jsonl"], LawVersion)
    chunks = _jsonl(data["law_chunk_v2_1.jsonl"], LawChunk)
    for row in laws:
        row["law_version_id"] = UUID(row["law_version_id"])
        for key in ("promulgated_date", "effective_from", "effective_to"):
            row[key] = date.fromisoformat(row[key]) if row[key] else None
        row["collected_at"] = datetime.fromisoformat(row["collected_at"])
        if not _has_valid_law_fields(row):
            raise ValueError("invalid law dates, collection timezone or content hash")
        for key in ("source_org", "raw_uri"):
            row[key] = row[key] or None
    check_active_periods(laws)
    unique_index(laws, itemgetter("doc_code", "law_version"), "law version")
    versions = unique_index(laws, itemgetter("law_version_id"), "law UUID")
    for c in chunks:
        c["law_version_id"] = UUID(c["law_version_id"])
    grouped = group_chunks(chunks, versions, LAW_CHUNK_KEYS)
    if grouped.keys() != versions.keys():
        raise ValueError("law version missing chunks")
    for c in chunks:
        title = versions[c["law_version_id"]]["title"]
        if c["law_chunk_id"] != f"{c['doc_code']}::{c['law_version']}::c{c['chunk_index']:03d}":
            raise ValueError("invalid law chunk identifier")
        text = checked_embed_text(c, title, law_header(c, title), "law_chunk_id")
        if count_embed_tokens(tokenizer, text) > max_tokens:
            raise ValueError("law chunk exceeds embedding token limit")
    return Pack(manifest, digest, laws=tuple(laws), chunks=grouped, vectors=_read_packed(manifest, data, chunks))
