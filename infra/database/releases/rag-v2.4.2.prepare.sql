-- Only the reviewed batch may transfer the existing review table to the migrator.
DO $ownership$
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.pipeline_job_result'::regclass
                      AND relkind = 'r' AND relowner = 'rag_db_migrator'::regrole)
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.review_task'::regclass
                      AND relkind = 'r' AND relowner IN ('postgres'::regrole, 'rag_db_migrator'::regrole))
    THEN
        RAISE EXCEPTION 'Unexpected DB01 grant batch target or table owner';
    END IF;

    IF EXISTS (SELECT FROM pg_class WHERE oid = 'public.review_task'::regclass
               AND relowner = 'postgres'::regrole) THEN
        ALTER TABLE public.review_task OWNER TO rag_db_migrator;
    END IF;
END;
$ownership$;
