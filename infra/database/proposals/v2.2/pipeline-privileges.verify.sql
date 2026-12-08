SELECT
    current_database() AS target,
    has_column_privilege('rag_pipeline','public.pipeline_job','intake_id','UPDATE') AS can_confirm_intake,
    has_function_privilege('rag_pipeline','public.fn_parse_doc_version_key(text)','EXECUTE') AS can_order_versions,
    has_column_privilege('rag_pipeline','public.document','doc_type','UPDATE')
        AND has_column_privilege('rag_pipeline','public.document','source_tier','UPDATE')
        AND has_column_privilege('rag_pipeline','public.document','knowledge_pack','UPDATE')
        AND has_column_privilege('rag_pipeline','public.document','is_abandoned','UPDATE')
        AND has_column_privilege('rag_pipeline','public.document','abandoned_at','UPDATE') AS can_publish,
    has_table_privilege('rag_pipeline','public.document','DELETE') AS unsafe_delete,
    has_column_privilege('rag_pipeline','public.document','allowed_depts','UPDATE')
        OR has_column_privilege('rag_pipeline','public.document','dept_owner','UPDATE')
        OR has_column_privilege('rag_pipeline','public.document','security_level','UPDATE') AS unsafe_acl_write;
