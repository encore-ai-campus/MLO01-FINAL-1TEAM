-- Ingest jobs keep the read scope fixed at intake so the worker can stop when the document scope widens later.
-- Written once by the reservation INSERT and kept through finalize, retry and recovery. rag_pipeline already has
-- table-level SELECT, INSERT and DELETE on pipeline_job, so no grant or guard changes are needed.
-- All objects are explicitly qualified in public because migrate_v21.py runs with
-- SET search_path = pg_catalog, pg_temp.

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.pipeline_job')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.pipeline_job before applying 20261220_01_ingest_accepted_scope';
        END IF;
    END IF;
END;
$gate$;

ALTER TABLE public.pipeline_job
    ADD COLUMN IF NOT EXISTS accepted_security_level CHAR(1),
    ADD COLUMN IF NOT EXISTS accepted_allowed_depts TEXT[];

ALTER TABLE public.pipeline_job
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_accepted_scope,
    ADD CONSTRAINT chk_pipeline_job_accepted_scope CHECK (
        num_nonnulls(accepted_security_level, accepted_allowed_depts) = 0
        OR (
            num_nonnulls(accepted_security_level, accepted_allowed_depts) = 2
            AND job_type = 'ingest'
            AND accepted_security_level IN ('A', 'B', 'C', 'D')
        )
    );
