#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_04_account_access.sql"
undo_file="infra/database/proposals/v2.4/account-access.rollback.sql"
catalog="
SELECT attname, format_type(atttypid, atttypmod), attnotnull, attacl FROM pg_attribute WHERE attrelid = 'public.user_dept_grant'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum;
SELECT relname, relacl FROM pg_class WHERE oid = 'public.user_dept_grant'::regclass;
SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'public.user_dept_grant'::regclass OR conname = 'chk_system_setting_dept_grants' ORDER BY conname;
SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'user_dept_grant' ORDER BY indexname;
SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = 'public.user_dept_grant'::regclass AND NOT tgisinternal ORDER BY tgname;
SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_check_setting_dept_grants', 'fn_check_setting_account_permissions', 'fn_check_setting_roles', 'fn_keep_revoked_dept_grant') ORDER BY proname;"

# 1. Who may do what: rag_app reads, inserts and changes two columns, rag_auth and rag_batch read, nobody deletes, rag_pipeline has nothing.
test "$(psql_fixture -c "SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_auth', 'rag_batch', 'rag_pipeline']) AS r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p WHERE has_table_privilege(r, 'public.user_dept_grant', p)")" = rag_app:INSERT,rag_app:SELECT,rag_auth:SELECT,rag_batch:SELECT
test "$(psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.user_dept_grant'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_app', attrelid, attnum, 'UPDATE')")" = revoked_at,revoked_by
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_pipeline', 'public.user_dept_grant', 'SELECT, INSERT, UPDATE') OR has_any_column_privilege('rag_auth', 'public.user_dept_grant', 'INSERT, UPDATE') OR has_any_column_privilege('rag_batch', 'public.user_dept_grant', 'INSERT, UPDATE')")" = f

# 2. The rows: the dates and the department are checked, a row that was taken back stays as it is. The settings take the new words and nothing else.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.user_account (user_id, login_id, name, status) VALUES ('00000000-0000-4000-8000-0000000031a4', 'lent', 'lent', 'active');
CREATE FUNCTION pg_temp.refused(p_sql text, p_state text) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    BEGIN
        EXECUTE p_sql;
    EXCEPTION WHEN OTHERS THEN
        IF SQLSTATE <> p_state THEN RAISE; END IF;
        RETURN;
    END;
    RAISE EXCEPTION 'contract 20261231_04: accepted %', p_sql;
END;
$f$;
CREATE FUNCTION pg_temp.expect(p_got boolean, p_want boolean, p_what text) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    IF p_got IS DISTINCT FROM p_want THEN RAISE EXCEPTION 'contract 20261231_04 % : expected %', p_what, p_want; END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
INSERT INTO public.user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ('00000000-0000-4000-8000-0000000031a4', 'HR', '2027-01-01', '2027-01-01');
SELECT pg_temp.refused($$INSERT INTO public.user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ('00000000-0000-4000-8000-0000000031a4', 'HR', '2027-01-02', '2027-01-01')$$, '23514');
SELECT pg_temp.refused($$INSERT INTO public.user_dept_grant (user_id, dept_code) VALUES ('00000000-0000-4000-8000-0000000031a4', 'ALL_EMP')$$, '23514');
SELECT pg_temp.refused($$INSERT INTO public.user_dept_grant (user_id, dept_code) VALUES ('00000000-0000-4000-8000-0000000031a4', 'NO_SUCH')$$, '23503');
SELECT pg_temp.refused('UPDATE public.user_dept_grant SET valid_until = NULL', '42501');
SELECT pg_temp.refused('DELETE FROM public.user_dept_grant', '42501');
UPDATE public.user_dept_grant SET revoked_at = now(), revoked_by = user_id;
SELECT pg_temp.refused('UPDATE public.user_dept_grant SET revoked_at = NULL', '42501');
SELECT pg_temp.refused('UPDATE public.user_dept_grant SET revoked_by = NULL', '42501');
SELECT pg_temp.expect(public.fn_check_setting_dept_grants(v), want, v::text) FROM (VALUES ('{"max_days": 1}'::jsonb, true), ('{"max_days": 3660}', true), ('{"max_days": 0}', false), ('{"max_days": 3661}', false), ('{}', false),
    ('{"max_days": null}', false), ('{"max_days": 366, "note": 1}', false), ('366', false)) AS t(v, want);
