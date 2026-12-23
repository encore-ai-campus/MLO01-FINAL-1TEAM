#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

functions="to_regprocedure('public.fn_get_retention_setting(text,integer,integer,integer)'), to_regprocedure('public.fn_purge_doc_chunks(varchar)'), to_regprocedure('public.fn_detach_archived_partition(text,text)'), to_regprocedure('public.fn_purge_pipeline_job_results()')"

# 1. Four SECURITY DEFINER functions owned by the owner of the purge functions, restricted search_path. No seed row
#    (a missing row means the defaults; the release runner rejects new rows in an existing table).
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.oid IN ($functions) AND p.prosecdef AND p.proowner='rag_db_migrator'::regrole AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp']")" = 4
test "$(psql_fixture -c "SELECT count(*) FROM public.system_setting WHERE setting_key='retention_policy'")" = 0
test "$(psql_fixture -c "SELECT public.fn_get_retention_setting('chunk_keep_versions', 5, 1, 50) || ',' || public.fn_get_retention_setting('job_result_keep_days', 90, 7, 365)")" = 5,90

# 2. EXECUTE: nobody but the owner runs fn_get_retention_setting, rag_batch alone runs the three purge functions.
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl WHERE p.oid IN ($functions) AND (acl.grantee=0 OR (acl.is_grantable AND acl.grantee <> p.proowner)))")" = t
test "$(psql_fixture -c "SELECT bool_and(NOT has_function_privilege(r, 'public.fn_get_retention_setting(text,integer,integer,integer)', 'EXECUTE')) FROM unnest(ARRAY['rag_app','rag_pipeline','rag_batch','rag_auth','rag_admin','rag_monitor']) AS r")" = t
test "$(psql_fixture -c "SELECT bool_and(has_function_privilege('rag_batch', f, 'EXECUTE')) AND bool_and(NOT has_function_privilege(r, f, 'EXECUTE')) FROM unnest(ARRAY['public.fn_purge_doc_chunks(varchar)','public.fn_detach_archived_partition(text,text)','public.fn_purge_pipeline_job_results()']) AS f CROSS JOIN unnest(ARRAY['rag_app','rag_pipeline','rag_auth','rag_admin','rag_monitor']) AS r")" = t

# 3. Behavior inside a rolled-back transaction. pg_temp.probe runs an action and a check, always rolls both back,
#    and returns 'action|check' or 'ERR:<message>'.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.probe(p_action text, p_check text DEFAULT 'SELECT NULL') RETURNS text LANGUAGE plpgsql AS $f$
DECLARE
    v_action text;
    v_check text;
BEGIN
    BEGIN
        EXECUTE p_action INTO v_action;
        EXECUTE p_check INTO v_check;
        RAISE EXCEPTION 'PROBE_ROLLBACK:%|%', coalesce(v_action, ''), coalesce(v_check, '');
    EXCEPTION WHEN OTHERS THEN
        IF SQLERRM LIKE 'PROBE_ROLLBACK:%' THEN
            RETURN substr(SQLERRM, 16);
        END IF;
        RETURN 'ERR:' || SQLERRM;
    END;
END;
$f$;
CREATE FUNCTION pg_temp.expect(p_got text, p_want text, p_what text) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    IF p_got IS DISTINCT FROM p_want AND NOT (p_want LIKE '%\%%' AND p_got LIKE p_want) THEN
        RAISE EXCEPTION 'contract 20261223_01 % : expected %, got %', p_what, p_want, p_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.retention(p_value text) RETURNS text LANGUAGE sql AS $f$
    SELECT format('UPDATE public.system_setting SET setting_value = %L::jsonb WHERE setting_key = ''retention_policy''', p_value)
$f$;
CREATE FUNCTION pg_temp.with_retention(p_value text, p_action text) RETURNS text LANGUAGE plpgsql AS $f$
BEGIN
    EXECUTE pg_temp.retention(p_value);
    RETURN pg_temp.probe(p_action, 'SELECT NULL');
END;
$f$;
CREATE FUNCTION pg_temp.qlabel(p_back int) RETURNS text LANGUAGE sql AS $f$
    SELECT to_char(q AT TIME ZONE 'UTC', 'YYYY') || '_q' || to_char(q AT TIME ZONE 'UTC', 'Q')
    FROM (SELECT date_trunc('quarter', NOW(), 'UTC') - make_interval(months => p_back * 3) AS q) s
