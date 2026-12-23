-- Read the chunk, audit-partition and job-result retention periods from system_setting('retention_policy')
-- instead of fixed numbers. A missing row means the defaults (5 versions, 3 years, 4 quarters, 90 days); no seed
-- row is inserted because the release runner rejects new rows in an existing table as a data change. A row that is not an object, lacks a key, holds a non-integer or leaves the allowed
-- range makes the purge functions raise before deleting anything (fail closed for that day's run).
-- fn_purge_doc_chunks(VARCHAR) and fn_detach_archived_partition(TEXT, TEXT) keep their signatures, owner,
-- SECURITY DEFINER and ACLs. fn_purge_pipeline_job_results() is new and executable by rag_batch only.
-- It keeps a document's job results while that document still has a pipeline_job row (reserved, pending or processing).
-- fn_get_retention_setting(...) is only called inside the owner's SECURITY DEFINER functions; nobody else executes it.

DO $retention_contract$
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc
        WHERE oid IN ('public.fn_purge_doc_chunks(character varying)'::regprocedure,
                      'public.fn_detach_archived_partition(text, text)'::regprocedure)
          AND proowner = current_user::regrole AND prosecdef
    ) <> 2 THEN
        RAISE EXCEPTION 'Retention replacement requires both existing SECURITY DEFINER purge functions to be owned by the migration role';
    END IF;
    IF NOT (pg_catalog.has_table_privilege(current_user, 'public.system_setting', 'SELECT')
            AND pg_catalog.has_table_privilege(current_user, 'public.pipeline_job_result', 'DELETE')
            AND pg_catalog.has_table_privilege(current_user, 'public.pipeline_job', 'SELECT')) THEN
        RAISE EXCEPTION 'Migration role must read public.system_setting and public.pipeline_job and delete from public.pipeline_job_result';
    END IF;
END;
$retention_contract$;

CREATE OR REPLACE FUNCTION public.fn_get_retention_setting(
    p_key TEXT,
    p_default INT,
    p_min INT,
    p_max INT
)
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_setting JSONB;
    v_raw JSONB;
    v_text TEXT;
    v_val INT;
BEGIN
    SELECT setting_value INTO v_setting
    FROM public.system_setting
    WHERE setting_key = 'retention_policy';

    IF NOT FOUND THEN
        RETURN p_default;
    END IF;

    IF jsonb_typeof(v_setting) <> 'object' OR NOT (v_setting ? p_key) THEN
        RAISE EXCEPTION 'retention_policy 설정에 필수 키(%)가 누락되었거나 객체 형식이 아닙니다.', p_key;
    END IF;

    v_raw := v_setting -> p_key;
    IF jsonb_typeof(v_raw) <> 'number' THEN
        RAISE EXCEPTION 'retention_policy.% 값은 정수여야 합니다.', p_key;
    END IF;

    v_text := v_raw #>> '{}';
    IF v_text !~ '^[0-9]+$' THEN
        RAISE EXCEPTION 'retention_policy.% 값은 양의 정수여야 합니다: %', p_key, v_text;
    END IF;

    v_val := v_text::int;
    IF v_val < p_min OR v_val > p_max THEN
        RAISE EXCEPTION 'retention_policy.% 값(%)이 허용 범위(% ~ %)를 벗어났습니다.', p_key, v_val, p_min, p_max;
    END IF;

    RETURN v_val;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_purge_doc_chunks(p_doc_id VARCHAR(64))
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_curr_ver_id UUID;
    v_keep_versions INT := public.fn_get_retention_setting('chunk_keep_versions', 5, 1, 50);
    v_keep_years INT := public.fn_get_retention_setting('chunk_keep_years', 3, 1, 10);
    v_keep_ids UUID[];
    v_del_hist INT := 0;
    v_del_curr INT := 0;
