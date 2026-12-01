#!/usr/bin/env bash
# Run through sudo once. Bash and the local Docker socket are used throughout.
set -Eeuo pipefail
umask 077
export LC_ALL=C
unset PGHOST PGHOSTADDR PGPORT PGUSER PGPASSWORD PGSERVICE PGSERVICEFILE PGOPTIONS

case "${1:---check}" in
    --check|--apply) mode="${1:---check}" ;;
    *) echo "Usage: sudo bash infra/database/deploy-schema.sh [--check|--apply] [database]" >&2; exit 2 ;;
esac
[[ $# -le 2 && $EUID -eq 0 ]] || { echo "Run once through sudo, with an optional mode and database." >&2; exit 2; }

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
init="$root/db/init.sql"
deploy_dir=/opt/database
container=rag-postgres
database=${2:-rag_dev}
if [[ $database != rag_dev && ! $database =~ ^rag_v21_[a-z0-9_]{1,40}$ ]]; then
    echo 'Use rag_dev for inspection or an explicitly named rag_v21_ shadow database.' >&2
    exit 2
fi
if [[ $mode == --apply && $database == rag_dev ]]; then
    echo 'v2.1 initialization is disabled for rag_dev. Use a shadow database.' >&2
    exit 2
fi
policy="$root/infra/database/schema-v2.1-roles.sql"
verification="$root/infra/database/schema-v2.1-verify.sql"
digest=sha256:c72b4cb8aaa0a52c0870c2b0a48173c595ee9bef0f3d8f92c3f546c69fef3567
expected_sql=79ec7365a34dace6795692218517ac00ac67d45baca29f273c4fa89268db45ac
docker=(docker --host unix:///var/run/docker.sock)

db_exec() { "${docker[@]}" exec -i --user postgres "$container" "$@"; }
psql_db() {
    local db=$1; shift
    db_exec psql -X --no-password -v ON_ERROR_STOP=1 --username postgres --dbname "$db" "$@"
}
backup=''
scratch=''
phase=preflight
cleanup() {
    local code=$?
    trap - EXIT
    if [[ -n $scratch ]]; then
        if ! db_exec dropdb --no-password --username postgres "$scratch" >>"$backup/restore.log" 2>&1; then
            printf 'Temporary restore database needs manual cleanup: %s\n' "$scratch" >&2
            [[ $code != 0 ]] || code=1
        fi
    fi
    if [[ $code != 0 ]]; then
        printf 'Stopped (phase %s). Backup/log directory: %s\n' "$phase" "${backup:-not created}" >&2
        if [[ $phase == apply || $phase == postcommit ]]; then
            echo 'Before retrying, inspect the target state. A lost connection at COMMIT can leave the outcome unknown.' >&2
            echo 'If already committed, keep writers offline and restore the verified archive to a separate database for review.' >&2
        fi
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $(hostname -s) == db01 ]] || { echo "Expected hostname db01." >&2; exit 1; }
[[ -d $deploy_dir && -f $init && -f $policy && -f $verification ]]
[[ $(sha256sum "$init" | cut -d' ' -f1) == "$expected_sql" ]] || {
    echo 'init.sql does not match reviewed v2.1 (use an LF checkout).' >&2
    exit 1
}
if [[ $mode == --apply ]]; then
    exec 9>"$deploy_dir/.schema-deploy.lock"
    flock -n 9 || { echo 'Another schema deployment holds the lock.' >&2; exit 1; }
fi

[[ $("${docker[@]}" inspect --format '{{.State.Running}}' "$container") == true ]]
[[ $("${docker[@]}" inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$container") != unhealthy ]]
image_id=$("${docker[@]}" inspect --format '{{.Image}}' "$container")
"${docker[@]}" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image_id" |
    grep -E "@$digest$" >/dev/null || { echo 'Running image digest differs or cannot be verified.' >&2; exit 1; }
printf 'Running image ID %s, verified registry digest %s\n' "$image_id" "$digest"
df -h -- "$deploy_dir"
free -h
if command -v ufw >/dev/null; then ufw status; fi
psql_db "$database" -P pager=off <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';
SELECT current_database(), current_user, version();
SHOW shared_preload_libraries;
SELECT name, default_version, installed_version
FROM pg_available_extensions WHERE name IN ('vector','pgcrypto','pg_textsearch','timescaledb','pg_trgm') ORDER BY 1;
SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' ORDER BY 1;
SELECT schemaname, tablename, tableowner FROM pg_tables
WHERE schemaname NOT IN ('pg_catalog','information_schema') AND schemaname NOT LIKE 'pg_toast%' ORDER BY 1,2;
SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
FROM pg_roles WHERE rolname IN ('postgres','rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') ORDER BY 1;
SELECT member.rolname AS member, parent.rolname AS granted_role, m.inherit_option, m.set_option, m.admin_option
FROM pg_auth_members m JOIN pg_roles member ON member.oid=m.member JOIN pg_roles parent ON parent.oid=m.roleid
WHERE member.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
   OR parent.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') ORDER BY 1,2;
SELECT relname, n_live_tup AS estimated_live_rows FROM pg_stat_user_tables WHERE schemaname='public' ORDER BY 1;
SELECT table_name, grantee, privilege_type FROM information_schema.table_privileges
WHERE table_schema='public' AND grantee IN ('PUBLIC','rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
ORDER BY 1,2,3;
SELECT rule_number, type, database, user_name, address, auth_method, error IS NOT NULL AS parse_error
FROM pg_hba_file_rules ORDER BY rule_number NULLS LAST;
SELECT usename AS connected_role, state, count(*) AS connections
FROM pg_stat_activity
WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'
GROUP BY usename,state ORDER BY usename,state;
ROLLBACK;
SQL
if [[ $database == rag_dev ]]; then
    echo 'Read-only live inventory complete. Shadow initialization gates were not run.'
    exit 0
fi

# Reused inside the deployment transaction to catch drift after the backup.
gate_sql=$(cat <<'SQL'
DO $gate$
BEGIN
    IF current_database() !~ '^rag_v21_[a-z0-9_]{1,40}$' OR current_setting('server_version_num')::int / 10000 <> 17 THEN
        RAISE EXCEPTION 'Unexpected database or PostgreSQL major version';
    END IF;
    IF NOT regexp_split_to_array(current_setting('shared_preload_libraries'), '\s*,\s*')
           @> ARRAY['timescaledb','pg_textsearch'] THEN
        RAISE EXCEPTION 'Required libraries are not preloaded';
    END IF;
    IF EXISTS (
        SELECT FROM (VALUES ('vector','0.8.7'),('pg_textsearch','1.5.1'),
                           ('timescaledb','2.32.1'),('pgcrypto','1.3'),('pg_trgm',NULL)) AS wanted(name,ver)
        LEFT JOIN pg_available_extensions e USING (name)
        WHERE e.name IS NULL OR (wanted.ver IS NOT NULL AND coalesce(e.installed_version, e.default_version) <> wanted.ver)
    ) THEN RAISE EXCEPTION 'An extension is unavailable or has an unexpected version'; END IF;
    IF EXISTS (
        SELECT FROM pg_namespace
        WHERE nspname !~ '^pg_' AND nspname NOT IN ('public','information_schema')
          AND NOT EXISTS (SELECT FROM pg_extension WHERE extnamespace=pg_namespace.oid)
          AND NOT EXISTS (SELECT FROM pg_depend WHERE classid='pg_namespace'::regclass
                          AND objid=pg_namespace.oid AND deptype='e')
          AND nspname !~ '^_timescaledb_'
          AND nspname NOT IN ('timescaledb_information','timescaledb_experimental')
    ) THEN RAISE EXCEPTION 'Unexpected application schema; review migration separately'; END IF;
    IF EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f','c')
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
                          AND d.objid=c.oid AND d.deptype='e')
    ) OR EXISTS (
        SELECT FROM pg_proc p WHERE p.pronamespace='public'::regnamespace
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_proc'::regclass
                          AND d.objid=p.oid AND d.deptype='e')
    ) THEN RAISE EXCEPTION 'Existing application objects; v2.1 requires a migration review'; END IF;
    IF (SELECT count(*) FROM pg_roles
        WHERE rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') AND rolcanlogin) <> 5 THEN
        RAISE EXCEPTION 'Expected login roles are missing';
    END IF;
    IF EXISTS (
        SELECT FROM pg_roles s CROSS JOIN pg_roles r
        WHERE s.rolname IN ('rag_app','rag_pipeline','rag_batch')
          AND (s.oid=r.oid OR pg_has_role(s.oid,r.oid,'SET') OR pg_has_role(s.oid,r.oid,'USAGE'))
          AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
               OR r.rolname IN ('rag_admin','rag_monitor','pg_write_all_data','pg_database_owner')
               OR r.oid=(SELECT datdba FROM pg_database WHERE datname=current_database())
               OR has_schema_privilege(r.oid,'public','CREATE'))
    ) THEN RAISE EXCEPTION 'An app or pipeline role can reach administrative or schema creation privileges'; END IF;
    IF EXISTS (SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL) THEN
        RAISE EXCEPTION 'HBA file contains a parse error';
    END IF;
    IF EXISTS (SELECT FROM pg_stat_activity
               WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend') THEN
        RAISE EXCEPTION 'Other DB clients are connected (including idle sessions). Pause their services and let them disconnect normally';
    END IF;
END
$gate$;
SQL
)
printf 'BEGIN READ ONLY;\nSET LOCAL statement_timeout = %s;\n%s\nROLLBACK;\n' "'30s'" "$gate_sql" |
    psql_db "$database" -q
if [[ $mode == --check ]]; then
    echo 'Read-only preflight passed. No backup or database writes performed.'
    exit 0
fi

phase=backup
backup=$(mktemp -d "$deploy_dir/schema-backup.XXXXXXXX")
archive="$backup/schema-before.dump"
db_exec pg_dump --no-password --username postgres --format=custom "$database" >"$archive" 2>"$backup/backup.log"
test -s "$archive"
(cd "$backup" && sha256sum schema-before.dump >schema-before.dump.sha256 && sha256sum -c schema-before.dump.sha256)
db_exec pg_restore --list <"$archive" >"$backup/archive.list" 2>>"$backup/backup.log"

phase=restore
psql_db "$database" -At -c 'SELECT extname,extversion FROM pg_extension ORDER BY 1' >"$backup/original.extensions"
candidate="rag_schema_restore_$(date +%s)_$$_$RANDOM"
db_exec createdb --no-password --username postgres --template template0 "$candidate" >"$backup/restore.log" 2>&1
scratch=$candidate
if grep -q '^timescaledb|' "$backup/original.extensions"; then
    psql_db "$scratch" -c 'CREATE EXTENSION IF NOT EXISTS timescaledb' \
        -c 'SELECT timescaledb_pre_restore()' >>"$backup/restore.log" 2>&1
fi
db_exec pg_restore --exit-on-error --single-transaction --no-password \
    --username postgres --dbname "$scratch" <"$archive" >>"$backup/restore.log" 2>&1
if grep -q '^timescaledb|' "$backup/original.extensions"; then
    psql_db "$scratch" -c 'SELECT timescaledb_post_restore()' >>"$backup/restore.log" 2>&1
fi
psql_db "$scratch" -At -c 'SELECT extname,extversion FROM pg_extension ORDER BY 1' >"$backup/restore.extensions"
cmp -s "$backup/original.extensions" "$backup/restore.extensions" || {
    echo 'Restored extension inventory differs. Stopping before deployment.' >&2; exit 1;
}
db_exec dropdb --no-password --username postgres "$scratch" >>"$backup/restore.log" 2>&1
scratch=''
printf 'Backup restored successfully in temporary DB. Archive: %s\n' "$archive"

phase=apply
# The reviewed file has one outer BEGIN/COMMIT pair. Own the boundary here so
# schema, grants and assertions either commit together or roll back together.
{
    printf 'BEGIN;\nSET LOCAL lock_timeout = %s;\nSET LOCAL statement_timeout = %s;\n' "'5s'" "'120s'"
    printf 'SET LOCAL search_path = public, pg_catalog;\n%s\n' "$gate_sql"
    sed '/^BEGIN;$/d; /^COMMIT;$/d' "$init"
    cat "$policy" "$verification"
    printf '\nCOMMIT;\n'
} | psql_db "$database" -q >"$backup/apply.log" 2>&1
phase=postcommit
psql_db "$database" -At -c "SELECT to_regclass('public.chunk') IS NOT NULL AND EXISTS (SELECT FROM pg_indexes WHERE schemaname='public' AND tablename='chunk' AND indexdef LIKE '%USING bm25%')" |
    grep -Fxq t
printf 'Schema v2.1 committed and checked. Backup: %s\n' "$backup"
