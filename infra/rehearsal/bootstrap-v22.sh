#!/usr/bin/env bash
# Fixture only. Starts a new loopback PostgreSQL container in the private WSL daemon.
set -euo pipefail
r=/tmp/upmutok-phase2
export DOCKER_HOST="unix://$r/docker.sock"
export PATH="$r/bin:$PATH"
unset DOCKER_CONTEXT
[[ $(docker info --format '{{.DockerRootDir}}') == "$r/data" ]]
v22_repo=$(realpath "${1:?path to the existing reviewed v2.2 migration checkout}")
name=upmutok-p2-db
image=$(tr -d '\r' <infra/database/compose.yml | awk '$1=="image:" {print $2; exit}')
docker run -d --name "$name" --network host --shm-size 512m \
  -e POSTGRES_PASSWORD=phase2-fixture "$image" -p 25432 \
  -c listen_addresses=127.0.0.1 -c shared_preload_libraries=timescaledb,pg_textsearch >/dev/null
sql() { docker exec -i --user postgres "$name" psql -XwqAt -p 25432 -U postgres -v ON_ERROR_STOP=1 "$@"; }
for i in $(seq 1 45); do
  docker exec "$name" pg_isready -h 127.0.0.1 -p 25432 -U postgres >/dev/null && break
  test "$i" != 45
  sleep 1
done
sql -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN PASSWORD 'phase2-app';
CREATE ROLE rag_pipeline LOGIN PASSWORD 'phase2-pipe';
CREATE ROLE rag_auth LOGIN PASSWORD 'phase2-auth';
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_db_migrator NOLOGIN;
CREATE DATABASE rag_v21_teamdev TEMPLATE template0;
SQL
db=rag_v21_teamdev
cat db/init.sql infra/database/schema-v2.1-roles.sql | sql -d "$db"
sql -d "$db" <<'SQL'
GRANT USAGE, CREATE ON SCHEMA public TO rag_db_migrator;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO rag_db_migrator;
ALTER TABLE public.document OWNER TO rag_db_migrator;
ALTER TABLE public.department OWNER TO rag_db_migrator;
SQL
# Use the existing object-ownership fixture without adding its example rows.
sed -n '/^ALTER TABLE public.user_account OWNER/,$p' \
  "$v22_repo/infra/database/tests/prepare-v22-fixture.sql" | sql -d "$db"
rag_migration="$v22_repo/infra/database/migrations/v2.1/20261202_01_rag_v22.sql"
apply_fixture() {
  {
    printf '%s\n' 'BEGIN; SET ROLE rag_db_migrator;'
    cat "$1"
    printf '\n%s\n' 'COMMIT;'
  } | sql -d "$db"
}
sql -d postgres -c "CREATE DATABASE phase2_v21_template TEMPLATE $db"
apply_fixture "$rag_migration"
# Preserve the original upstream integration test accounts and their ID format.
docker exec --user postgres "$name" pg_dump -p 25432 --no-owner --inserts -U postgres "$db" \
  | sed '/^\\/d' >"$r/v22-pipe-init.sql"
printf '\nSET search_path = public;\n' >>"$r/v22-pipe-init.sql"
sql -d postgres -c "ALTER DATABASE $db RENAME TO phase2_pipe_scope"
sql -d postgres -c "CREATE DATABASE $db TEMPLATE phase2_v21_template"
sql -d "$db" <infra/rehearsal/fixtures/prepare-local-auth.sql
# The existing LOCAL migration requires a v2.1 source with no login_id.
# Apply it first on empty fixtures. The v2.2 RAG migration can reuse that column.
apply_fixture infra/rehearsal/fixtures/local-auth-v22.sql
apply_fixture "$rag_migration"
# A fresh database per upstream test run uses a SQL dump without psql metacommands.
docker exec --user postgres "$name" pg_dump -p 25432 --no-owner --inserts -U postgres "$db" \
  | sed '/^\\/d' >"$r/v22-local-init.sql"
printf '\nSET search_path = public;\n' >>"$r/v22-local-init.sql"
sql -d "$db" -c "SELECT current_setting('server_version'), to_regclass('public.pipeline_job'), to_regclass('upmutok_auth.session');"
