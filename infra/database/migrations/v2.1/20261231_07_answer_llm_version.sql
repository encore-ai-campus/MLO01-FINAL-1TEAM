-- The versions of an answer may also name the LLM: versions.llm of answer_run and answer_pending, a string of at most 200 characters or null.
-- fn_is_answer_run() is the one of 20261226_04 with that item added. The six other versions are still required and an unknown item is still
-- refused. The item itself is not required: rows of older applications wait in answer_pending and are moved to answer_run as they are when
-- feedback comes, so requiring it would lose the record and the audit of those answers. The same holds for answers an older application
-- gives between this increment and the new application.
-- No row, column, constraint, owner or grant changes.
-- Release order: this increment, then the application. An older application keeps working after it. A new application on a database without
-- it cannot write the two records of any answer (they are one transaction), so if the application has to go first, store answer_record with
-- mode off until this increment is in, as in 20261226_04: answers go out either way, only their records are missing.
-- Undo: infra/database/proposals/v2.4/answer-llm-version.rollback.sql. Safe to run twice.
DO $answer_llm_version_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = to_regprocedure('public.fn_is_answer_run(jsonb)') AND proowner = current_user::regrole AND NOT prosecdef
    ) THEN
        RAISE EXCEPTION 'The migration role must own public.fn_is_answer_run of 20261226_04';
    END IF;
END;
$answer_llm_version_contract$;

-- How an answer was computed. Strings are limited to chunk numbers, fixed words, codes and version names.
CREATE OR REPLACE FUNCTION public.fn_is_answer_run(p_run JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_run, ARRAY['attempts', 'evidence', 'rewrite', 'sentences', 'llm_error', 'ms', 'versions'],
                                    ARRAY['attempts', 'evidence', 'rewrite', 'sentences', 'llm_error', 'ms', 'versions'])
        AND public.fn_setting_is_choice(p_run -> 'rewrite', ARRAY['none', 'rule', 'llm'])
        AND public.fn_is_number_map(p_run -> 'ms')
        AND (p_run -> 'sentences' = 'null' OR public.fn_is_number_map(p_run -> 'sentences'))
        AND (p_run -> 'llm_error' = 'null' OR (jsonb_typeof(p_run -> 'llm_error') = 'string' AND p_run ->> 'llm_error' ~ '^[A-Z_]{1,64}$'))
        AND public.fn_setting_is_object(p_run -> 'versions', ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy', 'llm'],
                                        ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy'])
        AND public.fn_is_number_map(p_run #> '{versions,policy}')
        AND NOT EXISTS (
            SELECT FROM unnest(ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'llm']) AS v(name)
            WHERE jsonb_typeof(p_run -> 'versions' -> v.name) NOT IN ('string', 'null') OR length(p_run -> 'versions' ->> v.name) > 200)
        AND CASE WHEN jsonb_typeof(p_run -> 'evidence') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_run -> 'evidence') AS e(chunk_id)
            WHERE jsonb_typeof(e.chunk_id) <> 'string' OR length(e.chunk_id #>> '{}') NOT BETWEEN 1 AND 128) END
        AND CASE WHEN jsonb_typeof(p_run -> 'attempts') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_run -> 'attempts') AS a(attempt) WHERE NOT coalesce(
                public.fn_setting_is_object(a.attempt,
                    ARRAY['attempt_no', 'query', 'strategy', 'is_fallback', 'reason_codes', 'hits', 'ms', 'judged', 'candidates'],
                    ARRAY['attempt_no', 'query', 'strategy', 'is_fallback', 'reason_codes', 'hits', 'ms', 'judged', 'candidates'])
                AND public.fn_setting_is_int(a.attempt -> 'attempt_no', 0, 9)
                AND public.fn_setting_is_choice(a.attempt -> 'query', ARRAY['question', 'rewritten', 'with_previous'])
                AND public.fn_setting_is_choice(a.attempt -> 'strategy', ARRAY['hybrid', 'graph_hybrid'])
                AND jsonb_typeof(a.attempt -> 'is_fallback') = 'boolean'
                AND jsonb_typeof(a.attempt -> 'reason_codes') = 'array'
                AND a.attempt ->> 'reason_codes' ~ '^\[("[A-Z_]{1,64}"(, )?)*\]$'
                AND public.fn_is_number_map(a.attempt -> 'hits') AND public.fn_is_number_map(a.attempt -> 'ms')
                AND public.fn_setting_is_object(a.attempt -> 'judged', ARRAY['lacking', 'chunks', 'pieces'], ARRAY['lacking', 'chunks', 'pieces'])
                AND jsonb_typeof(a.attempt #> '{judged,lacking}') = 'boolean' AND jsonb_typeof(a.attempt #> '{judged,chunks}') = 'number'
                AND CASE WHEN jsonb_typeof(a.attempt #> '{judged,pieces}') = 'array' THEN NOT EXISTS (
                    SELECT FROM jsonb_array_elements(a.attempt #> '{judged,pieces}') AS j(piece) WHERE NOT coalesce(
                        public.fn_setting_is_object(j.piece, ARRAY['piece', 'value', 'min'], ARRAY['piece', 'value', 'min'])
                        AND jsonb_typeof(j.piece -> 'piece') = 'string' AND j.piece ->> 'piece' ~ '^[a-z][a-z0-9_]{0,63}$'
                        AND jsonb_typeof(j.piece -> 'value') IN ('number', 'boolean', 'null')
                        AND jsonb_typeof(j.piece -> 'min') IN ('number', 'null'), false)) END
                AND CASE WHEN jsonb_typeof(a.attempt -> 'candidates') = 'array' THEN NOT EXISTS (
                    SELECT FROM jsonb_array_elements(a.attempt -> 'candidates') AS c(chunk) WHERE NOT coalesce(
                        jsonb_typeof(c.chunk -> 'chunk_id') = 'string' AND length(c.chunk ->> 'chunk_id') BETWEEN 1 AND 128
                        AND (c.chunk -> 'grade' = 'null' OR public.fn_setting_is_choice(c.chunk -> 'grade', ARRAY['A', 'B', 'C', 'D']))
                        AND public.fn_is_number_map(c.chunk - ARRAY['chunk_id', 'grade']), false)) END, false)) END, false)
$$;
