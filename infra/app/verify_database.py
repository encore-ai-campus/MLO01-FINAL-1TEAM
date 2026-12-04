"""Check the DB contract using the candidate image and the existing app credentials."""
import asyncio
import os
import re

import asyncpg


async def check():
    contract = os.environ.get("RAG_DB_CONTRACT", "v1.12")
    database = os.environ.get("RAG_DB_NAME", "rag_dev")
    required = os.environ.get("APP_IMAGE_DB_CONTRACT")
    if required and contract != required:
        raise RuntimeError("Image and configured database contract differ")
    if required == "v2.2":
        from rag_api.shared.config import Config
        from rag_shared.embed_tokens import load_verified_tokenizer

        config = Config.from_env()
        load_verified_tokenizer(config.embed_tokenizer_path, config.embed_tokenizer_sha256)
    local_auth = os.environ.get("AUTH_MODE") == "local"
    if not (
        (contract == "v1.12" and database == "rag_dev")
        or (contract == "v2.1" and re.fullmatch(r"rag_v21_[a-z0-9_]{1,40}", database))
        or (contract == "v2.2" and (database == "rag_v21_teamdev"
                                      or re.fullmatch(r"rag_v22_[a-z0-9_]{1,40}", database)))
    ):
        raise RuntimeError("Unrecognized DB contract and database pairing")
    if local_auth and contract != "v2.2":
        raise RuntimeError("LOCAL authentication requires the v2.2 contract")
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10)
    try:
        async with conn.transaction(readonly=True):
            identity = await conn.fetchrow("SELECT current_user, current_database()")
            if tuple(identity) != ("rag_app", database):
                raise RuntimeError("Unexpected DB identity")
            if contract in ("v2.1", "v2.2"):
                await verify_v21(conn)
                if contract == "v2.2":
                    await conn.fetch("SELECT is_abandoned, abandoned_at FROM public.document LIMIT 0")
                    if not await conn.fetchval("SELECT to_regclass('public.pipeline_job') IS NOT NULL"):
                        raise RuntimeError("Missing v2.2 pipeline contract")
                    if local_auth:
                        await verify_auth(database)
                        if os.environ.get("AUTH_ACCOUNT_DATABASE_URL"):
                            await verify_accounts(database)
                return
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
    finally:
        await conn.close()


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
    indexes = await conn.fetchval("""
        SELECT count(*) FROM pg_index
        WHERE indexrelid IN (to_regclass('public.idx_chunk_bm25'),
                             to_regclass('public.idx_chunk_embedding_hnsw')) AND indisvalid
    """)
    if indexes != 2:
        raise RuntimeError("Missing or invalid v2.1 RAG indexes")


async def verify_auth(database):
    conn = await asyncpg.connect(os.environ["AUTH_DATABASE_URL"], timeout=10)
    try:
        async with conn.transaction(readonly=True):
            if tuple(await conn.fetchrow("SELECT current_user, current_database()")) != ("rag_auth", database):
                raise RuntimeError("Unexpected authentication DB identity")
            await conn.fetch("SELECT login_id, password_hash FROM public.user_account LIMIT 0")
            await conn.fetch("SELECT token_hash, expires_at FROM upmutok_auth.session LIMIT 0")
            await conn.fetch("SELECT identifier_key FROM upmutok_auth.failure_state LIMIT 0")
            await conn.fetch("SELECT address FROM upmutok_auth.ip_limit LIMIT 0")
            if not await conn.fetchval("""
                SELECT has_function_privilege('upmutok_auth.record_login(uuid,text,text)', 'EXECUTE')
                   AND has_column_privilege('upmutok_auth.session', 'expires_at', 'UPDATE')
                   AND NOT has_any_column_privilege('public.user_account', 'INSERT, UPDATE')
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
                   AND NOT has_table_privilege('public.user_account', 'DELETE')
            """):
                raise RuntimeError("Unexpected account administration permissions")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(check())
