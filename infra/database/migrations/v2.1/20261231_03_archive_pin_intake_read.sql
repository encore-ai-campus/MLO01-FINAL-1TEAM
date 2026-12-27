-- Four small corrections of rules and rights.
-- 1. chk_document_version_archive_pin also refuses a pinned archive whose address is only white space (25th reply, line 52), with the text of
--    the v2.5 draft (migration_v2.4_to_v2.5_draft.sql:61-72). Rows that break it stop this file with their number, nothing is changed. The
--    constraint stays validated: an application does not start without it (rag_shared/db_contract_v24.py).
-- 2. rag_app reads seven columns of document_intake (16th reply, line 198; 20261202_01 took the read away and gave back only the two job
--    tables). Closed on purpose: the address and hash of the original, who sent it, the warnings (an unknown key is text of the sender) and
--    the lineage key (a file path in a bulk import).
-- 3. rag_batch may read and lock the first quarter and the default partition of doc_lineage_event. fn_ensure_doc_lineage_partitions() gives
--    this only to the next two quarters, so the first one could never be compared with the lake and detached (25th reply, line 73).
-- 4. The reason of a rejection or of a withdrawal stays only in the audit row (documents_admin.md section 8). review_task.decision_note is
--    emptied where the audit row of the same target holds the same reason. A row without one is kept and counted in a NOTICE; its audit
--    row may have left the database with its quarter.
-- Release order: any. An older application keeps working and may write further reasons until it is replaced: run this file again then.
-- Undo: proposals/v2.4/archive-pin-intake-read.rollback.sql. The emptied reasons do not come back. Safe to run twice.

DO $archive_pin_contract$
DECLARE
    v_blank BIGINT;
BEGIN
    IF EXISTS (
        SELECT FROM unnest(ARRAY['document_version', 'document_intake', 'review_task', 'doc_lineage_event_2026_q4', 'doc_lineage_event_default']) AS t(name)
        LEFT JOIN pg_catalog.pg_class c ON c.oid = to_regclass('public.' || t.name)
        WHERE c.relowner IS DISTINCT FROM current_user::regrole AND (c.oid IS NOT NULL OR t.name NOT LIKE 'doc_lineage_event%')
    ) THEN
        RAISE EXCEPTION 'document_version, document_intake, review_task and the partitions of doc_lineage_event must be owned by the migration role';
    END IF;
    IF NOT has_table_privilege('public.auth_audit_log', 'SELECT') THEN
        RAISE EXCEPTION 'The migration role must be able to read public.auth_audit_log';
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

DO $reasons$
DECLARE
    v_kept BIGINT;
BEGIN
    UPDATE public.review_task t
       SET decision_note = NULL
     WHERE t.status = 'rejected'
       AND t.decision_note IS NOT NULL
       AND EXISTS (
           SELECT FROM public.auth_audit_log a
           WHERE a.detail_json ->> 'reason' = t.decision_note
             AND CASE t.task_type WHEN 'doc_classify' THEN a.action = 'doc_reject' WHEN 'quarterly_overdue' THEN a.action = 'doc_unpublish' ELSE false END
             AND CASE t.target_type WHEN 'document_version' THEN a.detail_json ->> 'version_id' = t.target_id
                                    WHEN 'document' THEN a.detail_json ->> 'doc_id' = t.target_id ELSE false END
       );
    SELECT count(*) INTO v_kept FROM public.review_task
    WHERE status = 'rejected' AND decision_note IS NOT NULL AND task_type IN ('doc_classify', 'quarterly_overdue');
    IF v_kept > 0 THEN
        RAISE NOTICE '% rejected tasks keep decision_note: no audit row with the same reason', v_kept;
    END IF;
END;
$reasons$;
