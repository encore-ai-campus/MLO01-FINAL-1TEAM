"""지식 팩을 넣기: 용어가 가리키는 문서 → 용어 → 나머지 문서. 회사가 이미 가진 문서와 용어는 건드리지 않음.

용어를 넣으면 그 용어가 든 청크의 색인을 다시 쓰므로, 용어가 가리키는 문서만 앞에 두면 다시 쓸 청크가 적음.
"""
from collections.abc import Collection, Mapping
from datetime import date, datetime
from typing import Any

from rag_pipeline.chunk_history import row_count
from rag_pipeline.index_dictionary import INDEX_COLUMNS, lock_dictionary
from rag_pipeline.index_profile import settle
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_departments import check_map
from rag_pipeline.pack_kind import Kind, Run
from rag_pipeline.pack_model import Pack, PackDocument
from rag_pipeline.pack_ontology import PRIVILEGES as TERM_PRIVILEGES
from rag_pipeline.pack_ontology import check_terms, write_terms
from rag_pipeline.publish import ChunkOwner, NewVersion, insert_chunks, insert_document, insert_version, point_to_version, version_head
from rag_pipeline.reservation_locks import lock_document_id
from rag_shared.current_version import KST, quarter, today_kst
from rag_shared.index_lock import lock_index_profile
from rag_shared.source_check import ID_PREFIX, WHOLE, security_level
from rag_shared.source_header import LINK_KEYS

TERMS = "terms"  # 용어 단위의 이름. 문서 번호는 대문자라 겹치지 않음
DOCUMENT = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "dept_owner", "allowed_depts", "security_level", "classification_method",
            "sync_quarter", "is_admin_review_needed", "review_reason")
DOCUMENT_PRIVILEGES = {
    ("department", "SELECT"): ("dept_code", "is_active"),
    ("ontology_concept", "SELECT"): INDEX_COLUMNS,
    ("pipeline_job", "SELECT"): ("doc_lineage_key",),
    ("document", "SELECT"): ("doc_id", "title"),
    ("document", "INSERT"): DOCUMENT,
    ("document", "UPDATE"): ("current_version_id", "title", "doc_type", "source_tier", "knowledge_pack", "classification_method", "sync_quarter",
                             "is_abandoned", "abandoned_at"),
    ("document_version", "SELECT"): ("doc_id", "content_hash", "source_intake_id", "version_id", "raw_markdown"),
    ("document_version", "INSERT"): ("version_id", "doc_id", "doc_version", "sync_quarter", "source_origin", "source_intake_id", "uploaded_by",
                                     "raw_markdown", "pii_masked_count", "content_hash", "version_status", "effective_from", "effective_to",
                                     "source_org", "source_url"),
    ("chunk", "INSERT"): ("chunk_id", "doc_id", "version_id", "chunk_index", "section_path", "content", "tsv", "embedding", "concept_ids",
                          "applied_dict_version"),
    ("knowledge_assertion", "SELECT"): ("assertion_id", "relation_type", "subject_key", "object_key", "evidence_version_id", "is_active", "source_doc_id",
                                        "source_type", "status", "approved_by", "approved_at", "created_at", "object_reference_code"),
    ("law_reference", "SELECT"): ("doc_code", "title", "status"),  # 본문이 가리키는 법령(`law_links`)
    ("pipeline_checkpoint", "SELECT"): ("pipeline_name", "metadata_json"),
    ("chunk", "SELECT"): ("version_id",),
    ("chunk_history", "SELECT"): ("version_id",),
    ("system_setting", "SELECT"): ("setting_key", "setting_value", "version"),
    ("knowledge_assertion", "INSERT"): ("relation_type", "subject_key", "subject_name", "object_key", "object_name", "object_reference_code", "source_doc_id",
                                        "evidence_version_id", "security_level", "allowed_depts", "source_type", "status", "is_active",
                                        "approved_by", "approved_at"),
    ("knowledge_assertion", "UPDATE"): ("status", "is_active", "approved_by", "approved_at"),
    # 등록된 충돌 쌍이 든 문서면 "다시 확인"을 엶(`graph_sync`)
    ("review_task", "SELECT"): ("task_type", "target_type", "target_id", "status"),
    ("review_task", "INSERT"): ("task_type", "target_type", "target_id", "target_dept_owner", "reason", "payload_json"),
    ("review_task", "UPDATE"): ("status", "decided_by", "decision_note", "decided_at"),
}
NUMBERED = tuple(f"{prefix}-" for prefix in ID_PREFIX.values())  # 업로드가 차례로 번호를 매기는 앞자리
# 번호는 같은데 팩의 판을 가진 적이 없는 회사 문서와, 아직 게시되지 않은 업로드가 잡아 둔 번호. 접수 기록이 없는 판이 하나라도 있으면
# 앞서 우리가 넣은 문서이고, 회사가 새 판을 올렸어도 같은 문서임
OTHER_SQL = """
SELECT p.doc_id FROM unnest($1::text[], $2::text[]) AS p(doc_id, content_hash)
WHERE NOT EXISTS (SELECT FROM document_version v
                  WHERE v.doc_id = p.doc_id AND (v.content_hash = p.content_hash OR v.source_intake_id IS NULL))
  AND (EXISTS (SELECT FROM document d WHERE d.doc_id = p.doc_id) OR EXISTS (SELECT FROM pipeline_job j WHERE j.doc_lineage_key = p.doc_id))
"""


