-- Undo 20261226_03. Put the API and the worker from before it back first: afterwards the newer API refuses requests that
-- would narrow a document (503) and the newer worker fails such a job, and neither opens a document wider.
-- Documents that were narrowed keep their access.
DROP FUNCTION IF EXISTS public.fn_narrow_document_access(VARCHAR, TEXT, TEXT[]);
