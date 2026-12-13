#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Owner gate objects owned by rag_db_migrator.
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_class WHERE oid = pg_catalog.to_regclass('public.law_chunk') AND relowner = 'rag_db_migrator'::regrole")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_proc WHERE oid IN (pg_catalog.to_regprocedure('public.update_updated_at_column()'), pg_catalog.to_regprocedure('public.tsv_to_text(tsvector)')) AND proowner = 'rag_db_migrator'::regrole")" = 2

# 2. document_version pin columns, chunk_history table, columns, indexes and ontology defaults.
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid='public.document_version'::regclass AND NOT attisdropped AND ((attname='chunk_archive_version_id' AND format_type(atttypid,atttypmod)='character varying(128)') OR (attname='chunk_archive_sha256' AND format_type(atttypid,atttypmod)='character varying(64)'))")" = 2
test "$(psql_fixture -c "SELECT c.relowner='rag_db_migrator'::regrole FROM pg_class c WHERE c.oid='public.chunk_history'::regclass")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid='public.chunk_history'::regclass AND attnum > 0 AND NOT attisdropped AND attname IN ('chunk_id','doc_id','version_id','chunk_index','section_path','content','tsv','embedding','concept_ids','applied_dict_version','moved_at')")" = 11
test "$(psql_fixture -c "SELECT format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid='public.chunk_history'::regclass AND attname='embedding'")" = "halfvec(1024)"
test "$(psql_fixture -c "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid='public.chunk_history'::regclass AND i.indisvalid AND c.relname IN ('idx_chunk_history_doc_version','idx_chunk_history_version_doc','idx_chunk_history_dict_ver','idx_chunk_history_embedding_hnsw','idx_chunk_history_tsv_gin','idx_chunk_history_concepts_gin','idx_chunk_history_bm25')")" = 7
test "$(psql_fixture -c "SELECT count(DISTINCT am.amname) FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam WHERE i.indrelid='public.chunk_history'::regclass AND i.indisvalid AND am.amname IN ('hnsw','gin','bm25')")" = 3
test "$(psql_fixture -c "SELECT count(*) FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid=d.adrelid AND a.attnum=d.adnum WHERE (a.attrelid='public.ontology_concept'::regclass AND a.attname IN ('dict_version','schema_version') AND pg_get_expr(d.adbin,d.adrelid)='''v2.3''::character varying') OR (a.attrelid='public.ontology_relation_type'::regclass AND a.attname='schema_version' AND pg_get_expr(d.adbin,d.adrelid)='''v2.3''::character varying')")" = 3

# 3. Role table and column privilege matrix (24th reply §1 #3).
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','public.chunk','SELECT') AND NOT has_table_privilege('rag_app','public.chunk','INSERT,UPDATE,DELETE,TRUNCATE') AND has_table_privilege('rag_app','public.chunk_history','SELECT') AND NOT has_table_privilege('rag_app','public.chunk_history','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline','public.chunk','SELECT') AND has_table_privilege('rag_pipeline','public.chunk','INSERT') AND has_table_privilege('rag_pipeline','public.chunk','DELETE') AND NOT has_table_privilege('rag_pipeline','public.chunk','TRUNCATE') AND NOT has_table_privilege('rag_pipeline','public.chunk','UPDATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline','public.chunk_history','SELECT') AND has_table_privilege('rag_pipeline','public.chunk_history','INSERT') AND has_table_privilege('rag_pipeline','public.chunk_history','DELETE') AND NOT has_table_privilege('rag_pipeline','public.chunk_history','TRUNCATE') AND NOT has_table_privilege('rag_pipeline','public.chunk_history','UPDATE')")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline','public.chunk','tsv','UPDATE') AND has_column_privilege('rag_pipeline','public.chunk','concept_ids','UPDATE') AND has_column_privilege('rag_pipeline','public.chunk','applied_dict_version','UPDATE') AND NOT has_table_privilege('rag_pipeline','public.chunk','UPDATE') AND NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid='public.chunk'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname NOT IN ('tsv','concept_ids','applied_dict_version') AND has_column_privilege('rag_pipeline','public.chunk',a.attname,'UPDATE'))")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline','public.chunk_history','tsv','UPDATE') AND has_column_privilege('rag_pipeline','public.chunk_history','concept_ids','UPDATE') AND has_column_privilege('rag_pipeline','public.chunk_history','applied_dict_version','UPDATE') AND NOT has_table_privilege('rag_pipeline','public.chunk_history','UPDATE') AND NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid='public.chunk_history'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname NOT IN ('tsv','concept_ids','applied_dict_version') AND has_column_privilege('rag_pipeline','public.chunk_history',a.attname,'UPDATE'))")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline','public.law_chunk','tsv','UPDATE') AND NOT has_column_privilege('rag_pipeline','public.law_chunk','content','UPDATE') AND NOT has_column_privilege('rag_pipeline','public.law_chunk','embedding','UPDATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_batch','public.chunk_history','SELECT') AND has_table_privilege('rag_batch','public.chunk_history','MAINTAIN') AND NOT has_table_privilege('rag_batch','public.chunk_history','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_class c CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl WHERE c.oid='public.chunk_history'::regclass AND acl.grantee=0)")" = t

