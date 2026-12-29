"""법령 팩의 파일: 판(`law_reference`)과 청크(`law_chunk`)를 읽고 서로 맞는지 봄."""
import hashlib
import re
from datetime import date, datetime
from operator import itemgetter
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from rag_pipeline.pack_model import Id, Input, LongId, Nonempty, PackRejected, Reader, Sha, Split, Version, jsonl
from rag_shared.laws import NUMBERED_SQL, parse_name
from rag_shared.pack_validation import LAW_CHUNK_KEYS, checked_embed_text, group_chunks, law_header, unique_index

LAWS, CHUNKS = "law_reference_v2_1.jsonl", "law_chunk_v2_1.jsonl"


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
    law_chunk_id: LongId
    law_version_id: Id
    doc_code: Id
    law_version: Version
    chunk_index: Annotated[int, Field(ge=1, le=2147483647)]
    section_path: Nonempty
    content: Nonempty
    embed_text: Nonempty


def check_active_periods(laws):
    ends = {}
    for row in sorted((r for r in laws if r["status"] == "active"), key=lambda r: r["effective_from"]):
        code, start = row["doc_code"], row["effective_from"]
        if code in ends and start <= ends[code]:
            raise ValueError("overlapping active law periods")
        ends[code] = row["effective_to"] or date.max


def _has_valid_law_fields(row: dict) -> bool:
    """수집 시각에 시간대가 있고, 시행 기간이 뒤집히지 않았고(끝이 없으면 현행), 본문 해시가 맞음."""
    if row["collected_at"].utcoffset() is None:
        return False
    if row["effective_to"] and row["effective_from"] > row["effective_to"]:
        return False
    return hashlib.sha256(row["content_markdown"].encode()).hexdigest() == row["content_hash"]


def _check_version_name(row: dict) -> None:
    """바뀌지 않는 번호의 판 이름은 `<시행일>-<일련번호>`: 다르면 넣은 뒤 그 법의 동기화와 조회가 실패함."""
    if not re.search(NUMBERED_SQL, row["doc_code"]):
        return
    try:
        parse_name(row["law_version"])
    except (AttributeError, ValueError):
        raise PackRejected(f"{row['doc_code']}: version name {row['law_version']} is not <effective date>-<serial>") from None


def _laws(raw: bytes) -> list[dict]:
    laws = jsonl(raw, LawVersion)
    for row in laws:
        _check_version_name(row)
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
    return laws


def _read(data: dict[str, bytes], _split: Split) -> tuple[dict, list[str]]:
    laws = _laws(data[LAWS])
    versions = unique_index(laws, itemgetter("law_version_id"), "law UUID")
    chunks = jsonl(data[CHUNKS], LawChunk)
    for c in chunks:
        c["law_version_id"] = UUID(c["law_version_id"])
    grouped = group_chunks(chunks, versions, LAW_CHUNK_KEYS)
    if grouped.keys() != versions.keys():
        raise ValueError("law version missing chunks")
    texts = []
    for c in chunks:
        title = versions[c["law_version_id"]]["title"]
        if c["law_chunk_id"] != f"{c['doc_code']}::{c['law_version']}::c{c['chunk_index']:03d}":
            raise ValueError("invalid law chunk identifier")
        texts.append(checked_embed_text(c, title, law_header(c, title), "law_chunk_id"))
    return {"laws": tuple(laws), "chunks": grouped}, texts


READER = Reader((frozenset({LAWS, CHUNKS}),), _read)
