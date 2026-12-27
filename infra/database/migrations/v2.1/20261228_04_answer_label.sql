-- What a reviewer says about the evidence of an answer, for training a model later. Kept in the report row, like the rest of the handling.
-- 1. answer_feedback: evidence_label (was the evidence enough), useful_chunk_ids (which candidates held the answer; NULL is not told,
--    an empty list is none of them; an empty string says "none of those shown to me", when some
--    candidates were not shown to that reviewer; chunks beside it were picked by another), labeled_by and labeled_at. Without a label the other three are empty.
-- 2. fn_answer_candidates(): the chunk numbers an answer chose from, of the last search first. Only for an answer that a report is
--    about. rag_app still cannot read answer_run. The application shows and takes only the ones the reviewer may open.
-- Service accounts: rag_app may UPDATE the four columns and call the function. Nothing else changes.
-- Release order: this increment, then the API: the API reads the new columns when it opens a report.
-- Undo: infra/database/proposals/v2.4/answer-label.rollback.sql
DO $answer_label_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class c
        WHERE (c.oid = 'public.answer_feedback'::regclass
               OR c.oid IN (SELECT inhrelid FROM pg_catalog.pg_inherits WHERE inhparent = 'public.answer_feedback'::regclass))
          AND c.relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role must own public.answer_feedback and its partitions';
    END IF;
END;
$answer_label_contract$;

ALTER TABLE public.answer_feedback
    ADD COLUMN IF NOT EXISTS evidence_label TEXT,
    ADD COLUMN IF NOT EXISTS useful_chunk_ids TEXT[],
    ADD COLUMN IF NOT EXISTS labeled_by UUID REFERENCES public.user_account (user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS labeled_at TIMESTAMPTZ,
    DROP CONSTRAINT IF EXISTS chk_answer_feedback_evidence_label,
    DROP CONSTRAINT IF EXISTS chk_answer_feedback_useful_chunk_ids,
    DROP CONSTRAINT IF EXISTS chk_answer_feedback_label_parts,
    ADD CONSTRAINT chk_answer_feedback_evidence_label CHECK (evidence_label IN ('sufficient', 'insufficient', 'partial', 'conflict')),
    ADD CONSTRAINT chk_answer_feedback_useful_chunk_ids CHECK (
        cardinality(useful_chunk_ids) <= 100 AND array_position(useful_chunk_ids, NULL) IS NULL),
    ADD CONSTRAINT chk_answer_feedback_label_parts CHECK (
        CASE WHEN evidence_label IS NULL THEN useful_chunk_ids IS NULL AND labeled_by IS NULL AND labeled_at IS NULL ELSE labeled_at IS NOT NULL END);
GRANT UPDATE (evidence_label, useful_chunk_ids, labeled_by, labeled_at) ON public.answer_feedback TO rag_app;

CREATE OR REPLACE FUNCTION public.fn_answer_candidates(p_trace_id TEXT)
RETURNS TABLE (chunk_id TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT c.value ->> 'chunk_id'
    FROM public.answer_run r
    CROSS JOIN LATERAL jsonb_array_elements(r.run -> 'attempts') WITH ORDINALITY AS a
    CROSS JOIN LATERAL jsonb_array_elements(a.value -> 'candidates') WITH ORDINALITY AS c
    WHERE r.trace_id = p_trace_id AND EXISTS (SELECT FROM public.answer_feedback f WHERE f.trace_id = p_trace_id)
    GROUP BY 1
    ORDER BY min(c.ordinality - 1000 * a.ordinality)
$$;
REVOKE ALL ON FUNCTION public.fn_answer_candidates(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_answer_candidates(TEXT) TO rag_app;
