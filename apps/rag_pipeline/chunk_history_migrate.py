"""v2.4 chunk_history 1회 이관·소급 CLI(`python -m rag_pipeline.chunk_history_migrate [--dry-run]`).

문서마다 ① `chunk` 에 남은 `archived`·`pending_review` 판 청크를 `chunk_history` 로 내리고,
② 보존 범위(retention_policy, 기본 현행 제외 최근 5판 또는 3년 이내 `archived`)인데 두 표 어디에도 청크가 없는 판을
고정 S3 보관본(퇴사자 폐기 판 제외) → 판 원문(`raw_markdown`) 순으로 소급한다.
"""
import argparse
import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field

import asyncpg
from pydantic import ValidationError

from rag_pipeline.chunk_history import demote_noncurrent_document_chunks, read_retention, retained_archived_predicate, retention_args
from rag_pipeline.config import Config
from rag_pipeline.document_archive import ARCHIVE_IO_TIMEOUT_S, archive_chunks
from rag_pipeline.embedding_slots import EMBED_BATCH, embedding_slot, load_embedder
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary, version_index_inputs
from rag_pipeline.reservation_locks import LOCK_SESSION, connection_lost
from rag_pipeline.storage import ArchiveStore, VersionRef, build_archive_store, check_store, storage_error_name
from rag_pipeline.swap_gate import Model, require_stored_model, writing
from rag_shared import logs
from rag_shared.chunking import Chunk, ChunkTokenLimitExceeded, TooManyChunks, chunk_markdown
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, count_embed_tokens
from rag_shared.embedding import embed_text
from rag_shared.policy.protection import GRADE_A, withheld
from rag_shared.source_check import is_nonempty_title
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import split_header

log = logging.getLogger(__name__)

