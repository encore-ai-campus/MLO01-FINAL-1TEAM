"""Add an ontology snapshot and change affected index fields in the same transaction."""
import json
import os

from rag_pipeline.chunk_history import row_count
from rag_pipeline.index_dictionary import IndexDictionary, acl_subset, combined_version, lock_dictionary
from rag_pipeline.jobs.sweep import look_again
from rag_pipeline.pack_database import InstallError, Kind, Run, check_permissions, column_list, insert_rows
from rag_pipeline.retag_chunks import SCAN_PREFETCH, changed_chunks
from rag_pipeline.retag_sql import DOC_HAS_DIFF, LAW_HAS_DIFF, LAW_UPDATE, doc_update
from rag_shared.current_version import today_kst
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


async def pending_concepts(conn, pack) -> list[dict]:
    if not await conn.fetchval("SELECT has_any_column_privilege('public.document', 'UPDATE')"):
        raise InstallError("document row locking requires an effective column UPDATE grant")
    concepts = pack.concepts
    version = concepts[0]["dict_version"]
    by_id = {r["concept_id"]: dict(r) for r in await conn.fetch(f"SELECT {column_list(CONCEPT)} FROM ontology_concept")}
    same_version = {key for key, row in by_id.items() if row["dict_version"] == version}
    if same_version and same_version != {r["concept_id"] for r in concepts}:
        raise InstallError("dictionary version already identifies a different snapshot")

    ref_ids = {ref for row in concepts for ref in row["related_doc_ids"]}
    sources = {row["source_doc_id"] for row in concepts if row["source_doc_id"]}
    docs = {r["doc_id"]: r for r in await conn.fetch("""
        SELECT d.doc_id,d.knowledge_pack,d.security_level,d.allowed_depts,
               v.version_status='active' AND (v.effective_to IS NULL OR v.effective_to >= $2::date) AS live
        FROM document d LEFT JOIN document_version v ON v.version_id=d.current_version_id AND v.doc_id=d.doc_id
        WHERE d.doc_id=ANY($1::text[]) ORDER BY d.doc_id FOR SHARE OF d
    """, list(ref_ids | sources), today_kst())}
    departments = {r["dept_code"] for r in await conn.fetch("SELECT dept_code FROM department WHERE is_active")}
    if ref_ids | sources != docs.keys():
        raise InstallError("concept references a missing source or related document")

    known, pending = set(by_id), []
    for row in concepts:
        parent = row["parent_concept_id"]
        if parent and parent not in known:
            raise InstallError("concept parent is absent from the target and earlier pack rows")
        if row["dept_owner"] not in departments or not set(row["allowed_depts"]) <= departments | {"PUBLIC", "ALL_EMP"}:
            raise InstallError("concept references an unknown or inactive department")
        if source := docs.get(row["source_doc_id"]):
            if (not source["live"] or source["security_level"] == "A"
                    or row["security_level"] > source["security_level"]
                    or source["knowledge_pack"] not in ("base", row["knowledge_pack"])
                    or not acl_subset(row["allowed_depts"], source["allowed_depts"])):
                raise InstallError("concept exceeds the current source document grade or ACL")
        old = by_id.get(row["concept_id"])
        if old is not None:
            if row != old:
                raise InstallError("concept identifier already exists with different content")
        else:
            # Separate concept IDs can expose the same term to different readers.
            pending.append(row)
        known.add(row["concept_id"])
    try:
        combined_version(r for r in [*by_id.values(), *pending] if r["status"] == "approved" and r["is_active"])
    except ValueError as exc:
        raise InstallError("combined applied dictionary version exceeds 32 characters") from exc
    return pending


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
    active = [row for row in pending if row["status"] == "approved" and row["is_active"]]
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


async def _check(run: Run) -> set[str]:
    async with run.conn.transaction():
        await lock_dictionary(run.conn, shared=False)
        pending = await pending_concepts(run.conn, run.pack)
        await retag_ontology(run.conn, pending, preview=True)
    return {"terms"} if pending else set()


async def _write(run: Run, concepts, vectors) -> int:
    await lock_dictionary(run.conn, shared=False)
    if new := await pending_concepts(run.conn, run.pack):
        run.state["retagged_chunks"], run.state["retagged_law_chunks"] = await write_ontology(run.conn, new)
    return len(new)


KIND = Kind(units=lambda pack: {"terms": pack.concepts}, privileges=lambda pack: PRIVILEGES, check=_check, texts=lambda pack, concepts: [], write=_write)
