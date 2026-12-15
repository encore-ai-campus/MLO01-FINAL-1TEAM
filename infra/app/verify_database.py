"""Check the DB contract using the candidate image and the existing app credentials."""
import asyncio
import os
import re

import asyncpg


SCHEMA_RELEASE_SQL = """
WITH markers AS (
    SELECT to_regclass('public.document_ingest_queue') IS NOT NULL AS legacy_queue,
           to_regclass('public.document_intake') AS intake,
           to_regclass('public.pipeline_job') IS NOT NULL AS jobs,
           to_regclass('public.pipeline_job_result') IS NOT NULL AS results,
           to_regclass('public.chunk_history') IS NOT NULL AS chunk_history,
           to_regclass('api_rate.policy') IS NOT NULL AS rate_policy
), contract AS (
    SELECT *, EXISTS (SELECT FROM pg_attribute WHERE attrelid = intake
                         AND attname = 'warnings' AND attnum > 0 AND NOT attisdropped) AS warnings,
           EXISTS (SELECT FROM pg_attribute a JOIN pg_attrdef d
                     ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                    WHERE a.attrelid = intake AND a.attname = 'warnings' AND NOT a.attisdropped
                      AND a.atttypid = 'text[]'::regtype AND a.attnotnull
                      AND pg_get_expr(d.adbin, d.adrelid) = '''{}''::text[]') AS valid_warnings
    FROM markers
)
SELECT CASE WHEN chunk_history AND rate_policy AND intake IS NOT NULL AND jobs AND results AND valid_warnings THEN 'v2.4'
            WHEN chunk_history OR rate_policy THEN NULL
            WHEN intake IS NOT NULL AND jobs AND results AND valid_warnings THEN 'v2.3'
            WHEN intake IS NOT NULL AND jobs AND results AND NOT warnings THEN 'v2.2'
            WHEN intake IS NULL AND NOT jobs AND NOT results AND legacy_queue THEN 'v2.1'
       END
FROM contract
"""


async def check():
    # New images own their declaration. Compose must not change or erase it.
    if os.path.isfile("/app/apps/rag_shared/image_db.py"):
        from rag_shared.image_db import check_image

        check_image("APP")
    contract = os.environ.get("RAG_DB_CONTRACT", "v1.12")
    database = os.environ.get("RAG_DB_NAME", "rag_dev")
    required = os.environ.get("APP_IMAGE_DB_CONTRACT")
    compatible = {"v2.1": {"v2.1"}, "v2.2": {"v2.2", "v2.3"}, "v2.3": {"v2.3"}, "v2.4": {"v2.4"}}
    features = os.environ.get("APP_IMAGE_DB_FEATURES", "")
    if (contract == "v2.4" or features) and required != "v2.4":
        raise RuntimeError("v2.4 requires a declared APP image contract")
    if required and contract not in compatible.get(required, {required}):
        raise RuntimeError("Image and configured database contract differ")
    if required in {"v2.2", "v2.3", "v2.4"}:
        from rag_api.shared.config import Config
        from rag_shared.embed_tokens import load_verified_tokenizer

        config = Config.from_env()
        load_verified_tokenizer(config.embed_tokenizer_path, config.embed_tokenizer_sha256)
    local_auth = os.environ.get("AUTH_MODE") == "local"
    if not (
        (contract == "v1.12" and database == "rag_dev")
        or (contract == "v2.1" and re.fullmatch(r"rag_v21_[a-z0-9_]{1,40}", database))
        or (contract in {"v2.2", "v2.3", "v2.4"} and (database == "rag_v21_teamdev"
              or re.fullmatch(r"rag_v2[234]_[a-z0-9_]{1,40}", database)))
    ):
        raise RuntimeError("Unrecognized DB contract and database pairing")
    if local_auth and contract not in {"v2.2", "v2.3", "v2.4"}:
        raise RuntimeError("LOCAL authentication requires the versioned v2.2 or later contract")
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10)
    try:
        async with conn.transaction(readonly=True):
            identity = await conn.fetchrow("SELECT current_user, current_database()")
            if tuple(identity) != ("rag_app", database):
                raise RuntimeError("Unexpected DB identity")
            if contract in compatible:
                actual = await conn.fetchval(SCHEMA_RELEASE_SQL)
                if actual not in compatible[contract]:
                    raise RuntimeError(f"Expected DB contract {contract}; detected {actual or 'unknown/partial'}")
                await verify_v21(conn)
                if actual in {"v2.2", "v2.3", "v2.4"}:
                    await conn.fetch("SELECT is_abandoned, abandoned_at FROM public.document LIMIT 0")
                if actual == "v2.4":
                    from rag_shared.db_contract_v24 import verify_v24

                    await verify_v24(conn, "rag_app", features)
                print(f"Verified RAG DB schema {actual}")
            else:
                await verify_legacy(conn)
    finally:
        await conn.close()

    if local_auth:
        await verify_auth(database)
        if os.environ.get("AUTH_ACCOUNT_DATABASE_URL"):
            await verify_accounts(database)


async def verify_legacy(conn):
    # Parse, plan and check access to the current RAG columns and search functions.
    await conn.fetch("""
        SELECT d.current_version_id, d.allowed_depts, d.ontology_graph_meta,
               v.raw_markdown, v.version_status, c.embedding,
               tsv_to_text(c.tsv) <@> to_bm25query('check','idx_chunks_bm25')
        FROM documents d JOIN document_versions v ON v.doc_id=d.doc_id
        JOIN chunks c ON c.version_id=v.version_id
        LIMIT 0
    """)
    await conn.fetch("SELECT pack_labels, ojt_questions FROM departments LIMIT 0")
    await conn.fetch("SELECT dict_version, synonyms FROM ontology_concepts LIMIT 0")
    indexes = await conn.fetchval("""
        SELECT count(*) FROM pg_index
        WHERE indexrelid IN (to_regclass('public.idx_chunks_bm25'),
                             to_regclass('public.idx_chunks_embedding_hnsw')) AND indisvalid
    """)
    if indexes != 2:
        raise RuntimeError("Missing or invalid RAG indexes")