$f$;

-- The row a company saves through the policy API (the defaults here); 3-1 also deletes it to check the missing row.
INSERT INTO public.system_setting (setting_key, setting_value)
VALUES ('retention_policy', '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}');

-- Fixture: current v9; pinned archived v1..v6 (4 years), v7..v8 (2 years); never purgeable v0.1 unpinned, v0.2 blank
-- archive URI, v0.3 PII-purged, v0.4 URI without version ID and sha (all 4 years); rejected v0.9 with a chunk_history and a
-- chunk row; recent pending_review v9.1, which must not take a slot of the kept archived versions.
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
VALUES ('retention-fixture', 'retention fixture', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status, created_at,
                                     chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, pii_purged_at)
SELECT ('00000000-0000-4000-8000-0000000231' || lpad(n::text, 2, '0'))::uuid, 'retention-fixture', v, v, 'h' || v, s,
       NOW() - make_interval(years => y), u, pv, ps, pii
FROM (VALUES
    (1, 'v1', 'archived', 4, 's3://archive/v1.json', 'av1', repeat('1', 64), NULL::timestamptz),
    (2, 'v2', 'archived', 4, 's3://archive/v2.json', 'av2', repeat('2', 64), NULL),
    (3, 'v3', 'archived', 4, 's3://archive/v3.json', 'av3', repeat('3', 64), NULL),
    (4, 'v4', 'archived', 4, 's3://archive/v4.json', 'av4', repeat('4', 64), NULL),
    (5, 'v5', 'archived', 4, 's3://archive/v5.json', 'av5', repeat('5', 64), NULL),
    (6, 'v6', 'archived', 4, 's3://archive/v6.json', 'av6', repeat('6', 64), NULL),
    (7, 'v7', 'archived', 2, 's3://archive/v7.json', 'av7', repeat('7', 64), NULL),
    (8, 'v8', 'archived', 2, 's3://archive/v8.json', 'av8', repeat('8', 64), NULL),
    (9, 'v9', 'active', 0, NULL, NULL, NULL, NULL),
    (11, 'v0.1', 'archived', 4, NULL, NULL, NULL, NULL),
    (12, 'v0.2', 'archived', 4, '  ', 'av02', repeat('a', 64), NULL),
    (13, 'v0.3', 'archived', 4, 's3://archive/v03.json', 'av03', repeat('b', 64), NOW() - INTERVAL '1 day'),
    (14, 'v0.4', 'archived', 4, 's3://archive/v04.json', NULL, NULL, NULL),
    (19, 'v0.9', 'rejected', 4, NULL, NULL, NULL, NULL),
    (20, 'v9.1', 'pending_review', 0, NULL, NULL, NULL, NULL)
) AS f(n, v, s, y, u, pv, ps, pii);
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-000000023109' WHERE doc_id = 'retention-fixture';
INSERT INTO public.chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT 'retention-' || dv.doc_version, dv.doc_id, dv.version_id, 0, 's', 'c', to_tsvector('simple', 'c'),
       ('[' || repeat('0,', 1023) || '0]')::public.halfvec(1024)
FROM public.document_version dv WHERE dv.doc_id = 'retention-fixture' AND dv.version_status <> 'active';
INSERT INTO public.chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
VALUES ('retention-rejected-current', 'retention-fixture', '00000000-0000-4000-8000-000000023119', 0, 's', 'c',
        to_tsvector('simple', 'c'), ('[' || repeat('0,', 1023) || '0]')::public.halfvec(1024));
INSERT INTO public.pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, finished_at)
VALUES ('00000000-0000-4000-8000-000000023201', 'ingest', 'retention-fixture', 'done', NOW() - INTERVAL '10 days'),
       ('00000000-0000-4000-8000-000000023202', 'ingest', 'retention-fixture', 'done', NOW() - INTERVAL '100 days'),
       ('00000000-0000-4000-8000-000000023203', 'ingest', 'retention-fixture', 'done', NOW() - INTERVAL '400 days'),
       ('00000000-0000-4000-8000-000000023204', 'ingest', 'retention-other', 'done', NOW() - INTERVAL '100 days');
INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json)
SELECT 'parquet_archive_auth_audit_log_' || pg_temp.qlabel(n), '{"row_count_verified": true}'::jsonb FROM generate_series(1, 21) AS n
ON CONFLICT DO NOTHING;

