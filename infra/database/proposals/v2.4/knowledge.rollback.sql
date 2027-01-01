-- Undo 20261231_05. First put back the older applications and PIPE, then run this as the migration role.
-- It stops when a stored setting uses an item the older applications do not know: they would not start on it. Save it without that item first.
-- The rows stay: registered pairs, relations taken back, added types and departments, the row document_conflicts and the audit rows.
-- With the older trigger, taking a document down turns off its row of a registered pair for good, and a new version published by the
-- older worker brings back relations that a person took back.
DO $stored_items$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting s, jsonb_array_elements(s.setting_value -> 'rules') AS r(item)
               WHERE s.setting_key = 'feature_permissions' AND r.item -> 'actions' ?| ARRAY['review_knowledge', 'manage_departments'])
       OR EXISTS (SELECT FROM public.system_setting
                  WHERE (setting_key = 'answer_texts' AND setting_value ?| ARRAY['conflict_priority', 'conflict_ask_owner', 'conflict_each_own'])
                     OR (setting_key = 'ontology_policy' AND setting_value ?| ARRAY['recommend_documents_max', 'recommend_overlap_min'])) THEN
        RAISE EXCEPTION 'A stored feature_permissions, answer_texts or ontology_policy uses an item of 20261231_05. Save it without that item first';
    END IF;
END;
$stored_items$;

REVOKE UPDATE (status, is_active, condition_json, clause_ref, approved_by, approved_at) ON public.knowledge_assertion FROM rag_app;
REVOKE INSERT (relation_type, description, is_symmetric), UPDATE (description, is_symmetric, is_active) ON public.ontology_relation_type FROM rag_app;
REVOKE INSERT (dept_code, default_name, layer_group, ad_group_name, mission_profile, focus_concept_ids),
      UPDATE (default_name, pack_labels_json, ad_group_name, mission_profile, focus_concept_ids, is_active) ON public.department FROM rag_app;

ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_document_conflicts;
DROP FUNCTION IF EXISTS public.fn_check_setting_document_conflicts(JSONB);
ALTER TABLE public.department DROP CONSTRAINT IF EXISTS chk_department_reserved;
ALTER TABLE public.ontology_relation_type
    DROP CONSTRAINT IF EXISTS chk_ontology_relation_type_name,
    DROP CONSTRAINT IF EXISTS chk_ontology_relation_type_built_in;
DROP INDEX IF EXISTS public.uq_knowledge_assertion_manual;
ALTER TABLE public.knowledge_assertion
    DROP CONSTRAINT IF EXISTS chk_knowledge_assertion_condition_object,
    ADD CONSTRAINT chk_knowledge_assertion_condition_object CHECK (coalesce(
        (jsonb_typeof(condition_json) = 'object'
             AND coalesce(jsonb_typeof(condition_json -> 'clause_pair'), 'string') = 'string'
             AND coalesce(jsonb_typeof(condition_json -> 'priority_rule'), 'string') = 'string'), false));

