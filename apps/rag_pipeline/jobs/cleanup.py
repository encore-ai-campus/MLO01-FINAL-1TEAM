"""보관 기간이 지난 것 지우기 · 다음 분기 칸 · 그래프 정리 · 표 정비. 지우는 규칙은 DB 함수에 있고 여기서는 부르기만 함(계정 `rag_batch`)."""
import asyncio
import logging
import os
from argparse import ArgumentParser

import asyncpg

from rag_pipeline.age_maintenance import rebuild_age_graph
from rag_pipeline.jobs import JobConfigError, for_each, job_lock, job_setting, skip_failed
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_shared.age import DEFAULT_AGE_GRAPH_NAME, validate_age_graph_name, validate_graph_backend, verify_age_ready
from rag_shared.audit import RETENTION_TABLES
from rag_shared.current_version import today_kst

log = logging.getLogger(__name__)

PURGE_DOCS_SQL = """
SELECT doc_id FROM chunk_history
UNION
SELECT c.doc_id FROM chunk c JOIN document_version v ON v.version_id = c.version_id WHERE v.version_status = 'rejected'
ORDER BY doc_id
"""
# 칸을 만드는 함수는 그 함수 주인의 권한으로 돎: 부모 표와 붙은 칸이 모두 같은 주인이어야 새 칸을 만들 수 있음
PARTITION_OWNER_SQL = """
SELECT count(*) FROM pg_catalog.pg_class c
WHERE (c.oid = ANY($1::text[]::regclass[])
       OR c.oid IN (SELECT inhrelid FROM pg_catalog.pg_inherits WHERE inhparent = ANY($1::text[]::regclass[])))
  AND c.relowner <> (SELECT proowner FROM pg_catalog.pg_proc
                     WHERE oid = 'public.fn_ensure_next_quarter_partitions()'::regprocedure)
"""
# api_rate.counter · answer_run · answer_pending · 이상 찾기의 기록은 rag_batch 에 정비 권한이 없어 PostgreSQL 자동 정비에 맡김
VACUUM_TABLES = ("public.chunk", "public.chunk_history", "public.law_chunk", "public.pipeline_job_result")
REINDEX_TABLES = ("public.chunk", "public.chunk_history", "public.law_chunk")
INVALID_INDEXES_SQL = "SELECT count(*) FROM pg_catalog.pg_index WHERE indrelid = ANY($1::text[]::regclass[]) AND NOT indisvalid"
INDEXES_SQL = """
SELECT format('%I.%I', n.nspname, c.relname) AS name, am.amname = 'hnsw' AS is_vector
FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace JOIN pg_catalog.pg_am am ON am.oid = c.relam
WHERE i.indrelid = ANY($1::text[]::regclass[]) ORDER BY is_vector, name
"""
STATEMENT_LIMIT_S = 3600  # 표 하나 정비 · 보통 색인 하나
VECTOR_INDEX_LIMIT_S = 3 * 3600  # 벡터 색인 하나. 끊기면 못 쓰는 색인이 남아 DBA 가 지워야 하므로 넉넉히
MAINTAIN_LIMIT_S = 10 * 3600.0
PARTITION_LOCK_TIMEOUT = "5s"  # 분기 칸 만들기가 운영 쓰기 · 분기 이관과 오래 맞물리지 않게
SUNDAY = 6


async def purge_chunks(conn, tally) -> None:
    """문서마다 트랜잭션 하나. `done` 은 지운 청크 수."""
    await job_setting(conn, "retention_policy")  # 틀리면 DB 함수도 멈춤
    docs = [row["doc_id"] for row in await conn.fetch(PURGE_DOCS_SQL)]
    await for_each(conn, tally, docs, lambda doc_id: conn.fetchval("SELECT fn_purge_doc_chunks($1)", doc_id))


async def purge_law_chunks(conn, tally) -> None:
    """법령 동기화가 늦게까지 돌면 이날은 건너뜀: 꺼진 판의 청크가 있는 것을 보고 그 판을 다시 켜는 사이에 지우지 않게."""
    async with advisory_lock(conn, RECONCILE_LOCK, job_lock("law_sync")) as alone:
        if alone:
            tally.done = await conn.fetchval("SELECT fn_purge_law_chunks()")
        else:
            log.info("법령 동기화가 돌고 있어 다음 실행이 지움", extra={"event": "job.partial"})


async def purge_job_results(conn, tally) -> None:
    await job_setting(conn, "retention_policy")  # 틀리면 DB 함수도 멈춤
    tally.done = await conn.fetchval("SELECT fn_purge_pipeline_job_results()")


async def purge_answer_runs(conn, tally) -> None:
    await job_setting(conn, "answer_record")  # 틀리면 DB 함수도 멈춤
    tally.done = await conn.fetchval("SELECT fn_purge_answer_runs()")


