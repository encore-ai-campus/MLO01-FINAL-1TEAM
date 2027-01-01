#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_02_account_end_date.sql"
undo_file="infra/database/proposals/v2.4/account-end-date.rollback.sql"
job="public.fn_deactivate_expired_accounts()"
catalog="
SELECT attname, format_type(atttypid, atttypmod), attnotnull, attacl FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum;
SELECT attname, attacl FROM pg_attribute WHERE attrelid = 'public.offboarding_purge'::regclass AND attnum > 0 ORDER BY attnum;
SELECT relname, relacl FROM pg_class WHERE oid IN ('public.user_account'::regclass, 'public.offboarding_purge'::regclass) ORDER BY relname;
SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_deactivate_expired_accounts', 'fn_check_setting_account_permissions') ORDER BY proname;"

# 1. Who may do what: rag_app reads and changes the column, rag_auth and rag_pipeline read it, rag_batch only calls the function.
test "$(psql_fixture -c "SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_auth', 'rag_batch', 'rag_pipeline']) AS r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) AS p WHERE has_column_privilege(r, 'public.user_account', 'access_end_date', p) AND NOT (r = 'rag_batch' AND p = 'SELECT')")" = rag_app:SELECT,rag_app:UPDATE,rag_auth:SELECT,rag_pipeline:SELECT
test "$(psql_fixture -c "SELECT count(*) FROM unnest(ARRAY['rag_app', 'rag_pipeline']) AS r WHERE has_column_privilege(r, 'public.user_account', 'password_hash', 'SELECT')")" = 0
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_batch', 'public.user_account', 'INSERT, UPDATE') OR has_any_column_privilege('rag_pipeline', 'public.user_account', 'INSERT, UPDATE')")" = f
test "$(psql_fixture -c "SELECT string_agg(r, ',') FROM unnest(ARRAY['rag_app', 'rag_auth', 'rag_batch', 'rag_pipeline']) AS r WHERE has_function_privilege(r, '$job', 'EXECUTE')")" = rag_batch
test "$(psql_fixture -c "SELECT prosecdef, proowner = 'rag_db_migrator'::regrole, proconfig FROM pg_proc WHERE oid = '$job'::regprocedure")" = 't|t|{"search_path=pg_catalog, pg_temp"}'

test "$(psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.offboarding_purge'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_app', attrelid, attnum, 'SELECT')")" = by_hand,deactivated_at,reason,state,user_id
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_app', 'public.offboarding_purge', 'INSERT, UPDATE') OR has_table_privilege('rag_app', 'public.offboarding_purge', 'DELETE') OR has_any_column_privilege('rag_batch', 'public.offboarding_purge', 'SELECT')")" = f

# 2. The function closes approved accounts whose last day has passed and nobody else, leaves one audit row each, and a second call finds nobody.
#    The setting takes the three actions, a rule without them as before, and nothing else.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL TIME ZONE 'UTC';
INSERT INTO public.user_account (login_id, name, status, access_end_date)
SELECT 'end-' || n, 'end', status, (now() AT TIME ZONE 'Asia/Seoul')::date + days
FROM (VALUES ('yesterday', 'active', -1), ('today', 'active', 0), ('tomorrow', 'active', 1), ('none', 'active', NULL), ('waiting', 'pending', -1), ('closed', 'inactive', -1)) AS v(n, status, days);
SET LOCAL ROLE rag_batch;
DO $contract$
BEGIN
    IF public.fn_deactivate_expired_accounts() <> 1 OR public.fn_deactivate_expired_accounts() <> 0 THEN
        RAISE EXCEPTION 'contract 20261231_02: wrong number of closed accounts';
    END IF;
    BEGIN
        UPDATE public.user_account SET status = 'active' WHERE false;
        RAISE EXCEPTION 'contract 20261231_02: rag_batch changed an account by itself';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$contract$;
RESET ROLE;
DO $contract$
DECLARE
    v_last TEXT := ((now() AT TIME ZONE 'Asia/Seoul')::date - 1)::text;
BEGIN
    IF (SELECT string_agg(login_id, ',' ORDER BY login_id) FROM public.user_account WHERE login_id LIKE 'end-%' AND status = 'inactive') <> 'end-closed,end-yesterday' THEN
        RAISE EXCEPTION 'contract 20261231_02: the wrong accounts were closed';
    END IF;
    IF (SELECT array_agg(jsonb_build_array(u.login_id, a.actor_user_id, a.detail_json)) FROM public.auth_audit_log a JOIN public.user_account u ON u.user_id = a.target_user_id
        WHERE a.action = 'deactivate' AND u.login_id LIKE 'end-%')
       IS DISTINCT FROM ARRAY[jsonb_build_array('end-yesterday', NULL, jsonb_build_object('reason', 'access_end_date_expired', 'access_end_date', v_last, 'source', 'rag_batch_0300'))] THEN
        RAISE EXCEPTION 'contract 20261231_02: wrong audit rows';
    END IF;
END;
$contract$;
CREATE FUNCTION pg_temp.expect(p_actions jsonb, p_want boolean) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    IF public.fn_check_setting_account_permissions(jsonb_build_object('rules', jsonb_build_array('{"who": {"roles": ["ADMIN"]}, "roles": ["*"]}'::jsonb || p_actions))) IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261231_02 % : expected %', p_actions, p_want;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, true) FROM (VALUES ('{}'::jsonb), ('{"actions": ["change_role"]}'), ('{"actions": ["reactivate", "set_end_date", "change_role"]}')) AS ok(v);
SELECT pg_temp.expect(v, false) FROM (VALUES ('{"actions": []}'::jsonb), ('{"actions": null}'), ('{"actions": "change_role"}'), ('{"actions": ["*"]}'), ('{"actions": ["deactivate"]}'), ('{"actions": ["reactivate", "reactivate"]}'), ('{"action": ["change_role"]}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_02: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 4. Applied twice, and after the undo, everything is as before. Rows stored before and the dates stay. The undo stops on stored actions.
before=$(psql_fixture -c "$catalog")
rows="SELECT setting_value FROM public.system_setting WHERE setting_key = 'account_permissions';
SELECT access_end_date FROM public.user_account WHERE login_id = 'end-kept';"
for stored in '{"rules": []}' '{"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"]}]}'; do
    after=$({
        printf 'BEGIN;\n%s\n%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('account_permissions', '$stored') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;" \
            "INSERT INTO public.user_account (login_id, name, status, access_end_date) VALUES ('end-kept', 'end', 'active', '2030-01-31');"
        printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
        cat "$undo_file" "$mig_file" "$mig_file"
        printf 'RESET search_path;\n%s\n%s\nROLLBACK;\n' "$catalog" "$rows"
    } | psql_fixture 2>/dev/null)
    test "$after" = "$before
$(psql_fixture -c "SELECT '$stored'::jsonb")
2030-01-31"
done
if output=$({
    printf '%s\n' 'BEGIN;' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('account_permissions', '{\"rules\": [{\"who\": {\"roles\": [\"ADMIN\"]}, \"roles\": [\"*\"], \"actions\": [\"reactivate\"]}]}') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$undo_file"
    printf 'ROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261231_02: the undo ran with stored actions'
    exit 1
fi
grep -F 'names actions' <<<"$output"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_02 the last day of an account, closed by rag_batch through the function only with one audit row each, actions in account_permissions, stored rows as before, undo keeps the dates\n'
