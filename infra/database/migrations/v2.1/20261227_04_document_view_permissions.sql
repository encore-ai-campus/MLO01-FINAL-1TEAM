-- CHECK constraint for the setting key document_view_permissions: rules saying who may see the documents opened to which
-- departments, of which types, and which grades of a citation the reader cannot see hide the saved answer of a report. Same
-- judgement as rag_shared/policy_settings/document_view_permissions.py; the integration test test_system_setting_checks.py
-- compares both on generated values.
-- Refused, besides what fn_setting_is_who (20261227_02) refuses in "who": a missing top-level item, no rule at all, an empty or
-- repeated list, and "all", "*" or "PUBLIC" inside a department list ("all" stands alone, not in a list; a public document is
-- visible to everyone and is not written in a rule). ALL_EMP, own_dept and extra_depts are words of this key. Grades A and D
-- are refused in hide_answers_citing_levels: grade A always hides the answer and grade D is visible to everyone.
-- No rule opens a grade A document, whatever its departments: the application asks for that separately.
-- A department that does not exist is refused by the policy API, not here: a CHECK reads no other table.
-- Adds one function and one constraint. No table, column or grant on a table changes. Without a stored row the application uses
-- its defaults, so nothing changes until an administrator saves a value.
-- Release order: this increment, then every application and intake instance, then save a value. An application of release
-- rag-v2.4.16 refuses to start while this row exists. A row put in by hand before this increment is checked here and takes
-- effect as soon as the new application starts: delete it first if it is not wanted.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $document_view_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The document view check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$document_view_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_view_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    items CONSTANT TEXT[] := ARRAY['rules', 'hide_answers_citing_levels'];
    v_rule JSONB;
    v_depts JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, items, items)
            AND jsonb_typeof(p_value -> 'rules') = 'array'
            AND public.fn_setting_is_list(p_value -> 'hide_answers_citing_levels', ARRAY['B', 'C'])) THEN
        RETURN false;
    END IF;
    IF jsonb_array_length(p_value -> 'rules') = 0 THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_rule, ARRAY['who', 'allowed_depts', 'doc_types'], ARRAY['who', 'allowed_depts'])
            AND public.fn_setting_is_who(v_rule -> 'who')
            AND public.fn_setting_is_list(coalesce(v_rule -> 'doc_types', '["ojt_guide"]'),
                                          ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'], 1), false) THEN
            RETURN false;
        END IF;
        v_depts := v_rule -> 'allowed_depts';
        CONTINUE WHEN v_depts = '"all"'::jsonb;
        IF NOT public.fn_setting_is_list(v_depts, NULL, 1) THEN
            RETURN false;
        END IF;
        -- fn_setting_is_codes refuses "own_dept", a word of this list, so it judges the rest of the list.
        IF v_depts ?| ARRAY['*', 'PUBLIC']
           OR NOT (v_depts = '["own_dept"]'::jsonb OR public.fn_setting_is_codes(v_depts - 'own_dept', 32)) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_check_setting_document_view_permissions(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_document_view_permissions(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_document_view_permissions,
    ADD CONSTRAINT chk_system_setting_document_view_permissions CHECK (
        setting_key <> 'document_view_permissions'
        OR coalesce(public.fn_check_setting_document_view_permissions(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_document_view_permissions;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: document_view_permissions. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
