-- Quarters of the partitioned tables start at 00:00 Korean time, not 00:00 UTC (09:00 Korean time).
-- 1. The regular partitions of auth_audit_log, answer_feedback and doc_lineage_event get the bounds their names say: 2026_q4 is
--    2026-10-01 00:00 to 2027-01-01 00:00 +09. The tables stay the same tables, with their owner, grants, indexes and foreign keys.
--    Rows of the first nine hours of a quarter move from the quarter before (or from the default partition) to their own quarter.
--    A partition that was detached before is not touched. The rows are counted and hashed before and after; any difference undoes all.
-- 2. The two functions that add the next quarters and the two that detach an archived quarter count in Korean time.
-- With the streaming on, follow apps/rag_stream/README.md section 7: stop the connector and Flink, apply, start them. The publication
-- pub_rag_cdc stays. It refuses changed audit rows, but the rows move while every partition is detached and so outside of it, and
-- the stream does not see them again.
-- Every bound is written with its time zone, so the time zone of the session does not matter. Safe to run twice.
-- Rows whose quarter is not attached go to the default partition and a NOTICE tells how many (normally 0). They are kept, but the
-- screens do not show them and the next quarter cannot be created over them: move them by hand to the table of their quarter.
-- The three tables are locked for the whole transaction and each partition is read about four times: run it when the applications are
-- paused. A lock that is not free within five seconds stops the migration, and nothing has changed.
-- Release order: any. The applications read the bounds from the catalog. From this increment on the archive job of PIPE can run.
-- Undo: proposals/v2.4/quarter-kst.rollback.sql, the same steps with UTC. Then an archive job must not run.
-- Running 20261202_01, 20261223_01, 20261227_09 or the v2.5 draft again puts the UTC functions back. Run this file once more after it.

DO $quarters$
DECLARE
    v_zone CONSTANT TEXT := 'Asia/Seoul';
    v_item RECORD;
    v_part RECORD;
    v_parts JSONB;
    v_default TEXT;
    v_columns TEXT;
    v_digest TEXT;
    v_rows BIGINT;
    v_unplaced TEXT;
    v_unplaced_before BIGINT;
    v_before TEXT;
    v_after TEXT;
    v_rows_before BIGINT;
    v_rows_after BIGINT;
