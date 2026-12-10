-- Run on the verified restore and in the live migration transaction, as the administrator.
ALTER TABLE public.law_chunk OWNER TO rag_db_migrator;
ALTER FUNCTION public.update_updated_at_column() OWNER TO rag_db_migrator;
ALTER FUNCTION public.tsv_to_text(tsvector) OWNER TO rag_db_migrator;

CREATE SCHEMA IF NOT EXISTS api_rate AUTHORIZATION rag_db_migrator;
DO $ownership$
BEGIN
    IF (SELECT nspowner FROM pg_catalog.pg_namespace WHERE nspname = 'api_rate') <> 'rag_db_migrator'::regrole THEN
        RAISE EXCEPTION 'The existing api_rate schema is not owned by rag_db_migrator';
    END IF;
END;
$ownership$;
REVOKE ALL ON SCHEMA api_rate FROM PUBLIC;
GRANT USAGE ON SCHEMA api_rate TO rag_app, rag_pipeline, rag_batch;
