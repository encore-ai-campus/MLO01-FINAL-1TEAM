-- Use only against the recorded before/after diff for this release.
REVOKE UPDATE (intake_id) ON public.pipeline_job FROM rag_pipeline;
REVOKE EXECUTE ON FUNCTION public.fn_parse_doc_version_key(text) FROM rag_pipeline;
REVOKE UPDATE (doc_type, source_tier, knowledge_pack, is_abandoned, abandoned_at)
    ON public.document FROM rag_pipeline;
