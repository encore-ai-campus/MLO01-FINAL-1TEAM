"""복원(`restore` · `rollback` · `reactivate`)과 검수 승인(`approve`) 작업 처리."""
import asyncio
from datetime import timedelta

from rag_pipeline.chunk_history import (demote_version_chunks, promote_version_chunks,
                                        retag_current_version_chunks)
from rag_pipeline.document_archive import ARCHIVE_IO_TIMEOUT_S, VERSIONS_SQL, archive_chunks
from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.index_profile import settle
from rag_pipeline.publish import ChunkOwner, insert_chunks, link_replaced, point_to_version
from rag_pipeline.restore_request import RestoreRequest
from rag_pipeline.server_check import ARCHIVE
from rag_pipeline.storage import (
    StorageAddressError,
    StorageContentError,
    StorageError,
    StorageNotFoundError,
    VersionRef,
    store_error_code,
)
from rag_shared.chunking import Chunk
from rag_shared.embed_tokens import count_embed_tokens
from rag_shared.embedding import embed_text
from rag_shared.engine_health import EMBEDDING
from rag_shared.index_lock import lock_index_profile
from rag_shared.policy import ACCESS_KEYS, restored_access
from rag_shared.review_tasks import Decision, DocTask, close_task, refresh_flags
from rag_shared.source_check import CLASSIFICATION_METHODS, DOC_TYPES, approval_scope_fits, is_valid_title, validate_header_fields
from rag_shared.version_header import own_header


def _job_error(code: str) -> Exception:
    from rag_pipeline.worker import JobError
    return JobError(code)


def _today_kst():
    # 테스트(test_pipeline_management.py)가 worker.today_kst 를 monkeypatch 하므로 worker 쪽 참조를 유지
    from rag_pipeline import worker as worker_mod
    return worker_mod.today_kst()


async def restore_state(conn, job, request: RestoreRequest):
    # last_published_version_id 는 칸이 없는 DB(증분 20261226_03 전)에서도 NULL 로 읽힘
    doc = await conn.fetchrow("""
        SELECT doc_id, current_version_id, (to_jsonb(document) ->> 'last_published_version_id')::uuid AS last_published_version_id, title, doc_type, source_tier, sync_quarter,
               dept_owner, security_level, allowed_depts,
               knowledge_pack, is_discoverable, is_admin_review_needed, review_reason
        FROM document WHERE doc_id=$1 FOR UPDATE
    """, job.doc_id)
    if doc is None:
        raise _job_error("SKIP:STATE_CHANGED")
    target = await conn.fetchrow("""
        SELECT version_id, doc_version, version_status, effective_from, sync_quarter, pii_purged_at,
               chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, raw_markdown, content_hash
        FROM document_version WHERE doc_id=$1 AND version_id=$2 FOR UPDATE
    """, job.doc_id, job.target_version_id)
    # 승인은 DB 에 저장된 글만 쓰므로 원본을 폐기한 판도 됨(16차 250줄). 되돌리기 · 되살리기는 안 됨
    purged = target and target["pii_purged_at"] is not None
    if purged and request.kind != "approve":
        raise _job_error("SKIP:PII_PURGED")
    if not request.allows(doc, await conn.fetch(VERSIONS_SQL, job.doc_id), target, _today_kst()):
        raise _job_error("SKIP:STATE_CHANGED")
    return doc, target


def restore_target_key(row) -> tuple:
    return (row["version_status"], row["pii_purged_at"], row["content_hash"], row["raw_markdown"])


def restore_header(raw_markdown: str | None, doc_id: str) -> dict:
    head = own_header(raw_markdown, doc_id)
    if not is_valid_title(head.get("title")):
        raise _job_error("DATA:ARCHIVE_INVALID")
    return head


def approve_header(raw_markdown: str | None, doc_id: str) -> dict:
    head = own_header(raw_markdown, doc_id)
    if head.get("classification_method") not in CLASSIFICATION_METHODS or validate_header_fields(head):
        raise _job_error("DATA:HEADER_INVALID")
    return head


