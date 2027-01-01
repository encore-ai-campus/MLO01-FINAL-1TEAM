-- The last day an account may be used (23rd reply, lines 60-75, 134 and 184-224).
-- 1. Column user_account.access_end_date DATE: empty means no end, a date means that day until 23:59:59 in Seoul. Only this one of the
--    five columns of that reply: the others and chk_user_account_access_window belong to the registration before the first day. Name and
--    type are those of the reply, so its ADD COLUMN IF NOT EXISTS stays valid.
-- 2. fn_deactivate_expired_accounts(): closes every approved account whose last day has passed and writes one audit row per account, both
--    in one statement. Only rag_batch may call it; it still has no right to change an account by itself. The trigger of the login module
--    ends the sessions of a closed account.
-- 3. rag_app reads and changes the column, rag_auth and rag_pipeline read it: all three refuse the requests of an account whose last day has passed.
--    Nobody gains another column.
--    rag_app also reads five columns of offboarding_purge (20261229_01): the screen names the day a person's data leaves the documents, and
--    for an account picked by hand, or one whose audit row has left the database, only that table knows it. No other column, no write.
-- 4. The rules of the setting account_permissions may name actions (change_role, set_end_date, reactivate), with the same judgement as
--    rag_shared/policy_settings/account_permissions.py; test_system_setting_checks.py compares both. A rule without actions is accepted
--    as before and means change_role. No stored row is changed, and every value that was accepted still is.
-- Release order: this increment, then every application, intake and batch instance, then save account_permissions. An application of
-- an older release does not start on a stored rule that names actions. A new one does not start without the column.
-- Undo: proposals/v2.4/account-end-date.rollback.sql. Safe to run twice.

DO $account_end_contract$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = 'public.user_account'::regclass AND relowner = current_user::regrole) THEN
        RAISE EXCEPTION 'The end date of an account requires public.user_account to be owned by the migration role';
    END IF;
    IF NOT has_table_privilege('public.auth_audit_log', 'INSERT') THEN
        RAISE EXCEPTION 'The migration role must be able to write public.auth_audit_log';
    END IF;
END;
$account_end_contract$;

ALTER TABLE public.user_account ADD COLUMN IF NOT EXISTS access_end_date DATE;
COMMENT ON COLUMN public.user_account.access_end_date IS 'Last day the account may be used, until 23:59:59 in Asia/Seoul. NULL: no end.';
GRANT SELECT (access_end_date), UPDATE (access_end_date) ON public.user_account TO rag_app;
GRANT SELECT (access_end_date) ON public.user_account TO rag_auth;
GRANT SELECT (access_end_date) ON public.user_account TO rag_pipeline;
GRANT SELECT (user_id, deactivated_at, reason, by_hand, state) ON public.offboarding_purge TO rag_app;

CREATE OR REPLACE FUNCTION public.fn_deactivate_expired_accounts()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_today DATE := (now() AT TIME ZONE 'Asia/Seoul')::date;
    v_count INT := 0;
BEGIN
    WITH expired AS (
        UPDATE public.user_account
           SET status = 'inactive'
         WHERE status = 'active'
           AND access_end_date IS NOT NULL
           AND access_end_date < v_today
        RETURNING user_id, access_end_date
    ),
    logged AS (
        INSERT INTO public.auth_audit_log (actor_user_id, target_user_id, action, detail_json)
        SELECT NULL,
               e.user_id,
               'deactivate',
               jsonb_build_object(
                   'reason', 'access_end_date_expired',
                   'access_end_date', e.access_end_date::text,
                   'source', 'rag_batch_0300'
               )
          FROM expired e
        RETURNING 1
    )
    SELECT count(*)::int INTO v_count FROM expired;
    RETURN v_count;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_deactivate_expired_accounts() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_deactivate_expired_accounts() TO rag_batch;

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
