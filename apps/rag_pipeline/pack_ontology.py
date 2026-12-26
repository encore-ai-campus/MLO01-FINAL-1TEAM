"""Add the pack's terms and change affected index fields in the same transaction."""
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace

from rag_pipeline.chunk_history import row_count
from rag_pipeline.index_dictionary import IndexDictionary, acl_subset, combined_version, lock_dictionary
from rag_pipeline.pack_database import InstallError, insert_rows
from rag_pipeline.pack_kind import Run
from rag_pipeline.retag_chunks import SCAN_PREFETCH, changed_chunks, look_again
from rag_pipeline.retag_sql import LAW_UPDATE, doc_update
from rag_shared.policy.protection import withheld
from rag_shared.term_overlap import find_overlap
from rag_shared.tokenize import dictionary_match_key, tsv_source

CONCEPT = ("concept_id", "dict_version", "schema_version", "canonical_term", "synonyms", "term_type", "dept_owner",
           "parent_concept_id", "related_doc_ids", "description", "knowledge_pack", "source_type", "source_doc_id",
           "security_level", "allowed_depts", "status", "is_active")
PRIVILEGES = {
    ("ontology_concept", "SELECT"): CONCEPT,
    ("ontology_concept", "INSERT"): CONCEPT,
    ("department", "SELECT"): ("dept_code", "is_active"),
    ("document", "SELECT"): ("doc_id", "title", "knowledge_pack", "security_level", "allowed_depts", "current_version_id"),
    ("document_version", "SELECT"): ("version_id", "doc_id", "raw_markdown"),
    ("chunk", "SELECT"): ("chunk_id", "version_id", "doc_id", "section_path", "content", "tsv", "concept_ids"),
    ("law_chunk", "SELECT"): ("law_chunk_id", "law_version_id", "section_path", "content", "tsv"),
    ("law_reference", "SELECT"): ("law_version_id", "title"),
    ("chunk", "UPDATE"): ("tsv", "concept_ids", "applied_dict_version"),
    ("law_chunk", "UPDATE"): ("tsv",),
}


@dataclass(frozen=True)
class NewTerms:
    """팩의 용어를 지금 사전과 견준 것. 회사가 이미 가진 용어는 건드리지 않음."""
    rows: list[dict]  # 넣을 용어, 상위가 먼저
    existing: int  # 같은 번호가 있음
    overlapping: list[str]  # 열람 범위가 같은 켜진 용어와 표기가 겹침
    restricted: int = 0  # 회사가 닫았거나 좁힌 출처 문서를 따라 끄거나 좁힌 수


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
            raise InstallError(f"{row['concept_id']}: concept parent is absent from the target and earlier pack rows: {parent}")
        row["parent_concept_id"] = None


async def _linked_documents(conn, concepts, arriving: Mapping[str, dict]) -> dict[str, dict]:
    """출처 · 관련 문서의 지금 값(`arriving` 은 이 팩이 곧 넣을 문서). 행을 잠가 등급이 사이에 바뀌지 않게."""
    ids = {ref for row in concepts for ref in (*row["related_doc_ids"], row["source_doc_id"]) if ref}
    docs = {key: arriving[key] for key in ids & arriving.keys()} | {r["doc_id"]: dict(r) for r in await conn.fetch("""
        SELECT doc_id,knowledge_pack,security_level,allowed_depts,current_version_id
        FROM document WHERE doc_id=ANY($1::text[]) ORDER BY doc_id FOR SHARE
    """, list(ids))}
    for row in concepts:
        if missing := {*row["related_doc_ids"], row["source_doc_id"]} - docs.keys() - {None}:
            raise InstallError(f"{row['concept_id']}: missing source or related documents: {', '.join(sorted(missing))}")
    return docs


def _fits_access(row: dict, source: dict) -> bool:
    return row["security_level"] <= source["security_level"] and acl_subset(row["allowed_depts"], source["allowed_depts"])


def _follow_source(row: dict, source: dict) -> bool:
    """회사가 바꾼 출처 문서를 따라 용어를 끄거나 좁힘. 용어가 먼저 있었으면 DB 트리거(`fn_sync_doc_acl_to_semantics`)가 했을 모양이고,
    그 뒤로는 트리거가 문서를 따라가게 함. 바꿨으면 참."""
    if withheld(source["security_level"]) or source["current_version_id"] is None:
        changes = {"is_active": False}
    elif not _fits_access(row, source):
        changes = {"security_level": source["security_level"], "allowed_depts": list(source["allowed_depts"])}
    else:
        return False
    before = dict(row)
    row.update(changes)
    return row != before


