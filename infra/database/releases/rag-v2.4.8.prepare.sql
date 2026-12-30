-- Only the reviewed batch may transfer the audit table and its partitions to the migrator.
-- fn_ensure_next_quarter_partitions() runs as rag_db_migrator and must own the parent to add a partition.
DO $ownership$
DECLARE
    v_part regclass;
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
       OR NOT EXISTS (SELECT FROM pg_proc WHERE oid = 'public.fn_ensure_next_quarter_partitions()'::regprocedure
                      AND prosecdef AND proowner = 'rag_db_migrator'::regrole)
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.answer_feedback'::regclass
                      AND relkind = 'p' AND relowner = 'rag_db_migrator'::regrole)
       OR NOT EXISTS (SELECT FROM pg_class WHERE oid = 'public.auth_audit_log'::regclass
                      AND relkind = 'p' AND relowner IN ('postgres'::regrole, 'rag_db_migrator'::regrole))
       OR EXISTS (SELECT FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                  WHERE i.inhparent = 'public.auth_audit_log'::regclass
                    AND (c.relkind <> 'r' OR c.relowner NOT IN ('postgres'::regrole, 'rag_db_migrator'::regrole)))
    THEN
        RAISE EXCEPTION 'Unexpected DB01 scheduled jobs target or audit table owner';
    END IF;

    FOR v_part IN
        SELECT c.oid::regclass FROM pg_class c
        WHERE c.relowner = 'postgres'::regrole
          AND (c.oid = 'public.auth_audit_log'::regclass
               OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass))
    LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO rag_db_migrator', v_part);
    END LOOP;
END;
$ownership$;