# 4. Function PUBLIC EXECUTE revocation and least-privilege per-role EXECUTE.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.oid IN (to_regprocedure('public.fn_purge_doc_chunks(varchar)'), to_regprocedure('public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)')) AND p.prosecdef AND p.proowner='rag_db_migrator'::regrole AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp']")" = 2
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl WHERE p.oid IN (to_regprocedure('public.update_updated_at_column()'), to_regprocedure('public.fn_parse_doc_version_key(text)'), to_regprocedure('public.tsv_to_text(tsvector)'), to_regprocedure('public.fn_block_grade_a_semantic_leak()'), to_regprocedure('public.fn_sync_doc_acl_to_semantics()'), to_regprocedure('public.fn_guard_pipeline_job_insert()'), to_regprocedure('public.fn_purge_doc_chunks(varchar)'), to_regprocedure('public.fn_redact_offboarded_version(uuid,text,varchar,text)'), to_regprocedure('public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)'), to_regprocedure('public.fn_ensure_next_quarter_partitions()'), to_regprocedure('public.fn_detach_archived_partition(text,text)')) AND acl.grantee=0 AND acl.privilege_type='EXECUTE')")" = t
test "$(psql_fixture -c "SELECT has_function_privilege('rag_app','public.fn_parse_doc_version_key(text)','EXECUTE') AND has_function_privilege('rag_app','public.tsv_to_text(tsvector)','EXECUTE') AND NOT has_function_privilege('rag_app','public.fn_purge_doc_chunks(varchar)','EXECUTE') AND NOT has_function_privilege('rag_app','public.fn_redact_offboarded_version(uuid,text,varchar,text)','EXECUTE') AND NOT has_function_privilege('rag_app','public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)','EXECUTE') AND NOT has_function_privilege('rag_app','public.fn_ensure_next_quarter_partitions()','EXECUTE') AND NOT has_function_privilege('rag_app','public.fn_detach_archived_partition(text,text)','EXECUTE')")" = t
test "$(psql_fixture -c "SELECT has_function_privilege('rag_pipeline','public.fn_parse_doc_version_key(text)','EXECUTE') AND has_function_privilege('rag_pipeline','public.tsv_to_text(tsvector)','EXECUTE') AND has_function_privilege('rag_pipeline','public.fn_redact_offboarded_version(uuid,text,varchar,text)','EXECUTE') AND has_function_privilege('rag_pipeline','public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)','EXECUTE') AND NOT has_function_privilege('rag_pipeline','public.fn_purge_doc_chunks(varchar)','EXECUTE') AND NOT has_function_privilege('rag_pipeline','public.fn_ensure_next_quarter_partitions()','EXECUTE') AND NOT has_function_privilege('rag_pipeline','public.fn_detach_archived_partition(text,text)','EXECUTE')")" = t
test "$(psql_fixture -c "SELECT has_function_privilege('rag_batch','public.fn_parse_doc_version_key(text)','EXECUTE') AND has_function_privilege('rag_batch','public.tsv_to_text(tsvector)','EXECUTE') AND has_function_privilege('rag_batch','public.fn_purge_doc_chunks(varchar)','EXECUTE') AND has_function_privilege('rag_batch','public.fn_ensure_next_quarter_partitions()','EXECUTE') AND has_function_privilege('rag_batch','public.fn_detach_archived_partition(text,text)','EXECUTE') AND NOT has_function_privilege('rag_batch','public.fn_redact_offboarded_version(uuid,text,varchar,text)','EXECUTE') AND NOT has_function_privilege('rag_batch','public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)','EXECUTE')")" = t

