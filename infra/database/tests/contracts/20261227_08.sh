#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_08_answer_rules.sql"
ours="'fn_setting_is_ratio', 'fn_setting_is_sentence', 'fn_check_setting_answer_evidence', 'fn_check_setting_answer_texts'"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
}

# 1. Two validated CHECKs; the functions belong to the migration role and only rag_app may run them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN ('chk_system_setting_answer_evidence', 'chk_system_setting_answer_texts')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 4

# 2. Behavior as rag_app inside a rolled-back transaction: the application defaults and company values pass, every wrong value is a
#    check violation (never a cast error).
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
        RAISE EXCEPTION 'contract 20261227_08 %=% : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
-- The default value of answer_evidence changed by p_change.
CREATE FUNCTION pg_temp.evidence(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"evidence_chunks": 5, "similarity_min": 0.21, "followup_min": 0.25, "coverage": {"chunks": 10, "min": 0.40}, "checks": []}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('answer_evidence', pg_temp.evidence(v), '') FROM (VALUES
    ('{}'::jsonb), ('{"evidence_chunks": 1, "similarity_min": 1, "followup_min": 0.000001}'), ('{"coverage": {"chunks": 20, "min": 1, "procedure": null}}'),
    ('{"coverage": {"chunks": 5, "min": 0.4, "procedure": {"one": 0.25, "joined": 0.5}}}'), ('{"checks": [{"piece": "official_documents", "min": 1}]}'),
    ('{"checks": [{"piece": "distinct_documents", "min": 2}, {"piece": "official_documents", "min": 2}], "evidence_chunks": 2}')) AS ok(v);
SELECT pg_temp.expect('answer_evidence', v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), (pg_temp.evidence() - 'checks'), (pg_temp.evidence() - 'coverage'), (pg_temp.evidence('{"typo": 1}')), (pg_temp.evidence('{"evidence_chunks": 0}')),
    (pg_temp.evidence('{"evidence_chunks": 6}')), (pg_temp.evidence('{"evidence_chunks": "5"}')), (pg_temp.evidence('{"similarity_min": 0}')), (pg_temp.evidence('{"similarity_min": 1e-400}')),
    (pg_temp.evidence('{"similarity_min": 1e400}')), (pg_temp.evidence('{"followup_min": 1.01}')), (pg_temp.evidence('{"followup_min": true}')), (pg_temp.evidence('{"coverage": null}')),
    (pg_temp.evidence('{"coverage": {"chunks": 21, "min": 0.4}}')), (pg_temp.evidence('{"coverage": {"chunks": 10, "min": 0}}')), (pg_temp.evidence('{"coverage": {"chunks": 10, "min": 0.4, "procedure": {"one": 0.2}}}')),
    (pg_temp.evidence('{"checks": null}')), (pg_temp.evidence('{"checks": [null]}')), (pg_temp.evidence('{"checks": [{"piece": "coverage", "min": 1}]}')), (pg_temp.evidence('{"checks": [{"piece": "distinct_documents", "min": 1}]}')),
    (pg_temp.evidence('{"checks": [{"piece": "official_documents", "min": 1}, {"piece": "official_documents", "min": 2}]}')),
    (pg_temp.evidence('{"checks": [{"piece": "distinct_documents", "min": 3}], "evidence_chunks": 2}'))) AS bad(v);
SELECT pg_temp.expect('answer_texts', v, '') FROM (VALUES
    ('{}'::jsonb), ('{"insufficient": "No evidence", "cooperation_request": "{dept_name} ({dept_owner})", "standard_template_header": "{title}", "scheduled_revision": "from {effective_from}"}'),
    ('{"legal_disclaimer": {"text": "Ask first", "depts": []}, "personal_guides": {"payroll": "Portal"}}'), (jsonb_build_object('insufficient', repeat('x', 500)))) AS ok(v);
SELECT pg_temp.expect('answer_texts', v, '23514') FROM (VALUES
    ('null'::jsonb), ('{"typo": "x"}'), ('{"insufficient": null}'), ('{"insufficient": ""}'), ('{"insufficient": " x"}'), ('{"insufficient": "a\nb"}'), ('{"insufficient": "a\u2028b"}'), ('{"insufficient": "{dept_name}"}'),
    (jsonb_build_object('insufficient', repeat('x', 501))), ('{"cooperation_request": "{dept_owner}"}'), ('{"cooperation_request": "{dept_name} {title}"}'), ('{"standard_template_header": "{title:>9999999}"}'),
    ('{"standard_template_header": "{title} {title!r}"}'), ('{"standard_template_header": "{{title}}"}'), ('{"standard_template_header": "{{title}title}"}'), ('{"scheduled_revision": "soon"}'),
    ('{"legal_disclaimer": null}'), ('{"legal_disclaimer": {"depts": ["*"]}}'), ('{"legal_disclaimer": {"depts": ["HR", "HR"]}}'), ('{"legal_disclaimer": {"text": "{"}}'),
    ('{"personal_guides": {"vacation": "x"}}'), ('{"personal_guides": {"payroll": 1}}'), ('{"personal_guides": []}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_08: a non-owner applied the migration'
    exit 1
fi
grep -F 'The answer rule checks require public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
for key in answer_evidence answer_texts; do
    if output=$({
        printf '%s\n' 'BEGIN;' "ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_$key;"
        printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('$key', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
        printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
        cat "$mig_file"
        printf '\nROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261227_08: a stored wrong value of $key did not stop the migration"
        exit 1
    fi
    grep -F "system_setting values fail the new checks for: $key." <<<"$output"
    if grep -F marker_value_4b8e <<<"$output"; then
        echo 'contract 20261227_08: the migration error printed the stored value'
        exit 1
    fi
done

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_08 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_08 answer_evidence and answer_texts checks per item, tied limits, exact placeholders, function grants, owner gate, stop on a stored wrong value, idempotent\n'
