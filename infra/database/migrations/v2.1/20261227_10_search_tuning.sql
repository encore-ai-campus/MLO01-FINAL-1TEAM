-- CHECK constraints for two setting keys. Same judgement as the application models; the integration test
-- test_system_setting_checks.py compares both on generated values. Every item is required in both.
-- 1. search_tuning (rag_shared/policy_settings/search_tuning.py): how many candidates a search takes, how they are merged and how much
--    is shown. No search answers before min_ms, so that the time does not tell which words hidden documents hold. The
--    index is read in score order and chunks the reader may not see are skipped one by one: a question with more than 30 common words
--    that only hidden documents hold takes 230 to 298 ms with 37,677 chunks, and longer in proportion to the chunks. So min_ms cannot go
--    below 300. candidates.keyword (30) and expansion.tokens (20) stop at the agreed values.
--    A weight of 0 switches a channel off; the question itself (keyword, vector) cannot be switched off.
-- 2. pack_gate (rag_shared/policy_settings/pack_gate.py): what the evaluation of a pack must reach before the pack is switched.
--    Leaks and mixed laws are not here: any of them always stops the switch.
-- Adds three functions and two constraints. No table, column, row or grant on a table changes.
-- Release order: this increment, one new API instance, save the values the company had in its environment, then the other instances.
-- The API, the intake application and the worker of this release do not start while one of the 25 old environment variables is left.
-- Undo: an older application ignores both rows and uses its environment variables, whose defaults are 20 keyword candidates, 20 vector
-- candidates and 20 results. Write the values of a company that changed them there first. The rows and these constraints may stay.
-- If a stored row already fails a check the migration stops and names the key (never the value). Safe to run twice.

DO $search_tuning_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The search tuning checks require public.system_setting to be owned by the migration role';
    END IF;
END;
$search_tuning_contract$;

-- A number from 0.01 to 10, or 0 where p_off allows it.
CREATE OR REPLACE FUNCTION public.fn_setting_is_weight(p_value JSONB, p_off BOOLEAN)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(p_value) = 'number'
                THEN p_value::numeric BETWEEN 0.01 AND 10 OR (p_off AND p_value::numeric = 0)
                ELSE false END
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_search_tuning(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    parts CONSTANT TEXT[] := ARRAY['candidates', 'fusion', 'expansion', 'graph', 'display', 'min_ms'];
    found CONSTANT TEXT[] := ARRAY['keyword', 'vector', 'results'];
    weights CONSTANT TEXT[] := ARRAY['rrf_k', 'keyword', 'vector', 'graph', 'expansion', 'related_documents'];
    widening CONSTANT TEXT[] := ARRAY['mode', 'concepts', 'tokens'];
    steps CONSTANT TEXT[] := ARRAY['seed_documents', 'hops'];
    shown CONSTANT TEXT[] := ARRAY['snippet_chars', 'snippets_per_document', 'references', 'related_laws', 'hidden_notices'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, parts, parts)
        AND public.fn_setting_is_int(p_value -> 'min_ms', 300, 1000)
        AND public.fn_setting_is_object(p_value -> 'candidates', found, found)
        AND public.fn_setting_is_int(p_value #> '{candidates,keyword}', 5, 30)
        AND public.fn_setting_is_int(p_value #> '{candidates,vector}', 5, 100)
        AND public.fn_setting_is_int(p_value #> '{candidates,results}', 10, 100)
        AND public.fn_setting_is_object(p_value -> 'fusion', weights, weights)
        AND public.fn_setting_is_int(p_value #> '{fusion,rrf_k}', 1, 1000)
        AND public.fn_setting_is_weight(p_value #> '{fusion,keyword}', false)
        AND public.fn_setting_is_weight(p_value #> '{fusion,vector}', false)
        AND public.fn_setting_is_weight(p_value #> '{fusion,graph}', true)
        AND public.fn_setting_is_weight(p_value #> '{fusion,expansion}', true)
        AND public.fn_setting_is_weight(p_value #> '{fusion,related_documents}', true)
        AND public.fn_setting_is_object(p_value -> 'expansion', widening, widening)
        AND public.fn_setting_is_choice(p_value #> '{expansion,mode}', ARRAY['off', 'flat', 'hierarchical'])
        AND public.fn_setting_is_int(p_value #> '{expansion,concepts}', 1, 20)
        AND public.fn_setting_is_int(p_value #> '{expansion,tokens}', 1, 20)
        AND public.fn_setting_is_object(p_value -> 'graph', steps, steps)
        AND public.fn_setting_is_int(p_value #> '{graph,seed_documents}', 1, 10)
        AND public.fn_setting_is_int(p_value #> '{graph,hops}', 1, 5)
        AND public.fn_setting_is_object(p_value -> 'display', shown, shown)
        AND public.fn_setting_is_int(p_value #> '{display,snippet_chars}', 50, 1000)
        AND public.fn_setting_is_int(p_value #> '{display,snippets_per_document}', 1, 5)
        AND public.fn_setting_is_int(p_value #> '{display,references}', 0, 20)
        AND public.fn_setting_is_int(p_value #> '{display,related_laws}', 0, 10)
        AND public.fn_setting_is_int(p_value #> '{display,hidden_notices}', 0, 10),
        false);
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_pack_gate(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['recall_at_5', 'citation_precision', 'evaluation_days'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND public.fn_setting_is_ratio(p_value -> 'recall_at_5')
        AND public.fn_setting_is_ratio(p_value -> 'citation_precision')
        AND public.fn_setting_is_int(p_value -> 'evaluation_days', 1, 90),
        false);
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_weight(JSONB, BOOLEAN), public.fn_check_setting_search_tuning(JSONB),
    public.fn_check_setting_pack_gate(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_weight(JSONB, BOOLEAN), public.fn_check_setting_search_tuning(JSONB),
    public.fn_check_setting_pack_gate(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_search_tuning,
    DROP CONSTRAINT IF EXISTS chk_system_setting_pack_gate,
    ADD CONSTRAINT chk_system_setting_search_tuning CHECK (
        setting_key <> 'search_tuning' OR coalesce(public.fn_check_setting_search_tuning(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_pack_gate CHECK (
        setting_key <> 'pack_gate' OR coalesce(public.fn_check_setting_pack_gate(setting_value), false)) NOT VALID;
DO $setting_validate$
DECLARE
    v_key TEXT;
BEGIN
    FOREACH v_key IN ARRAY ARRAY['search_tuning', 'pack_gate'] LOOP
        EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
    END LOOP;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix that row through the policy API or by hand, then re-run', v_key;
END;
$setting_validate$;
