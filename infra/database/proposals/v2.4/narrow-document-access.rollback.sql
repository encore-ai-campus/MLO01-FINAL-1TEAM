-- Undo 20261226_03. Put the API and the worker from before it back first: afterwards the newer API refuses requests that
-- would narrow a document (503), the newer worker fails such a job, and neither opens a document wider.
-- Documents that were narrowed keep their access. Which version was published last is lost: applying the increment again fills
-- in the documents that have a current version at that time. Closed documents and versions past their end date get the narrower
-- access when they are reactivated.
DROP TRIGGER IF EXISTS trg_document_last_published ON public.document;
DROP FUNCTION IF EXISTS public.fn_keep_last_published_version();
ALTER TABLE public.document DROP COLUMN IF EXISTS last_published_version_id;
DROP FUNCTION IF EXISTS public.fn_narrow_document_access(VARCHAR, TEXT, TEXT[]);
DROP FUNCTION IF EXISTS public.fn_access_within(TEXT, TEXT[], TEXT, TEXT[]);
