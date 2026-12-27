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
-- The audit guard of 20261227_06. Rows with the action offboarding_purge stay in the audit log.
CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action = 'doc_expire' AND NEW.actor_user_id IS NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, and doc_expire without an actor' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','pack_switch',
             'dict_update','relation_type_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    -- Nested on purpose: the other accounts may not execute fn_is_qa_answer, and that is checked even when an AND before it is false.
    IF NEW.action = 'qa_answer' THEN
        IF NEW.actor_user_id IS NULL OR NEW.target_user_id IS NOT NULL OR NOT public.fn_is_qa_answer(NEW.detail_json) THEN
            RAISE EXCEPTION 'A qa_answer audit needs the person who got the answer and only the agreed items' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;
