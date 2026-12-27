-- How a document enters: publishing from the rule builder, the import of an old shared folder, and an original that was removed outside the service.
-- 1. public.v21_guard_audit_action: rag_pipeline may also write doc_unpublish, only without an actor and only with trigger = original_removed
--    (the worker takes down a document whose original is gone, reply 16 line 172). The other rows are those of 20261229_01.
-- 2. public.fn_guard_pipeline_intake_link: a reserved job may also be linked to a receipt that came by the builder (source_type builder, too)
--    or by the import command. Every other condition stays as in 20261208_04. The lineage of an imported document is its document number.
-- 3. CHECK constraints for three setting keys: original_reconcile, auto_classify, builder_limits. Same judgement as the models in
--    rag_shared/policy_settings; test_system_setting_checks.py compares both on generated values. Every item is required.
-- No table, column, row or grant on a table changes. The three check functions may be run by rag_app only.
-- Release order: this increment, then all workers and the intake application, then the API. An image that does not know the two bodies does
-- not start, so do not leave the old one running. Before publishing from the builder or importing, this increment must be in.
-- If a stored row already fails a check the migration stops and names the key (never the value). Safe to run twice.

DO $document_entry_contract$
BEGIN
    IF (
        SELECT count(*) FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_guard_pipeline_intake_link()'::regprocedure)
          AND proowner = current_user::regrole AND NOT prosecdef
    ) <> 2 THEN
        RAISE EXCEPTION 'The migration role must own the audit guard and the intake link guard';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The document entry checks require public.system_setting to be owned by the migration role';
    END IF;
END;
$document_entry_contract$;

CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action = 'doc_expire' AND NEW.actor_user_id IS NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'offboarding_purge' AND NEW.actor_user_id IS NOT NULL AND NEW.target_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'original_mark' AND NEW.actor_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'doc_unpublish' AND NEW.actor_user_id IS NULL AND NEW.detail_json ->> 'trigger' = 'original_removed' THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, doc_unpublish without an actor for a removed original, original_mark with an actor, and offboarding_purge with an actor and a target' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','pack_switch',
             'dict_update','relation_type_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    -- Nested on purpose: the other accounts may not execute fn_is_qa_answer, and that is checked even when an AND before it is false.
    IF NEW.action = 'qa_answer' THEN
        IF NEW.actor_user_id IS NULL OR NEW.target_user_id IS NOT NULL OR NOT public.fn_is_qa_answer(NEW.detail_json) THEN
            RAISE EXCEPTION 'A qa_answer audit needs the person who got the answer and only the agreed items' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;

