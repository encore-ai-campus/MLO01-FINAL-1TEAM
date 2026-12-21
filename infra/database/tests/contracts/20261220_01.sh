#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261220_01_ingest_accepted_scope.sql"

check_state() {
    # 1. Owner gate object owned by rag_db_migrator.
    test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_class WHERE oid = pg_catalog.to_regclass('public.pipeline_job') AND relowner = 'rag_db_migrator'::regrole")" = 1

    # 2. Column types, nullable.
    test "$(psql_fixture -c "SELECT string_agg(attname || ':' || format_type(atttypid, atttypmod) || ':' || attnotnull, ',' ORDER BY attname) FROM pg_catalog.pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attname IN ('accepted_security_level', 'accepted_allowed_depts') AND NOT attisdropped")" = "accepted_allowed_depts:text[]:false,accepted_security_level:character(1):false"

    # 3. Validated CHECK.
    test "$(psql_fixture -c "SELECT convalidated FROM pg_catalog.pg_constraint WHERE conrelid='public.pipeline_job'::regclass AND conname='chk_pipeline_job_accepted_scope'")" = t

    # 4. No column ACL entries; rag_pipeline reads and inserts through its table grant, never updates; rag_app has nothing.
    test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attname IN ('accepted_security_level', 'accepted_allowed_depts') AND attacl IS NOT NULL")" = 0
    test "$(psql_fixture -c "SELECT bool_and(has_column_privilege('rag_pipeline','public.pipeline_job',c,'SELECT') AND has_column_privilege('rag_pipeline','public.pipeline_job',c,'INSERT') AND NOT has_column_privilege('rag_pipeline','public.pipeline_job',c,'UPDATE') AND NOT has_column_privilege('rag_app','public.pipeline_job',c,'SELECT') AND NOT has_column_privilege('rag_app','public.pipeline_job',c,'INSERT') AND NOT has_column_privilege('rag_app','public.pipeline_job',c,'UPDATE')) FROM unnest(ARRAY['accepted_security_level','accepted_allowed_depts']) c")" = t
}

check_state

# 5. Behavioral checks inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_pipeline;
DO $pipe_check$
DECLARE
    jid uuid := '00000000-0000-4000-8000-000000000061';
    iid uuid := '00000000-0000-4000-8000-000000000062';
    uid uuid := '00000000-0000-4000-8000-000000000021';
    cname text;
    lvl char(1);
    depts text[];
    jt text;
