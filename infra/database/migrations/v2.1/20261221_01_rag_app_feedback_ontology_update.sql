-- Grant rag_app column-level UPDATE for report handling on public.answer_feedback (partitioned parent)
-- and dictionary edits on public.ontology_concept (reply 30, section 2.1). is_active, source_doc_id,
-- source_type and concept_id stay closed; DELETE stays closed.
-- Prerequisite before running as rag_db_migrator:
--   ALTER TABLE public.answer_feedback OWNER TO rag_db_migrator;
--   ALTER TABLE public.ontology_concept OWNER TO rag_db_migrator;

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' AND (
        SELECT count(*) FROM pg_catalog.pg_class c
        WHERE c.oid IN (pg_catalog.to_regclass('public.answer_feedback'),
                        pg_catalog.to_regclass('public.ontology_concept'))
          AND c.relowner = 'rag_db_migrator'::regrole
    ) <> 2 THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.answer_feedback and public.ontology_concept before granting UPDATE to rag_app';
    END IF;
END;
$gate$;

GRANT UPDATE (review_status, resolved_by, resolved_at, resolution_note)
ON public.answer_feedback TO rag_app;

GRANT UPDATE (canonical_term, synonyms, description, term_type, dept_owner, related_doc_ids, knowledge_pack, security_level)
ON public.ontology_concept TO rag_app;
