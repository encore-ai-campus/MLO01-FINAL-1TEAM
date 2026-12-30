#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261226_01_upload_formats.sql"

catalog() {
    psql_fixture -c "SELECT a.attrelid::regclass, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attacl, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid IN ('public.document_version'::regclass, 'public.document_intake'::regclass, 'public.pipeline_job'::regclass)
          AND a.attname IN ('source_format', 'convert_warnings', 'reservation_source_format') ORDER BY 1, 2" \
        -c "SELECT conrelid::regclass, conname, convalidated, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conname IN ('chk_document_version_source_format', 'chk_document_version_convert_warnings', 'chk_document_intake_source_format',
                          'chk_pipeline_job_reservation', 'chk_pipeline_job_reservation_source_format', 'chk_system_setting_upload_formats') ORDER BY 2"
}

# 1. Four columns, six validated checks, and only the reservation column has its own grant. The app cannot read the queue columns.
test "$(psql_fixture -c "SELECT string_agg(attrelid::regclass || '.' || attname || ':' || attnotnull || ':' || coalesce(attacl::text, ''), ' ' ORDER BY attrelid::regclass::text, attname) FROM pg_attribute WHERE attrelid IN ('public.document_version'::regclass, 'public.document_intake'::regclass, 'public.pipeline_job'::regclass) AND attname IN ('source_format', 'convert_warnings', 'reservation_source_format')")" = \
    'document_intake.source_format:true: document_version.convert_warnings:true: document_version.source_format:true: pipeline_job.reservation_source_format:false:{rag_pipeline=w/rag_db_migrator}'
test "$(catalog | grep -c '|t|CHECK')" = 6
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 15
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_pipeline', attrelid, attnum, 'UPDATE')")" = 15
test "$(psql_fixture -c "SELECT has_column_privilege('rag_app', 'public.document_version', 'convert_warnings', 'SELECT') AND has_column_privilege('rag_app', 'public.document_version', 'source_format', 'SELECT') AND NOT has_column_privilege('rag_app', 'public.document_version', 'convert_warnings', 'INSERT') AND NOT has_column_privilege('rag_pipeline', 'public.document_version', 'convert_warnings', 'UPDATE') AND NOT has_column_privilege('rag_pipeline', 'public.document_intake', 'source_format', 'UPDATE') AND NOT has_column_privilege('rag_app', 'public.pipeline_job', 'reservation_source_format', 'SELECT')")" = t
# Rows from before are Markdown without warnings.
test "$(psql_fixture -c "SELECT source_format = 'md' AND convert_warnings = '{}' FROM public.document_version WHERE doc_id = 'fixture-doc'")" = t

# 2. As rag_pipeline: a reservation with a format is confirmed into the receipt and the version; the old app's reservation without one still works.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.attempt(p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN GET STACKED DIAGNOSTICS v_got = CONSTRAINT_NAME; v_got := SQLSTATE || ' ' || v_got;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261226_01 [%]: expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.reserve(p_status text, p_format text, p_intake text DEFAULT 'gen_random_uuid()') RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, trace_id, reservation_intake_id, reservation_uploaded_by,'
                  ' reservation_source_type, reservation_warnings, reservation_requires_review, reservation_source_format)'
                  ' VALUES (''00000000-0000-4000-8000-000000000071'', ''ingest'', %L, ''fixture-doc'', ''trace-71'', %s, ''00000000-0000-4000-8000-000000000021'','
                  ' ''official_policy'', ''{}'', false, %s)', p_status, p_intake, p_format)
$f$;
CREATE FUNCTION pg_temp.version(p_format text, p_warnings text) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.document_version (doc_id, doc_version, raw_markdown, content_hash, source_format, convert_warnings)'
                  ' VALUES (''fixture-doc'', ''v9.9'', ''x'', ''contract'', %s, %s)', p_format, p_warnings)
$f$;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.attempt(pg_temp.reserve('reserved', f), w) FROM (VALUES ('''pdf''', ''), ('''md''', ''), ('NULL', ''),
    ('''hwp''', '23514 chk_pipeline_job_reservation_source_format')) AS c(f, w);
SELECT pg_temp.attempt(pg_temp.reserve('pending', '''pdf'''), '23514 chk_pipeline_job_reservation');
SELECT pg_temp.attempt('INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key, reservation_source_format) VALUES (''ingest'', ''pending'', ''x'', ''pdf'')',
                       '23514 chk_pipeline_job_reservation');
