-- Training data for a model: which answers may be read for it, and how long they stay.
-- 1. A CHECK for system_setting training_data (rag_shared/policy_settings/training_data.py): enabled or not. Not stored means off.
--    test_system_setting_checks.py compares both.
-- 2. fn_training_answers(): the answers a reviewer labeled, for the job build_training_data. Nothing while the company has it off. No
--    trace number, no report number, no user and no chunk or document number, and the rows come in an order that the audit log cannot
--    give: rag_pipeline reads the audit log, and any of these would join a person to a question (the set of documents of an answer is
--    nearly always its own). So numbers and order do not join them. What still can: searching again with the text of the question finds
--    the same documents, and versions says when the documents last changed, which narrows when it was asked. That is accepted, because
--    groups of alike questions need the text; it is off until the company turns it on. candidates are those of the last
--    search, numbers only. useful is true for a chunk the reviewer picked, false only when the reviewer said that none of them held the
--    answer (an empty list), and null otherwise: not picked is not "wrong". levels are the grades found among all candidates of all
--    searches, then and now, once each; null is a grade nobody knows. The question is returned only so that the job can put alike
--    questions into one group; the job does not write it. An answer reported twice comes once, with the newest label. golden is true
--    when a report of that answer, or of the very same question, is a Golden QA candidate: what is measured with is not taught.
-- 3. fn_purge_answer_runs(): while it is on, labeled answers are not deleted after keep_days. Switched off, they go the next night. The
--    label lives in the report, so when the quarter of the report leaves the database the answer goes too.
-- Service accounts: rag_pipeline may call the new function. It still cannot read answer_run or answer_feedback.
-- Release order: this increment, then the API and PIPE. Undo: infra/database/proposals/v2.4/training-data.rollback.sql
DO $training_data_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The training data check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$training_data_contract$;

CREATE OR REPLACE FUNCTION public.fn_training_answers()
RETURNS TABLE (question TEXT, evidence_label TEXT, golden BOOLEAN, strategy TEXT, is_fallback BOOLEAN, levels TEXT[], candidates JSONB, versions JSONB)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    WITH measured AS (
        SELECT g.trace_id, g.query_text FROM public.answer_feedback g WHERE g.is_golden_candidate
    )
    SELECT f.query_text, f.evidence_label,
           EXISTS (SELECT FROM measured m WHERE m.trace_id = f.trace_id) OR EXISTS (SELECT FROM measured m WHERE m.query_text = f.query_text),
           r.run #>> '{attempts,-1,strategy}', (r.run #>> '{attempts,-1,is_fallback}')::boolean,
           (SELECT array_agg(DISTINCT level.found)
            FROM jsonb_array_elements(r.run -> 'attempts') a
            CROSS JOIN LATERAL jsonb_array_elements(a.value -> 'candidates') c
            LEFT JOIN public.document d ON d.doc_id = split_part(c.value ->> 'chunk_id', '::', 1)
            CROSS JOIN LATERAL (VALUES (c.value ->> 'grade'), (d.security_level::text)) AS level(found)),
           (SELECT coalesce(jsonb_agg(jsonb_build_object(
                       'handed', r.run -> 'evidence' ? (c.value ->> 'chunk_id'),
                       'useful', CASE WHEN f.useful_chunk_ids = '{}' THEN false WHEN c.value ->> 'chunk_id' = ANY (f.useful_chunk_ids) THEN true END,
                       'bm25', c.value -> 'bm25', 'keyword_rank', c.value -> 'keyword_rank', 'cosine', c.value -> 'cosine',
                       'vector_rank', c.value -> 'vector_rank', 'graph_rank', c.value -> 'graph_rank', 'rrf', c.value -> 'rrf') ORDER BY c.ordinality), '[]')
            FROM jsonb_array_elements(r.run #> '{attempts,-1,candidates}') WITH ORDINALITY AS c),
           r.run -> 'versions'
    FROM (SELECT DISTINCT ON (l.trace_id) l.trace_id, l.query_text, l.evidence_label, l.useful_chunk_ids
          FROM public.answer_feedback l
          WHERE l.evidence_label IS NOT NULL AND l.trace_id IS NOT NULL
          ORDER BY l.trace_id, l.labeled_at DESC, l.feedback_id) f
    JOIN public.answer_run r ON r.trace_id = f.trace_id
    WHERE jsonb_array_length(r.run -> 'attempts') > 0
      AND (SELECT s.setting_value -> 'enabled' = 'true' FROM public.system_setting s WHERE s.setting_key = 'training_data')
    ORDER BY md5(f.query_text), md5(r.run::text)
$$;
REVOKE ALL ON FUNCTION public.fn_training_answers() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_training_answers() TO rag_pipeline;

CREATE OR REPLACE FUNCTION public.fn_purge_answer_runs()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_keep_labeled BOOLEAN := coalesce((SELECT setting_value -> 'enabled' = 'true' FROM public.system_setting WHERE setting_key = 'training_data'), false);
    v_deleted INT;
BEGIN
    DELETE FROM public.answer_run r WHERE r.answered_at < now() - make_interval(days => coalesce(
        (SELECT (setting_value ->> 'keep_days')::int FROM public.system_setting WHERE setting_key = 'answer_record'), 90))
      AND NOT (v_keep_labeled AND EXISTS (
          SELECT FROM public.answer_feedback f WHERE f.trace_id = r.trace_id AND f.evidence_label IS NOT NULL));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_training_data,
    ADD CONSTRAINT chk_system_setting_training_data CHECK (
        setting_key <> 'training_data' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['enabled'], ARRAY['enabled'])
            AND jsonb_typeof(setting_value -> 'enabled') = 'boolean', false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_training_data;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: training_data. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