CREATE TEMP VIEW retention_left AS
SELECT string_agg(replace(chunk_id, 'retention-', ''), ',' ORDER BY chunk_id) AS ids
FROM public.chunk_history WHERE doc_id = 'retention-fixture';
CREATE TEMP VIEW results_left AS
SELECT string_agg(right(job_id::text, 1), ',' ORDER BY job_id) AS ids
FROM public.pipeline_job_result WHERE doc_lineage_key = 'retention-fixture';
GRANT SELECT ON retention_left, results_left TO rag_batch;

DO $behavior$
DECLARE
    purge CONSTANT text := 'SELECT public.fn_purge_doc_chunks(''retention-fixture'')::text';
    left_ids CONSTANT text := 'SELECT ids FROM retention_left';
    jobs CONSTANT text := 'SELECT public.fn_purge_pipeline_job_results()::text';
    jobs_left CONSTANT text := 'SELECT ids FROM results_left';
    both_left CONSTANT text := 'SELECT coalesce((SELECT ids FROM results_left), '''') || ''/'' || coalesce((SELECT string_agg(right(job_id::text, 1), '','')'
                               || ' FROM public.pipeline_job_result WHERE doc_lineage_key = ''retention-other''), '''')';
    base CONSTANT jsonb := '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}';
    bad text;
    k record;
