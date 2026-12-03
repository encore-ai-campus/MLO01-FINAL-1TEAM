#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export LC_ALL=C
unset PGHOST PGHOSTADDR PGPORT PGUSER PGPASSWORD PGSERVICE PGSERVICEFILE PGOPTIONS

mode=${1:---check}
target=${2:-rag_v21_teamdev}
if [[ $EUID != 0 || $(hostname -s) != db01 || $# -gt 2 ||
      $target != rag_v21_teamdev || ($mode != --check && $mode != --create-dev) ]]; then
    echo 'Usage on DB01: sudo bash prepare-v2.1-development.sh [--check|--create-dev] [rag_v21_teamdev]' >&2
    exit 2
fi

dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
docker=(docker --host unix:///var/run/docker.sock)
psql_db() {
    local database=$1
    shift
    "${docker[@]}" exec -i --user postgres rag-postgres \
        psql -Xw -v ON_ERROR_STOP=1 -U postgres -d "$database" "$@"
}

bash "$dir/deploy-schema.sh" --check rag_dev
psql_db rag_dev -P pager=off <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '60s';
SELECT 'departments' AS metric, count(*) FROM public.departments
UNION ALL SELECT 'ontology_concepts', count(*) FROM public.ontology_concepts
UNION ALL SELECT 'users', count(*) FROM public.users
UNION ALL SELECT 'documents', count(*) FROM public.documents
UNION ALL SELECT 'versions', count(*) FROM public.document_versions
UNION ALL SELECT 'chunks', count(*) FROM public.chunks
UNION ALL SELECT 'audit_events', count(*) FROM public.auth_audit_logs
UNION ALL SELECT 'feedback_entries', count(*) FROM public.answer_feedbacks;
SELECT r.rolname, c.relname, p.privilege,
       has_table_privilege(r.oid, c.oid, p.privilege) AS permitted
FROM pg_roles r CROSS JOIN pg_class c
CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) AS p(privilege)
WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor')
  AND c.relnamespace='public'::regnamespace
  AND c.relname IN ('departments','users','documents','document_versions','chunks','auth_audit_logs')
ORDER BY 1,2,3;
ROLLBACK;
SQL
psql_db rag_dev -P pager=off -f - <"$dir/db01-service-role-audit.sql"
if [[ $mode == --check ]]; then
    echo 'Live read-only checks completed. Confirm HBA first-match policy and client logins before creating the team database.'
    exit 0
fi

exec 8>/opt/database/.v21-development.lock
flock -n 8 || { echo 'A development database setup is already running.' >&2; exit 1; }

# Require named rules for the development target rather than assuming the
# existing rag_dev rules also apply. The operator verifies effective ordering.
ready=$(psql_db postgres -qAt -v target="$target" <<'SQL'
BEGIN READ ONLY;
SELECT NOT EXISTS (SELECT FROM pg_database WHERE datname=:'target')
   AND NOT EXISTS (SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL)
   AND (SELECT count(*)=5 FROM pg_roles
        WHERE rolname IN ('rag_app','rag_pipeline','rag_batch','rag_admin','rag_monitor') AND rolcanlogin)
   AND NOT EXISTS (
       SELECT FROM (VALUES ('rag_app','192.168.0.158'), ('rag_pipeline','192.168.0.157')) AS client(role_name,host)
       WHERE NOT EXISTS (
           SELECT FROM pg_hba_file_rules h
           WHERE h.type IN ('host','hostssl') AND h.auth_method IN ('scram-sha-256','cert')
             AND :'target'=ANY(h.database) AND client.role_name=ANY(h.user_name)
             AND h.address=client.host AND h.netmask='255.255.255.255'
       )
   );
ROLLBACK;
SQL
)
[[ $ready == t ]] || {
    echo 'Creation blocked: target already exists, HBA rules are missing or invalid, or required login roles are unavailable.' >&2
    exit 1
}

psql_db postgres -q -v target="$target" <<'SQL'
CREATE DATABASE :"target" WITH TEMPLATE template0 ALLOW_CONNECTIONS false;
SQL

disable_failed_target() {
    local result=$?
    trap - EXIT INT TERM
    if (( result != 0 )); then
        if ! psql_db postgres -q -v target="$target" <<'SQL'
ALTER DATABASE :"target" ALLOW_CONNECTIONS false;
SQL
        then
            echo 'Could not disable new connections to the incomplete development database. Administrator review is required.' >&2
        fi
    fi
    exit "$result"
}
trap disable_failed_target EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
psql_db postgres -q -v target="$target" <<'SQL'
BEGIN;
REVOKE CONNECT, TEMPORARY ON DATABASE :"target" FROM PUBLIC;
ALTER DATABASE :"target" ALLOW_CONNECTIONS true;
COMMIT;
SQL
bash "$dir/deploy-schema.sh" --apply "$target"
echo 'Development database initialized. Verify authentication from APP01 and PIPE01 using isolated candidate clients.'
