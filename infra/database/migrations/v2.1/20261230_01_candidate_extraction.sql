-- CHECK constraint for the setting key candidate_extraction (python -m rag_pipeline.jobs llm_candidates): whether dictionary candidates
-- are taken from the documents of the company at night, and how many. Same judgement as
-- rag_shared/policy_settings/candidate_extraction.py; test_system_setting_checks.py compares both on generated values. Every item is required.
-- The job runs as rag_pipeline with the rights it already has: SELECT, INSERT on review_task, SELECT on document, document_version,
-- ontology_concept and system_setting, SELECT, INSERT, UPDATE on pipeline_checkpoint. Nothing is granted here.
-- Adds one function and one constraint. No table, column, row or grant on a table changes.
-- Release order: this increment, then API and PIPE in any order. An older application ignores the row.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $candidate_extraction_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The candidate extraction check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$candidate_extraction_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_candidate_extraction(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['enabled', 'open_limit', 'docs_per_night', 'retry_days'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND jsonb_typeof(p_value -> 'enabled') = 'boolean'
        AND public.fn_setting_is_int(p_value -> 'open_limit', 1, 100000)
        AND public.fn_setting_is_int(p_value -> 'docs_per_night', 1, 1000)
        AND public.fn_setting_is_int(p_value -> 'retry_days', 0, 3650),
        false);
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_candidate_extraction(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_candidate_extraction(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_candidate_extraction,
    ADD CONSTRAINT chk_system_setting_candidate_extraction CHECK (
        setting_key <> 'candidate_extraction' OR coalesce(public.fn_check_setting_candidate_extraction(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_candidate_extraction;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: candidate_extraction. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
