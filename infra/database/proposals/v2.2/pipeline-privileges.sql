-- DBA-approved transaction only, after validating against the existing v2.2 grants.
GRANT UPDATE (intake_id) ON public.pipeline_job TO rag_pipeline;
GRANT EXECUTE ON FUNCTION public.fn_parse_doc_version_key(text) TO rag_pipeline;
GRANT UPDATE (doc_type, source_tier, knowledge_pack, is_abandoned, abandoned_at)
    ON public.document TO rag_pipeline;
