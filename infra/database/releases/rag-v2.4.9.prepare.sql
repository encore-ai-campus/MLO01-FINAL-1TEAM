-- fn_purge_law_chunks() runs as rag_db_migrator and reads law_reference, which the administrator owns.
-- Only an administrator can give that right; a database that already has it is left as it is.
DO $grant$
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.law_reference'::regclass
                      AND relkind = 'r' AND relowner IN ('postgres'::regrole, 'rag_db_migrator'::regrole))
    THEN
        RAISE EXCEPTION 'Unexpected DB01 law sync target or law_reference owner';
    END IF;
    IF NOT has_table_privilege('rag_db_migrator', 'public.law_reference', 'SELECT') THEN
        GRANT SELECT ON public.law_reference TO rag_db_migrator;
    END IF;
END;
$grant$;
