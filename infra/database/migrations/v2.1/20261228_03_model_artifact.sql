-- Models that a company may switch on, and the setting that names the one in use.
-- 1. model_artifact: one row per registered version of a model for one slot (apps/rag_shared/models/slots.py). The API reads the model
--    here, not from MLflow or the object store. Rows are only added: the version before stays, so going back is storing the setting
--    with the earlier version. sha256 is the hash of content exactly as stored and the table checks it. content is JSON up to 1 MB: an
--    inline model (weights and trees) or the name and version on a model server. gate is what the evaluation gate decided: passed
--    is true only with the list of its checks, every one of them ok. trained_with says what the model learned from. None of the three holds a question, an answer or a user.
-- 2. A CHECK for system_setting model_ranking (rag_shared/policy_settings/model_slot.py), the same judgement as the application;
--    test_system_setting_checks.py compares both. Whether that version exists and passed the gate is checked by the policy API,
--    because a CHECK cannot read another table. fn_check_setting_model_slot is written for the settings of later slots too.
-- Service accounts: rag_pipeline adds and reads rows, rag_app only reads them. Nobody changes or deletes them.
-- Release order: this increment, then the API. An API that starts before it answers without a model, as long as no model is chosen.
-- Undo: infra/database/proposals/v2.4/model-artifact.rollback.sql
DO $model_artifact_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The model setting check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$model_artifact_contract$;

CREATE TABLE IF NOT EXISTS public.model_artifact (
    slot TEXT NOT NULL CONSTRAINT chk_model_artifact_slot CHECK (slot ~ '^[a-z][a-z0-9_]{0,63}$'),
    version INT NOT NULL CONSTRAINT chk_model_artifact_version CHECK (version > 0),
    kind TEXT NOT NULL CONSTRAINT chk_model_artifact_kind CHECK (kind IN ('inline', 'served')),
    content TEXT NOT NULL CONSTRAINT chk_model_artifact_content CHECK (
        octet_length(content) <= 1048576 AND content IS JSON OBJECT WITH UNIQUE KEYS),
    sha256 TEXT NOT NULL,
    mlflow_run_id TEXT NOT NULL CONSTRAINT chk_model_artifact_run CHECK (mlflow_run_id ~ '^[0-9a-f]{32}$'),
    gate JSONB NOT NULL CONSTRAINT chk_model_artifact_gate CHECK (
        coalesce(jsonb_typeof(gate) = 'object' AND jsonb_typeof(gate -> 'passed') = 'boolean' AND CASE
            WHEN gate -> 'passed' = 'false' THEN true
            WHEN jsonb_typeof(gate -> 'checks') = 'array' THEN jsonb_array_length(gate -> 'checks') > 0
                AND jsonb_array_length(jsonb_path_query_array(gate, '$.checks[*] ? (@.ok == true)')) = jsonb_array_length(gate -> 'checks')
        END, false)),
    trained_with JSONB NOT NULL CONSTRAINT chk_model_artifact_trained_with CHECK (jsonb_typeof(trained_with) = 'object'),
    registered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (slot, version),
    CONSTRAINT chk_model_artifact_sha256 CHECK (sha256 = encode(sha256(convert_to(content, 'UTF8')), 'hex'))
);
REVOKE ALL ON public.model_artifact FROM PUBLIC;
GRANT SELECT ON public.model_artifact TO rag_app;
GRANT SELECT, INSERT ON public.model_artifact TO rag_pipeline;
REVOKE UPDATE, DELETE, TRUNCATE ON public.model_artifact FROM rag_app, rag_pipeline;
REVOKE INSERT ON public.model_artifact FROM rag_app;

-- A registered version: its number and the hash of its content.
CREATE OR REPLACE FUNCTION public.fn_setting_is_model(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_value, ARRAY['version', 'sha256'], ARRAY['version', 'sha256'])
        AND public.fn_setting_is_int(p_value -> 'version', 1, 999999999)
        AND jsonb_typeof(p_value -> 'sha256') = 'string' AND p_value ->> 'sha256' ~ '^[0-9a-f]{64}$', false)
$$;

-- The model in use and the one that only scores; null is none.
CREATE OR REPLACE FUNCTION public.fn_check_setting_model_slot(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_value, ARRAY['champion', 'shadow'], ARRAY['champion', 'shadow'])
        AND (p_value -> 'champion' = 'null' OR public.fn_setting_is_model(p_value -> 'champion'))
        AND (p_value -> 'shadow' = 'null' OR public.fn_setting_is_model(p_value -> 'shadow')), false)
$$;
REVOKE ALL ON FUNCTION public.fn_setting_is_model(JSONB), public.fn_check_setting_model_slot(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_model(JSONB), public.fn_check_setting_model_slot(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_model_ranking,
    ADD CONSTRAINT chk_system_setting_model_ranking CHECK (
        setting_key <> 'model_ranking' OR coalesce(public.fn_check_setting_model_slot(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_model_ranking;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: model_ranking. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
