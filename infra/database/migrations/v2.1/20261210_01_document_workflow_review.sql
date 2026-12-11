-- Document workflow policy review columns, CHECK constraints, and least-privilege grant.
-- All objects are explicitly qualified in public because migrate_v21.py runs with
-- SET search_path = pg_catalog, pg_temp.

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.document')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.document before applying 20261210_01_document_workflow_review';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.document_intake')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.document_intake before applying 20261210_01_document_workflow_review';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.pipeline_job')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.pipeline_job before applying 20261210_01_document_workflow_review';
        END IF;
    END IF;
END;
$gate$;

DO $review_reason$
DECLARE
    cname text;
BEGIN
    FOR cname IN
        SELECT c.conname
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attname = 'review_reason'
         AND NOT a.attisdropped
        WHERE c.conrelid = pg_catalog.to_regclass('public.document')
          AND c.contype = 'c'
          AND c.conkey = ARRAY[a.attnum]
    LOOP
        EXECUTE pg_catalog.format('ALTER TABLE public.document DROP CONSTRAINT %I', cname);
    END LOOP;

    ALTER TABLE public.document
        ADD CONSTRAINT chk_document_review_reason
        CHECK (review_reason IN ('low_confidence', 'sensitive_dept', 'quarterly_overdue', 'manual_review'));
END;
$review_reason$;

ALTER TABLE public.document_intake
    ADD COLUMN IF NOT EXISTS requires_review BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.pipeline_job
    ADD COLUMN IF NOT EXISTS reservation_requires_review BOOLEAN;

UPDATE public.pipeline_job
SET reservation_requires_review = FALSE
WHERE job_type = 'ingest'
  AND job_status = 'reserved'
  AND reservation_intake_id IS NOT NULL
  AND reservation_requires_review IS NULL;

ALTER TABLE public.pipeline_job
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_reservation,
    ADD CONSTRAINT chk_pipeline_job_reservation CHECK (
        num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
                     reservation_requires_review, reservation_sha256, reservation_bytes, reservation_put_started_at) = 0
        OR (
            job_type = 'ingest' AND job_status = 'reserved'
            AND num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type,
                             reservation_warnings, reservation_requires_review) = 5
            AND num_nonnulls(reservation_sha256, reservation_bytes, reservation_put_started_at) IN (0, 3)
            AND (reservation_bytes IS NULL OR reservation_bytes >= 0)
            AND (reservation_sha256 IS NULL OR reservation_sha256 ~ '^[0-9a-f]{64}$')
        )
    );

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'rag_pipeline') THEN
        GRANT UPDATE (reservation_requires_review) ON public.pipeline_job TO rag_pipeline;
    END IF;
END;
$grants$;
