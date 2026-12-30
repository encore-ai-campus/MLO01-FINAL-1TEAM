-- CHECK constraint for the setting key document_permissions: a list of rules saying who may do what, on documents owned by
-- which departments, of which types and grades. Same judgement as rag_shared/policy_settings/document_permissions.py; the
-- integration test test_system_setting_checks.py compares both on generated values.
-- Refused: a wrong type, an unknown item or value, a missing who, roles, actions or scope, duplicates, and empty lists (an
-- empty department list read as "no limit" would open the rule to everyone; everyone is written "*"). The words of scope
-- ("all", "own_dept") are refused inside a department list, where they would name a department that does not exist.
-- A rule without "browse" is accepted: the application adds it when it reads the value.
-- Adds two functions and one constraint. No table, column or grant on a table changes. Uses fn_setting_is_object,
-- fn_setting_is_list, fn_setting_is_trimmed and fn_setting_is_choice from 20261223_02.
-- Without a stored row the application uses its defaults, so nothing changes until an administrator saves a value.
-- Save a value only after every application instance runs the release that reads this key.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $document_permissions_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The document permission check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$document_permissions_contract$;

-- "*" alone, or distinct trimmed codes that are not words of scope.
CREATE OR REPLACE FUNCTION public.fn_setting_is_codes(p_value JSONB, p_max_chars INT)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT public.fn_setting_is_list(p_value, NULL, 1) THEN
        RETURN false;
    END IF;
    RETURN (NOT p_value ? '*' OR jsonb_array_length(p_value) = 1)
       AND NOT EXISTS (
           SELECT FROM jsonb_array_elements(p_value) AS e(item)
           WHERE NOT public.fn_setting_is_trimmed(e.item, p_max_chars) OR e.item #>> '{}' IN ('all', 'own_dept')
       );
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_rule JSONB;
    v_who JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['rules'], ARRAY['rules'])
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    IF jsonb_array_length(p_value -> 'rules') = 0 THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        v_who := v_rule -> 'who';
        IF NOT coalesce(
            public.fn_setting_is_object(v_rule, ARRAY['who', 'actions', 'scope', 'doc_types', 'security_levels'], ARRAY['who', 'actions', 'scope'])
            AND public.fn_setting_is_object(v_who, ARRAY['roles', 'depts', 'users'], ARRAY['roles'])
            AND public.fn_setting_is_list(v_who -> 'roles', ARRAY['ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'], 1)
            AND public.fn_setting_is_codes(coalesce(v_who -> 'depts', '["*"]'), 32)
            AND public.fn_setting_is_codes(coalesce(v_who -> 'users', '["*"]'), 36)
            AND public.fn_setting_is_list(v_rule -> 'actions', ARRAY['browse', 'view_rejections', 'abandon', 'unpublish', 'extend',
                                          'expire', 'verify', 'set_discoverable', 'rollback', 'reactivate', 'update_acl', 'change_owner'], 1)
            AND (public.fn_setting_is_choice(v_rule -> 'scope', ARRAY['all', 'own_dept'])
                 OR (public.fn_setting_is_codes(v_rule -> 'scope', 32) AND NOT v_rule -> 'scope' ? '*'))
            AND public.fn_setting_is_list(coalesce(v_rule -> 'doc_types', '["ojt_guide"]'),
                                          ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'], 1)
            AND public.fn_setting_is_list(coalesce(v_rule -> 'security_levels', '["C"]'), ARRAY['A', 'B', 'C', 'D'], 1), false) THEN
            RETURN false;
        END IF;
        -- An account is written one way only (lower case), so that a duplicate is always seen.
        IF EXISTS (SELECT FROM jsonb_array_elements_text(coalesce(v_who -> 'users', '["*"]')) AS u(id)
                   WHERE u.id <> '*' AND u.id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_codes(JSONB, INT), public.fn_check_setting_document_permissions(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_codes(JSONB, INT), public.fn_check_setting_document_permissions(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_permissions,
    ADD CONSTRAINT chk_system_setting_document_permissions CHECK (
        setting_key <> 'document_permissions' OR coalesce(public.fn_check_setting_document_permissions(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_document_permissions;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: document_permissions. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