-- The bodies of 20261230_02, 20261227_07, 20261227_08, 20261227_05 and 20261229_01.
CREATE OR REPLACE FUNCTION public.fn_sync_doc_acl_to_semantics() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $sync$
DECLARE
    -- The reason for keeping terms off existed before this update. The branch below runs only when none is left after it.
    v_was_off BOOLEAN := OLD.current_version_id IS NULL;
    v_access_changed BOOLEAN := (NEW.security_level, NEW.allowed_depts) IS DISTINCT FROM (OLD.security_level, OLD.allowed_depts);
    v_old_words TEXT[] := '{}';  -- terms of this document with words not read from its current version
    v_apart TEXT[] := '{}';      -- those of them without a department in common with the document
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
        -- Old words never reach people who could not read them: such a term keeps its access when the document is widened, and
        -- when the document moves to other departments it keeps only those both have. With none in common it is turned off, and
        -- turned on again when the document comes back to one of its departments.
        IF v_was_off OR v_access_changed THEN
            v_old_words := ARRAY(SELECT concept_id FROM public.ontology_concept
                                 WHERE source_doc_id = NEW.doc_id AND public.fn_term_has_old_words(concept_id, NEW.current_version_id));
            v_apart := ARRAY(SELECT concept_id FROM public.ontology_concept
                             WHERE concept_id = ANY (v_old_words) AND security_level = 'B' AND NEW.security_level = 'B'
                               AND NOT allowed_depts && NEW.allowed_depts);
            UPDATE public.ontology_concept SET is_active = FALSE WHERE concept_id = ANY (v_apart) AND is_active = TRUE;
            IF NOT v_was_off AND OLD.security_level <> 'A' THEN
                UPDATE public.ontology_concept SET is_active = TRUE
                 WHERE source_doc_id = NEW.doc_id AND status = 'approved' AND is_active = FALSE AND concept_id <> ALL (v_apart)
                   AND security_level = 'B' AND OLD.security_level = 'B' AND NOT allowed_depts && OLD.allowed_depts;
            END IF;
            UPDATE public.ontology_concept
               SET security_level = NEW.security_level,
                   allowed_depts = CASE WHEN concept_id = ANY (v_old_words) AND security_level = 'B' AND NEW.security_level = 'B'
                                        THEN ARRAY(SELECT dept FROM unnest(NEW.allowed_depts) AS dept WHERE dept = ANY (allowed_depts))
                                        ELSE NEW.allowed_depts END
             WHERE source_doc_id = NEW.doc_id
               AND (security_level, allowed_depts) IS DISTINCT FROM (NEW.security_level, NEW.allowed_depts)
               AND concept_id <> ALL (v_apart)
               AND ((concept_id <> ALL (v_old_words)
                     AND security_level = OLD.security_level AND allowed_depts <@ OLD.allowed_depts AND allowed_depts @> OLD.allowed_depts)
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
             WHERE source_doc_id = NEW.doc_id AND status = 'approved' AND is_active = FALSE AND concept_id <> ALL (v_apart);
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

CREATE OR REPLACE FUNCTION public.fn_check_setting_feature_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    by_dept CONSTANT TEXT[] := ARRAY['review_feedback', 'edit_dept_questions', 'view_uploads'];
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['rules'], ARRAY['rules'])
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_rule, ARRAY['who', 'scope', 'actions'], ARRAY['who', 'scope', 'actions'])
            AND public.fn_setting_is_who(v_rule -> 'who')
            AND public.fn_setting_is_list(v_rule -> 'actions', by_dept || ARRAY['view_audit', 'edit_dictionary', 'export_golden',
                                          'manage_packs', 'edit_public_questions', 'edit_settings'], 1)
            AND (v_rule -> 'scope' = '"all"'::jsonb
                 OR ((v_rule -> 'scope' = '"own_dept"'::jsonb
                      OR (public.fn_setting_is_codes(v_rule -> 'scope', 32) AND NOT v_rule -> 'scope' ? '*'))
                     AND public.fn_setting_is_list(v_rule -> 'actions', by_dept, 1))), false) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_answer_texts(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    guides CONSTANT TEXT[] := ARRAY['approval', 'corporate_card', 'customer_case', 'year_end_tax', 'payroll', 'attendance', 'default'];
    v_law JSONB;
    v_guides JSONB;
BEGIN
    IF NOT public.fn_setting_is_object(p_value, ARRAY['insufficient', 'cooperation_request', 'standard_template_header', 'scheduled_revision',
                                                      'legal_disclaimer', 'personal_guides']) THEN
        RETURN false;
    END IF;
    v_law := coalesce(p_value -> 'legal_disclaimer', '{}');
    v_guides := coalesce(p_value -> 'personal_guides', '{}');
    IF NOT (public.fn_setting_is_object(v_law, ARRAY['text', 'depts']) AND public.fn_setting_is_object(v_guides, guides)) THEN
        RETURN false;
    END IF;
    RETURN coalesce(
        (NOT p_value ? 'insufficient' OR public.fn_setting_is_sentence(p_value -> 'insufficient'))
        AND (NOT p_value ? 'cooperation_request'
             OR public.fn_setting_is_sentence(p_value -> 'cooperation_request', 'dept_name', ARRAY['dept_name', 'dept_owner']))
        AND (NOT p_value ? 'standard_template_header'
             OR public.fn_setting_is_sentence(p_value -> 'standard_template_header', 'title', ARRAY['title']))
        AND (NOT p_value ? 'scheduled_revision'
             OR public.fn_setting_is_sentence(p_value -> 'scheduled_revision', 'effective_from', ARRAY['effective_from']))
        AND (NOT v_law ? 'text' OR public.fn_setting_is_sentence(v_law -> 'text'))
        AND (NOT v_law ? 'depts' OR v_law -> 'depts' = '[]'
             OR (public.fn_setting_is_codes(v_law -> 'depts', 32) AND NOT v_law -> 'depts' ? '*'))
        AND NOT EXISTS (SELECT FROM jsonb_each(v_guides) AS g(name, sentence) WHERE NOT coalesce(public.fn_setting_is_sentence(g.sentence), false)),
        false);
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_ontology_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT public.fn_setting_is_object(p_value, ARRAY['create_defaults', 'change_requests'])
       AND public.fn_setting_is_object(coalesce(p_value -> 'create_defaults', '{}'), ARRAY['term_type', 'security_level'])
       AND public.fn_setting_is_choice(coalesce(p_value #> '{create_defaults,term_type}', '"jargon"'),
                                       ARRAY['policy', 'form', 'process', 'jargon'])
       AND public.fn_setting_is_choice(coalesce(p_value #> '{create_defaults,security_level}', '"C"'), ARRAY['C', 'D'])
       AND public.fn_setting_is_object(coalesce(p_value -> 'change_requests', '{}'), ARRAY['enabled', 'roles'])
       AND coalesce(jsonb_typeof(p_value #> '{change_requests,enabled}'), 'boolean') = 'boolean'
       AND public.fn_setting_is_roles(coalesce(p_value #> '{change_requests,roles}', '[]'))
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
        IF NEW.action = 'offboarding_purge' AND NEW.actor_user_id IS NOT NULL AND NEW.target_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'original_mark' AND NEW.actor_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, original_mark with an actor, and offboarding_purge with an actor and a target' USING ERRCODE = '42501';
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
