-- Document history: four tables, four functions and the CHECK for the setting key anomaly_rules. The tables, their indexes and the
-- grants are those of the v2.5 draft (migration_v2.4_to_v2.5_draft.sql:268-332, 441-521, 634-668), so that draft can run before or
-- after this file. The streaming accounts rag_cdc and rag_ops_writer are not created here and nothing here needs them.
--   doc_lineage_event   one row for work that no other table records (now: re-tagged chunks). rag_app and rag_pipeline only INSERT.
--   cdc_heartbeat       one row the change stream touches so that a quiet night is not read as a stopped stream.
--   doc_lineage_index   the current state of each document, for operators. No application code reads it.
--   ops_debug_incident  what the anomaly rules found. No user and no address in it.
-- Two differences from the draft, both because migration-verify.sql would otherwise refuse this and every later release:
--   1. fn_ensure_doc_lineage_partitions and fn_detach_doc_lineage_partition run with search_path = pg_catalog, pg_temp and name every
--      object with its schema (the draft has public, pg_temp). migration-verify.sql:351-370.
--   2. rag_batch gets no DELETE on ops_debug_incident (the draft grants it) and calls fn_purge_ops_debug_incidents() instead.
--      migration-verify.sql:86-93 allows no service account a DELETE on such a table.
--   Running the draft later puts both back. Run this file once more after it, or correct the draft.
-- fn_purge_ops_debug_incidents() deletes incidents older than anomaly_rules.keep_days (90 days without a row) and raises, deleting
-- nothing, when the stored row fails the check. fn_stream_settings() returns the rows anomaly_rules and answer_record and nothing
-- else; nobody may execute it until the streaming is switched on.
-- The CHECK judges like rag_shared/policy_settings/anomaly_rules.py; test_system_setting_checks.py compares both on generated values.
-- Release order: this increment, then PIPE (worker and batch), then the API, then save a value. An older application is not affected.
-- Undo: go back to the older application and leave the objects here; proposals/v2.4/lineage-tables.rollback.sql removes them.
-- If a stored anomaly_rules row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $lineage_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, to_regclass('public.doc_lineage_event'), to_regclass('public.cdc_heartbeat'),
                      to_regclass('public.doc_lineage_index'), to_regclass('public.ops_debug_incident'))
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The lineage tables require public.system_setting, and any of the four tables already there, to be owned by the migration role';
    END IF;
END;
$lineage_contract$;

CREATE TABLE IF NOT EXISTS public.doc_lineage_event (
    event_id        UUID DEFAULT gen_random_uuid(),
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    trace_id        VARCHAR(64),
    causation_id    UUID,
    doc_lineage_key VARCHAR(128) NOT NULL,
    doc_id          VARCHAR(64),
    version_id      UUID,
    intake_id       UUID,
    job_id          UUID,
    stage           VARCHAR(32) NOT NULL,
    outcome         VARCHAR(16) NOT NULL,
    code            VARCHAR(64),
    metrics_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (event_id, occurred_at)
) PARTITION BY RANGE (occurred_at);