async def verify_v21(conn):
    await conn.fetch("""
        SELECT d.current_version_id, d.allowed_depts, d.security_level,
               v.raw_markdown, v.version_status, c.embedding,
               tsv_to_text(c.tsv) <@> to_bm25query('check','idx_chunk_bm25')
        FROM document d JOIN document_version v ON v.doc_id=d.doc_id
        JOIN chunk c ON c.version_id=v.version_id
        LIMIT 0
    """)
    await conn.fetch("SELECT pack_labels_json, ojt_questions_json FROM department LIMIT 0")
    await conn.fetch("SELECT dict_version, synonyms, allowed_depts, related_doc_ids FROM ontology_concept LIMIT 0")
    await conn.fetch("SELECT assertion_id FROM knowledge_assertion LIMIT 0")
    indexes = await conn.fetchval("""
        SELECT count(*) FROM pg_index
        WHERE indexrelid IN (to_regclass('public.idx_chunk_bm25'),
                             to_regclass('public.idx_chunk_embedding_hnsw')) AND indisvalid
    """)
    if indexes != 2:
        raise RuntimeError("Missing or invalid v2.1 RAG indexes")


async def verify_auth(database):
    dsn = os.environ.get("AUTH_DATABASE_URL")
    if not dsn or not os.environ.get("AUTH_PUBLIC_ORIGIN"):
        raise RuntimeError("LOCAL requires AUTH_DATABASE_URL and AUTH_PUBLIC_ORIGIN")
    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        async with conn.transaction(readonly=True):
            if tuple(await conn.fetchrow("SELECT current_user, current_database()")) != ("rag_auth", database):
                raise RuntimeError("Unexpected authentication DB identity")
            await conn.fetch("""
                SELECT login_id, user_id, status, password_hash, auth_provider, name, dept_code, extra_depts, role
                FROM public.user_account LIMIT 0
            """)
            await conn.fetch("SELECT user_id, token_hash, last_seen, expires_at, revoked_at FROM upmutok_auth.session LIMIT 0")
            await conn.fetch("SELECT identifier_key, failed_count, window_started_at, locked_until FROM upmutok_auth.failure_state LIMIT 0")
            await conn.fetch("SELECT address, created_at, is_allowed, expires_at FROM upmutok_auth.ip_limit LIMIT 0")
            if not await conn.fetchval("""
                SELECT has_function_privilege('upmutok_auth.record_login(uuid,text,text)', 'EXECUTE')
                   AND has_function_privilege('public.crypt(text,text)', 'EXECUTE')
                   AND NOT EXISTS (
                       SELECT FROM unnest(ARRAY['token_hash', 'last_seen', 'expires_at', 'revoked_at']) AS col(name)
                       WHERE NOT has_column_privilege('upmutok_auth.session', col.name, 'UPDATE')
                   )
                   AND NOT EXISTS (
                       SELECT FROM unnest(ARRAY['user_id', 'token_hash', 'created_at', 'last_seen', 'expires_at']) AS col(name)
                       WHERE NOT has_column_privilege('upmutok_auth.session', col.name, 'INSERT')
                   )
                   AND has_table_privilege('upmutok_auth.failure_state', 'INSERT')
                   AND has_table_privilege('upmutok_auth.failure_state', 'UPDATE')
                   AND has_table_privilege('upmutok_auth.failure_state', 'DELETE')
                   AND has_column_privilege('upmutok_auth.login_failure', 'identifier_key', 'INSERT')
                   AND has_column_privilege('upmutok_auth.ip_limit', 'address', 'INSERT')
                   AND NOT has_any_column_privilege('public.user_account', 'INSERT, UPDATE')
                   AND NOT has_any_column_privilege('public.auth_audit_log', 'INSERT, UPDATE')
                   AND NOT has_table_privilege('public.user_account', 'DELETE, TRUNCATE')
                   AND NOT has_table_privilege('public.auth_audit_log', 'DELETE, TRUNCATE')
            """):
                raise RuntimeError("Unexpected LOCAL authentication permissions")
    finally:
        await conn.close()


async def verify_accounts(database):
    conn = await asyncpg.connect(os.environ["AUTH_ACCOUNT_DATABASE_URL"], timeout=10)
    try:
        async with conn.transaction(readonly=True):
            if tuple(await conn.fetchrow("SELECT current_user, current_database()")) != ("rag_account_ops", database):
                raise RuntimeError("Unexpected account administration DB identity")
            if not await conn.fetchval("""
                SELECT has_function_privilege('upmutok_accounts.register(uuid,text,text,text,text)', 'EXECUTE')
                   AND has_function_privilege('upmutok_accounts.pending(uuid)', 'EXECUTE')
                   AND has_function_privilege('upmutok_accounts.approve(uuid,uuid,text,text,text)', 'EXECUTE')
                   AND NOT has_any_column_privilege('public.user_account', 'SELECT, INSERT, UPDATE')
                   AND NOT has_table_privilege('public.user_account', 'DELETE, TRUNCATE')
                   AND NOT has_any_column_privilege('public.auth_audit_log', 'INSERT, UPDATE')
                   AND NOT has_table_privilege('public.auth_audit_log', 'DELETE, TRUNCATE')
                   AND NOT has_schema_privilege('upmutok_auth', 'USAGE')
            """):
                raise RuntimeError("Unexpected account administration permissions")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(check())
