-- Scheduled jobs (python -m rag_pipeline.jobs) and the policy builder.
-- 1. Two more audit actions for rag_pipeline.
-- doc_expire (a version closed after its end date) is accepted from rag_pipeline only when actor_user_id is NULL; a
-- person's doc_expire still comes from rag_app. builder_publish carries the publishing person like doc_upload. The
-- owner, existing ACLs, trigger and invoker behavior of the audit guard stay as they are.
-- 2. document.replaced_by_doc_id becomes writable by rag_pipeline for the policy builder.
-- 3. A CHECK for system_setting document_review_cycle (how often a document must be verified again), with the same rules
-- as rag_shared/policy_settings/document_review_cycle.py; test_system_setting_checks.py compares both on generated values.
-- A second CHECK covers document_terms (one switch, see 4). If a stored row already fails, the migration stops and names
-- the keys (never the values).
-- 4. fn_sync_doc_acl_to_semantics turned the terms (ontology_concept) of a closed document off but never on again, so a
-- document closed by the daily job came back without its terms. When the pointer to the current version goes from NULL to a
-- version, approved terms are now turned on. Terms used to take the document's access on every change of it, which widened
-- a term set narrower than its document (even back and forth through grade A). Now a term with the same access as the
-- document follows it, and a narrower one takes the document's access only when it lies outside of it. Revoked
-- terms and the terms of a grade A document stay off. Lowering an open document from grade A turns its terms on only when
-- system_setting document_terms.turn_on_after_grade_a is true (default false); and knowledge_assertion rows are not turned on: publishing writes new ones.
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
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure
          AND proowner = current_user::regrole AND prosecdef
    ) THEN
        RAISE EXCEPTION 'Term sync replacement requires the existing definer function to be owned by the migration role';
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
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_terms,
    ADD CONSTRAINT chk_system_setting_document_terms CHECK (
        setting_key <> 'document_terms' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['turn_on_after_grade_a'], ARRAY['turn_on_after_grade_a'])
            AND jsonb_typeof(setting_value -> 'turn_on_after_grade_a') = 'boolean', false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_document_review_cycle CHECK (
        setting_key <> 'document_review_cycle'
        OR coalesce(public.fn_check_setting_document_review_cycle(setting_value), false)) NOT VALID;
DO $setting_validate$
DECLARE
    v_key TEXT;
    v_failed TEXT[] := '{}';
BEGIN
    FOREACH v_key IN ARRAY ARRAY['document_review_cycle', 'document_terms'] LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
        EXCEPTION WHEN check_violation THEN
            v_failed := v_failed || v_key;
        END;
    END LOOP;
    IF cardinality(v_failed) > 0 THEN
        RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix those rows through the policy API or by hand, then re-run',
            array_to_string(v_failed, ', ');
    END IF;
END;
$setting_validate$;

CREATE OR REPLACE FUNCTION public.fn_sync_doc_acl_to_semantics() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $sync$
DECLARE
    -- The reason for keeping terms off existed before this update. The branch below runs only when none is left after it.
    v_was_off BOOLEAN := OLD.current_version_id IS NULL;
    v_access_changed BOOLEAN := (NEW.security_level, NEW.allowed_depts) IS DISTINCT FROM (OLD.security_level, OLD.allowed_depts);
BEGIN
    IF OLD.security_level = 'A' AND NOT v_was_off THEN
        SELECT coalesce(bool_or(setting_value -> 'turn_on_after_grade_a' = 'true'), false) INTO v_was_off
        FROM public.system_setting WHERE setting_key = 'document_terms';
    END IF;
    IF NEW.security_level = 'A' OR NEW.current_version_id IS NULL THEN
        UPDATE public.ontology_concept SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
        UPDATE public.knowledge_assertion SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
    ELSE
        -- One rule for every change of access and for reopening: a term with the document's access follows it, and a term
        -- set narrower moves only when it falls outside the new access. A term fits when the document is open to PUBLIC or
        -- ALL_EMP, or every department of the term is one of the document's (index_dictionary.py acl_subset).
        IF v_was_off OR v_access_changed THEN
            UPDATE public.ontology_concept
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id
               AND (security_level, allowed_depts) IS DISTINCT FROM (NEW.security_level, NEW.allowed_depts)
               AND ((security_level = OLD.security_level AND allowed_depts <@ OLD.allowed_depts AND allowed_depts @> OLD.allowed_depts)
                    OR NOT (security_level <= NEW.security_level
                            AND ('PUBLIC' = ANY (NEW.allowed_depts)
                                 OR ('ALL_EMP' = ANY (NEW.allowed_depts) AND 'PUBLIC' <> ALL (allowed_depts))
                                 OR allowed_depts <@ NEW.allowed_depts)));
        END IF;
        IF v_access_changed THEN
            UPDATE public.knowledge_assertion
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
        END IF;
        IF v_was_off THEN
            UPDATE public.ontology_concept SET is_active = TRUE
             WHERE source_doc_id = NEW.doc_id AND status = 'approved' AND is_active = FALSE;
        END IF;
        IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
            UPDATE public.knowledge_assertion
               SET is_active = FALSE
             WHERE source_doc_id = NEW.doc_id
               AND evidence_version_id IS NOT NULL
               AND evidence_version_id <> NEW.current_version_id
               AND is_active = TRUE;
        END IF;
    END IF;
    RETURN NEW;
END;
$sync$;
