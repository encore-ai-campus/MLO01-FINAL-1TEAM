-- rag_batch records in pipeline_checkpoint that an archived quarter was read back and matches the database. fn_detach_archived_partition()
-- detaches a quarter only after that record. The grant is the one the main plan decided (16th reply, 4 #1): SELECT, INSERT, UPDATE and
-- no DELETE. SELECT was already there. Adds nothing else. Safe to run twice.
-- Release order: this increment before the archive job of PIPE (archive_quarters). An older application is not affected.
-- Undo: proposals/v2.4/batch-checkpoint.rollback.sql, after PIPE is back on a release without that job.

DO $checkpoint_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.pipeline_checkpoint'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The checkpoint grant requires public.pipeline_checkpoint to be owned by the migration role';
    END IF;
END;
$checkpoint_contract$;

GRANT SELECT, INSERT, UPDATE ON public.pipeline_checkpoint TO rag_batch;
REVOKE DELETE, TRUNCATE ON public.pipeline_checkpoint FROM rag_batch;
