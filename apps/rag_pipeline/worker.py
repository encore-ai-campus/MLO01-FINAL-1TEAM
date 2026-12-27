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
import openai

from rag_pipeline.age_sync import AgeGraphSync
from rag_pipeline.chunk_history import demote_version_chunks, watch_noncurrent_chunks
from rag_pipeline.config import (
    Config,
    DEFAULT_WORKER_PLAN_RETRIES,
    DEFAULT_WORKER_POLL_S,
    DEFAULT_WORKER_RETRY_DELAYS_S,
)
from rag_pipeline import conflict_check
from rag_pipeline.convert_step import ConvertTurn, convert_original, with_pii_left
from rag_pipeline.dictionary_watch import watch_dictionary
from rag_pipeline.document_archive import archive_document, watch_archives
from rag_pipeline.graph_sync import GraphSync, PgGraphSync, SyncedEdge
from rag_pipeline.job_setting import SETTING_INVALID, JobError, job_policy
from rag_pipeline.original import Original, unpack
from rag_pipeline.publish import (MANUAL, ChunkOwner, NewVersion, Review, insert_chunks, insert_document, insert_version,
                                  point_to_version, version_head)
from rag_pipeline.reconcile import watch_reservations
from rag_pipeline.reservation_locks import JOB_LOCK, LOCK_SESSION, advisory_lock, try_advisory_lock, unlock_advisory
from rag_pipeline.embedding_slots import batches, embedding_slot, load_embedder
from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.storage import (
    ArchiveStore,
    OriginalStore,
    StorageAddressError,
    StorageContentError,
    StorageError,
    VersionRef,
    build_archive_store,
    build_original_store,
    check_store,
    store_error_code as _store_code,
)
from rag_pipeline.store_move import check_recent_archives, check_recent_originals
from rag_pipeline.swap_gate import ClosedNotice, Model, require_stored_model, writing
from rag_pipeline.worker_metrics import start_metrics
from rag_pipeline.worker_restore import approve_header, restore_header, run_restore
from rag_shared import logs, metrics
from rag_shared.age import verify_age_ready
from rag_shared.chunking import Chunk
from rag_shared.current_version import KST, quarter, today_kst
from rag_shared.embed_check import EmbeddingModelMismatch
from rag_shared.embed_tokens import EMBED_MAX_TOKENS
from rag_shared.embedding import version_embed_text
from rag_shared.processing import Branch, Previous, Processed, Source, process_document, read_source
from rag_shared.policy.document_view import Viewer, restored_view
from rag_shared.review_tasks import DocTask, close_task, open_task, refresh_flags
from rag_shared.source_check import approval_scope_fits, security_level
from rag_shared.version_header import split_header
from rag_shared.policy_settings import reject_retired_env, reject_unknown_permissions
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.upload_formats import MARKDOWN

log = logging.getLogger(__name__)

RETRY_DELAYS_S = DEFAULT_WORKER_RETRY_DELAYS_S  # 일시 오류 간격 · 횟수(§4.6 [제안: 백엔드])
PLAN_RETRIES = DEFAULT_WORKER_PLAN_RETRIES      # 전제가 계속 바뀌면 이만큼 다시 계획한 뒤 TEMP:PLAN_CONFLICT
POLL_S = DEFAULT_WORKER_POLL_S                  # 할 일이 없을 때 다시 보는 간격
CODE = re.compile(r"(DATA|SKIP|TEMP|OPS):[A-Za-z0-9_:.\-]+")  # 결과의 error_message 에 적는 낱말(§4.6: 코드만, 본문 · 값 · 예외 글 없음)

MANUAL_REVIEW = "manual_review"  # 검수 사유: 올린 사람의 권한이나 회사 설정 때문에 사람이 봄

