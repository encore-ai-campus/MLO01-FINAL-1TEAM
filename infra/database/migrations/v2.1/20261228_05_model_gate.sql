-- A CHECK for system_setting model_gate (rag_shared/policy_settings/model_gate.py): how much worse than the model in use a new one may be
-- and still be registered. Same judgement as the application; test_system_setting_checks.py compares both. Every item is required.
-- Documents beyond the reader, mixed laws, replaced versions and grade A in the training data are not here: any of them always stops it.
-- Adds one function and one constraint. No table, column, row or grant on a table changes.
-- Release order: this increment, then the API. Undo: an older application ignores the row; the row and the constraint may stay.
-- If the stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.
DO $model_gate_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The model gate check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$model_gate_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_model_gate(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['not_refused_may_rise', 'may_drop', 'compute_ms_p95'];
    drops CONSTANT TEXT[] := ARRAY['recall', 'answer_points', 'faithfulness'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND public.fn_setting_is_int(p_value -> 'not_refused_may_rise', 0, 100)
        AND public.fn_setting_is_int(p_value -> 'compute_ms_p95', 1, 50)
        AND public.fn_setting_is_object(p_value -> 'may_drop', drops, drops)
        AND NOT EXISTS (
            SELECT FROM jsonb_each(p_value -> 'may_drop') AS d(name, value)
            WHERE CASE WHEN jsonb_typeof(d.value) = 'number' THEN d.value::numeric NOT BETWEEN 0 AND 1 ELSE true END),
        false);
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_model_gate(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_model_gate(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_model_gate,
    ADD CONSTRAINT chk_system_setting_model_gate CHECK (
        setting_key <> 'model_gate' OR coalesce(public.fn_check_setting_model_gate(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_model_gate;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: model_gate. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
