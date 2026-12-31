#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_10_search_tuning.sql"
ours="'fn_setting_is_weight', 'fn_check_setting_search_tuning', 'fn_check_setting_pack_gate'"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
}

# 1. Two validated CHECKs; the functions belong to the migration role and only rag_app may run them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN ('chk_system_setting_search_tuning', 'chk_system_setting_pack_gate')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 3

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
        RAISE EXCEPTION 'contract 20261227_10 %=% : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
-- The default value of search_tuning with one item replaced.
CREATE FUNCTION pg_temp.tuning(p_path text[] DEFAULT NULL, p_value jsonb DEFAULT NULL) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT CASE WHEN p_path IS NULL THEN v ELSE jsonb_set(v, p_path, p_value) END FROM (SELECT '{"candidates": {"keyword": 30, "vector": 30, "results": 15},
        "fusion": {"rrf_k": 60, "keyword": 1.0, "vector": 1.0, "graph": 1.0, "expansion": 0.4, "related_documents": 0.25},
        "expansion": {"mode": "off", "concepts": 5, "tokens": 20}, "graph": {"seed_documents": 3, "hops": 5},
        "display": {"snippet_chars": 200, "snippets_per_document": 2, "references": 5, "related_laws": 3, "hidden_notices": 3}, "min_ms": 500}'::jsonb AS v) AS d
$f$;
CREATE FUNCTION pg_temp.gate(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"recall_at_5": 0.85, "citation_precision": 0.90, "evaluation_days": 14}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('search_tuning', v, '') FROM (VALUES
    (pg_temp.tuning()), (pg_temp.tuning('{candidates,keyword}', '5')), (pg_temp.tuning('{candidates,keyword}', '100')), (pg_temp.tuning('{candidates,vector}', '100')), (pg_temp.tuning('{candidates,results}', '10')),
    (pg_temp.tuning('{fusion,graph}', '0')), (pg_temp.tuning('{fusion,expansion}', '0.0')), (pg_temp.tuning('{fusion,related_documents}', '0.01')), (pg_temp.tuning('{fusion,keyword}', '10')),
    (pg_temp.tuning('{expansion,mode}', '"hierarchical"')), (pg_temp.tuning('{display,related_laws}', '0')), (pg_temp.tuning('{min_ms}', '300')), (pg_temp.tuning('{min_ms}', '1000'))) AS ok(v);
SELECT pg_temp.expect('search_tuning', v, '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), ('[]'), (pg_temp.tuning() || '{"typo": 1}'), (pg_temp.tuning() - 'min_ms'), (pg_temp.tuning() - 'fusion'), (pg_temp.tuning() #- '{display,references}'),
    (pg_temp.tuning('{graph,typo}', '1')), (pg_temp.tuning('{candidates}', 'null')), (pg_temp.tuning('{candidates,keyword}', '101')), (pg_temp.tuning('{candidates,keyword}', '4')),
    (pg_temp.tuning('{candidates,keyword}', '"30"')), (pg_temp.tuning('{candidates,vector}', '101')), (pg_temp.tuning('{candidates,results}', '9')), (pg_temp.tuning('{fusion,keyword}', '0')),
    (pg_temp.tuning('{fusion,vector}', '0')), (pg_temp.tuning('{fusion,graph}', '0.009')), (pg_temp.tuning('{fusion,graph}', '-1')), (pg_temp.tuning('{fusion,graph}', '1e400')), (pg_temp.tuning('{fusion,graph}', 'false')),
    (pg_temp.tuning('{fusion,rrf_k}', '0')), (pg_temp.tuning('{fusion,rrf_k}', '60.5')), (pg_temp.tuning('{expansion,mode}', '"on"')), (pg_temp.tuning('{expansion,mode}', 'false')), (pg_temp.tuning('{graph,hops}', '6')),
    (pg_temp.tuning('{display,snippet_chars}', '49')), (pg_temp.tuning('{display,snippets_per_document}', '0')), (pg_temp.tuning('{min_ms}', '0')), (pg_temp.tuning('{min_ms}', '299')), (pg_temp.tuning('{expansion,tokens}', '21')), (pg_temp.tuning('{min_ms}', '1001'))) AS bad(v);
SELECT pg_temp.expect('pack_gate', v, '') FROM (VALUES (pg_temp.gate()), (pg_temp.gate('{"recall_at_5": 1, "evaluation_days": 1}')), (pg_temp.gate('{"citation_precision": 0.01, "evaluation_days": 90}'))) AS ok(v);
SELECT pg_temp.expect('pack_gate', v, '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), (pg_temp.gate() - 'evaluation_days'), (pg_temp.gate('{"law_mix_count": 1}')), (pg_temp.gate('{"acl_leak_count": 0}')), (pg_temp.gate('{"recall_at_5": 0}')), (pg_temp.gate('{"recall_at_5": 1.01}')),
    (pg_temp.gate('{"citation_precision": "0.9"}')), (pg_temp.gate('{"citation_precision": null}')), (pg_temp.gate('{"evaluation_days": 0}')), (pg_temp.gate('{"evaluation_days": 91}')), (pg_temp.gate('{"evaluation_days": 14.5}'))) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_10: a non-owner applied the migration'
    exit 1
fi
grep -F 'The search tuning checks require public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
for key in search_tuning pack_gate; do
    if output=$({
        printf '%s\n' 'BEGIN;' "ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_$key;"
        printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('$key', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
        printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
        cat "$mig_file"
        printf '\nROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261227_10: a stored wrong value of $key did not stop the migration"
        exit 1
    fi
    grep -F "system_setting values fail the new checks for: $key." <<<"$output"
    if grep -F marker_value_4b8e <<<"$output"; then
        echo 'contract 20261227_10: the migration error printed the stored value'
        exit 1
    fi
done

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_10 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_10 search_tuning and pack_gate checks per item, channels that may be off, function grants, owner gate, stop on a stored wrong value, idempotent\n'
