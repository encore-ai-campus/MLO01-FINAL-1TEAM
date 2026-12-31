#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_05_account_roles.sql"
catalog() {
    psql_fixture -c "SELECT conrelid::regclass, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid IN ('public.system_setting'::regclass, 'public.user_account'::regclass, 'public.account_role'::regclass) ORDER BY 1, 2"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname LIKE 'fn\_%setting\_%' ORDER BY proname"
    psql_fixture -c "SELECT relname, relowner::regrole, relacl FROM pg_class WHERE oid IN ('public.system_setting'::regclass, 'public.user_account'::regclass, 'public.account_role'::regclass) ORDER BY 1"
    psql_fixture -c "SELECT role_id FROM public.account_role ORDER BY 1"
    psql_fixture -c "SELECT attname, attacl FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attnum > 0 ORDER BY attname"
}

# 1. Five names; the foreign key instead of the fixed values; two validated CHECKs; only rag_app reads and adds names.
test "$(psql_fixture -c "SELECT string_agg(role_id, ',' ORDER BY role_id) FROM public.account_role")" = admin,company_admin,dept_manager,employee,new_hire
test "$(psql_fixture -c "SELECT string_agg(conname, ',' ORDER BY conname) FROM pg_constraint WHERE conrelid = 'public.user_account'::regclass AND conname IN ('user_account_role_check', 'fk_user_account_role', 'chk_user_account_admin_without_extra_depts') AND convalidated")" = chk_user_account_admin_without_extra_depts,fk_user_account_role
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND conname IN ('chk_system_setting_roles', 'chk_system_setting_account_permissions') AND convalidated")" = 2
test "$(psql_fixture -c "SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) p WHERE has_table_privilege(r, 'public.account_role', p)")" = rag_app:INSERT,rag_app:SELECT
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_setting_is_roles', 'fn_setting_is_who', 'fn_check_setting_admin_features', 'fn_check_setting_ontology_policy', 'fn_check_setting_roles', 'fn_check_setting_account_permissions') AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 6
test "$(psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_pipeline', attrelid, attnum, 'SELECT')")" = dept_code,extra_depts,role,status,user_id
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline', 'public.user_account', 'SELECT') OR has_any_column_privilege('rag_pipeline', 'public.user_account', 'INSERT, UPDATE, SELECT WITH GRANT OPTION')")" = f

# 2. Behavior inside a rolled-back transaction: names of roles, roles of accounts, values of the settings.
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
        RAISE EXCEPTION 'contract 20261227_05 "%" : expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.setting(p_key text, p_value jsonb) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (%L, %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value', p_key, p_value)
