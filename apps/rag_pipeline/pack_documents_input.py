"""지식 팩의 문서 파일: 문서마다 원문 하나(`documents.jsonl`)와 그 청크(`chunks.jsonl`)를 읽고, 해시 · 판 ID · 청크를 원문에서 다시 만들어 견줌.
답변의 근거로 나오는 것은 청크라, 원문만 맞고 청크가 다른 글인 팩을 받지 않음."""
import uuid
from dataclasses import astuple
from operator import itemgetter

from rag_pipeline.pack_guard import refuse_company_document
from rag_pipeline.pack_model import Id, Input, LongId, Nonempty, PackDocument, PackRejected, Sha, Split, Version, jsonl
from rag_shared.pack_validation import DOC_CHUNK_KEYS, group_chunks, unique_index
from rag_shared.policy.protection import GRADE_A, withheld
from rag_shared.source_check import security_level, validate_source
from rag_shared.version_header import content_hash, parse_source, version_id

DOCUMENTS, CHUNKS = "documents.jsonl", "chunks.jsonl"
PACKED = itemgetter("chunk_index", "chunk_id", "section_path", "content", "embed_text")  # 차례 뒤로는 `Chunk` 의 칸 그대로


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
    if withheld(security_level(meta)):
        raise PackRejected(f"{row['doc_id']}: grade {GRADE_A} documents are not packed")


def _document(row: dict, chunks: list[dict], split: Split) -> PackDocument:
    meta, body = parse_source(row["markdown"])
    _check_header(row, meta)
    digest = content_hash(meta, body)
    if (digest, version_id(row["doc_id"], row["doc_version"], digest)) != (row["content_hash"], row["version_id"]):
        raise PackRejected(f"{row['doc_id']}: content hash or version ID does not match the text")
    made = split(meta, body)
    if sorted(map(PACKED, chunks)) != [(n, *astuple(chunk)) for n, chunk in enumerate(made, 1)]:
        raise PackRejected(f"{row['doc_id']}: the chunks were not made from this text by this release: the pack was altered, or it was built by a release"
                           " that splits documents differently. Build it again with this release.")
    return PackDocument(meta, body, row["doc_version"], digest, uuid.UUID(row["version_id"]), tuple(made))


def _check_links(docs: list[PackDocument]) -> None:
    known = {doc.doc_id for doc in docs}
    for doc in docs:
        if missing := sorted(set(doc.links) - known):
            raise PackRejected(f"{doc.doc_id}: linked to documents outside the pack: {', '.join(missing[:5])}")


def read_documents(data: dict[str, bytes], split: Split) -> tuple[tuple[PackDocument, ...], list[str]]:
    """(문서, 청크 파일 차례의 임베딩 입력 글)."""
    rows, chunks = jsonl(data[DOCUMENTS], DocumentRow), jsonl(data[CHUNKS], ChunkRow)
    unique_index(rows, itemgetter("doc_id"), "doc_id")
    grouped = group_chunks(chunks, unique_index(rows, itemgetter("version_id"), "version_id"), DOC_CHUNK_KEYS)
    if len(grouped) != len(rows):
        raise ValueError("document version missing chunks")
    docs = [_document(row, grouped[row["version_id"]], split) for row in rows]
    _check_links(docs)
    return tuple(docs), [c["embed_text"] for c in chunks]
