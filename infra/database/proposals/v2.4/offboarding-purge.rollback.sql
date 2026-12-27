-- Undo 20261229_01. First stop the nightly job purge_offboarded, then run this as the migration role.
-- What the job removed from documents and from the store does not come back.
-- The table offboarding_purge and the column document_intake.original_purged_at stay on purpose: without them nobody knows any more whose
-- data was removed and which originals are gone. An older worker does not read the column: it skips the next upload of a document whose
-- original was removed, as long as the result of that job is kept (retention_policy.job_result_keep_days).
-- The right to read user_account was given by the administrator; to take it back:
--   REVOKE SELECT (login_id, email, employee_no) ON public.user_account FROM rag_pipeline;
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_offboarding_purge;
DROP FUNCTION IF EXISTS public.fn_check_setting_offboarding_purge(JSONB);
DROP FUNCTION IF EXISTS public.fn_redact_offboarded_section(VARCHAR, TEXT);
REVOKE INSERT, UPDATE ON public.offboarding_purge FROM rag_pipeline;
REVOKE UPDATE (original_purged_at) ON public.document_intake FROM rag_pipeline;
