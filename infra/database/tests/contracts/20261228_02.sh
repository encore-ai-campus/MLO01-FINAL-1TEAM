#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_02_batch_checkpoint.sql"
undo_file="infra/database/proposals/v2.4/batch-checkpoint.rollback.sql"
rights="SELECT string_agg(p, ',' ORDER BY p) FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'MAINTAIN']) AS p WHERE has_table_privilege('rag_batch', 'public.pipeline_checkpoint', p);"
others="SELECT md5(string_agg(acl::text, ',' ORDER BY acl::text)) FROM pg_class c, unnest(c.relacl) AS acl WHERE c.oid = 'public.pipeline_checkpoint'::regclass AND acl::text NOT LIKE 'rag_batch=%';"

# 1. rag_batch may add, read and correct a record and may not delete one.
test "$(psql_fixture -c "$rights")" = INSERT,MAINTAIN,SELECT,UPDATE
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_batch;
INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('parquet_archive_auth_audit_log_2020_q1', '{"row_count_verified": true}')
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json;
UPDATE public.pipeline_checkpoint SET metadata_json = '{"row_count_verified": false}' WHERE pipeline_name = 'parquet_archive_auth_audit_log_2020_q1';
DO $delete$
BEGIN
    DELETE FROM public.pipeline_checkpoint;
    RAISE EXCEPTION 'contract 20261228_02: rag_batch deleted a checkpoint';
EXCEPTION WHEN insufficient_privilege THEN NULL;
END;
$delete$;
ROLLBACK;
SQL

# 2. Undo, apply again twice: the rights of everyone else never change.
test "$({
    printf '%s\n' 'BEGIN;' "$others" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$undo_file"
    printf '%s\n' "$rights"
    cat "$mig_file" "$mig_file"
    printf '%s\n' "$rights" 'RESET ROLE;' "$others" 'ROLLBACK;'
} | psql_fixture | awk 'NR == 1 {first = $0; next} $0 == first {print "same"; next} {print}' | paste -sd' ' -)" = 'MAINTAIN,SELECT INSERT,MAINTAIN,SELECT,UPDATE same'

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_02: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 4. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_02 rag_batch may record an archived quarter and not delete a record, undo and apply again, owner gate, idempotent\n'
