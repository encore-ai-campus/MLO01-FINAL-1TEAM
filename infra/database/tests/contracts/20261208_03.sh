#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Schema, tables, index, function and ownership.
test "$(psql_fixture -c "SELECT nspowner='rag_db_migrator'::regrole FROM pg_namespace WHERE nspname='api_rate'")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_class c WHERE c.oid IN ('api_rate.policy'::regclass, 'api_rate.counter'::regclass) AND c.relowner='rag_db_migrator'::regrole")" = 2
test "$(psql_fixture -c "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid='api_rate.counter'::regclass AND c.relname='api_rate_counter_last_seen'")" = t
test "$(psql_fixture -c "SELECT p.prosecdef AND p.proowner='rag_db_migrator'::regrole AND p.proconfig @> ARRAY['search_path=pg_catalog'] FROM pg_proc p WHERE p.oid=to_regprocedure('api_rate.purge_expired_counters()')")" = t

# 2. Schema USAGE, table privileges and purge_expired_counters() EXECUTE grants.
test "$(psql_fixture -c "SELECT has_schema_privilege('rag_app','api_rate','USAGE') AND has_schema_privilege('rag_pipeline','api_rate','USAGE') AND has_schema_privilege('rag_batch','api_rate','USAGE') AND NOT has_schema_privilege('rag_app','api_rate','CREATE') AND NOT has_schema_privilege('rag_pipeline','api_rate','CREATE') AND NOT has_schema_privilege('rag_batch','api_rate','CREATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','api_rate.counter','SELECT,INSERT,UPDATE') AND NOT has_table_privilege('rag_app','api_rate.counter','DELETE,TRUNCATE') AND has_table_privilege('rag_pipeline','api_rate.counter','SELECT,INSERT,UPDATE') AND NOT has_table_privilege('rag_pipeline','api_rate.counter','DELETE,TRUNCATE') AND NOT has_table_privilege('rag_batch','api_rate.counter','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','api_rate.policy','SELECT,INSERT,UPDATE') AND NOT has_table_privilege('rag_app','api_rate.policy','DELETE,TRUNCATE') AND has_table_privilege('rag_pipeline','api_rate.policy','SELECT') AND NOT has_table_privilege('rag_pipeline','api_rate.policy','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('rag_batch','api_rate.policy','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_function_privilege('rag_batch','api_rate.purge_expired_counters()','EXECUTE') AND NOT has_function_privilege('rag_app','api_rate.purge_expired_counters()','EXECUTE') AND NOT has_function_privilege('rag_pipeline','api_rate.purge_expired_counters()','EXECUTE') AND NOT has_function_privilege('rag_auth','api_rate.purge_expired_counters()','EXECUTE')")" = t
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl WHERE p.oid=to_regprocedure('api_rate.purge_expired_counters()') AND acl.grantee=0 AND acl.privilege_type='EXECUTE')")" = t

# 3. End-to-end transactional check of policy/counter writes and rag_batch purge.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_app;
INSERT INTO api_rate.policy (singleton, version, digest, settings)
VALUES (true, 1, 'fixture-digest', '{"idle_retention_seconds": 60}'::jsonb);
INSERT INTO api_rate.counter (subject_key, state, last_seen, retain_until)
VALUES ('fixture:expired', '{}'::jsonb, now() - interval '5 minutes', now() - interval '1 minute'),
       ('fixture:active', '{}'::jsonb, now(), now() + interval '5 minutes');
RESET ROLE;
SET LOCAL ROLE rag_batch;
DO $check$
DECLARE removed bigint;
BEGIN
    SELECT api_rate.purge_expired_counters() INTO removed;
    IF removed <> 1 THEN
        RAISE EXCEPTION 'expected 1 expired counter purged, got %', removed;
    END IF;
END;
$check$;
ROLLBACK;
SQL

# 4. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261208_03 api_rate tables, purge function, ownership and grants\n'
