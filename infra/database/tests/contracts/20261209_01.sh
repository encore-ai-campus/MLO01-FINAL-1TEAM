#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Owner gate object and column-level UPDATE privileges on public.review_task for rag_app.
test "$(psql_fixture -c "SELECT c.relowner='rag_db_migrator'::regrole FROM pg_class c WHERE c.oid='public.review_task'::regclass")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','public.review_task','SELECT') AND has_table_privilege('rag_app','public.review_task','INSERT') AND NOT has_table_privilege('rag_app','public.review_task','UPDATE') AND NOT has_table_privilege('rag_app','public.review_task','DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_app','public.review_task','status','UPDATE') AND has_column_privilege('rag_app','public.review_task','decided_by','UPDATE') AND has_column_privilege('rag_app','public.review_task','decision_note','UPDATE') AND has_column_privilege('rag_app','public.review_task','decided_at','UPDATE') AND NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid='public.review_task'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname NOT IN ('status','decided_by','decision_note','decided_at') AND has_column_privilege('rag_app','public.review_task',a.attname,'UPDATE'))")" = t

# 2. Behavioral check inside a rolled-back transaction: allowed columns succeed, disallowed columns fail with 42501.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.review_task (task_id, task_type, target_type, target_id, target_dept_owner, reason, status)
VALUES ('00000000-0000-4000-8000-000000000091', 'quarterly_overdue', 'document', 'fixture-doc', 'HR', 'fixture', 'pending');

SET LOCAL ROLE rag_app;
DO $check$
DECLARE
    tid uuid := '00000000-0000-4000-8000-000000000091';
BEGIN
    UPDATE public.review_task
    SET status = 'approved',
        decided_by = NULL,
        decision_note = 'verified',
        decided_at = NOW()
    WHERE task_id = tid;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rag_app column UPDATE on review_task did not match fixture row';
    END IF;

    BEGIN
        UPDATE public.review_task
        SET reason = 'disallowed'
        WHERE task_id = tid;
        RAISE EXCEPTION 'rag_app unexpectedly updated review_task.reason';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$check$;
ROLLBACK;
SQL

# 3. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261209_01 rag_app column UPDATE grant on public.review_task\n'