def _units(pack: Pack) -> dict[str, Any]:
    """앞 묶음에는 용어가 가리키는 문서와 함께 업로드가 매기는 앞자리(`STD-FIN-`)마다 번호가 가장 큰 문서도 둠: 설치하는 동안 올린 새 문서는 가장 큰 번호 + 1 을 받으므로,
    아직 넣지 않은 팩의 번호를 회사가 가져가지 않음. 묶음 안에서는 번호가 큰 것부터."""
    linked = {ref for c in pack.concepts for ref in (*c["related_doc_ids"], c["source_doc_id"])}
    numbered = [doc.doc_id.rpartition("-") for doc in pack.docs if doc.doc_id.startswith(NUMBERED)]
    highest = {prefix: f"{prefix}-{tail}" for prefix, _, tail in sorted((n for n in numbered if n[2].isdecimal()), key=lambda n: int(n[2]))}
    first = linked.union(highest.values())
    docs = sorted(pack.docs, key=lambda doc: doc.doc_id, reverse=True)
    return ({doc.doc_id: doc for doc in docs if doc.doc_id in first} | ({TERMS: pack.concepts} if pack.concepts else {})
            | {doc.doc_id: doc for doc in docs if doc.doc_id not in first})


def _privileges(pack: Pack) -> dict[tuple[str, str], tuple[str, ...]]:
    needed: dict[tuple[str, str], tuple[str, ...]] = {}
    for used, privileges in ((pack.docs, DOCUMENT_PRIVILEGES), (pack.concepts, TERM_PRIVILEGES)):
        for key, columns in privileges.items() if used else ():
            needed[key] = tuple(dict.fromkeys((*needed.get(key, ()), *columns)))
    return needed


async def _check_departments(conn, pack: Pack) -> None:
    owned = [doc.meta for doc in pack.docs] + list(pack.concepts)
    used = {code for row in owned for code in (row["dept_owner"], *row["allowed_depts"])} - WHOLE.keys()
    known = {r["dept_code"] for r in await conn.fetch("SELECT dept_code FROM department WHERE is_active")}
    if used - known:
        raise InstallError(f"unknown or inactive departments (map them with RAG_PACK_DEPT_MAP): {', '.join(sorted(used - known))}")


async def _other_documents(conn, docs: Collection[PackDocument]) -> set[str]:
    return {r["doc_id"] for r in await conn.fetch(OTHER_SQL, [doc.doc_id for doc in docs], [doc.content_hash for doc in docs])}


def _others(run: Run) -> set[str]:
    """번호만 같은 회사의 다른 문서(먼저 설치한 팩이 알아낸 것까지). 이리로 가는 연결은 만들지 않음."""
    return {doc_id for state in (*run.required, run.state) for key in ("other_documents", "taken_documents") for doc_id in state.get(key, ())}


def _access(doc: PackDocument) -> dict[str, Any]:
    return {"security_level": security_level(doc.meta), "allowed_depts": doc.meta["allowed_depts"]}