SELECT pg_temp.expect(public.fn_check_setting_account_permissions(jsonb_build_object('rules', jsonb_build_array(jsonb_build_object('who', '{"roles": ["ADMIN"]}'::jsonb, 'roles', '["*"]'::jsonb, 'actions', v)))), want, v::text)
FROM (VALUES ('["deactivate", "set_extra_depts", "grant_dept"]'::jsonb, true), ('["change_role", "set_end_date", "reactivate"]', true), ('["revoke_dept"]', false), ('["grant_dept", "grant_dept"]', false)) AS t(v, want);
SELECT pg_temp.expect(public.fn_check_setting_roles(jsonb_build_object('roles', '{"COMPANY_ADMIN": {"name": "a"}, "ADMIN": {"name": "b"}, "DEPT_MANAGER": {"name": "c"}, "EMPLOYEE": {"name": "d"}, "NEW_HIRE": {"name": "e"}}'::jsonb || v)), want, v::text)
FROM (VALUES ('{"HEAD": {"name": "h", "can": ["open_extra_a"]}}'::jsonb, true), ('{"ADMIN": {"name": "b", "can": ["open_extra_a", "review_a"]}}', true), ('{"COMPANY_ADMIN": {"name": "a", "can": ["open_extra_a"]}}', false), ('{"HEAD": {"name": "h", "can": ["open_a"]}}', false)) AS t(v, want);
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_04: a non-owner applied the migration'
    exit 1
fi
grep -F 'must be able to reference' <<<"$output"

# 4. Applied twice, and after the undo, everything is as before, and the rows stay. After the undo rag_app only reads. The undo stops on the new words.
before=$(psql_fixture -c "$catalog")
rows="SELECT dept_code, valid_from, valid_until FROM public.user_dept_grant; SELECT setting_value FROM public.system_setting WHERE setting_key = 'dept_grants';"
after=$({
    printf '%s\n' 'BEGIN;' "INSERT INTO public.user_account (user_id, login_id, name, status) VALUES ('00000000-0000-4000-8000-0000000031a4', 'lent', 'lent', 'active');" \
        "INSERT INTO public.user_dept_grant (user_id, dept_code, valid_from, valid_until) VALUES ('00000000-0000-4000-8000-0000000031a4', 'HR', '2027-01-01', '2027-01-31');" \
        "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('dept_grants', '{\"max_days\": 30}');" 'SET LOCAL ROLE rag_db_migrator;' 'SET LOCAL search_path = pg_catalog, pg_temp;'
    cat "$undo_file"
    printf '%s\n' "SELECT has_table_privilege('rag_app', 'public.user_dept_grant', 'SELECT') AND NOT has_any_column_privilege('rag_app', 'public.user_dept_grant', 'INSERT, UPDATE');"
    cat "$mig_file" "$mig_file"
    printf 'RESET search_path;\n%s\n%s\nROLLBACK;\n' "$catalog" "$rows"
} | psql_fixture 2>/dev/null)
test "$after" = "t
$before
HR|2027-01-01|2027-01-31
{\"max_days\": 30}"
undo_stops() {
    if output=$({
        printf '%s\n' 'BEGIN;' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('$1', '$2') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;" 'SET LOCAL ROLE rag_db_migrator;'
        cat "$undo_file"
        printf 'ROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261231_04: the undo ran with a stored $1"
        exit 1
    fi
    grep -F "The stored $1 names" <<<"$output"
}
undo_stops account_permissions '{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": ["reactivate", "grant_dept"]}]}'
undo_stops roles '{"roles": {"COMPANY_ADMIN": {"name": "a"}, "ADMIN": {"name": "b", "can": ["open_extra_a"]}, "DEPT_MANAGER": {"name": "c"}, "EMPLOYEE": {"name": "d"}, "NEW_HIRE": {"name": "e"}}}'

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_04 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_04 departments opened for a time with narrow rights and rows that stay taken back, dept_grants, three account actions and one work of a role, stored rows as before, undo keeps the grants\n'
