#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261226_02_document_pack_type_statistics.sql"

# 1. One object with the most common pairs, owned by the migration role.
test "$(psql_fixture -c "SELECT stxowner::regrole || ' ' || stxkind::text || ' ' || pg_get_statisticsobjdef(oid) FROM pg_statistic_ext WHERE stxrelid = 'public.document'::regclass")" = \
    'rag_db_migrator {m} CREATE STATISTICS public.st_document_pack_type (mcv) ON doc_type, knowledge_pack FROM document'

# 2. The UNDO statement in the header leaves nothing behind, the file puts the same object back, and a second run changes
#    nothing. Everything else in the schema stays as it was. All of it is rolled back.
undo=$(sed -n 's/^-- UNDO: //p' "$mig_file")
[[ $undo == 'DROP STATISTICS '*';' ]]
# The migration role may not create temporary tables on a deployed database, so the notes are taken as postgres.
look() {
    cat <<SQL
RESET ROLE;
INSERT INTO pg_temp.seen SELECT '$1',
    (SELECT coalesce(string_agg(concat_ws(' ', stxname, stxowner::regrole, stxkind, pg_get_statisticsobjdef(oid)), '|' ORDER BY stxname), '') FROM pg_statistic_ext),
    (SELECT md5(string_agg(x, '|' ORDER BY x)) FROM (
        SELECT concat_ws(' ', a.attrelid::regclass, attname, atttypid::regtype, attnotnull, attacl) AS x FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        WHERE c.relnamespace = 'public'::regnamespace AND attnum > 0
        UNION ALL SELECT concat_ws(' ', conrelid::regclass, conname, pg_get_constraintdef(oid)) FROM pg_constraint WHERE connamespace = 'public'::regnamespace
        UNION ALL SELECT concat_ws(' ', oid::regclass, relkind, relowner::regrole, relacl) FROM pg_class WHERE relnamespace = 'public'::regnamespace) s);
SET LOCAL ROLE rag_db_migrator;
SQL
}
result=$({
    printf '%s\n' 'BEGIN;' 'SET LOCAL search_path = pg_catalog, pg_temp;' 'CREATE TEMP TABLE seen (step text, statistics text, rest text);'
    look applied; printf '%s\n' "$undo"
    look undone; cat "$mig_file"
    look again; cat "$mig_file"
    look twice; printf '%s\n' "$undo"
    look undone_again
    cat <<'SQL'
RESET ROLE;
SELECT 'same=' || ((SELECT count(DISTINCT statistics) = 1 AND min(statistics) LIKE 'st\_document\_pack\_type %' FROM pg_temp.seen WHERE step IN ('applied', 'again', 'twice'))
    AND (SELECT count(DISTINCT statistics) = 1 AND min(statistics) = '' FROM pg_temp.seen WHERE step LIKE 'undone%')
    AND (SELECT count(DISTINCT rest) = 1 AND count(rest) = 5 FROM pg_temp.seen));
ROLLBACK;
SQL
} | psql_fixture)
grep -qx 'same=true' <<<"$result"

# 3. ANALYZE in the same transaction fills it from the rows: a pair that always comes together is no longer read as independent.
result=$({
    cat <<'SQL'
BEGIN;
SET LOCAL session_replication_role = replica;
INSERT INTO public.document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner)
SELECT 'contract-stat-' || n, 't', CASE WHEN n % 2 = 0 THEN 'standard_template' ELSE 'benchmark_reference' END, 2,
       CASE WHEN n % 2 = 0 THEN 'it_service' ELSE 'ecommerce' END, 'COMMON' FROM generate_series(1, 200) n;
SET LOCAL ROLE rag_db_migrator;
SET LOCAL search_path = pg_catalog, pg_temp;
SQL
    cat "$mig_file"
    cat <<'SQL'
RESET ROLE;
SELECT 'filled=' || bool_or(m.values = ARRAY['standard_template', 'it_service'] AND m.frequency > 1.5 * m.base_frequency)
FROM pg_statistic_ext s JOIN pg_statistic_ext_data d ON d.stxoid = s.oid, pg_mcv_list_items(d.stxdmcv) m WHERE s.stxname = 'st_document_pack_type';
ROLLBACK;
SQL
} | psql_fixture)
grep -qx 'filled=true' <<<"$result"

# 4. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261226_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261226_02 pack and document type statistics, filled at once, undone without a trace, idempotent\n'
