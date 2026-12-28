-- One CHECK per system_setting key (chk_system_setting_<key>) so a direct UPDATE cannot store a value the application
-- rejects: wrong type, missing or unknown item, value outside the allowed set or range, duplicate list entry, and the
-- rules that tie items together. For the policy keys the DB accepts exactly what the application's validation accepts;
-- for active_packs, pack_gate_mode and public_ojt_questions it accepts only the form the application writes (the
-- integration test test_system_setting_checks.py compares both on generated values). Items with a default in the
-- application model may be missing. Keys that are not listed here are stored as before.
-- Every expression is wrapped in coalesce(..., false) because a NULL CHECK result passes.
-- If a stored row already fails a new check the migration stops and names the key (never the value).
-- Re-running drops and re-adds the nine constraints, so one key's constraint can be replaced on its own later.
-- The check functions are IMMUTABLE invoker functions; a CHECK runs them as the writing role, so rag_app (the only
-- service role that writes system_setting) gets EXECUTE and nobody else does.

DO $setting_check_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Setting checks require public.system_setting to be owned by the migration role';
    END IF;
END;
$setting_check_contract$;

-- An object whose keys are all in p_allowed and include every key in p_required.
CREATE OR REPLACE FUNCTION public.fn_setting_is_object(p_value JSONB, p_allowed TEXT[], p_required TEXT[] DEFAULT '{}')
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(p_value) = 'object'
                THEN p_value - p_allowed = '{}'::jsonb AND p_value ?& p_required
                ELSE false END
$$;