$f$;
-- The value of roles with one more role, or with one of the first roles changed.
CREATE FUNCTION pg_temp.roles(p_name text DEFAULT 'DIVISION_HEAD', p_role jsonb DEFAULT '{"name": "head", "grade_a": ["ENG", "own_dept"], "can": ["change_a_access"]}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('roles', '{"COMPANY_ADMIN": {"name": "c"}, "ADMIN": {"name": "a", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a", "edit_permissions"]},
        "DEPT_MANAGER": {"name": "m", "grade_a": ["own_dept", "extra_depts"]}, "EMPLOYEE": {"name": "e"}, "NEW_HIRE": {"name": "n"}}'::jsonb || jsonb_build_object(p_name, p_role))
$f$;
INSERT INTO public.user_account (user_id, login_id, name) VALUES ('00000000-0000-4000-8000-0000000005c5', 'contract-roles', 'contract');
-- The worker reads who uploaded and nothing else of the account: every other column of the table is refused.
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect('SELECT user_id, status, role, dept_code, extra_depts FROM public.user_account', '');
SELECT pg_temp.expect(format('SELECT %I FROM public.user_account', attname), '42501') FROM pg_attribute
WHERE attrelid = 'public.user_account'::regclass AND attnum > 0 AND NOT attisdropped AND attname NOT IN ('user_id', 'status', 'role', 'dept_code', 'extra_depts');
SELECT pg_temp.expect(format('SELECT %I FROM public.user_account', name), '42501') FROM unnest(ARRAY['password_hash', 'email', 'login_id', 'employee_no', 'external_ad_id', 'name']) AS c(name);
SELECT pg_temp.expect('SELECT * FROM public.user_account', '42501');
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(format('INSERT INTO public.account_role (role_id) VALUES (%L)', name), want) FROM (VALUES
    ('division_head', ''), ('a2', ''), (repeat('r', 32), ''), ('company_admin', '23505'), ('system', '23514'), ('r', '23514'), ('Head', '23514'), ('2a', '23514'), ('a-b', '23514'), (repeat('r', 33), '22001')) AS c(name, want);
SELECT pg_temp.expect(sql, '42501') FROM (VALUES ('DELETE FROM public.account_role'), ('UPDATE public.account_role SET role_id = role_id'), ('TRUNCATE public.account_role')) AS c(sql);
SELECT pg_temp.expect(format('UPDATE public.user_account SET role = %L WHERE user_id = ''00000000-0000-4000-8000-0000000005c5''', role), want) FROM (VALUES
    ('company_admin', ''), ('admin', ''), ('division_head', '23503'), ('COMPANY_ADMIN', '23503'), ('owner', '23503')) AS c(role, want);
SELECT pg_temp.expect($$WITH added AS (INSERT INTO public.account_role (role_id) VALUES ('division_head') RETURNING role_id) SELECT role_id FROM added$$, '');
SELECT pg_temp.expect(pg_temp.setting('roles', v), '') FROM (VALUES
    (pg_temp.roles()), (pg_temp.roles('C_LEVEL', '{"name": "all", "grade_a": "all"}')), (pg_temp.roles('PLAIN', '{"name": "plain"}')),
    (pg_temp.roles('ADMIN', '{"name": "a"}')), (pg_temp.roles('EMPLOYEE', '{"name": "e", "grade_a": ["own_dept"]}')), (pg_temp.roles('EDITOR', '{"name": "x", "can": ["edit_permissions"]}'))) AS ok(v);
SELECT pg_temp.expect(pg_temp.setting('roles', v), '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('{"roles": []}'), ('{"roles": {}}'), (pg_temp.roles() || '{"typo": 1}'), (pg_temp.roles() #- '{roles,NEW_HIRE}'),
    (pg_temp.roles('SYSTEM', '{"name": "s"}')), (pg_temp.roles('head', '{"name": "s"}')), (pg_temp.roles('H', '{"name": "s"}')), (pg_temp.roles('HEAD', '{}')), (pg_temp.roles('HEAD', 'null')),
    (pg_temp.roles('HEAD', '{"name": "a"}')), (pg_temp.roles('HEAD', '{"name": " h"}')), (pg_temp.roles('HEAD', '{"name": ""}')), (pg_temp.roles('HEAD', jsonb_build_object('name', repeat('x', 51)))),
    (pg_temp.roles('HEAD', '{"name": "h", "read": []}')), (pg_temp.roles('COMPANY_ADMIN', '{"name": "c", "can": ["edit_permissions"]}')), (pg_temp.roles('COMPANY_ADMIN', '{"name": "c", "grade_a": "all"}')),
    (pg_temp.roles('ADMIN', '{"name": "a", "grade_a": ["own_dept", "extra_depts"]}')), (pg_temp.roles('ADMIN', '{"name": "a", "grade_a": "all"}')), (pg_temp.roles('ADMIN', '{"name": "a", "grade_a": ["HR"]}')),
    (pg_temp.roles('EMPLOYEE', '{"name": "e", "grade_a": ["HR"]}')), (pg_temp.roles('DEPT_MANAGER', '{"name": "m", "grade_a": "all"}')), (pg_temp.roles('HEAD', '{"name": "h", "can": ["review_a"]}')),
    (pg_temp.roles('HEAD', '{"name": "h", "can": []}')), (pg_temp.roles('HEAD', '{"name": "h", "can": ["other"]}')), (pg_temp.roles('HEAD', '{"name": "h", "can": null}')), (pg_temp.roles('HEAD', '{"name": "h", "grade_a": []}')),
    (pg_temp.roles('HEAD', '{"name": "h", "grade_a": null}')), (pg_temp.roles('HEAD', '{"name": "h", "grade_a": ["all"]}')), (pg_temp.roles('HEAD', '{"name": "h", "grade_a": ["ALL_EMP"]}')),
    (pg_temp.roles('HEAD', '{"name": "h", "grade_a": ["HR", "HR"]}')), (pg_temp.roles('HEAD', '{"name": "h", "grade_a": [1]}')), (pg_temp.roles('HEAD', '{"name": "h", "grade_a": "HR"}'))) AS bad(v);
SELECT pg_temp.expect(pg_temp.setting('account_permissions', v), want) FROM (VALUES
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"]}, {"who": {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"]}]}'::jsonb, ''),
    ('{"rules": []}', ''), ('{"rules": [{"who": {"roles": ["HEAD"]}, "roles": ["HEAD"]}]}', ''), ('{}', '23514'), ('null', '23514'), ('{"rules": {}}', '23514'), ('{"rules": [1]}', '23514'), ('{"rules": [], "typo": 1}', '23514'),
    ('{"rules": [{"who": {"roles": ["ADMIN"]}}]}', '23514'), ('{"rules": [{"roles": ["*"]}]}', '23514'), ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": []}]}', '23514'),
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*", "EMPLOYEE"]}]}', '23514'), ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["COMPANY_ADMIN"]}]}', '23514'), ('{"rules": [{"who": {"roles": ["COMPANY_ADMIN"]}, "roles": ["*"]}]}', '23514'),
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["EMPLOYEE", "EMPLOYEE"]}]}', '23514'), ('{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["employee"]}]}', '23514')) AS c(v, want);
-- The settings that name roles: a company role is accepted, COMPANY_ADMIN and SYSTEM are not; the older key keeps its four names.
SELECT pg_temp.expect(pg_temp.setting(key, replace(v, '%', role)::jsonb), CASE WHEN role IN ('COMPANY_ADMIN', 'SYSTEM', 'head') THEN '23514' ELSE '' END)
FROM unnest(ARRAY['HEAD', 'EMPLOYEE', 'COMPANY_ADMIN', 'SYSTEM', 'head']) AS r(role), (VALUES
    ('document_permissions', '{"rules": [{"who": {"roles": ["%"]}, "actions": ["browse"], "scope": "all"}]}'),
    ('upload_review_permissions', '{"rules": [], "deny": [{"who": {"roles": ["%"]}, "actions": ["approve"], "when": "uploaded_by_me"}], "block_overwrite_pending_review": true}'),
    ('document_view_permissions', '{"rules": [{"who": {"roles": ["%"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}'),
    ('admin_features', '{"feedback_review": {"roles": {"%": {"scope": "all"}}}}'), ('admin_features', '{"golden_export": {"roles": ["%"]}}'),
    ('ontology_policy', '{"change_requests": {"roles": ["%"]}}')) AS s(key, v);
