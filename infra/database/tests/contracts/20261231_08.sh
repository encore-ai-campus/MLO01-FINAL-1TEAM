#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_08_capture.sql"
undo_file="infra/database/proposals/v2.4/capture.rollback.sql"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid = 'public.fn_check_setting_capture(jsonb)'::regprocedure"
}

# 1. One validated CHECK; the function belongs to the migration role and only rag_app may run it.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname = 'chk_system_setting_capture'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid = 'public.fn_check_setting_capture(jsonb)'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 1

# 2. Behavior as rag_app inside a rolled-back transaction: the default and the ends pass, every wrong value is a check violation.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('capture', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_08 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.capture(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"enabled": true, "max_bytes": 5242880, "code_prefixes": ["ERR-"]}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES (pg_temp.capture()), (pg_temp.capture('{"enabled": false}')), (pg_temp.capture('{"max_bytes": 1, "code_prefixes": []}')),
    (pg_temp.capture('{"max_bytes": 10485760, "code_prefixes": ["E", "HR_", "ABCDEFGHIJKLMNOPQRST"]}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), ('[]'), (pg_temp.capture() - 'enabled'), (pg_temp.capture() - 'max_bytes'), (pg_temp.capture() - 'code_prefixes'), (pg_temp.capture('{"typo": 1}')),
    (pg_temp.capture('{"enabled": "true"}')), (pg_temp.capture('{"enabled": null}')), (pg_temp.capture('{"max_bytes": 0}')), (pg_temp.capture('{"max_bytes": 10485761}')), (pg_temp.capture('{"max_bytes": "5"}')),
    (pg_temp.capture('{"code_prefixes": null}')), (pg_temp.capture('{"code_prefixes": "ERR-"}')), (pg_temp.capture('{"code_prefixes": ["ERR-", "ERR-"]}')), (pg_temp.capture('{"code_prefixes": ["(E+)+"]}')),
    (pg_temp.capture('{"code_prefixes": [""]}')), (pg_temp.capture('{"code_prefixes": [1]}')), (pg_temp.capture('{"code_prefixes": ["ABCDEFGHIJKLMNOPQRSTU"]}')),
    (pg_temp.capture(jsonb_build_object('code_prefixes', (SELECT jsonb_agg('E' || n) FROM generate_series(1, 21) n))))) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_08: a non-owner applied the migration'
    exit 1
fi
grep -F 'The capture check requires public.system_setting to be owned by the migration role' <<<"$output"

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
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_capture;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('capture', '\"marker_value_7c1d\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261231_08: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: capture.' <<<"$output"
if grep -F marker_value_7c1d <<<"$output"; then
    echo 'contract 20261231_08: the migration error printed the stored value'
    exit 1
fi

# 6. The undo leaves no trace but the row, runs twice, and the file goes in again after it.
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
    cat "$undo_file" "$undo_file"
    printf '%s\n' "DO \$f\$ BEGIN ASSERT to_regprocedure('public.fn_check_setting_capture(jsonb)') IS NULL AND NOT EXISTS (SELECT FROM pg_constraint WHERE conname = 'chk_system_setting_capture'); END \$f\$;"
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_08 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_08 capture check per item, function grants, owner gate, stop on a stored wrong value, undo and again, idempotent\n'
