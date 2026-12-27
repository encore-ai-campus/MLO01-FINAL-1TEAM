#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_09_lineage_tables.sql"
tables="'doc_lineage_event', 'cdc_heartbeat', 'doc_lineage_index', 'ops_debug_incident'"
functions="'fn_ensure_doc_lineage_partitions', 'fn_detach_doc_lineage_partition', 'fn_purge_ops_debug_incidents', 'fn_stream_settings', 'fn_check_setting_anomaly_rules'"
catalog() {
    psql_fixture -c "SELECT relname, relkind, relowner, relacl, pg_get_expr(relpartbound, oid) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname ~ '^(idx_)?(doc_lineage_|cdc_heartbeat|ops_debug_incident)' ORDER BY relname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($functions) ORDER BY proname"
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
}
# What migration-verify.sql asks of every table and every SECURITY DEFINER function, for the objects of this increment.
safe="SELECT NOT EXISTS (SELECT FROM pg_class c CROSS JOIN unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r WHERE c.relname ~ '^(doc_lineage_|cdc_heartbeat|ops_debug_incident)' AND c.relkind IN ('r', 'p') AND has_table_privilege(r, c.oid, 'DELETE, TRUNCATE'))
    AND (SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($functions) AND prosecdef AND proowner = 'rag_db_migrator'::regrole AND proconfig = ARRAY['search_path=pg_catalog, pg_temp']) = 4"

# 1. Four tables of the migration role, functions and grants: exactly what each service account may do.
test "$(psql_fixture -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname IN ($tables) AND relowner = 'rag_db_migrator'::regrole")" = 4
test "$(psql_fixture -c "$safe")" = t
test "$(psql_fixture -c "SELECT string_agg(r || ' ' || p || ' ' || t, ',' ORDER BY r, t, p) FROM unnest(ARRAY[$tables]) AS t, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) AS p, unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r WHERE has_table_privilege(r, 'public.' || t, p)")" = \
    'rag_app INSERT doc_lineage_event,rag_app SELECT doc_lineage_index,rag_app SELECT ops_debug_incident,rag_batch SELECT doc_lineage_event,rag_batch SELECT ops_debug_incident,rag_pipeline INSERT doc_lineage_event'
test "$(psql_fixture -c "SELECT string_agg(r || ' ' || p.proname, ',' ORDER BY r, p.proname) FROM pg_proc p, unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ($functions) AND has_function_privilege(r, p.oid, 'EXECUTE')")" = \
    'rag_app fn_check_setting_anomaly_rules,rag_batch fn_detach_doc_lineage_partition,rag_batch fn_ensure_doc_lineage_partitions,rag_batch fn_purge_ops_debug_incidents'
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND convalidated AND conname = 'chk_system_setting_anomaly_rules'")" = 1

# 2. Behavior with the real roles, rolled back.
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
        RAISE EXCEPTION 'contract 20261227_09 % : expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.rules(p_path text[] DEFAULT NULL, p_value jsonb DEFAULT NULL) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT CASE WHEN p_path IS NULL THEN v ELSE jsonb_set(v, p_path, p_value) END FROM (SELECT '{"keep_days": 90,
        "ingestion_stuck": {"enabled": true, "seconds": {"markdown": 300, "converted": 360, "batch": 1800}}, "restore_stuck": {"enabled": true, "seconds": 300},
        "grade_a_probe": {"enabled": true, "minutes": 5, "count": 5},
        "mass_document_view": {"enabled": true, "minutes": 10, "count": 30, "levels": ["A", "B"], "other_depts": true},
        "mass_answer_view": {"enabled": true, "minutes": 10, "count": 30, "levels": ["A", "B"]},
        "feedback_spike": {"enabled": true, "minutes": 1440, "count": 10}}'::jsonb AS v) AS d
