"""지식 팩의 문서 파일: 문서마다 원문 하나(`documents.jsonl`)와 그 청크(`chunks.jsonl`)를 읽고, 해시 · 판 ID · 청크를 다시 맞춰 봄."""
import uuid
from operator import itemgetter

from rag_pipeline.pack_guard import refuse_company_document
from rag_pipeline.pack_model import Id, Input, LongId, Nonempty, PackDocument, PackRejected, Sha, Version, jsonl
from rag_shared.chunking import Chunk
from rag_shared.pack_validation import DOC_CHUNK_KEYS, checked_embed_text, group_chunks, unique_index
from rag_shared.policy import GRADE_A
from rag_shared.source_check import security_level, validate_source
from rag_shared.version_header import content_hash, parse_source, version_id

DOCUMENTS, CHUNKS = "documents.jsonl", "chunks.jsonl"


class DocumentRow(Input):
    doc_id: Id
    doc_version: Version
    version_id: Id
    content_hash: Sha
    markdown: Nonempty  # 머리말까지 든 원문


class ChunkRow(Input):
    chunk_id: LongId
    version_id: Id
    doc_id: Id
    chunk_index: int
    section_path: Nonempty
    content: Nonempty
    embed_text: Nonempty


def _check_header(row: dict, meta: dict) -> None:
    """업로드와 같은 머리말 검사. 부서 코드가 있는지는 회사 DB 에서 봄."""
    codes = [meta.get("dept_owner"), *(meta.get("allowed_depts") or [])]
    errors, _ = validate_source(meta, departments={code: True for code in codes if isinstance(code, str)})
    if errors:
        raise PackRejected(f"{row['doc_id']}: {' '.join(errors)}")
    if (meta["doc_id"], str(meta.get("doc_version"))) != (row["doc_id"], row["doc_version"]):
        raise PackRejected(f"{row['doc_id']}: the header names another document or version")
    if meta.get("version_status", "active") != "active":
        raise PackRejected(f"{row['doc_id']}: only the current version may be packed")
    refuse_company_document(meta)
    if security_level(meta) == GRADE_A:
        raise PackRejected(f"{row['doc_id']}: grade {GRADE_A} documents are not packed")


def _document(row: dict, chunks: list[dict]) -> PackDocument:
    meta, body = parse_source(row["markdown"])
    _check_header(row, meta)
    digest = content_hash(meta, body)
    if (digest, version_id(row["doc_id"], row["doc_version"], digest)) != (row["content_hash"], row["version_id"]):
        raise PackRejected(f"{row['doc_id']}: content hash or version ID does not match the text")
    made = []
    for c in sorted(chunks, key=itemgetter("chunk_index")):
        if c["chunk_id"] != f"{row['doc_id']}::{row['doc_version']}::c{c['chunk_index']:03d}":
            raise ValueError("invalid document chunk identifier")
        text = checked_embed_text(c, meta["title"], (meta["chapter_id"], meta["chapter_name"]), "chunk_id")
        made.append(Chunk(c["chunk_id"], c["section_path"], c["content"], text))
    return PackDocument(meta, body, row["doc_version"], digest, uuid.UUID(row["version_id"]), tuple(made))


def _check_links(docs: list[PackDocument]) -> None:
    known = {doc.doc_id for doc in docs}
    for doc in docs:
        if missing := sorted(set(doc.links) - known):
            raise PackRejected(f"{doc.doc_id}: linked to documents outside the pack: {', '.join(missing[:5])}")


def read_documents(data: dict[str, bytes]) -> tuple[tuple[PackDocument, ...], list[str]]:
    """(문서, 청크 파일 차례의 임베딩 입력 글)."""
    rows, chunks = jsonl(data[DOCUMENTS], DocumentRow), jsonl(data[CHUNKS], ChunkRow)
    unique_index(rows, itemgetter("doc_id"), "doc_id")
    grouped = group_chunks(chunks, unique_index(rows, itemgetter("version_id"), "version_id"), DOC_CHUNK_KEYS)
    if len(grouped) != len(rows):
        raise ValueError("document version missing chunks")
    docs = [_document(row, grouped[row["version_id"]]) for row in rows]
    _check_links(docs)
    return tuple(docs), [c["embed_text"] for c in chunks]
