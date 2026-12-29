-- Undo 20261231_13, as the migration role and in one transaction. First put back the older intake, workers and applications: the intake of
-- this release writes doc_view audits that the older guard refuses.
-- It changes nothing and stops when the stored upload_formats names copy_ban_words: an older application does not start on it. An
-- administrator saves the setting with the default words through the policy API first; the application then leaves the item out.
-- The same for the stored input_pii_policy when it names one of the four scores. The scores of the places that were found are lost.
-- Audits that were written stay. Versions that were rejected stay as they were hidden.
-- The row 20261231_13 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, so that the release tool knows it has to apply the file again:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_13';
-- Undo 20261231_12 only after this. Safe to run twice.
DO $stored_words$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting WHERE setting_key = 'upload_formats' AND setting_value ? 'copy_ban_words') THEN
        RAISE EXCEPTION 'The stored upload_formats names copy_ban_words. Save it with the default words through the policy API first, then run this again';
    END IF;
    IF EXISTS (SELECT FROM public.system_setting WHERE setting_key = 'input_pii_policy'
               AND setting_value ?| ARRAY['document_score', 'hide_score', 'salary_check_score', 'salary_person_score']) THEN
        RAISE EXCEPTION 'The stored input_pii_policy names a score. Save it with the default scores through the policy API first, then run this again';
    END IF;
END;
$stored_words$;

ALTER TABLE public.document_pii_finding DROP COLUMN IF EXISTS score;
REVOKE SELECT (name) ON public.user_account FROM rag_pipeline;

CREATE OR REPLACE FUNCTION public.fn_hide_rejected_text()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_places INT4MULTIRANGE;
    v_words TEXT;
BEGIN
    IF NEW.raw_markdown IS DISTINCT FROM OLD.raw_markdown THEN
        DELETE FROM public.document_pii_finding WHERE version_id = NEW.version_id;
    END IF;
    IF NOT (OLD.version_status = 'pending_review' AND NEW.version_status = 'rejected') THEN
        RETURN NEW;
    END IF;
    SELECT range_agg(int4range(start_at + 1, end_at + 1)) INTO v_places
    FROM public.document_pii_finding WHERE version_id = NEW.version_id;
    FOR v_words IN
        SELECT substr(NEW.raw_markdown, start_at + 1, end_at - start_at) FROM public.document_pii_finding
        WHERE version_id = NEW.version_id AND end_at <= strpos(NEW.raw_markdown, E'\n---\n')  -- in the header: the title
        ORDER BY end_at - start_at DESC  -- one may be the end of another: the longer one first
    LOOP
        UPDATE public.document d SET title = replace(d.title, v_words, regexp_replace(v_words, '[^\s|-]', '●', 'g'))
        WHERE d.doc_id = NEW.doc_id AND strpos(d.title, v_words) > 0
          AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
    END LOOP;
    IF v_places IS NOT NULL THEN
        SELECT string_agg(CASE WHEN v_places @> place::int AND letter !~ '[\s|-]' THEN '●' ELSE letter END, '' ORDER BY place)
        INTO NEW.raw_markdown
        FROM unnest(string_to_array(NEW.raw_markdown, NULL)) WITH ORDINALITY AS t(letter, place);
        DELETE FROM public.chunk_history WHERE version_id = NEW.version_id;
    END IF;
    RETURN NEW;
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


CREATE OR REPLACE FUNCTION public.fn_check_setting_input_pii_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    labels CONSTANT TEXT[] := ARRAY['resident_registration_number', 'driver_license_number', 'card_number', 'account_number',
                                    'passport_number', 'phone_number', 'salary'];
    v_block JSONB := coalesce(p_value -> 'block_types', '["resident_registration_number", "driver_license_number",
                                                          "card_number", "account_number", "passport_number"]');
    v_mask JSONB := coalesce(p_value -> 'mask_types', '["phone_number", "salary"]');
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types', 'person_titles', 'questions', 'feedback', 'documents'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)
            AND public.fn_setting_is_words(coalesce(p_value -> 'person_titles', '[]'))
            AND coalesce(p_value -> 'questions', '"off"') IN ('"off"'::jsonb, '"mask"'::jsonb)
            AND coalesce(p_value -> 'feedback', '"off"') IN ('"off"'::jsonb, '"protect"'::jsonb)
            AND coalesce(p_value -> 'documents', '"review"') = '"review"'::jsonb) THEN
        RETURN false;
    END IF;
    RETURN v_block @> '["resident_registration_number", "driver_license_number", "card_number", "account_number",
                        "passport_number"]'
       AND NOT v_block ?| ARRAY(SELECT jsonb_array_elements_text(v_mask))
       AND jsonb_array_length(v_block) + jsonb_array_length(v_mask) = cardinality(labels);
END;
$$;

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
ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_upload_formats;
