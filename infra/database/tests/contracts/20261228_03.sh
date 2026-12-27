#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_03_model_artifact.sql"
undo_file="infra/database/proposals/v2.4/model-artifact.rollback.sql"
ours="'fn_setting_is_model', 'fn_check_setting_model_slot'"
catalog() {
    psql_fixture -c "SELECT conrelid::regclass, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid IN ('public.system_setting'::regclass, 'public.model_artifact'::regclass) ORDER BY 1, 2"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
    psql_fixture -c "SELECT relowner, relacl FROM pg_class WHERE oid = 'public.model_artifact'::regclass"
}

# 1. Owner, functions, grants: rag_pipeline adds and reads, rag_app reads, nobody changes or deletes.
test "$(psql_fixture -c "SELECT relowner = 'rag_db_migrator'::regrole FROM pg_class WHERE oid = 'public.model_artifact'::regclass")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE')")" = 2
test "$(psql_fixture -c "SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_monitor']) r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) p WHERE has_table_privilege(r, 'public.model_artifact', p)")" = "rag_app:SELECT,rag_pipeline:INSERT,rag_pipeline:SELECT"

# 2. Behavior inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261228_03 % : expected [%], got [%]', left(p_sql, 300), p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.row(p_change jsonb DEFAULT '{}') RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.model_artifact (slot, version, kind, content, sha256, mlflow_run_id, gate, trained_with) VALUES (%L, %L, %L, %L, %L, %L, %L, %L)',
                  v ->> 'slot', v ->> 'version', v ->> 'kind', v ->> 'content', coalesce(v ->> 'sha256', encode(sha256(convert_to(v ->> 'content', 'UTF8')), 'hex')),
                  v ->> 'run', v ->> 'gate', v ->> 'trained_with')
    FROM (SELECT '{"slot": "ranking", "version": 1, "kind": "inline", "content": "{\"a\": 1}", "run": "0123456789abcdef0123456789abcdef", "gate": {"passed": true, "checks": [{"ok": true}]}, "trained_with": {}}'::jsonb || p_change AS v) d
$f$;
CREATE FUNCTION pg_temp.setting(p_value jsonb) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''model_ranking'', %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value', p_value)
$f$;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect(pg_temp.row(v), '') FROM (VALUES ('{}'::jsonb), ('{"slot": "salary_test", "kind": "served"}'), ('{"gate": {"passed": false}}'), ('{"content": "{\"a\": \"가\"}"}')) AS ok(v);
SELECT pg_temp.expect(pg_temp.row(v), '23514') FROM (VALUES
    ('{"slot": "Ranking"}'::jsonb), ('{"slot": "a b"}'), ('{"version": 0}'), ('{"kind": "pickle"}'), ('{"content": "[1]"}'), ('{"content": "not json"}'), ('{"content": "{\"a\": 1, \"a\": 2}"}'),
    ('{"sha256": "0000000000000000000000000000000000000000000000000000000000000000"}'), ('{"run": "x"}'), ('{"gate": {}}'), ('{"gate": {"passed": true}}'), ('{"gate": {"passed": true, "checks": []}}'), ('{"gate": {"passed": true, "checks": [{"ok": true}, {"ok": false}]}}'), ('{"gate": {"passed": true, "checks": [{}]}}'), ('{"gate": {"passed": true, "checks": [{"ok": "no"}]}}'), ('{"gate": {"passed": true, "checks": [{"ok": 0}]}}'), ('{"gate": {"passed": true, "checks": {"ok": true}}}'), ('{"gate": {"passed": "true"}}'), ('{"gate": []}'), ('{"trained_with": []}'),
    (jsonb_build_object('content', '{"a": "' || repeat('x', 1048576) || '"}'))) AS bad(v);
DO $$ BEGIN EXECUTE pg_temp.row(); END $$;
SELECT pg_temp.expect(pg_temp.row(), '23505');
SELECT pg_temp.expect('UPDATE public.model_artifact SET version = 2', '42501');
SELECT pg_temp.expect('DELETE FROM public.model_artifact', '42501');
RESET ROLE;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('SELECT content FROM public.model_artifact', '');
SELECT pg_temp.expect(pg_temp.row('{"version": 9}'), '42501');
SELECT pg_temp.expect(pg_temp.setting(v), '') FROM (VALUES ('{"champion": null, "shadow": null}'::jsonb), (jsonb_build_object('champion', null, 'shadow', jsonb_build_object('version', 1, 'sha256', repeat('a', 64)))),
    (jsonb_build_object('champion', jsonb_build_object('version', 999999999, 'sha256', repeat('0', 64)), 'shadow', null))) AS ok(v);
SELECT pg_temp.expect(pg_temp.setting(v), '23514') FROM (VALUES ('null'::jsonb), ('{}'), ('[]'), ('{"champion": null}'), ('{"champion": null, "shadow": null, "on_failure": "rule"}'), ('{"champion": 1, "shadow": null}'),
    ('{"champion": {"version": 1}, "shadow": null}'), (jsonb_build_object('champion', jsonb_build_object('version', 0, 'sha256', repeat('a', 64)), 'shadow', null)),
    (jsonb_build_object('champion', jsonb_build_object('version', 1, 'sha256', repeat('A', 64)), 'shadow', null)), (jsonb_build_object('champion', null, 'shadow', jsonb_build_object('version', '1', 'sha256', repeat('a', 64))))) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the setting table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_03: a non-owner applied the migration'
    exit 1
fi
grep -F 'The model setting check requires public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution changes nothing. The undo followed by the migration gives the same objects.
before=$(catalog)
as_owner() { printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$@"; }
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
{ echo 'BEGIN;'; as_owner "$undo_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(psql_fixture -c "SELECT to_regclass('public.model_artifact') IS NULL AND NOT EXISTS (SELECT FROM pg_proc WHERE proname IN ($ours))")" = t
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_model_ranking;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('model_ranking', '\"marker_value_4b8e\"');"
    as_owner "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261228_03: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: model_ranking.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261228_03: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_03 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_03 model_artifact shape, hash and size, insert-only grants, model_ranking check, owner gate, idempotent, undo\n'
