"""Read-only capability checks for APP and PIPE images built for v2.4."""

import os


BASE_COLUMNS = (
    "SELECT content, tsv, applied_dict_version FROM public.chunk_history LIMIT 0",
    "SELECT chunk_archive_version_id, chunk_archive_sha256 FROM public.document_version LIMIT 0",
    "SELECT version, digest, settings FROM api_rate.policy LIMIT 0",
    "SELECT subject_key, state, retain_until FROM api_rate.counter LIMIT 0",
)
PIPE_COLUMNS = (
    "SELECT intake_id, warnings FROM public.document_intake LIMIT 0",
    """SELECT reservation_intake_id, reservation_uploaded_by, reservation_source_type,
              reservation_warnings, reservation_sha256, reservation_bytes, reservation_put_started_at
       FROM public.pipeline_job LIMIT 0""",
)
BASE_ACCESS = """
    SELECT has_schema_privilege('api_rate', 'USAGE')
       AND has_table_privilege('api_rate.counter', 'INSERT')
       AND has_table_privilege('api_rate.counter', 'UPDATE')
       AND has_function_privilege(to_regprocedure('public.tsv_to_text(tsvector)'), 'EXECUTE')
       AND NOT has_function_privilege(to_regprocedure('api_rate.purge_expired_counters()'), 'EXECUTE')
       AND EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'public.pipeline_job'::regclass
                       AND conname = 'chk_pipeline_job_reservation' AND convalidated)
       AND EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'public.document_version'::regclass
                       AND conname = 'chk_document_version_archive_pin' AND convalidated)
"""
APP_ACCESS = """
    SELECT has_table_privilege('api_rate.policy', 'INSERT')
       AND has_table_privilege('api_rate.policy', 'UPDATE')
       AND NOT has_any_column_privilege('public.chunk', 'UPDATE')
       AND NOT has_any_column_privilege('public.chunk_history', 'UPDATE')
"""
PIPE_ACCESS = """
    SELECT NOT has_any_column_privilege('api_rate.policy', 'UPDATE')
       AND has_table_privilege('public.document_intake', 'INSERT')
       AND has_table_privilege('public.chunk', 'DELETE')
       AND has_table_privilege('public.chunk_history', 'DELETE')
       AND has_table_privilege('public.chunk_history', 'INSERT')
       AND NOT has_any_column_privilege('public.chunk_history', 'INSERT WITH GRANT OPTION')
       AND has_column_privilege('public.chunk', 'tsv', 'UPDATE')
       AND has_column_privilege('public.chunk_history', 'tsv', 'UPDATE')
       AND NOT has_column_privilege('public.chunk', 'tsv', 'UPDATE WITH GRANT OPTION')
       AND NOT has_column_privilege('public.chunk', 'content', 'UPDATE')
       AND NOT has_column_privilege('public.chunk_history', 'content', 'UPDATE')
       AND NOT has_table_privilege('public.pipeline_job', 'UPDATE')
       AND has_column_privilege('public.pipeline_job', 'reservation_intake_id', 'UPDATE')
       AND has_column_privilege('public.pipeline_job', 'reservation_sha256', 'UPDATE')
       AND NOT has_column_privilege('public.pipeline_job', 'reservation_sha256', 'UPDATE WITH GRANT OPTION')
       AND has_column_privilege('public.document_version', 'chunk_archive_sha256', 'UPDATE')
"""
FEATURES = {
    # The two invoker bodies reviewed together for 20261208_04. A function
    # name alone also matches the incompatible v2.2 guards. The audit guard
    # accepts the 20261208_04 body, the 20261220_02 body (rag_app
    # policy_update/ojt_update/golden_export), the 20261225_02 body (rag_pipeline
    # doc_expire/builder_publish; also what the undo of 20261226_04 restores), the
    # 20261226_04 body (rag_app qa_answer), the 20261227_06 body (rag_app without builder_publish), the 20261229_01 body (rag_pipeline
    # offboarding_purge and original_mark), the 20261231_05 body (rag_app relation_update and dept_update), the 20261231_06 body (rag_pipeline
    # doc_unpublish for a removed original) and the 20261231_13 body (rag_pipeline doc_view of a downloaded original), and the link guard its 20261231_06 body too (receipts of the builder and the import), so this image
    # starts before and after each increment; drop the old digests once every database has the newest.
    "pipe-guards": {"rag_pipeline": """
        WITH expected(relation, trigger_name, proc, digests) AS (VALUES
            ('public.auth_audit_log'::regclass, 'trg_v21_guard_audit_action',
             'public.v21_guard_audit_action()'::regprocedure,
             ARRAY['597c57c5bad464e80ca9f02ff41a038841437ff45ec879ca814c57668f485a36',
                   '34ebc8ed9dce0f7b8ecdde398b1a6b8f2b8ef63c0dda2237a3b4268869f98c41',
                   '1c67be48753ace9cb6fbe14cd955da9df164e829d8792795665e3665272e82b5',
                   '530646f00a9f9f57ed7176996b25412e075d735fa03439948b764c179fee0e65',
                   '3fe0db8f045b1d739740c7727cddf05bb70403af5598cde03cd31155482a27d6',
                   'c3d726ef346ae0809f73965655f8e6f198f1532e73597fe4d542046aed9eacca',
                   '1027657628b7dc086d75412cdfee488459992d9b05c472cfc9a83f459b8c5553',
                   '39dda070ca13c9c0752c48316e2ea4d00bcc3a2aa8ce7bc5827e37bf84d9ee3b',
                   'a5b07075b7dcfaf62f92d4734b3c060606815ae81077859572e3bc9a85eeea43']),
            ('public.pipeline_job'::regclass, 'trg_pipeline_guard_intake_link',
             'public.fn_guard_pipeline_intake_link()'::regprocedure,
             ARRAY['2effe99cbd9c116ee638f31bf0c277b8298a6f47a132625318285ea1771ebfaf',
                   'ef58c95d8e03ec920e5ac49a2008f91511de0776f2f57e0f2f51e11f5e6200af'])
        )
        SELECT count(*) = 2
        FROM expected e
        JOIN pg_catalog.pg_trigger t ON t.tgrelid = e.relation AND t.tgname = e.trigger_name
        JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid AND p.oid = e.proc
        WHERE t.tgenabled IN ('O', 'A') AND NOT p.prosecdef
          AND p.proowner = 'rag_db_migrator'::regrole
          AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') = ANY(e.digests)
    """},
    "review-tasks": {"rag_app": """
        SELECT bool_and(has_column_privilege('public.review_task', name, 'UPDATE'))
           AND NOT has_table_privilege('public.review_task', 'UPDATE')
        FROM unnest(ARRAY['status', 'decided_by', 'decision_note', 'decided_at']) AS columns(name)
    """},
    "restore-results": {"rag_app": "SELECT has_table_privilege('public.pipeline_job_result', 'SELECT')"},
    "settings": {
        "rag_app": """SELECT has_table_privilege('public.system_setting', 'INSERT')
                         AND has_table_privilege('public.system_setting', 'UPDATE')
                         AND has_table_privilege('public.pack_eval_run', 'SELECT')
                         AND has_column_privilege('public.department', 'ojt_questions_json', 'UPDATE')""",
        "rag_pipeline": """SELECT has_table_privilege('public.system_setting', 'SELECT')
                              AND NOT has_any_column_privilege('public.system_setting', 'INSERT, UPDATE')""",
    },
    "document-review": {
        "rag_app": "SELECT has_column_privilege('public.document', 'review_reason', 'SELECT')",
        "rag_pipeline": "SELECT has_column_privilege('public.pipeline_job', 'reservation_requires_review', 'UPDATE')",
    },
    # 20261220_01: the intake keeps its read scope on the job row; the strengthened CHECK pairs grade and departments.
    "ingest_accepted_scope": {"rag_pipeline": """
        SELECT (SELECT count(*) = 2 FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = 'public.pipeline_job'::regclass AND NOT a.attisdropped
                  AND a.attname IN ('accepted_security_level', 'accepted_allowed_depts')
                  AND has_column_privilege(a.attrelid, a.attnum, 'SELECT')
                  AND has_column_privilege(a.attrelid, a.attnum, 'INSERT')
                  AND NOT has_column_privilege(a.attrelid, a.attnum, 'UPDATE'))
           AND EXISTS (SELECT FROM pg_catalog.pg_constraint c
                       WHERE c.conrelid = 'public.pipeline_job'::regclass
                         AND c.conname = 'chk_pipeline_job_accepted_scope' AND c.convalidated
                         AND pg_get_constraintdef(c.oid) LIKE '%(accepted_security_level IS NOT NULL)%'
                         AND pg_get_constraintdef(c.oid) LIKE '%cardinality(accepted_allowed_depts) > 0%'
                         AND pg_get_constraintdef(c.oid) LIKE '%array_position(accepted_allowed_depts, NULL::text) IS NULL%'
                         AND pg_get_constraintdef(c.oid) LIKE '%ARRAY[''ALL_EMP''::text]%'
                         AND pg_get_constraintdef(c.oid) LIKE '%ARRAY[''PUBLIC''::text]%')
    """},
    # 20261226_01: the format of an upload, and the conversion warnings shown to reviewers.
    "upload-formats": {
        "rag_app": """
        SELECT count(*) = 2 FROM pg_catalog.pg_attribute a
        WHERE a.attrelid = 'public.document_version'::regclass AND NOT a.attisdropped
          AND a.attname IN ('source_format', 'convert_warnings') AND has_column_privilege(a.attrelid, a.attnum, 'SELECT')
    """,
        "rag_pipeline": """
        SELECT (SELECT count(*) = 4 FROM pg_catalog.pg_attribute a
                WHERE NOT a.attisdropped AND has_column_privilege(a.attrelid, a.attnum, 'SELECT')
                  AND has_column_privilege(a.attrelid, a.attnum, 'INSERT')
                  AND (a.attrelid = 'public.document_version'::regclass AND a.attname IN ('source_format', 'convert_warnings')
                       OR a.attrelid = 'public.document_intake'::regclass AND a.attname = 'source_format'
                       OR a.attrelid = 'public.pipeline_job'::regclass AND a.attname = 'reservation_source_format'
                          AND has_column_privilege(a.attrelid, a.attnum, 'UPDATE')))
           AND EXISTS (SELECT FROM pg_catalog.pg_constraint WHERE conrelid = 'public.document_version'::regclass
                         AND conname = 'chk_document_version_convert_warnings' AND convalidated)
    """,
    },
    # 20261227_06: the role and the document kind an upload was accepted with, compared right before publishing.
    "ingest_accepted_basis": {"rag_pipeline": """
        SELECT (SELECT count(*) = 2 FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = 'public.pipeline_job'::regclass AND NOT a.attisdropped
                  AND a.attname IN ('accepted_role', 'accepted_doc_type')
                  AND has_column_privilege(a.attrelid, a.attnum, 'SELECT')
                  AND has_column_privilege(a.attrelid, a.attnum, 'INSERT')
                  AND NOT has_column_privilege(a.attrelid, a.attnum, 'UPDATE'))
           AND EXISTS (SELECT FROM pg_catalog.pg_constraint c
                       WHERE c.conrelid = 'public.pipeline_job'::regclass
                         AND c.conname = 'chk_pipeline_job_accepted_basis' AND c.convalidated
                         AND pg_get_constraintdef(c.oid) LIKE '%(accepted_role IS NOT NULL)%'
                         AND pg_get_constraintdef(c.oid) LIKE '%^[a-z][a-z0-9_]{1,31}$%'
                         AND pg_get_constraintdef(c.oid) LIKE '%<> ''system''::text%'
                         AND pg_get_constraintdef(c.oid) LIKE '%benchmark_reference%')
    """},
}


