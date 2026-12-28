#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_01_document_permissions.sql"
ours="'fn_setting_is_codes', 'fn_check_setting_document_permissions'"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
}

# 1. One validated CHECK next to the sixteen earlier ones; the two functions belong to the migration role and only rag_app may run them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 17
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 2

# 2. Behavior as rag_app inside a rolled-back transaction: the application default and two company values pass, every wrong value is
#    a check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_permissions', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_01 document_permissions=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
-- One rule with every item; p_rule and p_who change it.
CREATE FUNCTION pg_temp.rule(p_rule jsonb DEFAULT '{}', p_who jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"actions": ["browse", "extend"], "scope": "all", "doc_types": ["ojt_guide"], "security_levels": ["C", "D"]}'::jsonb
           || jsonb_build_object('who', '{"roles": ["EMPLOYEE"], "depts": ["HR"], "users": ["*"]}'::jsonb || p_who) || p_rule
$f$;
CREATE FUNCTION pg_temp.rules(VARIADIC p_rules jsonb[]) RETURNS jsonb LANGUAGE sql AS $f$ SELECT jsonb_build_object('rules', to_jsonb(p_rules)) $f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable", "rollback", "reactivate", "update_acl", "change_owner"]},
                 {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify", "set_discoverable"]}]}'::jsonb),
    (pg_temp.rules(pg_temp.rule())), (pg_temp.rules(pg_temp.rule(), pg_temp.rule())), (pg_temp.rules(pg_temp.rule('{"actions": ["unpublish"]}'))),
    (pg_temp.rules(pg_temp.rule('{"scope": ["FIN", "LGL"]}', '{"users": ["00000000-0000-4000-8000-0000000000aa"]}'))),
    (pg_temp.rules(pg_temp.rule() - 'doc_types' - 'security_levels'))) AS ok(v);
SELECT pg_temp.expect(pg_temp.rules(pg_temp.rule(), bad.v), '23514') FROM (VALUES  -- the second rule is wrong
    (pg_temp.rule() - 'who'), (pg_temp.rule() - 'actions'), (pg_temp.rule() - 'scope'), (pg_temp.rule('{"note": "x"}')), ('null'::jsonb), ('[]'),
    (pg_temp.rule('{"who": null}')), (pg_temp.rule('{"who": {}}')), (pg_temp.rule('{}', '{"typo": 1}')),
    (pg_temp.rule('{}', '{"roles": []}')), (pg_temp.rule('{}', '{"roles": ["COMPANY_ADMIN"]}')), (pg_temp.rule('{}', '{"roles": ["ADMIN", "ADMIN"]}')), (pg_temp.rule('{}', '{"roles": "ADMIN"}')),
    (pg_temp.rule('{}', '{"depts": []}')), (pg_temp.rule('{}', '{"depts": ["*", "HR"]}')), (pg_temp.rule('{}', '{"depts": ["own_dept"]}')), (pg_temp.rule('{}', '{"depts": null}')),
    (pg_temp.rule('{}', '{"depts": [" HR"]}')), (pg_temp.rule('{}', jsonb_build_object('depts', jsonb_build_array(repeat('x', 33))))),
    (pg_temp.rule('{}', '{"users": []}')), (pg_temp.rule('{}', '{"users": ["00000000-0000-4000-8000-0000000000AA"]}')), (pg_temp.rule('{}', '{"users": ["someone"]}')),
    (pg_temp.rule('{"actions": []}')), (pg_temp.rule('{"actions": ["approve"]}')), (pg_temp.rule('{"actions": ["extend", "extend"]}')), (pg_temp.rule('{"actions": [1]}')),
    (pg_temp.rule('{"scope": 1}')), (pg_temp.rule('{"scope": "FIN"}')), (pg_temp.rule('{"scope": []}')), (pg_temp.rule('{"scope": ["*"]}')),
    (pg_temp.rule('{"scope": ["all"]}')), (pg_temp.rule('{"scope": ["own_dept", "FIN"]}')), (pg_temp.rule('{"scope": ["FIN", "FIN"]}')),
    (pg_temp.rule('{"doc_types": []}')), (pg_temp.rule('{"doc_types": ["law"]}')), (pg_temp.rule('{"security_levels": []}')), (pg_temp.rule('{"security_levels": ["E"]}')),
    (pg_temp.rule('{"security_levels": null}'))) AS bad(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('"x"'), ('{"rules": []}'), ('{"rules": {}}'), (pg_temp.rules(pg_temp.rule()) || '{"typo": 1}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_01: a non-owner applied the migration'
    exit 1
fi
grep -F 'The document permission check requires public.system_setting to be owned by the migration role' <<<"$output"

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
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_document_permissions;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_permissions', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_01: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: document_permissions.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261227_01: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_01 document_permissions check per item, function grants, owner gate, stop on a stored wrong value, idempotent\n'
