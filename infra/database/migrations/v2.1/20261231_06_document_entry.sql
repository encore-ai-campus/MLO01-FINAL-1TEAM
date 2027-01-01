-- How a document enters: publishing from the rule builder, the import of an old shared folder, and an original that was removed outside the service.
-- 1. public.v21_guard_audit_action: rag_pipeline may also write doc_unpublish, only without an actor or a target person, with trigger =
--    original_removed and the document number (the worker takes down a document whose original is gone, reply 16 line 172). The other rows are those of 20261231_05.
-- 2. public.fn_guard_pipeline_intake_link: a reserved job may also be linked to a receipt that came by the builder (source_type builder, too)
--    or by the import command. Every other condition stays as in 20261208_04. The lineage of an imported document is its document number.
-- 3. CHECK constraints for three setting keys: original_reconcile, auto_classify, builder_limits. Same judgement as the models in
--    rag_shared/policy_settings; test_system_setting_checks.py compares both on generated values. Every item is required.
-- 4. document_version.convert_warnings also takes WARN:SALARY_HIDDEN:<count> (figures hidden as the pay of one person) and
--    WARN:SALARY_LEFT:<count> (sections that still show figures that look like pay), and for a new version of an imported document
--    WARN:DEPT_OWNER_DIFF (the import now reads another department) and WARN:CHANGED_SINCE_IMPORT (a person changed the department or the
--    level, or went back to an older version). The other forms stay as in 20261226_01. The form is the one in
--    rag_pipeline/convert/errors.py; test_upload_format_checks.py compares both. A worker of this release that runs before this increment
--    fails the documents that need such a warning.
-- No table, column, row or grant on a table changes. The three check functions may be run by rag_app only.
-- Release order, one for 20261231_05 and 20261231_06, together or one after the other:
--   1. stop the older workers and batch jobs; uploads are still taken in and wait
--   2. the increments
--   3. every application instance
--   4. with 20261231_06: save original_reconcile with close_removed = false (only the new application knows the key)
--   5. PIPE: intake, workers, batch
--   6. look at the counts of python -m rag_pipeline.original_reconcile, set close_removed = true, then save the other settings with new items
-- Older workers stop first because a version they publish brings back relations that a person took back in the new application. New
-- workers start last because without step 4 their first cycles take down the documents whose original is already gone.
-- An image that does not know the two bodies does not start. Before publishing from the builder or importing, this increment must be in.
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
    ) OR NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document_version'::regclass AND relowner = current_user::regrole
    ) OR NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.department'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The document entry checks require public.system_setting, public.document_version and public.department to be owned by the migration role';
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
        IF NEW.action = 'doc_unpublish' AND NEW.actor_user_id IS NULL AND NEW.target_user_id IS NULL
           AND NEW.detail_json ->> 'trigger' = 'original_removed' AND coalesce(NEW.detail_json ->> 'doc_id', '') <> '' THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, doc_unpublish of a named document without an actor for a removed original, original_mark with an actor, and offboarding_purge with an actor and a target' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','pack_switch',
             'dict_update','relation_type_update','relation_update','dept_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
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

-- One text of lines, as in 20261226_01: an item with a line break is refused first, and CASE keeps array_position away from other shapes.
ALTER TABLE public.document_version
    DROP CONSTRAINT IF EXISTS chk_document_version_convert_warnings,
    ADD CONSTRAINT chk_document_version_convert_warnings CHECK (
        CASE WHEN cardinality(convert_warnings) = 0 THEN true
             WHEN array_ndims(convert_warnings) <> 1 THEN false
             ELSE array_position(convert_warnings, NULL) IS NULL
                  AND strpos(array_to_string(convert_warnings, ''), chr(10)) = 0
                  AND array_to_string(convert_warnings, chr(10)) || chr(10) ~ ('^(WARN:(DEPT_OWNER_DIFF|CHANGED_SINCE_IMPORT|CONVERT_('
                      'BULLET|CHART|COMMENT|EMBEDDED|FILLED_FIELD|FORMULA|HEADER_FOOTER|HEADING_IN_TABLE|HIDDEN|IMAGE|MARGIN_LINE|'
                      'NUMBER_SHAPE|OCR_LAYER|OVERLAP|PII_ACCOUNT_NUMBER|PII_CARD_NUMBER|PII_DRIVER_LICENSE_NUMBER|'
                      'PII_PASSPORT_NUMBER|PII_PHONE_NUMBER|PII_RESIDENT_REGISTRATION_NUMBER|PLACEHOLDER|ROTATED|RUBY|SMARTART|'
                      'SYMBOL|TEXT_BESIDE_TABLE|TOC|TWO_COLUMNS|UNREADABLE|UNREAD_PAGE|UNUSED_HEADING|UNUSED_NOTE|WORD_ART'
                      '):[1-9][0-9]*(:p[0-9]+(-[0-9]+)?(,p[0-9]+(-[0-9]+)?)*)?|(SALARY_HIDDEN|SALARY_LEFT):[1-9][0-9]*)\n)+$') END);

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
    words CONSTANT TEXT[] := ARRAY['hold_words', 'rule_title_words', 'form_title_words'];
    keys CONSTANT TEXT[] := ARRAY['min_confidence', 'sensitive_depts', 'sensitive_share', 'publish_clear', 'hold_dept'] || words;
    v_depts JSONB := p_value -> 'sensitive_depts';
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND CASE WHEN jsonb_typeof(p_value -> 'min_confidence') = 'number' THEN (p_value -> 'min_confidence')::numeric BETWEEN 0.5 AND 1 ELSE false END
        AND CASE WHEN jsonb_typeof(p_value -> 'sensitive_share') = 'number' THEN (p_value -> 'sensitive_share')::numeric BETWEEN 0 AND 1 ELSE false END
        AND jsonb_typeof(p_value -> 'publish_clear') = 'boolean'
        AND public.fn_setting_is_codes(jsonb_build_array(p_value -> 'hold_dept'), 32)
        AND (p_value ->> 'hold_dept') NOT IN ('*', 'PUBLIC', 'ALL_EMP')
        AND public.fn_setting_is_list(v_depts, NULL)
        AND (SELECT bool_and(public.fn_setting_is_list(p_value -> name, NULL)) FROM unnest(words) AS w(name)),
        false) THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(v_depts) <= 50 AND (SELECT bool_and(jsonb_array_length(p_value -> name) <= 50) FROM unnest(words) AS w(name))
       AND (jsonb_array_length(v_depts) = 0 OR (public.fn_setting_is_codes(v_depts, 32) AND NOT v_depts ?| ARRAY['*', 'PUBLIC', 'ALL_EMP']))
       AND NOT EXISTS (SELECT FROM unnest(words) AS w(name), jsonb_array_elements(p_value -> w.name) AS e(item)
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