$f$;
CREATE FUNCTION pg_temp.save(p_value jsonb) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''anomaly_rules'', %L)', p_value)
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(pg_temp.save(v), '') FROM (VALUES
    (pg_temp.rules()), (pg_temp.rules('{keep_days}', '7')), (pg_temp.rules('{keep_days}', '365')), (pg_temp.rules('{mass_answer_view}', '{"enabled": false, "minutes": 10, "count": 30, "levels": []}')),
    (pg_temp.rules('{mass_document_view,levels}', '[]')), (pg_temp.rules('{mass_document_view,other_depts}', 'false')), (pg_temp.rules('{restore_stuck,seconds}', '30')),
    (pg_temp.rules('{mass_document_view}', '{"enabled": false, "minutes": 10, "count": 30, "levels": [], "other_depts": false}')),
    (pg_temp.rules('{ingestion_stuck,seconds,batch}', '86400')), (pg_temp.rules('{feedback_spike,minutes}', '10080')), (pg_temp.rules('{grade_a_probe,count}', '100000'))) AS ok(v);
SELECT pg_temp.expect(pg_temp.save(v), '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), ('[]'), (pg_temp.rules() || '{"typo": 1}'), (pg_temp.rules('{keep_days}', '6')), (pg_temp.rules('{keep_days}', '366')), (pg_temp.rules('{keep_days}', '"90"')),
    (pg_temp.rules('{mass_answer_view,levels}', '[]')), (pg_temp.rules('{mass_document_view}', '{"enabled": true, "minutes": 10, "count": 30, "levels": [], "other_depts": false}')),
    (pg_temp.rules('{restore_stuck,seconds}', '29')), (pg_temp.rules('{ingestion_stuck,seconds,markdown}', '29')), (pg_temp.rules('{restore_stuck,seconds}', '86401')), (pg_temp.rules('{ingestion_stuck,seconds}', '300')),
    (pg_temp.rules('{ingestion_stuck,seconds,typo}', '1')), (pg_temp.rules() #- '{ingestion_stuck,seconds,batch}'), (pg_temp.rules('{grade_a_probe,minutes}', '10081')),
    (pg_temp.rules('{grade_a_probe,count}', '100001')), (pg_temp.rules('{grade_a_probe,levels}', '[]')), (pg_temp.rules('{grade_a_probe,enabled}', '1')),
    (pg_temp.rules('{mass_document_view,levels}', '["A", "A"]')), (pg_temp.rules('{mass_document_view,levels}', '["E"]')), (pg_temp.rules('{mass_document_view,other_depts}', 'null')),
    (pg_temp.rules() #- '{mass_document_view,other_depts}'), (pg_temp.rules() - 'feedback_spike'), (pg_temp.rules('{feedback_spike}', 'null'))) AS bad(v);
SELECT pg_temp.expect('INSERT INTO public.doc_lineage_event (doc_lineage_key, stage, outcome) VALUES (''k'', ''s'', ''ok'')', ''), pg_temp.expect('SELECT 1 FROM public.doc_lineage_event', '42501'),
       pg_temp.expect('SELECT 1 FROM public.ops_debug_incident', ''), pg_temp.expect('SELECT 1 FROM public.doc_lineage_index', ''),
       pg_temp.expect('SELECT public.fn_stream_settings()', '42501'), pg_temp.expect('SELECT public.fn_purge_ops_debug_incidents()', '42501');
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect('INSERT INTO public.doc_lineage_event (doc_lineage_key, stage, outcome) VALUES (''k'', ''s'', ''ok'')', ''),
       pg_temp.expect('SELECT 1 FROM public.ops_debug_incident', '42501'), pg_temp.expect('SELECT 1 FROM public.doc_lineage_index', '42501');
SET LOCAL ROLE rag_batch;
SELECT pg_temp.expect('DELETE FROM public.ops_debug_incident', '42501'), pg_temp.expect('INSERT INTO public.doc_lineage_event (doc_lineage_key, stage, outcome) VALUES (''k'', ''s'', ''ok'')', '42501'),
       pg_temp.expect('SELECT public.fn_stream_settings()', '42501'), pg_temp.expect('SELECT public.fn_detach_doc_lineage_partition(''2020_q1'')', 'P0001');
RESET ROLE;

-- Purge: 90 days without a row, then the saved number; a wrong row deletes nothing. fn_stream_settings returns two rows at most.
CREATE FUNCTION pg_temp.purged(p_days int[]) RETURNS int LANGUAGE sql AS $f$
    TRUNCATE public.ops_debug_incident;
    INSERT INTO public.ops_debug_incident (rule_name, severity, detected_at) SELECT 'r', 'info', now() - make_interval(days => d) FROM unnest(p_days) AS d;
    SELECT public.fn_purge_ops_debug_incidents();
$f$;
DO $purge$
BEGIN
    ASSERT pg_temp.purged('{0, 89, 91}') = 1, 'default 90 days';
    INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('anomaly_rules', pg_temp.rules('{keep_days}', '7')), ('answer_record', '{"mode": "all", "pending_hours": 24, "keep_days": 90}');
    ASSERT pg_temp.purged('{0, 6, 8, 91}') = 2, '7 days';
    ASSERT (SELECT array_agg(setting_key ORDER BY setting_key) FROM public.fn_stream_settings()) = ARRAY['anomaly_rules', 'answer_record'], 'only the two settings';
    ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_anomaly_rules;
    UPDATE public.system_setting SET setting_value = setting_value - 'keep_days' WHERE setting_key = 'anomaly_rules';
    PERFORM pg_temp.expect('SELECT public.fn_purge_ops_debug_incidents()', 'P0001');
    ASSERT (SELECT count(*) FROM public.ops_debug_incident) = 2, 'a wrong row deletes nothing';
END;
$purge$;
ROLLBACK;
SQL

# 3. Partitions: a removed next quarter comes back and rag_batch may read and maintain it; the default partition stays empty.
test "$({
    printf '%s\n' 'BEGIN;' "SELECT public.fn_ensure_doc_lineage_partitions() IS NULL;"
    printf '%s\n' "DO \$d\$ BEGIN EXECUTE format('DROP TABLE public.doc_lineage_event_%s', to_char(now() AT TIME ZONE 'UTC' + interval '6 months', 'YYYY\"_q\"Q')); END \$d\$;"
    printf '%s\n' 'SET LOCAL ROLE rag_batch;' 'SELECT cardinality(public.fn_ensure_doc_lineage_partitions());' 'SELECT cardinality(public.fn_ensure_doc_lineage_partitions());'
    printf '%s\n' "SELECT has_table_privilege('public.doc_lineage_event_' || to_char(now() AT TIME ZONE 'UTC' + interval '6 months', 'YYYY\"_q\"Q'), 'MAINTAIN');" 'ROLLBACK;'
} | psql_fixture | paste -sd, -)" = f,1,0,t

# 4. A role that does not own system_setting is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_09: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 5. Second execution as rag_db_migrator under the restricted search_path changes nothing.
reapply() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nRESET ROLE;\n'
}
before=$(catalog)
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture 2>/dev/null
test "$(catalog)" = "$before"

