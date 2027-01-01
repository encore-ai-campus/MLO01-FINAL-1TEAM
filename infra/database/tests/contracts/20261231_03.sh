#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_03_archive_pin_intake_read.sql"
undo_file="infra/database/proposals/v2.4/archive-pin-intake-read.rollback.sql"
data_file="infra/database/proposals/v2.4/decision-note.data.sql"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
catalog="SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.document_version'::regclass ORDER BY conname;
SELECT attname, attacl FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attnum > 0 ORDER BY attnum;
SELECT relname, relowner, relacl FROM pg_class WHERE relname ~ '^(doc_lineage_event|document_intake\$|document_version\$)' ORDER BY relname;"

# 1. The rights: rag_app reads seven columns of document_intake and changes nothing, rag_batch reads and locks the first quarter and the default partition.
test "$(psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_app', attrelid, attnum, 'SELECT')")" = created_at,intake_id,kind,source_format,source_type,trace_id,via
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_app', 'public.document_intake', 'INSERT, UPDATE') OR has_table_privilege('rag_app', 'public.document_intake', 'DELETE')")" = f
test "$(psql_fixture -c "SELECT bool_and(has_table_privilege('rag_batch', oid, 'SELECT') AND has_table_privilege('rag_batch', oid, 'MAINTAIN') AND NOT has_table_privilege('rag_batch', oid, 'INSERT, UPDATE, DELETE, TRUNCATE')) FROM pg_class WHERE relname IN ('doc_lineage_event_2026_q4', 'doc_lineage_event_default')")" = t

# 2. The archive address, the reads and the first quarter, with the real roles, rolled back.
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
        RAISE EXCEPTION 'contract 20261231_03 % : expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('PIN-1', 'pin', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (doc_id, doc_version, raw_markdown, content_hash) VALUES ('PIN-1', 'v1.0', 'pin', 'pin');
CREATE FUNCTION pg_temp.pin(p_uri text, p_pinned boolean DEFAULT true) RETURNS text LANGUAGE sql AS $f$
    SELECT format('UPDATE public.document_version SET chunk_archive_uri = %L, chunk_archive_version_id = %L, chunk_archive_sha256 = %L WHERE doc_id = ''PIN-1''',
                  p_uri, CASE WHEN p_pinned THEN 'v' END, CASE WHEN p_pinned THEN repeat('a', 64) END)
$f$;
SELECT pg_temp.expect(pg_temp.pin(v), '23514') FROM (VALUES (''), ('   '), (E'\t'), (E' \n\r\t '), (NULL)) AS blank(v);
SELECT pg_temp.expect(pg_temp.pin(v), '') FROM (VALUES ('s3://bucket/key'), (' s3://bucket/a key ')) AS address(v);
SELECT pg_temp.expect(pg_temp.pin(v, false), '') FROM (VALUES ('   '), (NULL), ('s3://bucket/key')) AS unpinned(v);
-- What counts as white space follows the language of the database: U+3000 is a letter in C and white space in ko_KR, en_US and C.UTF-8.
SELECT pg_temp.expect(pg_temp.pin(U&'\3000'), CASE WHEN U&'\3000' ~ '^[[:space:]]$' THEN '23514' ELSE '' END);

SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('SELECT intake_id, kind, via, source_type, source_format, trace_id, created_at FROM public.document_intake', '');
SELECT pg_temp.expect('SELECT v.version_id, i.via FROM public.document_version v LEFT JOIN public.document_intake i ON i.intake_id = v.source_intake_id', '');
SELECT pg_temp.expect(format('SELECT %s FROM public.document_intake', v), '42501')
FROM unnest(ARRAY['*', 'object_uri', 'object_version_id', 'file_hash', 'uploaded_by', 'warnings', 'doc_lineage_key', 'requires_review', 'sync_quarter', 'original_gone_at']) AS v;
SELECT pg_temp.expect('INSERT INTO public.document_intake (kind) VALUES (''upload'')', '42501');
SELECT pg_temp.expect('UPDATE public.document_intake SET via = via', '42501');
SELECT pg_temp.expect('DELETE FROM public.document_intake', '42501');
RESET ROLE;

