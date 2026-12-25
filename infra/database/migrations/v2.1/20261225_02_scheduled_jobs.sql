-- Scheduled jobs (python -m rag_pipeline.jobs) and the policy builder.
-- 1. Two more audit actions for rag_pipeline.
-- doc_expire (a version closed after its end date) is accepted from rag_pipeline only when actor_user_id is NULL; a
-- person's doc_expire still comes from rag_app. builder_publish carries the publishing person like doc_upload. The
-- owner, existing ACLs, trigger and invoker behavior of the audit guard stay as they are.
-- 2. document.replaced_by_doc_id becomes writable by rag_pipeline for the policy builder.
-- 3. A CHECK for system_setting document_review_cycle (how often a document must be verified again), with the same rules
-- as rag_shared/policy_settings/document_review_cycle.py; test_system_setting_checks.py compares both on generated values.
-- If a stored row already fails it the migration stops and names the key (never the value).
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
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role must own public.system_setting';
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

-- All three items are required. The first rule that matches the document type and chapter decides; a rule without chapters
-- covers the whole document type. An unknown chapter or a rule hidden by an earlier one has a valid form and is accepted.
CREATE OR REPLACE FUNCTION public.fn_check_setting_document_review_cycle(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['default_months', 'rules', 'expiry_notice_days'],
                                        ARRAY['default_months', 'rules', 'expiry_notice_days'])
            AND public.fn_setting_is_int(p_value -> 'default_months', 1, 120)
            AND public.fn_setting_is_int(p_value -> 'expiry_notice_days', 1, 365)
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT (public.fn_setting_is_object(v_rule, ARRAY['doc_types', 'chapters', 'months'], ARRAY['doc_types', 'chapters', 'months'])
                AND public.fn_setting_is_list(v_rule -> 'doc_types',
                        ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'], 1)
                AND public.fn_setting_is_list(v_rule -> 'chapters', NULL)
                AND public.fn_setting_is_int(v_rule -> 'months', 1, 120)) THEN
            RETURN false;
        END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements(v_rule -> 'chapters') AS e(item) WHERE NOT public.fn_setting_is_trimmed(e.item)) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_document_review_cycle(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_document_review_cycle(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_review_cycle,
    ADD CONSTRAINT chk_system_setting_document_review_cycle CHECK (
        setting_key <> 'document_review_cycle'
        OR coalesce(public.fn_check_setting_document_review_cycle(setting_value), false)) NOT VALID;
DO $review_cycle_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_document_review_cycle;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting value fails the new check for: document_review_cycle. Fix that row through the policy API or by hand, then re-run';
END;
$review_cycle_validate$;
