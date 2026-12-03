\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';

DO $check$
DECLARE
    reader oid := to_regrole('rag_teamdev_read');
    view_owner oid := to_regrole('rag_teamdev_view_owner');
BEGIN
    IF current_database() <> 'rag_v21_ro_ci' OR reader IS NULL OR view_owner IS NULL THEN
        RAISE EXCEPTION 'Unexpected reader fixture';
    END IF;
    IF EXISTS (
        SELECT FROM pg_roles
        WHERE oid IN (reader, view_owner)
          AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
    ) OR EXISTS (
        SELECT FROM pg_auth_members WHERE member IN (reader, view_owner) OR roleid = view_owner
    ) THEN
        RAISE EXCEPTION 'Unexpected role attributes or reachable privileges';
    END IF;
    IF has_database_privilege(reader, current_database(), 'CREATE,TEMP')
       OR EXISTS (SELECT FROM pg_namespace WHERE has_schema_privilege(reader, oid, 'CREATE')) THEN
        RAISE EXCEPTION 'Reader can create objects';
    END IF;
    IF EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')
          AND (has_table_privilege(reader,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
               OR has_any_column_privilege(reader,c.oid,'SELECT,INSERT,UPDATE,REFERENCES'))
          AND NOT EXISTS (
              SELECT FROM pg_depend d
              WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e'
          )
    ) THEN
        RAISE EXCEPTION 'Reader has direct application table or column privileges';
    END IF;
    IF EXISTS (
        SELECT FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname IN ('public','teamdev_read')
          AND has_sequence_privilege(reader,s.seqrelid,'USAGE,SELECT,UPDATE')
    ) OR EXISTS (
        SELECT FROM pg_proc f JOIN pg_namespace n ON n.oid=f.pronamespace
        WHERE f.prosecdef AND n.nspname IN ('public','teamdev_read')
          AND has_schema_privilege(reader,n.oid,'USAGE') AND has_function_privilege(reader,f.oid,'EXECUTE')
    ) THEN
        RAISE EXCEPTION 'Reader can use sequences or elevated routines; review individually';
    END IF;
    IF (
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='teamdev_read' AND c.relkind='v' AND c.relowner=view_owner
          AND c.relname IN ('active_department_codes','public_document_counts')
          AND c.reloptions @> ARRAY['security_barrier=true']
          AND has_table_privilege(reader,c.oid,'SELECT')
          AND NOT has_table_privilege(reader,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,MAINTAIN')
    ) <> 2 THEN
        RAISE EXCEPTION 'Reader view policy mismatch';
    END IF;
END
$check$;
ROLLBACK;
