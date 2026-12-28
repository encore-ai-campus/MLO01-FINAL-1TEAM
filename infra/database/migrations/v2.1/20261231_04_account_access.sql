-- Departments opened to a person for a time, and what the new account actions need (23rd reply, lines 79-122, 157-183 and 226-231).
-- 1. Table user_dept_grant with the columns, constraints, indexes and trigger of that reply, so its CREATE TABLE IF NOT EXISTS stays valid.
--    A row opens grade B of one department until valid_until. The applications read an empty valid_until as "not open": the reply asks
--    for a last day (line 120) and its table accepts an empty one.
--    rag_app inserts rows and changes revoked_at and revoked_by only (the reply gave UPDATE on every column); nobody deletes.
--    rag_auth and rag_batch read. rag_pipeline has no right: an upload does not look at these departments.
-- 2. A row that was taken back once stays as it is (trg_user_dept_grant_keep_revoked). The way to open it again is a new row.
-- 3. CHECK for the setting key dept_grants, with the same judgement as rag_shared/policy_settings/dept_grants.py.
-- 4. The rules of account_permissions may also name deactivate, set_extra_depts and grant_dept, and a role in roles may have the work
--    open_extra_a. No stored row is changed, and every value that was accepted still is. test_system_setting_checks.py compares 3 and 4.
-- Release order: this increment, then every application, then intake and batch instances, then save account_permissions and roles.
-- An application of an older release does not start on a stored value that names one of the new words. A new one does not start without the table.
-- Undo: proposals/v2.4/account-access.rollback.sql. Safe to run twice.

DO $account_access_contract$
BEGIN
    IF NOT (has_table_privilege('public.user_account', 'REFERENCES') AND has_table_privilege('public.department', 'REFERENCES')) THEN
        RAISE EXCEPTION 'The migration role must be able to reference public.user_account and public.department';
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid IN ('public.system_setting'::regclass, to_regclass('public.user_dept_grant'))
                 AND relowner <> current_user::regrole) THEN
        RAISE EXCEPTION 'Department grants require system_setting and user_dept_grant to be owned by the migration role';
    END IF;
END;
$account_access_contract$;

CREATE TABLE IF NOT EXISTS public.user_dept_grant (
    grant_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES public.user_account(user_id) ON DELETE CASCADE,
    dept_code VARCHAR(32) NOT NULL REFERENCES public.department(dept_code),
    valid_from DATE NOT NULL DEFAULT (NOW() AT TIME ZONE 'Asia/Seoul')::date,
    valid_until DATE,
    reason TEXT,
    granted_by UUID REFERENCES public.user_account(user_id),
    revoked_by UUID REFERENCES public.user_account(user_id),
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- ::text: PostgreSQL writes a VARCHAR NOT IN differently after a restore, and the release tool compares the restored schema as text.
    CONSTRAINT chk_user_dept_grant_dept CHECK (dept_code::text NOT IN ('PUBLIC', 'ALL_EMP')),
    CONSTRAINT chk_user_dept_grant_dates CHECK (valid_until IS NULL OR valid_until >= valid_from)
);
CREATE INDEX IF NOT EXISTS idx_user_dept_grant_user_active ON public.user_dept_grant (user_id, valid_from, valid_until) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_user_dept_grant_dept_active ON public.user_dept_grant (dept_code) WHERE revoked_at IS NULL;
DROP TRIGGER IF EXISTS trg_user_dept_grant_updated_at ON public.user_dept_grant;
CREATE TRIGGER trg_user_dept_grant_updated_at BEFORE UPDATE ON public.user_dept_grant
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE OR REPLACE FUNCTION public.fn_keep_revoked_dept_grant() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'A department grant that was taken back stays as it is' USING ERRCODE = '42501';
END;
$$;
REVOKE ALL ON FUNCTION public.fn_keep_revoked_dept_grant() FROM PUBLIC;
DROP TRIGGER IF EXISTS trg_user_dept_grant_keep_revoked ON public.user_dept_grant;
CREATE TRIGGER trg_user_dept_grant_keep_revoked BEFORE UPDATE ON public.user_dept_grant
    FOR EACH ROW WHEN (OLD.revoked_at IS NOT NULL) EXECUTE FUNCTION public.fn_keep_revoked_dept_grant();

REVOKE ALL ON public.user_dept_grant FROM PUBLIC, rag_app, rag_pipeline, rag_batch, rag_auth;
GRANT SELECT, INSERT, UPDATE (revoked_at, revoked_by) ON public.user_dept_grant TO rag_app;
GRANT SELECT ON public.user_dept_grant TO rag_auth, rag_batch;

CREATE OR REPLACE FUNCTION public.fn_check_setting_dept_grants(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(public.fn_setting_is_object(p_value, ARRAY['max_days'], ARRAY['max_days'])
                    AND public.fn_setting_is_int(p_value -> 'max_days', 1, 3660), false)
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_dept_grants(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_dept_grants(JSONB) TO rag_app;
ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_dept_grants,
    ADD CONSTRAINT chk_system_setting_dept_grants CHECK (
        setting_key <> 'dept_grants' OR public.fn_check_setting_dept_grants(setting_value)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_dept_grants;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: dept_grants. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;

-- The check of 20261231_02 with three more actions.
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
                                                         ARRAY['change_role', 'set_end_date', 'reactivate', 'deactivate', 'set_extra_depts', 'grant_dept'], 1), false)
    );
END;
$$;

-- The check of 20261227_05 with one more work.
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
            public.fn_setting_is_list(v_role.value -> 'can', ARRAY['change_a_access', 'review_a', 'edit_permissions', 'open_extra_a'], 1)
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
