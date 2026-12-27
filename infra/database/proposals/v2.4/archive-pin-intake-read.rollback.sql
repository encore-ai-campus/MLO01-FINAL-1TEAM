-- Undo 20261231_03, as the migration role. First put back the older applications: a newer one that reads document_intake fails without the read.
-- The reasons emptied in review_task.decision_note do not come back. They are in auth_audit_log (doc_reject, doc_unpublish: detail_json.reason).
ALTER TABLE public.document_version
    DROP CONSTRAINT IF EXISTS chk_document_version_archive_pin,
    ADD CONSTRAINT chk_document_version_archive_pin CHECK (
        (chunk_archive_version_id IS NULL AND chunk_archive_sha256 IS NULL)
        OR (chunk_archive_uri IS NOT NULL AND chunk_archive_version_id IS NOT NULL
            AND btrim(chunk_archive_version_id) NOT IN ('', 'null')
            AND chunk_archive_sha256 IS NOT NULL AND chunk_archive_sha256 ~ '^[0-9a-f]{64}$')
    );

REVOKE SELECT (intake_id, kind, via, source_type, source_format, trace_id, created_at) ON public.document_intake FROM rag_app;

DO $lineage_read$
DECLARE
    v_part TEXT;
BEGIN
    FOREACH v_part IN ARRAY ARRAY['doc_lineage_event_2026_q4', 'doc_lineage_event_default'] LOOP
        IF to_regclass('public.' || v_part) IS NOT NULL THEN
            EXECUTE format('REVOKE SELECT, MAINTAIN ON TABLE public.%I FROM rag_batch', v_part);
        END IF;
    END LOOP;
END;
$lineage_read$;
