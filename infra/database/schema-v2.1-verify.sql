DO $verify$
BEGIN
    IF (SELECT count(*) FROM public.department) <> 10
       OR (SELECT count(*) FROM public.ontology_concept) <> 13
       OR EXISTS (SELECT FROM public.user_account) OR EXISTS (SELECT FROM public.auth_audit_log) THEN
        RAISE EXCEPTION 'Unexpected initialization seeds';
    END IF;
    IF (SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p')
        AND NOT relispartition AND relname IN ('department','user_account','auth_audit_log','document',
        'document_version','document_ingest_queue','chunk','ontology_concept','answer_feedback',
        'ontology_relation_type','knowledge_assertion','law_reference','law_chunk','review_task',
        'data_sync_log','pipeline_checkpoint')) <> 16 THEN RAISE EXCEPTION 'Missing v2.1 tables'; END IF;
    IF EXISTS (
        SELECT FROM (VALUES ('auth_audit_log'),('answer_feedback')) AS expected(name)
        WHERE (SELECT count(*) FROM pg_partition_tree(('public.'||name)::regclass) WHERE isleaf) <> 4
    ) THEN RAISE EXCEPTION 'Missing expected partitions'; END IF;
    IF (SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
        AND table_name IN ('document_ingest_queue','document_version') AND column_name='uploaded_by') <> 2 THEN
        RAISE EXCEPTION '15th reply uploaded_by columns missing';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_indexes WHERE schemaname='public' AND tablename='chunk'
                   AND indexdef LIKE '%USING hnsw (embedding halfvec_cosine_ops)%')
        OR NOT EXISTS (SELECT FROM pg_indexes WHERE schemaname='public' AND tablename='chunk'
                   AND indexdef LIKE '%USING bm25 (tsv_to_text(tsv))%')
        OR (SELECT format_type(atttypid,atttypmod) FROM pg_attribute
            WHERE attrelid='public.chunk'::regclass AND attname='embedding') IS DISTINCT FROM 'halfvec(1024)'
        OR (SELECT count(*) FROM pg_extension WHERE extname IN ('vector','pgcrypto','pg_textsearch','pg_trgm')) <> 4
    THEN RAISE EXCEPTION 'Search extensions, vector type or indexes missing'; END IF;
    IF EXISTS (SELECT FROM pg_class c WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
               AND (c.oid IN (SELECT relid FROM pg_partition_tree('public.auth_audit_log')
                              UNION SELECT relid FROM pg_partition_tree('public.answer_feedback'))
                    OR c.relname IN ('document','document_version','document_ingest_queue','user_account','chunk'))
               AND (has_table_privilege('rag_app',c.oid,'DELETE,TRUNCATE')
                 OR has_table_privilege('rag_pipeline',c.oid,'DELETE,TRUNCATE')
                 OR has_table_privilege('rag_batch',c.oid,'DELETE,TRUNCATE')))
       OR has_table_privilege('rag_app','public.document_ingest_queue','INSERT,UPDATE')
       OR has_column_privilege('rag_pipeline','public.document','dept_owner','UPDATE')
       OR has_column_privilege('rag_pipeline','public.user_account','password_hash','SELECT')
       OR has_table_privilege('rag_batch','public.document_ingest_queue','INSERT,UPDATE') THEN
        RAISE EXCEPTION 'Unexpected service privilege';
    END IF;
END
$verify$;