SELECT pg_temp.expect(pg_temp.setting('admin_features', v), '23514') FROM (VALUES
    ('{"audit_logs": {"roles": ["HEAD"]}}'::jsonb), ('{"ontology": {"roles": ["HEAD"]}}'), ('{"feedback_review": {"roles": []}}'), ('{"feedback_review": {"roles": {"HEAD": {"scope": "some"}}}}'), ('{"feedback_review": {"roles": {"HEAD": null}}}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_05: a non-owner applied the migration'
    exit 1
fi
grep -F 'The account roles require public.system_setting and public.user_account to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
for key in roles account_permissions; do
    if output=$({
        printf '%s\n' 'BEGIN;' "ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_$key;"
        printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('$key', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
        printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
        cat "$mig_file"
        printf '\nROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261227_05: a stored wrong $key did not stop the migration"
        exit 1
    fi
    grep -F "system_setting values fail the new checks for: $key." <<<"$output"
    if grep -F marker_value_4b8e <<<"$output"; then
        echo 'contract 20261227_05: the migration error printed the stored value'
        exit 1
    fi
done

# 6. A second CHECK with the fixed values, under another name, stops the migration.
if output=$({
    printf '%s\n' 'BEGIN;' "ALTER TABLE public.user_account ADD CONSTRAINT other_name CHECK (role IN ('admin', 'dept_manager', 'employee', 'new_hire'));" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_05: a remaining CHECK with fixed roles did not stop the migration'
    exit 1
fi
grep -F 'Another CHECK on public.user_account.role still lists fixed values' <<<"$output"

# 7. A roles row stored before this increment brings its names into the table.
test "$({
    printf '%s\n' 'BEGIN;' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('roles', '{\"roles\": {\"COMPANY_ADMIN\": {\"name\": \"c\"}, \"ADMIN\": {\"name\": \"a\"}, \"DEPT_MANAGER\": {\"name\": \"m\"}, \"EMPLOYEE\": {\"name\": \"e\"}, \"NEW_HIRE\": {\"name\": \"n\"}, \"DIVISION_HEAD\": {\"name\": \"h\"}}}');" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '%s\n' "SELECT 'names: ' || string_agg(role_id, ',' ORDER BY role_id) FROM public.account_role;" 'ROLLBACK;'
} | psql_fixture 2>&1 | grep '^names: ')" = 'names: admin,company_admin,dept_manager,division_head,employee,new_hire'

# 8. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_05 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_05 role names and foreign key, grants, the account columns the worker reads, setting checks for company roles, owner gate, stops, idempotent\n'
