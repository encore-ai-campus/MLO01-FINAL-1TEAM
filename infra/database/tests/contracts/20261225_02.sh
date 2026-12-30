#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261225_02_scheduled_jobs.sql"
prepare_file="infra/database/releases/rag-v2.4.8.prepare.sql"
# SHA-256 of the v21_guard_audit_action() body in $mig_file; apps/rag_shared/db_contract_v24.py accepts it.
new_digest=1c67be48753ace9cb6fbe14cd955da9df164e829d8792795665e3665272e82b5

catalog() {
    psql_fixture -c "SELECT p.oid, p.proowner, p.proacl, p.prosecdef, encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex'),
            (SELECT a.attacl FROM pg_attribute a WHERE a.attrelid = 'public.document'::regclass AND a.attname = 'replaced_by_doc_id'),
            (SELECT string_agg(conname || pg_get_constraintdef(oid) || convalidated, ',' ORDER BY conname) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass)
        FROM pg_catalog.pg_proc p WHERE p.oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_sync_doc_acl_to_semantics()'::regprocedure,
            'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure) ORDER BY p.oid"
}

# 1. Same owner, invoker rights and trigger; the audit guard body is the reviewed one.
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') = '$new_digest'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_trigger WHERE tgrelid = 'public.auth_audit_log'::regclass AND tgname = 'trg_v21_guard_audit_action' AND tgenabled IN ('O', 'A') AND tgfoid = 'public.v21_guard_audit_action()'::regprocedure")" = 1
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline', 'public.document', 'replaced_by_doc_id', 'UPDATE') AND NOT has_column_privilege('rag_pipeline', 'public.document', 'replaced_by_doc_id', 'UPDATE WITH GRANT OPTION') AND NOT has_column_privilege('rag_pipeline', 'public.document', 'dept_owner', 'UPDATE') AND NOT has_column_privilege('rag_batch', 'public.document', 'replaced_by_doc_id', 'UPDATE')")" = t
# The two CHECKs next to the eleven of 20261223_02 and 20261225_01 with one new check function, which only rag_app may run.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 13
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND (p.proname LIKE 'fn\_setting\_is\_%' OR p.proname LIKE 'fn\_check\_setting\_%')")" = 13
test "$(psql_fixture -c "SELECT provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE') FROM pg_proc WHERE oid = 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure")" = t
# The term sync keeps its definer rights, owner, search_path and trigger, and no service role may call it.
test "$(psql_fixture -c "SELECT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND NOT EXISTS (SELECT FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) FROM pg_proc p WHERE oid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.document'::regclass AND tgname = 'trg_document_sync_semantics' AND tgenabled IN ('O', 'A') AND tgfoid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure")" = 1

# 2. Behavioral checks inside a rolled-back transaction: doc_expire without a person only, builder_publish with one.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.user_account (user_id, login_id, name) VALUES ('00000000-0000-4000-8000-0000000e0201', 'jobs-contract', 'jobs fixture');
SET LOCAL ROLE rag_pipeline;
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('doc_expire', '{"trigger": "scheduled_expire"}');
INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES
    ('builder_publish', '00000000-0000-4000-8000-0000000e0201', '{}'), ('doc_upload', '00000000-0000-4000-8000-0000000e0201', '{}');
DO $pipe_check$
DECLARE
    v_action text;
BEGIN
    BEGIN
        INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_expire', '00000000-0000-4000-8000-0000000e0201', '{}');
        RAISE EXCEPTION 'rag_pipeline wrote doc_expire for a person';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    FOREACH v_action IN ARRAY ARRAY['doc_verify', 'doc_extend', 'policy_update', 'approve'] LOOP
        BEGIN
            INSERT INTO public.auth_audit_log (action, detail_json) VALUES (v_action, '{}');
            RAISE EXCEPTION 'rag_pipeline wrote %', v_action;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
    END LOOP;
END;
$pipe_check$;
RESET ROLE;
SET LOCAL ROLE rag_app;
INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_expire', '00000000-0000-4000-8000-0000000e0201', '{}');
ROLLBACK;
SQL

