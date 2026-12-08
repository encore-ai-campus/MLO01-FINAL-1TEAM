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
              (c.relkind IN ('r','p') AND has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE')))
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