# $1 문서, $2 · $3 보존 판 수 · 연수(retention_args)
BACKFILL_CANDIDATES_SQL = f"""
SELECT v.version_id, v.doc_version, v.raw_markdown, v.pii_purged_at,
       v.chunk_archive_uri, v.chunk_archive_version_id, v.chunk_archive_sha256
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE v.doc_id = $1
  AND ({retained_archived_predicate(2)})
  AND NOT EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.version_id AND c.doc_id = v.doc_id)
  AND NOT EXISTS (SELECT 1 FROM chunk_history ch WHERE ch.version_id = v.version_id AND ch.doc_id = v.doc_id)
ORDER BY fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

# $1 문서, $2 판, $3 원문, $4 원문 소급 여부, $5 · $6 보존 판 수 · 연수
STILL_BACKFILL_CANDIDATE_SQL = f"""
SELECT EXISTS (
    SELECT 1
    FROM document_version v
    JOIN document d ON d.doc_id = v.doc_id
    WHERE v.doc_id = $1 AND v.version_id = $2
      AND ({retained_archived_predicate(5)})
      AND v.raw_markdown IS NOT DISTINCT FROM $3
      AND ($4::boolean OR v.pii_purged_at IS NULL)
      AND NOT EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.version_id AND c.doc_id = v.doc_id)
      AND NOT EXISTS (SELECT 1 FROM chunk_history ch WHERE ch.version_id = v.version_id AND ch.doc_id = v.doc_id)
)
"""

INSERT_HISTORY_SQL = """
INSERT INTO chunk_history (
    chunk_id, doc_id, version_id, chunk_index, section_path, content,
    tsv, embedding, concept_ids, applied_dict_version
)
VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec, $9, $10)
"""


@dataclass
class MigrationReport:
    dry_run: bool = False
    demoted: int = 0
    demoted_chunks: int = 0
    backfilled_archive: int = 0
    backfilled_raw: int = 0
    skipped: int = 0
    failed: int = 0
    skip_details: list[dict[str, str]] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)

    def add_skip(self, doc_id: str, version_id, doc_version: str, reason: str) -> None:
        self.skipped += 1
        self.skip_details.append({
            "doc_id": doc_id,
            "version_id": str(version_id),
            "doc_version": doc_version,
            "reason": reason,
        })

    def add_failure(self, doc_id: str, version_id, doc_version: str, error: str) -> None:
        self.failed += 1
        self.failures.append({
            "doc_id": doc_id,
            "version_id": str(version_id),
            "doc_version": doc_version,
            "error": error,
        })


class _SkipVersion(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _backfill_index_inputs(head: Mapping, document: Mapping):
    """소급 청크의 제목과 열람 값. 지금 문서나 판 머리말 중 하나라도 A급이면 개념을 붙이지 않는다."""
    title, acl = version_index_inputs(head, document, pending=False)
    if withheld(head.get("security_level")) or withheld(acl[2]):
        return title, (acl[0], acl[1], GRADE_A)
    return title, acl


async def _embed_chunks(
    conn, embedder, embed_slots: int, chunks: Sequence[Chunk], *, embed_batch_size: int | None = None
) -> dict[str, list[float]]:
    vectors: dict[str, list[float]] = {}
    todo = list(dict.fromkeys(c.embed_text for c in chunks))
    batch_size = EMBED_BATCH if embed_batch_size is None else embed_batch_size
    for i in range(0, len(todo), batch_size):
        batch = todo[i:i + batch_size]
        async with embedding_slot(conn, embed_slots):
            got = await asyncio.to_thread(embedder.embed_passages, batch)
        if len(got) != len(batch):
            raise ValueError("embedder returned mismatched vector count")
        vectors.update(zip(batch, got))
    return vectors


async def _prepare_chunks(doc_id: str, row, *, archive_store: ArchiveStore | None, tok, embed_max_tokens: int,
                          dry_run: bool, archive_io_timeout_s: float | None = None) -> tuple[str, dict, list[Chunk]]:
    raw = row["raw_markdown"]
    if not isinstance(raw, str) or not raw:
        raise _SkipVersion("missing_header")
    try:
        head, body = split_header(raw)
    except (ValueError, RecursionError):
        raise _SkipVersion("invalid_header") from None
    if raw.startswith(("---\n", "---\r")) and not head:
        raise _SkipVersion("invalid_header")
    if not head or head.get("doc_id") != doc_id or not is_nonempty_title(head.get("title")):
        raise _SkipVersion("missing_header")

    vid = row["version_id"]
    doc_version = row["doc_version"]
    if row["pii_purged_at"] is None and row["chunk_archive_uri"]:
        if not (row["chunk_archive_version_id"] and row["chunk_archive_sha256"]):
            raise _SkipVersion("unpinned_archive")
        if archive_store is None:
            raise _SkipVersion("archive_bucket_unconfigured")
        if not archive_store.matches_uri(vid, row["chunk_archive_uri"]):
            raise _SkipVersion("invalid_archive_uri")
        if dry_run:
            return "archive", head, []
        io_timeout = ARCHIVE_IO_TIMEOUT_S if archive_io_timeout_s is None else archive_io_timeout_s
        ref = VersionRef(row["chunk_archive_uri"], row["chunk_archive_version_id"])
        async with asyncio.timeout(io_timeout):
            raw_archive = await asyncio.to_thread(
                archive_store.read_pinned, ref, row["chunk_archive_sha256"],
            )
        archived = archive_chunks(raw_archive, vid, doc_id, doc_version)
        chunks = [
            Chunk(
                c["chunk_id"], c["section_path"], c["content"],
                embed_text(head["title"], head.get("chapter_id"), head.get("chapter_name"), c["section_path"], c["content"]),
            )
            for c in archived
        ]
        if any(count_embed_tokens(tok, c.embed_text) > embed_max_tokens for c in chunks):
            raise _SkipVersion("embed_token_limit")
        return "archive", head, chunks

    if not body.strip():
        raise _SkipVersion("empty_body")
    try:
        chunks = chunk_markdown(
            {**head, "doc_id": doc_id, "doc_version": doc_version},
            body, tok, max_tokens=embed_max_tokens,
        )
    except ChunkTokenLimitExceeded:
        raise _SkipVersion("token_limit_exceeded") from None
    except TooManyChunks:
        raise _SkipVersion("too_many_chunks") from None
    if not chunks:
        raise _SkipVersion("empty_body")
    return "raw", head, chunks


async def migrate_chunk_history(
    conn,
    *,
    archive_store: ArchiveStore | None = None,
    embedder=None,
    tok=None,
    embed_slots: int = 1,
    embed_max_tokens: int = EMBED_MAX_TOKENS,
    embed_batch_size: int | None = None,
    archive_io_timeout_s: float | None = None,
    dry_run: bool = False,
) -> MigrationReport:
    """보존 범위는 시작 때 한 번 읽음. 틀린 값이면 아무것도 하지 않고 `ValidationError`(run_cli 가 알리고 끝냄)."""
    keep = retention_args(await read_retention(conn))
    report = MigrationReport(dry_run=dry_run)
    docs = await conn.fetch("SELECT doc_id FROM document ORDER BY doc_id")
    for doc_row in docs:
        doc_id = doc_row["doc_id"]
        try:
            moved_versions, moved_chunks = await demote_noncurrent_document_chunks(conn, doc_id, dry_run=dry_run)
            report.demoted += moved_versions
            report.demoted_chunks += moved_chunks
        except Exception as exc:
            log.warning("이관 내리기 실패", extra={"event": "chunk_history.migrate_demote_failed", "code": type(exc).__name__})
            report.add_failure(doc_id, "", "", type(exc).__name__)
            if connection_lost(conn) or conn.is_in_transaction():
                return report
            continue

        candidates = await conn.fetch(BACKFILL_CANDIDATES_SQL, doc_id, *keep)
        for row in candidates:
            vid = row["version_id"]
            doc_version = row["doc_version"]
            try:
                source_kind, head, chunks = await _prepare_chunks(
                    doc_id, row, archive_store=archive_store,
                    tok=tok, embed_max_tokens=embed_max_tokens, dry_run=dry_run,
                    archive_io_timeout_s=archive_io_timeout_s,
                )
            except _SkipVersion as skip:
                report.add_skip(doc_id, vid, doc_version, skip.reason)
                continue
            except Exception as exc:
                code = storage_error_name(exc)
                log.warning("이관 소급 준비 실패",
                            extra={"event": "chunk_history.migrate_prepare_failed", "raw_id": str(vid), "code": code})
                report.add_failure(doc_id, vid, doc_version, code)
                continue

            if dry_run:
                if source_kind == "archive":
                    report.backfilled_archive += 1
                else:
                    report.backfilled_raw += 1
                continue

            try:
                vectors = await _embed_chunks(conn, embedder, embed_slots, chunks, embed_batch_size=embed_batch_size)
                async with conn.transaction():
                    await lock_dictionary(conn)
                    doc = await conn.fetchrow(
                        "SELECT doc_id, title, knowledge_pack, allowed_depts, security_level, current_version_id "
                        "FROM document WHERE doc_id = $1 FOR UPDATE",
                        doc_id,
                    )
                    if doc is None:
                        report.add_skip(doc_id, vid, doc_version, "state_changed")
                        continue
                    still_candidate = await conn.fetchval(
                        STILL_BACKFILL_CANDIDATE_SQL,
                        doc_id, vid, row["raw_markdown"], source_kind == "raw", *keep,
                    )
                    if not still_candidate:
                        report.add_skip(doc_id, vid, doc_version, "state_changed")
                        continue
                    dictionary = await IndexDictionary.load(conn)
                    title, acl = _backfill_index_inputs(head, doc)
                    rows_to_insert = []
                    for c in chunks:
                        source = tsv_source(title, c.section_path, c.content)
                        concepts = dictionary.concepts(source, *acl)
                        rows_to_insert.append((
                            c.chunk_id, doc_id, vid, int(c.chunk_id.rsplit("::c", 1)[1]),
                            c.section_path, c.content, source, str(list(vectors[c.embed_text])),
                            concepts, dictionary.version,
                        ))
                    await conn.executemany(INSERT_HISTORY_SQL, rows_to_insert)
                if source_kind == "archive":
                    report.backfilled_archive += 1
                else:
                    report.backfilled_raw += 1
            except Exception as exc:
                log.warning("이관 소급 저장 실패",
                            extra={"event": "chunk_history.migrate_write_failed", "raw_id": str(vid), "code": type(exc).__name__})
                report.add_failure(doc_id, vid, doc_version, type(exc).__name__)
                if connection_lost(conn) or conn.is_in_transaction():
                    return report
    return report


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate and backfill v2.4 chunk_history rows.")
    parser.add_argument("--dry-run", action="store_true", help="Count candidates without modifying DB or calling embedder.")
    return parser.parse_args(argv)


@asynccontextmanager
async def _no_swap(conn, cfg: Config):
    async with writing(conn) as may_write:
        if not may_write:
            raise SystemExit("임베딩 모델을 바꾸는 중이라 이관을 시작하지 않았습니다. 교체가 끝난 뒤 다시 실행해 주세요.")
        model = Model.of(cfg)
        await require_stored_model(conn, model.reference_sha256, model.tokenizer_sha256)
        yield


async def run_cli(argv: Sequence[str] | None = None) -> MigrationReport:
    args = parse_args(argv)
    logs.setup("rag_pipeline_chunk_history_migrate")
    cfg = Config.from_env()
    tok, embedder = load_embedder(cfg)
    archive_store = build_archive_store(cfg)
    conn = None
    try:
        if archive_store is not None:
            await check_store(archive_store, timeout_s=cfg.archive_io_timeout_s)
        conn = await asyncpg.connect(cfg.database_url, server_settings=LOCK_SESSION)
        async with _no_swap(conn, cfg):
            report = await migrate_chunk_history(
                conn,
                archive_store=archive_store,
                embedder=None if args.dry_run else embedder,
                tok=tok,
                embed_slots=cfg.embed_slots,
                embed_max_tokens=cfg.embed_max_tokens,
                embed_batch_size=cfg.embed_batch_size,
                archive_io_timeout_s=cfg.archive_io_timeout_s,
                dry_run=args.dry_run,
            )
    except ValidationError:
        raise SystemExit("system_setting('retention_policy') 값이 검증을 통과하지 못해 이관을 시작하지 않았습니다"
                         "(바뀐 것 없음). 정책 설정 화면에서 고친 뒤 다시 실행해 주세요.") from None
    finally:
        if conn is not None:
            await conn.close()
        if archive_store is not None:
            archive_store.close()
    print(json.dumps(asdict(report), ensure_ascii=False))
    return report


if __name__ == "__main__":
    raise SystemExit(1 if asyncio.run(run_cli()).failed else 0)