# 5. fn_purge_doc_chunks preserves pii_purged_at archived versions beyond retention while purging non-purged ones (rolled back).
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
VALUES ('purge-pii-fixture', 'purge pii fixture', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);

INSERT INTO public.document_version (
    version_id, doc_id, doc_version, raw_markdown, content_hash, version_status,
    created_at, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, pii_purged_at
)
VALUES
    ('00000000-0000-4000-8000-000000000051', 'purge-pii-fixture', 'v1', 'v1', 'h1', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v1.json', 'av1', repeat('a', 64), NULL),
    ('00000000-0000-4000-8000-000000000052', 'purge-pii-fixture', 'v2', 'v2', 'h2', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v2.json', 'av2', repeat('b', 64), NOW() - INTERVAL '1 day'),
    ('00000000-0000-4000-8000-000000000053', 'purge-pii-fixture', 'v3', 'v3', 'h3', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v3.json', 'av3', repeat('c', 64), NULL),
    ('00000000-0000-4000-8000-000000000054', 'purge-pii-fixture', 'v4', 'v4', 'h4', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v4.json', 'av4', repeat('d', 64), NULL),
    ('00000000-0000-4000-8000-000000000055', 'purge-pii-fixture', 'v5', 'v5', 'h5', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v5.json', 'av5', repeat('e', 64), NULL),
    ('00000000-0000-4000-8000-000000000056', 'purge-pii-fixture', 'v6', 'v6', 'h6', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v6.json', 'av6', repeat('f', 64), NULL),
    ('00000000-0000-4000-8000-000000000057', 'purge-pii-fixture', 'v7', 'v7', 'h7', 'archived', NOW() - INTERVAL '4 years', 's3://archive/v7.json', 'av7', repeat('0', 64), NULL);

INSERT INTO public.chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
VALUES
    ('purge-pii-v1-c0', 'purge-pii-fixture', '00000000-0000-4000-8000-000000000051', 0, 's1', 'archived purgeable', to_tsvector('simple', 'archived purgeable'), ('[' || repeat('0,', 1023) || '0]')::public.halfvec(1024)),
    ('purge-pii-v2-c0', 'purge-pii-fixture', '00000000-0000-4000-8000-000000000052', 0, 's1', 'offboarded redacted', to_tsvector('simple', 'offboarded redacted'), ('[' || repeat('0,', 1023) || '0]')::public.halfvec(1024));

SET LOCAL ROLE rag_batch;
DO $purge_check$
DECLARE
    deleted_cnt int;
BEGIN
    deleted_cnt := public.fn_purge_doc_chunks('purge-pii-fixture');
    IF deleted_cnt <> 1 THEN
        RAISE EXCEPTION 'expected fn_purge_doc_chunks to delete 1 row, got %', deleted_cnt;
    END IF;
    IF EXISTS (SELECT 1 FROM public.chunk_history WHERE chunk_id = 'purge-pii-v1-c0') THEN
        RAISE EXCEPTION 'non-pii-purged archived version beyond retention was not purged';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.chunk_history WHERE chunk_id = 'purge-pii-v2-c0') THEN
        RAISE EXCEPTION 'pii_purged_at archived version was wrongly purged';
    END IF;
END;
$purge_check$;
ROLLBACK;
SQL

# 6. Migration history and prior fixture data preservation.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00' FROM db_release.migration_history WHERE result='success'")" = t
test "$(psql_fixture -c "SELECT count(*) FROM public.document WHERE doc_id='fixture-doc'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM public.document_version WHERE version_id='00000000-0000-4000-8000-000000000024'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM public.user_account WHERE user_id IN ('00000000-0000-4000-8000-000000000021','00000000-0000-4000-8000-000000000022','00000000-0000-4000-8000-000000000023')")" = 3
test "$(psql_fixture -c "SELECT count(*) FROM public.document_intake WHERE doc_lineage_key='pre-v23-warning-fixture'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM public.auth_audit_log WHERE detail_json->>'fixture'='preserve'")" = 1

printf 'PASS: 20261208_00 v2.4 chunk_history, privileges, functions and fixture preservation\n'
