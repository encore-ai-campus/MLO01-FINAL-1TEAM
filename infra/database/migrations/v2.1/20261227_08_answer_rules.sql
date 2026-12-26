-- CHECK constraints for two setting keys. Same judgement as the application models; the integration test
-- test_system_setting_checks.py compares both on generated values.
-- 1. answer_evidence (rag_shared/policy_settings/answer_evidence.py): how much evidence an answer needs. The three agreed conditions
--    are always looked at, so a limit of 0 is refused: it would switch a condition off. "checks" holds what a company adds; asking for
--    more documents than evidence_chunks is refused because no answer could ever pass. A new kind of check needs a new increment.
-- 2. answer_texts (rag_shared/policy_settings/answer_texts.py): the sentences shown with answers, searches and refused documents.
--    Every item may be missing (the application default is used). A sentence is one trimmed line of at most 500 characters. Braces are
--    accepted only as the exact {name} agreed for that sentence: format syntax such as {title:>9999999} would take memory on every
--    request. Whether a department of legal_disclaimer exists is asked by the policy API, not here: a CHECK reads no other table.
-- Adds four functions and two constraints. No table, column, row or grant on a table changes.
-- Release order: this increment, then every API instance, then save a value. The API of this release does not start while one of the
-- seven old environment variables (INSUFFICIENT_*, R3_*, QA_EVIDENCE_CHUNKS) or a sentence in the file of RULES_PATH is left.
-- Undo: an older application ignores both rows and answers with its environment variables. Write the limits of a stricter company there
-- first. The rows and these constraints may stay.
-- If a stored row already fails a check the migration stops and names the key (never the value). Safe to run twice.

DO $answer_rules_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The answer rule checks require public.system_setting to be owned by the migration role';
    END IF;
END;
$answer_rules_contract$;