async def narrow_access(conn, request: RestoreRequest, doc, head: dict):
    """이 판을 올린 뒤의 열람 값으로 바꾼 문서(그대로이거나 더 좁음). 청크 · 엣지를 만들기 전에, 문서를 잠근 트랜잭션에서.

    요청 때 알린 값과 다르면 하지 않음. 이 계정은 열람 값을 못 쓰므로 좁히기만 하는 DB 함수로 바꿈(증분 20261226_03, 부르는 곳은 여기뿐)."""
    after = restored_access(request.kind, doc, request.version_id, head)
    if after is None or after != request.after:
        raise _job_error("SKIP:STATE_CHANGED")
    if any(doc[key] != after[key] for key in ACCESS_KEYS):
        await conn.execute("SELECT public.fn_narrow_document_access($1, $2, $3)", doc["doc_id"], after["security_level"], after["allowed_depts"])
    return {**doc, **after}


async def finish_approve(worker, conn, job, request: RestoreRequest, doc, target, head: dict, vid) -> None:
    if not isinstance(target["sync_quarter"], str) or not target["sync_quarter"]:
        raise _job_error("DATA:HEADER_INVALID")
    if request.current_id is not None:
        await conn.execute(
            "UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1",
            request.current_id, target["effective_from"] - timedelta(days=1),
        )
        await demote_version_chunks(conn, job.doc_id, request.current_id)
    await conn.execute("UPDATE document_version SET version_status = 'active' WHERE version_id = $1", vid)
    updated_doc = {**doc, "title": head["title"], "knowledge_pack": head["knowledge_pack"]}
    await point_to_version(conn, vid, head, target["sync_quarter"])
    await link_replaced(conn, head, updated_doc, job.trace_id)
    await promote_version_chunks(conn, job.doc_id, vid, head, updated_doc)
    await worker._edges(conn, head, vid, updated_doc)
    await close_task(conn, DocTask("doc_classify", job.doc_id, vid), Decision("approved", request.requested_by))
    await refresh_flags(conn, job.doc_id)
    await worker._finish(conn, job, "done", None, vid)


async def finish_restore(worker, conn, job, request: RestoreRequest, doc, target, head: dict, vid) -> None:
    if request.kind == "rollback":
        await conn.execute("UPDATE document_version SET version_status='archived', effective_to=$2 WHERE version_id=$1",
                           request.current_id, _today_kst())
        await demote_version_chunks(conn, job.doc_id, request.current_id)
    await conn.execute("UPDATE document_version SET version_status='active', effective_to=$2 WHERE version_id=$1",
                       vid, request.end)
    doc_type = head.get("doc_type") if head.get("doc_type") in DOC_TYPES else doc["doc_type"]
    raw_tier = head.get("source_tier")
    source_tier = raw_tier if isinstance(raw_tier, int) and not isinstance(raw_tier, bool) and raw_tier in (1, 2) else doc["source_tier"]
    raw_quarter = target["sync_quarter"]
    sync_quarter = raw_quarter if isinstance(raw_quarter, str) and raw_quarter else doc["sync_quarter"]
    await conn.execute(
        "UPDATE document SET current_version_id=$2, title=$3, doc_type=$4, source_tier=$5, sync_quarter=$6 WHERE doc_id=$1",
        job.doc_id, vid, head["title"], doc_type, source_tier, sync_quarter,
    )
    updated_doc = {
        **doc,
        "title": head["title"],
        "doc_type": doc_type,
        "source_tier": source_tier,
        "sync_quarter": sync_quarter,
    }
    await worker._edges(conn, head, vid, updated_doc)
    await worker._finish(conn, job, "done", None, vid)


