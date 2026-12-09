"""문서 처리 워커(pipeline.md §4, v2.2 작업 표): 작업 하나를 가져와 원본 판을 읽고, 순수 함수(`process_document`)로 계획을 세우고,
임베딩을 계산하고, 게시를 한 트랜잭션에 반영하고, 같은 트랜잭션에서 작업 결과를 쓰고 작업 행을 지웁니다.

- 가져오기(§4.3): `SKIP LOCKED` 로 고르고, 전용 연결(세션)로 작업 잠금(2) · 계보 키 잠금(4)을 잡음. 둘 다 잡혀야 `processing`.
- 처리(§4.4): S3 판 읽기 · 체크섬(트랜잭션 없음) → 계획(읽기만) → 임베딩(몫 잠금 3, §4.8) → 게시 트랜잭션.
- 게시 트랜잭션(§4.4 ⑤): 문서 행 잠금 → 전제 다시 확인(다르면 되돌리고 다시 계획, 3번 뒤 `TEMP:PLAN_CONFLICT`) → 더 새 판이 있으면
  `SKIP:SUPERSEDED`(S3 판 순서) → 판 · 조각 · 포인터 · 메타 · 규칙 엣지 → 결과 행 + 작업 행 지움.
- 실패(§4.6): `DATA:*` · `OPS:*` 는 바로 `failed`, `TEMP:*` 는 작업 행을 `pending` + `attempt_count + 1` + `next_run_at` 으로 되돌리고
  잠금을 놓음(10초 · 1분 · 5분 뒤, 넘으면 `TEMP:RETRY_EXHAUSTED:<코드>`).

실행: `python -m rag_pipeline.worker`(상주 프로세스 하나, 동시 수는 `WORKER_CONCURRENCY`). `ingest` 와 `restore` 를 맡습니다.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

import asyncpg
import boto3
import openai
from botocore.config import Config as S3Config
from botocore.exceptions import BotoCoreError, ClientError

from rag_pipeline.chunk_history import (demote_version_chunks, promote_version_chunks,
                                        retag_current_version_chunks, watch_noncurrent_chunks)
from rag_pipeline.config import Config
from rag_pipeline.document_archive import (ARCHIVE_IO_TIMEOUT_S, VERSIONS_SQL, archive_chunks, archive_document,
                                           archive_uri, read_archive, require_versioning, watch_archives)
from rag_pipeline.restore_request import RestoreRequest
from rag_pipeline.reconcile import watch_reservations
from rag_pipeline.reservation_locks import JOB_LOCK, advisory_lock, try_advisory_lock, unlock_advisory
from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary, version_index_inputs
from rag_shared import logs
from rag_shared.chunking import Chunk
from rag_shared.current_version import KST, quarter, today_kst
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, count_embed_tokens
from rag_shared.embedding import OpenAIEmbeddingClient, embed_text
from rag_shared.processing import Branch, Previous, Processed, Source, process_document, read_source
from rag_shared.rule_edges import rule_edges
from rag_shared.source_check import DOC_TYPES, KNOWLEDGE_PACKS, TITLE_MAX, security_level
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import render_header, split_header

log = logging.getLogger(__name__)

RETRY_DELAYS_S = (10, 60, 300)  # 일시 오류 간격 · 횟수(§4.6 [제안: 백엔드])
PLAN_RETRIES = 3                 # 전제가 계속 바뀌면 이만큼 다시 계획한 뒤 TEMP:PLAN_CONFLICT
POLL_S = 1.0                     # 할 일이 없을 때 다시 보는 간격
CODE = re.compile(r"(DATA|SKIP|TEMP|OPS):[A-Za-z0-9_:.\-]+")  # 결과의 error_message 에 적는 낱말(§4.6: 코드만, 본문 · 값 · 예외 글 없음)

CLAIM_SQL = """
SELECT j.job_id, j.doc_lineage_key FROM pipeline_job j
WHERE j.job_status = 'pending' AND j.job_type IN ('ingest', 'restore')
  AND j.next_run_at <= now() AND NOT (j.job_id = ANY($1::uuid[]))
  AND NOT EXISTS (SELECT 1 FROM pipeline_job p                     -- 같은 계보에 처리 중이거나 먼저 온 대기 작업이 없음(불변식 9, §4.6)
                  WHERE p.doc_lineage_key = j.doc_lineage_key AND p.job_id <> j.job_id
                    AND (p.job_status = 'processing' OR (p.job_status = 'pending' AND (p.created_at, p.job_id) < (j.created_at, j.job_id))))
ORDER BY j.created_at, j.job_id
FOR UPDATE OF j SKIP LOCKED LIMIT 1"""

JOB_SQL = """
SELECT j.job_id, j.doc_lineage_key, j.attempt_count, j.trace_id, i.intake_id, i.object_uri, i.object_version_id, i.file_hash, i.uploaded_by,
       j.job_type, j.doc_id, j.target_version_id, j.restore_payload
FROM pipeline_job j LEFT JOIN document_intake i ON i.intake_id = j.intake_id WHERE j.job_id = $1"""  # 접수 기록이 없으면 OPS:INTAKE_MISSING



class JobError(Exception):
    """작업을 끝내거나 다시 시도할 까닭. `code` 는 `DATA:*`·`SKIP:*`·`TEMP:*`·`OPS:*`(§4.6)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class PlanChanged(Exception):
    """잠근 뒤 전제가 계획 때와 다름(§4.4 ⑤-2). 되돌리고 다시 계획."""