-- A number above 0 and at most 1. The lower limit is the smallest number the application can hold: anything smaller is read as 0.
CREATE OR REPLACE FUNCTION public.fn_setting_is_ratio(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN jsonb_typeof(p_value) = 'number' THEN p_value::numeric BETWEEN 5e-324 AND 1 ELSE false END
$$;

-- One trimmed line in which braces appear only as {name} for a name in p_slots, and {p_needed} at least once (NULL = nothing needed).
CREATE OR REPLACE FUNCTION public.fn_setting_is_sentence(p_value JSONB, p_needed TEXT DEFAULT NULL, p_slots TEXT[] DEFAULT '{}')
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT public.fn_setting_is_trimmed(p_value, 500)
       AND (p_value #>> '{}') !~ '[\u0001-\u001f\u007f-\u009f\u2028\u2029]'
       AND (p_needed IS NULL OR strpos(p_value #>> '{}', '{' || p_needed || '}') > 0)
       AND CASE WHEN p_slots = '{}' THEN p_value #>> '{}'
                ELSE regexp_replace(p_value #>> '{}', '\{(' || array_to_string(p_slots, '|') || ')\}', '', 'g') END !~ '[{}]'
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_answer_evidence(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['evidence_chunks', 'similarity_min', 'followup_min', 'coverage', 'checks'];
    v_cover JSONB := p_value -> 'coverage';
    v_check JSONB;
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND public.fn_setting_is_int(p_value -> 'evidence_chunks', 1, 5)
        AND public.fn_setting_is_ratio(p_value -> 'similarity_min')
        AND public.fn_setting_is_ratio(p_value -> 'followup_min')
        AND public.fn_setting_is_object(v_cover, ARRAY['chunks', 'min', 'procedure'], ARRAY['chunks', 'min'])
        AND public.fn_setting_is_int(v_cover -> 'chunks', 1, 20)
        AND public.fn_setting_is_ratio(v_cover -> 'min')
        AND (coalesce(v_cover -> 'procedure', 'null') = 'null'
             OR (public.fn_setting_is_object(v_cover -> 'procedure', ARRAY['one', 'joined'], ARRAY['one', 'joined'])
                 AND public.fn_setting_is_ratio(v_cover #> '{procedure,one}')
                 AND public.fn_setting_is_ratio(v_cover #> '{procedure,joined}')))
        AND jsonb_typeof(p_value -> 'checks') = 'array', false) THEN
        RETURN false;
    END IF;
    FOR v_check IN SELECT value FROM jsonb_array_elements(p_value -> 'checks') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_check, ARRAY['piece', 'min'], ARRAY['piece', 'min'])
            AND public.fn_setting_is_choice(v_check -> 'piece', ARRAY['official_documents', 'distinct_documents'])
            AND public.fn_setting_is_int(v_check -> 'min', CASE v_check ->> 'piece' WHEN 'distinct_documents' THEN 2 ELSE 1 END,
                                         (p_value ->> 'evidence_chunks')::int), false) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN (SELECT count(*) = count(DISTINCT value -> 'piece') FROM jsonb_array_elements(p_value -> 'checks'));
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_answer_texts(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    guides CONSTANT TEXT[] := ARRAY['approval', 'corporate_card', 'customer_case', 'year_end_tax', 'payroll', 'attendance', 'default'];
    v_law JSONB;
    v_guides JSONB;
BEGIN
    IF NOT public.fn_setting_is_object(p_value, ARRAY['insufficient', 'cooperation_request', 'standard_template_header', 'scheduled_revision',
                                                      'legal_disclaimer', 'personal_guides']) THEN
        RETURN false;
    END IF;
    v_law := coalesce(p_value -> 'legal_disclaimer', '{}');
    v_guides := coalesce(p_value -> 'personal_guides', '{}');
    IF NOT (public.fn_setting_is_object(v_law, ARRAY['text', 'depts']) AND public.fn_setting_is_object(v_guides, guides)) THEN
        RETURN false;
    END IF;
    RETURN coalesce(
        (NOT p_value ? 'insufficient' OR public.fn_setting_is_sentence(p_value -> 'insufficient'))
        AND (NOT p_value ? 'cooperation_request'
             OR public.fn_setting_is_sentence(p_value -> 'cooperation_request', 'dept_name', ARRAY['dept_name', 'dept_owner']))
        AND (NOT p_value ? 'standard_template_header'
             OR public.fn_setting_is_sentence(p_value -> 'standard_template_header', 'title', ARRAY['title']))
        AND (NOT p_value ? 'scheduled_revision'
             OR public.fn_setting_is_sentence(p_value -> 'scheduled_revision', 'effective_from', ARRAY['effective_from']))
        AND (NOT v_law ? 'text' OR public.fn_setting_is_sentence(v_law -> 'text'))
        AND (NOT v_law ? 'depts' OR v_law -> 'depts' = '[]'
             OR (public.fn_setting_is_codes(v_law -> 'depts', 32) AND NOT v_law -> 'depts' ? '*'))
        AND NOT EXISTS (SELECT FROM jsonb_each(v_guides) AS g(name, sentence) WHERE NOT coalesce(public.fn_setting_is_sentence(g.sentence), false)),
        false);
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_ratio(JSONB), public.fn_setting_is_sentence(JSONB, TEXT, TEXT[]),
    public.fn_check_setting_answer_evidence(JSONB), public.fn_check_setting_answer_texts(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_ratio(JSONB), public.fn_setting_is_sentence(JSONB, TEXT, TEXT[]),
    public.fn_check_setting_answer_evidence(JSONB), public.fn_check_setting_answer_texts(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_answer_evidence,
    DROP CONSTRAINT IF EXISTS chk_system_setting_answer_texts,
    ADD CONSTRAINT chk_system_setting_answer_evidence CHECK (
        setting_key <> 'answer_evidence' OR coalesce(public.fn_check_setting_answer_evidence(setting_value), false)) NOT VALID,
    ADD CONSTRAINT chk_system_setting_answer_texts CHECK (
        setting_key <> 'answer_texts' OR coalesce(public.fn_check_setting_answer_texts(setting_value), false)) NOT VALID;
DO $setting_validate$
DECLARE
    v_key TEXT;
BEGIN
    FOREACH v_key IN ARRAY ARRAY['answer_evidence', 'answer_texts'] LOOP
        EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
    END LOOP;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: %. Fix that row through the policy API or by hand, then re-run', v_key;
END;
$setting_validate$;
