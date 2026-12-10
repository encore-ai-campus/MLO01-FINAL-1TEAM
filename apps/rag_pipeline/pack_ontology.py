"""Add an ontology snapshot and change affected index fields in the same transaction."""
import json
import os

from rag_pipeline.index_dictionary import IndexDictionary, acl_subset, combined_version, version_index_inputs
from rag_pipeline.pack_database import InstallError, check_permissions, column_list, insert_rows
from rag_shared.current_version import today_kst
from rag_shared.tokenize import dictionary_match_key, tsv_source
from rag_shared.version_header import split_header

DEFAULT_ONTOLOGY_BATCH_SIZE = 256
DEFAULT_VERSION_PREFETCH = 64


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
    if await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM pipeline_checkpoint
            WHERE pipeline_name LIKE 'external-pack:%' AND metadata_json->>'dictionary_version'=$1
              AND metadata_json->>'dictionary_sha256' IS DISTINCT FROM $2)
    """, version, pack.dictionary_sha256):
        raise InstallError("dictionary version already recorded with a different hash")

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


VERSION_SCAN = """
SELECT v.version_id, v.raw_markdown, d.title, d.knowledge_pack, d.allowed_depts, d.security_level
FROM document_version v JOIN document d ON d.doc_id=v.doc_id
WHERE EXISTS (SELECT 1 FROM chunk c WHERE c.version_id=v.version_id)
"""
DOC_SCAN = """
SELECT chunk_id, version_id, section_path, content FROM chunk ORDER BY chunk_id
"""
LAW_SCAN = """
SELECT c.law_chunk_id, c.section_path, c.content, v.title
FROM law_chunk c JOIN law_reference v ON v.law_version_id=c.law_version_id
ORDER BY c.law_chunk_id
"""
DOC_BATCH = "jsonb_to_recordset($1::jsonb) AS a(id varchar, source text, concepts text[])"
DOC_DIFF = """
c.chunk_id=a.id AND (c.tsv IS DISTINCT FROM to_tsvector('simple', a.source) OR c.concept_ids IS DISTINCT FROM a.concepts)
"""
DOC_HAS_DIFF = f"SELECT EXISTS (SELECT FROM chunk c, {DOC_BATCH} WHERE {DOC_DIFF})"
DOC_UPDATE = f"""
UPDATE chunk c SET tsv=to_tsvector('simple', a.source), concept_ids=a.concepts, applied_dict_version=$2
FROM {DOC_BATCH} WHERE {DOC_DIFF}
RETURNING c.chunk_id
"""
LAW_BATCH = "jsonb_to_recordset($1::jsonb) AS a(id varchar, source text)"
LAW_DIFF = "c.law_chunk_id=a.id AND c.tsv IS DISTINCT FROM to_tsvector('simple', a.source)"
LAW_HAS_DIFF = f"SELECT EXISTS (SELECT FROM law_chunk c, {LAW_BATCH} WHERE {LAW_DIFF})"
LAW_UPDATE = f"""
UPDATE law_chunk c SET tsv=to_tsvector('simple', a.source)
FROM {LAW_BATCH} WHERE {LAW_DIFF}
RETURNING c.law_chunk_id
"""


async def retag_batches(conn, dictionary, changed, *, law, batch_size: int | None = None):
    size = _ontology_batch_size() if batch_size is None else batch_size
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise InstallError("RAG_PACK_ONTOLOGY_BATCH_SIZE must be a positive integer")
    updates = []
    versions = {}
    if not law:
        async for version in conn.cursor(VERSION_SCAN, prefetch=DEFAULT_VERSION_PREFETCH):
            head, _ = split_header(version["raw_markdown"])
            versions[version["version_id"]] = version_index_inputs(head, version, pending=False)
    async for row in conn.cursor(LAW_SCAN if law else DOC_SCAN, prefetch=size):
        title, acl = (row["title"], None) if law else versions[row["version_id"]]
        text = dictionary_match_key("\n".join((title, row["section_path"], row["content"])))
        if not any(term in text for term in changed):
            continue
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
    table, has_diff, update = ("law_chunk", LAW_HAS_DIFF, LAW_UPDATE) if law else ("chunk", DOC_HAS_DIFF, DOC_UPDATE)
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
        count += len(await conn.fetch(update, batch, *args))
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
    return await retag_ontology(conn, pending)
