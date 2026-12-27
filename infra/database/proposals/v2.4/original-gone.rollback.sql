-- Undo 20261227_11. Run it as the migration role. The column stays on purpose: without it nobody knows any more which originals are lost.
-- An application of this release keeps reading it. An older worker does not: it does not start while an original of the ten newest published
-- versions is missing, and it skips the next upload of a document whose original is lost.
REVOKE UPDATE (original_gone_at) ON public.document_intake FROM rag_pipeline;
