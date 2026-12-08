ALTER TABLE public.user_account OWNER TO rag_db_migrator;
ALTER TABLE public.document_version OWNER TO rag_db_migrator;
ALTER TABLE public.ontology_concept OWNER TO rag_db_migrator;
ALTER TABLE public.ontology_relation_type OWNER TO rag_db_migrator;
ALTER TABLE public.knowledge_assertion OWNER TO rag_db_migrator;
ALTER TABLE public.answer_feedback OWNER TO rag_db_migrator;
SELECT format('ALTER TABLE %s OWNER TO rag_db_migrator', relid)
FROM pg_partition_tree('public.answer_feedback')
WHERE relid <> 'public.answer_feedback'::regclass
\gexec
ALTER TABLE public.pipeline_checkpoint OWNER TO rag_db_migrator;
ALTER TABLE public.chunk OWNER TO rag_db_migrator;
ALTER TABLE public.auth_audit_log OWNER TO rag_db_migrator;
ALTER FUNCTION public.fn_block_grade_a_semantic_leak() OWNER TO rag_db_migrator;
ALTER FUNCTION public.fn_sync_doc_acl_to_semantics() OWNER TO rag_db_migrator;
ALTER FUNCTION public.v21_guard_audit_action() OWNER TO rag_db_migrator;
