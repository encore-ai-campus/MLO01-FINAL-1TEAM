-- What a question sent to a remote embedding server, and the numbers that split documents.
-- 1. fn_is_qa_answer: the audit of an answer may also say what left for a remote embedding server, embedding: history (the question with
--    the talk before it), question (this question only), blocked (the transfer policy refused) or none (nothing was to be sent, or the
--    embedding server is on the application server). When one answer searched more than once it is the widest of them. Never the text.
--    The item is not required: rows of older applications wait in answer_pending and are moved as they are when feedback comes. The rest
--    is that of 20261226_04, and an unknown item is still refused.
-- 2. A CHECK for the setting key index_profile. Same judgement as rag_shared/policy_settings/index_profile.py;
--    test_system_setting_checks.py compares both. Every item is required. Only while there is no chunk of a company document may the
--    application save other numbers; the numbers in use are the row index-profile of pipeline_checkpoint, which the worker, the pack
--    installer and the chunk history import write with the first chunk.
-- No table, column, row or grant on a table changes. The body of the audit guard does not change either.
-- Release order: this increment, then PIPE (worker, batch, pack installer), then the application. An older worker does not know the
-- setting and splits by the old constants, so the application, which is what lets a company save other numbers, comes last. A new
-- application on a database without this increment loses the two records of every answer; answers go out either way. If it has to go first,
-- store answer_record with mode off until this increment is in.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.
-- Undo: infra/database/proposals/v2.4/index-profile.rollback.sql
DO $index_profile_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = to_regprocedure('public.fn_is_qa_answer(jsonb)') AND proowner = current_user::regrole AND NOT prosecdef
    ) THEN
        RAISE EXCEPTION 'The migration role must own public.fn_is_qa_answer of 20261226_04';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The migration role must own public.system_setting';
    END IF;
END;
$index_profile_contract$;

-- The items of a qa_answer audit: exactly these, never text of the question or the answer.
CREATE OR REPLACE FUNCTION public.fn_is_qa_answer(p_event JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_event, ARRAY['trace_id', 'answered_at', 'result', 'llm', 'embedding', 'docs'],
                                    ARRAY['trace_id', 'answered_at', 'result', 'llm', 'docs'])
        AND jsonb_typeof(p_event -> 'trace_id') = 'string' AND p_event ->> 'trace_id' ~ '^[a-z]{1,8}-[0-9a-f]{32}$'
        AND jsonb_typeof(p_event -> 'answered_at') = 'string'
        AND p_event ->> 'answered_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{3}[+]09:00$'
        AND public.fn_setting_is_choice(p_event -> 'result', ARRAY['answered', 'insufficient', 'fallback', 'failed'])
        AND public.fn_setting_is_choice(p_event -> 'llm', ARRAY['none', 'local', 'remote'])
        AND (NOT p_event ? 'embedding' OR public.fn_setting_is_choice(p_event -> 'embedding', ARRAY['none', 'question', 'history', 'blocked']))
        AND CASE WHEN jsonb_typeof(p_event -> 'docs') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_event -> 'docs') AS d(doc) WHERE NOT coalesce(
                public.fn_setting_is_object(d.doc, ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'],
                                            ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'])
                AND jsonb_typeof(d.doc -> 'doc_id') = 'string' AND length(d.doc ->> 'doc_id') <= 64
                AND d.doc ->> 'doc_id' ~ '^[A-Z0-9_]+(?:-[A-Z0-9_]+)*$'
                AND jsonb_typeof(d.doc -> 'version_id') = 'string'
                AND d.doc ->> 'version_id' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
                AND (d.doc -> 'security_level' = 'null'
                     OR public.fn_setting_is_choice(d.doc -> 'security_level', ARRAY['A', 'B', 'C', 'D']))
                AND jsonb_typeof(d.doc -> 'shown') = 'boolean' AND jsonb_typeof(d.doc -> 'sent') = 'boolean', false)) END, false)
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_index_profile(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    sizes CONSTANT TEXT[] := ARRAY[
        'target_min_chars', 'target_max_chars', 'short_unit_chars', 'orphan_tail_chars',
        'tail_merge_max_chars', 'table_max_chars', 'heading_extra_chars', 'tiny_chars',
        'body_min_tokens', 'law_lead_max_chars', 'law_lead_min_chars', 'lead_repeat_max_chars',
        'lead_repeat_prefix_chars'];
    v_sizes JSONB := p_value -> 'chunking';
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, ARRAY['chunking'], ARRAY['chunking'])
        AND public.fn_setting_is_object(v_sizes, sizes, sizes)
        AND (SELECT bool_and(public.fn_setting_is_int(v_sizes -> name, 1, 10000)) FROM unnest(sizes) AS s(name)),
        false) THEN
        RETURN false;
    END IF;
    RETURN (v_sizes -> 'target_min_chars')::numeric < (v_sizes -> 'target_max_chars')::numeric
       AND (v_sizes -> 'target_max_chars')::numeric <= (v_sizes -> 'tail_merge_max_chars')::numeric
       AND (v_sizes -> 'tail_merge_max_chars')::numeric <= (v_sizes -> 'table_max_chars')::numeric;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_check_setting_index_profile(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_index_profile(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_index_profile,
    ADD CONSTRAINT chk_system_setting_index_profile CHECK (
        setting_key <> 'index_profile' OR coalesce(public.fn_check_setting_index_profile(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_index_profile;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new check for: index_profile. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
