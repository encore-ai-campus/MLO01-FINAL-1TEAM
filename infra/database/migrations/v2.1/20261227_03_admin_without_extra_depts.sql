-- A system administrator has no additional departments: an additional department opens the grade A documents of that
-- department. No company setting changes this. Additional departments of every other role stay as they are.
-- Changing a department manager with additional departments into an administrator is refused, unless the same statement
-- empties extra_depts. rag_shared/auth_context.py refuses such an account at the login boundary too.
-- If such an account already exists the migration stops and tells how many, never which. Empty extra_depts and run it again.
-- Release order: this increment, then the applications. No column, grant or function changes. Safe to run twice.
DO $admin_extra_depts$
DECLARE
    v_wrong BIGINT;
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.user_account'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The administrator check requires public.user_account to be owned by the migration role';
    END IF;
    SELECT count(*) INTO v_wrong FROM public.user_account WHERE role = 'admin' AND cardinality(extra_depts) > 0;
    IF v_wrong > 0 THEN
        RAISE EXCEPTION '% administrator account(s) have additional departments. Empty extra_depts and run the migration again', v_wrong;
    END IF;
END;
$admin_extra_depts$;

ALTER TABLE public.user_account
    DROP CONSTRAINT IF EXISTS chk_user_account_admin_without_extra_depts,
    ADD CONSTRAINT chk_user_account_admin_without_extra_depts CHECK (role <> 'admin' OR cardinality(extra_depts) = 0);
