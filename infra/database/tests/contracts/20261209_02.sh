#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Owner gate object and SELECT-only privilege on public.pipeline_job_result for rag_app.
test "$(psql_fixture -c "SELECT c.relowner='rag_db_migrator'::regrole FROM pg_class c WHERE c.oid='public.pipeline_job_result'::regclass")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','public.pipeline_job_result','SELECT') AND NOT has_table_privilege('rag_app','public.pipeline_job_result','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline','public.pipeline_job_result','SELECT,INSERT') AND NOT has_table_privilege('rag_pipeline','public.pipeline_job_result','UPDATE,DELETE,TRUNCATE') AND has_table_privilege('rag_batch','public.pipeline_job_result','SELECT') AND NOT has_table_privilege('rag_batch','public.pipeline_job_result','INSERT,UPDATE,DELETE,TRUNCATE')")" = t

# 2. Behavioral check inside a rolled-back transaction: rag_app can SELECT and cannot write.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, result_code)
VALUES ('00000000-0000-4000-8000-000000000092', 'restore', 'fixture-doc', 'done', NULL);

SET LOCAL ROLE rag_app;
DO $check$
DECLARE
    jid uuid := '00000000-0000-4000-8000-000000000092';
    got_outcome text;
BEGIN
    SELECT outcome INTO got_outcome
    FROM public.pipeline_job_result
    WHERE job_id = jid;
    IF got_outcome IS DISTINCT FROM 'done' THEN
        RAISE EXCEPTION 'rag_app SELECT on pipeline_job_result returned unexpected outcome: %', got_outcome;
    END IF;

    BEGIN
        INSERT INTO public.pipeline_job_result (job_id, job_type, doc_lineage_key, outcome)
        VALUES ('00000000-0000-4000-8000-000000000093', 'restore', 'fixture-doc', 'done');
        RAISE EXCEPTION 'rag_app unexpectedly inserted into pipeline_job_result';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        UPDATE public.pipeline_job_result
        SET outcome = 'failed'
        WHERE job_id = jid;
        RAISE EXCEPTION 'rag_app unexpectedly updated pipeline_job_result';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        DELETE FROM public.pipeline_job_result
        WHERE job_id = jid;
        RAISE EXCEPTION 'rag_app unexpectedly deleted from pipeline_job_result';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$check$;
ROLLBACK;
SQL

# 3. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261209_02 rag_app SELECT grant on public.pipeline_job_result\n'
