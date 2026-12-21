-- Grant rag_app SELECT on public.pipeline_job_result so restore job status (6.3)
-- can read completed, skipped and failed restore jobs (boundary contract 1.6).

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        WHERE c.oid = pg_catalog.to_regclass('public.pipeline_job_result')
          AND c.relowner = 'rag_db_migrator'::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.pipeline_job_result before granting SELECT to rag_app';
    END IF;
END;
$gate$;

GRANT SELECT ON public.pipeline_job_result TO rag_app;
