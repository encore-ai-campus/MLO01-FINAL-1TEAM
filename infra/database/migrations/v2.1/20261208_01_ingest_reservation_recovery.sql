-- Ingest reservation recovery columns, consistency check and rag_pipeline grants (22nd reply 5-1).

DO $$
DECLARE legacy bigint;
BEGIN
    SELECT count(*) INTO legacy FROM public.pipeline_job WHERE job_type = 'ingest' AND job_status = 'reserved';
    IF legacy > 0 THEN
        RAISE WARNING '% legacy ingest reservations have no recovery identity; preserve and investigate before cutover', legacy;
    END IF;
END $$;

ALTER TABLE public.pipeline_job
    ADD COLUMN reservation_intake_id uuid,
    ADD COLUMN reservation_uploaded_by uuid,
    ADD COLUMN reservation_source_type varchar(32),
    ADD COLUMN reservation_warnings text[],
    ADD COLUMN reservation_sha256 varchar(64),
    ADD COLUMN reservation_bytes bigint,
    ADD COLUMN reservation_put_started_at timestamptz,
    ADD CONSTRAINT chk_pipeline_job_reservation CHECK (
        num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
                     reservation_sha256, reservation_bytes, reservation_put_started_at) = 0
        OR (
            job_type = 'ingest' AND job_status = 'reserved'
            AND num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings) = 4
            AND num_nonnulls(reservation_sha256, reservation_bytes, reservation_put_started_at) IN (0, 3)
            AND (reservation_bytes IS NULL OR reservation_bytes >= 0)
            AND (reservation_sha256 IS NULL OR reservation_sha256 ~ '^[0-9a-f]{64}$')
        )
    );

GRANT SELECT (reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
              reservation_sha256, reservation_bytes, reservation_put_started_at),
      INSERT (reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings),
      UPDATE (reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
              reservation_sha256, reservation_bytes, reservation_put_started_at)
ON public.pipeline_job TO rag_pipeline;
