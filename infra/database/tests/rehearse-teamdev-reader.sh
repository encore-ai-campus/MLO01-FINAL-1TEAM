#!/usr/bin/env bash
set -euo pipefail
db() { docker exec -i --user postgres rag-postgres psql -Xw -U postgres -v ON_ERROR_STOP=1 "$@"; }
db -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE DATABASE rag_v21_ro_ci TEMPLATE template0;
SQL

db -d rag_v21_ro_ci <db/init.sql
db -d rag_v21_ro_ci <infra/database/schema-v2.1-roles.sql
db -d rag_v21_ro_ci <infra/database/teamdev-reader-candidate.sql
if db -d postgres <infra/database/teamdev-reader-candidate.sql; then exit 1; fi

export TEAMDEV_FIXTURE_PASSWORD
TEAMDEV_FIXTURE_PASSWORD=$(openssl rand -hex 24)
docker exec -i -e TEAMDEV_FIXTURE_PASSWORD --user postgres rag-postgres \
    psql -Xw -U postgres -v ON_ERROR_STOP=1 -d rag_v21_ro_ci <<'SQL'
\getenv fixture_password TEAMDEV_FIXTURE_PASSWORD
CREATE ROLE ci_teamdev_individual LOGIN INHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB
    NOREPLICATION NOBYPASSRLS PASSWORD :'fixture_password';
GRANT rag_teamdev_read TO ci_teamdev_individual WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
INSERT INTO public.document(doc_id,title,doc_type,dept_owner,security_level,allowed_depts,is_discoverable,is_admin_review_needed)
VALUES ('CI-PUBLIC','Synthetic public','official_policy','COMMON','D',ARRAY['PUBLIC'],true,false),
       ('CI-REVIEW','Synthetic in review','official_policy','COMMON','D',ARRAY['PUBLIC'],true,true),
       ('CI-INTERNAL','Synthetic restricted','official_policy','HR','B',ARRAY['HR'],true,false);
INSERT INTO public.document_version(doc_id,doc_version,raw_markdown,content_hash)
SELECT doc_id,'v1.0','Synthetic body','fixture' FROM public.document;
UPDATE public.document d SET current_version_id=v.version_id
FROM public.document_version v WHERE v.doc_id=d.doc_id;
SQL
db -d rag_v21_ro_ci <infra/database/verify-teamdev-reader.sql

export PGPASSWORD="$TEAMDEV_FIXTURE_PASSWORD"
unset TEAMDEV_FIXTURE_PASSWORD
reader() {
    docker exec -i -e PGPASSWORD rag-postgres psql -Xw -h 127.0.0.1 -U ci_teamdev_individual \
        -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -d rag_v21_ro_ci "$@"
}
test "$(reader -Atc 'SELECT count(*) FROM teamdev_read.active_department_codes')" = 10
test "$(reader -Atc 'SELECT doc_type,document_count FROM teamdev_read.public_document_counts')" = 'official_policy|1'
for statement in \
    'SELECT raw_markdown FROM public.document_version' \
    'SELECT object_uri FROM public.document_ingest_queue' \
    'SELECT email FROM public.user_account' \
    'DELETE FROM public.document' \
    'DELETE FROM teamdev_read.active_department_codes' \
    'SET ROLE rag_teamdev_view_owner' \
    'SET ROLE rag_teamdev_read'; do
    if failure=$(reader -c "$statement" 2>&1) || [[ $failure != *42501* ]]; then
        printf 'Expected permission denial for a fixture statement: %s\n' "$statement" >&2
        exit 1
    fi
done
unset PGPASSWORD
echo 'PASS: individual fixture login, filtered views, direct-table and SET ROLE denials'
