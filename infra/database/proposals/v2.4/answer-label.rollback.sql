-- Undo 20261228_04. Not needed to go back to an older application: it does not read or write these columns.
-- Order when undoing more than one: training-data (06), model-gate (05), answer-label (04), model-artifact (03).
-- Run only after the API is back on the older release. The labels of the reviewers are deleted; the reports stay.
-- Stops while 06 is in place: the nightly purge of 06 reads evidence_label and would fail every night.
DO $undo_order$
BEGIN
    IF to_regprocedure('public.fn_training_answers()') IS NOT NULL THEN
        RAISE EXCEPTION 'Undo 20261228_06 first (training-data.rollback.sql): its purge of answer_run reads the columns dropped here';
    END IF;
END;
$undo_order$;
DROP FUNCTION IF EXISTS public.fn_answer_candidates(TEXT);
ALTER TABLE public.answer_feedback DROP COLUMN IF EXISTS evidence_label, DROP COLUMN IF EXISTS useful_chunk_ids,
    DROP COLUMN IF EXISTS labeled_by, DROP COLUMN IF EXISTS labeled_at;
