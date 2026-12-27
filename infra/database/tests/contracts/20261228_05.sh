#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_05_model_gate.sql"
undo_file="infra/database/proposals/v2.4/model-gate.rollback.sql"
as_owner() { printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$1"; }
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid = 'public.fn_check_setting_model_gate(jsonb)'::regprocedure"
}

# 1. A validated CHECK; only rag_app may run the function.
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND conname = 'chk_system_setting_model_gate'")" = t
test "$(psql_fixture -c "SELECT string_agg(r, ',' ORDER BY r) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE has_function_privilege(r, 'public.fn_check_setting_model_gate(jsonb)', 'EXECUTE')")" = rag_app

# 2. Behavior as rag_app inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('model_gate', p_value) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261228_05 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.gate(p_change jsonb DEFAULT '{}', p_drop jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"not_refused_may_rise": 0, "compute_ms_p95": 10}'::jsonb || jsonb_build_object('may_drop', '{"recall": 0.0, "answer_points": 0, "faithfulness": 0.02}'::jsonb || p_drop) || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES (pg_temp.gate()), (pg_temp.gate('{"not_refused_may_rise": 100, "compute_ms_p95": 50}', '{"recall": 1}')), (pg_temp.gate('{"compute_ms_p95": 1}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES ('null'::jsonb), ('{}'), (pg_temp.gate() - 'may_drop'), (pg_temp.gate('{"leaks": 1}')), (pg_temp.gate('{"compute_ms_p95": 51}')), (pg_temp.gate('{"compute_ms_p95": 0}')), (pg_temp.gate('{"compute_ms_p95": 1.5}')),
    (pg_temp.gate('{"not_refused_may_rise": -1}')), (pg_temp.gate('{"not_refused_may_rise": 101}')), (pg_temp.gate('{}', '{"recall": -0.1}')), (pg_temp.gate('{}', '{"recall": 1.1}')), (pg_temp.gate('{}', '{"recall": "0"}')),
    (pg_temp.gate('{}', '{"recall": null}')), (pg_temp.gate('{}', '{"leaks": 0}')), (pg_temp.gate('{"may_drop": 0}'))) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_05: a non-owner applied the migration'
    exit 1
fi
grep -F 'The model gate check requires public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution changes nothing. The undo followed by the migration gives the same objects.
before=$(catalog)
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
{ echo 'BEGIN;'; as_owner "$undo_file"; printf '\nCOMMIT;\n'; } | psql_fixture
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_model_gate;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('model_gate', '\"marker_value_4b8e\"');"
    as_owner "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261228_05: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: model_gate.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261228_05: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_05 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_05 model_gate check, function grants, owner gate, stop on a stored wrong value, idempotent, undo\n'