@dataclass
class Claimed:
    job_id: uuid.UUID
    lineage: str
    attempt_count: int
    trace_id: str | None
    intake_id: uuid.UUID | None  # 접수 기록이 없는 ingest 작업(있으면 안 됨)은 None → OPS:INTAKE_MISSING
    object_uri: str | None  # s3://<원천 버킷>/{doc_id}.md(v2.2 DDL 단일 키 규약)
    object_version: str | None
    file_hash: str | None
    uploaded_by: uuid.UUID | None
    started_at: datetime = field(default_factory=lambda: datetime.now(KST))
    job_type: str = "ingest"
    doc_id: str | None = None
    target_version_id: uuid.UUID | None = None
    restore_payload: str | None = None


@dataclass(frozen=True)
class State:
    """전제 다시 확인에 견주는 문서 상태(§4.4 ⑤-2). 문서가 없으면 `None`."""
    current_version_id: Any
    latest_content_hash: str
    used_versions: tuple[str, ...]
    pending_review_id: Any
    allowed_depts: tuple[str, ...]
    security_level: str
    dept_owner: str
    doc_type: str


async def read_state(conn, doc_id: str, *, lock: bool = False) -> tuple[State | None, Previous | None, dict | None]:
    """(견줄 상태, 처리 함수의 직전 상태, 문서 행). `lock` 이면 문서 행을 FOR UPDATE 로 잠금(경계 계약 1.4)."""
    doc = await conn.fetchrow("SELECT doc_id, title, doc_type, dept_owner, allowed_depts, security_level, classification_method,"
                              " current_version_id, is_admin_review_needed, review_reason FROM document WHERE doc_id = $1" + (" FOR UPDATE" if lock else ""), doc_id)
    if doc is None:
        return None, None, None
    versions = await conn.fetch("SELECT version_id, doc_version, content_hash, version_status FROM document_version WHERE doc_id = $1"
                                " ORDER BY fn_parse_doc_version_key(doc_version) DESC, created_at DESC", doc_id)
    latest = versions[0]["content_hash"] if versions else ""
    pending = next((v["version_id"] for v in versions if v["version_status"] == "pending_review"), None)
    state = State(doc["current_version_id"], latest, tuple(v["doc_version"] for v in versions), pending, tuple(doc["allowed_depts"]),
                  doc["security_level"], doc["dept_owner"], doc["doc_type"])
    prev = Previous(latest, doc["classification_method"], state.used_versions)
    return state, prev, dict(doc)


async def reusable_embeddings(conn, version_id) -> dict[str, list[float]]:
    """직전 현행 판 조각의 임베딩 입력 글 → 벡터(경계 계약 3.5, 같은 글이면 다시 계산하지 않음)."""
    if version_id is None:
        return {}
    raw = await conn.fetchval("SELECT raw_markdown FROM document_version WHERE version_id = $1", version_id)
    meta, _ = split_header(raw or "")
    rows = await conn.fetch("SELECT section_path, content, embedding::text AS e FROM chunk WHERE version_id = $1", version_id)
    return {embed_text(meta.get("title") or "", meta.get("chapter_id"), meta.get("chapter_name"), r["section_path"], r["content"]):
            json.loads(r["e"]) for r in rows}


def s3_order(s3, bucket: str, key: str) -> list[str]:
    """그 키의 판 ID, 새것부터(불변식 7: 순서의 기준은 원천 버킷의 판 순서). 목록은 끝 쪽까지 읽음(한 쪽 1,000판):
    목록에 없는 끝난 판은 새 판으로 보므로(_superseded), 옛 판이 뒤 쪽에 있으면 새 판이 건너뛰어짐."""
    pages = s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=key)
    return [v["VersionId"] for v in sorted((v for page in pages for v in page.get("Versions", []) if v["Key"] == key),
                                           key=lambda v: v["LastModified"], reverse=True)]