CLAIM_SQL = """
SELECT j.job_id, j.doc_lineage_key FROM pipeline_job j
WHERE j.job_status = 'pending' AND j.job_type IN ('ingest', 'restore')
  AND j.next_run_at <= now() AND NOT (j.job_id = ANY($1::uuid[]))
  AND ($2 OR NOT EXISTS (SELECT 1 FROM document_intake i           -- 변환할 차례를 못 잡았으면 바꿀 것이 없는 작업만(convert_step)
                         WHERE i.intake_id = j.intake_id AND i.source_format <> $3))
  AND NOT EXISTS (SELECT 1 FROM pipeline_job p                     -- 같은 계보에 처리 중이거나 먼저 온 대기 작업이 없음(불변식 9, §4.6)
                  WHERE p.doc_lineage_key = j.doc_lineage_key AND p.job_id <> j.job_id
                    AND (p.job_status = 'processing' OR (p.job_status = 'pending' AND (p.created_at, p.job_id) < (j.created_at, j.job_id))))
ORDER BY j.created_at, j.job_id
FOR UPDATE OF j SKIP LOCKED LIMIT 1"""

JOB_SQL = """
SELECT j.job_id, j.doc_lineage_key, j.attempt_count, j.trace_id, i.intake_id, i.object_uri, i.object_version_id, i.file_hash, i.uploaded_by, i.created_at AS accepted_at,
       coalesce(i.requires_review, FALSE) AS requires_review, i.source_format,
       j.job_type, j.doc_id, j.target_version_id, j.restore_payload, j.accepted_security_level, j.accepted_allowed_depts
FROM pipeline_job j LEFT JOIN document_intake i ON i.intake_id = j.intake_id WHERE j.job_id = $1"""  # 접수 기록이 없으면 OPS:INTAKE_MISSING

class PlanChanged(Exception):
    """잠근 뒤 전제가 계획 때와 다름(§4.4 ⑤-2). 되돌리고 다시 계획."""


@dataclass
class Claimed:
    job_id: uuid.UUID
    lineage: str
    attempt_count: int
    trace_id: str | None
    intake_id: uuid.UUID | None  # 접수 기록이 없는 ingest 작업(있으면 안 됨)은 None → OPS:INTAKE_MISSING
    object_uri: str | None  # store://original/{doc_id}.md. 앞서 적은 것은 s3://<원천 버킷>/{doc_id}.md
    object_version: str | None
    file_hash: str | None
    uploaded_by: uuid.UUID | None
    started_at: datetime = field(default_factory=lambda: datetime.now(KST))
    job_type: str = "ingest"
    doc_id: str | None = None
    target_version_id: uuid.UUID | None = None
    restore_payload: str | None = None  # 되돌리기의 요청. 올린 작업이면 올린 사람이 볼 수 있던 범위(`uploader_view`)
    requires_review: bool = False
    source_format: str = MARKDOWN  # 접수 기록이 없는 작업(되돌리기 등)은 바꿀 것이 없음
    convert_turn: ConvertTurn | None = None  # 바꿀 작업이면 이 워커가 쥔 변환 차례
    convert_warnings: tuple[str, ...] = ()  # 바꾼 뒤에 채움. 판에 남김
    accepted_at: datetime | None = None  # 접수 확정(`202`) 시각
    outcome: str | None = None  # 끝냈으면 그 결과(지표). 다시 시도로 돌리면 비움
    published: bool = False
    masked: Mapping[str, int] = field(default_factory=dict)  # 끝낸 판의 본문에서 가린 개인정보의 종류 → 수
    accepted_scope: dict[str, Any] | None = None  # 접수 때 확정한 열람 범위(작업 행, 20261220_01). 배포 전에 예약된 작업은 None

    def uploader_view(self) -> Viewer | None:
        """접수한 때 올린 사람이 볼 수 있던 범위. 적지 않은 옛 접수면 None."""
        stored = json.loads(self.restore_payload or "{}").get("uploader_view")
        return restored_view(stored) if stored else None

    def reflected_s(self) -> float | None:
        """접수부터 게시까지(초). 게시한 작업이 아니면 None."""
        if self.accepted_at is None or not (self.published and self.outcome == "done"):
            return None
        # shortcut: 접수는 DB 의 시계, 지금은 워커의 시계라 두 서버의 시각이 어긋난 만큼 틀림, 시각을 맞추지 않는 곳에 두면 DB 시각으로 셈
        return max(0.0, (datetime.now(KST) - self.accepted_at).total_seconds())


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
    return {version_embed_text(meta, r["section_path"], r["content"]): json.loads(r["e"]) for r in rows}


