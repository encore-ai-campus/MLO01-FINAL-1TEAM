-- CHECK constraint for the setting key capture (POST /api/v1/capture/text): whether staff may ask with a screen capture, how large the
-- picture may be and how error codes begin. Same judgement as rag_shared/policy_settings/capture.py; test_system_setting_checks.py
-- compares both on generated values. Every item is required. The picture and its text are never stored, so there is no table.
-- Adds one function and one constraint. No table, column, row or grant on a table changes.
-- Release order: this increment, then API. An older application ignores the row.
-- If a stored row already fails the check the migration stops and names the key (never the value).
-- Undo: infra/database/proposals/v2.4/capture.rollback.sql. Safe to run twice.

DO $capture_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The capture check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$capture_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_capture(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['enabled', 'max_bytes', 'code_prefixes'];
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND jsonb_typeof(p_value -> 'enabled') = 'boolean'
        AND public.fn_setting_is_int(p_value -> 'max_bytes', 1, 10485760)
        AND public.fn_setting_is_list(p_value -> 'code_prefixes', NULL),
        false) THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(p_value -> 'code_prefixes') <= 20
       AND NOT EXISTS (SELECT FROM jsonb_array_elements_text(p_value -> 'code_prefixes') AS e(item)
                       WHERE e.item COLLATE "C" !~ '^[A-Za-z][A-Za-z0-9_-]{0,19}$');
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_capture(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_capture(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_capture,
    ADD CONSTRAINT chk_system_setting_capture CHECK (
        setting_key <> 'capture' OR coalesce(public.fn_check_setting_capture(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_capture;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: capture. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
