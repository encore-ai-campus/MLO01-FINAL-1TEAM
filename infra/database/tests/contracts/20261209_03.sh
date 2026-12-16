#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# 1. Owner gate objects and newly created tables owned by rag_db_migrator.
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_class WHERE oid IN (pg_catalog.to_regclass('public.department'), pg_catalog.to_regclass('public.user_account'), pg_catalog.to_regclass('public.system_setting'), pg_catalog.to_regclass('public.pack_eval_run')) AND relowner = 'rag_db_migrator'::regrole")" = 4
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_proc WHERE oid = pg_catalog.to_regprocedure('public.update_updated_at_column()') AND proowner = 'rag_db_migrator'::regrole")" = 1

# 2. Schema, trigger, index, and initial 3 system_setting seeds.
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid='public.system_setting'::regclass AND attnum > 0 AND NOT attisdropped AND attname IN ('setting_key','setting_value','version','updated_by','updated_at')")" = 5
test "$(psql_fixture -c "SELECT count(*) FROM pg_attribute WHERE attrelid='public.pack_eval_run'::regclass AND attnum > 0 AND NOT attisdropped AND attname IN ('eval_id','knowledge_pack','eval_scope','recall_at_5','citation_precision','acl_leak_count','law_mix_count','passed','detail_json','executed_by','evaluated_at')")" = 11
test "$(psql_fixture -c "SELECT count(*) FROM pg_trigger WHERE tgrelid='public.system_setting'::regclass AND tgname='trg_system_setting_updated_at' AND NOT tgisinternal")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid='public.pack_eval_run'::regclass AND i.indisvalid AND c.relname='idx_pack_eval_run_pack_time'")" = 1
test "$(psql_fixture -c "SELECT setting_value->>'active_pack' = 'it_service' AND setting_value->'active_packs' = '[\"base\",\"it_service\"]'::jsonb AND version = 1 FROM public.system_setting WHERE setting_key='active_packs'")" = t
test "$(psql_fixture -c "SELECT jsonb_typeof(setting_value) = 'array' AND jsonb_array_length(setting_value) = 4 AND version = 1 FROM public.system_setting WHERE setting_key='public_ojt_questions'")" = t
test "$(psql_fixture -c "SELECT (setting_value->>'enforce')::boolean = false AND version = 1 FROM public.system_setting WHERE setting_key='pack_gate_mode'")" = t

