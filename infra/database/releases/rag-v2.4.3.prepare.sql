-- Unpublished candidate. Only inside a reviewed DB01 release transaction.
DO $ownership$
BEGIN
 IF current_database() <> 'rag_v21_teamdev' OR session_user <> 'postgres' OR current_user <> 'postgres'
    OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
    OR NOT EXISTS (SELECT FROM pg_class WHERE oid='public.department'::regclass AND relkind='r'
                        AND relowner IN ('postgres'::regrole,'rag_db_migrator'::regrole))
    OR (SELECT count(*) FROM pg_class WHERE oid IN ('public.user_account'::regclass,
       'public.document'::regclass,'public.document_intake'::regclass,'public.pipeline_job'::regclass)
       AND relowner='rag_db_migrator'::regrole) <> 4
    OR NOT EXISTS (SELECT FROM pg_proc WHERE oid='public.update_updated_at_column()'::regprocedure
                   AND proowner='rag_db_migrator'::regrole) THEN
    RAISE EXCEPTION 'Unexpected migration target or prerequisite owner';
 END IF;
 IF EXISTS (SELECT FROM pg_class WHERE oid='public.department'::regclass AND relowner='postgres'::regrole) THEN
    ALTER TABLE public.department OWNER TO rag_db_migrator;
 END IF;
END;
$ownership$;