-- A string in p_allowed.
CREATE OR REPLACE FUNCTION public.fn_setting_is_choice(p_value JSONB, p_allowed TEXT[])
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT jsonb_typeof(p_value) = 'string' AND (p_value #>> '{}') = ANY (p_allowed)
$$;

-- A string that is not empty, has no leading or trailing whitespace (the same characters as Python str.strip()) and is
-- at most p_max_chars characters long (NULL = no limit).
CREATE OR REPLACE FUNCTION public.fn_setting_is_trimmed(p_value JSONB, p_max_chars INT DEFAULT NULL)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT jsonb_typeof(p_value) = 'string'
       AND (p_value #>> '{}') ~ '^[^\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]'
       AND (p_value #>> '{}') ~ '[^\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]$'
       AND (p_max_chars IS NULL OR length(p_value #>> '{}') <= p_max_chars)
$$;

-- A JSON integer written without sign, fraction or exponent, between p_min and p_max.
CREATE OR REPLACE FUNCTION public.fn_setting_is_int(p_value JSONB, p_min INT, p_max INT)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(p_value) = 'number' AND p_value::text ~ '^[0-9]{1,9}$'
                THEN p_value::text::int BETWEEN p_min AND p_max
                ELSE false END
$$;

-- A list of distinct strings, each in p_allowed (NULL = any string), with at least p_min_items entries.
CREATE OR REPLACE FUNCTION public.fn_setting_is_list(p_value JSONB, p_allowed TEXT[], p_min_items INT DEFAULT 0)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF jsonb_typeof(p_value) IS DISTINCT FROM 'array' THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(p_value) >= p_min_items
       AND NOT EXISTS (
           SELECT FROM jsonb_array_elements(p_value) AS e(item)
           WHERE jsonb_typeof(e.item) <> 'string' OR (p_allowed IS NOT NULL AND NOT (e.item #>> '{}') = ANY (p_allowed))
       )
       AND (SELECT count(DISTINCT e.item) FROM jsonb_array_elements(p_value) AS e(item)) = jsonb_array_length(p_value);
END;
$$;

-- active_packs (rag_shared/packs.py parse_active_packs_setting): the business pack and ["base", <pack>] in any order.
-- Stricter than the reader, which ignores unknown items and repeated list entries: the only writer
-- (active_packs_setting_value) and the seed row never produce them.
CREATE OR REPLACE FUNCTION public.fn_check_setting_active_packs(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_pack TEXT;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['active_pack', 'active_packs'], ARRAY['active_pack', 'active_packs'])
            AND public.fn_setting_is_trimmed(p_value -> 'active_pack')
            AND public.fn_setting_is_list(p_value -> 'active_packs', NULL)) THEN
        RETURN false;
    END IF;
    v_pack := p_value ->> 'active_pack';
    RETURN v_pack NOT IN ('base', 'benchmark')
       AND p_value -> 'active_packs' @> to_jsonb(ARRAY['base', v_pack])
       AND jsonb_array_length(p_value -> 'active_packs') = 2;
END;
$$;

-- public_ojt_questions (rag_api/settings/ojt.py validate_ojt_questions, the stored form): distinct NFC strings without
-- surrounding whitespace. The count and length limits stay in api_limits.yaml and are checked by the save API only.
CREATE OR REPLACE FUNCTION public.fn_check_setting_public_ojt_questions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT public.fn_setting_is_list(p_value, NULL)
       AND NOT EXISTS (
           SELECT FROM jsonb_array_elements(CASE WHEN jsonb_typeof(p_value) = 'array' THEN p_value ELSE '[]' END) AS e(item)
           WHERE NOT public.fn_setting_is_trimmed(e.item) OR NOT (e.item #>> '{}') IS NFC NORMALIZED
       )
$$;

-- document_workflow_policy (rag_shared/workflow_policy.py DocumentWorkflowPolicy).
CREATE OR REPLACE FUNCTION public.fn_check_setting_document_workflow_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    roles CONSTANT TEXT[] := ARRAY['ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'];
    doc_types CONSTANT TEXT[] := ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'];
    levels CONSTANT TEXT[] := ARRAY['A', 'B', 'C', 'D'];
    modes CONSTANT TEXT[] := ARRAY['new', 'new_version'];
    upload_rule_keys CONSTANT TEXT[] := ARRAY['enabled', 'allowed_doc_types', 'allowed_security_levels', 'allowed_modes',
                                              'auto_publish_doc_types', 'auto_publish_security_levels', 'auto_publish_modes'];
    uuid_hyphenated CONSTANT TEXT := '[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}';
    v_upload JSONB := p_value -> 'upload';
    v_review JSONB := p_value -> 'review';
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['upload', 'review'], ARRAY['upload', 'review'])
            AND public.fn_setting_is_object(v_upload, ARRAY['non_admin_own_dept_only', 'allow_doc_type_change_roles',
                                                            'block_overwrite_pending_review', 'roles'], ARRAY['roles'])
            AND coalesce(jsonb_typeof(v_upload -> 'non_admin_own_dept_only'), 'boolean') = 'boolean'
            AND coalesce(jsonb_typeof(v_upload -> 'block_overwrite_pending_review'), 'boolean') = 'boolean'
            AND public.fn_setting_is_list(coalesce(v_upload -> 'allow_doc_type_change_roles', '[]'), roles)
            AND public.fn_setting_is_object(v_upload -> 'roles', roles, roles)
            AND public.fn_setting_is_object(v_review, ARRAY['block_self_approval_roles', 'block_self_reject_roles',
                                                            'roles', 'designated_reviewers'], ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(v_review -> 'block_self_approval_roles', '[]'), roles)
            AND public.fn_setting_is_list(coalesce(v_review -> 'block_self_reject_roles', '[]'), roles)
            AND public.fn_setting_is_object(v_review -> 'roles', roles)
            AND jsonb_typeof(coalesce(v_review -> 'designated_reviewers', '[]')) = 'array') THEN
        RETURN false;
    END IF;

    -- upload.roles: every role has a rule; auto publish only inside what the role may upload, none when disabled.
    FOR v_rule IN SELECT value FROM jsonb_each(v_upload -> 'roles') LOOP
        IF NOT (public.fn_setting_is_object(v_rule, upload_rule_keys, ARRAY['enabled'])
                AND jsonb_typeof(v_rule -> 'enabled') = 'boolean'
                AND public.fn_setting_is_list(coalesce(v_rule -> 'allowed_doc_types', '[]'), doc_types)
                AND public.fn_setting_is_list(coalesce(v_rule -> 'allowed_security_levels', '[]'), levels)
                AND public.fn_setting_is_list(coalesce(v_rule -> 'allowed_modes', '[]'), modes)
                AND public.fn_setting_is_list(coalesce(v_rule -> 'auto_publish_doc_types', '[]'), doc_types)
                AND public.fn_setting_is_list(coalesce(v_rule -> 'auto_publish_security_levels', '[]'), levels)
                AND public.fn_setting_is_list(coalesce(v_rule -> 'auto_publish_modes', '[]'), modes)
                AND coalesce(v_rule -> 'auto_publish_doc_types', '[]') <@ coalesce(v_rule -> 'allowed_doc_types', '[]')
                AND coalesce(v_rule -> 'auto_publish_security_levels', '[]') <@ coalesce(v_rule -> 'allowed_security_levels', '[]')
                AND coalesce(v_rule -> 'auto_publish_modes', '[]') <@ coalesce(v_rule -> 'allowed_modes', '[]')
                AND ((v_rule -> 'enabled') = 'true'
                     OR (coalesce(v_rule -> 'auto_publish_doc_types', '[]') = '[]'
                         AND coalesce(v_rule -> 'auto_publish_security_levels', '[]') = '[]'
                         AND coalesce(v_rule -> 'auto_publish_modes', '[]') = '[]'))) THEN
            RETURN false;
        END IF;
    END LOOP;

    -- review.roles: scope, at least one document type, approve or reject.
    FOR v_rule IN SELECT value FROM jsonb_each(v_review -> 'roles') LOOP
        IF NOT (public.fn_setting_is_object(v_rule, ARRAY['scope', 'doc_types', 'can_approve', 'can_reject'],
                                            ARRAY['scope', 'doc_types', 'can_approve', 'can_reject'])
                AND public.fn_setting_is_choice(v_rule -> 'scope', ARRAY['all', 'own_dept'])
                AND public.fn_setting_is_list(v_rule -> 'doc_types', doc_types, 1)
                AND jsonb_typeof(v_rule -> 'can_approve') = 'boolean'
                AND jsonb_typeof(v_rule -> 'can_reject') = 'boolean'
                AND ((v_rule -> 'can_approve') = 'true' OR (v_rule -> 'can_reject') = 'true')) THEN
            RETURN false;
        END IF;
    END LOOP;

    -- review.designated_reviewers: a user id, departments ('*' alone or 1-32 character codes), document types, an action.
    FOR v_rule IN SELECT value FROM jsonb_array_elements(coalesce(v_review -> 'designated_reviewers', '[]')) LOOP
        IF NOT (public.fn_setting_is_object(v_rule, ARRAY['user_id', 'dept_codes', 'doc_types', 'can_approve', 'can_reject'],
                                            ARRAY['user_id', 'dept_codes', 'doc_types', 'can_approve', 'can_reject'])
                AND jsonb_typeof(v_rule -> 'user_id') = 'string'
                -- the UUID text forms pydantic accepts: hyphenated, {hyphenated}, urn:uuid:hyphenated, 32 hex digits
                AND (v_rule ->> 'user_id') ~ ('^(' || uuid_hyphenated || '|\{' || uuid_hyphenated || '\}|urn:uuid:'
                                              || uuid_hyphenated || '|[0-9A-Fa-f]{32})$')
                AND public.fn_setting_is_list(v_rule -> 'dept_codes', NULL, 1)
                AND NOT EXISTS (SELECT FROM jsonb_array_elements(v_rule -> 'dept_codes') AS e(item)
                                WHERE NOT public.fn_setting_is_trimmed(e.item, 32))
                AND (NOT (v_rule -> 'dept_codes') ? '*' OR jsonb_array_length(v_rule -> 'dept_codes') = 1)
                AND public.fn_setting_is_list(v_rule -> 'doc_types', doc_types, 1)
                AND jsonb_typeof(v_rule -> 'can_approve') = 'boolean'
                AND jsonb_typeof(v_rule -> 'can_reject') = 'boolean'
                AND ((v_rule -> 'can_approve') = 'true' OR (v_rule -> 'can_reject') = 'true')) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

-- admin_features (rag_shared/policy_settings/admin_features.py AdminFeatures).
CREATE OR REPLACE FUNCTION public.fn_check_setting_admin_features(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    roles CONSTANT TEXT[] := ARRAY['ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'];
    v_review JSONB := coalesce(p_value -> 'feedback_review', '{}');
    v_role RECORD;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['audit_logs', 'ontology', 'feedback_review', 'golden_export'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'audit_logs', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(p_value #> '{audit_logs,roles}', '[]'), ARRAY['ADMIN'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'ontology', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(p_value #> '{ontology,roles}', '[]'), ARRAY['ADMIN'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'golden_export', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(p_value #> '{golden_export,roles}', '[]'), roles)
            AND public.fn_setting_is_object(v_review, ARRAY['roles'])
            AND public.fn_setting_is_object(coalesce(v_review -> 'roles', '{}'), roles)) THEN
        RETURN false;
    END IF;
    -- feedback_review.roles: a scope per role; 'all' is for ADMIN only.
    FOR v_role IN SELECT key, value FROM jsonb_each(coalesce(v_review -> 'roles', '{}')) LOOP
        IF NOT (public.fn_setting_is_object(v_role.value, ARRAY['scope'], ARRAY['scope'])
                AND public.fn_setting_is_choice(v_role.value -> 'scope', ARRAY['all', 'own_dept'])
                AND (v_role.value ->> 'scope' <> 'all' OR v_role.key = 'ADMIN')) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

-- feedback_policy (rag_shared/policy_settings/feedback_policy.py FeedbackPolicy). Missing items take the model defaults
-- before the table rules are checked, as the model does.
CREATE OR REPLACE FUNCTION public.fn_check_setting_feedback_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    states CONSTANT TEXT[] := ARRAY['open', 'in_review', 'resolved', 'dismissed'];
    v_transitions JSONB := coalesce(p_value -> 'transitions',
                                    '{"open": ["in_review", "resolved", "dismissed"], "in_review": ["resolved", "dismissed"]}');
    v_final JSONB := coalesce(p_value -> 'final_states', '["resolved", "dismissed"]');
    v_levels JSONB := coalesce(p_value -> 'golden_export_levels', '["C", "D"]');
    v_targets JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['transitions', 'final_states', 'golden_export_levels'])
            AND public.fn_setting_is_object(v_transitions, states, ARRAY['open'])
            AND public.fn_setting_is_list(v_final, states)
            AND public.fn_setting_is_list(v_levels, ARRAY['C', 'D'], 1)) THEN
        RETURN false;
    END IF;
    -- A final state has no outgoing transitions.
    IF v_transitions ?| ARRAY(SELECT jsonb_array_elements_text(v_final)) THEN
        RETURN false;
    END IF;
    -- Each state's targets are distinct states that are in the table (a source state or a final state).
    FOR v_targets IN SELECT value FROM jsonb_each(v_transitions) LOOP
        IF NOT (public.fn_setting_is_list(v_targets, states)
                AND NOT EXISTS (SELECT FROM jsonb_array_elements_text(v_targets) AS t(state)
                                WHERE NOT (v_transitions ? t.state OR v_final ? t.state))) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

-- input_pii_policy (rag_shared/policy_settings/input_pii_policy.py InputPiiPolicy, cleanse.LABELS · PII_BLOCK): the
-- blocked and masked types split the seven known types and the blocked types keep today's five.
CREATE OR REPLACE FUNCTION public.fn_check_setting_input_pii_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    labels CONSTANT TEXT[] := ARRAY['resident_registration_number', 'driver_license_number', 'card_number', 'account_number',
                                    'passport_number', 'phone_number', 'salary'];
    v_block JSONB := coalesce(p_value -> 'block_types', '["resident_registration_number", "driver_license_number",
                                                          "card_number", "account_number", "passport_number"]');
    v_mask JSONB := coalesce(p_value -> 'mask_types', '["phone_number", "salary"]');
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)) THEN
        RETURN false;
    END IF;
    RETURN v_block @> '["resident_registration_number", "driver_license_number", "card_number", "account_number",
                        "passport_number"]'
       AND NOT v_block ?| ARRAY(SELECT jsonb_array_elements_text(v_mask))
       AND jsonb_array_length(v_block) + jsonb_array_length(v_mask) = cardinality(labels);
END;
$$;

-- ontology_policy (rag_shared/policy_settings/ontology_policy.py OntologyPolicy).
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
       AND public.fn_setting_is_list(coalesce(p_value #> '{change_requests,roles}', '[]'),
                                     ARRAY['ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'])
$$;

REVOKE ALL ON FUNCTION
    public.fn_setting_is_object(JSONB, TEXT[], TEXT[]),
    public.fn_setting_is_choice(JSONB, TEXT[]),
    public.fn_setting_is_trimmed(JSONB, INT),
    public.fn_setting_is_int(JSONB, INT, INT),
    public.fn_setting_is_list(JSONB, TEXT[], INT),
    public.fn_check_setting_active_packs(JSONB),
    public.fn_check_setting_public_ojt_questions(JSONB),
    public.fn_check_setting_document_workflow_policy(JSONB),
    public.fn_check_setting_admin_features(JSONB),
    public.fn_check_setting_feedback_policy(JSONB),
    public.fn_check_setting_input_pii_policy(JSONB),
    public.fn_check_setting_ontology_policy(JSONB)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    public.fn_setting_is_object(JSONB, TEXT[], TEXT[]),
    public.fn_setting_is_choice(JSONB, TEXT[]),
    public.fn_setting_is_trimmed(JSONB, INT),
    public.fn_setting_is_int(JSONB, INT, INT),
    public.fn_setting_is_list(JSONB, TEXT[], INT),
    public.fn_check_setting_active_packs(JSONB),
    public.fn_check_setting_public_ojt_questions(JSONB),
    public.fn_check_setting_document_workflow_policy(JSONB),
    public.fn_check_setting_admin_features(JSONB),
    public.fn_check_setting_feedback_policy(JSONB),
    public.fn_check_setting_input_pii_policy(JSONB),
    public.fn_check_setting_ontology_policy(JSONB)
TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_active_packs,
    DROP CONSTRAINT IF EXISTS chk_system_setting_public_ojt_questions,
    DROP CONSTRAINT IF EXISTS chk_system_setting_pack_gate_mode,
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_workflow_policy,
    DROP CONSTRAINT IF EXISTS chk_system_setting_admin_features,
    DROP CONSTRAINT IF EXISTS chk_system_setting_feedback_policy,
    DROP CONSTRAINT IF EXISTS chk_system_setting_input_pii_policy,
    DROP CONSTRAINT IF EXISTS chk_system_setting_ontology_policy,
    DROP CONSTRAINT IF EXISTS chk_system_setting_retention_policy,
    ADD CONSTRAINT chk_system_setting_active_packs CHECK (
        setting_key <> 'active_packs' OR coalesce(public.fn_check_setting_active_packs(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_public_ojt_questions CHECK (
        setting_key <> 'public_ojt_questions'
        OR coalesce(public.fn_check_setting_public_ojt_questions(setting_value), false)) NOT VALID,
    -- rag_api/settings/snapshot.py parse_gate_enforce reads anything else as false; this key is edited in the DB by hand,
    -- so the DB takes exactly {"enforce": true|false}.
    ADD CONSTRAINT chk_system_setting_pack_gate_mode CHECK (
        setting_key <> 'pack_gate_mode'
        OR coalesce(public.fn_setting_is_object(setting_value, ARRAY['enforce'], ARRAY['enforce'])
                    AND jsonb_typeof(setting_value -> 'enforce') = 'boolean', false))
        NOT VALID,
    ADD CONSTRAINT chk_system_setting_document_workflow_policy CHECK (
        setting_key <> 'document_workflow_policy'
        OR coalesce(public.fn_check_setting_document_workflow_policy(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_admin_features CHECK (
        setting_key <> 'admin_features' OR coalesce(public.fn_check_setting_admin_features(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_feedback_policy CHECK (
        setting_key <> 'feedback_policy' OR coalesce(public.fn_check_setting_feedback_policy(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_input_pii_policy CHECK (
        setting_key <> 'input_pii_policy' OR coalesce(public.fn_check_setting_input_pii_policy(setting_value), false))
        NOT VALID,
    ADD CONSTRAINT chk_system_setting_ontology_policy CHECK (
        setting_key <> 'ontology_policy' OR coalesce(public.fn_check_setting_ontology_policy(setting_value), false))
        NOT VALID,
    -- rag_shared/policy_settings/retention_policy.py RetentionPolicy: all four items, integers in the same ranges as
    -- fn_get_retention_setting (20261223_01).
    ADD CONSTRAINT chk_system_setting_retention_policy CHECK (
        setting_key <> 'retention_policy' OR coalesce(
            public.fn_setting_is_object(setting_value,
                ARRAY['chunk_keep_versions', 'chunk_keep_years', 'audit_db_keep_quarters', 'job_result_keep_days'],
                ARRAY['chunk_keep_versions', 'chunk_keep_years', 'audit_db_keep_quarters', 'job_result_keep_days'])
            AND public.fn_setting_is_int(setting_value -> 'chunk_keep_versions', 1, 50)
            AND public.fn_setting_is_int(setting_value -> 'chunk_keep_years', 1, 10)
            AND public.fn_setting_is_int(setting_value -> 'audit_db_keep_quarters', 2, 20)
            AND public.fn_setting_is_int(setting_value -> 'job_result_keep_days', 7, 365), false)) NOT VALID;

-- Validate one constraint at a time so a stored row that fails is reported by key. The value is not printed.
DO $setting_check_validate$
DECLARE
    v_key TEXT;
    v_failed TEXT[] := '{}';
BEGIN
    FOREACH v_key IN ARRAY ARRAY['active_packs', 'public_ojt_questions', 'pack_gate_mode', 'document_workflow_policy',
                                 'admin_features', 'feedback_policy', 'input_pii_policy', 'ontology_policy',
                                 'retention_policy'] LOOP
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
$setting_check_validate$;
