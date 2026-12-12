-- v2.3 / revision 20. Store warning codes without raw PII.
ALTER TABLE public.document_intake ADD COLUMN warnings text[] NOT NULL DEFAULT '{}';
