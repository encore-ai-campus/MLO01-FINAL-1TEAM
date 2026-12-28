-- Undo 20261231_04. First put back the older applications, then run this as the migration role.
-- It stops when the stored account_permissions names deactivate, set_extra_depts or grant_dept, or the stored roles names open_extra_a,
-- because an older application does not start on them. Save the settings without these words first.
-- The table user_dept_grant and its rows stay on purpose: they say who could read what and when (23rd reply, line 117). The older
-- applications do not look at it, so every department opened for a time is closed. Applying 20261231_04 again opens the rows below again
-- without a word. Look at them before that, and take back what should stay closed (UPDATE ... SET revoked_at = now()):
--   SELECT grant_id, user_id, dept_code, valid_from, valid_until FROM public.user_dept_grant
--   WHERE revoked_at IS NULL AND valid_until >= (now() AT TIME ZONE 'Asia/Seoul')::date ORDER BY valid_until;
-- Second departments (user_account.extra_depts) and closed accounts stay as they are:
--   SELECT user_id, role, dept_code, extra_depts FROM public.user_account WHERE extra_depts <> '{}';
-- A stored dept_grants row stays too. The older applications do not read it.
DO $stored_words$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting s, jsonb_array_elements(s.setting_value -> 'rules') AS r(item)
               WHERE s.setting_key = 'account_permissions' AND r.item -> 'actions' ?| ARRAY['deactivate', 'set_extra_depts', 'grant_dept']) THEN
        RAISE EXCEPTION 'The stored account_permissions names a new action. Save it without deactivate, set_extra_depts and grant_dept first';
    END IF;
    IF EXISTS (SELECT FROM public.system_setting s, jsonb_each(s.setting_value -> 'roles') AS r(name, item)
               WHERE s.setting_key = 'roles' AND r.item -> 'can' ? 'open_extra_a') THEN
        RAISE EXCEPTION 'The stored roles names open_extra_a. Save it without that work first';
    END IF;
END;
$stored_words$;

REVOKE INSERT, UPDATE ON public.user_dept_grant FROM rag_app;
REVOKE UPDATE (revoked_at, revoked_by) ON public.user_dept_grant FROM rag_app;
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_dept_grants;
DROP FUNCTION IF EXISTS public.fn_check_setting_dept_grants(JSONB);

-- The check of 20261231_02.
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
        WHERE NOT coalesce(public.fn_setting_is_object(r.item, ARRAY['who', 'roles', 'actions'], ARRAY['who', 'roles'])
                           AND public.fn_setting_is_who(r.item -> 'who')
                           AND (r.item -> 'roles' = '["*"]'::jsonb OR public.fn_setting_is_roles(r.item -> 'roles', 1))
                           AND public.fn_setting_is_list(coalesce(r.item -> 'actions', '["change_role"]'),
                                                         ARRAY['change_role', 'set_end_date', 'reactivate'], 1), false)
    );
END;
$$;

-- The check of 20261227_05.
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