CREATE TABLE IF NOT EXISTS public.doc_lineage_event_2026_q4 PARTITION OF public.doc_lineage_event
    FOR VALUES FROM ('2026-10-01T00:00:00Z') TO ('2027-01-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS public.doc_lineage_event_2027_q1 PARTITION OF public.doc_lineage_event
    FOR VALUES FROM ('2027-01-01T00:00:00Z') TO ('2027-04-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS public.doc_lineage_event_2027_q2 PARTITION OF public.doc_lineage_event
    FOR VALUES FROM ('2027-04-01T00:00:00Z') TO ('2027-07-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS public.doc_lineage_event_default PARTITION OF public.doc_lineage_event DEFAULT;

CREATE INDEX IF NOT EXISTS idx_doc_lineage_event_lineage ON public.doc_lineage_event (doc_lineage_key, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_doc_lineage_event_trace   ON public.doc_lineage_event (trace_id) WHERE trace_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_doc_lineage_event_job     ON public.doc_lineage_event (job_id) WHERE job_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.cdc_heartbeat (
    id           SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    last_beat_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.doc_lineage_index (
    doc_id               VARCHAR(64) PRIMARY KEY,
    doc_lineage_key      VARCHAR(128) NOT NULL,
    current_version_id   UUID,
    latest_intake_id     UUID,
    latest_job_id        UUID,
    origin_type          VARCHAR(24) NOT NULL,
    latest_stage         VARCHAR(32) NOT NULL,
    latest_outcome       VARCHAR(16) NOT NULL,
    latest_code          VARCHAR(64),
    applied_dict_version VARCHAR(32),
    embed_model          VARCHAR(64),
    archive_pinned       BOOLEAN NOT NULL DEFAULT FALSE,
    last_trace_id        VARCHAR(64),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.ops_debug_incident (
    incident_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    rule_name   VARCHAR(64) NOT NULL,
    severity    VARCHAR(16) NOT NULL,
    trace_id    VARCHAR(64),
    doc_id      VARCHAR(64),
    intake_id   UUID,
    job_id      UUID,
    detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ops_debug_incident_detected ON public.ops_debug_incident (detected_at DESC);

CREATE OR REPLACE FUNCTION public.fn_ensure_doc_lineage_partitions()
RETURNS TEXT[]
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_base_q_start TIMESTAMPTZ := date_trunc('quarter', NOW(), 'UTC');
    v_q_start TIMESTAMPTZ;
    v_q_end TIMESTAMPTZ;
    v_suffix TEXT;
    v_part TEXT;
    v_created TEXT[] := ARRAY[]::TEXT[];
    v_offset INT;
BEGIN
    FOR v_offset IN 1..2 LOOP
        v_q_start := v_base_q_start + (v_offset * INTERVAL '3 months');
        v_q_end := v_q_start + INTERVAL '3 months';
        v_suffix := EXTRACT(YEAR FROM (v_q_start AT TIME ZONE 'UTC'))::int || '_q' || EXTRACT(QUARTER FROM (v_q_start AT TIME ZONE 'UTC'))::int;
        v_part := 'doc_lineage_event_' || v_suffix;
        IF to_regclass('public.' || v_part) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.doc_lineage_event FOR VALUES FROM (%L) TO (%L)',
                v_part, v_q_start, v_q_end
            );
            v_created := array_append(v_created, v_part);
        END IF;
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', v_part);
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_batch') THEN
            EXECUTE format('GRANT SELECT, MAINTAIN ON TABLE public.%I TO rag_batch', v_part);
        END IF;
    END LOOP;
    RETURN v_created;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_detach_doc_lineage_partition(p_quarter TEXT)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_yr INT;
    v_q INT;
    v_q_start TIMESTAMPTZ;
    v_cutoff TIMESTAMPTZ := date_trunc('quarter', NOW(), 'UTC') - INTERVAL '6 months';
    v_part TEXT;
    v_ckpt_name TEXT;
    v_verified BOOLEAN := FALSE;
BEGIN
    IF p_quarter !~ '^\d{4}_q[1-4]$' THEN
        RAISE EXCEPTION '분기 형식(YYYY_qN)이 올바르지 않습니다: %', p_quarter;
    END IF;

    v_yr := split_part(p_quarter, '_q', 1)::int;
    v_q := split_part(p_quarter, '_q', 2)::int;
    v_q_start := make_timestamptz(v_yr, ((v_q - 1) * 3) + 1, 1, 0, 0, 0, 'UTC');

    IF v_q_start >= v_cutoff THEN
        RAISE EXCEPTION '최근 보관 대상 리니지 파티션(%)은 분리할 수 없습니다.', p_quarter;
    END IF;

    v_ckpt_name := 'lineage_archive_doc_lineage_event_' || p_quarter;
    SELECT COALESCE((metadata_json->>'row_count_verified')::boolean, FALSE) INTO v_verified
    FROM public.pipeline_checkpoint
    WHERE pipeline_name = v_ckpt_name;

    IF NOT COALESCE(v_verified, FALSE) THEN
        RAISE EXCEPTION '리니지 레이크 이관 검증 증거(pipeline_checkpoint: %)가 확인되지 않았습니다.', v_ckpt_name;
    END IF;

    v_part := 'doc_lineage_event_' || p_quarter;
    IF to_regclass('public.' || v_part) IS NULL THEN
        RETURN 'ALREADY_ABSENT:' || v_part;
    END IF;

    EXECUTE format('ALTER TABLE public.doc_lineage_event DETACH PARTITION public.%I', v_part);
    RETURN 'DETACHED:' || v_part;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_anomaly_rules(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    WITH items(name, keys) AS (VALUES
        ('ingestion_stuck', ARRAY['enabled', 'seconds']), ('restore_stuck', ARRAY['enabled', 'seconds']),
        ('grade_a_probe', ARRAY['enabled', 'minutes', 'count']), ('feedback_spike', ARRAY['enabled', 'minutes', 'count']),
        ('mass_document_view', ARRAY['enabled', 'minutes', 'count', 'levels', 'other_depts']),
        ('mass_answer_view', ARRAY['enabled', 'minutes', 'count', 'levels']))
    SELECT coalesce(
        public.fn_setting_is_object(p_value, (SELECT array_agg(name) || 'keep_days'::text FROM items), (SELECT array_agg(name) || 'keep_days'::text FROM items))
        AND public.fn_setting_is_int(p_value -> 'keep_days', 7, 365)
        AND (SELECT bool_and(coalesce(
                 public.fn_setting_is_object(p_value -> name, keys, keys)
                 AND jsonb_typeof(p_value -> name -> 'enabled') = 'boolean'
                 AND (NOT 'minutes' = ANY (keys) OR (public.fn_setting_is_int(p_value -> name -> 'minutes', 1, 10080)
                                                     AND public.fn_setting_is_int(p_value -> name -> 'count', 1, 100000)))
                 AND (NOT 'levels' = ANY (keys) OR public.fn_setting_is_list(p_value -> name -> 'levels', ARRAY['A', 'B', 'C', 'D'])), false)) FROM items)
        AND jsonb_typeof(p_value #> '{mass_document_view,other_depts}') = 'boolean'
        -- A rule that is on must have something to count.
        AND (p_value #> '{mass_answer_view,enabled}' = 'false' OR p_value #> '{mass_answer_view,levels}' <> '[]')
        AND (p_value #> '{mass_document_view,enabled}' = 'false' OR p_value #> '{mass_document_view,levels}' <> '[]'
             OR p_value #> '{mass_document_view,other_depts}' = 'true')
        AND public.fn_setting_is_int(p_value #> '{restore_stuck,seconds}', 30, 86400)
        AND public.fn_setting_is_object(p_value #> '{ingestion_stuck,seconds}', ARRAY['markdown', 'converted', 'batch'], ARRAY['markdown', 'converted', 'batch'])
        AND public.fn_setting_is_int(p_value #> '{ingestion_stuck,seconds,markdown}', 30, 86400)
        AND public.fn_setting_is_int(p_value #> '{ingestion_stuck,seconds,converted}', 30, 86400)
        AND public.fn_setting_is_int(p_value #> '{ingestion_stuck,seconds,batch}', 30, 86400), false)
$$;

CREATE OR REPLACE FUNCTION public.fn_purge_ops_debug_incidents()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_setting JSONB := (SELECT setting_value FROM public.system_setting WHERE setting_key = 'anomaly_rules');
    v_deleted INT;
BEGIN
    IF v_setting IS NOT NULL AND NOT public.fn_check_setting_anomaly_rules(v_setting) THEN
        RAISE EXCEPTION 'anomaly_rules 설정 값이 틀려 지우지 않습니다';
    END IF;
    DELETE FROM public.ops_debug_incident
    WHERE detected_at < now() - make_interval(days => coalesce((v_setting ->> 'keep_days')::int, 90));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_stream_settings()
RETURNS TABLE (setting_key TEXT, setting_value JSONB)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT s.setting_key::text, s.setting_value FROM public.system_setting AS s WHERE s.setting_key IN ('anomaly_rules', 'answer_record')
$$;

REVOKE ALL ON FUNCTION public.fn_ensure_doc_lineage_partitions(), public.fn_detach_doc_lineage_partition(TEXT),
    public.fn_check_setting_anomaly_rules(JSONB), public.fn_purge_ops_debug_incidents(), public.fn_stream_settings() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_anomaly_rules(JSONB) TO rag_app;
GRANT EXECUTE ON FUNCTION public.fn_ensure_doc_lineage_partitions(), public.fn_detach_doc_lineage_partition(TEXT),
    public.fn_purge_ops_debug_incidents() TO rag_batch;

GRANT INSERT ON public.doc_lineage_event TO rag_app, rag_pipeline;
GRANT SELECT ON public.doc_lineage_index, public.ops_debug_incident TO rag_app;
GRANT SELECT ON public.doc_lineage_event, public.ops_debug_incident TO rag_batch;
REVOKE DELETE ON public.doc_lineage_event, public.doc_lineage_index, public.ops_debug_incident FROM rag_app, rag_pipeline, rag_batch;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_anomaly_rules,
    ADD CONSTRAINT chk_system_setting_anomaly_rules CHECK (
        setting_key <> 'anomaly_rules' OR public.fn_check_setting_anomaly_rules(setting_value)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_anomaly_rules;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: anomaly_rules. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