@dataclass(frozen=True)
class Finished:
    """같은 계보에서 이미 끝난(done · skipped) 원본 판."""
    version_id: str
    purged: bool  # 퇴사자 폐기가 지웠거나 사람이 없다고 확인한 원본: 저장소의 목록에 없는 것이 맞음
    accepted_at: datetime

    def newer_than(self, job: Claimed, order: Sequence[str]) -> bool:
        """이 작업의 판보다 새 판인가. 차례는 저장소의 것이고, 지운 원본은 저장소에 차례가 없어 접수한 차례로 봄. 그 밖에 목록에 없는 것은 목록을 읽은 뒤 올라온 판."""
        if self.version_id in order:
            return job.object_version not in order or order.index(self.version_id) < order.index(job.object_version)
        return not self.purged or job.accepted_at is None or self.accepted_at > job.accepted_at


async def _finished_versions(conn, lineage: str) -> list[Finished]:
    # original_gone_at 은 칸이 없는 DB(증분 20261227_11 전)에서도 NULL 로 읽힘
    rows = await conn.fetch(
        "SELECT i.object_version_id, to_jsonb(i) ->> 'original_gone_at' IS NOT NULL AS purged, i.created_at AS accepted_at"
        " FROM pipeline_job_result r JOIN document_intake i ON i.intake_id = r.intake_id"
        " WHERE r.doc_lineage_key = $1 AND r.outcome IN ('done', 'skipped')",
        lineage,
    )
    return [Finished(r["object_version_id"], r["purged"], r["accepted_at"]) for r in rows]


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


def _for_review(p: Processed) -> Processed:
    """게시할 판을 사람의 검수로 돌림."""
    return replace(p, meta={**p.meta, "review_reason": MANUAL_REVIEW, "classification_method": "manual_frontmatter", "confidence_score": 1.0},
                   branch=Branch("stage_pending"))


