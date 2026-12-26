#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_03_admin_without_extra_depts.sql"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.user_account'::regclass ORDER BY conname"
    psql_fixture -c "SELECT relacl FROM pg_class WHERE oid = 'public.user_account'::regclass"
}

# 1. One validated CHECK.
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.user_account'::regclass AND conname = 'chk_user_account_admin_without_extra_depts'")" = t

# 2. Only an administrator with additional departments is refused, on INSERT and on both ways an UPDATE gets there.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_db_migrator;
CREATE FUNCTION pg_temp.expect(p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE p_sql;
    EXCEPTION WHEN check_violation THEN GET STACKED DIAGNOSTICS v_got = CONSTRAINT_NAME;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_03 "%" : expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.expect(format('INSERT INTO public.user_account (login_id, name, role, extra_depts) VALUES (%L, %L, %L, %L)', login, login, role, extra), want)
FROM (VALUES
    ('contract-admin', 'admin', '{}', ''), ('contract-manager', 'dept_manager', '{HR,FIN}', ''),
    ('contract-employee', 'employee', '{HR}', ''), ('contract-new-hire', 'new_hire', '{HR}', ''),
    ('contract-wrong', 'admin', '{HR}', 'chk_user_account_admin_without_extra_depts')) AS c(login, role, extra, want);
SELECT pg_temp.expect($$UPDATE public.user_account SET extra_depts = '{HR}' WHERE login_id = 'contract-admin'$$, 'chk_user_account_admin_without_extra_depts');
SELECT pg_temp.expect($$UPDATE public.user_account SET role = 'admin' WHERE login_id = 'contract-manager'$$, 'chk_user_account_admin_without_extra_depts');
SELECT pg_temp.expect($$UPDATE public.user_account SET role = 'admin', extra_depts = '{}' WHERE login_id = 'contract-manager'$$, '');
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_03: a non-owner applied the migration'
    exit 1
fi
grep -F 'The administrator check requires public.user_account to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. Existing accounts that break the rule stop the migration, which tells how many and not which. Emptied, it applies.
wrong_accounts() {
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.user_account DROP CONSTRAINT chk_user_account_admin_without_extra_depts;'
    printf '%s\n' "INSERT INTO public.user_account (login_id, name, role, extra_depts) VALUES ('marker-4b8e-1', 'marker-4b8e', 'admin', '{HR}'), ('marker-4b8e-2', 'marker-4b8e', 'admin', '{HR,FIN}'), ('marker-4b8e-3', 'marker-4b8e', 'dept_manager', '{HR}');"
    printf '%s\n' "$1" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
}
if output=$(wrong_accounts '' | psql_fixture 2>&1); then
    echo 'contract 20261227_03: administrators with additional departments did not stop the migration'
    exit 1
fi
grep -F '2 administrator account(s) have additional departments. Empty extra_depts and run the migration again' <<<"$output"
if grep -F marker-4b8e <<<"$output"; then
    echo 'contract 20261227_03: the migration error printed an account'
    exit 1
fi
wrong_accounts "UPDATE public.user_account SET extra_depts = '{}' WHERE role = 'admin';" | psql_fixture

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_03 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_03 administrators without additional departments, owner gate, stop on existing accounts, idempotent\n'