# 6. After the v2.5 draft put its two unsafe forms back, running this file again removes them.
test "$({
    cat <<'SQL'
BEGIN;
ALTER FUNCTION public.fn_ensure_doc_lineage_partitions() SET search_path = public, pg_temp;
ALTER FUNCTION public.fn_detach_doc_lineage_partition(TEXT) SET search_path = public, pg_temp;
GRANT DELETE ON public.ops_debug_incident TO rag_batch;
SQL
    printf '%s;\n' "$safe"
    reapply
    printf '%s;\nROLLBACK;\n' "$safe"
} | psql_fixture 2>/dev/null | paste -sd, -)" = f,t

# 7. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_anomaly_rules;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('anomaly_rules', '\"marker_value_4b8e\"');"
    reapply
    printf 'ROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_09: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: anomaly_rules.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261227_09: the migration error printed the stored value'
    exit 1
fi

# 8. The undo file removes everything, and the increment goes in again.
test "$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
    cat infra/database/proposals/v2.4/lineage-tables.rollback.sql
    printf '%s\n' "SELECT count(*) FROM pg_class WHERE relname IN ($tables);" "SELECT count(*) FROM pg_proc WHERE proname IN ($functions);"
    reapply
    printf '%s;\nROLLBACK;\n' "$safe"
} | psql_fixture 2>/dev/null | paste -sd, -)" = 0,0,t

# 9. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_09 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_09 lineage tables and grants, partitions, purge by the setting, anomaly_rules check, owner gate, draft forms undone, undo, idempotent\n'
