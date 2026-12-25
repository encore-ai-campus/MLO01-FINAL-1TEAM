"""Add the pack's terms and change affected index fields in the same transaction."""
import json
import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from rag_pipeline.chunk_history import row_count
from rag_pipeline.index_dictionary import IndexDictionary, acl_subset, combined_version, lock_dictionary
from rag_pipeline.pack_database import InstallError, check_permissions, insert_rows
from rag_pipeline.pack_kind import Run
from rag_pipeline.retag_chunks import SCAN_PREFETCH, changed_chunks, look_again
from rag_pipeline.retag_sql import DOC_HAS_DIFF, LAW_HAS_DIFF, LAW_UPDATE, doc_update
from rag_shared.current_version import today_kst
from rag_shared.policy import GRADE_A
from rag_shared.term_overlap import find_overlap
from rag_shared.tokenize import dictionary_match_key, tsv_source

DEFAULT_ONTOLOGY_BATCH_SIZE = SCAN_PREFETCH


def _ontology_batch_size() -> int:
    raw = os.environ.get("RAG_PACK_ONTOLOGY_BATCH_SIZE")
    if raw is None or raw == "":
        return DEFAULT_ONTOLOGY_BATCH_SIZE
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
    except ValueError:
        raise InstallError("RAG_PACK_ONTOLOGY_BATCH_SIZE must be a positive integer") from None
    return value

CONCEPT = ("concept_id", "dict_version", "schema_version", "canonical_term", "synonyms", "term_type", "dept_owner",
           "parent_concept_id", "related_doc_ids", "description", "knowledge_pack", "source_type", "source_doc_id",
           "security_level", "allowed_depts", "status", "is_active")
PRIVILEGES = {
    ("ontology_concept", "SELECT"): CONCEPT,
    ("ontology_concept", "INSERT"): CONCEPT,
    ("department", "SELECT"): ("dept_code", "is_active"),
    ("document", "SELECT"): ("doc_id", "title", "knowledge_pack", "security_level", "allowed_depts", "current_version_id"),
    ("document_version", "SELECT"): ("version_id", "doc_id", "raw_markdown", "version_status", "effective_to"),
    ("chunk", "SELECT"): ("chunk_id", "version_id", "doc_id", "section_path", "content", "tsv", "concept_ids"),
    ("law_chunk", "SELECT"): ("law_chunk_id", "law_version_id", "section_path", "content", "tsv"),
    ("law_reference", "SELECT"): ("law_version_id", "title"),
}
RETAG_PRIVILEGES = {
    ("chunk", "UPDATE"): ("tsv", "concept_ids", "applied_dict_version"),
    ("law_chunk", "UPDATE"): ("tsv",),
}


@dataclass(frozen=True)
class NewTerms:
    """팩의 용어를 지금 사전과 견준 것. 회사가 이미 가진 용어는 건드리지 않음."""
    rows: list[dict]  # 넣을 용어, 상위가 먼저
    existing: int  # 같은 번호가 있음
    overlapping: list[str]  # 열람 범위가 같은 켜진 용어와 표기가 겹침


async def _skip_known(conn, concepts) -> tuple[NewTerms, set[str]]:
    """건너뛸 용어를 고름. (고른 것, 이미 있는 번호)."""
    stored = {r["concept_id"] for r in await conn.fetch("SELECT concept_id FROM ontology_concept")}
    fresh = [dict(row) for row in concepts if row["concept_id"] not in stored]
    overlapping = [row["concept_id"] for row in fresh if await find_overlap(conn, row)]
    rows = [row for row in fresh if row["concept_id"] not in overlapping]
    return NewTerms(rows, len(concepts) - len(fresh), overlapping), stored


def _link(run: Run, new: NewTerms, stored: set[str], others: Collection[str]) -> None:
    """건너뛴 것으로 가는 연결을 뺌: 표기가 겹쳐 건너뛴 용어는 사전에 없으므로 상위를 비우고, 번호만 같은 회사 문서는 가리키지 않음."""
    known = stored | {row["concept_id"] for row in new.rows}
    skipped = {key for state in run.required for key in state.get("overlapping_terms", ())}.union(new.overlapping)
    for row in new.rows:
        row["related_doc_ids"] = [ref for ref in row["related_doc_ids"] if ref not in others]
        if row["source_doc_id"] in others:
            row["source_doc_id"] = None
        if (parent := row["parent_concept_id"]) is None or parent in known:
            continue
        if parent not in skipped:
            raise InstallError("concept parent is absent from the target and earlier pack rows")
        row["parent_concept_id"] = None


async def _linked_documents(conn, concepts, arriving: Mapping[str, dict]) -> dict[str, dict]:
    """출처 · 관련 문서의 지금 값(`arriving` 은 이 팩이 곧 넣을 문서). 행을 잠가 등급이 사이에 바뀌지 않게."""
    ids = {ref for row in concepts for ref in (*row["related_doc_ids"], row["source_doc_id"]) if ref}
    docs = {key: arriving[key] for key in ids & arriving.keys()} | {r["doc_id"]: dict(r) for r in await conn.fetch("""
        SELECT d.doc_id,d.knowledge_pack,d.security_level,d.allowed_depts,
               v.version_status='active' AND (v.effective_to IS NULL OR v.effective_to >= $2::date) AS live
        FROM document d LEFT JOIN document_version v ON v.version_id=d.current_version_id AND v.doc_id=d.doc_id
        WHERE d.doc_id=ANY($1::text[]) ORDER BY d.doc_id FOR SHARE OF d
    """, list(ids), today_kst())}
    if ids != docs.keys():
        raise InstallError("concept references a missing source or related document")
    return docs


