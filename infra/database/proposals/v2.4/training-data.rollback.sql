-- Undo 20261228_06. To stop only, store training_data with enabled false: labeled answers past keep_days go the next night.
-- Order when undoing more than one: training-data (06), model-gate (05), answer-label (04), model-artifact (03).
-- Run after PIPE is back on the older release. The labels in the reports stay.
CREATE OR REPLACE FUNCTION public.fn_purge_answer_runs()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_deleted INT;
BEGIN
    DELETE FROM public.answer_run WHERE answered_at < now() - make_interval(days => coalesce(
        (SELECT (setting_value ->> 'keep_days')::int FROM public.system_setting WHERE setting_key = 'answer_record'), 90));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;
DROP FUNCTION IF EXISTS public.fn_training_answers();
DELETE FROM public.system_setting WHERE setting_key = 'training_data';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_training_data;
