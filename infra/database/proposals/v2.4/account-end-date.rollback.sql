-- Undo 20261231_02. First stop the nightly job deactivate_expired and put back the older applications, then run this as the migration role.
-- The column user_account.access_end_date stays on purpose, with the rights on it: dropping it loses every date.
-- The older applications do not look at the column, so a person whose last day has passed but who is not closed yet can work again, and
-- nobody closes the ones whose day is still to come. To see who that is:
--   SELECT user_id, access_end_date FROM public.user_account WHERE status = 'active' AND access_end_date IS NOT NULL ORDER BY 2;
-- It stops when the stored account_permissions names actions, because an older application does not start on it.
-- Save the setting without actions first: a rule for set_end_date or reactivate alone has to go, it would become a rule for roles.
DO $stored_actions$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting s, jsonb_array_elements(s.setting_value -> 'rules') AS r(item)
               WHERE s.setting_key = 'account_permissions' AND r.item ? 'actions') THEN
        RAISE EXCEPTION 'The stored account_permissions names actions. Save it without them first';
    END IF;
END;
$stored_actions$;

DROP FUNCTION IF EXISTS public.fn_deactivate_expired_accounts();
REVOKE SELECT (user_id, deactivated_at, reason, by_hand, state) ON public.offboarding_purge FROM rag_app;

-- The check of 20261227_05.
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
