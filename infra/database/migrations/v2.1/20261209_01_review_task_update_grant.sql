-- Grant rag_app column-level UPDATE on public.review_task so document verification
-- and rejection can close open review tasks in the same transaction (boundary contract 1.6).
-- Prerequisite before running as rag_db_migrator:
--   ALTER TABLE public.review_task OWNER TO rag_db_migrator;

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        WHERE c.oid = pg_catalog.to_regclass('public.review_task')
          AND c.relowner = 'rag_db_migrator'::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.review_task before granting UPDATE to rag_app';
    END IF;
END;
$gate$;

GRANT UPDATE (status, decided_by, decision_note, decided_at)
ON public.review_task TO rag_app;
