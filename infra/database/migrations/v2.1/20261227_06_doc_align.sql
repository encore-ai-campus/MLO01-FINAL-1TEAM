-- Six places where the database differed from the agreed documents. Rows that exist stay as they are: the release tool refuses a
-- migration that changes one (infra/database/db-cicd.md). The corrections of rows are in proposals/v2.4/doc-align.data.sql.
-- 1. system_setting document_review_cycle takes two more items: doc_types, the kinds of document that are reviewed again every
--    period, and include_packs, whether documents installed from a pack and never uploaded by the company are reviewed too. A value
--    without them is still accepted and read as the default. Same judgement as
--    rag_shared/policy_settings/document_review_cycle.py; test_system_setting_checks.py compares both on generated values.
-- 2. The audit guard no longer takes builder_publish from rag_app: the intake writes it when it accepts the document. Everything
--    else in the guard stays.
-- 3. rag_pipeline may not UPDATE ontology_concept: packs only add terms, and the trigger that follows a document runs as its owner.
-- 4. system_setting upload_formats loses the item review. Whether an upload is reviewed depends on the person who uploads and never on
--    the format of the file. Same judgement as rag_shared/policy_settings/upload_formats.py, compared by the same test. A stored row with
--    review stops the migration, which names the key and never the value and leaves the row alone. Look for one before the release:
--      SELECT setting_value, version FROM public.system_setting WHERE setting_key = 'upload_formats' AND setting_value ? 'review';
--    Write the value down, delete the row, and store it again without review through the settings API after the release. The applications
--    before and after this increment do not read each other's row, so stop them all when a row is stored.
--    Undo: infra/database/proposals/v2.4/upload-formats-review.rollback.sql
-- 5. system_setting upload_review_permissions: a ban may also name publish_new and publish_version, which turns the review on for that
--    person, and may name COMPANY_ADMIN, the company administrator. A rule still refuses COMPANY_ADMIN, and so does every other setting: fn_setting_is_who
--    stays as it is. Every value accepted before is still accepted.
-- 6. pipeline_job keeps two more facts of the moment an upload was accepted: accepted_role, the role of the person who uploaded, and
--    accepted_doc_type, the kind the document had when a new version was accepted (NULL for a new document). Right before it publishes,
--    the worker compares them and accepted_security_level with the values of that moment and sends the version to review when one
--    differs or is missing. Written once by the reservation INSERT, as the columns of 20261220_01 are: rag_pipeline has table-level
--    SELECT and INSERT and may not update them, so no grant changes. A role has the shape of account_role.role_id, a kind is one of
--    document.doc_type. Jobs waiting during the release have neither and go to review.
-- Release order: this increment, the worker and intake right after it, doc-align.data.sql, then the API. The new worker and intake
-- read and write the columns of 6, so they cannot run before it. A worker or intake of the release before keeps running on the new
-- guard but does not start again on it. Save doc_types, include_packs and the new bans only after every instance is new: an older one does not know them. Safe to run twice.

DO $doc_align_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure,
                      'public.fn_check_setting_upload_review_permissions(jsonb)'::regprocedure)
          AND (proowner <> current_user::regrole OR prosecdef)
    ) OR EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.ontology_concept'::regclass, 'public.knowledge_assertion'::regclass, 'public.review_task'::regclass, 'public.document'::regclass,
                      'public.system_setting'::regclass, 'public.pipeline_job'::regclass)
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The migration role must own the audit guard, the review cycle check, the upload and review check, system_setting, ontology_concept, knowledge_assertion, review_task, document and pipeline_job';
    END IF;