async def purge_answer_pending(conn, tally) -> None:
    """피드백이 오지 않은 임시 줄. 기한이 지난 줄은 이 작업 전에도 꺼내지지 않음."""
    await job_setting(conn, "answer_record")
    tally.done = await conn.fetchval("SELECT fn_purge_answer_pending()")


async def purge_ops_incidents(conn, tally) -> None:
    """이상 찾기가 적은 기록."""
    await job_setting(conn, "anomaly_rules")  # 틀리면 DB 함수도 멈춤
    tally.done = await conn.fetchval("SELECT fn_purge_ops_debug_incidents()")


async def purge_rate_counters(conn, tally) -> None:
    tally.done = await conn.fetchval("SELECT api_rate.purge_expired_counters()")


async def check_partition_owner(conn) -> None:
    if await conn.fetchval(PARTITION_OWNER_SQL, [f"public.{table}" for table in RETENTION_TABLES]):
        raise JobConfigError("분기 칸이 있는 표의 주인이 칸을 만들고 떼는 함수의 주인과 다릅니다(릴리스 준비 파일 확인)")


async def ensure_partitions(conn, tally) -> None:
    """칸이 다 있어도 주인부터 봄: 주인이 다르면 새 칸을 만들어야 하는 날에야 실패하므로 미리 알림."""
    await check_partition_owner(conn)
    async with conn.transaction():
        await conn.execute(f"SET LOCAL lock_timeout = '{PARTITION_LOCK_TIMEOUT}'")
        tally.done = len(await conn.fetchval("SELECT fn_ensure_next_quarter_partitions()"))
    with skip_failed(conn, tally, "doc_lineage_event 의 다음 분기 칸을"):  # 문서 이력의 칸. 함수가 없는 옛 DB 에서도 감사의 칸은 위에서 이미 만들어짐
        async with conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = '{PARTITION_LOCK_TIMEOUT}'")
            tally.done += len(await conn.fetchval("SELECT fn_ensure_doc_lineage_partitions()"))


async def prune_graph(conn, tally) -> None:
    try:
        backend = validate_graph_backend(os.environ.get("GRAPH_BACKEND", "pg"))
        graph = validate_age_graph_name(os.environ.get("AGE_GRAPH_NAME", DEFAULT_AGE_GRAPH_NAME))
    except ValueError as e:
        raise JobConfigError(str(e)) from None
    if backend == "age":
        await verify_age_ready(conn, graph)
        tally.done = (await rebuild_age_graph(conn, graph))["pruned"]  # 지우면서, 화면에서 되살려 PG 에만 켜진 관계를 그래프에 다시 넣음


async def _maintain_one(conn, tally, statement: str, limit_s: int) -> bool:
    """정비 문장 하나. 권한이 없으면 PostgreSQL 은 경고만 내고 성공하므로 경고도 실패로 셈."""
    problems = []

    def listen(_, message) -> None:
        if message.severity_en == "WARNING":
            problems.append(message.sqlstate)

    await conn.execute(f"SET statement_timeout = '{limit_s}s'")
    conn.add_log_listener(listen)
    try:
        await conn.execute(statement)
        await asyncio.sleep(0)  # 알림 함수는 이벤트 루프의 다음 차례에 불림
    except asyncpg.PostgresError as e:
        if conn.is_closed():
            raise
        problems.append(e.sqlstate)
    finally:
        conn.remove_log_listener(listen)
    if problems:
        tally.failed += 1
        log.warning("정비를 하지 못함: %s", statement, extra={"event": "job.maintain_skipped", "code": problems[0]})
    else:
        tally.done += 1
    return not problems


def maintain_arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--reindex", action="store_true", help="일요일이 아니어도 청크 색인을 다시 만듦(임베딩 모델을 바꾼 뒤)")


async def maintain(conn, tally, reindex: bool = False) -> None:
    """정리로 줄이 많이 지워지는 표의 자리 거두기 · 통계. 한국 날짜로 일요일이면 청크 색인 다시 만들기."""
    for table in VACUUM_TABLES:
        await _maintain_one(conn, tally, f"VACUUM (ANALYZE) {table}", STATEMENT_LIMIT_S)
    if await conn.fetchval(INVALID_INDEXES_SQL, list(REINDEX_TABLES)):  # 날마다 봄: 남아 있으면 다음 DB 배포도 멈춤
        tally.failed += 1
        log.error("못 쓰는 색인이 남아 있음(DBA 가 지워야 함). 지울 때까지 색인을 다시 만들지 않음", extra={"event": "job.invalid_index"})
        return
    if not reindex and today_kst().weekday() != SUNDAY:
        return
    for index in await conn.fetch(INDEXES_SQL, list(REINDEX_TABLES)):
        limit_s = VECTOR_INDEX_LIMIT_S if index["is_vector"] else STATEMENT_LIMIT_S
        if not await _maintain_one(conn, tally, f"REINDEX INDEX CONCURRENTLY {index['name']}", limit_s):
            return  # 끊긴 색인이 남았을 수 있어 더 만들지 않음
