-- The job purge_offboarded of rag_pipeline compares documents with the e-mail address, employee number and login name of people who
-- left (16th reply, line 249; 17th reply, line 60). Only an administrator can give that right for sure: the owner of user_account differs.
-- The columns are named one by one. password_hash stays unreadable.
DO $grant$
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.user_account'::regclass
                      AND relkind = 'r' AND relowner IN ('postgres'::regrole, 'rag_db_migrator'::regrole))
    THEN
        RAISE EXCEPTION 'Unexpected DB01 offboarding target or user_account owner';
    END IF;
    GRANT SELECT (user_id, login_id, email, employee_no, status) ON public.user_account TO rag_pipeline;
    IF has_column_privilege('rag_pipeline', 'public.user_account', 'password_hash', 'SELECT') THEN
        RAISE EXCEPTION 'rag_pipeline must not read user_account.password_hash';
    END IF;
END;
$grant$;
