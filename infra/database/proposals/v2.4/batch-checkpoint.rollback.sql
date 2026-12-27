-- Undo 20261228_02. Only after PIPE is back on a release without the archive job (archive_quarters): that job could not record a quarter.
-- The recorded rows stay.
REVOKE INSERT, UPDATE ON public.pipeline_checkpoint FROM rag_batch;
