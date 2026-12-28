#!/usr/bin/env bash
# Build the v2.4 prefix for tests/integration/test_api_rate_limits.isolated_db.
# Only the dedicated CI container is addressed. Never read a host DB URL.
set -euo pipefail
pg=$1
[[ $pg =~ ^settings-ci-[0-9]+$ ]]
[[ $(docker inspect --format '{{.State.Running}}' "$pg") == true ]]
sql() {
    docker exec -i --user postgres "$pg" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$1" >/dev/null
}
sql postgres <<'SQL'
CREATE ROLE rag_app LOGIN PASSWORD 'isolated-fixture';
CREATE ROLE rag_pipeline LOGIN PASSWORD 'isolated-fixture';
CREATE ROLE rag_batch LOGIN PASSWORD 'isolated-fixture';
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_auth LOGIN PASSWORD 'isolated-fixture';
CREATE ROLE rag_db_migrator NOLOGIN NOINHERIT;
CREATE DATABASE rag_v21_teamdev TEMPLATE template0;
SQL
db=rag_v21_teamdev
{
    cat db/init.sql infra/database/schema-v2.1-roles.sql
    echo
    echo 'GRANT USAGE, CREATE ON SCHEMA public TO rag_db_migrator; ALTER TABLE public.document OWNER TO rag_db_migrator;'
    sed '/^ALTER TABLE public.auth_audit_log OWNER TO /d' infra/rehearsal/fixtures/prepare-rag-v22-owners.sql
    files=(infra/database/migrations/v2.1/*.sql)
    [[ ${files[6]} == */20261208_04_pipeline_intake_audit.sql ]]
    for f in "${files[@]:0:7}"; do
        if [[ $f == *20261208_00* ]]; then cat infra/database/releases/rag-v2.4.prepare.sql; fi
        printf '\nBEGIN; SET LOCAL ROLE rag_db_migrator;\n'
        cat "$f"
        printf '\nCOMMIT;\n'
    done
} | sql "$db"
docker exec --user postgres "$pg" pg_dump -U postgres --no-owner --inserts "$db" | sed '/^\\/d'
printf '\nSET search_path = public;\n'