async def verify_v24(conn, role, feature_list=""):
    features = feature_list.split(",") if feature_list else []
    if role not in {"rag_app", "rag_pipeline"} or len(set(features)) != len(features) or any(
        role not in FEATURES.get(feature, {}) for feature in features
    ):
        raise RuntimeError("Invalid v2.4 image capabilities")
    for query in BASE_COLUMNS + (PIPE_COLUMNS if role == "rag_pipeline" else ()):
        await conn.fetch(query)
    if not await conn.fetchval(BASE_ACCESS) or not await conn.fetchval(APP_ACCESS if role == "rag_app" else PIPE_ACCESS):
        raise RuntimeError("Incomplete v2.4 database objects or service privileges")
    for feature in features:
        if feature == "settings":
            if not await conn.fetchval("""SELECT EXISTS (
                SELECT FROM public.system_setting WHERE setting_key = 'active_packs'
                  AND jsonb_typeof(setting_value) = 'object' AND version > 0
            )"""):
                raise RuntimeError("Incomplete v2.4 settings seed")
        if feature == "document-review":
            if not await conn.fetchval("""SELECT
                EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass
                          AND attname = 'requires_review' AND NOT attisdropped)
                AND EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass
                          AND attname = 'reservation_requires_review' AND NOT attisdropped)
                AND EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'public.document'::regclass
                          AND conname = 'chk_document_review_reason' AND convalidated
                          AND pg_get_constraintdef(oid) LIKE '%manual_review%')
            """):
                raise RuntimeError("Incomplete v2.4 document-review objects")
        if not await conn.fetchval(FEATURES[feature][role]):
            raise RuntimeError(f"Incomplete v2.4 {feature} database permissions")


async def verify_pipeline_release(pool):
    if os.path.isfile("/app/apps/rag_shared/image_db.py"):
        from rag_shared.image_db import check_image

        check_image("PIPE")
    expected = os.getenv("RAG_DB_CONTRACT")
    declared = os.getenv("PIPE_IMAGE_DB_CONTRACT")
    features = os.getenv("PIPE_IMAGE_DB_FEATURES", "")
    neither_v24 = expected != "v2.4" and declared != "v2.4"
    if neither_v24 and not features:
        return
    if expected != "v2.4" or declared != "v2.4":
        raise RuntimeError("PIPE image and configured database contract differ")
    database = os.environ.get("RAG_DB_NAME")
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        if tuple(await conn.fetchrow("SELECT current_user, current_database()")) != ("rag_pipeline", database):
            raise RuntimeError("Unexpected PIPE DB identity")
        await verify_v24(conn, "rag_pipeline", features)
