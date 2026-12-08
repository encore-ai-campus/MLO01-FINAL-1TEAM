-- v2.2 RAG expansion derived from the 2026-12-02 revision 19 DDL.
-- No bootstrap seeds, auth schema DDL, data backfills or legacy queue cutover.
-- PR #83 owns the transaction and history. The reviewed NOLOGIN role owns the
-- exact RAG objects listed in the migration runbook.
DO $gate$
BEGIN
    IF current_database() <> 'rag_v21_teamdev' OR current_user <> 'rag_db_migrator'
       OR to_regclass('public.document_ingest_queue') IS NULL THEN
        RAISE EXCEPTION 'Expected the v2.1 team development source and dedicated migration role';
    END IF;
    IF to_regclass('public.document_intake') IS NOT NULL OR to_regclass('public.pipeline_job') IS NOT NULL
       OR to_regclass('public.pipeline_job_result') IS NOT NULL THEN
        RAISE EXCEPTION 'Partial v2.2 deployment requires reconciliation before applying this version';
    END IF;
    IF EXISTS (
        SELECT FROM pg_partition_tree('public.answer_feedback') AS part
        JOIN pg_class c ON c.oid = part.relid
        WHERE c.relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role must own answer_feedback and its existing partitions';
    END IF;
END;
$gate$;

ALTER TABLE public.user_account ADD COLUMN IF NOT EXISTS login_id varchar(64);
DO $account$
DECLARE
    -- The code points stripped by Python str.strip() in LOCAL login.
    boundary_spaces CONSTANT text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A\2028\2029\202F\205F\3000';
    missing_mapping boolean;
    normalized_collision boolean;
    noncanonical_local boolean;
    invalid_local boolean;
BEGIN
    IF (SELECT format_type(atttypid,atttypmod) FROM pg_attribute
        WHERE attrelid='public.user_account'::regclass AND attname='login_id' AND NOT attisdropped)
        IS DISTINCT FROM 'character varying(64)' THEN
        RAISE EXCEPTION 'Existing login_id is incompatible with v2.2';
    END IF;
    WITH ids AS (
        SELECT login_id COLLATE "C" AS original, auth_provider = 'local' AS is_local,
               btrim(login_id, boundary_spaces) AS trimmed
        FROM public.user_account
    ), normalized AS (
        SELECT *, CASE WHEN is_local THEN lower(trimmed COLLATE pg_catalog."und-x-icu") COLLATE "C"
                      ELSE original END AS canonical
        FROM ids
    )
    SELECT EXISTS (SELECT FROM normalized WHERE trimmed IS NULL OR trimmed = ''),
           EXISTS (SELECT FROM normalized GROUP BY canonical HAVING count(*) > 1),
           EXISTS (SELECT FROM normalized WHERE is_local AND original <> canonical),
           EXISTS (SELECT FROM normalized WHERE is_local AND position('@' in original) > 0)
    INTO missing_mapping, normalized_collision, noncanonical_local, invalid_local;
    IF missing_mapping THEN
        RAISE EXCEPTION 'Existing accounts require an approved login_id mapping before migration';
    END IF;
    IF normalized_collision THEN
        RAISE EXCEPTION 'Existing login_id values collide after login normalization';
    END IF;
    IF noncanonical_local THEN
        RAISE EXCEPTION 'Existing login_id values require a reviewed mapping to canonical login IDs';
    END IF;
    -- LOCAL HTTP login rejects identifiers containing @. AD identifiers may be UPNs.
    IF invalid_local THEN
        RAISE EXCEPTION 'Existing LOCAL login_id values are not accepted by the application';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_constraint
        WHERE conrelid='public.user_account'::regclass AND contype IN ('u','p')
          AND conkey=ARRAY[(SELECT attnum FROM pg_attribute
                            WHERE attrelid='public.user_account'::regclass AND attname='login_id')]
    ) THEN
        ALTER TABLE public.user_account ADD CONSTRAINT user_account_login_id_key UNIQUE (login_id);
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_constraint WHERE conrelid='public.user_account'::regclass
          AND conname='chk_user_account_email_nonempty'
    ) THEN
        ALTER TABLE public.user_account ADD CONSTRAINT chk_user_account_email_nonempty
            CHECK (email IS NULL OR btrim(email) <> '');
    END IF;
END;
$account$;
ALTER TABLE public.user_account ALTER COLUMN login_id SET NOT NULL, ALTER COLUMN email DROP NOT NULL;


