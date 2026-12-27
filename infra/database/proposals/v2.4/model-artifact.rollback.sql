-- Undo 20261228_03. Not needed to go back to an older application: it ignores the setting and answers without a model.
-- Order when undoing more than one: training-data (06), model-gate (05), answer-label (04), model-artifact (03).
-- To switch a model off, store model_ranking with champion and shadow null; that needs none of this.
-- Run only after the API is back on the older release. The registered models are deleted; MLflow still has their files.
DELETE FROM public.system_setting WHERE setting_key = 'model_ranking';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_model_ranking;
DROP FUNCTION IF EXISTS public.fn_check_setting_model_slot(JSONB), public.fn_setting_is_model(JSONB);
DROP TABLE IF EXISTS public.model_artifact;
