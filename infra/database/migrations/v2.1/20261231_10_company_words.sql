-- Words a company adds to the rules that read a question.
-- Setting question_words (rag_shared/policy_settings/question_words.py): four lists of plain words that are added to the packaged rules,
-- never taken away from them. Each word has 2 to 40 characters without spaces around it, a list has at most 50 different words, every
-- list is required and an unknown item is refused. Same judgement as the model; test_system_setting_checks.py compares both.
-- No table, column, row, owner or grant on a table changes. The two new functions may be run by rag_app only.
-- Release order: this increment, then the applications. An older application does not read question_words.
-- If a stored row already fails a check the migration stops and names the key (never the value).
-- Undo: infra/database/proposals/v2.4/company-words.rollback.sql. Safe to run twice.
DO $company_words_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The checks of company words require public.system_setting to be owned by the migration role';
    END IF;
END;
$company_words_contract$;

-- A list of words a company added: Words in rag_shared/policy_settings/auto_classify.py.
CREATE OR REPLACE FUNCTION public.fn_setting_is_words(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT coalesce(public.fn_setting_is_list(p_value, NULL), false) THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(p_value) <= 50
       AND NOT EXISTS (SELECT FROM jsonb_array_elements(p_value) AS e(item)
                       WHERE NOT public.fn_setting_is_trimmed(e.item, 40) OR length(e.item #>> '{}') < 2);
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_question_words(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['leave', 'money', 'case', 'procedure'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND (SELECT bool_and(public.fn_setting_is_words(p_value -> name)) FROM unnest(keys) AS k(name)),
        false);
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_words(JSONB), public.fn_check_setting_question_words(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_words(JSONB), public.fn_check_setting_question_words(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_question_words,
    ADD CONSTRAINT chk_system_setting_question_words CHECK (
        setting_key <> 'question_words' OR coalesce(public.fn_check_setting_question_words(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_question_words;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: question_words. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
