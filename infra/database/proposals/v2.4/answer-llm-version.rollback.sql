-- Undo 20261231_07, as the migration role and in one transaction. First put back the older applications: a newer one names the LLM in every
-- record, and from here on the database refuses that. If a newer one has to stay, store answer_record with mode off first.
-- The names of the LLM are taken out of the rows. With them a waiting row could not be moved to answer_run when feedback comes, and a
-- restored dump would not load. The other items of those rows stay.
-- Order when undoing more than one: this file before answer-record.rollback.sql (20261226_04), which stops while this increment is in place.
-- With event streaming on, the changed rows of answer_run are sent once more and land in the lake under the day of the undo, so those
-- answers stay there for answer_record.keep_days counted from that day.
-- The row 20261231_07 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- (and only when it is the last one):
--   DELETE FROM db_release.migration_history WHERE version = '20261231_07';
LOCK TABLE public.answer_run, public.answer_pending IN SHARE ROW EXCLUSIVE MODE;  -- no record with a name comes in between
UPDATE public.answer_run SET run = run #- '{versions,llm}' WHERE run -> 'versions' ? 'llm';
UPDATE public.answer_pending SET run = run #- '{versions,llm}' WHERE run -> 'versions' ? 'llm';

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
        AND public.fn_setting_is_object(p_run -> 'versions', ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy'],
                                        ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy'])
        AND public.fn_is_number_map(p_run #> '{versions,policy}')
        AND NOT EXISTS (
            SELECT FROM unnest(ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data']) AS v(name)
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
