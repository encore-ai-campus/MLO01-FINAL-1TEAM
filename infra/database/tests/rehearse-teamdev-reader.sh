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
db -d rag_v21_ro_ci <<'SQL'
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid = 'public.document_version'::regclass AND attnum > 0 AND NOT attisdropped
          AND has_column_privilege('rag_teamdev_view_owner', attrelid, attnum, 'SELECT')
              <> (attname IN ('doc_id', 'version_id', 'version_status', 'effective_to'))
    ) THEN
        RAISE EXCEPTION 'Unexpected version column privileges for the view owner';
    END IF;
END
$$;
SQL

export PGPASSWORD="$TEAMDEV_FIXTURE_PASSWORD"
unset TEAMDEV_FIXTURE_PASSWORD
reader() {
    docker exec -i -e PGPASSWORD rag-postgres psql -Xw -h 127.0.0.1 -U ci_teamdev_individual \
        -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -d rag_v21_ro_ci "$@"
}
test "$(reader -Atc 'SELECT count(*) FROM teamdev_read.active_department_codes')" = 10
expect_public() {
    local scenario=$1 expected=$2 zone actual
    # Extreme offsets keep a session-local CURRENT_DATE regression visible at any hour.
    for zone in UTC Asia/Seoul Etc/GMT+12 Pacific/Kiritimati; do
        actual=$(reader -qAtc "SET TIME ZONE '$zone';
            SELECT doc_type,document_count FROM teamdev_read.public_document_counts ORDER BY doc_type")
        if [[ "$actual" != "$expected" ]]; then
            printf 'Unexpected public count for %s in %s: %s\n' "$scenario" "$zone" "$actual" >&2
            exit 1
        fi
    done
    printf 'PASS: %s in all four session zones\n' "$scenario"
}
expect_public open-ended 'official_policy|1'
db -d rag_v21_ro_ci <<'SQL'
-- Another active version must not substitute for the pointed version.
INSERT INTO public.document_version(doc_id,doc_version,raw_markdown,content_hash)
VALUES ('CI-PUBLIC','v0.9','Synthetic unlinked body','other');
UPDATE public.document_version
SET effective_from=(statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date-7,
    effective_to=(statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date
WHERE doc_id='CI-PUBLIC' AND doc_version='v1.0';
SQL
expect_public last-day 'official_policy|1'
db -d rag_v21_ro_ci -c "UPDATE public.document_version SET effective_to=effective_to-1
    WHERE doc_id='CI-PUBLIC' AND doc_version='v1.0'"
expect_public day-after ''
for state in archived pending_review rejected active; do
    db -d rag_v21_ro_ci -c "UPDATE public.document_version SET effective_to=NULL, version_status='$state'
        WHERE doc_id='CI-PUBLIC' AND doc_version='v1.0'"
    if [[ $state == active ]]; then
        expect_public restored 'official_policy|1'
    else
        expect_public "$state" ''
    fi
done
db -d rag_v21_ro_ci -c "UPDATE public.document SET is_discoverable=false WHERE doc_id='CI-PUBLIC'"
expect_public hidden ''
db -d rag_v21_ro_ci -c "UPDATE public.document SET is_discoverable=true, current_version_id=NULL WHERE doc_id='CI-PUBLIC'"
expect_public no-pointer ''
db -d rag_v21_ro_ci -c "UPDATE public.document SET current_version_id=
    (SELECT version_id FROM public.document_version WHERE doc_id='CI-INTERNAL') WHERE doc_id='CI-PUBLIC'"
expect_public wrong-document ''
for statement in \
    'SELECT raw_markdown FROM public.document_version' \
    'SELECT doc_id FROM public.document' \
    'SELECT doc_id FROM public.document_version' \
    'SELECT version_id FROM public.document_version' \
    'SELECT version_status FROM public.document_version' \
    'SELECT effective_to FROM public.document_version' \
    'UPDATE public.document_version SET effective_to=NULL WHERE false' \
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
