"""Startup and publication checks for the shared rate-limit PostgreSQL schema."""
import asyncio

import asyncpg

# 앱이 뜨지 않을 때 운영자가 보는 글. 하는 법은 api_limits.md
OFF = "한도 없이 띄우려면 APP 의 한도 파일(RAG_API_LIMITS_FILE)에 enabled: false 와 DB 의 판보다 높은 version 을 적습니다"
NO_TABLE = "호출 한도가 켜져 있는데 DB 에 api_rate 표가 없습니다. 증분 20261208_03 을 먼저 넣습니다. 한도 없이 띄우려면 이 앱의 한도 파일(RAG_API_LIMITS_FILE)에 enabled: false 를 적습니다"
NO_COUNTER = (
    "호출 한도가 켜져 있는데 api_rate.counter 표가 없거나 구조·권한(SELECT, INSERT, UPDATE)이 맞지 않습니다. "
    f"증분 20261208_03 과 권한 부여를 먼저 확인합니다. {OFF}"
)
NO_POLICY = "DB 에 게시된 호출 한도 정책이 없습니다. 정책은 APP(rag_api)이 게시하므로 APP 을 먼저 띄웁니다"
NO_KEY = (f"호출 한도가 켜져 있는데 RAG_RATE_LIMIT_KEY 가 없거나 꼴이 틀립니다. openssl rand -hex 32 로 만든 값 하나를 APP 과 PIPE 에"
          f" 똑같이 넣고 다시 띄웁니다. {OFF}")
OTHER_KEY = ("RAG_RATE_LIMIT_KEY 가 DB 에 등록된 열쇠와 다릅니다. APP 과 PIPE 의 값이 같은지 봅니다. 열쇠를 바꾼 것이면 api_limits.md 의"
             f" '열쇠 바꾸기'대로 합니다. {OFF}")

CHECK_COUNTER = """
WITH target AS (SELECT to_regclass('api_rate.counter') AS rel)
SELECT CASE
    WHEN t.rel IS NULL THEN false
    ELSE EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class c
        WHERE c.oid = t.rel
          AND c.relkind IN ('r', 'p')
          AND pg_catalog.has_schema_privilege(c.relnamespace, 'USAGE')
          AND (
              SELECT count(*) = 4
              FROM pg_catalog.pg_attribute a
              WHERE a.attrelid = c.oid
                AND a.attnum > 0
                AND NOT a.attisdropped
                AND a.attname IN ('subject_key', 'state', 'last_seen', 'retain_until')
                AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT')
                AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'INSERT')
                AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'UPDATE')
          )
          AND EXISTS (
              SELECT 1
              FROM pg_catalog.pg_index i
              JOIN pg_catalog.pg_attribute sk
                ON sk.attrelid = c.oid
               AND sk.attname = 'subject_key'
               AND sk.attnum > 0
               AND NOT sk.attisdropped
              WHERE i.indrelid = c.oid
                AND i.indisunique
                AND i.indisvalid
                AND i.indimmediate
                AND i.indpred IS NULL
                AND i.indnkeyatts = 1
                AND i.indkey[0] = sk.attnum
          )
    )
END
FROM target t
"""


class PolicyUnavailable(RuntimeError):
    pass


async def _run_counter_check(conn_or_pool) -> bool:
    try:
        return bool(await conn_or_pool.fetchval(CHECK_COUNTER))
    except (asyncpg.InsufficientPrivilegeError, asyncpg.UndefinedTableError):
        return False


async def verify_counter(conn_or_pool, timeout_s: float | None = None) -> None:
    if timeout_s is None:
        ok = await _run_counter_check(conn_or_pool)
    else:
        async with asyncio.timeout(timeout_s):
            ok = await _run_counter_check(conn_or_pool)
    if not ok:
        raise PolicyUnavailable(NO_COUNTER)
