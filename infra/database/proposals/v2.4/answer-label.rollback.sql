-- Undo 20261228_04. Not needed to go back to an older application: it does not read or write these columns.
-- Run only after the API is back on the older release. The labels of the reviewers are deleted; the reports stay.
DROP FUNCTION IF EXISTS public.fn_answer_candidates(TEXT);
ALTER TABLE public.answer_feedback DROP COLUMN IF EXISTS evidence_label, DROP COLUMN IF EXISTS useful_chunk_ids,
    DROP COLUMN IF EXISTS labeled_by, DROP COLUMN IF EXISTS labeled_at;
