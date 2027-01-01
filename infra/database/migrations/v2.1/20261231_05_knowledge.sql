-- Knowledge that people keep: pairs of conflicting rules, relations taken back, relation types, departments. No new table, no new column.
-- 1. Conflict pairs. A pair is two rows of knowledge_assertion (conflictsWith, source_type manual, no evidence version), one for each
--    document. condition_json may name what holds for this pair: priority is document (with priority_doc_id, one of the two), ask_owner or
--    each_own; without it the setting of the company holds. A partial unique index keeps two people from registering a pair twice.
-- 2. fn_sync_doc_acl_to_semantics changes in three places, all about relations; the terms are as in 20261230_02:
--    a document that is only taken down keeps the pairs a person registered (they were turned off for good before);
--    a document raised to grade A turns off both rows of its pairs, also the one read from the other document;
--    a document that comes back passes on the access values that changed while it was down.
-- 3. Settings: new key document_conflicts; feature_permissions knows review_knowledge (by department) and manage_departments; answer_texts
--    takes three sentences about conflicts; ontology_policy takes recommend_documents_max and recommend_overlap_min. Same judgement as
--    rag_shared/policy_settings; test_system_setting_checks.py compares both. Every value that was accepted still is.
-- 4. The audit guard takes relation_update and dept_update from rag_app. Everything else is the body of 20261229_01.
-- 5. The six relation types the application knows cannot be turned off or change their direction, COMMON cannot be turned off, and no
--    department may be called PUBLIC or ALL_EMP: allowed_depts would change its meaning.
-- 6. Rights of rag_app: change the state, the priority and the clause of a relation (never its ends, its source or its access values); add
--    and change relation types and departments. INSERT on department is not in the table of the 14th reply (line 74), but a new TF
--    (05 scenario, line 150) needs it. Nobody gains DELETE.
-- Release order, one for 20261231_05 and 20261231_06, together or one after the other:
--   1. stop the older workers and batch jobs; uploads are still taken in and wait
--   2. the increments
--   3. every application instance
--   4. with 20261231_06: save original_reconcile with close_removed = false (only the new application knows the key)
--   5. PIPE: intake, workers, batch
--   6. look at the counts of python -m rag_pipeline.original_reconcile, set close_removed = true, then save the other settings with new items
-- Older workers stop first because a version they publish brings back relations that a person took back in the new application. New
-- workers start last because without step 4 their first cycles take down the documents whose original is already gone.
-- PIPE of an older release keeps running after this increment but does not start again (digest of the audit guard). An older application
-- does not start on a stored feature_permissions, answer_texts or ontology_policy that uses a new item.
-- If a stored row fails a new check the migration stops. Undo: proposals/v2.4/knowledge.rollback.sql. Safe to run twice.

DO $knowledge_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.knowledge_assertion'::regclass, 'public.ontology_relation_type'::regclass, 'public.department'::regclass,
                      'public.system_setting'::regclass)
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The knowledge increment requires knowledge_assertion, ontology_relation_type, department and system_setting to be owned by the migration role';
    END IF;
    IF EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid IN ('public.fn_sync_doc_acl_to_semantics()'::regprocedure, 'public.v21_guard_audit_action()'::regprocedure)
          AND (proowner <> current_user::regrole OR prosecdef <> (proname = 'fn_sync_doc_acl_to_semantics'))
    ) THEN
        RAISE EXCEPTION 'The migration role must own the term sync (definer) and the audit guard (invoker)';
    END IF;
    IF to_regprocedure('public.fn_term_has_old_words(text,uuid)') IS NULL THEN
        RAISE EXCEPTION 'The knowledge increment requires 20261230_02';
    END IF;
END;
$knowledge_contract$;

ALTER TABLE public.knowledge_assertion
    DROP CONSTRAINT IF EXISTS chk_knowledge_assertion_condition_object,
    ADD CONSTRAINT chk_knowledge_assertion_condition_object CHECK (coalesce(
        (jsonb_typeof(condition_json) = 'object'
             AND coalesce(jsonb_typeof(condition_json -> 'clause_pair'), 'string') = 'string'
             AND coalesce(jsonb_typeof(condition_json -> 'priority_rule'), 'string') = 'string'
             AND (NOT condition_json ? 'priority' OR condition_json -> 'priority' IN ('"document"'::jsonb, '"ask_owner"'::jsonb, '"each_own"'::jsonb))
             AND (condition_json ? 'priority_doc_id') = coalesce(condition_json -> 'priority' = '"document"'::jsonb, false)
             AND (NOT condition_json ? 'priority_doc_id' OR (jsonb_typeof(condition_json -> 'priority_doc_id') = 'string'
                                                             AND condition_json ->> 'priority_doc_id' IN (subject_key, object_key)))), false));
CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_assertion_manual ON public.knowledge_assertion (relation_type, subject_key, object_key)
    WHERE source_type = 'manual' AND status = 'approved';

-- ::text in the two NOT IN checks below: PostgreSQL writes a VARCHAR NOT IN differently after a restore, and the release tool compares the restored schema as text.
ALTER TABLE public.ontology_relation_type
    DROP CONSTRAINT IF EXISTS chk_ontology_relation_type_name,
    ADD CONSTRAINT chk_ontology_relation_type_name CHECK (relation_type ~ '^[a-z][A-Za-z]{1,63}$'),
    DROP CONSTRAINT IF EXISTS chk_ontology_relation_type_built_in,
    ADD CONSTRAINT chk_ontology_relation_type_built_in CHECK (
        relation_type::text NOT IN ('belongsTo', 'responsibleFor', 'precedes', 'requiresForm', 'conflictsWith', 'references')
        OR (is_active AND is_symmetric = (relation_type = 'conflictsWith')));

