-- document_intake.original_gone_at: the original file of this intake is not in the store and nobody expects it there. It is set after a
-- person confirmed that the file is lost (python -m rag_pipeline.store_move gone, or a move with --accept-missing). The worker then starts
-- without that file, and the next upload of the document is published instead of being skipped. It is cleared when the file is back.
-- rag_pipeline may change this column and no other: the intake stays a ledger (boundary contract 4.12).
-- Release order: any. An application of this release reads a missing column as empty, and only the command that sets it asks for this
-- increment. An older application ignores the column.
-- Undo: proposals/v2.4/original-gone.rollback.sql. Safe to run twice.

DO $original_gone_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document_intake'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The original_gone_at column requires public.document_intake to be owned by the migration role';
    END IF;
END;
$original_gone_contract$;

ALTER TABLE public.document_intake ADD COLUMN IF NOT EXISTS original_gone_at TIMESTAMPTZ;
GRANT UPDATE (original_gone_at) ON public.document_intake TO rag_pipeline;