# 2a. document_review_cycle as rag_app: the default and both ends pass, everything else is a check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_review_cycle', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261225_02 document_review_cycle=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.cycle(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"default_months": 6, "expiry_notice_days": 30, "rules": [{"doc_types": ["official_policy"], "chapters": ["ch01"], "months": 12}]}'::jsonb || p_change
$f$;
CREATE FUNCTION pg_temp.rule(p_change jsonb) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT pg_temp.cycle(jsonb_build_object('rules', jsonb_build_array(pg_temp.cycle() #> '{rules,0}' || p_change)))
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    (pg_temp.cycle()), (pg_temp.cycle('{"rules": []}')), (pg_temp.cycle('{"default_months": 1, "expiry_notice_days": 1}')),
    (pg_temp.cycle('{"default_months": 120, "expiry_notice_days": 365}')), (pg_temp.rule('{"chapters": [], "months": 1}')),
    (pg_temp.rule('{"doc_types": ["ojt_guide", "standard_template", "benchmark_reference"], "months": 120}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('"x"'), (pg_temp.cycle() - 'default_months'), (pg_temp.cycle() - 'rules'),
    (pg_temp.cycle() - 'expiry_notice_days'), (pg_temp.cycle('{"typo": 1}')), (pg_temp.cycle('{"default_months": 0}')),
    (pg_temp.cycle('{"default_months": 121}')), (pg_temp.cycle('{"default_months": 6.0}')), (pg_temp.cycle('{"default_months": "6"}')),
    (pg_temp.cycle('{"default_months": null}')), (pg_temp.cycle('{"expiry_notice_days": 0}')), (pg_temp.cycle('{"expiry_notice_days": 366}')),
    (pg_temp.cycle('{"rules": {}}')), (pg_temp.cycle('{"rules": [1]}')), (pg_temp.cycle('{"rules": [{}]}')), (pg_temp.rule('{"typo": 1}')),
    (pg_temp.rule('{"months": 0}')), (pg_temp.rule('{"months": 121}')), (pg_temp.rule('{"months": "12"}')),
    (pg_temp.rule('{"doc_types": []}')), (pg_temp.rule('{"doc_types": ["law"]}')), (pg_temp.rule('{"doc_types": ["ojt_guide", "ojt_guide"]}')),
    (pg_temp.rule('{"chapters": null}')), (pg_temp.rule('{"chapters": [1]}')), (pg_temp.rule('{"chapters": [""]}')),
    (pg_temp.rule('{"chapters": [" ch01"]}')), (pg_temp.rule('{"chapters": ["ch01", "ch01"]}'))) AS bad(v);
ROLLBACK;
SQL

# 2b. Terms follow their document as rag_pipeline: off when it closes, on again when it reopens, never wider than the document:
#     a term with the document's access follows it, a narrower one keeps its own (through grade A too) until it lies outside; revoked and grade A terms and relations stay off.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
VALUES ('jobs-terms', 'jobs fixture', 'official_policy', 'HR', 'B', '{HR,FIN}');
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash)
VALUES ('00000000-0000-4000-8000-0000000e0202', 'jobs-terms', 'v1', 'jobs fixture', 'jobs-terms-hash');
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-0000000e0202' WHERE doc_id = 'jobs-terms';
INSERT INTO public.ontology_concept (concept_id, canonical_term, description, source_doc_id, security_level, allowed_depts, status)
SELECT 'jobs-' || s, 'jobs ' || s, 'jobs fixture', 'jobs-terms', 'B', '{HR,FIN}'::text[], s FROM unnest(ARRAY['approved', 'revoked']) s
UNION ALL SELECT 'jobs-narrow', 'jobs narrow', 'jobs fixture', 'jobs-terms', 'B', '{HR}'::text[], 'approved';
INSERT INTO public.knowledge_assertion (subject_key, subject_name, relation_type, object_key, object_name, source_doc_id, evidence_version_id, security_level, allowed_depts, status)
SELECT 'jobs-terms', 'jobs fixture', relation_type, 'jobs-other', 'jobs fixture', 'jobs-terms', '00000000-0000-4000-8000-0000000e0202', 'B', '{HR,FIN}'::text[], 'approved'
FROM public.ontology_relation_type LIMIT 1;
SET LOCAL ROLE rag_pipeline;
UPDATE public.document SET current_version_id = NULL WHERE doc_id = 'jobs-terms';
RESET ROLE;
UPDATE public.document SET allowed_depts = '{HR,LGL}' WHERE doc_id = 'jobs-terms';
SET LOCAL ROLE rag_pipeline;
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-0000000e0202' WHERE doc_id = 'jobs-terms';
RESET ROLE;
DO $terms$
BEGIN
    IF (SELECT string_agg(concept_id || is_active || security_level || allowed_depts::text, ',' ORDER BY concept_id)
        FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms') <> 'jobs-approvedtrueB{HR,LGL},jobs-narrowtrueB{HR},jobs-revokedfalseB{HR,LGL}'
       OR (SELECT count(*) FILTER (WHERE is_active) + 10 * count(*) FROM public.knowledge_assertion WHERE source_doc_id = 'jobs-terms') <> 10 THEN
        RAISE EXCEPTION 'contract 20261225_02: terms of a reopened document';
    END IF;
END;
$terms$;
UPDATE public.document SET current_version_id = NULL, security_level = 'A' WHERE doc_id = 'jobs-terms';
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-0000000e0202' WHERE doc_id = 'jobs-terms';
-- An open document lowered from grade A: off by default, on when the company says so.
UPDATE public.document SET security_level = 'A' WHERE doc_id = 'jobs-terms';
UPDATE public.document SET security_level = 'B' WHERE doc_id = 'jobs-terms';
CREATE TEMP TABLE lowered AS SELECT count(*) FILTER (WHERE is_active) AS n FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms';
SET LOCAL ROLE rag_app;
INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_terms', '{"turn_on_after_grade_a": true}')
ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
RESET ROLE;
UPDATE public.document SET security_level = 'A' WHERE doc_id = 'jobs-terms';
UPDATE public.document SET security_level = 'B' WHERE doc_id = 'jobs-terms';
INSERT INTO lowered SELECT count(*) FILTER (WHERE is_active) FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms';
CREATE TEMP TABLE access (step int, terms text);
INSERT INTO access SELECT 1, string_agg(concept_id || allowed_depts::text, ',' ORDER BY concept_id) FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms';
UPDATE public.document SET security_level = 'C', allowed_depts = '{ALL_EMP}' WHERE doc_id = 'jobs-terms';
INSERT INTO access SELECT 2, string_agg(concept_id || allowed_depts::text, ',' ORDER BY concept_id) FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms';
UPDATE public.document SET security_level = 'B', allowed_depts = '{FIN}' WHERE doc_id = 'jobs-terms';
INSERT INTO access SELECT 3, string_agg(concept_id || allowed_depts::text, ',' ORDER BY concept_id) FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms';
UPDATE public.document SET security_level = 'A' WHERE doc_id = 'jobs-terms';
DO $grade_a$
BEGIN
    IF EXISTS (SELECT FROM public.ontology_concept WHERE source_doc_id = 'jobs-terms' AND is_active) THEN
        RAISE EXCEPTION 'contract 20261225_02: a grade A term was turned on';
    END IF;
    IF (SELECT array_agg(n ORDER BY n) FROM lowered) <> ARRAY[0, 2]::bigint[] THEN
        RAISE EXCEPTION 'contract 20261225_02: terms after grade A do not follow the setting';
    END IF;
    IF (SELECT array_agg(terms ORDER BY step) FROM access) <> ARRAY[
        'jobs-approved{HR,LGL},jobs-narrow{HR},jobs-revoked{HR,LGL}', 'jobs-approved{ALL_EMP},jobs-narrow{HR},jobs-revoked{ALL_EMP}',
        'jobs-approved{FIN},jobs-narrow{FIN},jobs-revoked{FIN}'] THEN
        RAISE EXCEPTION 'contract 20261225_02: a narrower term was widened, or a term did not follow its document';
    END IF;
END;
$grade_a$;
ROLLBACK;
SQL

# 3. Audit table owner: with an administrator-owned audit table a removed partition cannot come back; after the release
#    prepare file it does, for both tables. The prepare file stops on another owner and outside the release runner.
audit_owner_sql="SELECT format('ALTER TABLE %s OWNER TO postgres', c.oid::regclass) FROM pg_class c WHERE c.oid = 'public.auth_audit_log'::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass) \\gexec"
fingerprint="CREATE FUNCTION pg_temp.fingerprint(layout jsonb) RETURNS jsonb LANGUAGE sql AS 'SELECT layout';"
drop_last_partition() {
    cat <<'SQL'
SELECT format('DROP TABLE IF EXISTS public.%s_%s', parent, to_char(date_trunc('quarter', NOW(), 'UTC') AT TIME ZONE 'UTC' + interval '6 months', 'YYYY"_q"Q'))
FROM unnest(ARRAY['auth_audit_log', 'answer_feedback']) AS parent \gexec
SQL
}
must_stop() {
    local pattern=$1 output
    if output=$(psql_fixture 2>&1); then
        echo "contract 20261225_02: expected a stop matching: $pattern"
        exit 1
    fi
    grep -E "$pattern" <<<"$output"
}
# Without ownership the function stops either at adding the partition or at the grants of one that exists.
{ echo 'BEGIN;'; echo "$audit_owner_sql"; drop_last_partition; echo 'SET LOCAL ROLE rag_batch; SELECT public.fn_ensure_next_quarter_partitions();'; } |
    must_stop '(must be owner of|permission denied for) table auth_audit_log'
{ echo 'BEGIN;'; cat "$prepare_file"; } | must_stop 'Unexpected DB01 scheduled jobs target or audit table owner'
{ echo 'BEGIN;'; echo "$fingerprint"; echo 'ALTER TABLE public.auth_audit_log_default OWNER TO rag_admin;'; cat "$prepare_file"; } |
    must_stop 'Unexpected DB01 scheduled jobs target or audit table owner'
{
    echo 'BEGIN;'
    echo "$audit_owner_sql"
    echo "$fingerprint"
    cat "$prepare_file" "$prepare_file"
    drop_last_partition
    cat <<'SQL'
SET LOCAL ROLE rag_batch;
DO $created$
BEGIN
    IF cardinality(public.fn_ensure_next_quarter_partitions()) < 2 OR cardinality(public.fn_ensure_next_quarter_partitions()) <> 0 THEN
        RAISE EXCEPTION 'The removed quarter was not created exactly once for both tables';
    END IF;
END;
$created$;
RESET ROLE;
DO $owners$
BEGIN
    IF EXISTS (SELECT FROM pg_class c WHERE c.relowner <> 'rag_db_migrator'::regrole
               AND (c.oid = 'public.auth_audit_log'::regclass
                    OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass)))
       OR NOT has_table_privilege('rag_batch', 'public.auth_audit_log', 'SELECT')
       OR has_table_privilege('rag_app', 'public.auth_audit_log', 'UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('rag_pipeline', 'public.auth_audit_log', 'UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('rag_batch', 'public.auth_audit_log', 'INSERT,UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'Unexpected audit table owner or service privileges after the prepare file';
    END IF;
END;
$owners$;
SET LOCAL ROLE rag_app;
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('login', '{}');
ROLLBACK;
SQL
} | psql_fixture

# 4. Second execution idempotency as rag_db_migrator under restricted search_path keeps identity, owner and ACLs.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_document_review_cycle, DROP CONSTRAINT chk_system_setting_document_terms;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('document_review_cycle', '\"marker_value_4b8e\"'), ('document_terms', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261225_02: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: document_review_cycle, document_terms.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261225_02: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261225_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261225_02 rag_pipeline writes doc_expire without a person and builder_publish, audit partitions need the prepared owner, the review cycle check, terms of a reopened document, idempotent\n'
