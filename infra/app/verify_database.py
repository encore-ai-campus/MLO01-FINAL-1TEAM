"""Check the DB contract using the candidate image and the existing app credentials."""
import asyncio
import os
import re

import asyncpg


async def check():
    contract = os.environ.get("RAG_DB_CONTRACT", "v1.12")
    database = os.environ.get("RAG_DB_NAME", "rag_dev")
    if not (
        (contract == "v1.12" and database == "rag_dev")
        or (contract == "v2.1" and re.fullmatch(r"rag_v21_[a-z0-9_]{1,40}", database))
        or (contract == "v2.2" and re.fullmatch(r"rag_v22_[a-z0-9_]{1,40}", database))
    ):
        raise RuntimeError("Unrecognized DB contract and database pairing")
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10)
    try:
        async with conn.transaction(readonly=True):
            identity = await conn.fetchrow("SELECT current_user, current_database()")
            if tuple(identity) != ("rag_app", database):
                raise RuntimeError("Unexpected DB identity")
            if contract in ("v2.1", "v2.2"):
                await verify_v21(conn)
            else:
                await verify_legacy(conn)
    finally:
        await conn.close()

    if contract == "v2.2":
        await verify_auth(database)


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
        raise RuntimeError("v2.2 requires AUTH_DATABASE_URL and AUTH_PUBLIC_ORIGIN")
    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        async with conn.transaction(readonly=True):
            identity = await conn.fetchrow("SELECT current_user, current_database()")
            if tuple(identity) != ("rag_auth", database):
                raise RuntimeError("Unexpected authentication DB identity")
            await conn.fetch("""
                SELECT login_id, user_id, status, password_hash, auth_provider, name, dept_code, extra_depts, role
                FROM public.user_account LIMIT 0
            """)
            await conn.fetch("SELECT user_id, token_hash, last_seen, expires_at, revoked_at FROM upmutok_auth.session LIMIT 0")
            await conn.fetch("SELECT identifier_key, failed_count, window_started_at, locked_until FROM upmutok_auth.failure_state LIMIT 0")
            await conn.fetch("SELECT address, created_at, is_allowed, expires_at, unblocked_at FROM upmutok_auth.ip_limit LIMIT 0")
            allowed = await conn.fetchval("""
                SELECT has_table_privilege('upmutok_auth.session', 'INSERT')
                   AND has_table_privilege('upmutok_auth.session', 'UPDATE')
                   AND has_table_privilege('upmutok_auth.failure_state', 'INSERT')
                   AND has_table_privilege('upmutok_auth.failure_state', 'UPDATE')
                   AND has_table_privilege('upmutok_auth.failure_state', 'DELETE')
                   AND has_table_privilege('upmutok_auth.login_failure', 'INSERT')
                   AND has_table_privilege('upmutok_auth.ip_limit', 'INSERT')
                   AND has_function_privilege('public.crypt(text,text)', 'EXECUTE')
                   AND NOT EXISTS (
                       SELECT FROM unnest(ARRAY['action', 'actor_user_id', 'target_user_id',
                                                'detail_json', 'ip_address']) AS col(name)
                       WHERE NOT has_column_privilege('public.auth_audit_log', col.name, 'INSERT')
                   )
            """)
            if not allowed:
                raise RuntimeError("Missing v2.2 authentication privileges")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(check())