async def run_restore(worker, conn, job) -> None:
    try:
        request = RestoreRequest.parse(job)
    except ValueError:
        raise _job_error("DATA:RESTORE_REQUEST") from None
    vid = job.target_version_id
    # 먼저 잠그고 확인: chunk_history / chunk 에 청크가 있으면 S3·임베딩 없이 한 트랜잭션에서 승격·재태깅한다.
    async with conn.transaction():
        await lock_dictionary(conn)
        doc, target = await restore_state(conn, job, request)
        if hook := worker.hooks.get("in_restore_lock"):
            await hook(conn, job, target)
        in_history = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM chunk_history WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
        )
        in_chunk = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM chunk WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
        )
        if request.kind == "approve":
            if in_history and in_chunk:
                raise _job_error("SKIP:STATE_CHANGED")
            if not in_history:
                raise _job_error("DATA:CHUNKS_MISSING")
            head = approve_header(target["raw_markdown"], job.doc_id)
            if not approval_scope_fits(doc, head):  # 접수 판정 전에 들어온 작업 · 접수(앞 4,096자)와 머리말 읽기 차이
                raise _job_error("SKIP:STATE_CHANGED")
            await finish_approve(worker, conn, job, request, doc, target, head, vid)
            return
        if in_history or in_chunk:
            if in_history and in_chunk:
                raise _job_error("SKIP:STATE_CHANGED")
            head = restore_header(target["raw_markdown"], job.doc_id)
            doc = await narrow_access(conn, request, doc, head)
            if in_history:
                await promote_version_chunks(conn, job.doc_id, vid, head, doc)
            else:
                await retag_current_version_chunks(conn, job.doc_id, vid, head, doc)
            await finish_restore(worker, conn, job, request, doc, target, head, vid)
            return

    if worker.archive_store is None:
        raise _job_error("OPS:ARCHIVE_UNCONFIGURED")

    if not target["chunk_archive_uri"]:
        raise _job_error("DATA:ARCHIVE_MISSING")
    if not (target["chunk_archive_version_id"] and target["chunk_archive_sha256"]):
        raise _job_error("SKIP:ARCHIVE_UNPINNED")
    if not worker.archive_store.matches_uri(vid, target["chunk_archive_uri"]):
        raise _job_error("DATA:ARCHIVE_INVALID")
    read_pin = (target["chunk_archive_uri"], target["chunk_archive_version_id"], target["chunk_archive_sha256"])
    ref = VersionRef(target["chunk_archive_uri"], target["chunk_archive_version_id"])
    io_timeout = ARCHIVE_IO_TIMEOUT_S if getattr(worker, "archive_io_timeout_s", None) is None else worker.archive_io_timeout_s
    # 승인과, 조각이 DB 에 있는 되돌리기는 위에서 끝남: 두 서버를 쓰지 않음
    worker.servers.require(ARCHIVE)
    worker.servers.require(EMBEDDING)
    try:
        async with asyncio.timeout(io_timeout):
            raw_archive = await asyncio.to_thread(
                worker.archive_store.read_pinned, ref, target["chunk_archive_sha256"],
            )
        head = restore_header(target["raw_markdown"], job.doc_id)
        archived = archive_chunks(raw_archive, vid, job.doc_id, target["doc_version"])
        chunks = tuple(
            Chunk(c["chunk_id"], c["section_path"], c["content"],
                  embed_text(head["title"], head.get("chapter_id"), head.get("chapter_name"), c["section_path"], c["content"]))
            for c in archived
        )
    except StorageNotFoundError:
        raise _job_error("DATA:ARCHIVE_MISSING") from None
    except (StorageError, TimeoutError) as exc:
        raise _job_error(store_error_code(exc)) from None
    except (StorageContentError, StorageAddressError, ValueError, KeyError, TypeError, RecursionError):
        raise _job_error("DATA:ARCHIVE_INVALID") from None
    if any(count_embed_tokens(worker.tok, chunk.embed_text) > worker.embed_max_tokens for chunk in chunks):
        raise _job_error("DATA:EMBED_TOKEN_LIMIT")
    vectors: dict[str, list[float]] = {}
    await worker._embed(conn, chunks, vectors)
    if hook := worker.hooks.get("before_restore_commit"):
        await hook(conn, job, target)
    async with conn.transaction():
        await lock_dictionary(conn)
        await lock_index_profile(conn, shared=True)
        doc, ready = await restore_state(conn, job, request)
        if restore_target_key(ready) != restore_target_key(target):
            raise _job_error("SKIP:STATE_CHANGED")
        in_chunk = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM chunk WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
        )
        if in_chunk:
            raise _job_error("SKIP:STATE_CHANGED")
        doc = await narrow_access(conn, request, doc, head)
        in_history = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM chunk_history WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
        )
        if in_history:
            await promote_version_chunks(conn, job.doc_id, vid, head, doc)
        else:
            await settle(conn)
            ready_pin = (ready["chunk_archive_uri"], ready["chunk_archive_version_id"], ready["chunk_archive_sha256"])
            if ready_pin != read_pin:
                raise _job_error("SKIP:STATE_CHANGED")
            await insert_chunks(conn, ChunkOwner(job.doc_id, vid, head, doc), chunks, [vectors[c.embed_text] for c in chunks])
        await finish_restore(worker, conn, job, request, doc, ready, head, vid)