END;
$doc_align_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_review_cycle(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    doc_types CONSTANT TEXT[] := ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'];
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['doc_types', 'include_packs', 'default_months', 'rules', 'expiry_notice_days'],
                                        ARRAY['default_months', 'rules', 'expiry_notice_days'])
            AND public.fn_setting_is_list(coalesce(p_value -> 'doc_types', '["official_policy"]'), doc_types, 1)
            AND coalesce(jsonb_typeof(p_value -> 'include_packs'), 'boolean') = 'boolean'
            AND public.fn_setting_is_int(p_value -> 'default_months', 1, 120)
            AND public.fn_setting_is_int(p_value -> 'expiry_notice_days', 1, 365)
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT (public.fn_setting_is_object(v_rule, ARRAY['doc_types', 'chapters', 'months'], ARRAY['doc_types', 'chapters', 'months'])
                AND public.fn_setting_is_list(v_rule -> 'doc_types', doc_types, 1)
                AND public.fn_setting_is_list(v_rule -> 'chapters', NULL)
                AND public.fn_setting_is_int(v_rule -> 'months', 1, 120)) THEN
            RETURN false;
        END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements(v_rule -> 'chapters') AS e(item) WHERE NOT public.fn_setting_is_trimmed(e.item)) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_upload_review_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    items CONSTANT TEXT[] := ARRAY['rules', 'deny', 'block_overwrite_pending_review'];
    v_rule JSONB;
    v_deny JSONB;
    v_who JSONB;
    v_others JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, items, items)
            AND jsonb_typeof(p_value -> 'rules') = 'array'
            AND jsonb_typeof(p_value -> 'deny') = 'array'
            AND jsonb_typeof(p_value -> 'block_overwrite_pending_review') = 'boolean') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT public.fn_setting_is_rule(v_rule, ARRAY['upload_new', 'upload_version', 'change_doc_type', 'publish_new',
                                                       'publish_version', 'approve', 'reject']) THEN
            RETURN false;
        END IF;
        IF (v_rule -> 'actions' ? 'publish_new' AND NOT v_rule -> 'actions' ? 'upload_new')
           OR (v_rule -> 'actions' ?| ARRAY['publish_version', 'change_doc_type'] AND NOT v_rule -> 'actions' ? 'upload_version') THEN
            RETURN false;
        END IF;
    END LOOP;
    FOR v_deny IN SELECT value FROM jsonb_array_elements(p_value -> 'deny') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_deny, ARRAY['who', 'actions', 'when'], ARRAY['who', 'actions', 'when'])
            AND public.fn_setting_is_list(v_deny -> 'actions', ARRAY['publish_new', 'publish_version', 'approve', 'reject'], 1)
            AND public.fn_setting_is_choice(v_deny -> 'when', ARRAY['uploaded_by_me']), false) THEN
            RETURN false;
        END IF;
        -- COMPANY_ADMIN once is taken out before the shared check, which refuses it. A ban for COMPANY_ADMIN alone is checked with another role in its place.
        v_who := v_deny -> 'who';
        IF jsonb_typeof(v_who) = 'object' AND jsonb_typeof(v_who -> 'roles') = 'array' AND v_who -> 'roles' ? 'COMPANY_ADMIN' THEN
            v_others := (v_who -> 'roles') - 'COMPANY_ADMIN';
            IF jsonb_array_length(v_others) <> jsonb_array_length(v_who -> 'roles') - 1 THEN
                RETURN false;
            END IF;
            v_who := jsonb_set(v_who, '{roles}', CASE WHEN v_others = '[]' THEN '["ADMIN"]' ELSE v_others END);
        END IF;
        IF NOT coalesce(public.fn_setting_is_who(v_who), false) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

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
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, and doc_expire without an actor' USING ERRCODE = '42501';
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

REVOKE UPDATE ON public.ontology_concept FROM rag_pipeline;
DO $ontology_update$
BEGIN
    IF has_any_column_privilege('rag_pipeline', 'public.ontology_concept', 'UPDATE') THEN
        RAISE EXCEPTION 'rag_pipeline still has UPDATE on public.ontology_concept through another role or grantor. Revoke it there and run the migration again';
    END IF;
END;
$ontology_update$;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_upload_formats,
    ADD CONSTRAINT chk_system_setting_upload_formats CHECK (
        setting_key <> 'upload_formats' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['allowed', 'max_pages', 'timeout_seconds'],
                                        ARRAY['allowed', 'max_pages', 'timeout_seconds'])
            AND public.fn_setting_is_list(setting_value -> 'allowed', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' ? 'md'
            AND public.fn_setting_is_int(setting_value -> 'max_pages', 1, 600)
            AND public.fn_setting_is_int(setting_value -> 'timeout_seconds', 5, 300), false)) NOT VALID;
DO $upload_formats_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_upload_formats;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: upload_formats. Write the value down, delete the row, then re-run; the value is saved again without review through the policy API';
END;
$upload_formats_validate$;

ALTER TABLE public.pipeline_job
    ADD COLUMN IF NOT EXISTS accepted_role VARCHAR(32),
    ADD COLUMN IF NOT EXISTS accepted_doc_type VARCHAR(32);
ALTER TABLE public.pipeline_job
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_accepted_basis,
    ADD CONSTRAINT chk_pipeline_job_accepted_basis CHECK (
        (accepted_role IS NULL AND accepted_doc_type IS NULL)
        OR (
            job_type = 'ingest'
            AND accepted_role IS NOT NULL
            AND accepted_role ~ '^[a-z][a-z0-9_]{1,31}$' AND accepted_role <> 'system'
            AND (accepted_doc_type IS NULL
                 OR accepted_doc_type IN ('official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'))
        )
    );
