-- Three places where the database differed from the agreed documents. Rows that exist stay as they are: the release tool refuses a
-- migration that changes one (infra/database/db-cicd.md). The corrections of rows are in proposals/v2.4/doc-align.data.sql.
-- 1. system_setting document_review_cycle takes two more items: doc_types, the kinds of document that are reviewed again every
--    period, and include_packs, whether documents installed from a pack and never uploaded by the company are reviewed too. A value
--    without them is still accepted and read as the default. Same judgement as
--    rag_shared/policy_settings/document_review_cycle.py; test_system_setting_checks.py compares both on generated values.
-- 2. The audit guard no longer takes builder_publish from rag_app: the intake writes it when it accepts the document. Everything
--    else in the guard stays.
-- 3. rag_pipeline may not UPDATE ontology_concept: packs only add terms, and the trigger that follows a document runs as its owner.
-- Release order: the worker and intake (they accept both guards and open the review tasks), this increment, doc-align.data.sql, then
-- the API. Save doc_types and include_packs only after every instance is new: an older one does not know the items. Safe to run twice.

DO $doc_align_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure)
          AND (proowner <> current_user::regrole OR prosecdef)
    ) OR EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.ontology_concept'::regclass, 'public.knowledge_assertion'::regclass, 'public.review_task'::regclass, 'public.document'::regclass)
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The migration role must own the audit guard, the review cycle check, ontology_concept, knowledge_assertion, review_task and document';
    END IF;
END;
$doc_align_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_review_cycle(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    doc_types CONSTANT TEXT[] := ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'];
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['doc_types', 'include_packs', 'default_months', 'rules', 'expiry_notice_days'],
                                        ARRAY['default_months', 'rules', 'expiry_notice_days'])
            AND public.fn_setting_is_list(coalesce(p_value -> 'doc_types', '["official_policy"]'), doc_types, 1)
            AND coalesce(jsonb_typeof(p_value -> 'include_packs'), 'boolean') = 'boolean'
            AND public.fn_setting_is_int(p_value -> 'default_months', 1, 120)
            AND public.fn_setting_is_int(p_value -> 'expiry_notice_days', 1, 365)
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT (public.fn_setting_is_object(v_rule, ARRAY['doc_types', 'chapters', 'months'], ARRAY['doc_types', 'chapters', 'months'])
                AND public.fn_setting_is_list(v_rule -> 'doc_types', doc_types, 1)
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

REVOKE UPDATE ON public.ontology_concept FROM rag_pipeline;
DO $ontology_update$
BEGIN
    IF has_any_column_privilege('rag_pipeline', 'public.ontology_concept', 'UPDATE') THEN
        RAISE EXCEPTION 'rag_pipeline still has UPDATE on public.ontology_concept through another role or grantor. Revoke it there and run the migration again';
    END IF;
END;
$ontology_update$;
