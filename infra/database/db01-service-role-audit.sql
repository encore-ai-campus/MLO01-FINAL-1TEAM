\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
DO $guard$
BEGIN
    IF current_database() <> 'rag_dev' THEN
        RAISE EXCEPTION 'Live role audit targets rag_dev only';
    END IF;
END
$guard$;

WITH expected(name) AS (
    VALUES ('rag_app'), ('rag_pipeline'), ('rag_batch'), ('rag_admin'), ('rag_monitor')
)
SELECT expected.name, r.oid IS NOT NULL AS present, r.rolcanlogin,
       r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls,
       has_database_privilege(r.oid,current_database(),'CONNECT') AS can_connect,
       has_schema_privilege(r.oid,'public','CREATE') AS can_create_in_public
FROM expected LEFT JOIN pg_roles r ON r.rolname=expected.name
ORDER BY expected.name;

SELECT source.rolname, target.rolname AS reachable_role,
       pg_has_role(source.oid,target.oid,'USAGE') AS inherits_privileges,
       pg_has_role(source.oid,target.oid,'SET') AS can_set_role
FROM pg_roles source CROSS JOIN pg_roles target
WHERE source.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
  AND source.oid<>target.oid
  AND (pg_has_role(source.oid,target.oid,'USAGE') OR pg_has_role(source.oid,target.oid,'SET'))
ORDER BY 1,2;

SELECT r.rolname, c.relname, a.attname,
       has_column_privilege(r.oid,c.oid,a.attnum,'SELECT') AS can_select,
       has_column_privilege(r.oid,c.oid,a.attnum,'UPDATE') AS can_update
FROM pg_roles r CROSS JOIN pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch')
  AND c.relnamespace='public'::regnamespace AND c.relname IN ('departments','documents','users')
  AND a.attnum>0 AND NOT a.attisdropped
  AND a.attname IN ('dept_code','is_active','ad_group_name','dept_owner','password_hash')
ORDER BY 1,2,3;
ROLLBACK;
