#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_01_quarter_kst.sql"
undo_file="infra/database/proposals/v2.4/quarter-kst.rollback.sql"
tables="'auth_audit_log', 'answer_feedback', 'doc_lineage_event'"
functions="'fn_ensure_next_quarter_partitions', 'fn_detach_archived_partition', 'fn_ensure_doc_lineage_partitions', 'fn_detach_doc_lineage_partition'"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
# Everything about the tables and functions except the bounds and the function text.
shape="SELECT md5(string_agg(line, E'\\\\n' ORDER BY line)) FROM (
    SELECT concat_ws('|', c.oid, c.relname, c.relowner, c.relacl, c.relispartition) FROM pg_class c WHERE c.relname ~ '^(auth_audit_log|answer_feedback|doc_lineage_event)'
    UNION ALL SELECT concat_ws('|', i.indexrelid, pg_get_indexdef(i.indexrelid), i.indisvalid, h.inhparent) FROM pg_index i LEFT JOIN pg_inherits h ON h.inhrelid = i.indexrelid
        WHERE i.indrelid::regclass::text ~ '^(public[.])?(auth_audit_log|answer_feedback|doc_lineage_event)'
    UNION ALL SELECT concat_ws('|', c.conrelid, c.conname, pg_get_constraintdef(c.oid), c.convalidated, c.conislocal, c.coninhcount) FROM pg_constraint c
        WHERE c.conrelid::regclass::text ~ '^(public[.])?(auth_audit_log|answer_feedback|doc_lineage_event)'
    UNION ALL SELECT concat_ws('|', g.tgrelid, g.tgfoid, g.tgtype, g.tgenabled, g.tgparentid <> 0) FROM pg_trigger g
        WHERE g.tgrelid::regclass::text ~ '^(public[.])?(auth_audit_log|answer_feedback|doc_lineage_event)'
    UNION ALL SELECT concat_ws('|', oid, proname, proowner, proacl, prosecdef, proconfig) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($functions)) AS t(line);"
# Each regular partition covers the quarter in its name, in the given time zone: how many do, and how many there are.
in_zone() {
    printf '%s\n' "SELECT count(*) FILTER (WHERE bound = format('FOR VALUES FROM (%L) TO (%L)', q AT TIME ZONE '$1', (q + interval '3 months') AT TIME ZONE '$1')) = count(*) AND count(*) >= 9
    FROM (SELECT pg_get_expr(c.relpartbound, c.oid) AS bound, to_date(split_part(right(c.relname, 7), '_q', 1) || lpad((right(c.relname, 1)::int * 3 - 2)::text, 2, '0'), 'YYYYMM')::timestamp AS q
          FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent::regclass::text IN ($tables) AND c.relname !~ '_default\$') AS p;"
}

# 1. Bounds of Korean quarters; the four functions keep the migration role as owner, their search_path and rag_batch as the only caller.
test "$(in_zone Asia/Seoul | psql_fixture)" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE pronamespace = 'public'::regnamespace AND proname IN ($functions) AND prosecdef AND proowner = 'rag_db_migrator'::regrole AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND prosrc LIKE '%Asia/Seoul%' AND prosrc NOT LIKE '%UTC%' AND has_function_privilege('rag_batch', oid, 'EXECUTE') AND NOT has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE')")" = 4

# 2. Undo and apply again with rows on both sides of midnight and of 09:00: every row is kept and stands in its quarter, the shape is the
#    same, and a second execution changes nothing. In a UTC session, as the release runner uses.
rows="INSERT INTO public.answer_feedback (query_text, feedback_type, created_at) SELECT 'quarter fixture', 'like', t::timestamptz
    FROM unnest(ARRAY['2026-12-31 23:59:59.999999+09', '2027-01-01 00:00+09', '2027-01-01 08:59:59.999999+09', '2027-01-01 09:00+09']) AS t;"
where_rows="SELECT string_agg(right(tableoid::regclass::text, 7), ' ' ORDER BY created_at) FROM public.answer_feedback WHERE query_text = 'quarter fixture';"
result=$({
    printf '%s\n' 'BEGIN;' "SET LOCAL timezone = 'UTC';" "$shape" "$rows" "$where_rows"
    as_migrator "$undo_file"
    printf '%s\n' "$where_rows" "$shape"
    in_zone UTC
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\n' "$where_rows" "$shape"
    in_zone Asia/Seoul
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>/dev/null)
mapfile -t line <<<"$result"
test "${#line[@]}" = 8
korean='2026_q4 2027_q1 2027_q1 2027_q1'
test "${line[1]}|${line[2]}|${line[4]}|${line[5]}|${line[7]}" = "$korean|2026_q4 2026_q4 2026_q4 2027_q1|t|$korean|t"
test "${line[0]}|${line[0]}" = "${line[3]}|${line[6]}"

# 3. A removed next quarter comes back with Korean bounds although the session counts in UTC.
test "$({
    printf '%s\n' 'BEGIN;' "SET LOCAL timezone = 'UTC';" 'SELECT public.fn_ensure_next_quarter_partitions() IS NULL, public.fn_ensure_doc_lineage_partitions() IS NULL;'
    printf '%s\n' "SELECT format('DROP TABLE public.%s_%s', t, to_char(date_trunc('quarter', now() AT TIME ZONE 'Asia/Seoul') + interval '6 months', 'YYYY\"_q\"Q')) FROM unnest(ARRAY[$tables]) AS t \\gexec"
    printf '%s\n' 'SET LOCAL ROLE rag_batch;' 'SELECT cardinality(public.fn_ensure_next_quarter_partitions() || public.fn_ensure_doc_lineage_partitions());' 'RESET ROLE;'
    in_zone Asia/Seoul
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture | paste -sd, -)" = 'f|f,3,t'

# 4. Partitions of another owner are refused before any change.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.auth_audit_log_default OWNER TO postgres;'
    as_migrator "$mig_file"
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>&1); then
    echo 'contract 20261228_01: a partition of another owner was accepted'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_01 quarters of Korean time, rows kept and moved, shape and grants unchanged, undo and apply again, any session time zone, owner gate, idempotent\n'