ALTER TABLE public.document
    ADD COLUMN is_abandoned boolean NOT NULL DEFAULT false,
    ADD COLUMN abandoned_at timestamptz,
    ALTER COLUMN sync_quarter SET DEFAULT (
    extract(year FROM (now() AT TIME ZONE 'Asia/Seoul'))::int || '-Q' ||
    extract(quarter FROM (now() AT TIME ZONE 'Asia/Seoul'))::int
);
CREATE INDEX idx_document_abandoned ON public.document (is_abandoned, updated_at DESC)
    WHERE current_version_id IS NULL;

CREATE TABLE public.document_intake (
    intake_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind VARCHAR(16) NOT NULL DEFAULT 'ingest' CHECK (kind IN ('ingest', 'delete')),
    via VARCHAR(24) NOT NULL DEFAULT 'upload' CHECK (via IN ('upload', 'builder', 'batch_import', 'reconcile')),
    doc_lineage_key VARCHAR(128) NOT NULL,
    sync_quarter VARCHAR(16) NOT NULL DEFAULT (
        EXTRACT(YEAR FROM (NOW() AT TIME ZONE 'Asia/Seoul'))::int || '-Q' ||
        EXTRACT(QUARTER FROM (NOW() AT TIME ZONE 'Asia/Seoul'))::int
    ),
    source_type VARCHAR(32) NOT NULL CHECK (source_type IN ('official_policy', 'standard_template', 'ojt_guide', 'benchmark', 'builder')),
    object_uri TEXT NOT NULL,
    object_version_id VARCHAR(128),
    file_hash VARCHAR(64),
    uploaded_by UUID REFERENCES public.user_account(user_id) ON DELETE SET NULL,
    trace_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_document_intake_hash CHECK (kind = 'delete' OR file_hash IS NOT NULL),
    UNIQUE NULLS NOT DISTINCT (object_uri, object_version_id, kind)
);

CREATE INDEX idx_document_intake_lineage ON public.document_intake (doc_lineage_key, created_at DESC);
CREATE INDEX idx_document_intake_uri ON public.document_intake (object_uri, object_version_id);

ALTER TABLE public.document_version
    ADD COLUMN source_intake_id uuid REFERENCES public.document_intake(intake_id) ON DELETE RESTRICT,
    ADD COLUMN pii_purged_at timestamptz,
    ALTER COLUMN sync_quarter SET DEFAULT (
    extract(year FROM (now() AT TIME ZONE 'Asia/Seoul'))::int || '-Q' ||
    extract(quarter FROM (now() AT TIME ZONE 'Asia/Seoul'))::int
);
CREATE UNIQUE INDEX uq_document_version_source_intake
    ON public.document_version (source_intake_id) WHERE source_intake_id IS NOT NULL;

CREATE TABLE public.pipeline_job (
    job_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_type VARCHAR(16) NOT NULL CHECK (job_type IN ('ingest', 'delete', 'restore')),
    job_status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (job_status IN ('reserved', 'pending', 'processing')),
    intake_id UUID REFERENCES public.document_intake(intake_id) ON DELETE RESTRICT,
    doc_lineage_key VARCHAR(128) NOT NULL,
    doc_id VARCHAR(64) REFERENCES public.document(doc_id) ON DELETE CASCADE,
    target_version_id UUID REFERENCES public.document_version(version_id) ON DELETE CASCADE,
    restore_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    locked_at TIMESTAMPTZ,
    locked_by VARCHAR(128),
    attempt_count INT NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    trace_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_pipeline_job_type_refs CHECK (
        (job_type = 'restore' AND intake_id IS NULL AND doc_id IS NOT NULL AND target_version_id IS NOT NULL)
        OR (job_type IN ('ingest', 'delete'))
    )
);

CREATE INDEX idx_pipeline_job_pending
    ON public.pipeline_job (next_run_at ASC, created_at ASC)
    WHERE job_status = 'pending';
CREATE INDEX idx_pipeline_job_lineage
    ON public.pipeline_job (doc_lineage_key, created_at ASC);
CREATE INDEX idx_pipeline_job_reserved
    ON public.pipeline_job (created_at ASC)
    WHERE job_status = 'reserved';
CREATE UNIQUE INDEX uq_pipeline_job_active_restore
    ON public.pipeline_job (doc_id, target_version_id)
    WHERE job_type = 'restore';