-- The first quarter: compared, locked and detached by rag_batch. The function keeps half a year, so its text is given a later "now" here.
DO $later$
BEGIN
    EXECUTE replace(pg_get_functiondef('public.fn_detach_doc_lineage_partition(text)'::regprocedure), 'NOW() AT TIME ZONE', '''2027-07-01 00:00+09''::timestamptz AT TIME ZONE');
END;
$later$;
INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('lineage_archive_doc_lineage_event_2026_q4', '{"row_count_verified": true}');
SET LOCAL ROLE rag_batch;
SELECT pg_temp.expect('SELECT count(*) FROM ONLY public.doc_lineage_event_2026_q4', '');
SELECT pg_temp.expect('LOCK TABLE public.doc_lineage_event_2026_q4 IN SHARE MODE', '');
SELECT pg_temp.expect('SELECT count(*) FROM public.doc_lineage_event_default', '');
SELECT pg_temp.expect('DELETE FROM public.doc_lineage_event_2026_q4', '42501');
DO $detach$
BEGIN
    IF public.fn_detach_doc_lineage_partition('2026_q4') <> 'DETACHED:doc_lineage_event_2026_q4' THEN
        RAISE EXCEPTION 'contract 20261231_03: the first quarter was not detached';
    END IF;
END;
$detach$;
RESET ROLE;
ROLLBACK;
SQL

# 3. The migration keeps every reason: the release tool would refuse a changed row. The separate file empties only those the audit row of the same target repeats,
#    and nothing more when it runs twice. The migration still runs without the first quarter.
result=$({
    cat <<'SQL'
BEGIN;
CREATE TEMP TABLE kept (label text, task_id uuid) ON COMMIT DROP;
GRANT SELECT ON kept TO rag_db_migrator;
CREATE FUNCTION pg_temp.task(p_label text, p_kind text, p_target_type text, p_target text, p_status text, p_note text) RETURNS void LANGUAGE sql AS $f$
    WITH made AS (
        INSERT INTO public.review_task (task_type, target_type, target_id, target_dept_owner, status, decided_by, decision_note, decided_at)
        SELECT p_kind, p_target_type, p_target, 'HR', p_status, user_id, p_note, now() FROM public.user_account LIMIT 1 RETURNING task_id)
    INSERT INTO kept SELECT p_label, task_id FROM made
$f$;
INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json)
SELECT v.action, (SELECT user_id FROM public.user_account LIMIT 1), v.detail::jsonb FROM (VALUES
    ('doc_reject', '{"doc_id": "R-1", "version_id": "00000000-0000-4000-8000-0000000000a1", "reason": "reason 1"}'),
    ('doc_unpublish', '{"doc_id": "R-1", "version_id": "00000000-0000-4000-8000-0000000000a1", "reason": "reason 2"}')) AS v(action, detail);
SELECT pg_temp.task(v.label, v.kind, v.target_type, v.target, v.status, v.note) FROM (VALUES
    ('a rejected version', 'doc_classify', 'document_version', '00000000-0000-4000-8000-0000000000a1', 'rejected', 'reason 1'),
    ('b rejected document', 'doc_classify', 'document', 'R-1', 'rejected', 'reason 1'),
    ('c withdrawn', 'quarterly_overdue', 'document', 'R-1', 'rejected', 'reason 2'),
    ('d other reason', 'doc_classify', 'document_version', '00000000-0000-4000-8000-0000000000a1', 'rejected', 'reason 9'),
    ('e other version', 'doc_classify', 'document_version', '00000000-0000-4000-8000-0000000000a2', 'rejected', 'reason 1'),
    ('f other action', 'quarterly_overdue', 'document', 'R-1', 'rejected', 'reason 1'),
    ('g dictionary', 'ontology_candidate', 'ontology_concept', 'R-1', 'rejected', 'reason 1'),
    ('h approved', 'quarterly_overdue', 'document', 'R-1', 'approved', 'reason 2'),
    ('i candidate from a document', 'dict_candidate', 'document', 'R-1', 'rejected', 'reason 1')) AS v(label, kind, target_type, target, status, note);
SQL
    notes="SELECT string_agg(left(label, 1) || CASE WHEN decision_note IS NULL THEN '-' ELSE '+' END, ' ' ORDER BY label) FROM kept JOIN public.review_task USING (task_id) WHERE status <> 'pending' AND decided_by IS NOT NULL AND decided_at IS NOT NULL;"
    as_migrator "$mig_file"
    printf '%s\n' "$notes" 'ALTER TABLE public.doc_lineage_event DETACH PARTITION public.doc_lineage_event_2026_q4;' 'DROP TABLE public.doc_lineage_event_2026_q4;'
    as_migrator "$mig_file"
    printf '%s\n' "$notes"
    as_migrator "$data_file"
    printf '%s\n' "$notes"
    as_migrator "$data_file"
    printf '%s\n' "$notes" 'ROLLBACK;'
} | psql_fixture 2>&1)
grep -F '3 rejected tasks keep decision_note' <<<"$result" > /dev/null
test "$(grep '^a[-+] ' <<<"$result" | paste -sd, -)" = 'a+ b+ c+ d+ e+ f+ g+ h+ i+,a+ b+ c+ d+ e+ f+ g+ h+ i+,a- b- c- d+ e+ f+ g+ h+ i+,a- b- c- d+ e+ f+ g+ h+ i+'

# 4. A pinned blank address already in the table stops the migration with the number of rows only, and a role that does not own the tables is refused.
if output=$({
    printf '%s\n' 'BEGIN;'
    as_migrator "$undo_file"
    printf '%s\n' "UPDATE public.document_version SET chunk_archive_uri = '  ', chunk_archive_version_id = 'v', chunk_archive_sha256 = repeat('a', 64) WHERE doc_id = 'fixture-doc';"
    as_migrator "$mig_file"
    printf 'ROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261231_03: applied over a pinned blank address'
    exit 1
fi
grep -F '1 rows of document_version pin an archive without an address' <<<"$output"
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_03: a non-owner applied the migration'
    exit 1
fi
grep -F 'must be owned by the migration role' <<<"$output"

# 5. Undone and applied again, everything is as before. The undo takes the reads away and puts the constraint of 20261208_02 back.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\n'
    as_migrator "$undo_file"
    printf '%s\n' "SELECT has_any_column_privilege('rag_app', 'public.document_intake', 'SELECT'), has_table_privilege('rag_batch', 'public.doc_lineage_event_2026_q4', 'SELECT, MAINTAIN'), convalidated, pg_get_constraintdef(oid) LIKE '%space%' FROM pg_constraint WHERE conname = 'chk_document_version_archive_pin';"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\nROLLBACK;\n' "$catalog"
} | psql_fixture 2>/dev/null)
test "$after" = "f|f|t|f
$before"

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_03 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_03 a pinned archive needs an address, rag_app reads seven columns of document_intake, rag_batch locks and detaches the first lineage quarter, existing reasons kept, emptied by the separate file only where the audit row has them, undo and apply twice\n'