def _follow_sources(rows: list[dict], docs: Mapping[str, dict], arriving: Collection[str]) -> int:
    """출처를 따라 바꾼 용어의 수. 이 팩이 넣을 문서보다 넓은 용어는 팩의 잘못이라 멈춤."""
    for row in rows:
        source = row["source_doc_id"]
        if source in arriving and not (_fits_access(row, docs[source]) and docs[source]["knowledge_pack"] in ("base", row["knowledge_pack"])):
            raise InstallError(f"{row['concept_id']}: open to more readers than its source document {source}")
    return sum(_follow_source(row, docs[row["source_doc_id"]]) for row in rows if row["source_doc_id"] and row["source_doc_id"] not in arriving)


async def new_terms(run: Run, arriving: Mapping[str, dict], others: Collection[str]) -> NewTerms:
    """넣을 용어를 고르고, 그 용어의 상위와 출처 문서를 모두 봄. 사전을 혼자 잠근 트랜잭션 안에서."""
    conn = run.conn
    if not await conn.fetchval("SELECT has_any_column_privilege('public.document', 'UPDATE')"):
        raise InstallError("document row locking requires an effective column UPDATE grant")
    new, stored = await _skip_known(conn, run.pack.concepts)
    _link(run, new, stored, others)
    new = replace(new, restricted=_follow_sources(new.rows, await _linked_documents(conn, new.rows, arriving), arriving))
    active = await conn.fetch("SELECT dict_version FROM ontology_concept WHERE status = 'approved' AND is_active")
    try:
        combined_version([*active, *_used(new.rows)])
    except ValueError as exc:
        raise InstallError("combined applied dictionary version exceeds 32 characters") from exc
    return new


def _used(rows) -> list[dict]:
    return [row for row in rows if row["status"] == "approved" and row["is_active"]]


async def _retag_batches(conn, dictionary, changed, *, law):
    updates = []
    async for row, title, acl in changed_chunks(conn, changed, law=law):
        source = tsv_source(title, row["section_path"], row["content"])
        item = {"id": row["law_chunk_id" if law else "chunk_id"], "source": source}
        if not law:
            item["concepts"] = dictionary.concepts(source, *acl)
        updates.append(item)
        if len(updates) >= SCAN_PREFETCH:
            yield json.dumps(updates)
            updates.clear()
    if updates:
        yield json.dumps(updates)


async def _retag(conn, dictionary, changed, *, dict_version, law):
    update, args = (LAW_UPDATE, ()) if law else (doc_update("chunk"), (dict_version,))
    return sum([row_count(await conn.execute(update, batch, *args)) async for batch in _retag_batches(conn, dictionary, changed, law=law)])


async def _retag_ontology(conn, pending):
    active = _used(pending)
    changed = {dictionary_match_key(term) for row in active
               for term in (row["canonical_term"], *row["synonyms"])} - {""}
    if not changed:
        return 0, 0
    dictionary = await IndexDictionary.load(conn)
    stamp = pending[0]["dict_version"]
    return (await _retag(conn, dictionary, changed, dict_version=stamp, law=False),
            await _retag(conn, dictionary, changed, dict_version=stamp, law=True))


async def write_ontology(conn, pending):
    await insert_rows(conn, "ontology_concept", CONCEPT, pending)
    written = await _retag_ontology(conn, pending)
    await look_again(conn)
    return written


async def check_terms(run: Run, arriving: Mapping[str, dict], others: Collection[str]) -> bool:
    """쓰기 전에 충돌을 봄. 새로 넣을 용어가 있으면 참."""
    return bool((await new_terms(run, arriving, others)).rows)


async def write_terms(run: Run, others: Collection[str]) -> int:
    await lock_dictionary(run.conn, shared=False)
    new = await new_terms(run, {}, others)
    if new.rows:
        run.state["retagged_chunks"], run.state["retagged_law_chunks"] = await write_ontology(run.conn, new.rows)
    run.state["skipped_terms"] = new.existing + len(new.overlapping)
    run.state["overlapping_terms"] = new.overlapping
    if new.restricted:
        run.state["restricted_terms"] = new.restricted
    return len(new.rows)
