#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261210_01_document_workflow_review.sql"

check_state() {
    # 1. Owner gate objects owned by rag_db_migrator.
    test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_class WHERE oid IN (pg_catalog.to_regclass('public.document'), pg_catalog.to_regclass('public.document_intake'), pg_catalog.to_regclass('public.pipeline_job')) AND relowner = 'rag_db_migrator'::regrole")" = 3

    # 2. Single-column CHECK on document.review_reason is chk_document_review_reason and validated.
    test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attname = 'review_reason' AND NOT a.attisdropped WHERE c.conrelid = 'public.document'::regclass AND c.contype = 'c' AND c.conkey = ARRAY[a.attnum]")" = 1
    test "$(psql_fixture -c "SELECT convalidated FROM pg_catalog.pg_constraint WHERE conrelid='public.document'::regclass AND conname='chk_document_review_reason'")" = t

    # 3. document_intake.requires_review type/default and rag_app has no privileges.
    test "$(psql_fixture -c "SELECT format_type(a.atttypid, a.atttypmod) = 'boolean' AND a.attnotnull AND pg_get_expr(d.adbin, d.adrelid) = 'false' FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum WHERE a.attrelid = 'public.document_intake'::regclass AND a.attname = 'requires_review' AND NOT a.attisdropped")" = t
    test "$(psql_fixture -c "SELECT NOT has_table_privilege('rag_app','public.document_intake','SELECT,INSERT,UPDATE,DELETE') AND NOT has_column_privilege('rag_app','public.document_intake','requires_review','SELECT,INSERT,UPDATE')")" = t

    # 4. pipeline_job.reservation_requires_review, validated check, exact 14 UPDATE columns, UPDATE-only attacl, rag_app denied.
    test "$(psql_fixture -c "SELECT format_type(atttypid, atttypmod) = 'boolean' AND NOT attnotnull FROM pg_catalog.pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attname = 'reservation_requires_review' AND NOT attisdropped")" = t
    test "$(psql_fixture -c "SELECT convalidated FROM pg_catalog.pg_constraint WHERE conrelid='public.pipeline_job'::regclass AND conname='chk_pipeline_job_reservation'")" = t
    test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_attribute a WHERE a.attrelid = 'public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND has_column_privilege('rag_pipeline', 'public.pipeline_job', a.attname, 'UPDATE')")" = 14
    test "$(psql_fixture -c "SELECT string_agg(acl.grantee::regrole::text || ':' || acl.privilege_type, ',' ORDER BY acl.grantee, acl.privilege_type) FROM pg_catalog.pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) acl WHERE a.attrelid = 'public.pipeline_job'::regclass AND a.attname = 'reservation_requires_review' AND NOT a.attisdropped")" = "rag_pipeline:UPDATE"
    test "$(psql_fixture -c "SELECT NOT has_column_privilege('rag_app','public.pipeline_job','reservation_requires_review','SELECT') AND NOT has_column_privilege('rag_app','public.pipeline_job','reservation_requires_review','INSERT') AND NOT has_column_privilege('rag_app','public.pipeline_job','reservation_requires_review','UPDATE')")" = t
}

check_state

# 5. Behavioral checks inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
DO $doc_check$
DECLARE
    cname text;
BEGIN
    UPDATE public.document SET review_reason = 'manual_review' WHERE doc_id = 'fixture-doc';
    IF NOT FOUND THEN RAISE EXCEPTION 'fixture-doc missing'; END IF;

    BEGIN
        UPDATE public.document SET review_reason = 'unexpected_reason' WHERE doc_id = 'fixture-doc';
        RAISE EXCEPTION 'invalid review_reason accepted';
    EXCEPTION WHEN check_violation THEN
        GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
        IF cname <> 'chk_document_review_reason' THEN
            RAISE EXCEPTION 'unexpected constraint on review_reason: %', cname;
        END IF;
    END;
END;
$doc_check$;

SET LOCAL ROLE rag_pipeline;
DO $pipe_check$
DECLARE
    jid uuid := '00000000-0000-4000-8000-000000000051';
    iid uuid := '00000000-0000-4000-8000-000000000052';
    uid uuid := '00000000-0000-4000-8000-000000000021';
    cname text;
BEGIN
    -- Missing reservation_requires_review (4 of 5 cols) is rejected.
    BEGIN
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings
        )
        VALUES (jid, 'ingest', 'reserved', 'fixture-doc', iid, uid, 'official_policy', ARRAY[]::text[]);
        RAISE EXCEPTION '4-column reservation without reservation_requires_review accepted';
    EXCEPTION WHEN check_violation THEN
        GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
        IF cname <> 'chk_pipeline_job_reservation' THEN
            RAISE EXCEPTION 'unexpected check_violation constraint: %', cname;
        END IF;
    END;

    -- Reservation columns on pending job are rejected.
    BEGIN
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
            reservation_requires_review
        )
        VALUES (jid, 'ingest', 'pending', 'fixture-doc', iid, uid, 'official_policy', ARRAY[]::text[], TRUE);
        RAISE EXCEPTION 'reservation metadata on pending job accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Valid 5-column reserved insert succeeds.
    INSERT INTO public.pipeline_job (
        job_id, job_type, job_status, doc_lineage_key, trace_id,
        reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
        reservation_requires_review
    )
    VALUES (jid, 'ingest', 'reserved', 'fixture-doc', 'trace-fixture', iid, uid, 'official_policy', ARRAY[]::text[], TRUE);

    -- Invalid sha256 or negative bytes are still rejected.
    BEGIN
        UPDATE public.pipeline_job
        SET reservation_sha256 = 'not-hex', reservation_bytes = 12, reservation_put_started_at = now()
        WHERE job_id = jid;
        RAISE EXCEPTION 'invalid reservation_sha256 accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE public.pipeline_job
        SET reservation_sha256 = repeat('a', 64), reservation_bytes = -1, reservation_put_started_at = now()
        WHERE job_id = jid;
        RAISE EXCEPTION 'negative reservation_bytes accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Complete valid put metadata is accepted.
    UPDATE public.pipeline_job
    SET reservation_sha256 = repeat('a', 64), reservation_bytes = 0, reservation_put_started_at = now()
    WHERE job_id = jid;
    IF NOT FOUND THEN RAISE EXCEPTION 'valid reservation put update failed'; END IF;

    -- document_intake insert with explicit requires_review=TRUE succeeds.
    INSERT INTO public.document_intake (
        intake_id, doc_lineage_key, kind, via, source_type, object_uri, object_version_id,
        file_hash, uploaded_by, trace_id, warnings, requires_review
    )
    VALUES (
        iid, 'fixture-doc', 'ingest', 'upload', 'ojt_guide', 's3://raw/fixture-doc.md', 'v1',
        repeat('b', 64), uid, 'trace-fixture', ARRAY[]::text[], TRUE
    );

    -- Clearing all 8 reservation columns on pending transition succeeds.
    UPDATE public.pipeline_job
    SET job_status = 'pending', intake_id = iid,
        reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
        reservation_warnings = NULL, reservation_requires_review = NULL,
        reservation_sha256 = NULL, reservation_bytes = NULL, reservation_put_started_at = NULL
    WHERE job_id = jid;
    IF NOT FOUND THEN RAISE EXCEPTION 'finalizing reserved job to pending failed'; END IF;
END;
$pipe_check$;
ROLLBACK;
SQL

# 6. Second execution idempotency as rag_db_migrator under restricted search_path.
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
check_state

# 7. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261210_01 document workflow review columns, checks, grants and idempotency\n'
