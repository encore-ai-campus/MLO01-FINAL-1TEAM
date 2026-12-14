#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Validated archive pin constraint and column UPDATE privileges.
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid='public.document_version'::regclass AND conname='chk_document_version_archive_pin'")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline','public.document_version','chunk_archive_version_id','UPDATE') AND has_column_privilege('rag_pipeline','public.document_version','chunk_archive_sha256','UPDATE') AND NOT has_column_privilege('rag_pipeline','public.document_version','raw_markdown','UPDATE') AND NOT has_column_privilege('rag_pipeline','public.document_version','content_hash','UPDATE') AND NOT has_column_privilege('rag_pipeline','public.document_version','doc_version','UPDATE')")" = t
test "$(psql_fixture -c "SELECT NOT has_column_privilege('rag_app','public.document_version','chunk_archive_version_id','UPDATE') AND NOT has_column_privilege('rag_app','public.document_version','chunk_archive_sha256','UPDATE') AND NOT has_column_privilege('rag_batch','public.document_version','chunk_archive_version_id','UPDATE') AND NOT has_column_privilege('rag_batch','public.document_version','chunk_archive_sha256','UPDATE')")" = t

# 2. Behavioral check of chk_document_version_archive_pin inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_pipeline;
DO $check$
DECLARE
    vid uuid := '00000000-0000-4000-8000-000000000024';
    valid_uri text := 's3://archive-fixture/content/00000000-0000-4000-8000-000000000024.json';
    valid_sha text := repeat('a', 64);
BEGIN
    -- Empty or whitespace version_id is rejected.
    FOREACH valid_sha IN ARRAY ARRAY['', '   ', 'null', ' null '] LOOP
        BEGIN
            UPDATE public.document_version
            SET chunk_archive_uri = valid_uri,
                chunk_archive_version_id = valid_sha,
                chunk_archive_sha256 = repeat('a', 64)
            WHERE version_id = vid;
            RAISE EXCEPTION 'invalid chunk_archive_version_id accepted: %', valid_sha;
        EXCEPTION WHEN check_violation THEN NULL;
        END;
    END LOOP;

    -- Non-64 lowercase hex sha256 is rejected.
    FOREACH valid_sha IN ARRAY ARRAY['', 'not-a-sha256', repeat('a', 63), repeat('A', 64), repeat('g', 64)] LOOP
        BEGIN
            UPDATE public.document_version
            SET chunk_archive_uri = valid_uri,
                chunk_archive_version_id = 'ver-001',
                chunk_archive_sha256 = valid_sha
            WHERE version_id = vid;
            RAISE EXCEPTION 'invalid chunk_archive_sha256 accepted: %', valid_sha;
        EXCEPTION WHEN check_violation THEN NULL;
        END;
    END LOOP;

    -- Pin without URI or half-populated pin is rejected.
    BEGIN
        UPDATE public.document_version
        SET chunk_archive_uri = NULL, chunk_archive_version_id = 'ver-001', chunk_archive_sha256 = repeat('a', 64)
        WHERE version_id = vid;
        RAISE EXCEPTION 'pin without chunk_archive_uri accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE public.document_version
        SET chunk_archive_uri = valid_uri, chunk_archive_version_id = 'ver-001', chunk_archive_sha256 = NULL
        WHERE version_id = vid;
        RAISE EXCEPTION 'half pin without sha256 accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Valid complete pin is accepted.
    UPDATE public.document_version
    SET chunk_archive_uri = valid_uri, chunk_archive_version_id = 'ver-001', chunk_archive_sha256 = repeat('a', 64)
    WHERE version_id = vid;
    IF NOT FOUND THEN RAISE EXCEPTION 'valid archive pin update failed'; END IF;
END;
$check$;
ROLLBACK;
SQL

# 3. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261208_02 document archive pin constraint and rag_pipeline grants\n'
