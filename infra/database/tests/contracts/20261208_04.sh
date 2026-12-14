#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

if [[ $# == 3 && "$3" == --guard-catalog ]]; then
    psql_fixture -c "
        SELECT oid, proname, proowner, proacl, prosecdef
        FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure,
                      'public.fn_guard_pipeline_intake_link()'::regprocedure)
        ORDER BY proname"
    exit
fi

{
    printf '%s\n' 'BEGIN;' "SET LOCAL upmutok.pipeline_guard_proposal = 'on';"
    cat infra/database/tests/contracts/pipeline-intake-audit.sql
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture
echo 'PASS: 20261208_04 permits approved PIPE audits and matching reconciliations only'