ALTER TABLE public.department
    DROP CONSTRAINT IF EXISTS chk_department_reserved,
    ADD CONSTRAINT chk_department_reserved CHECK (dept_code::text NOT IN ('PUBLIC', 'ALL_EMP') AND (dept_code <> 'COMMON' OR is_active));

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
        -- A pair that a person registered stays while its document is only taken down: readers look at current documents only.
        -- At grade A both rows of the pair go, also the one read from the other document. They stay off when the grade is lowered
        -- again, until a person says that the pair still holds. Both rows are locked first and in one order: two documents of a
        -- pair raised at the same time would otherwise each hold their own row and wait for the other.
        IF NEW.security_level = 'A' THEN
            PERFORM FROM public.knowledge_assertion
             WHERE relation_type = 'conflictsWith' AND source_type = 'manual' AND NEW.doc_id IN (subject_key, object_key)
             ORDER BY assertion_id FOR UPDATE;
        END IF;
        UPDATE public.knowledge_assertion SET is_active = FALSE
         WHERE source_doc_id = NEW.doc_id AND is_active = TRUE
           AND (NEW.security_level = 'A' OR source_type <> 'manual' OR evidence_version_id IS NOT NULL);
        IF NEW.security_level = 'A' THEN
            UPDATE public.knowledge_assertion SET is_active = FALSE
             WHERE object_key = NEW.doc_id AND is_active = TRUE AND source_type = 'manual' AND relation_type = 'conflictsWith';
        END IF;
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
        IF v_was_off OR v_access_changed THEN  -- also what changed while the document was taken down
            UPDATE public.knowledge_assertion
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id
               AND (security_level, allowed_depts) IS DISTINCT FROM (NEW.security_level, NEW.allowed_depts);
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

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_conflicts(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['priority', 'on_upload', 'chunk_similarity_min', 'line_similarity_min'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND public.fn_setting_is_choice(p_value -> 'priority', ARRAY['department', 'company_wide', 'ask_owner'])
        AND public.fn_setting_is_choice(p_value -> 'on_upload', ARRAY['off', 'notify', 'hold'])
        AND public.fn_setting_is_ratio(p_value -> 'chunk_similarity_min')
        AND public.fn_setting_is_ratio(p_value -> 'line_similarity_min'),
        false);
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_document_conflicts(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_document_conflicts(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_conflicts,
    ADD CONSTRAINT chk_system_setting_document_conflicts CHECK (
        setting_key <> 'document_conflicts' OR coalesce(public.fn_check_setting_document_conflicts(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_document_conflicts;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: document_conflicts. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_feature_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    by_dept CONSTANT TEXT[] := ARRAY['review_feedback', 'edit_dept_questions', 'view_uploads', 'review_knowledge'];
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
                                          'manage_packs', 'edit_public_questions', 'edit_settings', 'manage_departments'], 1)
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
    each_own CONSTANT TEXT[] := ARRAY['title', 'dept_name', 'other_title', 'other_dept_name'];  -- every one is needed
    v_law JSONB;
    v_guides JSONB;
BEGIN
    IF NOT public.fn_setting_is_object(p_value, ARRAY['insufficient', 'cooperation_request', 'standard_template_header', 'scheduled_revision',
                                                      'conflict_priority', 'conflict_ask_owner', 'conflict_each_own', 'legal_disclaimer', 'personal_guides']) THEN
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
        AND (NOT p_value ? 'conflict_priority'
             OR public.fn_setting_is_sentence(p_value -> 'conflict_priority', 'title', ARRAY['title', 'dept_name']))
        AND (NOT p_value ? 'conflict_ask_owner'
             OR public.fn_setting_is_sentence(p_value -> 'conflict_ask_owner', 'dept_names', ARRAY['dept_names']))
        AND (NOT p_value ? 'conflict_each_own'
             OR (SELECT bool_and(coalesce(public.fn_setting_is_sentence(p_value -> 'conflict_each_own', slot, each_own), false)) FROM unnest(each_own) AS slot))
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
    SELECT public.fn_setting_is_object(p_value, ARRAY['create_defaults', 'change_requests', 'recommend_documents_max', 'recommend_overlap_min'])
       AND public.fn_setting_is_int(coalesce(p_value -> 'recommend_documents_max', '20'), 0, 200)
       AND public.fn_setting_is_ratio(coalesce(p_value -> 'recommend_overlap_min', '0.3'))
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
             'dict_update','relation_type_update','relation_update','dept_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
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

GRANT UPDATE (status, is_active, condition_json, clause_ref, approved_by, approved_at) ON public.knowledge_assertion TO rag_app;
GRANT INSERT (relation_type, description, is_symmetric), UPDATE (description, is_symmetric, is_active) ON public.ontology_relation_type TO rag_app;
GRANT INSERT (dept_code, default_name, layer_group, ad_group_name, mission_profile, focus_concept_ids),
      UPDATE (default_name, pack_labels_json, ad_group_name, mission_profile, focus_concept_ids, is_active) ON public.department TO rag_app;