SELECT pg_temp.attempt(pg_temp.version(f, w), e) FROM (VALUES
    ('''docx''', '''{}''', ''), ('DEFAULT', 'DEFAULT', ''), ('''pdf''', 'ARRAY[''WARN:CONVERT_IMAGE:3:p3,p5-7'', ''WARN:CONVERT_TOC:12'']', ''),
    ('''PDF''', '''{}''', '23514 chk_document_version_source_format'), ('NULL', '''{}''', '23502 '), ('''pdf''', 'NULL', '23502 '),
    ('''pdf''', 'ARRAY[''WARN:CONVERT_IMAGE:1'', NULL]', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY[NULL]::text[]', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY[ARRAY[''WARN:CONVERT_IMAGE:1'']]', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY[''WARN:CONVERT_IMAGE:1 text of the document'']', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY[E''WARN:CONVERT_IMAGE:1\nWARN:CONVERT_TOC:1'']', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY[E''WARN:CONVERT_IMAGE:1\n'']', '23514 chk_document_version_convert_warnings'),
    ('''pdf''', 'ARRAY['''']', '23514 chk_document_version_convert_warnings')) AS c(f, w, e);
-- Confirming an upload: the format moves from the reservation to the receipt.
DO $confirm$
DECLARE
    iid constant uuid := '00000000-0000-4000-8000-000000000072';
BEGIN
    EXECUTE pg_temp.reserve('reserved', '''hwpx''', quote_literal(iid));
    INSERT INTO public.document_intake (intake_id, doc_lineage_key, kind, via, source_type, object_uri, object_version_id, file_hash, uploaded_by, trace_id, source_format)
    VALUES (iid, 'fixture-doc', 'ingest', 'upload', 'official_policy', 's3://raw/fixture-doc.md', 'v1', repeat('b', 64), '00000000-0000-4000-8000-000000000021', 'trace-71', 'hwpx');
    UPDATE public.pipeline_job SET job_status = 'pending', intake_id = iid, reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
        reservation_warnings = NULL, reservation_requires_review = NULL, reservation_source_format = NULL WHERE trace_id = 'trace-71';
END;
$confirm$;
ROLLBACK;
SQL

# 3. upload_formats as rag_app: valid values pass, everything else is a check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261226_01 upload_formats=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.formats(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"allowed": ["md", "docx", "hwpx", "pdf"], "review": ["docx", "hwpx", "pdf"], "max_pages": 300, "timeout_seconds": 60}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    (pg_temp.formats()), (pg_temp.formats('{"allowed": ["md"], "review": []}')), (pg_temp.formats('{"review": ["md"]}')),
    (pg_temp.formats('{"max_pages": 1, "timeout_seconds": 5}')), (pg_temp.formats('{"max_pages": 600, "timeout_seconds": 300}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), (pg_temp.formats() - 'allowed'), (pg_temp.formats() - 'review'), (pg_temp.formats() - 'max_pages'),
    (pg_temp.formats() - 'timeout_seconds'), (pg_temp.formats('{"typo": 1}')), (pg_temp.formats('{"allowed": ["docx", "hwpx", "pdf"]}')),
    (pg_temp.formats('{"allowed": []}')), (pg_temp.formats('{"allowed": "md", "review": []}')), (pg_temp.formats('{"allowed": ["md", "md"], "review": []}')),
    (pg_temp.formats('{"allowed": ["md", "hwp"], "review": []}')), (pg_temp.formats('{"allowed": ["md"]}')), (pg_temp.formats('{"review": null}')),
    (pg_temp.formats('{"max_pages": 0}')), (pg_temp.formats('{"max_pages": 601}')), (pg_temp.formats('{"max_pages": "300"}')),
    (pg_temp.formats('{"timeout_seconds": 4}')), (pg_temp.formats('{"timeout_seconds": 301}')), (pg_temp.formats('{"timeout_seconds": 60.5}'))) AS bad(v);
ROLLBACK;
SQL

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_upload_formats;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261226_01: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: upload_formats.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261226_01: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261226_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261226_01 upload formats, conversion warnings, the upload_formats check, grants, idempotent\n'
