-- Company roles. The names of roles move from a CHECK with four fixed values to the table account_role, and user_account.role
-- points to it: an account cannot get a role that is not in the table, and a name in use cannot be deleted. Five rows come
-- first: the four of today and company_admin, the company administrator. What a role may do is not here but in the settings.
-- Two setting keys get their value check, with the same judgement as rag_shared/policy_settings/roles.py and
-- account_permissions.py; the integration test test_system_setting_checks.py compares both on generated values.
--   roles: the five first roles are present, names on the screen differ, COMPANY_ADMIN has a name only, ADMIN opens grade A documents of its
--     own department only, the other first roles no department by its code, and review_a is for ADMIN only.
--   account_permissions: who may change the role of an account, and between which roles. No rule at all is accepted.
-- The other settings that name roles accept company roles now: fn_setting_is_who (document_permissions,
-- upload_review_permissions, document_view_permissions), admin_features and ontology_policy. They refuse COMPANY_ADMIN, who may do
-- everything without being written, and SYSTEM. In admin_features the scope "all" is no longer for ADMIN only. Every value they
-- accepted is still accepted, so their constraints need no new validation. The older key document_workflow_policy keeps its four names.
-- Whether a role or a department in a value exists is asked by the policy API, not here: a CHECK reads no other table.
-- rag_pipeline may read three more columns of user_account: role, dept_code and extra_depts. Right before it publishes, the worker asks
-- again whether the uploads of this person are reviewed. The grant is here and not in 20261227_06 because this increment is released
-- before the worker, and 20261227_06 after it: a new worker without the grant could publish nothing.
-- Undo of the grant: infra/database/proposals/v2.4/upload-formats-review.rollback.sql
-- rag_app may read account_role and add names. Nobody deletes a name: a role taken out of the settings just does nothing.
-- Release order: this increment, then every application, intake and worker instance, then save roles or appoint a company_admin. An
-- application of an older release answers 503 to an account with a new role and does not start when a rule names one.
-- The migration stops when another CHECK with the four values is left on user_account.role, and when a stored row fails a new
-- check (it names the key, never the value). Safe to run twice.

DO $account_roles_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, 'public.user_account'::regclass) AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The account roles require public.system_setting and public.user_account to be owned by the migration role';
    END IF;
END;
$account_roles_contract$;

CREATE TABLE IF NOT EXISTS public.account_role (
    role_id VARCHAR(32) PRIMARY KEY
        CONSTRAINT chk_account_role_role_id CHECK (role_id ~ '^[a-z][a-z0-9_]{1,31}$' AND role_id <> 'system')
);
COMMENT ON TABLE public.account_role IS 'Names of roles an account may have. What a role may do is in system_setting.';
INSERT INTO public.account_role (role_id) VALUES ('company_admin'), ('admin'), ('dept_manager'), ('employee'), ('new_hire')
ON CONFLICT DO NOTHING;
REVOKE ALL ON public.account_role FROM PUBLIC;
GRANT SELECT, INSERT ON public.account_role TO rag_app;
-- These columns only, and in this increment because it is released before the worker that reads them. No name, address, login or password.
GRANT SELECT (role, dept_code, extra_depts) ON public.user_account TO rag_pipeline;

ALTER TABLE public.user_account
    DROP CONSTRAINT IF EXISTS user_account_role_check,
    DROP CONSTRAINT IF EXISTS fk_user_account_role,
    ADD CONSTRAINT fk_user_account_role FOREIGN KEY (role) REFERENCES public.account_role (role_id);
DO $fixed_role_values$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.conrelid = 'public.user_account'::regclass AND c.contype = 'c' AND a.attname = 'role'
          AND pg_catalog.pg_get_constraintdef(c.oid) LIKE '%''new_hire''%'
    ) THEN
        RAISE EXCEPTION 'Another CHECK on public.user_account.role still lists fixed values. Drop it and run the migration again';
    END IF;
END;
$fixed_role_values$;

