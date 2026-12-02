\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '3s';
SELECT current_database(), current_setting('server_version'), current_setting('TimeZone'),
       current_setting('shared_preload_libraries');
SELECT extname, extversion FROM pg_extension ORDER BY extname;
SELECT pg_database_size(current_database()) AS database_bytes;
SELECT n.nspname, c.relname, c.relkind, c.relispartition
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f') ORDER BY 1,2;
SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1,2;
SELECT routine_name FROM information_schema.routines
WHERE specific_schema='public' AND routine_type='FUNCTION' ORDER BY 1;
SELECT format('SELECT %L AS table_name, count(*) AS rows FROM public.%I;', c.relname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='public' AND c.relkind IN ('r','p') AND NOT c.relispartition
  AND c.relname IN ('departments','users','auth_audit_logs','documents','document_versions',
                    'chunks','ontology_concepts','answer_feedbacks')
ORDER BY c.relname
\gexec
SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
FROM pg_roles WHERE rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') ORDER BY 1;
SELECT member.rolname, parent.rolname, m.inherit_option, m.set_option, m.admin_option
FROM pg_auth_members m JOIN pg_roles member ON member.oid=m.member
JOIN pg_roles parent ON parent.oid=m.roleid
WHERE member.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
   OR parent.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') ORDER BY 1,2;
SELECT rp.rolname, c.relname,
       has_table_privilege(rp.oid,c.oid,'SELECT') AS can_select,
       has_table_privilege(rp.oid,c.oid,'INSERT') AS can_insert,
       has_table_privilege(rp.oid,c.oid,'UPDATE') AS can_update,
       has_table_privilege(rp.oid,c.oid,'DELETE') AS can_delete,
       has_table_privilege(rp.oid,c.oid,'TRUNCATE') AS can_truncate
FROM pg_roles rp CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE rp.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
  AND n.nspname='public' AND c.relkind IN ('r','p') AND NOT c.relispartition ORDER BY 1,2;
SELECT backend_type, usename, state, count(*) FROM pg_stat_activity
WHERE datname=current_database() AND pid<>pg_backend_pid()
GROUP BY 1,2,3 ORDER BY 1,2,3;
ROLLBACK;
