-- Correction of rows that goes with the applications of rag-v2.4.35. Not a migration: the release tool keeps every existing row, so a DBA
-- runs this once by hand, as the migration role and in one transaction (SET ROLE rag_db_migrator; psql --single-transaction).
-- The reason of a rejection or of a withdrawal stays only in the audit row (documents_admin.md section 8). review_task.decision_note is
-- emptied where the audit row of the same target holds the same reason. A row without one is kept and counted in a NOTICE; its audit
-- row may have left the database with its quarter. The emptied reasons do not come back.
-- When: once every older application instance has stopped (it still writes the reason). Needs nothing of 20261231_03. Safe to run twice.
-- Until it has run nothing misbehaves: no screen reads the column for these tasks. But a reason stays in two places, and the retention
-- of the audit log ends only one of them.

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