-- Distinct names of roles, as a rule writes them: the shape of a name, not SYSTEM (the system token) and not COMPANY_ADMIN.
CREATE OR REPLACE FUNCTION public.fn_setting_is_roles(p_value JSONB, p_min_items INT DEFAULT 0)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT public.fn_setting_is_list(p_value, NULL, p_min_items) THEN
        RETURN false;
    END IF;
    RETURN NOT EXISTS (
        SELECT FROM jsonb_array_elements_text(p_value) AS r(name)
        WHERE r.name !~ '^[A-Z][A-Z0-9_]{1,31}$' OR r.name IN ('SYSTEM', 'COMPANY_ADMIN')
    );
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_setting_is_who(p_who JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    -- An account is written one way only (lower case), so that a duplicate is always seen.
    SELECT CASE WHEN public.fn_setting_is_object(p_who, ARRAY['roles', 'depts', 'users'], ARRAY['roles'])
                 AND public.fn_setting_is_roles(p_who -> 'roles', 1)
                 AND public.fn_setting_is_codes(coalesce(p_who -> 'depts', '["*"]'), 32)
                 AND public.fn_setting_is_codes(coalesce(p_who -> 'users', '["*"]'), 36)
                THEN NOT EXISTS (SELECT FROM jsonb_array_elements_text(coalesce(p_who -> 'users', '["*"]')) AS u(id)
                                 WHERE u.id <> '*' AND u.id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
                ELSE false END
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_admin_features(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_review JSONB := coalesce(p_value -> 'feedback_review', '{}');
    v_roles JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['audit_logs', 'ontology', 'feedback_review', 'golden_export'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'audit_logs', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(p_value #> '{audit_logs,roles}', '[]'), ARRAY['ADMIN'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'ontology', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_list(coalesce(p_value #> '{ontology,roles}', '[]'), ARRAY['ADMIN'])
            AND public.fn_setting_is_object(coalesce(p_value -> 'golden_export', '{}'), ARRAY['roles'])
            AND public.fn_setting_is_roles(coalesce(p_value #> '{golden_export,roles}', '[]'))
            AND public.fn_setting_is_object(v_review, ARRAY['roles'])) THEN
        RETURN false;
    END IF;
    v_roles := coalesce(v_review -> 'roles', '{}');
    IF jsonb_typeof(v_roles) <> 'object' THEN
        RETURN false;
    END IF;
    -- feedback_review.roles: a scope per role.
    RETURN public.fn_setting_is_roles(to_jsonb(ARRAY(SELECT jsonb_object_keys(v_roles))))
       AND NOT EXISTS (
           SELECT FROM jsonb_each(v_roles) AS r(name, rule)
           WHERE NOT coalesce(public.fn_setting_is_object(r.rule, ARRAY['scope'], ARRAY['scope'])
                              AND public.fn_setting_is_choice(r.rule -> 'scope', ARRAY['all', 'own_dept']), false)
       );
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

CREATE OR REPLACE FUNCTION public.fn_check_setting_roles(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    first_roles CONSTANT TEXT[] := ARRAY['COMPANY_ADMIN', 'ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'];
    v_role RECORD;
    v_depts JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['roles'], ARRAY['roles'])
            AND jsonb_typeof(p_value -> 'roles') = 'object' AND p_value -> 'roles' ?& first_roles) THEN
        RETURN false;
    END IF;
    FOR v_role IN SELECT key AS name, value FROM jsonb_each(p_value -> 'roles') LOOP
        IF v_role.name !~ '^[A-Z][A-Z0-9_]{1,31}$' OR v_role.name = 'SYSTEM'
           OR NOT coalesce(public.fn_setting_is_object(v_role.value, ARRAY['name', 'grade_a', 'can'], ARRAY['name'])
                           AND public.fn_setting_is_trimmed(v_role.value -> 'name', 50), false)
           OR (v_role.name = 'COMPANY_ADMIN' AND v_role.value ?| ARRAY['grade_a', 'can']) THEN
            RETURN false;
        END IF;
        IF v_role.value ? 'can' AND NOT (
            public.fn_setting_is_list(v_role.value -> 'can', ARRAY['change_a_access', 'review_a', 'edit_permissions'], 1)
            AND (v_role.name = 'ADMIN' OR NOT v_role.value -> 'can' ? 'review_a')) THEN
            RETURN false;
        END IF;
        CONTINUE WHEN NOT v_role.value ? 'grade_a';
        v_depts := v_role.value -> 'grade_a';
        IF v_role.name = ANY (first_roles) THEN
            IF NOT public.fn_setting_is_list(v_depts, CASE v_role.name WHEN 'ADMIN' THEN ARRAY['own_dept'] ELSE ARRAY['own_dept', 'extra_depts'] END, 1) THEN
                RETURN false;
            END IF;
            CONTINUE;
        END IF;
        CONTINUE WHEN v_depts = '"all"'::jsonb;
        IF NOT public.fn_setting_is_list(v_depts, NULL, 1) THEN
            RETURN false;
        END IF;
        v_depts := v_depts - ARRAY['own_dept', 'extra_depts'];
        IF v_depts ?| ARRAY['*', 'PUBLIC', 'ALL_EMP'] OR NOT (v_depts = '[]'::jsonb OR public.fn_setting_is_codes(v_depts, 32)) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN (SELECT count(DISTINCT value ->> 'name') = count(*) FROM jsonb_each(p_value -> 'roles'));
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_account_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['rules'], ARRAY['rules']) AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    RETURN NOT EXISTS (
        SELECT FROM jsonb_array_elements(p_value -> 'rules') AS r(item)
        WHERE NOT coalesce(public.fn_setting_is_object(r.item, ARRAY['who', 'roles'], ARRAY['who', 'roles'])
                           AND public.fn_setting_is_who(r.item -> 'who')
                           AND (r.item -> 'roles' = '["*"]'::jsonb OR public.fn_setting_is_roles(r.item -> 'roles', 1)), false)
    );
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_roles(JSONB, INT), public.fn_setting_is_who(JSONB), public.fn_check_setting_admin_features(JSONB),
    public.fn_check_setting_ontology_policy(JSONB), public.fn_check_setting_roles(JSONB), public.fn_check_setting_account_permissions(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_roles(JSONB, INT), public.fn_setting_is_who(JSONB), public.fn_check_setting_admin_features(JSONB),
    public.fn_check_setting_ontology_policy(JSONB), public.fn_check_setting_roles(JSONB), public.fn_check_setting_account_permissions(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_roles,
    DROP CONSTRAINT IF EXISTS chk_system_setting_account_permissions,
    ADD CONSTRAINT chk_system_setting_roles CHECK (
        setting_key <> 'roles' OR coalesce(public.fn_check_setting_roles(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_account_permissions CHECK (
        setting_key <> 'account_permissions' OR coalesce(public.fn_check_setting_account_permissions(setting_value), false)) NOT VALID;
DO $setting_validate$
DECLARE
    v_key TEXT;
BEGIN
    FOREACH v_key IN ARRAY ARRAY['roles', 'account_permissions'] LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
        EXCEPTION WHEN check_violation THEN
            RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix that row through the policy API or by hand, then re-run', v_key;
        END;
    END LOOP;
END;
$setting_validate$;

-- A roles row put in by hand before this increment takes effect with the new application: its names must be in the table.
INSERT INTO public.account_role (role_id)
SELECT lower(r.name) FROM public.system_setting s, jsonb_object_keys(s.setting_value -> 'roles') AS r(name) WHERE s.setting_key = 'roles'
ON CONFLICT DO NOTHING;