BEGIN
    PERFORM set_config('lock_timeout', '5s', true);

    -- The functions run as their owner and can only add or detach partitions of tables they own.
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class c
        WHERE c.relowner <> current_user::regrole
          AND (c.oid IN ('public.auth_audit_log'::regclass, 'public.answer_feedback'::regclass, 'public.doc_lineage_event'::regclass)
               OR c.oid IN (SELECT inhrelid FROM pg_catalog.pg_inherits WHERE inhparent IN (
                   'public.auth_audit_log'::regclass, 'public.answer_feedback'::regclass, 'public.doc_lineage_event'::regclass)))
    ) THEN
        RAISE EXCEPTION 'Quarter bounds require the three partitioned tables and their partitions to be owned by the migration role (see releases/rag-v2.4.8.prepare.sql)';
    END IF;

    LOCK TABLE public.answer_feedback, public.auth_audit_log, public.doc_lineage_event IN ACCESS EXCLUSIVE MODE;

    FOR v_item IN SELECT * FROM (VALUES ('answer_feedback', 'created_at'), ('auth_audit_log', 'created_at'), ('doc_lineage_event', 'occurred_at')) AS t(parent, at_column) LOOP
        v_default := v_item.parent || '_default';
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_inherits i JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                       WHERE i.inhparent = format('public.%I', v_item.parent)::regclass AND c.relname = v_default AND pg_get_expr(c.relpartbound, c.oid) = 'DEFAULT') THEN
            RAISE EXCEPTION '% has no default partition', v_item.parent;
        END IF;
        -- Every regular partition: its bounds now and the quarter in its name. No temporary table: the migration role may not create one.
        SELECT jsonb_agg(jsonb_build_object('name', p.name, 'lo', (p.bounds)[1]::timestamptz, 'hi', (p.bounds)[2]::timestamptz, 'new_lo', p.starts AT TIME ZONE v_zone,
                                            'new_hi', (p.starts + INTERVAL '3 months') AT TIME ZONE v_zone) ORDER BY p.name) INTO v_parts
        FROM (SELECT n.name, regexp_match(n.bound, $re$^FOR VALUES FROM \('([^']+)'\) TO \('([^']+)'\)$$re$) AS bounds,
                     make_timestamp((n.quarter)[1]::int, (n.quarter)[2]::int * 3 - 2, 1, 0, 0, 0) AS starts
              FROM (SELECT c.relname::text AS name, pg_get_expr(c.relpartbound, c.oid) AS bound,
                           regexp_match(c.relname, '^' || v_item.parent || '_([0-9]{4})_q([1-4])$') AS quarter
                    FROM pg_catalog.pg_inherits i JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                    WHERE i.inhparent = format('public.%I', v_item.parent)::regclass AND c.relname <> v_default) AS n) AS p;
        -- Only a difference of the nine hours between UTC and Korean time is what this file corrects.
        SELECT * INTO v_part FROM jsonb_to_recordset(v_parts) AS p(name TEXT, lo TIMESTAMPTZ, hi TIMESTAMPTZ, new_lo TIMESTAMPTZ, new_hi TIMESTAMPTZ)
        WHERE lo IS NULL OR new_lo IS NULL OR abs(extract(epoch FROM lo - new_lo)) NOT IN (0, 32400) OR hi - lo <> new_hi - new_lo LIMIT 1;
        IF FOUND THEN
            RAISE EXCEPTION 'The bounds of partition % are not the quarter in its name', v_part.name;
        END IF;
        CONTINUE WHEN NOT EXISTS (SELECT FROM jsonb_to_recordset(v_parts) AS p(lo TIMESTAMPTZ, new_lo TIMESTAMPTZ) WHERE lo <> new_lo);

        SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) INTO v_columns
        FROM pg_catalog.pg_attribute
        WHERE attrelid = format('public.%I', v_item.parent)::regclass AND attnum > 0 AND NOT attisdropped AND attgenerated = '';
        v_digest := format('SELECT count(*), md5(string_agg(h, %L ORDER BY h COLLATE "C")) FROM (SELECT md5(t::text) AS h FROM public.%I AS t) AS hashes', '', v_item.parent);
        EXECUTE v_digest INTO v_rows_before, v_before;

        EXECUTE format('ALTER TABLE public.%I DETACH PARTITION public.%I', v_item.parent, v_default);
        FOR v_part IN SELECT * FROM jsonb_to_recordset(v_parts) AS p(name TEXT) LOOP
            EXECUTE format('ALTER TABLE public.%I DETACH PARTITION public.%I', v_item.parent, v_part.name);
        END LOOP;
        -- Rows of the default table that no attached quarter covers.
        v_unplaced := format('SELECT count(*) FROM public.%I AS t WHERE NOT EXISTS (SELECT FROM jsonb_to_recordset(%L) AS p(new_lo TIMESTAMPTZ, new_hi TIMESTAMPTZ) WHERE t.%I >= p.new_lo AND t.%I < p.new_hi)',
                             v_default, v_parts, v_item.at_column, v_item.at_column);
        EXECUTE v_unplaced INTO v_unplaced_before;
        -- First every row outside the new bounds goes to the default table, then every quarter takes its own rows from there.
        FOR v_part IN SELECT * FROM jsonb_to_recordset(v_parts) AS p(name TEXT, new_lo TIMESTAMPTZ, new_hi TIMESTAMPTZ) LOOP
            EXECUTE format('WITH moved AS (DELETE FROM public.%I WHERE %I < %L OR %I >= %L RETURNING *) INSERT INTO public.%I (%s) SELECT %s FROM moved',
                           v_part.name, v_item.at_column, v_part.new_lo, v_item.at_column, v_part.new_hi, v_default, v_columns, v_columns);
        END LOOP;
        FOR v_part IN SELECT * FROM jsonb_to_recordset(v_parts) AS p(name TEXT, new_lo TIMESTAMPTZ, new_hi TIMESTAMPTZ) LOOP
            EXECUTE format('WITH moved AS (DELETE FROM public.%I WHERE %I >= %L AND %I < %L RETURNING *) INSERT INTO public.%I (%s) SELECT %s FROM moved',
                           v_default, v_item.at_column, v_part.new_lo, v_item.at_column, v_part.new_hi, v_part.name, v_columns, v_columns);
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            RAISE NOTICE '%: % rows moved in', v_part.name, v_rows;
            EXECUTE format('ALTER TABLE public.%I ATTACH PARTITION public.%I FOR VALUES FROM (%L) TO (%L)', v_item.parent, v_part.name, v_part.new_lo, v_part.new_hi);
        END LOOP;
        EXECUTE v_unplaced INTO v_rows;
        v_rows := v_rows - v_unplaced_before;
        RAISE NOTICE '%: % rows moved in', v_default, v_rows;
        IF v_rows > 0 THEN
            RAISE NOTICE 'The rows moved to % are kept but no screen shows them. See the head of this file', v_default;
        END IF;
        EXECUTE format('ALTER TABLE public.%I ATTACH PARTITION public.%I DEFAULT', v_item.parent, v_default);

        EXECUTE v_digest INTO v_rows_after, v_after;
        IF (v_rows_after, v_after) IS DISTINCT FROM (v_rows_before, v_before) THEN
            RAISE EXCEPTION 'The rows of % changed while the quarters moved: % before, % after', v_item.parent, v_rows_before, v_rows_after;
        END IF;
    END LOOP;
