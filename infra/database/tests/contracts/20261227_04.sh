#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_04_document_view_permissions.sql"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname LIKE 'fn\_%setting\_%' ORDER BY proname"
    psql_fixture -c "SELECT relacl FROM pg_class WHERE oid = 'public.system_setting'::regclass"
}

# 1. One validated CHECK; the function belongs to the migration role and only rag_app may run it.
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND conname = 'chk_system_setting_document_view_permissions'")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = 'fn_check_setting_document_view_permissions' AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 1

# 2. Behavior as rag_app inside a rolled-back transaction: the application default and company values pass, every wrong value is a
#    check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_view_permissions', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_04 document_view_permissions=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
-- One rule with every item; p_rule and p_who change it.
CREATE FUNCTION pg_temp.rule(p_rule jsonb DEFAULT '{}', p_who jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"allowed_depts": ["ALL_EMP", "own_dept", "extra_depts", "LGL"], "doc_types": ["ojt_guide"]}'::jsonb
           || jsonb_build_object('who', '{"roles": ["EMPLOYEE"], "depts": ["HR"], "users": ["*"]}'::jsonb || p_who) || p_rule
$f$;
CREATE FUNCTION pg_temp.rules(VARIADIC p_rules jsonb[]) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('rules', to_jsonb(p_rules), 'hide_answers_citing_levels', '[]'::jsonb)
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"},
                 {"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "allowed_depts": ["ALL_EMP", "own_dept", "extra_depts"]}],
      "hide_answers_citing_levels": []}'::jsonb),
    (pg_temp.rules(pg_temp.rule())), (pg_temp.rules(pg_temp.rule(), pg_temp.rule())), (pg_temp.rules(pg_temp.rule() - 'doc_types')),
    (pg_temp.rules(pg_temp.rule('{"allowed_depts": ["own_dept"]}'))), (pg_temp.rules(pg_temp.rule('{"allowed_depts": ["LGL"]}', '{"users": ["00000000-0000-4000-8000-0000000000aa"]}'))),
    (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": ["B", "C"]}')) AS ok(v);
SELECT pg_temp.expect(pg_temp.rules(pg_temp.rule(), bad.v), '23514') FROM (VALUES  -- the second rule is wrong
    (pg_temp.rule() - 'who'), (pg_temp.rule() - 'allowed_depts'), (pg_temp.rule('{"scope": "all"}')), (pg_temp.rule('{"actions": ["view"]}')), ('null'::jsonb), ('[]'),
    (pg_temp.rule('{"who": null}')), (pg_temp.rule('{}', '{"typo": 1}')), (pg_temp.rule('{}', '{"roles": []}')), (pg_temp.rule('{}', '{"roles": ["COMPANY_ADMIN"]}')),
    (pg_temp.rule('{}', '{"depts": ["own_dept"]}')), (pg_temp.rule('{}', '{"users": ["someone"]}')),
    (pg_temp.rule('{"allowed_depts": null}')), (pg_temp.rule('{"allowed_depts": 1}')), (pg_temp.rule('{"allowed_depts": {}}')), (pg_temp.rule('{"allowed_depts": []}')),
    (pg_temp.rule('{"allowed_depts": "own_dept"}')), (pg_temp.rule('{"allowed_depts": "HR"}')), (pg_temp.rule('{"allowed_depts": ["all"]}')), (pg_temp.rule('{"allowed_depts": ["*"]}')),
    (pg_temp.rule('{"allowed_depts": ["own_dept", "*"]}')), (pg_temp.rule('{"allowed_depts": ["PUBLIC"]}')), (pg_temp.rule('{"allowed_depts": ["own_dept", "PUBLIC"]}')),
    (pg_temp.rule('{"allowed_depts": ["own_dept", "own_dept"]}')), (pg_temp.rule('{"allowed_depts": ["HR", "HR"]}')), (pg_temp.rule('{"allowed_depts": ["HR", 1]}')),
    (pg_temp.rule('{"allowed_depts": [" HR"]}')), (pg_temp.rule('{"allowed_depts": [""]}')), (pg_temp.rule(jsonb_build_object('allowed_depts', jsonb_build_array(repeat('x', 33))))),
    (pg_temp.rule('{"doc_types": []}')), (pg_temp.rule('{"doc_types": ["law"]}')), (pg_temp.rule('{"doc_types": null}'))) AS bad(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('"x"'), (pg_temp.rules(pg_temp.rule()) || '{"rules": []}'), (pg_temp.rules(pg_temp.rule()) || '{"rules": {}}'),
    (pg_temp.rules(pg_temp.rule()) - 'hide_answers_citing_levels'), (pg_temp.rules(pg_temp.rule()) - 'rules'), (pg_temp.rules(pg_temp.rule()) || '{"typo": 1}'),
    (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": ["A"]}'), (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": ["D"]}'),
    (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": ["B", "B"]}'), (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": "B"}'),
    (pg_temp.rules(pg_temp.rule()) || '{"hide_answers_citing_levels": null}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_04: a non-owner applied the migration'
    exit 1
fi
grep -F 'The document view check requires public.system_setting to be owned by the migration role' <<<"$output"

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
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_document_view_permissions;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_view_permissions', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_04: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: document_view_permissions.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261227_04: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_04 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_04 document_view_permissions check per item, function grants, owner gate, stop on a stored wrong value, idempotent\n'
