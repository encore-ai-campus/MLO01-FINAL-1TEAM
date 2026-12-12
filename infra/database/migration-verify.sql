-- Checks for a populated v2.1 database. Seed counts belong to initialization.
DO $verify$
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR current_setting('server_version_num')::int / 10000 <> 17
       OR EXISTS (
           SELECT FROM unnest(ARRAY[
             'department','user_account','auth_audit_log','document','document_version',
             'document_ingest_queue','chunk','ontology_concept','answer_feedback',
             'ontology_relation_type','knowledge_assertion','law_reference','law_chunk',
             'review_task','data_sync_log','pipeline_checkpoint'
           ]) AS expected(name) WHERE to_regclass('public.' || name) IS NULL
       ) OR (SELECT count(*) FROM pg_extension
             WHERE extname IN ('vector','pgcrypto','pg_textsearch','pg_trgm')) <> 4
       OR (SELECT format_type(atttypid,atttypmod) FROM pg_attribute
           WHERE attrelid='public.chunk'::regclass AND attname='embedding') IS DISTINCT FROM 'halfvec(1024)'
       OR EXISTS (
           SELECT FROM pg_constraint WHERE connamespace='public'::regnamespace AND NOT convalidated
       ) OR EXISTS (
           SELECT FROM pg_index WHERE indrelid='public.chunk'::regclass AND NOT indisvalid
       ) OR (SELECT count(DISTINCT am.amname) FROM pg_index i
           JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
           WHERE i.indrelid='public.chunk'::regclass AND am.amname IN ('bm25','hnsw')) <> 2 THEN
        RAISE EXCEPTION 'The v2.1 schema, constraints or search indexes are incomplete';
    END IF;
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('rag_app','rag_pipeline','rag_batch')
        AND rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 3
       OR EXISTS (
           SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.member, m.roleid)
           WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch')
       ) OR EXISTS (
           SELECT FROM pg_roles r JOIN pg_class c ON c.relnamespace='public'::regnamespace
           WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch') AND
             (r.oid = c.relowner OR has_schema_privilege(r.oid,'public','CREATE') OR
              (c.relkind IN ('r','p') AND
                (has_table_privilege(r.oid,c.oid,'TRUNCATE')
                 OR (has_table_privilege(r.oid,c.oid,'DELETE')
                     AND NOT (r.rolname='rag_pipeline' AND c.relname='pipeline_job')))))
       )
       OR NOT has_table_privilege('rag_app','public.document','SELECT')
       OR NOT has_table_privilege('rag_pipeline','public.document_ingest_queue','INSERT')
       OR NOT has_table_privilege('rag_batch','public.chunk','MAINTAIN')
       OR has_table_privilege('rag_app','public.document_ingest_queue','INSERT,UPDATE')
       OR has_table_privilege('rag_batch','public.document_ingest_queue','INSERT,UPDATE')
       OR has_column_privilege('rag_pipeline','public.document','dept_owner','UPDATE')
       OR has_column_privilege('rag_app','public.user_account','password_hash','SELECT')
       OR has_column_privilege('rag_pipeline','public.user_account','password_hash','SELECT')
       OR has_column_privilege('rag_batch','public.user_account','password_hash','UPDATE') THEN
        RAISE EXCEPTION 'Unexpected v2.1 service privileges';
    END IF;
    IF to_regclass('public.pipeline_job') IS NOT NULL THEN
        IF to_regclass('public.document_intake') IS NULL
           OR to_regclass('public.pipeline_job_result') IS NULL
           OR NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.user_account'::regclass
                          AND attname='login_id' AND attnotnull AND NOT attisdropped)
           OR NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.pipeline_job'::regclass
                          AND tgname='trg_pipeline_job_guard_insert' AND tgenabled IN ('O','A'))
           OR NOT has_table_privilege('rag_pipeline','public.pipeline_job','DELETE')
           OR NOT has_column_privilege('rag_app','public.pipeline_job','target_version_id','INSERT')
           OR has_any_column_privilege('rag_app','public.pipeline_job','UPDATE')
           OR has_any_column_privilege('rag_app','public.document_intake','INSERT')
           OR has_any_column_privilege('rag_pipeline','public.chunk','UPDATE')
           OR has_column_privilege('rag_pipeline','public.document_version','raw_markdown','UPDATE')
           OR has_column_privilege('rag_pipeline','public.document_version','content_hash','UPDATE')
           OR has_column_privilege('rag_pipeline','public.document_version','doc_version','UPDATE')
           OR EXISTS (
               SELECT FROM pg_class c
               CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl
               WHERE c.relnamespace='public'::regnamespace
                 AND c.relname IN ('document_intake','pipeline_job','pipeline_job_result') AND acl.grantee=0
           )
           OR (SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace
               AND proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                 'fn_purge_doc_chunks','fn_redact_offboarded_version','fn_redact_offboarded_chunk',
                 'fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
               AND prosecdef AND proowner='rag_db_migrator'::regrole
               AND proconfig @> ARRAY['search_path=pg_catalog, pg_temp']) <> 7
           OR EXISTS (
               SELECT FROM pg_proc p CROSS JOIN pg_roles r
               WHERE p.pronamespace='public'::regnamespace
                 AND p.proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                   'fn_guard_pipeline_job_insert','fn_guard_pipeline_intake_link','fn_purge_doc_chunks','fn_redact_offboarded_version',
                   'fn_redact_offboarded_chunk','fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
                 AND r.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_auth','rag_teamdev_ro')
                 AND has_function_privilege(r.oid,p.oid,'EXECUTE')
           )
           OR EXISTS (
               SELECT FROM pg_proc p
               CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) acl
               WHERE p.pronamespace='public'::regnamespace
                 AND p.proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                   'fn_guard_pipeline_job_insert','fn_guard_pipeline_intake_link','fn_purge_doc_chunks','fn_redact_offboarded_version',
                   'fn_redact_offboarded_chunk','fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
                 AND acl.grantee=0 AND acl.privilege_type='EXECUTE'
           ) THEN
            RAISE EXCEPTION 'The v2.2 schema or its privilege contract is incomplete';
        END IF;
    END IF;
END;
$verify$;

DO $definers$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_roles owner ON owner.oid = p.proowner
        WHERE p.prosecdef AND n.nspname IN ('public', 'upmutok_auth')
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                          AND d.objid = p.oid AND d.deptype = 'e')
          AND (owner.rolcanlogin OR owner.rolsuper OR owner.rolbypassrls OR owner.rolcreaterole
               OR NOT coalesce('search_path=pg_catalog, pg_temp' = ANY(p.proconfig), false)
               OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                          WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION 'Unsafe application SECURITY DEFINER owner, search_path or PUBLIC grant';
    END IF;
END;
$definers$;