CREATE TABLE public.pipeline_job_result (
    job_id UUID PRIMARY KEY,
    job_type VARCHAR(16) NOT NULL CHECK (job_type IN ('ingest', 'delete', 'restore')),
    intake_id UUID REFERENCES public.document_intake(intake_id) ON DELETE RESTRICT,
    doc_lineage_key VARCHAR(128) NOT NULL,
    outcome VARCHAR(16) NOT NULL CHECK (outcome IN ('done', 'skipped', 'failed', 'abandoned')),
    result_code VARCHAR(64),
    error_message TEXT,
    version_id UUID REFERENCES public.document_version(version_id) ON DELETE SET NULL,
    attempt_count INT NOT NULL DEFAULT 0,
    trace_id VARCHAR(64),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_pipeline_job_result_finished ON public.pipeline_job_result (finished_at DESC);
CREATE INDEX idx_pipeline_job_result_intake ON public.pipeline_job_result (intake_id) WHERE intake_id IS NOT NULL;
CREATE INDEX idx_pipeline_job_result_lineage ON public.pipeline_job_result (doc_lineage_key, finished_at DESC);

ALTER TABLE public.answer_feedback
    ADD COLUMN is_golden_candidate boolean NOT NULL DEFAULT false,
    ADD COLUMN golden_candidate_at timestamptz;
CREATE INDEX idx_answer_feedback_golden_candidate ON public.answer_feedback (golden_candidate_at DESC)
    WHERE is_golden_candidate;
ALTER TABLE public.pipeline_checkpoint ADD COLUMN metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE public.ontology_concept
    ALTER COLUMN dict_version SET DEFAULT 'v2.2', ALTER COLUMN schema_version SET DEFAULT 'v2.2';
ALTER TABLE public.ontology_relation_type ALTER COLUMN schema_version SET DEFAULT 'v2.2';

CREATE OR REPLACE FUNCTION public.fn_parse_doc_version_key(p_ver TEXT)
RETURNS BIGINT[]
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT COALESCE(
        NULLIF(
            ARRAY(
                SELECT (m[1])::bigint
                FROM regexp_matches(p_ver, '(\d+)', 'g') AS m
            ),
            ARRAY[]::bigint[]
        ),
        ARRAY[0]::bigint[]
    );
$$;

CREATE OR REPLACE FUNCTION public.fn_block_grade_a_semantic_leak()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    doc_sec CHAR(1);
BEGIN
    IF NEW.source_doc_id IS NOT NULL AND NEW.is_active = TRUE THEN
        SELECT security_level INTO doc_sec FROM public.document WHERE doc_id = NEW.source_doc_id;
        IF doc_sec = 'A' THEN
            RAISE EXCEPTION 'A급 기밀 문서(%) 유래 데이터는 ontology_concept/knowledge_assertion 활성 적재를 금지합니다.', NEW.source_doc_id;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_sync_doc_acl_to_semantics()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NEW.security_level = 'A' OR NEW.current_version_id IS NULL THEN
        UPDATE public.ontology_concept SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
        UPDATE public.knowledge_assertion SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
    ELSE
        IF NEW.security_level IS DISTINCT FROM OLD.security_level OR NEW.allowed_depts IS DISTINCT FROM OLD.allowed_depts THEN
            UPDATE public.ontology_concept
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
            UPDATE public.knowledge_assertion
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
        END IF;
        IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
            UPDATE public.knowledge_assertion
               SET is_active = FALSE
             WHERE source_doc_id = NEW.doc_id
               AND evidence_version_id IS NOT NULL
               AND evidence_version_id <> NEW.current_version_id
               AND is_active = TRUE;
        END IF;
    END IF;
    RETURN NEW;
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
    v_curr_doc_ver VARCHAR(32);
    v_n_minus_1_id UUID;
    v_deleted_count INT := 0;
BEGIN
    SELECT d.current_version_id INTO v_curr_ver_id
    FROM public.document d
    WHERE d.doc_id = p_doc_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 0;
    END IF;

    IF v_curr_ver_id IS NOT NULL THEN
        SELECT dv.doc_version INTO v_curr_doc_ver
        FROM public.document_version dv
        WHERE dv.version_id = v_curr_ver_id;

        SELECT dv.version_id INTO v_n_minus_1_id
        FROM public.document_version dv
        WHERE dv.doc_id = p_doc_id
          AND dv.version_id <> v_curr_ver_id
          AND dv.version_status = 'archived'
          AND public.fn_parse_doc_version_key(dv.doc_version) < public.fn_parse_doc_version_key(v_curr_doc_ver)
        ORDER BY public.fn_parse_doc_version_key(dv.doc_version) DESC, dv.created_at DESC
        LIMIT 1;
    ELSE
        SELECT dv.version_id INTO v_n_minus_1_id
        FROM public.document_version dv
        WHERE dv.doc_id = p_doc_id
          AND dv.version_status = 'archived'
        ORDER BY public.fn_parse_doc_version_key(dv.doc_version) DESC, dv.created_at DESC
        LIMIT 1;
    END IF;

    DELETE FROM public.chunk c
    USING public.document_version dv
    WHERE c.version_id = dv.version_id
      AND dv.doc_id = p_doc_id
      AND c.doc_id = p_doc_id
      AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id)
      AND (v_n_minus_1_id IS NULL OR dv.version_id <> v_n_minus_1_id)
      AND (
          dv.version_status = 'rejected'
          OR (dv.version_status = 'archived' AND dv.chunk_archive_uri IS NOT NULL)
      );

    GET DIAGNOSTICS v_deleted_count = ROW_COUNT;
    RETURN v_deleted_count;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_offboarded_version(
    p_version_id UUID,
    p_redacted_markdown TEXT,
    p_new_hash VARCHAR(64),
    p_actor_reason TEXT DEFAULT 'offboarding_pii_purge'
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_doc_id VARCHAR(64);
BEGIN
    UPDATE public.document_version
       SET raw_markdown = p_redacted_markdown,
           content_hash = COALESCE(NULLIF(btrim(p_new_hash), ''), content_hash),
           pii_purged_at = NOW()
     WHERE version_id = p_version_id
     RETURNING doc_id INTO v_doc_id;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.auth_audit_log (actor_user_id, action, detail_json)
    VALUES (
        NULL,
        'doc_expire',
        jsonb_build_object(
            'trigger', 'offboarding_pii_redact',
            'doc_id', v_doc_id,
            'version_id', p_version_id,
            'reason', left(COALESCE(p_actor_reason, ''), 200)
        )
    );

    RETURN TRUE;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_offboarded_chunk(
    p_chunk_id VARCHAR(128),
    p_redacted_content TEXT,
    p_new_tsv TSVECTOR,
    p_new_embedding public.halfvec(1024)
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE public.chunk c
       SET content = p_redacted_content,
           tsv = p_new_tsv,
           embedding = p_new_embedding
      FROM public.document_version dv
     WHERE c.chunk_id = p_chunk_id
       AND c.version_id = dv.version_id
       AND dv.pii_purged_at IS NOT NULL;

    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_ensure_next_quarter_partitions()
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
    v_tbl TEXT;
    v_part TEXT;
    v_created TEXT[] := ARRAY[]::TEXT[];
    v_offset INT;
BEGIN
    FOR v_offset IN 1..2 LOOP
        v_q_start := v_base_q_start + (v_offset * INTERVAL '3 months');
        v_q_end := v_q_start + INTERVAL '3 months';
        v_suffix := EXTRACT(YEAR FROM (v_q_start AT TIME ZONE 'UTC'))::int || '_q' || EXTRACT(QUARTER FROM (v_q_start AT TIME ZONE 'UTC'))::int;

        FOREACH v_tbl IN ARRAY ARRAY['auth_audit_log', 'answer_feedback'] LOOP
            v_part := v_tbl || '_' || v_suffix;
            IF to_regclass('public.' || v_part) IS NULL THEN
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.%I FOR VALUES FROM (%L) TO (%L)',
                    v_part, v_tbl, v_q_start, v_q_end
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
    v_q_start TIMESTAMPTZ;
    v_cutoff TIMESTAMPTZ := date_trunc('quarter', NOW(), 'UTC') - INTERVAL '12 months';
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
        RAISE EXCEPTION '최근 4분기 보관 대상 파티션(%)은 분리할 수 없습니다.', p_quarter;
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

CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action IS DISTINCT FROM 'doc_upload' THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload audits' USING ERRCODE='42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE='42501';
        END IF;
    END IF;
    RETURN NEW;
END
$guard$;

CREATE FUNCTION public.fn_guard_pipeline_job_insert() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_app' AND (
        NEW.job_type IS DISTINCT FROM 'restore' OR NEW.job_status IS DISTINCT FROM 'pending'
        OR NEW.intake_id IS NOT NULL OR NEW.doc_id IS NULL OR NEW.target_version_id IS NULL
        OR NEW.locked_at IS NOT NULL OR NEW.locked_by IS NOT NULL OR NEW.attempt_count <> 0
        OR NOT EXISTS (
            SELECT FROM public.document_version v
            WHERE v.version_id = NEW.target_version_id AND v.doc_id = NEW.doc_id
        )
    ) THEN
        RAISE EXCEPTION 'rag_app may only insert pending restore jobs for matching document versions'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$guard$;
CREATE TRIGGER trg_pipeline_job_guard_insert BEFORE INSERT ON public.pipeline_job
FOR EACH ROW EXECUTE FUNCTION public.fn_guard_pipeline_job_insert();

CREATE FUNCTION public.fn_guard_pipeline_intake_link() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
BEGIN
    IF current_user = 'rag_pipeline' AND NEW.intake_id IS DISTINCT FROM OLD.intake_id AND (
        OLD.job_type IS DISTINCT FROM 'ingest' OR OLD.job_status IS DISTINCT FROM 'reserved'
        OR OLD.intake_id IS NOT NULL OR NEW.job_status IS DISTINCT FROM 'pending'
        OR NOT EXISTS (
            SELECT FROM public.document_intake i WHERE i.intake_id = NEW.intake_id
              AND i.kind = 'ingest' AND i.via = 'upload'
              AND i.doc_lineage_key = OLD.doc_lineage_key AND i.trace_id IS NOT DISTINCT FROM OLD.trace_id
        )
    ) THEN
        RAISE EXCEPTION 'Intake link must finalize a matching reserved ingest job' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$guard$;
CREATE TRIGGER trg_pipeline_guard_intake_link BEFORE UPDATE OF intake_id ON public.pipeline_job
FOR EACH ROW EXECUTE FUNCTION public.fn_guard_pipeline_intake_link();

REVOKE ALL ON public.document_intake, public.pipeline_job, public.pipeline_job_result
    FROM PUBLIC, rag_app, rag_pipeline, rag_batch;
GRANT SELECT, INSERT ON public.document_intake, public.pipeline_job_result TO rag_pipeline;
GRANT SELECT, INSERT, DELETE ON public.pipeline_job TO rag_pipeline;
GRANT UPDATE (job_status, locked_at, locked_by, attempt_count, next_run_at, intake_id)
    ON public.pipeline_job TO rag_pipeline;
GRANT SELECT (job_id, job_type, job_status, doc_id, target_version_id, created_at),
      INSERT (job_type, job_status, doc_lineage_key, doc_id, target_version_id, restore_payload, trace_id)
    ON public.pipeline_job TO rag_app;
GRANT SELECT, MAINTAIN ON public.document_intake, public.pipeline_job, public.pipeline_job_result TO rag_batch;
GRANT UPDATE (is_abandoned, abandoned_at) ON public.document TO rag_app;
GRANT UPDATE (doc_type, source_tier, knowledge_pack, is_abandoned, abandoned_at)
    ON public.document TO rag_pipeline;
GRANT UPDATE (is_golden_candidate, golden_candidate_at) ON public.answer_feedback TO rag_app;
REVOKE UPDATE (raw_markdown, content_hash, doc_version) ON public.document_version FROM rag_pipeline;
REVOKE UPDATE ON public.chunk FROM rag_pipeline;
REVOKE UPDATE (section_path, content, tsv, embedding, concept_ids, applied_dict_version)
    ON public.chunk FROM rag_pipeline;

-- Leave purge, offboarding writes and partition DDL unavailable to service
-- accounts until independent authorization and archival evidence are approved.
REVOKE EXECUTE ON FUNCTION public.fn_parse_doc_version_key(text),
    public.fn_block_grade_a_semantic_leak(), public.fn_sync_doc_acl_to_semantics(),
    public.v21_guard_audit_action(), public.fn_guard_pipeline_job_insert(), public.fn_guard_pipeline_intake_link(),
    public.fn_purge_doc_chunks(varchar),
    public.fn_redact_offboarded_version(uuid, text, varchar, text),
    public.fn_redact_offboarded_chunk(varchar, text, tsvector, public.halfvec),
    public.fn_ensure_next_quarter_partitions(), public.fn_detach_archived_partition(text, text)
    FROM PUBLIC, rag_app, rag_pipeline, rag_batch, rag_auth;
GRANT EXECUTE ON FUNCTION public.fn_parse_doc_version_key(text) TO rag_pipeline;