@dataclass
class Worker:
    pool: Any
    original_store: OriginalStore | Any
    embedder: Any  # embed_passages(texts) -> vectors
    tok: Any
    embed_slots: int = 1
    name: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}")
    hooks: dict = field(default_factory=dict)  # 시험용 훅: before_publish · classify · before_restore_commit · in_restore_lock
    embed_max_tokens: int = EMBED_MAX_TOKENS
    archive_store: ArchiveStore | None = None
    graph_sync: GraphSync = field(default_factory=PgGraphSync)
    poll_s: float | None = None
    plan_retries: int | None = None
    retry_delays_s: tuple[int | float, ...] | None = None
    archive_io_timeout_s: float | None = None
    convert_memory_bytes: int | None = None
    upload_review_policy: UploadReviewPermissions | None = None
    model: Model | None = None  # 이 프로세스의 임베딩 모델. 저장된 벡터의 모델과 견줌
    closed_gate: ClosedNotice = field(default_factory=ClosedNotice)  # main 이 한 프로세스의 워커들에 같은 것을 넘김
    conflict_weights: conflict_check.ConflictWeights = field(default_factory=conflict_check.ConflictWeights)  # main 이 한 프로세스의 워커들에 같은 것을 넘김
    last_policy: dict = field(default_factory=dict)  # 마지막으로 검증을 통과한 정책 값. main 이 한 프로세스의 워커들에 같은 dict 를 넘김

    _restore_header = staticmethod(restore_header)
    _approve_header = staticmethod(approve_header)

    async def _upload_review_policy(self, conn, job: Claimed) -> UploadReviewPermissions:
        """`upload_review_policy` 는 시험 통로(설정 행 대신)."""
        if self.upload_review_policy is not None:
            return self.upload_review_policy
        return await job_policy(conn, "upload_review_permissions", self.last_policy, job.trace_id)

    # --- ① 가져오기 ------------------------------------------------------------------------------------------
    async def claim(self, conn, *, may_convert: bool = True) -> Claimed | None:
        tried: list[uuid.UUID] = []
        for _ in range(20):
            held: list[tuple[int, str]] = []  # 잡은 세션 잠금. 이 아래에서 예외가 나면 트랜잭션을 닫은 뒤 풂(세션 잠금은 되돌림으로 풀리지 않음)
            try:
                async with conn.transaction():
                    row = await conn.fetchrow(CLAIM_SQL, tried, may_convert, MARKDOWN)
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
                                       requires_review=bool(r["requires_review"]), source_format=r["source_format"] or MARKDOWN,
                                       accepted_at=r["accepted_at"],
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
        """할 일이 있었으면 True. 임베딩 모델을 바꾸는 동안에는 새 작업을 집지 않음(접수된 작업은 끝난 뒤에 처리됨). 다른 모델로 뜬 워커면 예외."""
        async with writing(conn) as may_write:
            self.closed_gate.saw(may_write)
            if not may_write:
                return False
            if self.model is not None:
                await require_stored_model(conn, self.model.reference_sha256, self.model.tokenizer_sha256)
            return await self._run_next(conn)

    async def _run_next(self, conn) -> bool:
        """로그의 번호는 다음 작업을 찾을 때까지 이 작업의 것: 끝내지 못했거나 연결이 끊긴 줄도 `loop` 에서 같은 번호로 남음."""
        logs.current_trace.set(None)
        turn = ConvertTurn(conn)
        try:
            job = await self.claim(conn, may_convert=await turn.take())
            if job is None:
                return False
            logs.current_trace.set(job.trace_id)
            if job.source_format == MARKDOWN:
                await turn.give()
            job.convert_turn = turn
            should_archive = await self._run(conn, job)
        finally:
            await turn.give()
        if should_archive and self.archive_store is not None:
            kwargs = {"timeout_s": self.archive_io_timeout_s} if self.archive_io_timeout_s is not None else {}
            await archive_document(conn, self.archive_store, job.lineage, **kwargs)
        return True

    async def _run(self, conn, job: Claimed) -> bool:
        try:
            should_archive = await self.process(conn, job)
            metrics.job_ended(job.outcome, job.reflected_s())  # 커밋한 뒤
            metrics.items_masked(job.masked if job.outcome == "done" else {})
            return should_archive
        finally:
            if not conn.is_closed():
                await self.release(conn, job)

    async def process(self, conn, job: Claimed) -> bool:
        try:
            outcome = await self._restore(conn, job) if job.job_type == "restore" else await self._process(conn, job)
        except JobError as e:
            if e.code.startswith("TEMP:"):
                await self._retry(conn, job, e.code)
                return False
            outcome = ("skipped" if e.code.startswith("SKIP:") else "failed", e.code, None)
        except EmbeddingModelMismatch:
            raise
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
        original, order = await self._read(conn, job)
        text, converted = await convert_original(self, conn, job, original)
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
                p = _for_review(p)
            if not p.chunks:  # 제목만 있는 문서(T14): 청크 0 이면 게시하지 않음
                return "failed", "DATA:EMPTY_BODY", None
            job.convert_warnings = with_pii_left(converted, p.body)
            await self._embed(conn, p.compute, vectors)
            policy = await job_policy(conn, "document_conflicts", self.last_policy, job.trace_id)
            conflicts = await conflict_check.check(conn, conflict_check.upload_of(p, doc, vectors, job.uploader_view()), policy, self.conflict_weights.now)
            if conflicts.hold and p.branch.kind in ("new_doc", "version_up"):
                p = _for_review(p)
            if hook := self.hooks.get("before_publish"):
                await hook(conn, job, p)
            try:
                async with conn.transaction():
                    await self._publish(conn, job, p, state, vectors, order)
                    await self._open_tasks(conn, job, p, conflicts)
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

    async def _restore(self, conn, job: Claimed) -> None:
        await run_restore(self, conn, job)

    # --- ② 원본 읽기 -----------------------------------------------------------------------------------------
    async def _read(self, conn, job: Claimed) -> tuple[Original, list[str]]:
        try:
            ref = VersionRef(job.object_uri, job.object_version)
            data = await asyncio.to_thread(self.original_store.read_version, ref, job.file_hash)
            order = await asyncio.to_thread(self.original_store.versions, job.lineage)
        except StorageAddressError:
            raise JobError("OPS:BAD_OBJECT_URI") from None
        except StorageContentError:
            raise JobError("DATA:CHECKSUM_MISMATCH") from None
        except (StorageError, TimeoutError) as e:
            raise JobError(_store_code(e)) from None
        # 방금 읽은 자기 판이나 이미 끝난 판이 목록에 없는데 직접 열면 있으면 목록 늦음(§2.3, 트랜잭션 밖 확인) → 일시 재시도.
        if job.object_version not in order:
            raise JobError("TEMP:STORE_READ")
        listed = set(order)
        missing_done = list(dict.fromkeys(f.version_id for f in await _finished_versions(conn, job.lineage)
                                          if f.version_id and f.version_id not in listed and not f.purged))
        for version_id in missing_done:
            try:
                exists = await asyncio.to_thread(self.original_store.has_version, job.lineage, version_id)
            except (StorageError, TimeoutError) as e:
                raise JobError(_store_code(e)) from None
            if exists:
                raise JobError("TEMP:STORE_READ")
        try:
            original = unpack(data)
        except ValueError:
            raise JobError("DATA:INVALID_VALUE:file") from None
        return original, order

    # --- ④ 임베딩 --------------------------------------------------------------------------------------------
    async def _embed(self, conn, chunks: Sequence[Chunk], vectors: dict[str, list[float]]) -> None:
        """새로 계산할 조각만(재사용은 `p.reuse`). 묶음마다 임베딩 몫(잠금 3, 1..C) 하나를 잡고 보냄(§4.8). 트랜잭션 없음."""
        todo = [c.embed_text for c in chunks if c.embed_text not in vectors]
        for batch in batches(self.embedder, todo):
            async with embedding_slot(conn, self.embed_slots):
                try:
                    got = await asyncio.to_thread(self.embedder.embed_passages, batch)
                except EmbeddingModelMismatch:  # 이 서버로는 어느 문서도 저장할 수 없음: 작업을 실패로 끝내지 않고 워커가 멈춤
                    raise
                except Exception as e:  # noqa: BLE001
                    raise JobError(_embed_code(e)) from None
            if len(got) != len(batch):
                raise JobError("OPS:EMBED_RESPONSE")
            vectors.update(zip(batch, got))

    # --- ⑤ 게시 ----------------------------------------------------------------------------------------------
    async def _publish(self, conn, job: Claimed, p: Processed, planned: State | None, vectors, order: Sequence[str]) -> None:
        await lock_dictionary(conn)
        job.masked = p.pii_counts
        meta, doc_id = p.meta, p.meta["doc_id"]
        pending = p.branch.kind == "stage_pending"
        is_auto_classify = pending and meta.get("classification_method") != "manual_frontmatter"
        review_reason = meta.get("review_reason") if pending else None
        review = Review("auto_dict_rule" if is_auto_classify else MANUAL, meta.get("confidence_score", 1.0) if pending else 1.0, review_reason)
        this_quarter = quarter(datetime.now(KST))
        # 새 문서: 행을 넣고 잠금. 다른 쪽이 먼저 만들었으면 계획이 틀림(T5)
        if planned is None and not await insert_document(conn, meta, this_quarter, review):
            raise PlanChanged
        state, _, doc = await read_state(conn, doc_id, lock=True)
        if planned is not None and state != planned:
            raise PlanChanged
        if not is_auto_classify and planned is not None and meta["dept_owner"] != doc["dept_owner"]:  # 경계 계약 1.2: 소관 부서는 관리 화면만
            return await self._finish(conn, job, "failed", "DATA:DEPT_OWNER_CHANGED", None)
        # shortcut: 검수 없이 게시할 판도 문서의 종류 · 등급이 접수 뒤에 바뀌었는지는 다시 보지 않음, 문서 보기 규칙을 옮길 때(2c) 접수 때의 종류를 작업에 적어 견줌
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
            policy = await self._upload_review_policy(conn, job) if review_reason == MANUAL_REVIEW else None
            if policy is not None and policy.block_overwrite_pending_review:
                return await self._finish(conn, job, "failed", "DATA:PENDING_REVIEW_EXISTS", None)
            await conn.execute("UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1", state.pending_review_id)
            await close_task(conn, DocTask("doc_classify", doc_id, state.pending_review_id))
        vid = uuid.UUID(p.version_id)
        access = {"security_level": security_level(meta), "allowed_depts": meta["allowed_depts"]} if is_auto_classify else doc
        head = version_head(meta, access, start, review)
        await insert_version(conn, NewVersion(vid, p.doc_version, p.content_hash, head, p.body, this_quarter, job.intake_id, job.uploaded_by,
                                              sum(p.pii_counts.values()), job.source_format, job.convert_warnings), pending=pending)
        await insert_chunks(conn, ChunkOwner(doc_id, vid, head, head, pending), p.chunks,
                            [p.reuse.get(c.chunk_id) or vectors[c.embed_text] for c in p.chunks])
        if pending:
            if planned is not None:
                await conn.execute("UPDATE document SET is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = $1", doc_id)
            await open_task(conn, DocTask("doc_classify", doc_id, vid), doc["dept_owner"], review_reason)
            await refresh_flags(conn, doc_id)
            await self._finish(conn, job, "done", None, vid)
            return
        await refresh_flags(conn, doc_id)
        await point_to_version(conn, vid, head, this_quarter)
        await self._edges(conn, head, vid, doc)
        await self._finish(conn, job, "done", None, vid)
        job.published = True

    async def _open_tasks(self, conn, job: Claimed, p: Processed, conflicts: conflict_check.Checked) -> None:
        if job.outcome == "done":  # 새 판을 넣지 않고 끝난 작업(건너뜀 · 실패)에는 가리킬 판이 없음
            await conflicts.open_tasks(conn, p.meta["doc_id"], uuid.UUID(p.version_id), p.meta["dept_owner"])

    async def _superseded(self, conn, job: Claimed, order: Sequence[str]) -> bool:
        """같은 계보에서 이 원본 판보다 새 판이 이미 게시되거나 건너뛰어졌나(불변식 8)."""
        superseding = [f.version_id for f in await _finished_versions(conn, job.lineage) if f.newer_than(job, order)]
        if not superseding:
            return False
        mine = order.index(job.object_version) if job.object_version in order else len(order)
        prior = min(superseding, key=lambda vid: (-1, vid) if vid not in order else (order.index(vid), vid))
        mine_pos = mine if job.object_version in order else "missing"
        prior_pos = order.index(prior) if prior in order else "missing"
        log.info(
            "더 새 판으로 건너뜀: version=%s pos=%s/%d prior=%s prior_pos=%s",
            job.object_version, mine_pos, len(order), prior, prior_pos,
            extra={"event": "worker.superseded", "trace_id": job.trace_id, "code": "SKIP:SUPERSEDED"},
        )
        return True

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
        job.outcome = outcome

    async def _retry(self, conn, job: Claimed, code: str) -> None:
        job.outcome = None  # 되돌아간 게시 트랜잭션이 적은 것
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
                conn = await asyncpg.connect(dsn, server_settings=LOCK_SESSION)
            except (OSError, asyncpg.PostgresError):
                await asyncio.sleep(poll_s)
                continue
            try:
                while not stop.is_set():
                    try:
                        if not await self.run_once(conn):
                            await self.take_over()
                            await asyncio.sleep(POLL_S if self.poll_s is None else self.poll_s)
                    except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError, EmbeddingModelMismatch):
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
    logs.setup("rag_pipeline_worker")
    cfg = Config.from_env()
    reject_retired_env()
    tok, embedder = load_embedder(cfg)
    # 배경 루프 여섯(watch_archives · watch_reservations · watch_noncurrent_chunks · watch_dictionary · watch_counts · conflict_weights) + take_over 여유 하나(DEFAULT_DB_POOL_MAX_SIZE).
    pool = await asyncpg.create_pool(
        cfg.database_url,
        min_size=cfg.db_pool_min_size,
        max_size=cfg.db_pool_max_size,
        server_settings=LOCK_SESSION,
    )
    try:
        await verify_pipeline_release(pool)
        await reject_unknown_permissions(pool)
        graph_sync: GraphSync = PgGraphSync()
        if cfg.graph_backend == "age":
            async with pool.acquire() as conn:
                await verify_age_ready(conn, cfg.age_graph_name)
            graph_sync = AgeGraphSync(PgGraphSync(), cfg.age_graph_name)
        original_store = build_original_store(cfg)
        recovery_original_store = build_original_store(cfg, max_attempts=1)
        archive_store = build_archive_store(cfg)
        background = []
        stop = asyncio.Event()
        try:
            await check_store(original_store, timeout_s=cfg.s3_io_timeout_s)
            await check_recent_originals(pool, original_store, timeout_s=cfg.s3_io_timeout_s)
            if archive_store is not None:
                await check_store(archive_store, timeout_s=cfg.archive_io_timeout_s)
                await check_recent_archives(pool, archive_store, timeout_s=cfg.archive_io_timeout_s)
                background.append(asyncio.create_task(
                    watch_archives(
                        pool,
                        archive_store,
                        period_s=cfg.reconcile_period_s,
                        timeout_s=cfg.archive_io_timeout_s,
                    )
                ))
            background.append(asyncio.create_task(
                watch_reservations(
                    pool,
                    recovery_original_store,
                    period_s=cfg.reconcile_period_s,
                    stale_minutes=cfg.reconcile_stale_minutes,
                    s3_io_timeout_s=cfg.s3_io_timeout_s,
                )
            ))
            background.append(asyncio.create_task(watch_noncurrent_chunks(pool, period_s=cfg.reconcile_period_s)))
            background.append(asyncio.create_task(watch_dictionary(pool)))
            background += start_metrics(pool, cfg)
            conflict_weights = conflict_check.ConflictWeights()
            background.append(asyncio.create_task(conflict_weights.watch(pool)))
            last_policy: dict = {}
            closed_gate = ClosedNotice()
            await asyncio.gather(*(Worker(pool, original_store, embedder, tok, cfg.embed_slots,
                                          name=f"{socket.gethostname()}:{os.getpid()}:{n}",
                                          embed_max_tokens=cfg.embed_max_tokens,
                                          archive_store=archive_store, graph_sync=graph_sync,
                                          poll_s=cfg.worker_poll_s, plan_retries=cfg.worker_plan_retries,
                                          retry_delays_s=cfg.worker_retry_delays_s,
                                          archive_io_timeout_s=cfg.archive_io_timeout_s,
                                          convert_memory_bytes=cfg.convert_memory_mb << 20, model=Model.of(cfg), closed_gate=closed_gate,
                                          conflict_weights=conflict_weights, last_policy=last_policy).loop(cfg.database_url, stop)
                                   for n in range(cfg.worker_concurrency)))
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            original_store.close()
            recovery_original_store.close()
            if archive_store is not None:
                archive_store.close()
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
