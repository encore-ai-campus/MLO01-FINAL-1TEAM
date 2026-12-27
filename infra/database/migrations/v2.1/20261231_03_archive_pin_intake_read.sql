-- Three small corrections of rules and rights. No row that exists changes: the release tool would refuse it (infra/database/db-cicd.md).
-- 1. chk_document_version_archive_pin also refuses a pinned archive whose address is only white space (25th reply, line 52), with the text of
--    the v2.5 draft (migration_v2.4_to_v2.5_draft.sql:61-72). Rows that break it stop this file with their number, nothing is changed. The
--    constraint stays validated: an application does not start without it (rag_shared/db_contract_v24.py).
-- 2. rag_app reads seven columns of document_intake (16th reply, line 198; 20261202_01 took the read away and gave back only the two job
--    tables). Closed on purpose: the address and hash of the original, who sent it, the warnings (an unknown key is text of the sender) and
--    the lineage key (a file path in a bulk import).
-- 3. rag_batch may read and lock the first quarter and the default partition of doc_lineage_event. fn_ensure_doc_lineage_partitions() gives
--    this only to the next two quarters, so the first one could never be compared with the lake and detached (25th reply, line 73).
-- Release order: any. An older application keeps working. Once every application instance is new, a DBA runs
-- proposals/v2.4/decision-note.data.sql, which empties the reasons older instances left in review_task.
-- Undo: proposals/v2.4/archive-pin-intake-read.rollback.sql. Safe to run twice.

DO $archive_pin_contract$
DECLARE
    v_blank BIGINT;
BEGIN
    IF EXISTS (
        SELECT FROM unnest(ARRAY['document_version', 'document_intake', 'doc_lineage_event_2026_q4', 'doc_lineage_event_default']) AS t(name)
        LEFT JOIN pg_catalog.pg_class c ON c.oid = to_regclass('public.' || t.name)
        WHERE c.relowner IS DISTINCT FROM current_user::regrole AND (c.oid IS NOT NULL OR t.name NOT LIKE 'doc_lineage_event%')
    ) THEN
        RAISE EXCEPTION 'document_version, document_intake and the partitions of doc_lineage_event must be owned by the migration role';
    END IF;
    SELECT count(*) INTO v_blank FROM public.document_version
    WHERE (chunk_archive_version_id IS NOT NULL OR chunk_archive_sha256 IS NOT NULL) AND chunk_archive_uri !~ '[^[:space:]]';
    IF v_blank > 0 THEN
        RAISE EXCEPTION '% rows of document_version pin an archive without an address', v_blank;
    END IF;
END;
$archive_pin_contract$;

ALTER TABLE public.document_version
    DROP CONSTRAINT IF EXISTS chk_document_version_archive_pin,
    ADD CONSTRAINT chk_document_version_archive_pin CHECK (
        (chunk_archive_version_id IS NULL AND chunk_archive_sha256 IS NULL)
        OR (
            chunk_archive_uri IS NOT NULL
            AND chunk_archive_uri ~ '[^[:space:]]'
            AND chunk_archive_version_id IS NOT NULL
            AND btrim(chunk_archive_version_id) NOT IN ('', 'null')
            AND chunk_archive_sha256 IS NOT NULL
            AND chunk_archive_sha256 ~ '^[0-9a-f]{64}$'
        )
    );

GRANT SELECT (intake_id, kind, via, source_type, source_format, trace_id, created_at) ON public.document_intake TO rag_app;

DO $lineage_read$
DECLARE
    v_part TEXT;
BEGIN
    -- A database made after 2026 has no such quarter, and a detached one is gone from here.
    FOREACH v_part IN ARRAY ARRAY['doc_lineage_event_2026_q4', 'doc_lineage_event_default'] LOOP
        IF to_regclass('public.' || v_part) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT, MAINTAIN ON TABLE public.%I TO rag_batch', v_part);
        END IF;
    END LOOP;
END;
$lineage_read$;