END;
$quarters$;

CREATE OR REPLACE FUNCTION public.fn_ensure_next_quarter_partitions()
RETURNS TEXT[]
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    -- Wall clock of the zone. Adding months to a TIMESTAMPTZ counts in the time zone of the session.
    v_base_q_start TIMESTAMP := date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul');
    v_q_start TIMESTAMP;
    v_q_end TIMESTAMP;
    v_suffix TEXT;
    v_tbl TEXT;
    v_part TEXT;
    v_created TEXT[] := ARRAY[]::TEXT[];
    v_offset INT;
BEGIN
    FOR v_offset IN 1..2 LOOP
        v_q_start := v_base_q_start + (v_offset * INTERVAL '3 months');
        v_q_end := v_q_start + INTERVAL '3 months';
        v_suffix := to_char(v_q_start, 'YYYY"_q"Q');

        FOREACH v_tbl IN ARRAY ARRAY['auth_audit_log', 'answer_feedback'] LOOP
            v_part := v_tbl || '_' || v_suffix;
            IF to_regclass('public.' || v_part) IS NULL THEN
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.%I FOR VALUES FROM (%L) TO (%L)',
                    v_part, v_tbl, v_q_start AT TIME ZONE 'Asia/Seoul', v_q_end AT TIME ZONE 'Asia/Seoul'
                );
                v_created := array_append(v_created, v_part);
            END IF;

            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', v_part);
            EXECUTE format('GRANT SELECT, MAINTAIN ON TABLE public.%I TO rag_batch', v_part);
        END LOOP;
    END LOOP;
    RETURN v_created;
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
    v_q_start TIMESTAMP;
    v_keep_quarters INT := public.fn_get_retention_setting('audit_db_keep_quarters', 4, 2, 20);
    v_cutoff TIMESTAMP := date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul') - make_interval(months => v_keep_quarters * 3);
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
    v_q_start := make_timestamp(v_yr, ((v_q - 1) * 3) + 1, 1, 0, 0, 0);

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

CREATE OR REPLACE FUNCTION public.fn_ensure_doc_lineage_partitions()
RETURNS TEXT[]
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    -- Wall clock of the zone. Adding months to a TIMESTAMPTZ counts in the time zone of the session.
    v_base_q_start TIMESTAMP := date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul');
    v_q_start TIMESTAMP;
    v_q_end TIMESTAMP;
    v_suffix TEXT;
    v_part TEXT;
    v_created TEXT[] := ARRAY[]::TEXT[];
    v_offset INT;
BEGIN
    FOR v_offset IN 1..2 LOOP
        v_q_start := v_base_q_start + (v_offset * INTERVAL '3 months');
        v_q_end := v_q_start + INTERVAL '3 months';
        v_suffix := to_char(v_q_start, 'YYYY"_q"Q');
        v_part := 'doc_lineage_event_' || v_suffix;
        IF to_regclass('public.' || v_part) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.doc_lineage_event FOR VALUES FROM (%L) TO (%L)',
                v_part, v_q_start AT TIME ZONE 'Asia/Seoul', v_q_end AT TIME ZONE 'Asia/Seoul'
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
    v_q_start TIMESTAMP;
    v_cutoff TIMESTAMP := date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul') - INTERVAL '6 months';
    v_part TEXT;
    v_ckpt_name TEXT;
    v_verified BOOLEAN := FALSE;
BEGIN
    IF p_quarter !~ '^\d{4}_q[1-4]$' THEN
        RAISE EXCEPTION '분기 형식(YYYY_qN)이 올바르지 않습니다: %', p_quarter;
    END IF;

    v_yr := split_part(p_quarter, '_q', 1)::int;
    v_q := split_part(p_quarter, '_q', 2)::int;
    v_q_start := make_timestamp(v_yr, ((v_q - 1) * 3) + 1, 1, 0, 0, 0);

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