# 3. Role table and column privilege matrix (26th reply 1-3, 3-1, §4).
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','public.system_setting','SELECT') AND has_table_privilege('rag_app','public.system_setting','INSERT') AND has_table_privilege('rag_app','public.system_setting','UPDATE') AND NOT has_table_privilege('rag_app','public.system_setting','DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app','public.pack_eval_run','SELECT') AND NOT has_table_privilege('rag_app','public.pack_eval_run','INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_app','public.department','ojt_questions_json','UPDATE') AND NOT has_table_privilege('rag_app','public.department','UPDATE') AND NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid='public.department'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname <> 'ojt_questions_json' AND has_column_privilege('rag_app','public.department',a.attname,'UPDATE'))")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline','public.system_setting','SELECT') AND NOT has_table_privilege('rag_pipeline','public.system_setting','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('rag_pipeline','public.pack_eval_run','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_batch','public.system_setting','SELECT') AND NOT has_table_privilege('rag_batch','public.system_setting','INSERT,UPDATE,DELETE,TRUNCATE') AND has_table_privilege('rag_batch','public.pack_eval_run','SELECT') AND has_table_privilege('rag_batch','public.pack_eval_run','INSERT') AND NOT has_table_privilege('rag_batch','public.pack_eval_run','UPDATE,DELETE,TRUNCATE')")" = t
test "$(psql_fixture -c "SELECT NOT has_table_privilege('rag_auth','public.system_setting','SELECT,INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('rag_auth','public.pack_eval_run','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')")" = t

# 4. aclexplode: no PUBLIC (grantee=0) and no DELETE/TRUNCATE for non-owner roles on system_setting/pack_eval_run.
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_class c CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl WHERE c.oid IN ('public.system_setting'::regclass, 'public.pack_eval_run'::regclass) AND (acl.grantee = 0 OR (acl.grantee <> c.relowner AND acl.privilege_type IN ('DELETE','TRUNCATE'))))")" = t

# 5. Behavioral checks inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_app;
DO $app_check$
BEGIN
    UPDATE public.department
    SET ojt_questions_json = '["계약 시험 질문"]'::jsonb
    WHERE dept_code = 'HR';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rag_app column UPDATE on department did not match HR fixture row';
    END IF;

    BEGIN
        UPDATE public.department SET default_name = '변경불가' WHERE dept_code = 'HR';
        RAISE EXCEPTION 'rag_app unexpectedly updated department.default_name';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    UPDATE public.system_setting
    SET setting_value = '{"active_pack": "ecommerce", "active_packs": ["base", "ecommerce"]}'::jsonb,
        version = version + 1
    WHERE setting_key = 'active_packs';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rag_app UPDATE on system_setting did not match active_packs seed row';
    END IF;

    BEGIN
        DELETE FROM public.system_setting WHERE setting_key = 'active_packs';
        RAISE EXCEPTION 'rag_app unexpectedly deleted from system_setting';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        INSERT INTO public.pack_eval_run (knowledge_pack, eval_scope, passed)
        VALUES ('ecommerce', 'full', TRUE);
        RAISE EXCEPTION 'rag_app unexpectedly inserted into pack_eval_run';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$app_check$;

RESET ROLE;
SET LOCAL ROLE rag_batch;
DO $batch_check$
BEGIN
    INSERT INTO public.pack_eval_run (knowledge_pack, eval_scope, recall_at_5, citation_precision, acl_leak_count, law_mix_count, passed)
    VALUES ('ecommerce', 'full', 0.9000, 0.9500, 0, 0, TRUE);

    BEGIN
        INSERT INTO public.pack_eval_run (knowledge_pack, eval_scope, recall_at_5, passed)
        VALUES ('ecommerce', 'invalid_scope', 0.9000, TRUE);
        RAISE EXCEPTION 'pack_eval_run CHECK failed to reject invalid eval_scope';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    BEGIN
        INSERT INTO public.pack_eval_run (knowledge_pack, eval_scope, recall_at_5, passed)
        VALUES ('ecommerce', 'retrieval', 1.2000, TRUE);
        RAISE EXCEPTION 'pack_eval_run CHECK failed to reject recall_at_5 > 1';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    BEGIN
        DELETE FROM public.pack_eval_run WHERE knowledge_pack = 'ecommerce';
        RAISE EXCEPTION 'rag_batch unexpectedly deleted from pack_eval_run';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$batch_check$;

RESET ROLE;
SET LOCAL ROLE rag_pipeline;
DO $pipe_check$
DECLARE
    cnt int;
BEGIN
    SELECT count(*) INTO cnt FROM public.system_setting WHERE setting_key = 'active_packs';
    IF cnt <> 1 THEN
        RAISE EXCEPTION 'rag_pipeline SELECT on system_setting returned %', cnt;
    END IF;
    BEGIN
        UPDATE public.system_setting SET version = version + 1 WHERE setting_key = 'active_packs';
        RAISE EXCEPTION 'rag_pipeline unexpectedly updated system_setting';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM count(*) FROM public.pack_eval_run;
        RAISE EXCEPTION 'rag_pipeline unexpectedly read pack_eval_run';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$pipe_check$;

RESET ROLE;
SET LOCAL ROLE rag_auth;
DO $auth_check$
BEGIN
    BEGIN
        PERFORM count(*) FROM public.system_setting;
        RAISE EXCEPTION 'rag_auth unexpectedly read system_setting';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM count(*) FROM public.pack_eval_run;
        RAISE EXCEPTION 'rag_auth unexpectedly read pack_eval_run';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$auth_check$;
ROLLBACK;
SQL

# 6. Migration history (includes 20261209_02 from PR 6).
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261209_03 system_setting, pack_eval_run, seeds and least-privilege grants\n'
