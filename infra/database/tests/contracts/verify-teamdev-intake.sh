#!/bin/bash
set -euo pipefail
container=$1 database=$2 version=$3
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
test "$(psql_fixture -c "SELECT count(*) FROM public.user_account WHERE (user_id::text, login_id) IN (('00000000-0000-4000-8000-000000000021','first'),('00000000-0000-4000-8000-000000000022','second'))")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM public.user_account WHERE user_id='00000000-0000-4000-8000-000000000023' AND auth_provider='ad' AND login_id='AD.User@Example.Invalid'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM public.document_ingest_queue WHERE process_status='processed' AND doc_lineage_key IN ('old-pending','old-processing')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM public.auth_audit_log WHERE detail_json->>'fixture'='preserve'")" = 1
test "$(psql_fixture -c "SELECT has_table_privilege('rag_auth','upmutok_auth.db_cicd_identity','SELECT') AND NOT has_table_privilege('rag_pipeline','upmutok_auth.db_cicd_identity','SELECT')")" = t
test "$(psql_fixture -c "SELECT NOT (rolcanlogin OR rolinherit OR rolsuper OR rolcreaterole OR rolcreatedb) FROM pg_roles WHERE rolname='rag_db_migrator'")" = t
test "$(psql_fixture -c "SELECT NOT has_table_privilege('rag_db_migrator','public.auth_audit_log','TRUNCATE') AND NOT has_table_privilege('rag_db_migrator','public.department','SELECT')")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace='public'::regnamespace AND p.prosecdef AND p.proowner='rag_db_migrator'::regrole AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp'] AND NOT EXISTS (SELECT FROM pg_roles r WHERE r.rolname IN ('rag_app','rag_batch','rag_pipeline','rag_auth') AND has_function_privilege(r.oid,p.oid,'EXECUTE'))")" = 7
expected="'20261202_01'"
if [[ $version == v2.3 ]]; then
    test "$(psql_fixture -c "SELECT attnotnull AND atttypid='text[]'::regtype FROM pg_attribute WHERE attrelid='public.document_intake'::regclass AND attname='warnings'")" = t
    expected="'20261202_01,20261203_01'"
    test "$(psql_fixture -c "SELECT count(*) FROM public.document_intake WHERE doc_lineage_key='pre-v23-warning-fixture' AND warnings=ARRAY[]::text[]")" = 1
    psql_fixture -c "BEGIN; SET LOCAL ROLE rag_pipeline; INSERT INTO public.document_intake(doc_lineage_key,source_type,object_uri,file_hash,warnings) VALUES ('warning','builder','s3://fixture.invalid/warning','hash',ARRAY['WARN:UNKNOWN_KEY:redacted']); ROLLBACK;"
else
    test "$(psql_fixture -c "SELECT NOT EXISTS(SELECT FROM pg_attribute WHERE attrelid='public.document_intake'::regclass AND attname='warnings')")" = t
    psql_fixture -c "SET ROLE rag_pipeline; INSERT INTO public.document_intake(doc_lineage_key,source_type,object_uri,file_hash) VALUES ('pre-v23-warning-fixture','builder','s3://fixture.invalid/pre-v23','hash');"
fi
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = $expected FROM db_release.migration_history")" = t
psql_fixture < infra/database/tests/contracts/teamdev-worker.sql
printf 'PASS: %s intake, publication, ledger, role constraints and auth preservation\n' "$version"
