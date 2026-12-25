-- Scheduled jobs (python -m rag_pipeline.jobs) and the policy builder: two more audit actions for rag_pipeline.
-- doc_expire (a version closed after its end date) is accepted from rag_pipeline only when actor_user_id is NULL; a
-- person's doc_expire still comes from rag_app. builder_publish carries the publishing person like doc_upload. The
-- owner, existing ACLs, trigger and invoker behavior of the audit guard stay as they are.
-- document.replaced_by_doc_id becomes writable by rag_pipeline for the policy builder.
-- The owner of auth_audit_log is changed by the release prepare file, not here: only an administrator can do it.
DO $scheduled_jobs_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = 'public.v21_guard_audit_action()'::regprocedure
          AND proowner = current_user::regrole AND NOT prosecdef
    ) THEN
        RAISE EXCEPTION 'Audit guard replacement requires the existing invoker function to be owned by the migration role';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.document'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role must own public.document';
    END IF;
END;
$scheduled_jobs_contract$;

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

GRANT UPDATE (replaced_by_doc_id) ON public.document TO rag_pipeline;
