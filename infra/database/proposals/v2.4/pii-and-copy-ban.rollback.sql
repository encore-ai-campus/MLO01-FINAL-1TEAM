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
    v_span INT4RANGE;
    v_head_end INT;
    v_prev_nl INT;
    v_line_start INT;
    v_line TEXT;
    v_words TEXT;
    v_masked TEXT;
    v_orig_title TEXT;
    v_new_title TEXT;
    v_orig_org TEXT;
    v_orig_url TEXT;
    v_s INT;
    v_len INT;
BEGIN
    IF OLD.version_status = 'pending_review' AND NEW.version_status = 'rejected' THEN
        SELECT range_agg(int4range(start_at + 1, end_at + 1)) INTO v_places
        FROM public.document_pii_finding WHERE version_id = NEW.version_id;
        IF v_places IS NOT NULL THEN
            IF left(NEW.raw_markdown, 4) = E'---\n' THEN
                v_head_end := strpos(NEW.raw_markdown, E'\n---\n');
                IF v_head_end > 0 THEN
                    SELECT d.title INTO v_orig_title FROM public.document d
                    WHERE d.doc_id = NEW.doc_id
                      AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
                    v_new_title := v_orig_title;
                    v_orig_org := NEW.source_org;
                    v_orig_url := NEW.source_url;
                    FOR v_span IN
                        SELECT r FROM unnest(v_places) AS u(r)
                        WHERE upper(r) - 1 <= v_head_end
                        ORDER BY upper(r) - lower(r) DESC
                    LOOP
                        v_words := substr(NEW.raw_markdown, lower(v_span), upper(v_span) - lower(v_span));
                        v_masked := regexp_replace(v_words, '[^ \t\n\v\f\r|-]', '●', 'g');
                        v_prev_nl := strpos(reverse(substr(NEW.raw_markdown, 1, lower(v_span) - 1)), E'\n');
                        v_line_start := CASE WHEN v_prev_nl > 0 THEN lower(v_span) - v_prev_nl + 1 ELSE 1 END;
                        v_line := substr(NEW.raw_markdown, v_line_start, upper(v_span) - v_line_start);
                        IF v_orig_org IS NOT NULL THEN
                            IF strpos(v_orig_org, v_words) > 0 THEN
                                NEW.source_org := replace(NEW.source_org, v_words, v_masked);
                            ELSIF v_line ~ '(^|\n)source_org:' THEN
                                NEW.source_org := regexp_replace(NEW.source_org, '[^ \t\n\v\f\r|-]', '●', 'g');
                            END IF;
                        END IF;
                        IF v_orig_url IS NOT NULL THEN
                            IF strpos(v_orig_url, v_words) > 0 THEN
                                NEW.source_url := replace(NEW.source_url, v_words, v_masked);
                            ELSIF v_line ~ '(^|\n)source_url:' THEN
                                NEW.source_url := regexp_replace(NEW.source_url, '[^ \t\n\v\f\r|-]', '●', 'g');
                            END IF;
                        END IF;
                        IF v_orig_title IS NOT NULL THEN
                            IF strpos(v_orig_title, v_words) > 0 THEN
                                v_new_title := replace(v_new_title, v_words, v_masked);
                            ELSIF v_line ~ '(^|\n)title:' THEN
                                v_new_title := regexp_replace(v_new_title, '[^ \t\n\v\f\r|-]', '●', 'g');
                            END IF;
                        END IF;
                    END LOOP;
                    IF v_new_title IS DISTINCT FROM v_orig_title THEN
                        UPDATE public.document d SET title = v_new_title
                        WHERE d.doc_id = NEW.doc_id
                          AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
                    END IF;
                END IF;
            END IF;
            FOR v_span IN
                SELECT r FROM unnest(v_places) AS u(r) ORDER BY lower(r) DESC
            LOOP
                v_s := lower(v_span);
                v_len := least(upper(v_span) - v_s, greatest(length(NEW.raw_markdown) - v_s + 1, 0));
                IF v_len > 0 THEN
                    NEW.raw_markdown := overlay(
                        NEW.raw_markdown
                        PLACING regexp_replace(substr(NEW.raw_markdown, v_s, v_len), '[^ \t\n\v\f\r|-]', '●', 'g')
                        FROM v_s FOR v_len
                    );
                END IF;
            END LOOP;
            DELETE FROM public.chunk_history WHERE version_id = NEW.version_id;
        END IF;
    ELSIF NEW.raw_markdown IS DISTINCT FROM OLD.raw_markdown THEN
        DELETE FROM public.document_pii_finding WHERE version_id = NEW.version_id;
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