async def _check(run: Run) -> set[str]:
    pack, done = run.pack, set(list(_units(run.pack))[:run.state["completed"]])
    async with run.conn.transaction():
        await lock_dictionary(run.conn, shared=False)
        await check_map(run.conn, pack, run.state.get("dept_map") if run.state["changed_count"] else None)
        run.state["dept_map"] = pack.dept_map
        await _check_departments(run.conn, pack)
        waiting = [doc for doc in pack.docs if doc.doc_id not in done]
        found = "taken_documents" if run.state["completed"] else "other_documents"  # 아무것도 넣기 전이면 끌 연결이 없음
        if others := await _other_documents(run.conn, waiting):
            run.state[found] = sorted(others)
        stored = {r["doc_id"] for r in await run.conn.fetch("SELECT doc_id FROM document WHERE doc_id = ANY($1::text[])", [d.doc_id for d in waiting])}
        new = {doc.doc_id: doc for doc in waiting if doc.doc_id not in stored | _others(run)}
        arriving = {doc_id: {**doc.meta, **_access(doc)} for doc_id, doc in new.items()}
        pending = set(new)
        if pack.concepts and TERMS not in done:
            pending |= {TERMS} if await check_terms(run, arriving, _others(run)) else set()
    return pending


def _without(meta: Mapping[str, Any], others: Collection[str]) -> dict[str, Any]:
    """회사의 다른 문서로 가는 연결을 뺀 머리말. 판의 해시는 팩 원문의 것이라 그대로임."""
    kept = dict(meta)
    for key in LINK_KEYS:
        value = meta.get(key) or ""
        if isinstance(value, list):
            kept[key] = [ref for ref in value if ref not in others]
        elif value in others:
            kept[key] = ""
    return kept


async def _leave_other_document(run: Run, doc: PackDocument) -> None:
    """회사의 다른 문서는 그대로 둠. 설치를 시작한 뒤 회사가 가져간 번호면, 앞서 넣은 문서에서 그리로 가는 연결이 있으므로 끄고 수를 적음."""
    if doc.doc_id in (known := run.state.get("other_documents", [])):
        return
    run.state["other_documents"] = [*known, doc.doc_id]
    # shortcut: 앞서 넣은 문서의 머리말에는 연결이 남아 그 판을 되돌리면 다시 생김, 머리말을 고칠 권한이 생기면 함께 고침
    revoked = row_count(await run.conn.execute(
        "UPDATE knowledge_assertion SET status = 'revoked', is_active = FALSE, approved_by = NULL, approved_at = NULL"  # 사람이 거둔 것과 가름: 회사가 올린 판에서는 켜짐
        " WHERE is_active AND evidence_version_id = ANY($1::uuid[]) AND $2 IN (subject_key, object_key)", [d.version_id for d in run.pack.docs], doc.doc_id))
    if revoked:
        run.state["revoked_links"] = run.state.get("revoked_links", {}) | {doc.doc_id: revoked}


async def _write_document(run: Run, doc: PackDocument, vectors) -> int:
    conn, this_quarter = run.conn, quarter(datetime.now(KST))
    await lock_dictionary(conn)
    await lock_index_profile(conn, shared=True)
    await lock_document_id(conn, doc.doc_id)
    if is_other := doc.doc_id in _others(run) or bool(await _other_documents(conn, [doc])):
        await _leave_other_document(run, doc)
    if is_other or not await insert_document(conn, doc.meta, this_quarter):
        run.state["skipped_documents"] = run.state.get("skipped_documents", 0) + 1
        return 0
    if not vectors:
        raise InstallError("document disappeared after preflight; rerun the same pack")
    if not await settle(conn, run.pack.sizes):
        raise InstallError("the split sizes (setting index_profile) changed during the install; rerun the same pack")
    access = _access(doc)
    start = date.fromisoformat(doc.meta["effective_from"]) if doc.meta["effective_from"] else today_kst()
    head = version_head(_without(doc.meta, _others(run)), access, start)
    await insert_version(conn, NewVersion(doc.version_id, doc.doc_version, doc.content_hash, head, doc.body, this_quarter))
    await insert_chunks(conn, ChunkOwner(doc.doc_id, doc.version_id, head, head), doc.chunks, vectors)
    await point_to_version(conn, doc.version_id, head, this_quarter)
    await run.graph_sync.sync_rule_edges(conn, head, doc.version_id, access)
    return 1 + len(doc.chunks)


async def _write(run: Run, unit, vectors) -> int:
    return await (_write_document(run, unit, vectors) if isinstance(unit, PackDocument) else write_terms(run, _others(run)))


KIND = Kind(units=_units, privileges=_privileges, check=_check,
            texts=lambda pack, unit: [c.embed_text for c in unit.chunks] if isinstance(unit, PackDocument) else [], write=_write)
