#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_11_original_gone.sql"
undo_file="infra/database/proposals/v2.4/original-gone.rollback.sql"
catalog="SELECT format_type(atttypid, atttypmod), attnotnull, atthasdef, attacl FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attname = 'original_gone_at'; SELECT relowner, relacl FROM pg_class WHERE oid = 'public.document_intake'::regclass;"
may_update() { psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('$1', attrelid, attnum, 'UPDATE')"; }

# 1. One empty column that only rag_pipeline may change. Every other column of the ledger stays closed, and nobody gained DELETE.
test "$(psql_fixture -c "SELECT format_type(atttypid, atttypmod) || attnotnull || atthasdef FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attname = 'original_gone_at'")" = 'timestamp with time zonefalsefalse'
test "$(may_update rag_pipeline)" = original_gone_at
test -z "$(may_update rag_app)$(may_update rag_batch)"
test "$(psql_fixture -c "SELECT count(*) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r WHERE has_table_privilege(r, 'public.document_intake', 'DELETE, TRUNCATE')")" = 0

# 2. As rag_pipeline: the mark can be set and cleared, the version of the original cannot be changed.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_pipeline;
UPDATE public.document_intake SET original_gone_at = now() WHERE original_gone_at IS NULL;
UPDATE public.document_intake SET original_gone_at = NULL WHERE original_gone_at IS NOT NULL;
DO $ledger$
BEGIN
    UPDATE public.document_intake SET object_version_id = 'other', original_gone_at = now();
    RAISE EXCEPTION 'contract 20261227_11: rag_pipeline changed the ledger';
EXCEPTION WHEN insufficient_privilege THEN NULL;
END;
$ledger$;
ROLLBACK;
SQL

# 3. Undo takes the right away and keeps the column; applying again twice gives the same catalog as before.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$undo_file"
    printf '%s\n' "SELECT 'undone ' || has_column_privilege('rag_pipeline', 'public.document_intake', 'original_gone_at', 'UPDATE');"
    cat "$mig_file" "$mig_file"
    printf 'RESET search_path;\n%s\nROLLBACK;\n' "$catalog"
} | psql_fixture 2>/dev/null)
test "$after" = "undone false
$before"

# 4. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_11: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_11 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_11 original_gone_at is the only column of document_intake rag_pipeline may change, undo and apply again, owner gate, idempotent\n'
