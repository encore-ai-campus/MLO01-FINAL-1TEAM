-- Undo 20261228_05. Not needed to go back to an older application: it ignores the row.
DELETE FROM public.system_setting WHERE setting_key = 'model_gate';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_model_gate;
DROP FUNCTION IF EXISTS public.fn_check_setting_model_gate(JSONB);
