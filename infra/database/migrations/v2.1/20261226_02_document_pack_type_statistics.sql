-- Planner statistics only: how often each business pack holds each document type. PostgreSQL otherwise treats the two
-- columns as independent, expects far fewer documents than a keyword search will read, and scores every matching chunk
-- instead of reading the index in order. No table, column or privilege depends on it, and no code or image check asks for it.
-- ANALYZE fills the statistics, so document is analyzed here; autovacuum keeps them current afterwards.
-- To take this out before a deployment, revert the commit that added this file. After a deployment the file must stay
-- (applied migrations are checked against the history); add a new increment with this statement instead:
-- UNDO: DROP STATISTICS IF EXISTS public.st_document_pack_type;
DO $document_owner$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document'::regclass AND relowner = current_user::regrole) THEN
        RAISE EXCEPTION 'Migration role % must own public.document', current_user;
    END IF;
END;
$document_owner$;

CREATE STATISTICS IF NOT EXISTS public.st_document_pack_type (mcv) ON knowledge_pack, doc_type FROM public.document;
ANALYZE public.document;
