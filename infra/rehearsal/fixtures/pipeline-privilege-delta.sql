-- Fixture only. Candidate for DBA review, outside the automatic migration path.
-- Intake sets its foreign key when moving a reserved job to pending.
GRANT UPDATE (intake_id) ON public.pipeline_job TO rag_pipeline;
-- The worker orders existing document versions before it publishes a new one.
GRANT EXECUTE ON FUNCTION public.fn_parse_doc_version_key(text) TO rag_pipeline;
-- Publication refreshes source metadata and clears the abandoned marker.
-- Ownership, ACL columns, and row deletion are outside this grant.
GRANT UPDATE (doc_type, source_tier, knowledge_pack, is_abandoned, abandoned_at)
    ON public.document TO rag_pipeline;
