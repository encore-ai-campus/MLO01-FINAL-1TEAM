#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_10_company_words.sql"
undo_file="infra/database/proposals/v2.4/company-words.rollback.sql"
names="'fn_check_setting_question_words', 'fn_setting_is_words'"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
catalog="SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($names) ORDER BY proname;
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname = 'chk_system_setting_question_words';"
rows="SELECT setting_key, version, setting_value FROM public.system_setting ORDER BY setting_key;"

# 1. The new functions belong to the migration role and only rag_app may run them. The check is in force.
test "$(psql_fixture -c "SELECT count(*) = 2 AND bool_and(proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND provolatile = 'i' AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($names)")" = t
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conname = 'chk_system_setting_question_words'")" = t

# 2. What rag_app may store.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_key text, p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES (p_key, p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_10 % % : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.many(n int) RETURNS jsonb LANGUAGE sql AS $f$ SELECT jsonb_agg('word' || i) FROM generate_series(1, n) AS i $f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('question_words', '{"leave": [], "money": [], "case": [], "procedure": []}'::jsonb || v, '') FROM (VALUES
    ('{}'::jsonb), ('{"leave": ["안식월", "a b"]}'), (jsonb_build_object('case', pg_temp.many(50))), (jsonb_build_object('money', jsonb_build_array(repeat('가', 40))))) AS ok(v);
SELECT pg_temp.expect('question_words', '{"leave": [], "money": [], "case": [], "procedure": []}'::jsonb || v, '23514') FROM (VALUES
    ('{"leave": ["가"]}'::jsonb), ('{"money": [" 가나"]}'), ('{"case": ["가나", "가나"]}'), ('{"procedure": [1]}'), ('{"leave": "가나"}'), ('{"leave": null}'), ('{"typo": []}'),
    (jsonb_build_object('case', pg_temp.many(51))), (jsonb_build_object('money', jsonb_build_array(repeat('가', 41))))) AS bad(v);
SELECT pg_temp.expect('question_words', '{"leave": [], "money": [], "case": []}', '23514'), pg_temp.expect('question_words', '[]', '23514');
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_10: a non-owner applied the migration'
    exit 1
fi
grep -F 'require public.system_setting to be owned by the migration role' <<<"$output"

# 4. A stored wrong value stops the migration, which names the key and not the value.
if output=$({
    printf 'BEGIN;\nALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_question_words;\n'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('question_words', '{\"leave\": [\"stored-wrong\"]}');"
    as_migrator "$mig_file"
    printf 'ROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261231_10: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'fail the new checks for: question_words' <<<"$output"
if grep -F 'stored-wrong' <<<"$output"; then
    echo 'contract 20261231_10: the migration error printed the stored value'
    exit 1
fi

# 5. Undone and applied again, both twice: no row is lost and the catalog is as before.
before=$(psql_fixture -c "$catalog")
result=$({
    printf '%s\n' 'BEGIN;' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('question_words', '{\"leave\": [\"안식월\"], \"money\": [], \"case\": [], \"procedure\": []}');" \
        "CREATE TEMP TABLE kept ON COMMIT DROP AS ${rows%;};"
    as_migrator "$undo_file"
    as_migrator "$undo_file"
    printf '%s\n' "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($names);"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\n' "SELECT count(*) FROM (TABLE kept EXCEPT ${rows%;}) AS lost;" "$catalog" 'ROLLBACK;'
} | psql_fixture)
test "$result" = "0
0
$before"

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_10 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_10 company words per list, function grants, owner gate, stop on a stored wrong value, undo without a lost row, idempotent\n'