def _fits_source(row: dict, source: dict) -> bool:
    """용어가 출처 문서보다 넓게 열리지 않는지."""
    if not source["live"] or source["security_level"] == GRADE_A:
        return False
    if row["security_level"] > source["security_level"]:
        return False
    return source["knowledge_pack"] in ("base", row["knowledge_pack"]) and acl_subset(row["allowed_depts"], source["allowed_depts"])


async def new_terms(run: Run, arriving: Mapping[str, dict], others: Collection[str]) -> NewTerms:
    """넣을 용어를 고르고, 그 용어의 상위와 출처 문서를 모두 봄. 사전을 혼자 잠근 트랜잭션 안에서."""
    conn = run.conn
    if not await conn.fetchval("SELECT has_any_column_privilege('public.document', 'UPDATE')"):
        raise InstallError("document row locking requires an effective column UPDATE grant")
    new, stored = await _skip_known(conn, run.pack.concepts)
    _link(run, new, stored, others)
    docs = await _linked_documents(conn, new.rows, arriving)
    if any(row["source_doc_id"] and not _fits_source(row, docs[row["source_doc_id"]]) for row in new.rows):
        raise InstallError("concept exceeds the current source document grade or ACL")
    active = await conn.fetch("SELECT dict_version FROM ontology_concept WHERE status = 'approved' AND is_active")
    try:
        combined_version([*active, *_used(new.rows)])
    except ValueError as exc:
        raise InstallError("combined applied dictionary version exceeds 32 characters") from exc
    return new


def _used(rows) -> list[dict]:
    return [row for row in rows if row["status"] == "approved" and row["is_active"]]


async def retag_batches(conn, dictionary, changed, *, law, batch_size: int | None = None):
    size = _ontology_batch_size() if batch_size is None else batch_size
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise InstallError("RAG_PACK_ONTOLOGY_BATCH_SIZE must be a positive integer")
    updates = []
    async for row, title, acl in changed_chunks(conn, changed, law=law, prefetch=size):
        source = tsv_source(title, row["section_path"], row["content"])
        item = {"id": row["law_chunk_id" if law else "chunk_id"], "source": source}
        if not law:
            item["concepts"] = dictionary.concepts(source, *acl)
        updates.append(item)
        if len(updates) >= size:
            yield json.dumps(updates)
            updates.clear()
    if updates:
        yield json.dumps(updates)


async def retag(conn, dictionary, changed, *, dict_version, law, preview):
    table, has_diff, update = ("law_chunk", LAW_HAS_DIFF, LAW_UPDATE) if law else ("chunk", DOC_HAS_DIFF, doc_update("chunk"))
    args = () if law else (dict_version,)
    count = 0
    checked = False
    async for batch in retag_batches(conn, dictionary, changed, law=law):
        if not await conn.fetchval(has_diff, batch):
            continue
        if not checked:
            permission = (table, "UPDATE")
            await check_permissions(conn, {permission: RETAG_PRIVILEGES[permission]})
            checked = True
        if preview:
            break
        count += row_count(await conn.execute(update, batch, *args))
    return count


async def retag_ontology(conn, pending, *, preview=False):
    active = _used(pending)
    changed = {dictionary_match_key(term) for row in active
               for term in (row["canonical_term"], *row["synonyms"])} - {""}
    if not changed:
        return 0, 0
    dictionary = await IndexDictionary.load(conn, pending=active if preview else ())
    stamp = pending[0]["dict_version"]
    return (await retag(conn, dictionary, changed, dict_version=stamp, law=False, preview=preview),
            await retag(conn, dictionary, changed, dict_version=stamp, law=True, preview=preview))


async def write_ontology(conn, pending):
    # Recheck index differences under the write transaction's dictionary lock.
    await insert_rows(conn, "ontology_concept", CONCEPT, pending)
    written = await retag_ontology(conn, pending)
    await look_again(conn)
    return written


async def check_terms(run: Run, arriving: Mapping[str, dict], others: Collection[str]) -> bool:
    """쓰기 전에 충돌과 권한을 봄. 새로 넣을 용어가 있으면 참."""
    new = await new_terms(run, arriving, others)
    await retag_ontology(run.conn, new.rows, preview=True)
    return bool(new.rows)


async def write_terms(run: Run, others: Collection[str]) -> int:
    await lock_dictionary(run.conn, shared=False)
    new = await new_terms(run, {}, others)
    if new.rows:
        run.state["retagged_chunks"], run.state["retagged_law_chunks"] = await write_ontology(run.conn, new.rows)
    run.state["skipped_terms"] = new.existing + len(new.overlapping)
    run.state["overlapping_terms"] = new.overlapping
    return len(new.rows)
