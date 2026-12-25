-- CHECK constraints for the two setting keys the application reads per request: request_limits (34 request limits an
-- administrator can change while APP and PIPE run) and qa_history (3 items, how earlier turns are used in an answer).
-- Same rules as rag_shared/policy_settings/request_limits.py; the integration test test_system_setting_checks.py compares
-- both on generated values. Every item is required (a missing one fails its own line below), unknown items are refused,
-- each number has its range, and nine pairs must stay in order (a default page size above its maximum, or a question
-- longer than the history item that carries it to the next turn, would make the application refuse its own requests).
-- Ranges with a technical reason: max_body_bytes (the application holds a body in memory; the floor keeps the request that
-- changes this setting possible), upload_max_bytes, concept_term_max_chars (ontology_concept.canonical_term VARCHAR(128)),
-- audit_range_max_days (the whole calendar). The others end at the nine digits fn_setting_is_int accepts.
-- Pairs are compared as jsonb numbers: a cast to integer could raise 22P02 before the type check refuses a string.
-- Uses fn_setting_is_object, fn_setting_is_int and fn_setting_is_choice from 20261223_02; adds no function.
-- Without a stored row the application uses its defaults, so nothing changes until an administrator saves a value.
-- If a stored row already fails a new check the migration stops and names the key (never the value).
-- Re-running drops and re-adds the two constraints.

DO $request_limits_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Request limit checks require public.system_setting to be owned by the migration role';
    END IF;
END;
$request_limits_contract$;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_request_limits,
    DROP CONSTRAINT IF EXISTS chk_system_setting_qa_history,
    ADD CONSTRAINT chk_system_setting_request_limits CHECK (
        setting_key <> 'request_limits' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY[
                'max_body_bytes', 'upload_max_bytes', 'search_query_max_chars', 'search_dept_filter_max_items',
                'search_limit_default', 'search_limit_max', 'archive_limit_default', 'archive_limit_max',
                'qa_question_max_chars', 'qa_previous_query_max_chars', 'qa_history_max_turns',
                'qa_history_item_max_chars', 'qa_doc_ids_max_items', 'feedback_answer_max_chars',
                'feedback_comment_max_chars', 'feedback_cited_chunk_ids_max_items', 'feedback_review_limit_default',
                'feedback_review_limit_max', 'ojt_dept_questions_max', 'ojt_public_questions_min',
                'ojt_public_questions_max', 'ojt_question_max_chars', 'reason_max_chars', 'audit_limit_default',
                'audit_limit_max', 'audit_range_max_days', 'audit_export_max_rows', 'concept_term_max_chars',
                'concept_synonyms_max_items', 'concept_description_max_chars', 'concept_query_max_chars',
                'concept_candidate_limit_default', 'concept_candidate_limit_max', 'document_query_max_chars'])
            AND public.fn_setting_is_int(setting_value -> 'max_body_bytes', 16384, 1048576)
            AND public.fn_setting_is_int(setting_value -> 'upload_max_bytes', 1, 20971520)
            AND public.fn_setting_is_int(setting_value -> 'search_query_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'search_dept_filter_max_items', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'search_limit_default', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'search_limit_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'archive_limit_default', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'archive_limit_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'qa_question_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'qa_previous_query_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'qa_history_max_turns', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'qa_history_item_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'qa_doc_ids_max_items', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'feedback_answer_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'feedback_comment_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'feedback_cited_chunk_ids_max_items', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'feedback_review_limit_default', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'feedback_review_limit_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'ojt_dept_questions_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'ojt_public_questions_min', 0, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'ojt_public_questions_max', 0, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'ojt_question_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'reason_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'audit_limit_default', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'audit_limit_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'audit_range_max_days', 1, 3652059)
            AND public.fn_setting_is_int(setting_value -> 'audit_export_max_rows', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'concept_term_max_chars', 1, 128)
            AND public.fn_setting_is_int(setting_value -> 'concept_synonyms_max_items', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'concept_description_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'concept_query_max_chars', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'concept_candidate_limit_default', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'concept_candidate_limit_max', 1, 999999999)
            AND public.fn_setting_is_int(setting_value -> 'document_query_max_chars', 1, 999999999)
            -- the first item of each pair must not exceed the second
            AND setting_value -> 'search_limit_default' <= setting_value -> 'search_limit_max'
            AND setting_value -> 'archive_limit_default' <= setting_value -> 'archive_limit_max'
            AND setting_value -> 'feedback_review_limit_default' <= setting_value -> 'feedback_review_limit_max'
            AND setting_value -> 'audit_limit_default' <= setting_value -> 'audit_limit_max'
            AND setting_value -> 'concept_candidate_limit_default' <= setting_value -> 'concept_candidate_limit_max'
            AND setting_value -> 'ojt_public_questions_min' <= setting_value -> 'ojt_public_questions_max'
            AND setting_value -> 'ojt_question_max_chars' <= setting_value -> 'qa_question_max_chars'
            AND setting_value -> 'qa_question_max_chars' <= setting_value -> 'qa_previous_query_max_chars'
            AND setting_value -> 'qa_question_max_chars' <= setting_value -> 'qa_history_item_max_chars', false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_qa_history CHECK (
        setting_key <> 'qa_history' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['prompt_turns', 'include_assistant', 'rewrite_mode'])
            AND public.fn_setting_is_int(setting_value -> 'prompt_turns', 0, 999999999)
            AND jsonb_typeof(setting_value -> 'include_assistant') = 'boolean'
            AND public.fn_setting_is_choice(setting_value -> 'rewrite_mode', ARRAY['always', 'heuristic', 'off']), false))
        NOT VALID;

-- Validate one constraint at a time so a stored row that fails is reported by key. The value is not printed.
DO $request_limits_validate$
DECLARE
    v_key TEXT;
    v_failed TEXT[] := '{}';
BEGIN
    FOREACH v_key IN ARRAY ARRAY['request_limits', 'qa_history'] LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
        EXCEPTION WHEN check_violation THEN
            v_failed := v_failed || v_key;
        END;
    END LOOP;
    IF cardinality(v_failed) > 0 THEN
        RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix those rows through the policy API or by hand, then re-run',
            array_to_string(v_failed, ', ');
    END IF;
END;
$request_limits_validate$;