BEGIN
    -- Level without departments is rejected.
    BEGIN
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, accepted_security_level)
        VALUES (jid, 'ingest', 'reserved', 'fixture-doc', 'B');
        RAISE EXCEPTION 'accepted_security_level without accepted_allowed_depts accepted';
    EXCEPTION WHEN check_violation THEN
        GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
        IF cname <> 'chk_pipeline_job_accepted_scope' THEN
            RAISE EXCEPTION 'unexpected check_violation constraint: %', cname;
        END IF;
    END;

    -- Departments without level are rejected.
    BEGIN
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, accepted_allowed_depts)
        VALUES (jid, 'ingest', 'reserved', 'fixture-doc', ARRAY['FIN']);
        RAISE EXCEPTION 'accepted_allowed_depts without accepted_security_level accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Unknown level is rejected.
    BEGIN
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key,
                                         accepted_security_level, accepted_allowed_depts)
        VALUES (jid, 'ingest', 'reserved', 'fixture-doc', 'E', ARRAY['FIN']);
        RAISE EXCEPTION 'accepted_security_level E accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Scope on a non-ingest job is rejected.
    BEGIN
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key,
                                         accepted_security_level, accepted_allowed_depts)
        VALUES (jid, 'restore', 'pending', 'fixture-doc', 'B', ARRAY['FIN']);
        RAISE EXCEPTION 'accepted scope on restore job accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Grade and department pairs that do not fit are rejected by this CHECK, also NULL level or elements.
    FOR lvl, depts, jt IN SELECT * FROM (VALUES
        ('B', ARRAY[]::text[], 'ingest'), ('A', ARRAY['FIN', 'PUBLIC'], 'ingest'), ('A', ARRAY['ALL_EMP'], 'ingest'),
        ('B', ARRAY['PUBLIC'], 'ingest'), ('B', ARRAY['FIN', 'ALL_EMP'], 'ingest'), ('C', ARRAY['FIN'], 'ingest'),
        ('C', ARRAY['ALL_EMP', 'ALL_EMP'], 'ingest'), ('C', ARRAY['PUBLIC'], 'ingest'), ('D', ARRAY['ALL_EMP'], 'ingest'),
        ('D', ARRAY['PUBLIC', 'FIN'], 'ingest'), (NULL, ARRAY['ALL_EMP'], 'ingest'), ('B', ARRAY['FIN', NULL], 'ingest'),
        ('C', ARRAY[NULL]::text[], 'ingest'), ('C', ARRAY['ALL_EMP'], 'restore'), ('D', ARRAY['PUBLIC'], 'restore')
    ) AS c(lvl, depts, jt) LOOP
        BEGIN
            INSERT INTO public.pipeline_job (
                job_id, job_type, job_status, doc_lineage_key, trace_id,
                reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
                reservation_requires_review, accepted_security_level, accepted_allowed_depts
            )
            VALUES (jid, jt, 'reserved', 'fixture-doc', 'trace-fixture', iid, uid, 'official_policy', ARRAY[]::text[],
                    TRUE, lvl, depts);
            RAISE EXCEPTION 'accepted scope % % on % accepted', lvl, depts, jt;
        EXCEPTION WHEN check_violation THEN
            GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
            IF cname <> 'chk_pipeline_job_accepted_scope' THEN
                RAISE EXCEPTION 'scope % % on % hit constraint %', lvl, depts, jt, cname;
            END IF;
        END;
    END LOOP;

    -- Each grade with its fitting departments is accepted (rolled back with the transaction).
    FOR lvl, depts IN SELECT * FROM (VALUES
        ('A', ARRAY['FIN']), ('B', ARRAY['FIN', 'FIN']), ('C', ARRAY['ALL_EMP']), ('D', ARRAY['PUBLIC'])
    ) AS c(lvl, depts) LOOP
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key, trace_id,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
            reservation_requires_review, accepted_security_level, accepted_allowed_depts
        )
        VALUES (gen_random_uuid(), 'ingest', 'reserved', 'fixture-doc-' || lvl, 'trace-fixture', gen_random_uuid(), uid,
                'official_policy', ARRAY[]::text[], TRUE, lvl, depts);
    END LOOP;

    -- Reservation with the accepted scope succeeds.
    INSERT INTO public.pipeline_job (
        job_id, job_type, job_status, doc_lineage_key, trace_id,
        reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
        reservation_requires_review, accepted_security_level, accepted_allowed_depts
    )
    VALUES (jid, 'ingest', 'reserved', 'fixture-doc', 'trace-fixture', iid, uid, 'official_policy', ARRAY[]::text[],
            TRUE, 'B', ARRAY['FIN', 'HR']);

    -- rag_pipeline cannot rewrite the accepted scope.
    BEGIN
        UPDATE public.pipeline_job SET accepted_allowed_depts = ARRAY['ALL_EMP'] WHERE job_id = jid;
        RAISE EXCEPTION 'rag_pipeline updated accepted_allowed_depts';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    -- Finalizing the reservation keeps the accepted scope.
    UPDATE public.pipeline_job
    SET reservation_sha256 = repeat('a', 64), reservation_bytes = 0, reservation_put_started_at = now()
    WHERE job_id = jid;
    INSERT INTO public.document_intake (
        intake_id, doc_lineage_key, kind, via, source_type, object_uri, object_version_id,
        file_hash, uploaded_by, trace_id, warnings, requires_review
    )
    VALUES (
        iid, 'fixture-doc', 'ingest', 'upload', 'official_policy', 's3://raw/fixture-doc.md', 'v1',
        repeat('a', 64), uid, 'trace-fixture', ARRAY[]::text[], TRUE
    );
    UPDATE public.pipeline_job
    SET job_status = 'pending', intake_id = iid,
        reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
        reservation_warnings = NULL, reservation_requires_review = NULL,
        reservation_sha256 = NULL, reservation_bytes = NULL, reservation_put_started_at = NULL
    WHERE job_id = jid;
    IF NOT FOUND THEN RAISE EXCEPTION 'finalizing reserved job to pending failed'; END IF;
    IF NOT EXISTS (
        SELECT FROM public.pipeline_job
        WHERE job_id = jid AND accepted_security_level = 'B' AND accepted_allowed_depts = ARRAY['FIN', 'HR']
    ) THEN
        RAISE EXCEPTION 'accepted scope was not kept after finalize';
    END IF;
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
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261220_01 ingest accepted scope columns, check and idempotency\n'