BEGIN
    -- 3-1. Helper return values: saved row, missing row (p_default), malformed rows fail closed.
    PERFORM pg_temp.expect(public.fn_get_retention_setting('chunk_keep_versions', 9, 1, 50)::text, '5', 'saved value');
    PERFORM pg_temp.expect(pg_temp.probe('DELETE FROM public.system_setting WHERE setting_key = ''retention_policy'' RETURNING 1',
        'SELECT public.fn_get_retention_setting(''chunk_keep_versions'', 9, 1, 50)'), '1|9', 'missing row returns p_default');
    FOREACH bad IN ARRAY ARRAY['{"chunk_keep_years": 3}', '[5, 3, 4, 90]', '"5"', 'null',
                              '{"chunk_keep_versions": "5"}', '{"chunk_keep_versions": 5.5}', '{"chunk_keep_versions": 5.0}',
                              '{"chunk_keep_versions": -1}', '{"chunk_keep_versions": null}', '{"chunk_keep_versions": true}',
                              '{"chunk_keep_versions": [5]}'] LOOP
        PERFORM pg_temp.expect(pg_temp.probe(pg_temp.retention(bad) || ' RETURNING 1',
            'SELECT public.fn_get_retention_setting(''chunk_keep_versions'', 5, 1, 50)'), 'ERR:retention_policy%', 'malformed ' || bad);
    END LOOP;
    PERFORM pg_temp.expect(pg_temp.probe(pg_temp.retention('{"chunk_keep_versions": 99999999999}') || ' RETURNING 1',
        'SELECT public.fn_get_retention_setting(''chunk_keep_versions'', 5, 1, 50)'), 'ERR:%out of range%', 'integer overflow');

    -- 3-2. Each caller passes its own range: both ends work, one step outside fails closed.
    FOR k IN SELECT * FROM (VALUES
        ('chunk_keep_versions', 1, 50, purge), ('chunk_keep_years', 1, 10, purge),
        ('audit_db_keep_quarters', 2, 20, format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(21))),
        ('job_result_keep_days', 7, 365, jobs)) AS t(key, lo, hi, action) LOOP
        PERFORM pg_temp.expect(pg_temp.with_retention(jsonb_set(base, ARRAY[k.key], to_jsonb(k.lo))::text, k.action), '%|', k.key || ' min');
        PERFORM pg_temp.expect(pg_temp.with_retention(jsonb_set(base, ARRAY[k.key], to_jsonb(k.hi))::text, k.action), '%|', k.key || ' max');
        PERFORM pg_temp.expect(pg_temp.with_retention(jsonb_set(base, ARRAY[k.key], to_jsonb(k.lo - 1))::text, k.action),
                               'ERR:retention_policy.%허용 범위%', k.key || ' below min');
        PERFORM pg_temp.expect(pg_temp.with_retention(jsonb_set(base, ARRAY[k.key], to_jsonb(k.hi + 1))::text, k.action),
                               'ERR:retention_policy.%허용 범위%', k.key || ' above max');
        PERFORM pg_temp.expect(pg_temp.with_retention((base - k.key)::text, k.action), 'ERR:retention_policy 설정에 필수 키%', k.key || ' missing');
    END LOOP;
    EXECUTE pg_temp.retention(base::text);

    -- 3-3. Purge range follows the values. Unpinned, blank-URI, PII-purged and pending_review versions stay at every value.
    PERFORM pg_temp.expect(pg_temp.probe(purge, left_ids), '5|v0.1,v0.2,v0.3,v0.4,v4,v5,v6,v7,v8,v9.1', 'default 5 versions / 3 years');
    EXECUTE pg_temp.retention(jsonb_set(base, '{chunk_keep_versions}', '2')::text);
    PERFORM pg_temp.expect(pg_temp.probe(purge, left_ids), '8|v0.1,v0.2,v0.3,v0.4,v7,v8,v9.1', '2 versions');
    EXECUTE pg_temp.retention(jsonb_set(base, '{chunk_keep_versions}', '1')::text);
    PERFORM pg_temp.expect(pg_temp.probe(purge, left_ids), '8|v0.1,v0.2,v0.3,v0.4,v7,v8,v9.1', '1 version keeps v7 by 3 years');
    EXECUTE pg_temp.retention(jsonb_set(jsonb_set(base, '{chunk_keep_versions}', '1'), '{chunk_keep_years}', '1')::text);
    PERFORM pg_temp.expect(pg_temp.probe(purge, left_ids), '9|v0.1,v0.2,v0.3,v0.4,v8,v9.1', '1 version / 1 year');
    EXECUTE pg_temp.retention(jsonb_set(base, '{chunk_keep_versions}', '50')::text);
    PERFORM pg_temp.expect(pg_temp.probe(purge, left_ids), '2|v0.1,v0.2,v0.3,v0.4,v1,v2,v3,v4,v5,v6,v7,v8,v9.1', '50 versions');

    -- 3-4. Audit partitions: the recency cut moves with audit_db_keep_quarters.
    EXECUTE pg_temp.retention(base::text);
    PERFORM pg_temp.expect(pg_temp.probe(format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(4))),
                           'ERR:최근 4분기%', '4 quarters keeps 4 back');
    PERFORM pg_temp.expect(pg_temp.probe(format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(5))),
                           '%:auth_audit_log_%|', '4 quarters releases 5 back');
    EXECUTE pg_temp.retention(jsonb_set(base, '{audit_db_keep_quarters}', '6')::text);
    PERFORM pg_temp.expect(pg_temp.probe(format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(5))),
                           'ERR:최근 6분기%', '6 quarters keeps 5 back');
    EXECUTE pg_temp.retention(jsonb_set(base, '{audit_db_keep_quarters}', '2')::text);
    PERFORM pg_temp.expect(pg_temp.probe(format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(3))),
                           '%:auth_audit_log_%|', '2 quarters releases 3 back');

    -- 3-5. Job results: the age cut moves with job_result_keep_days.
    EXECUTE pg_temp.retention(base::text);
    PERFORM pg_temp.expect(split_part(pg_temp.probe(jobs, jobs_left), '|', 2), '1', 'default 90 days');
    EXECUTE pg_temp.retention(jsonb_set(base, '{job_result_keep_days}', '7')::text);
    PERFORM pg_temp.expect(split_part(pg_temp.probe(jobs, jobs_left), '|', 2), '', '7 days');
    EXECUTE pg_temp.retention(jsonb_set(base, '{job_result_keep_days}', '365')::text);
    PERFORM pg_temp.expect(split_part(pg_temp.probe(jobs, jobs_left), '|', 2), '1,2', '365 days');

    -- 3-5b. While the document has a job row (any status) its results stay; another document's old result still goes.
    EXECUTE pg_temp.retention(base::text);
    FOREACH bad IN ARRAY ARRAY['reserved', 'pending'] LOOP
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key)
        VALUES ('00000000-0000-4000-8000-000000023301', 'ingest', bad, 'retention-fixture');
        PERFORM pg_temp.expect(pg_temp.probe(jobs, both_left), '1|1,2,3/', bad || ' job row keeps the document''s results');
        DELETE FROM public.pipeline_job WHERE job_id = '00000000-0000-4000-8000-000000023301';
    END LOOP;
    PERFORM pg_temp.expect(pg_temp.probe(jobs, both_left), '3|1/', 'results go once the job row is gone');
END;
$behavior$;