CREATE OR REPLACE FUNCTION public.fn_guard_pipeline_intake_link() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
BEGIN
    IF current_user = 'rag_pipeline' AND NEW.intake_id IS DISTINCT FROM OLD.intake_id AND (
        OLD.job_type IS DISTINCT FROM 'ingest' OR OLD.job_status IS DISTINCT FROM 'reserved'
        OR OLD.intake_id IS NOT NULL OR NEW.job_status IS DISTINCT FROM 'pending'
        OR NOT EXISTS (
            SELECT FROM public.document_intake i
            WHERE i.intake_id = NEW.intake_id AND i.kind = 'ingest'
              AND i.doc_lineage_key = OLD.doc_lineage_key AND i.trace_id IS NOT DISTINCT FROM OLD.trace_id
              AND (i.via IN ('upload', 'batch_import') OR (i.via = 'builder' AND i.source_type = 'builder') OR (
                  i.via = 'reconcile' AND i.intake_id = OLD.reservation_intake_id
                  AND i.uploaded_by = OLD.reservation_uploaded_by AND i.source_type = OLD.reservation_source_type
                  AND i.file_hash = OLD.reservation_sha256 AND OLD.reservation_put_started_at IS NOT NULL
                  AND i.object_version_id IS NOT NULL
              ))
        )
    ) THEN
        RAISE EXCEPTION 'Intake link must finalize a matching reserved ingest job' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$guard$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_original_reconcile(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['close_removed', 'confirm_minutes', 'max_removed'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND jsonb_typeof(p_value -> 'close_removed') = 'boolean'
        AND public.fn_setting_is_int(p_value -> 'confirm_minutes', 10, 1440)
        AND public.fn_setting_is_int(p_value -> 'max_removed', 1, 1000),
        false);
END;
$$;

-- PUBLIC and ALL_EMP are words of scope: a held document in such a "department" would be open to everybody.
CREATE OR REPLACE FUNCTION public.fn_check_setting_auto_classify(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['min_confidence', 'sensitive_depts', 'sensitive_share', 'publish_clear', 'hold_dept', 'hold_words'];
    v_depts JSONB := p_value -> 'sensitive_depts';
    v_words JSONB := p_value -> 'hold_words';
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND CASE WHEN jsonb_typeof(p_value -> 'min_confidence') = 'number' THEN (p_value -> 'min_confidence')::numeric BETWEEN 0.5 AND 1 ELSE false END
        AND CASE WHEN jsonb_typeof(p_value -> 'sensitive_share') = 'number' THEN (p_value -> 'sensitive_share')::numeric BETWEEN 0 AND 1 ELSE false END
        AND jsonb_typeof(p_value -> 'publish_clear') = 'boolean'
        AND public.fn_setting_is_codes(jsonb_build_array(p_value -> 'hold_dept'), 32)
        AND (p_value ->> 'hold_dept') NOT IN ('*', 'PUBLIC', 'ALL_EMP')
        AND public.fn_setting_is_list(v_depts, NULL)
        AND public.fn_setting_is_list(v_words, NULL),
        false) THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(v_depts) <= 50 AND jsonb_array_length(v_words) <= 50
       AND (jsonb_array_length(v_depts) = 0 OR (public.fn_setting_is_codes(v_depts, 32) AND NOT v_depts ?| ARRAY['*', 'PUBLIC', 'ALL_EMP']))
       AND NOT EXISTS (SELECT FROM jsonb_array_elements(v_words) AS e(item)
                       WHERE NOT public.fn_setting_is_trimmed(e.item, 40) OR length(e.item #>> '{}') < 2);
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_builder_limits(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    chars CONSTANT TEXT[] := ARRAY['instructions_max_chars', 'heading_max_chars', 'section_text_max_chars', 'evidence_max_chars', 'markdown_max_chars'];
    items CONSTANT TEXT[] := ARRAY['sources_max_items', 'sections_max_items'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, chars || items, chars || items)
        AND (SELECT bool_and(public.fn_setting_is_int(p_value -> name, 100, 200000)) FROM unnest(chars) AS c(name))
        AND (SELECT bool_and(public.fn_setting_is_int(p_value -> name, 1, 200)) FROM unnest(items) AS i(name)),
        false);
END;
$$;

REVOKE ALL ON FUNCTION public.fn_check_setting_original_reconcile(JSONB), public.fn_check_setting_auto_classify(JSONB),
    public.fn_check_setting_builder_limits(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_original_reconcile(JSONB), public.fn_check_setting_auto_classify(JSONB),
    public.fn_check_setting_builder_limits(JSONB) TO rag_app;

-- The import command matches folder names with department names. The other columns stay closed.
GRANT SELECT (default_name) ON public.department TO rag_pipeline;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_original_reconcile,
    DROP CONSTRAINT IF EXISTS chk_system_setting_auto_classify,
    DROP CONSTRAINT IF EXISTS chk_system_setting_builder_limits,
    ADD CONSTRAINT chk_system_setting_original_reconcile CHECK (
        setting_key <> 'original_reconcile' OR coalesce(public.fn_check_setting_original_reconcile(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_auto_classify CHECK (
        setting_key <> 'auto_classify' OR coalesce(public.fn_check_setting_auto_classify(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_builder_limits CHECK (
        setting_key <> 'builder_limits' OR coalesce(public.fn_check_setting_builder_limits(setting_value), false)) NOT VALID;
DO $setting_validate$
DECLARE
    v_key TEXT;
BEGIN
    FOREACH v_key IN ARRAY ARRAY['original_reconcile', 'auto_classify', 'builder_limits'] LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
        EXCEPTION WHEN check_violation THEN
            RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix that row through the policy API or by hand, then re-run', v_key;
        END;
    END LOOP;
END;
$setting_validate$;
