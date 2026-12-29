-- Follow-up of 20261231_12.
-- 1. public.fn_hide_rejected_text() names the blanks it leaves. \s follows the locale of the database: with some locales it also takes the
--    wide blank and the no-break space, and the application (rag_shared/cleanse.py, hide) leaves only the six of ASCII. Both now write the
--    same text everywhere. test_pii_review.py compares both. A place found in the header is also hidden in the two columns of the version
--    that copy it (source_org, source_url).
-- 2. public.v21_guard_audit_action: rag_pipeline may also write doc_view, only with an actor, without a target person, for a named document
--    and with via = version_original (the uploader or a reviewer downloads the original of a rejected version from the intake). The other
--    rows are those of 20261231_06.
-- 3. system_setting upload_formats may hold copy_ban_words: a document with one of them printed in a header or footer is not read. It may be
--    missing, so every value that was accepted still is; missing means the default of the application. Same judgement as
--    rag_shared/policy_settings/upload_formats.py; test_system_setting_checks.py compares both. An older application does not start on a
--    stored value that names it, and an application never writes the default.
-- 4. Personal data is found with a score. document_pii_finding.score holds it: from 0.01 to 1, a value the rules give and not a measured
--    probability. It may be empty: an older worker does not write it, and the older rows have none.
-- 5. system_setting input_pii_policy may hold document_score, hide_score, salary_check_score and salary_person_score: from which score a
--    place counts. A company can only lower them, so the search is never switched off. They may be missing, so every value that was
--    accepted still is. Same judgement as rag_shared/policy_settings/input_pii_policy.py; test_system_setting_checks.py compares both.
-- 6. rag_pipeline may read user_account.name. The worker compares documents with the names and employee numbers of the staff to tell
--    whose pay an amount is. It writes neither of them anywhere. password_hash stays unreadable.
-- No stored row changes.
-- Release order: this increment, then the applications. The older ones that are running keep working, but an older intake or worker does not
-- start again on this database: its image does not know the new body of the audit guard.
-- Undo: infra/database/proposals/v2.4/pii-and-copy-ban.rollback.sql. Safe to run twice.
DO $pii_and_copy_ban_contract$
BEGIN
    IF to_regprocedure('public.fn_hide_rejected_text()') IS NULL THEN
        RAISE EXCEPTION '20261231_12 must be applied first';
    END IF;
    IF (
        SELECT count(*) FROM pg_catalog.pg_proc
        WHERE oid IN ('public.fn_hide_rejected_text()'::regprocedure, 'public.v21_guard_audit_action()'::regprocedure) AND proowner = current_user::regrole
    ) <> 2 THEN
        RAISE EXCEPTION 'The migration role must own fn_hide_rejected_text and the audit guard';
    END IF;
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, 'public.document_pii_finding'::regclass, 'public.user_account'::regclass) AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The migration role must own system_setting, document_pii_finding and user_account';
    END IF;
END;
$pii_and_copy_ban_contract$;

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
        WHERE version_id = NEW.version_id AND end_at <= strpos(NEW.raw_markdown, E'\n---\n')  -- in the header
        ORDER BY end_at - start_at DESC  -- one may be the end of another: the longer one first
    LOOP
        NEW.source_org := replace(NEW.source_org, v_words, regexp_replace(v_words, '[^ \t\n\v\f\r|-]', '●', 'g'));
        NEW.source_url := replace(NEW.source_url, v_words, regexp_replace(v_words, '[^ \t\n\v\f\r|-]', '●', 'g'));
        UPDATE public.document d SET title = replace(d.title, v_words, regexp_replace(v_words, '[^ \t\n\v\f\r|-]', '●', 'g'))
        WHERE d.doc_id = NEW.doc_id AND strpos(d.title, v_words) > 0
          AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
    END LOOP;
    IF v_places IS NOT NULL THEN
        SELECT string_agg(CASE WHEN v_places @> place::int AND letter !~ '[ \t\n\v\f\r|-]' THEN '●' ELSE letter END, '' ORDER BY place)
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
        IF NEW.action = 'doc_view' AND NEW.actor_user_id IS NOT NULL AND NEW.target_user_id IS NULL
           AND NEW.detail_json ->> 'via' = 'version_original' AND coalesce(NEW.detail_json ->> 'doc_id', '') <> '' THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, doc_unpublish of a named document without an actor for a removed original, original_mark with an actor, offboarding_purge with an actor and a target, and doc_view of a named document with an actor for a downloaded original' USING ERRCODE = '42501';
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
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types', 'person_titles', 'questions', 'feedback', 'documents',
                                                         'document_score', 'hide_score', 'salary_check_score', 'salary_person_score'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)
            AND public.fn_setting_is_words(coalesce(p_value -> 'person_titles', '[]'))
            AND coalesce(p_value -> 'questions', '"off"') IN ('"off"'::jsonb, '"mask"'::jsonb)
            AND coalesce(p_value -> 'feedback', '"off"') IN ('"off"'::jsonb, '"protect"'::jsonb)
            AND coalesce(p_value -> 'documents', '"review"') = '"review"'::jsonb
            AND NOT EXISTS (
                SELECT FROM (VALUES ('document_score', 0.01, 0.4), ('hide_score', 0.05, 0.4), ('salary_check_score', 0.01, 0.3),
                                    ('salary_person_score', 0.3, 0.7)) AS bar(item, low, high)
                WHERE p_value ? item AND NOT CASE jsonb_typeof(p_value -> item)
                    WHEN 'number' THEN (p_value ->> item)::numeric BETWEEN low AND high ELSE false END)) THEN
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
            public.fn_setting_is_object(setting_value, ARRAY['allowed', 'max_pages', 'timeout_seconds', 'copy_ban_words'],
                                        ARRAY['allowed', 'max_pages', 'timeout_seconds'])
            AND public.fn_setting_is_list(setting_value -> 'allowed', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' ? 'md'
            AND public.fn_setting_is_int(setting_value -> 'max_pages', 1, 600)
            AND public.fn_setting_is_int(setting_value -> 'timeout_seconds', 5, 300)
            AND public.fn_setting_is_words(coalesce(setting_value -> 'copy_ban_words', '[]')), false)) NOT VALID;
ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_upload_formats;

ALTER TABLE public.document_pii_finding
    ADD COLUMN IF NOT EXISTS score NUMERIC(3,2) CONSTRAINT chk_document_pii_finding_score CHECK (score BETWEEN 0.01 AND 1);
COMMENT ON COLUMN public.document_pii_finding.score IS 'How likely the place is what kind says, as the rules put it. Not a measured probability. NULL: found before scores.';

GRANT SELECT (name) ON public.user_account TO rag_pipeline;
DO $staff_names$
BEGIN
    IF NOT has_column_privilege('rag_pipeline', 'public.user_account', 'name', 'SELECT')
       OR has_column_privilege('rag_pipeline', 'public.user_account', 'password_hash', 'SELECT') THEN
        RAISE EXCEPTION 'rag_pipeline must read user_account.name and must not read password_hash';
    END IF;
END;
$staff_names$;