-- 3-6. A wrong value stops each purge before it deletes anything; rows stay in place after the failed calls.
UPDATE public.system_setting SET setting_value = '{"chunk_keep_versions": 0, "chunk_keep_years": 0, "audit_db_keep_quarters": 1, "job_result_keep_days": 1}'
WHERE setting_key = 'retention_policy';
SET LOCAL ROLE rag_batch;
DO $fail_closed$
BEGIN
    PERFORM pg_temp.expect(pg_temp.probe('SELECT public.fn_purge_doc_chunks(''retention-fixture'')::text'), 'ERR:retention_policy.%', 'chunk purge fails closed');
    PERFORM pg_temp.expect(pg_temp.probe('SELECT public.fn_purge_pipeline_job_results()::text'), 'ERR:retention_policy.%', 'job purge fails closed');
    PERFORM pg_temp.expect(pg_temp.probe(format('SELECT public.fn_detach_archived_partition(''auth_audit_log'', %L)', pg_temp.qlabel(21))),
                           'ERR:retention_policy.%', 'partition detach fails closed');
    BEGIN
        PERFORM public.fn_purge_doc_chunks('retention-fixture');
        RAISE EXCEPTION 'contract 20261223_01: wrong value did not stop fn_purge_doc_chunks';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE 'retention_policy.%' THEN RAISE; END IF;
    END;
    PERFORM pg_temp.expect((SELECT ids FROM retention_left), 'v0.1,v0.2,v0.3,v0.4,v0.9,v1,v2,v3,v4,v5,v6,v7,v8,v9.1', 'rows after failed purge');
    PERFORM pg_temp.expect((SELECT ids FROM results_left), '1,2,3', 'job results after failed purge');
    PERFORM pg_temp.expect((SELECT count(*)::text FROM public.chunk WHERE doc_id = 'retention-fixture'), '1', 'rejected chunk after failed purge');
END;
$fail_closed$;
RESET ROLE;

-- 3-7. Privilege: rag_batch cannot call the helper; the other service roles cannot run the job-result purge.
UPDATE public.system_setting SET setting_value = '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}'
WHERE setting_key = 'retention_policy';
SET LOCAL ROLE rag_batch;
DO $privilege$
BEGIN
    PERFORM pg_temp.expect(pg_temp.probe('SELECT public.fn_purge_pipeline_job_results()::text', 'SELECT ids FROM results_left'), '%|1', 'rag_batch purges job results');
    PERFORM pg_temp.expect(pg_temp.probe('SELECT public.fn_get_retention_setting(''chunk_keep_versions'', 5, 1, 50)::text'),
                           'ERR:permission denied for function fn_get_retention_setting', 'rag_batch helper call');
END;
$privilege$;
RESET ROLE;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(pg_temp.probe('SELECT public.fn_purge_pipeline_job_results()::text'),
                      'ERR:permission denied for function fn_purge_pipeline_job_results', 'rag_app job purge');
RESET ROLE;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect(pg_temp.probe('SELECT public.fn_purge_pipeline_job_results()::text'),
                      'ERR:permission denied for function fn_purge_pipeline_job_results', 'rag_pipeline job purge');
RESET ROLE;
ROLLBACK;
SQL

# 4. Second execution as rag_db_migrator under restricted search_path: same functions and ACLs, still no row; a saved value stays.
catalog() {
    psql_fixture -c "
        SELECT p.oid::regprocedure::text, p.prosrc, p.proowner::regrole::text, p.prosecdef, p.proconfig::text, p.proacl::text
        FROM pg_proc p WHERE p.oid IN ($functions) ORDER BY 1"
    psql_fixture -c "SELECT setting_value::text, version FROM public.system_setting WHERE setting_key='retention_policy'"
}
reapply() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat infra/database/migrations/v2.1/20261223_01_retention_policy.sql
    printf '\nRESET ROLE;\n'
}
before=$(catalog)
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
test "$({
    printf 'BEGIN;\n'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('retention_policy', '{\"chunk_keep_versions\": 7, \"chunk_keep_years\": 3, \"audit_db_keep_quarters\": 4, \"job_result_keep_days\": 90}');"
    reapply
    printf '%s\n' "SELECT setting_value->>'chunk_keep_versions' FROM public.system_setting WHERE setting_key = 'retention_policy';" 'ROLLBACK;'
} | psql_fixture)" = 7

# 5. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01,20261220_02,20261221_01,20261223_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261223_01 retention_policy setting, fail-closed purge ranges and privileges\n'