def _s3_code(e: Exception) -> str:
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code in ("NoSuchKey", "NoSuchVersion", "404"):
            return "DATA:SOURCE_MISSING"
        if code in ("AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
            return "OPS:S3_ACCESS"
        return "TEMP:S3_READ" if status >= 500 or not status else "OPS:S3_REQUEST"
    return "TEMP:S3_READ"  # 연결 · 시간 초과(BotoCoreError)


def _embed_code(e: Exception) -> str:
    if isinstance(e, openai.APITimeoutError):
        return "TEMP:EMBED_TIMEOUT"
    if isinstance(e, openai.APIConnectionError):
        return "TEMP:EMBED_CONNECT"
    if isinstance(e, openai.APIStatusError):
        return "TEMP:EMBED_5XX" if e.status_code >= 500 else "OPS:EMBED_REQUEST"
    return "OPS:EMBED_RESPONSE"  # 개수 · 차원 · NaN(ValueError): 응답 규격이 틀림


def _pg_code(e: Exception) -> str | None:
    if isinstance(e, (asyncpg.SerializationError, asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError,
                      asyncpg.PostgresConnectionError, asyncpg.InterfaceError, ConnectionError, OSError)):
        return "TEMP:DB"
    if isinstance(e, asyncpg.InsufficientPrivilegeError):
        return "OPS:PG_PERMISSION"
    return None


@dataclass
class Worker:
    pool: Any
    s3: Any
    embedder: Any  # embed_passages(texts) -> vectors
    tok: Any
    embed_slots: int = 1
    name: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}")
    hooks: dict = field(default_factory=dict)  # 시험용 훅: before_publish · classify · before_restore_commit · in_restore_lock
    embed_max_tokens: int = EMBED_MAX_TOKENS
    archive_bucket: str | None = None
    archive_s3: Any = None

    # --- ① 가져오기 ------------------------------------------------------------------------------------------
    async def claim(self, conn) -> Claimed | None:
        tried: list[uuid.UUID] = []
        for _ in range(20):
            held: list[tuple[int, str]] = []  # 잡은 세션 잠금. 이 아래에서 예외가 나면 트랜잭션을 닫은 뒤 풂(세션 잠금은 되돌림으로 풀리지 않음)
            try:
                async with conn.transaction():
                    row = await conn.fetchrow(CLAIM_SQL, tried)
                    if row is None:
                        return None
                    jid, lineage = row["job_id"], row["doc_lineage_key"]
                    for kind, key in ((JOB_LOCK, str(jid)), (4, lineage)):
                        if not await try_advisory_lock(conn, kind, key):
                            break
                        held.append((kind, key))
                    if len(held) == 2:
                        await conn.execute("UPDATE pipeline_job SET job_status = 'processing', locked_at = now(), locked_by = $2"
                                           " WHERE job_id = $1", jid, self.name)
                        r = await conn.fetchrow(JOB_SQL, jid)
                        return Claimed(jid, lineage, r["attempt_count"], r["trace_id"], r["intake_id"], r["object_uri"],
                                       r["object_version_id"], r["file_hash"], r["uploaded_by"],
                                       job_type=r["job_type"], doc_id=r["doc_id"], target_version_id=r["target_version_id"],
                                       restore_payload=r["restore_payload"])
            except BaseException:
                await self._unlock(conn, held)
                raise
            await self._unlock(conn, held)
            tried.append(jid)
        return None

    async def _unlock(self, conn, held: Sequence[tuple[int, str]]) -> None:
        if held and not conn.is_closed():
            for kind, key in held:
                await unlock_advisory(conn, kind, key)

    async def release(self, conn, job: Claimed) -> None:
        await self._unlock(conn, [(JOB_LOCK, str(job.job_id)), (4, job.lineage)])

    # --- 한 작업 ---------------------------------------------------------------------------------------------
    async def run_once(self, conn) -> bool:
        """할 일이 있었으면 True."""
        job = await self.claim(conn)
        if job is None:
            return False
        try:
            should_archive = await self.process(conn, job)
        finally:
            if not conn.is_closed():
                await self.release(conn, job)
        if should_archive and self.archive_bucket:
            await archive_document(conn, self.archive_s3, self.archive_bucket, job.lineage)
        return True

    async def process(self, conn, job: Claimed) -> bool:
        try:
            outcome = await self._restore(conn, job) if job.job_type == "restore" else await self._process(conn, job)
        except JobError as e:
            if e.code.startswith("TEMP:"):
                await self._retry(conn, job, e.code)
                return False
            outcome = ("skipped" if e.code.startswith("SKIP:") else "failed", e.code, None)
        except Exception as e:  # noqa: BLE001 — 처리 코드의 예외는 OPS(다시 하지 않음, §4.6)
            code = _pg_code(e)
            if code and code.startswith("TEMP:"):
                await self._retry(conn, job, code)
                return False
            log.error("처리하지 못한 예외", exc_info=True, extra={"event": "worker.error", "trace_id": job.trace_id,
                                                               "code": code or "OPS:UNEXPECTED"})
            outcome = ("failed", code or "OPS:UNEXPECTED", None)
        if outcome is not None:
            async with conn.transaction():
                await self._finish(conn, job, *outcome)
            return False
        return True

    async def _process(self, conn, job: Claimed) -> tuple[str, str | None, Any] | None:
        """끝 상태(결과, 코드, 판 ID)를 돌려주거나, 게시 트랜잭션 안에서 이미 끝냈으면 None."""
        if job.intake_id is None:  # 읽을 원본이 없음(접수 확정 없이 넣은 행). 다시 해도 같음
            raise JobError("OPS:INTAKE_MISSING")
        text, order = await self._read(job)
        source = read_source(text)
        doc_id = source.meta.get("doc_id") if source.has_header else None
        if doc_id is not None and doc_id != job.lineage:  # 계보 키는 문서 ID(단건 업로드). 머리말이 다른 ID 면 받지 않음
            raise JobError("DATA:DOC_ID_CHANGED")
        departments = {r["dept_code"]: r["is_active"] for r in await conn.fetch("SELECT dept_code, is_active FROM department")}
        vectors: dict[str, list[float]] = {}
        for _ in range(PLAN_RETRIES):
            state, prev, doc = await read_state(conn, job.lineage)
            if prev is not None:
                prev = Previous(prev.latest_content_hash, prev.classification_method, prev.used_versions,
                                embeddings=await reusable_embeddings(conn, state.current_version_id))
            p = process_document(source, prev, departments=departments, tok=self.tok, max_tokens=self.embed_max_tokens)
            kind = p.branch.kind
            if kind == "failed":
                return "failed", " ".join(p.branch.errors), None
            if kind == "skip":
                return "skipped", "SKIP:UNCHANGED", None
            if kind == "classify":
                p = await self._pending_plan(job, source, prev, departments)
                if p.branch.kind == "failed":
                    return "failed", " ".join(p.branch.errors), None
                if p.branch.kind == "skip":
                    return "skipped", "SKIP:UNCHANGED", None
            if kind == "retire":
                return "failed", "OPS:UNSUPPORTED_JOB", None
            if not p.chunks:  # 제목만 있는 문서(T14): 청크 0 이면 게시하지 않음
                return "failed", "DATA:EMPTY_BODY", None
            await self._embed(conn, p.compute, vectors)
            if hook := self.hooks.get("before_publish"):
                await hook(conn, job, p)
            try:
                async with conn.transaction():
                    await self._publish(conn, job, p, state, vectors, order)
                return None
            except PlanChanged:
                continue
        raise JobError("TEMP:PLAN_CONFLICT")

    async def _pending_plan(self, job, source, prev, departments) -> Processed:
        """내부 분류 결과만 받아 기존 검증·정제·청킹을 그대로 거칩니다."""
        classify = self.hooks.get("classify")
        if not classify:
            raise JobError("DATA:CLASSIFY_UNAVAILABLE")
        meta = await classify(job, source)
        if meta is None:
            raise JobError("DATA:CLASSIFY_UNAVAILABLE")
        if not isinstance(meta, Mapping):
            raise JobError("DATA:CLASSIFY_INVALID")
        confidence = meta.get("confidence_score")
        if (meta.get("doc_id") != job.lineage or meta.get("review_reason") not in ("low_confidence", "sensitive_dept")
                or type(confidence) not in (int, float) or not 0 <= confidence <= 1):
            raise JobError("DATA:CLASSIFY_INVALID")
        plan = process_document(Source(dict(meta), source.body, True), prev, departments=departments, tok=self.tok,
                                max_tokens=self.embed_max_tokens)
        return replace(plan, branch=Branch("stage_pending")) if plan.branch.kind in ("new_doc", "version_up") else plan

    async def _restore_state(self, conn, job, request, *, lock=False):
        doc = await conn.fetchrow("""
            SELECT doc_id, current_version_id, title, dept_owner, security_level, allowed_depts,
                   knowledge_pack, is_discoverable, is_admin_review_needed, review_reason
            FROM document WHERE doc_id=$1
        """ + (" FOR UPDATE" if lock else ""), job.doc_id)
        if doc is None:
            raise JobError("SKIP:STATE_CHANGED")
        target = await conn.fetchrow("""
            SELECT version_id, doc_version, version_status, effective_from, sync_quarter, pii_purged_at,
                   chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, raw_markdown, content_hash
            FROM document_version WHERE doc_id=$1 AND version_id=$2
        """ + (" FOR UPDATE" if lock else ""), job.doc_id, job.target_version_id)
        if target and target["pii_purged_at"] is not None:
            raise JobError("SKIP:PII_PURGED")
        if not request.allows(doc, await conn.fetch(VERSIONS_SQL, job.doc_id), target, today_kst()):
            raise JobError("SKIP:STATE_CHANGED")
        return doc, target

    @staticmethod
    def _restore_target_key(row) -> tuple:
        return (row["version_status"], row["pii_purged_at"], row["content_hash"], row["raw_markdown"])

    @staticmethod
    def _restore_header(raw_markdown: str | None, doc_id: str) -> dict:
        try:
            head, _ = split_header(raw_markdown or "")
        except (ValueError, RecursionError):
            raise JobError("DATA:ARCHIVE_INVALID") from None
        if head.get("doc_id") != doc_id or not isinstance(head.get("title"), str) or not head["title"]:
            raise JobError("DATA:ARCHIVE_INVALID")
        return head

    @staticmethod
    def _approve_header(raw_markdown: str | None, doc_id: str) -> dict:
        try:
            head, _ = split_header(raw_markdown or "")
        except (ValueError, RecursionError):
            raise JobError("DATA:HEADER_INVALID") from None
        title = head.get("title")
        tier = head.get("source_tier")
        method = head.get("classification_method")
        step_prev = head.get("step_prev")
        step_next = head.get("step_next")
        req_form = head.get("required_form_id")
        if (
            head.get("doc_id") != doc_id
            or not isinstance(title, str) or not title or len(title) > TITLE_MAX
            or head.get("doc_type") not in DOC_TYPES
            or type(tier) is not int or tier not in (1, 2)
            or head.get("knowledge_pack") not in KNOWLEDGE_PACKS
            or method not in ("manual_frontmatter", "auto_dict_rule")
            or (step_prev is not None and not (isinstance(step_prev, list) and all(isinstance(x, str) and x for x in step_prev)))
            or (step_next is not None and not (isinstance(step_next, list) and all(isinstance(x, str) and x for x in step_next)))
            or (req_form is not None and not isinstance(req_form, str))
        ):
            raise JobError("DATA:HEADER_INVALID")
        return head

    async def _apply_published_metadata(
        self, conn, doc_id: str, vid: uuid.UUID, meta: Mapping[str, Any], *,
        classification_method: str, sync_quarter: str,
    ) -> None:
        """게시(`_publish`)와 검수 승인(`_finish_approve`)이 함께 쓰는 문서 메타 · 포인터 · 버림 해제 갱신."""
        await conn.execute(
            "UPDATE document SET current_version_id = $2, title = $3, doc_type = $4, source_tier = $5,"
            " knowledge_pack = $6, classification_method = $7, sync_quarter = $8,"
            " is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = $1",
            doc_id, vid, meta["title"], meta["doc_type"], meta["source_tier"],
            meta["knowledge_pack"], classification_method, sync_quarter,
        )

    async def _finish_approve(self, conn, job: Claimed, request: RestoreRequest, doc, target, head: dict, vid) -> None:
        if not isinstance(target["sync_quarter"], str) or not target["sync_quarter"]:
            raise JobError("DATA:HEADER_INVALID")
        if request.current_id is not None:
            await conn.execute(
                "UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1",
                request.current_id, target["effective_from"] - timedelta(days=1),
            )
            await demote_version_chunks(conn, job.doc_id, request.current_id)
        await conn.execute("UPDATE document_version SET version_status = 'active' WHERE version_id = $1", vid)
        updated_doc = {**doc, "title": head["title"], "knowledge_pack": head["knowledge_pack"]}
        await self._apply_published_metadata(
            conn, job.doc_id, vid, head,
            classification_method=head["classification_method"],
            sync_quarter=target["sync_quarter"],
        )
        await promote_version_chunks(conn, job.doc_id, vid, head, updated_doc)
        await self._edges(conn, head, vid, updated_doc)
        await conn.execute(
            "UPDATE review_task SET status = 'approved', decided_by = $2, decided_at = NOW()"
            " WHERE task_type = 'doc_classify' AND status = 'pending'"
            "   AND ((target_type = 'document_version' AND target_id = $1)"
            "        OR (target_type = 'document' AND target_id = $3))",
            str(vid), request.requested_by, job.doc_id,
        )
        await self._set_review_flags(conn, updated_doc, None)
        await self._finish(conn, job, "done", None, vid)

    async def _finish_restore(self, conn, job: Claimed, request: RestoreRequest, doc, head: dict, vid) -> None:
        if request.kind == "rollback":
            await conn.execute("UPDATE document_version SET version_status='archived', effective_to=$2 WHERE version_id=$1",
                               request.current_id, today_kst())
            await demote_version_chunks(conn, job.doc_id, request.current_id)
        await conn.execute("UPDATE document_version SET version_status='active', effective_to=$2 WHERE version_id=$1",
                           vid, request.end)
        await conn.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", job.doc_id, vid)
        await self._edges(conn, head, vid, doc)
        await self._finish(conn, job, "done", None, vid)

    async def _restore(self, conn, job: Claimed) -> None:
        try:
            request = RestoreRequest.parse(job)
        except ValueError:
            raise JobError("DATA:RESTORE_REQUEST") from None
        vid = job.target_version_id
        # 먼저 잠그고 확인: chunk_history / chunk 에 청크가 있으면 S3·임베딩 없이 한 트랜잭션에서 승격·재태깅한다.
        async with conn.transaction():
            await lock_dictionary(conn)
            doc, target = await self._restore_state(conn, job, request, lock=True)
            if hook := self.hooks.get("in_restore_lock"):
                await hook(conn, job, target)
            in_history = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM chunk_history WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
            )
            in_chunk = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM chunk WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
            )
            if request.kind == "approve":
                if in_history and in_chunk:
                    raise JobError("SKIP:STATE_CHANGED")
                if not in_history:
                    raise JobError("DATA:CHUNKS_MISSING")
                head = self._approve_header(target["raw_markdown"], job.doc_id)
                await self._finish_approve(conn, job, request, doc, target, head, vid)
                return
            if in_history or in_chunk:
                if in_history and in_chunk:
                    raise JobError("SKIP:STATE_CHANGED")
                head = self._restore_header(target["raw_markdown"], job.doc_id)
                if in_history:
                    await promote_version_chunks(conn, job.doc_id, vid, head, doc)
                else:
                    await retag_current_version_chunks(conn, job.doc_id, vid, head, doc)
                await self._finish_restore(conn, job, request, doc, head, vid)
                return

        if not self.archive_bucket or self.archive_s3 is None:
            raise JobError("OPS:ARCHIVE_UNCONFIGURED")

        if not target["chunk_archive_uri"]:
            raise JobError("DATA:ARCHIVE_MISSING")
        if not (target["chunk_archive_version_id"] and target["chunk_archive_sha256"]):
            raise JobError("SKIP:ARCHIVE_UNPINNED")
        if target["chunk_archive_uri"] != archive_uri(self.archive_bucket, vid):
            raise JobError("DATA:ARCHIVE_INVALID")
        read_pin = (target["chunk_archive_uri"], target["chunk_archive_version_id"], target["chunk_archive_sha256"])
        try:
            async with asyncio.timeout(ARCHIVE_IO_TIMEOUT_S):
                stored = await asyncio.to_thread(read_archive, self.archive_s3, self.archive_bucket, vid,
                                                 target["chunk_archive_version_id"], target["chunk_archive_sha256"])
            head = self._restore_header(target["raw_markdown"], job.doc_id)
            archived = archive_chunks(stored.data, vid, job.doc_id, target["doc_version"])
            chunks = tuple(
                Chunk(c["chunk_id"], c["section_path"], c["content"],
                      embed_text(head["title"], head.get("chapter_id"), head.get("chapter_name"), c["section_path"], c["content"]))
                for c in archived
            )
        except ClientError as exc:
            code = _s3_code(exc)
            raise JobError("DATA:ARCHIVE_MISSING" if code == "DATA:SOURCE_MISSING" else code) from None
        except (BotoCoreError, TimeoutError):
            raise JobError("TEMP:S3_READ") from None
        except (ValueError, KeyError, TypeError, RecursionError):
            raise JobError("DATA:ARCHIVE_INVALID") from None
        if any(count_embed_tokens(self.tok, chunk.embed_text) > self.embed_max_tokens for chunk in chunks):
            raise JobError("DATA:EMBED_TOKEN_LIMIT")
        vectors: dict[str, list[float]] = {}
        await self._embed(conn, chunks, vectors)
        if hook := self.hooks.get("before_restore_commit"):
            await hook(conn, job, target)
        async with conn.transaction():
            await lock_dictionary(conn)
            doc, ready = await self._restore_state(conn, job, request, lock=True)
            if self._restore_target_key(ready) != self._restore_target_key(target):
                raise JobError("SKIP:STATE_CHANGED")
            in_chunk = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM chunk WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
            )
            if in_chunk:
                raise JobError("SKIP:STATE_CHANGED")
            in_history = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM chunk_history WHERE doc_id=$1 AND version_id=$2)", job.doc_id, vid
            )
            if in_history:
                await promote_version_chunks(conn, job.doc_id, vid, head, doc)
            else:
                ready_pin = (ready["chunk_archive_uri"], ready["chunk_archive_version_id"], ready["chunk_archive_sha256"])
                if ready_pin != read_pin:
                    raise JobError("SKIP:STATE_CHANGED")
                await self._insert_chunks(conn, job.doc_id, vid, head, chunks, vectors, document=doc)
            await self._finish_restore(conn, job, request, doc, head, vid)

    # --- ② 원본 읽기 -----------------------------------------------------------------------------------------
    async def _read(self, job: Claimed) -> tuple[str, list[str]]:
        bucket, _, key = job.object_uri.removeprefix("s3://").partition("/")
        if not job.object_uri.startswith("s3://") or not bucket or not key:
            raise JobError("OPS:BAD_OBJECT_URI")
        try:
            res = await asyncio.to_thread(self.s3.get_object, Bucket=bucket, Key=key, VersionId=job.object_version)
            data = await asyncio.to_thread(res["Body"].read)
            order = await asyncio.to_thread(s3_order, self.s3, bucket, key)
        except (ClientError, BotoCoreError) as e:
            raise JobError(_s3_code(e)) from None
        if hashlib.sha256(data).hexdigest() != job.file_hash:
            raise JobError("DATA:CHECKSUM_MISMATCH")
        try:
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            raise JobError("DATA:INVALID_VALUE:file") from None
        return text, order

    # --- ④ 임베딩 --------------------------------------------------------------------------------------------
    async def _embed(self, conn, chunks: Sequence[Chunk], vectors: dict[str, list[float]]) -> None:
        """새로 계산할 조각만(재사용은 `p.reuse`), 32개씩. 묶음마다 임베딩 몫(잠금 3, 1..C) 하나를 잡고 보냄(§4.8). 트랜잭션 없음."""
        todo = [c.embed_text for c in chunks if c.embed_text not in vectors]
        for i in range(0, len(todo), EMBED_BATCH):
            batch = todo[i:i + EMBED_BATCH]
            async with embedding_slot(conn, self.embed_slots):
                try:
                    got = await asyncio.to_thread(self.embedder.embed_passages, batch)
                except Exception as e:  # noqa: BLE001
                    raise JobError(_embed_code(e)) from None
            if len(got) != len(batch):
                raise JobError("OPS:EMBED_RESPONSE")
            vectors.update(zip(batch, got))

    # --- ⑤ 게시 ----------------------------------------------------------------------------------------------
    async def _publish(self, conn, job: Claimed, p: Processed, planned: State | None, vectors, order: Sequence[str]) -> None:
        await lock_dictionary(conn)
        meta, doc_id = p.meta, p.meta["doc_id"]
        pending = p.branch.kind == "stage_pending"
        method = "auto_dict_rule" if pending else "manual_frontmatter"
        if planned is None:  # 새 문서: 행을 넣고 잠금. 다른 쪽이 먼저 만들었으면 계획이 틀림(T5)
            created = await conn.fetchval(
                "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level,"
                " classification_method, sync_quarter, is_admin_review_needed, review_reason)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)"
                " ON CONFLICT (doc_id) DO NOTHING RETURNING doc_id", doc_id, meta["title"], meta["doc_type"], meta["source_tier"],
                meta["knowledge_pack"], meta["dept_owner"], meta["allowed_depts"], security_level(meta), method, quarter(datetime.now(KST)),
                pending, meta["review_reason"] if pending else None)
            if created is None:
                raise PlanChanged
        state, _, doc = await read_state(conn, doc_id, lock=True)
        if planned is not None and state != planned:
            raise PlanChanged
        if not pending and planned is not None and meta["dept_owner"] != doc["dept_owner"]:  # 경계 계약 1.2: 소관 부서는 관리 화면만
            return await self._finish(conn, job, "failed", "DATA:DEPT_OWNER_CHANGED", None)
        if await self._superseded(conn, job, order):
            return await self._finish(conn, job, "skipped", "SKIP:SUPERSEDED", None)
        today = today_kst()
        start = date.fromisoformat(meta["effective_from"]) if meta.get("effective_from") else today  # 표준 양식 · 벤치마크는 적재일(4.4)
        if not pending and state.current_version_id is not None:  # 개정: 이전 현행 archived + chunk_history 내리기, 종료일 = 새 시행일 - 1일(4.4)
            await conn.execute("UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1",
                               state.current_version_id, start - timedelta(days=1))
            await demote_version_chunks(conn, doc_id, state.current_version_id)
        if state.pending_review_id is not None:  # 더 새 판이 게시됨(4.3)
            await conn.execute("UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1", state.pending_review_id)
        vid = uuid.UUID(p.version_id)
        head = {**meta, "security_level": security_level(meta) if pending else doc["security_level"],
                "allowed_depts": meta["allowed_depts"] if pending else list(doc["allowed_depts"]),
                "effective_from": start.isoformat(), "classification_method": method,
                "confidence_score": meta["confidence_score"] if pending else 1.0,
                "review_reason": meta["review_reason"] if pending else None,
                "source_org": meta.get("source_org") or None, "source_url": meta.get("source_url") or None,
                "required_form_id": meta.get("required_form_id") or None}
        await conn.execute(
            "INSERT INTO document_version (version_id, doc_id, doc_version, sync_quarter, source_origin, source_intake_id, uploaded_by,"
            " raw_markdown, pii_masked_count, content_hash, version_status, effective_from, effective_to, source_org, source_url)"
            " VALUES ($1, $2, $3, $4, 'pipeline', $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)",
            vid, doc_id, p.doc_version, quarter(datetime.now(KST)), job.intake_id, job.uploaded_by, render_header(head) + p.body,
            sum(p.pii_counts.values()), p.content_hash, "pending_review" if pending else "active", start,
            date.fromisoformat(meta["effective_to"]) if meta.get("effective_to") else None, head["source_org"], head["source_url"])
        await self._insert_chunks(conn, doc_id, vid, head, p.chunks, vectors, p.reuse, pending=pending,
                                  table="chunk_history" if pending else "chunk")
        if pending:
            if planned is not None:
                await self._set_review_flags(conn, doc, meta["review_reason"])
            await self._finish(conn, job, "done", None, vid)
            return
        if state.pending_review_id is not None or doc["review_reason"] in ("low_confidence", "sensitive_dept"):
            await self._set_review_flags(conn, doc, None)
        await self._apply_published_metadata(
            conn, doc_id, vid, meta,
            classification_method="manual_frontmatter",
            sync_quarter=quarter(datetime.now(KST)),
        )
        await self._edges(conn, head, vid, doc)
        await self._finish(conn, job, "done", None, vid)

    async def _set_review_flags(self, conn, doc, classification_reason: str | None) -> None:
        """문서 행을 잠근 상태에서 분류 표시와 독립 분기 점검을 조정."""
        doc_id = doc["doc_id"]
        legacy_quarterly = doc["is_admin_review_needed"] and doc["review_reason"] == "quarterly_overdue"
        if legacy_quarterly:
            # Convert a core-era flag only when it is the sole record of the review.
            await conn.execute("""
                INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner)
                SELECT 'quarterly_overdue', 'document', $1::varchar, $2::varchar
                WHERE NOT EXISTS (
                    SELECT 1 FROM review_task
                    WHERE task_type='quarterly_overdue' AND target_type='document' AND target_id=$1
                )
                ON CONFLICT (task_type, target_type, target_id) WHERE status='pending' DO NOTHING
            """, doc_id, doc["dept_owner"])
        reason = classification_reason
        if reason is None and await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM review_task
                WHERE task_type='quarterly_overdue' AND target_type='document' AND target_id=$1 AND status='pending'
            )
        """, doc_id):
            reason = "quarterly_overdue"
        await conn.execute("""
            UPDATE document SET is_admin_review_needed=$2, review_reason=$3 WHERE doc_id=$1
        """, doc_id, reason is not None, reason)

    async def _insert_chunks(self, conn, doc_id, vid, head, chunks, vectors, reuse=None, *,
                             document=None, pending=False, table: str = "chunk") -> None:
        if table not in ("chunk", "chunk_history"):
            raise ValueError(f"unsupported chunk table: {table}")
        dictionary = await IndexDictionary.load(conn)
        title, acl = version_index_inputs(head, head if document is None else document, pending=pending)
        rows = []
        for c in chunks:
            source = tsv_source(title, c.section_path, c.content)
            concepts = dictionary.concepts(source, *acl)
            rows.append((c.chunk_id, doc_id, vid, int(c.chunk_id.rsplit("::c", 1)[1]), c.section_path, c.content,
                         source, str(list((reuse or {}).get(c.chunk_id) or vectors[c.embed_text])),
                         concepts, dictionary.version))
        await conn.executemany(
            f"INSERT INTO {table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding,"
            " concept_ids, applied_dict_version) VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec, $9, $10)",
            rows)

    async def _superseded(self, conn, job: Claimed, order: Sequence[str]) -> bool:
        """같은 계보에서 이 원본 판보다 새 판이 이미 게시되거나 건너뛰어졌나(불변식 8). 목록을 읽은 뒤 올라온 판(목록에 없음)도 새 판."""
        done = await conn.fetch("SELECT i.object_version_id FROM pipeline_job_result r JOIN document_intake i ON i.intake_id = r.intake_id"
                                " WHERE r.doc_lineage_key = $1 AND r.outcome IN ('done', 'skipped')", job.lineage)
        mine = order.index(job.object_version) if job.object_version in order else len(order)
        return any(r["object_version_id"] not in order or order.index(r["object_version_id"]) < mine for r in done)

    async def _edges(self, conn, head: dict, vid: uuid.UUID, doc: dict) -> None:
        """실시간 규칙 엣지(경계 계약 4.9): 새 판 머리말로 만듦. 이전 판의 엣지는 포인터를 옮길 때 트리거(fn_sync_doc_acl_to_semantics)가 끔.
        A급은 만들지 않음(fn_block_grade_a_semantic_leak 가 막음).
        shortcut: 충돌 쌍(conflicts.yaml)의 conflictsWith 는 만들지 않음. 충돌 쌍을 DB · 팩으로 받게 되면 더함"""
        if doc["security_level"] == "A":
            return
        edges = rule_edges(head)
        keys = list({k for e in edges for k in (e.subject_key, e.object_key)})
        titles = {r["doc_id"]: r["title"] for r in await conn.fetch("SELECT doc_id, title FROM document WHERE doc_id = ANY($1)", keys)}
        await conn.executemany(
            "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id,"
            " evidence_version_id, security_level, allowed_depts, source_type, status) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'rule', 'approved')",
            [(e.relation_type, e.subject_key, titles.get(e.subject_key, e.subject_key)[:128], e.object_key,
              titles.get(e.object_key, e.object_key)[:128], head["doc_id"], vid, doc["security_level"], list(doc["allowed_depts"]))
             for e in edges])

    # --- 끝내기 · 다시 시도 -------------------------------------------------------------------------------------
    async def _finish(self, conn, job: Claimed, outcome: str, code: str | None, vid) -> None:
        """결과 행 넣기 + 작업 행 지우기(불변식 6). 부르는 쪽 트랜잭션 안. 작업 행이 이미 processing 이 아니면 되돌림."""
        status = await conn.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1 FOR UPDATE", job.job_id)
        if status != "processing":
            raise RuntimeError("작업 행이 이미 처리 중이 아님(다른 워커가 이어받음)")
        if code is not None:  # 진행 상태 API 가 error_message 를 낱말로 나눠 내보내므로 코드가 아닌 낱말은 적지 않음
            code = " ".join(t for t in code.split() if CODE.fullmatch(t)) or "OPS:UNEXPECTED"
        await conn.execute(
            "INSERT INTO pipeline_job_result (job_id, job_type, intake_id, doc_lineage_key, outcome, result_code, error_message, version_id,"
            " attempt_count, trace_id, started_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
            job.job_id, job.job_type, job.intake_id, job.lineage, outcome, code and code.split()[0][:64], code, vid, job.attempt_count,
            job.trace_id, job.started_at)
        await conn.execute("DELETE FROM pipeline_job WHERE job_id = $1", job.job_id)

    async def _retry(self, conn, job: Claimed, code: str) -> None:
        if job.attempt_count >= len(RETRY_DELAYS_S):
            async with conn.transaction():
                return await self._finish(conn, job, "failed", f"TEMP:RETRY_EXHAUSTED:{code}", None)
        delay = RETRY_DELAYS_S[job.attempt_count]
        log.warning("일시 오류, 다시 시도", extra={"event": "worker.retry", "trace_id": job.trace_id, "code": code})
        await conn.execute("UPDATE pipeline_job SET job_status = 'pending', attempt_count = attempt_count + 1, locked_at = NULL,"
                           " locked_by = NULL, next_run_at = now() + make_interval(secs => $2) WHERE job_id = $1 AND job_status = 'processing'",
                           job.job_id, delay)

    # --- 상주 --------------------------------------------------------------------------------------------------
    async def take_over(self) -> int:
        """주인 세션이 없는 processing 작업을 pending 으로 되돌림(§4.3 5). 작업 잠금(2)이 잡히면 주인이 없음.
        예약 대조는 별도 주기 작업에서 처리함."""
        n = 0
        async with self.pool.acquire() as c:
            for r in await c.fetch("SELECT job_id FROM pipeline_job WHERE job_status = 'processing'"):
                async with advisory_lock(c, JOB_LOCK, str(r["job_id"])) as held:
                    if held:
                        n += int(await c.execute("UPDATE pipeline_job SET job_status = 'pending', locked_at = NULL, locked_by = NULL"
                                                 " WHERE job_id = $1 AND job_status = 'processing'", r["job_id"]) == "UPDATE 1")
        return n

    async def loop(self, dsn: str, stop: asyncio.Event) -> None:
        """전용 연결 하나로 계속 가져와 처리. 연결이 끊기면 새 연결(세션 잠금은 PG 가 이미 풂)."""
        while not stop.is_set():
            try:
                conn = await asyncpg.connect(dsn, server_settings={"timezone": "Asia/Seoul"})
            except (OSError, asyncpg.PostgresError):
                await asyncio.sleep(POLL_S)
                continue
            try:
                while not stop.is_set():
                    try:
                        if not await self.run_once(conn):
                            await self.take_over()
                            await asyncio.sleep(POLL_S)
                    except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError):
                        raise
                    except Exception:  # noqa: BLE001 — 한 작업의 예외(이어받긴 작업 등)로 워커가 멈추지 않게. 작업 행은 이어받기가 되돌림
                        log.error("작업 하나를 끝내지 못함", exc_info=True, extra={"event": "worker.error"})
                        await asyncio.sleep(POLL_S)
            except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError):
                log.warning("워커 연결 끊김, 다시 연결", extra={"event": "worker.reconnect"})
            finally:
                if not conn.is_closed():
                    await conn.close()


async def main() -> None:
    from rag_shared.embed_tokens import load_verified_tokenizer
    logs.setup("rag_pipeline_worker")
    cfg = Config.from_env()
    tok = load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)
    embedder = OpenAIEmbeddingClient(
        cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key,
        tokenizer=tok, max_tokens=cfg.embed_max_tokens,
    )
    # 배경 루프 셋(watch_archives · watch_reservations · watch_noncurrent_chunks) + take_over 여유 하나.
    pool = await asyncpg.create_pool(cfg.database_url, min_size=1, max_size=4, server_settings={"timezone": "Asia/Seoul"})
    try:
        s3 = boto3.client("s3", endpoint_url=cfg.s3_endpoint_url)
        recovery_s3 = boto3.client("s3", endpoint_url=cfg.s3_endpoint_url,
                                   config=S3Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}))
        background = []
        stop = asyncio.Event()
        try:
            if cfg.chunk_archive_bucket:
                await require_versioning(recovery_s3, cfg.chunk_archive_bucket)
                background.append(asyncio.create_task(watch_archives(pool, recovery_s3, cfg.chunk_archive_bucket)))
            background.append(asyncio.create_task(watch_reservations(pool, recovery_s3, cfg.raw_bucket)))
            background.append(asyncio.create_task(watch_noncurrent_chunks(pool)))
            await asyncio.gather(*(Worker(pool, s3, embedder, tok, cfg.embed_slots,
                                          name=f"{socket.gethostname()}:{os.getpid()}:{n}",
                                          embed_max_tokens=cfg.embed_max_tokens, archive_bucket=cfg.chunk_archive_bucket,
                                          archive_s3=recovery_s3).loop(cfg.database_url, stop)
                                   for n in range(cfg.worker_concurrency)))
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            recovery_s3.close()
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
