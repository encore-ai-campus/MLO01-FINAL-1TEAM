#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261230_01_candidate_extraction.sql"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid = 'public.fn_check_setting_candidate_extraction(jsonb)'::regprocedure"
}

# 1. One validated CHECK; the function belongs to the migration role and only rag_app may run it. The job's account has what it needs.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname = 'chk_system_setting_candidate_extraction'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid = 'public.fn_check_setting_candidate_extraction(jsonb)'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 1
test "$(psql_fixture -c "SELECT bool_and(has_table_privilege('rag_pipeline', 'public.' || t, p)) FROM (VALUES ('review_task', 'SELECT'), ('review_task', 'INSERT'), ('document', 'SELECT'), ('document_version', 'SELECT'), ('ontology_concept', 'SELECT'), ('system_setting', 'SELECT'), ('pipeline_checkpoint', 'SELECT'), ('pipeline_checkpoint', 'INSERT'), ('pipeline_checkpoint', 'UPDATE')) AS need(t, p)")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline', 'public.review_task', 'DELETE') OR has_table_privilege('rag_pipeline', 'public.pipeline_checkpoint', 'DELETE')")" = f

# 2. Behavior as rag_app inside a rolled-back transaction: the default and the ends pass, every wrong value is a check violation.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('candidate_extraction', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261230_01 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.night(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"enabled": true, "open_limit": 500, "docs_per_night": 50, "retry_days": 90}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES (pg_temp.night()), (pg_temp.night('{"enabled": false}')), (pg_temp.night('{"open_limit": 1, "docs_per_night": 1, "retry_days": 0}')),
    (pg_temp.night('{"open_limit": 100000, "docs_per_night": 1000, "retry_days": 3650}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), ('[]'), (pg_temp.night() - 'enabled'), (pg_temp.night() - 'retry_days'), (pg_temp.night('{"typo": 1}')), (pg_temp.night('{"enabled": "true"}')), (pg_temp.night('{"enabled": null}')),
    (pg_temp.night('{"open_limit": 0}')), (pg_temp.night('{"open_limit": 100001}')), (pg_temp.night('{"open_limit": "500"}')), (pg_temp.night('{"docs_per_night": 0}')), (pg_temp.night('{"docs_per_night": 1001}')),
    (pg_temp.night('{"docs_per_night": 1.5}')), (pg_temp.night('{"retry_days": -1}')), (pg_temp.night('{"retry_days": 3651}'))) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261230_01: a non-owner applied the migration'
    exit 1
fi
grep -F 'The candidate extraction check requires public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_candidate_extraction;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('candidate_extraction', '\"marker_value_7c1d\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261230_01: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: candidate_extraction.' <<<"$output"
if grep -F marker_value_7c1d <<<"$output"; then
    echo 'contract 20261230_01: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261230_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261230_01 candidate_extraction check per item, function grants, rights of the job, owner gate, stop on a stored wrong value, idempotent\n'
