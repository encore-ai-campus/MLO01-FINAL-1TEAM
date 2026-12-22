"""문서 처리 워커(pipeline.md §4, v2.2 작업 표): 작업 하나를 가져와 원본 판을 읽고, 순수 함수(`process_document`)로 계획을 세우고,
임베딩을 계산하고, 게시를 한 트랜잭션에 반영하고, 같은 트랜잭션에서 작업 결과를 쓰고 작업 행을 지웁니다.

- 가져오기(§4.3): `SKIP LOCKED` 로 고르고, 전용 연결(세션)로 작업 잠금(2) · 계보 키 잠금(4)을 잡음. 둘 다 잡혀야 `processing`.
- 처리(§4.4): S3 판 읽기 · 체크섬(트랜잭션 없음) → 계획(읽기만) → 임베딩(몫 잠금 3, §4.8) → 게시 트랜잭션.
- 게시 트랜잭션(§4.4 ⑤): 문서 행 잠금 → 전제 다시 확인(다르면 되돌리고 다시 계획, 3번 뒤 `TEMP:PLAN_CONFLICT`) → 더 새 판이 있으면
  `SKIP:SUPERSEDED`(S3 판 순서) → 판 · 조각 · 포인터 · 메타 · 규칙 엣지 → 결과 행 + 작업 행 지움.
- 실패(§4.6): `DATA:*` · `OPS:*` 는 바로 `failed`, `TEMP:*` 는 작업 행을 `pending` + `attempt_count + 1` + `next_run_at` 으로 되돌리고
  잠금을 놓음(10초 · 1분 · 5분 뒤, 넘으면 `TEMP:RETRY_EXHAUSTED:<코드>`). 정책 값이 틀리면 마지막으로 통과한 값으로 처리하고,
  그 값도 없으면 `TEMP:SETTING_INVALID` 로 횟수를 쓰지 않고 마지막 간격마다 다시 봄(설정을 고치면 처리됨).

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

from rag_pipeline.age_sync import AgeGraphSync
from rag_pipeline.chunk_history import demote_version_chunks, watch_noncurrent_chunks
from rag_pipeline.config import (
    Config,
    DEFAULT_WORKER_PLAN_RETRIES,
    DEFAULT_WORKER_POLL_S,
    DEFAULT_WORKER_RETRY_DELAYS_S,
)
from rag_pipeline.document_archive import archive_document, require_versioning, watch_archives
from rag_pipeline.graph_sync import GraphSync, PgGraphSync, SyncedEdge
from rag_pipeline.reconcile import watch_reservations
from rag_pipeline.reservation_locks import JOB_LOCK, advisory_lock, try_advisory_lock, unlock_advisory
from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary, version_index_inputs
from rag_pipeline.worker_restore import approve_header, restore_header, run_restore
from rag_shared import logs
from rag_shared.age import verify_age_ready
from rag_shared.chunking import Chunk
from rag_shared.current_version import KST, quarter, today_kst
from rag_shared.embed_tokens import EMBED_MAX_TOKENS
from rag_shared.embedding import OpenAIEmbeddingClient, embed_text
from rag_shared.processing import Branch, Previous, Processed, Source, process_document, read_source
from rag_shared.source_check import approval_scope_fits, security_level
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import render_header, split_header
from rag_shared.policy_settings import parse_setting, reject_retired_env
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY, DocumentWorkflowPolicy, REVIEW_REASONS

log = logging.getLogger(__name__)

RETRY_DELAYS_S = DEFAULT_WORKER_RETRY_DELAYS_S  # 일시 오류 간격 · 횟수(§4.6 [제안: 백엔드])
PLAN_RETRIES = DEFAULT_WORKER_PLAN_RETRIES      # 전제가 계속 바뀌면 이만큼 다시 계획한 뒤 TEMP:PLAN_CONFLICT
POLL_S = DEFAULT_WORKER_POLL_S                  # 할 일이 없을 때 다시 보는 간격
SETTING_INVALID = "TEMP:SETTING_INVALID"  # 정책 값이 틀리고 들고 있는 값도 없음: 횟수를 쓰지 않고 대기(_retry)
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
       coalesce(i.requires_review, FALSE) AS requires_review,
       j.job_type, j.doc_id, j.target_version_id, j.restore_payload, j.accepted_security_level, j.accepted_allowed_depts
FROM pipeline_job j LEFT JOIN document_intake i ON i.intake_id = j.intake_id WHERE j.job_id = $1"""  # 접수 기록이 없으면 OPS:INTAKE_MISSING
WORKFLOW_POLICY_SQL = "SELECT setting_value::text FROM system_setting WHERE setting_key = 'document_workflow_policy'"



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
    requires_review: bool = False
    accepted_scope: dict[str, Any] | None = None  # 접수 때 확정한 열람 범위(작업 행, 20261220_01). 배포 전에 예약된 작업은 None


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
    목록에 없는 결과 행의 판은 새 판으로 보므로(_superseded), 옛 판이 뒤 쪽에 있으면 새 판이 건너뛰어짐."""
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


def _widened_since_intake(doc: Mapping[str, Any] | None, scope: Mapping[str, Any] | None) -> bool:
    """잠근 문서의 현행 열람 값이 접수 때 확정한 범위를 넘는지(승인과 같은 판정: 부서 순서 무시, 축소는 통과).
    문서가 없거나 접수 범위가 없으면 거짓."""
    # shortcut: 배포 전에 예약된 작업은 접수 범위가 없어 확인 없이 지남, 그런 작업이 다 처리되면 없앰
    if doc is None or scope is None:
        return False
    return not approval_scope_fits(doc, scope)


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
    graph_sync: GraphSync = field(default_factory=PgGraphSync)
    poll_s: float | None = None
    plan_retries: int | None = None
    retry_delays_s: tuple[int | float, ...] | None = None
    embed_batch_size: int | None = None
    archive_io_timeout_s: float | None = None
    workflow_policy: DocumentWorkflowPolicy | None = None
    last_policy: dict = field(default_factory=dict)  # 마지막으로 검증을 통과한 정책 값. main 이 한 프로세스의 워커들에 같은 dict 를 넘김

    _restore_header = staticmethod(restore_header)
    _approve_header = staticmethod(approve_header)

    async def _workflow_policy(self, conn, job: Claimed) -> DocumentWorkflowPolicy:
        """작업 트랜잭션 안에서 설정 한 행을 읽어 이 작업에만 씀(계획 0.2: 워커는 다음 작업부터). 틀린 값이면 이 작업만 일시 실패.
        `workflow_policy` 는 시험 통로(설정 행 대신)."""
        if self.workflow_policy is not None:
            return self.workflow_policy
        raw = await conn.fetchval(WORKFLOW_POLICY_SQL)
        try:
            policy = DEFAULT_WORKFLOW_POLICY if raw is None else parse_setting("document_workflow_policy", raw)
        except ValueError:  # 앱 둘과 같이 이전 값 유지. 들고 있는 값이 없으면(막 켜진 워커) 고쳐질 때까지 대기(_retry)
            held = self.last_policy.get("document_workflow_policy")
            log.warning("작업 설정 검증 실패, %s", "이전 값으로 처리" if held is not None else "고쳐질 때까지 작업 대기", extra={
                "event": "worker.setting_invalid", "key": "document_workflow_policy", "trace_id": job.trace_id})
            if held is None:
                raise JobError(SETTING_INVALID) from None
            return held
        self.last_policy["document_workflow_policy"] = policy
        return policy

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
                                       restore_payload=r["restore_payload"],
                                       requires_review=bool(r["requires_review"]),
                                       accepted_scope=None if r["accepted_security_level"] is None else {
                                           "security_level": r["accepted_security_level"],
                                           "allowed_depts": list(r["accepted_allowed_depts"])})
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
            kwargs = {"timeout_s": self.archive_io_timeout_s} if self.archive_io_timeout_s is not None else {}
            await archive_document(conn, self.archive_s3, self.archive_bucket, job.lineage, **kwargs)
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
        plan_retries = PLAN_RETRIES if self.plan_retries is None else self.plan_retries
        for _ in range(plan_retries):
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
            if kind in ("new_doc", "version_up") and job.requires_review:
                p = replace(
                    p,
                    meta={
                        **p.meta,
                        "review_reason": "manual_review",
                        "classification_method": "manual_frontmatter",
                        "confidence_score": 1.0,
                    },
                    branch=Branch("stage_pending"),
                )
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

    async def _apply_published_metadata(
        self, conn, doc_id: str, vid: uuid.UUID, meta: Mapping[str, Any], *,
        classification_method: str, sync_quarter: str,
    ) -> None:
        """게시(`_publish`)와 검수 승인(`finish_approve`)이 함께 쓰는 문서 메타 · 포인터 · 버림 해제 갱신."""
        await conn.execute(
            "UPDATE document SET current_version_id = $2, title = $3, doc_type = $4, source_tier = $5,"
            " knowledge_pack = $6, classification_method = $7, sync_quarter = $8,"
            " is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = $1",
            doc_id, vid, meta["title"], meta["doc_type"], meta["source_tier"],
            meta["knowledge_pack"], classification_method, sync_quarter,
        )

    async def _restore(self, conn, job: Claimed) -> None:
        await run_restore(self, conn, job)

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
        batch_size = EMBED_BATCH if self.embed_batch_size is None else self.embed_batch_size
        for i in range(0, len(todo), batch_size):
            batch = todo[i:i + batch_size]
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
        is_auto_classify = pending and meta.get("classification_method") != "manual_frontmatter"
        method = "auto_dict_rule" if is_auto_classify else "manual_frontmatter"
        review_reason = meta.get("review_reason") if pending else None
        confidence_score = meta.get("confidence_score", 1.0) if pending else 1.0
        if planned is None:  # 새 문서: 행을 넣고 잠금. 다른 쪽이 먼저 만들었으면 계획이 틀림(T5)
            created = await conn.fetchval(
                "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level,"
                " classification_method, sync_quarter, is_admin_review_needed, review_reason)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)"
                " ON CONFLICT (doc_id) DO NOTHING RETURNING doc_id", doc_id, meta["title"], meta["doc_type"], meta["source_tier"],
                meta["knowledge_pack"], meta["dept_owner"], meta["allowed_depts"], security_level(meta), method, quarter(datetime.now(KST)),
                pending, review_reason)
            if created is None:
                raise PlanChanged
        state, _, doc = await read_state(conn, doc_id, lock=True)
        if planned is not None and state != planned:
            raise PlanChanged
        if not is_auto_classify and planned is not None and meta["dept_owner"] != doc["dept_owner"]:  # 경계 계약 1.2: 소관 부서는 관리 화면만
            return await self._finish(conn, job, "failed", "DATA:DEPT_OWNER_CHANGED", None)
        if _widened_since_intake(doc, job.accepted_scope):  # 접수 뒤 열람 범위가 넓어짐: 기존 판 그대로, 문서 ACL 도 되돌리지 않음
            return await self._finish(conn, job, "failed", "DATA:ACL_CHANGED", None)
        if await self._superseded(conn, job, order):
            return await self._finish(conn, job, "skipped", "SKIP:SUPERSEDED", None)
        today = today_kst()
        start = date.fromisoformat(meta["effective_from"]) if meta.get("effective_from") else today  # 표준 양식 · 벤치마크는 적재일(4.4)
        if not pending and state.current_version_id is not None:  # 개정: 이전 현행 archived + chunk_history 내리기, 종료일 = 새 시행일 - 1일(4.4)
            await conn.execute("UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1",
                               state.current_version_id, start - timedelta(days=1))
            await demote_version_chunks(conn, doc_id, state.current_version_id)
        if state.pending_review_id is not None:  # 수동 검수 대기 경합은 보존 차단; 즉시 게시는 경계 계약 4.3대로 기존 대기 판 rejected 전환
            policy = await self._workflow_policy(conn, job) if pending and job.requires_review else None
            if policy is not None and policy.upload.block_overwrite_pending_review:
                return await self._finish(conn, job, "failed", "DATA:PENDING_REVIEW_EXISTS", None)
            await conn.execute("UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1", state.pending_review_id)
        vid = uuid.UUID(p.version_id)
        head = {**meta, "security_level": security_level(meta) if is_auto_classify else doc["security_level"],
                "allowed_depts": meta["allowed_depts"] if is_auto_classify else list(doc["allowed_depts"]),
                "effective_from": start.isoformat(), "classification_method": method,
                "confidence_score": confidence_score,
                "review_reason": review_reason,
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
                await conn.execute("UPDATE document SET is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = $1", doc_id)
                await self._set_review_flags(conn, doc, review_reason)
            await self._finish(conn, job, "done", None, vid)
            return
        if state.pending_review_id is not None or doc["review_reason"] in REVIEW_REASONS:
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
        """같은 계보에서 이 원본 판보다 새 판이 이미 게시되거나 건너뛰어졌나(불변식 8). 결과 행의 판이 목록에 없으면(목록을 읽은 뒤
        올라온 판) 새 판. 결과 행은 보관 일수(retention_policy.job_result_keep_days)가 지나면 지워지므로, 지워지지 않는 판 기록
        (source_intake_id)도 보되 목록에 있을 때만 순서로 견줌."""
        # shortcut: 건너뛴(skipped) 업로드는 판 기록이 없어 결과 행이 지워지면 여기서 못 봄, 접수 기록에 결과를 남기게 되면 그걸로 바꿈
        done = await conn.fetch("SELECT i.object_version_id, false AS kept FROM pipeline_job_result r"
                                " JOIN document_intake i ON i.intake_id = r.intake_id"
                                " WHERE r.doc_lineage_key = $1 AND r.outcome IN ('done', 'skipped')"
                                " UNION SELECT i.object_version_id, true FROM document_version v"
                                " JOIN document_intake i ON i.intake_id = v.source_intake_id WHERE v.doc_id = $1", job.lineage)
        mine = order.index(job.object_version) if job.object_version in order else len(order)
        # 판 기록은 영구라 원천에서 지워진 판까지 새 판으로 보면 그 문서는 다시 게시되지 않음
        return any(order.index(r["object_version_id"]) < mine if r["object_version_id"] in order else not r["kept"] for r in done)

    async def _edges(self, conn, head: dict, vid: uuid.UUID, doc: dict) -> list[SyncedEdge]:
        return await self.graph_sync.sync_rule_edges(conn, head, vid, doc)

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
        retry_delays = RETRY_DELAYS_S if self.retry_delays_s is None else self.retry_delays_s
        if code != SETTING_INVALID and job.attempt_count >= len(retry_delays):
            async with conn.transaction():
                return await self._finish(conn, job, "failed", f"TEMP:RETRY_EXHAUSTED:{code}", None)
        # 설정 오류는 고쳐질 때까지 횟수를 쓰지 않고 마지막 간격으로 다시 봄: 소진으로 업로드를 잃지 않게
        step, delay = (0, retry_delays[-1]) if code == SETTING_INVALID else (1, retry_delays[job.attempt_count])
        log.warning("일시 오류, 다시 시도", extra={"event": "worker.retry", "trace_id": job.trace_id, "code": code})
        await conn.execute("UPDATE pipeline_job SET job_status = 'pending', attempt_count = attempt_count + $3, locked_at = NULL,"
                           " locked_by = NULL, next_run_at = now() + make_interval(secs => $2) WHERE job_id = $1 AND job_status = 'processing'",
                           job.job_id, delay, step)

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
            poll_s = POLL_S if self.poll_s is None else self.poll_s
            try:
                conn = await asyncpg.connect(dsn, server_settings={"timezone": "Asia/Seoul"})
            except (OSError, asyncpg.PostgresError):
                await asyncio.sleep(poll_s)
                continue
            try:
                while not stop.is_set():
                    try:
                        if not await self.run_once(conn):
                            await self.take_over()
                            await asyncio.sleep(POLL_S if self.poll_s is None else self.poll_s)
                    except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError):
                        raise
                    except Exception:  # noqa: BLE001 — 한 작업의 예외(이어받긴 작업 등)로 워커가 멈추지 않게. 작업 행은 이어받기가 되돌림
                        log.error("작업 하나를 끝내지 못함", exc_info=True, extra={"event": "worker.error"})
                        await asyncio.sleep(POLL_S if self.poll_s is None else self.poll_s)
            except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError):
                log.warning("워커 연결 끊김, 다시 연결", extra={"event": "worker.reconnect"})
            finally:
                if not conn.is_closed():
                    await conn.close()


async def main() -> None:
    from rag_shared.db_contract_v24 import verify_pipeline_release
    from rag_shared.embed_tokens import load_verified_tokenizer
    logs.setup("rag_pipeline_worker")
    cfg = Config.from_env()
    reject_retired_env()
    tok = load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)
    embedder = OpenAIEmbeddingClient(
        cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key,
        tokenizer=tok, max_tokens=cfg.embed_max_tokens,
    )
    # 배경 루프 셋(watch_archives · watch_reservations · watch_noncurrent_chunks) + take_over 여유 하나.
    pool = await asyncpg.create_pool(
        cfg.database_url,
        min_size=cfg.db_pool_min_size,
        max_size=cfg.db_pool_max_size,
        server_settings={"timezone": "Asia/Seoul"},
    )
    try:
        await verify_pipeline_release(pool)
        graph_sync: GraphSync = PgGraphSync()
        if cfg.graph_backend == "age":
            async with pool.acquire() as conn:
                await verify_age_ready(conn, cfg.age_graph_name)
            graph_sync = AgeGraphSync(PgGraphSync(), cfg.age_graph_name)
        s3 = boto3.client(
            "s3",
            endpoint_url=cfg.s3_endpoint_url,
            config=S3Config(connect_timeout=cfg.s3_connect_timeout_s, read_timeout=cfg.s3_read_timeout_s),
        )
        recovery_s3 = boto3.client(
            "s3",
            endpoint_url=cfg.s3_endpoint_url,
            config=S3Config(
                connect_timeout=cfg.s3_connect_timeout_s,
                read_timeout=cfg.s3_read_timeout_s,
                retries={"total_max_attempts": 1},
            ),
        )
        background = []
        stop = asyncio.Event()
        try:
            if cfg.chunk_archive_bucket:
                await require_versioning(recovery_s3, cfg.chunk_archive_bucket, timeout_s=cfg.archive_io_timeout_s)
                background.append(asyncio.create_task(
                    watch_archives(
                        pool,
                        recovery_s3,
                        cfg.chunk_archive_bucket,
                        period_s=cfg.reconcile_period_s,
                        timeout_s=cfg.archive_io_timeout_s,
                    )
                ))
            background.append(asyncio.create_task(
                watch_reservations(
                    pool,
                    recovery_s3,
                    cfg.raw_bucket,
                    period_s=cfg.reconcile_period_s,
                    stale_minutes=cfg.reconcile_stale_minutes,
                    s3_io_timeout_s=cfg.s3_io_timeout_s,
                )
            ))
            background.append(asyncio.create_task(watch_noncurrent_chunks(pool, period_s=cfg.reconcile_period_s)))
            last_policy: dict = {}
            await asyncio.gather(*(Worker(pool, s3, embedder, tok, cfg.embed_slots,
                                          name=f"{socket.gethostname()}:{os.getpid()}:{n}",
                                          embed_max_tokens=cfg.embed_max_tokens, archive_bucket=cfg.chunk_archive_bucket,
                                          archive_s3=recovery_s3, graph_sync=graph_sync,
                                          poll_s=cfg.worker_poll_s, plan_retries=cfg.worker_plan_retries,
                                          retry_delays_s=cfg.worker_retry_delays_s, embed_batch_size=cfg.embed_batch_size,
                                          archive_io_timeout_s=cfg.archive_io_timeout_s,
                                          last_policy=last_policy).loop(cfg.database_url, stop)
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