BEGIN
    SELECT d.current_version_id INTO v_curr_ver_id
    FROM public.document d
    WHERE d.doc_id = p_doc_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 0;
    END IF;

    SELECT COALESCE(ARRAY(
        SELECT dv.version_id
        FROM public.document_version dv
        WHERE dv.doc_id = p_doc_id
          AND dv.version_status = 'archived'
          AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id)
        ORDER BY public.fn_parse_doc_version_key(dv.doc_version) DESC, dv.created_at DESC
        LIMIT v_keep_versions
    ), ARRAY[]::UUID[]) INTO v_keep_ids;

    DELETE FROM public.chunk_history ch
    USING public.document_version dv
    WHERE ch.version_id = dv.version_id
      AND dv.doc_id = p_doc_id
      AND ch.doc_id = p_doc_id
      AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id)
      AND (
          dv.version_status = 'rejected'
          OR (
              dv.version_status = 'archived'
              AND dv.pii_purged_at IS NULL
              AND NOT (dv.version_id = ANY(v_keep_ids))
              AND dv.created_at < NOW() - make_interval(years => v_keep_years)
              AND dv.chunk_archive_uri ~ '[^[:space:]]'
              AND dv.chunk_archive_version_id IS NOT NULL
              AND dv.chunk_archive_sha256 IS NOT NULL
          )
      );
    GET DIAGNOSTICS v_del_hist = ROW_COUNT;

    DELETE FROM public.chunk c
    USING public.document_version dv
    WHERE c.version_id = dv.version_id
      AND dv.doc_id = p_doc_id
      AND c.doc_id = p_doc_id
      AND dv.version_status = 'rejected'
      AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id);
    GET DIAGNOSTICS v_del_curr = ROW_COUNT;

    RETURN v_del_hist + v_del_curr;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_detach_archived_partition(
    p_parent_table TEXT,
    p_quarter TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_yr INT;
    v_q INT;
    v_q_start TIMESTAMPTZ;
    v_keep_quarters INT := public.fn_get_retention_setting('audit_db_keep_quarters', 4, 2, 20);
    v_cutoff TIMESTAMPTZ := date_trunc('quarter', NOW(), 'UTC') - make_interval(months => v_keep_quarters * 3);
    v_part TEXT;
    v_ckpt_name TEXT;
    v_verified BOOLEAN := FALSE;
BEGIN
    IF p_parent_table NOT IN ('auth_audit_log', 'answer_feedback') THEN
        RAISE EXCEPTION '허용되지 않은 파티션 부모 테이블입니다: %', p_parent_table;
    END IF;
    IF p_quarter !~ '^\d{4}_q[1-4]$' THEN
        RAISE EXCEPTION '분기 형식(YYYY_qN)이 올바르지 않습니다: %', p_quarter;
    END IF;

    v_yr := split_part(p_quarter, '_q', 1)::int;
    v_q := split_part(p_quarter, '_q', 2)::int;
    v_q_start := make_timestamptz(v_yr, ((v_q - 1) * 3) + 1, 1, 0, 0, 0, 'UTC');

    IF v_q_start >= v_cutoff THEN
        RAISE EXCEPTION '최근 %분기 보관 대상 파티션(%)은 분리할 수 없습니다.', v_keep_quarters, p_quarter;
    END IF;

    v_ckpt_name := 'parquet_archive_' || p_parent_table || '_' || p_quarter;
    SELECT COALESCE((metadata_json->>'row_count_verified')::boolean, FALSE) INTO v_verified
    FROM public.pipeline_checkpoint
    WHERE pipeline_name = v_ckpt_name;

    IF NOT COALESCE(v_verified, FALSE) THEN
        RAISE EXCEPTION '아카이빙 완료 및 행 수 검증 증거(pipeline_checkpoint: %)가 확인되지 않았습니다.', v_ckpt_name;
    END IF;

    v_part := p_parent_table || '_' || p_quarter;
    IF to_regclass('public.' || v_part) IS NULL THEN
        RETURN 'ALREADY_ABSENT:' || v_part;
    END IF;

    EXECUTE format('ALTER TABLE public.%I DETACH PARTITION public.%I', p_parent_table, v_part);
    RETURN 'DETACHED:' || v_part;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_purge_pipeline_job_results()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_keep_days INT := public.fn_get_retention_setting('job_result_keep_days', 90, 7, 365);
    v_deleted INT := 0;
BEGIN
    -- Keep a lineage's results while it has any job row (finished jobs leave none): the worker orders a late upload by them.
    DELETE FROM public.pipeline_job_result r
    WHERE r.finished_at < NOW() - make_interval(days => v_keep_days)
      AND NOT EXISTS (SELECT 1 FROM public.pipeline_job j WHERE j.doc_lineage_key = r.doc_lineage_key);
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_get_retention_setting(TEXT, INT, INT, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_purge_pipeline_job_results() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_purge_pipeline_job_results() TO rag_batch;
