#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Reservation recovery columns and validated check constraint.
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid='public.pipeline_job'::regclass AND NOT attisdropped AND ((attname='reservation_intake_id' AND format_type(atttypid,atttypmod)='uuid') OR (attname='reservation_uploaded_by' AND format_type(atttypid,atttypmod)='uuid') OR (attname='reservation_source_type' AND format_type(atttypid,atttypmod)='character varying(32)') OR (attname='reservation_warnings' AND format_type(atttypid,atttypmod)='text[]') OR (attname='reservation_sha256' AND format_type(atttypid,atttypmod)='character varying(64)') OR (attname='reservation_bytes' AND format_type(atttypid,atttypmod)='bigint') OR (attname='reservation_put_started_at' AND format_type(atttypid,atttypmod)='timestamp with time zone'))")" = 7
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid='public.pipeline_job'::regclass AND conname='chk_pipeline_job_reservation'")" = t

# 2. Table and column grants on pipeline_job.
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline','public.pipeline_job','SELECT') AND has_table_privilege('rag_pipeline','public.pipeline_job','INSERT') AND has_table_privilege('rag_pipeline','public.pipeline_job','DELETE') AND NOT has_table_privilege('rag_pipeline','public.pipeline_job','UPDATE')")" = t
test "$(psql_fixture -c "SELECT count(*) = 13 AND bool_and(has_column_privilege('rag_pipeline','public.pipeline_job',a.attname,'UPDATE')) FROM pg_attribute a WHERE a.attrelid='public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname IN ('job_status','locked_at','locked_by','attempt_count','next_run_at','intake_id','reservation_intake_id','reservation_uploaded_by','reservation_source_type','reservation_warnings','reservation_sha256','reservation_bytes','reservation_put_started_at')")" = t
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid='public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname NOT IN ('job_status','locked_at','locked_by','attempt_count','next_run_at','intake_id','reservation_intake_id','reservation_uploaded_by','reservation_source_type','reservation_warnings','reservation_sha256','reservation_bytes','reservation_put_started_at') AND has_column_privilege('rag_pipeline',a.attrelid,a.attname,'UPDATE'))")" = t
test "$(psql_fixture -c "SELECT count(*) = 7 AND bool_and((SELECT string_agg(acl.privilege_type, ',' ORDER BY acl.privilege_type) FROM aclexplode(coalesce(a.attacl, ARRAY[]::aclitem[])) acl WHERE acl.grantee='rag_pipeline'::regrole) = 'UPDATE') FROM pg_attribute a WHERE a.attrelid='public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname IN ('reservation_intake_id','reservation_uploaded_by','reservation_source_type','reservation_warnings','reservation_sha256','reservation_bytes','reservation_put_started_at')")" = t
test "$(psql_fixture -c "SELECT bool_and(NOT has_column_privilege('rag_app','public.pipeline_job',col,'SELECT') AND NOT has_column_privilege('rag_app','public.pipeline_job',col,'INSERT') AND NOT has_column_privilege('rag_app','public.pipeline_job',col,'UPDATE')) FROM unnest(ARRAY['reservation_intake_id','reservation_uploaded_by','reservation_source_type','reservation_warnings','reservation_sha256','reservation_bytes','reservation_put_started_at']) AS col")" = t

# 3. Behavioral check constraint verification (transactional, rolled back).
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_pipeline;
DO $check$
DECLARE
    jid uuid := '00000000-0000-4000-8000-000000000041';
    iid uuid := '00000000-0000-4000-8000-000000000042';
    uid uuid := '00000000-0000-4000-8000-000000000021';
    cname text;
BEGIN
    -- Partial reservation identity is rejected.
    BEGIN
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, reservation_intake_id)
        VALUES (jid, 'ingest', 'reserved', 'fixture-doc', iid);
        RAISE EXCEPTION 'partial reservation identity accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Reservation columns on non-reserved job are rejected.
    BEGIN
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings
        )
        VALUES (jid, 'ingest', 'pending', 'fixture-doc', iid, uid, 'official_policy', ARRAY[]::text[]);
        RAISE EXCEPTION 'reservation metadata on pending job accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Reservation columns on non-ingest job are rejected by chk_pipeline_job_reservation.
    BEGIN
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings
        )
        VALUES (jid, 'delete', 'reserved', 'fixture-doc', iid, uid, 'official_policy', ARRAY[]::text[]);
        RAISE EXCEPTION 'reservation metadata on non-ingest job accepted';
    EXCEPTION WHEN check_violation THEN
        GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
        IF cname <> 'chk_pipeline_job_reservation' THEN
            RAISE EXCEPTION 'unexpected check_violation constraint: %', cname;
        END IF;
    END;

    -- Valid reserved insert succeeds.
    INSERT INTO public.pipeline_job (
        job_id, job_type, job_status, doc_lineage_key,
        reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings
    )
    VALUES (jid, 'ingest', 'reserved', 'fixture-doc', iid, uid, 'official_policy', ARRAY[]::text[]);

    -- Partial put metadata is rejected.
    BEGIN
        UPDATE public.pipeline_job SET reservation_sha256 = repeat('a', 64) WHERE job_id = jid;
        RAISE EXCEPTION 'partial put metadata accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Invalid sha256 or negative bytes is rejected.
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
END;
$check$;
ROLLBACK;
SQL

# 4. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261208_01 ingest reservation recovery columns, check constraint and grants\n'
