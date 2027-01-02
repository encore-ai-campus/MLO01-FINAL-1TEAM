-- Undo 20261226_04. First store system_setting answer_record with mode off and keep that row: without it the API goes back to
-- recording every answer and refuses each one (503), because the record cannot be written. Then run this, then remove
-- the calls from the API. Do not remove the action from AUDIT_ACTIONS or the digest from db_contract_v24.py: qa_answer
-- audits already written stay in the audit log for its whole retention.
-- The records in answer_run and answer_pending are deleted. answer_feedback.trace_id stays and is simply not filled any more.
-- Stops while 20261231_07 or 20261231_11 is in place: applying 20261226_04 again would bring its older checks back while the history still has them, and
-- every record and audit of a newer application would be refused.
DO $undo_order$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_proc WHERE oid = to_regprocedure('public.fn_is_qa_answer(jsonb)') AND prosrc LIKE '%''embedding''%') THEN
        RAISE EXCEPTION 'Undo 20261231_11 first (index-profile.rollback.sql): it changed the check of qa_answer that is dropped here';
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_proc WHERE oid = to_regprocedure('public.fn_is_answer_run(jsonb)') AND prosrc LIKE '%''policy'', ''llm''%') THEN
        RAISE EXCEPTION 'Undo 20261231_07 first (answer-llm-version.rollback.sql): it changed the check of answer_run that is dropped here';
    END IF;
END;
$undo_order$;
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
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view','policy_update','ojt_update','golden_export') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;
DROP TABLE IF EXISTS public.answer_pending, public.answer_run;
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_answer_record;
DROP FUNCTION IF EXISTS public.fn_take_answer_pending(TEXT, UUID), public.fn_purge_answer_runs(), public.fn_purge_answer_pending(),
    public.fn_is_answer_run(JSONB), public.fn_is_qa_answer(JSONB), public.fn_is_number_map(JSONB);
