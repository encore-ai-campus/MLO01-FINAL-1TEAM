#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_05_knowledge.sql"
undo_file="infra/database/proposals/v2.4/knowledge.rollback.sql"
catalog="
SELECT conname, convalidated, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN ('public.knowledge_assertion'::regclass, 'public.ontology_relation_type'::regclass, 'public.department'::regclass, 'public.system_setting'::regclass) ORDER BY conname;
SELECT indexrelid::regclass, pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid = 'public.knowledge_assertion'::regclass ORDER BY 1;
SELECT attrelid::regclass, attname, attacl FROM pg_attribute WHERE attrelid IN ('public.knowledge_assertion'::regclass, 'public.ontology_relation_type'::regclass, 'public.department'::regclass) AND attnum > 0 ORDER BY attrelid, attnum;
SELECT relname, relacl FROM pg_class WHERE oid IN ('public.knowledge_assertion'::regclass, 'public.ontology_relation_type'::regclass, 'public.department'::regclass) ORDER BY relname;
SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_sync_doc_acl_to_semantics', 'v21_guard_audit_action', 'fn_check_setting_document_conflicts', 'fn_check_setting_feature_permissions', 'fn_check_setting_answer_texts', 'fn_check_setting_ontology_policy') ORDER BY proname;"

# 1. Who may change what. Nobody but the owner may change the ends, the source or the access values of a relation, or delete a row.
columns() { psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.$1'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('$2', attrelid, attnum, '$3')"; }
test "$(columns knowledge_assertion rag_app UPDATE)" = approved_at,approved_by,clause_ref,condition_json,is_active,status
test "$(columns ontology_relation_type rag_app INSERT)" = description,is_symmetric,relation_type
test "$(columns ontology_relation_type rag_app UPDATE)" = description,is_active,is_symmetric
test "$(columns department rag_app INSERT)" = ad_group_name,default_name,dept_code,focus_concept_ids,layer_group,mission_profile
test "$(columns department rag_app UPDATE)" = ad_group_name,default_name,focus_concept_ids,is_active,mission_profile,ojt_questions_json,pack_labels_json
test "$(psql_fixture -c "SELECT count(*) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r, unnest(ARRAY['knowledge_assertion', 'ontology_relation_type', 'department']) AS t WHERE has_table_privilege(r, 'public.' || t, 'DELETE')")" = 0
test "$(columns user_account rag_pipeline SELECT)" = access_end_date,dept_code,email,employee_no,extra_depts,login_id,role,status,user_id
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_pipeline', 'public.ontology_relation_type', 'INSERT, UPDATE') OR has_any_column_privilege('rag_pipeline', 'public.department', 'INSERT, UPDATE')")" = f

# 2. Constraints, the unique pair, the trigger and the guard, seen by the service roles.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.refused(p_sql TEXT, p_state TEXT) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    EXECUTE p_sql;
    RAISE EXCEPTION 'contract 20261231_05: accepted %', p_sql;
EXCEPTION WHEN OTHERS THEN
    IF SQLSTATE <> p_state THEN RAISE; END IF;
END;
$f$;
CREATE FUNCTION pg_temp.rows_on() RETURNS TEXT LANGUAGE sql AS $f$
    SELECT string_agg(subject_key || object_key || ':' || security_level || array_to_string(allowed_depts, '+'), ',' ORDER BY subject_key, object_key) FROM public.knowledge_assertion
    WHERE is_active AND subject_key LIKE 'k-%'
$f$;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
SELECT 'k-' || n, 'k', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'] FROM unnest(ARRAY['a', 'b', 'c']) AS n;
INSERT INTO public.document_version (doc_id, doc_version, raw_markdown, content_hash) SELECT 'k-' || n, 'v1.0', '-', repeat('0', 64) FROM unnest(ARRAY['a', 'b', 'c']) AS n;
UPDATE public.document d SET current_version_id = v.version_id FROM public.document_version v WHERE v.doc_id = d.doc_id AND d.doc_id LIKE 'k-%';

SET LOCAL ROLE rag_app;
INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json, source_doc_id, source_type, status)
VALUES ('conflictsWith', 'k-a', 'k-a', 'k-b', 'k-b', '{"clause_pair": "x", "priority": "document", "priority_doc_id": "k-b"}', 'k-a', 'manual', 'approved'),
       ('conflictsWith', 'k-b', 'k-b', 'k-a', 'k-a', '{"priority": "each_own"}', 'k-b', 'manual', 'approved');
INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, evidence_version_id, source_type, status)
SELECT 'precedes', 'k-c', 'k-c', 'k-a', 'k-a', 'k-c', current_version_id, 'rule', 'approved' FROM public.document WHERE doc_id = 'k-c';
SELECT pg_temp.refused($q$INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, source_type, status)
    VALUES ('conflictsWith', 'k-a', 'k-a', 'k-b', 'k-b', 'k-a', 'manual', 'approved')$q$, '23505');
SELECT pg_temp.refused(format($q$UPDATE public.knowledge_assertion SET condition_json = %L WHERE subject_key = 'k-a'$q$, v), '23514')
FROM (VALUES ('{"priority": "setting"}'), ('{"priority": null}'), ('{"priority": "document"}'), ('{"priority": "document", "priority_doc_id": "k-c"}'), ('{"priority": "document", "priority_doc_id": null}'),
             ('{"priority": "ask_owner", "priority_doc_id": "k-a"}'), ('{"priority_doc_id": "k-a"}'), ('[]')) AS bad(v);
SELECT pg_temp.refused($q$UPDATE public.knowledge_assertion SET allowed_depts = '{PUBLIC}' WHERE subject_key = 'k-a'$q$, '42501');
SELECT pg_temp.refused($q$DELETE FROM public.knowledge_assertion WHERE subject_key = 'k-a'$q$, '42501');
SELECT pg_temp.refused(format('UPDATE public.ontology_relation_type SET is_active = false WHERE relation_type = %L', t), '23514'),
       pg_temp.refused(format('UPDATE public.ontology_relation_type SET is_symmetric = NOT is_symmetric WHERE relation_type = %L', t), '23514')
FROM unnest(ARRAY['belongsTo', 'responsibleFor', 'precedes', 'requiresForm', 'conflictsWith', 'references']) AS t;
UPDATE public.ontology_relation_type SET description = 'x' WHERE relation_type = 'precedes';
INSERT INTO public.ontology_relation_type (relation_type, description, is_symmetric) VALUES ('replaces', 'x', false);
UPDATE public.ontology_relation_type SET is_active = false WHERE relation_type = 'replaces';
SELECT pg_temp.refused(format('INSERT INTO public.ontology_relation_type (relation_type, description, is_symmetric) VALUES (%L, %L, false)', t, 'x'), '23514') FROM unnest(ARRAY['Replaces', 'r', 're place', 'r1', '대체함']) AS t;
INSERT INTO public.department (dept_code, default_name, layer_group) VALUES ('TF_AI_SEC', 'TF', 'tf');
SELECT pg_temp.refused(format('INSERT INTO public.department (dept_code, default_name, layer_group) VALUES (%L, %L, %L)', c, 'x', 'tf'), '23514') FROM unnest(ARRAY['PUBLIC', 'ALL_EMP']) AS c;
SELECT pg_temp.refused('UPDATE public.department SET is_active = false WHERE dept_code = ''COMMON''', '23514');
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('relation_update', '{}'), ('dept_update', '{}'), ('review_revoke', '{}');
SELECT pg_temp.refused('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (''relation_delete'', ''{}'')', '42501');
RESET ROLE;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.refused('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (''relation_update'', ''{}'')', '42501');
RESET ROLE;

DO $contract$
DECLARE
    v_current UUID := (SELECT current_version_id FROM public.document WHERE doc_id = 'k-a');
BEGIN
    IF pg_temp.rows_on() <> 'k-ak-b:CALL_EMP,k-bk-a:CALL_EMP,k-ck-a:CALL_EMP' THEN RAISE EXCEPTION 'contract 20261231_05: start %', pg_temp.rows_on(); END IF;
    -- Taken down, its departments changed, back again: both rows of the pair stay on, with the new access.
    UPDATE public.document SET current_version_id = NULL WHERE doc_id = 'k-a';
    UPDATE public.document SET security_level = 'B', allowed_depts = ARRAY['FIN'] WHERE doc_id = 'k-a';
    UPDATE public.document SET current_version_id = v_current WHERE doc_id = 'k-a';
    IF pg_temp.rows_on() <> 'k-ak-b:BFIN,k-bk-a:CALL_EMP,k-ck-a:CALL_EMP' THEN RAISE EXCEPTION 'contract 20261231_05: reopened %', pg_temp.rows_on(); END IF;
    -- A relation read from the header goes off with its document, as before.
    UPDATE public.document SET current_version_id = NULL WHERE doc_id = 'k-c';
    IF pg_temp.rows_on() <> 'k-ak-b:BFIN,k-bk-a:CALL_EMP' THEN RAISE EXCEPTION 'contract 20261231_05: rule %', pg_temp.rows_on(); END IF;
    UPDATE public.document d SET current_version_id = v.version_id FROM public.document_version v WHERE v.doc_id = d.doc_id AND d.doc_id = 'k-c';
    UPDATE public.knowledge_assertion SET is_active = true WHERE subject_key = 'k-c';
    -- Grade A turns off both rows of the pair but not a header relation of another document, and lowering it turns nothing on.
    UPDATE public.document SET security_level = 'A' WHERE doc_id = 'k-a';
    IF pg_temp.rows_on() <> 'k-ck-a:CALL_EMP' THEN RAISE EXCEPTION 'contract 20261231_05: grade A %', pg_temp.rows_on(); END IF;
    UPDATE public.document SET security_level = 'C', allowed_depts = ARRAY['ALL_EMP'] WHERE doc_id = 'k-a';
    IF pg_temp.rows_on() <> 'k-ck-a:CALL_EMP' OR (SELECT allowed_depts FROM public.knowledge_assertion WHERE subject_key = 'k-a') <> ARRAY['ALL_EMP'] THEN
        RAISE EXCEPTION 'contract 20261231_05: lowered %', pg_temp.rows_on();
    END IF;
    -- A pair taken back leaves room for a new one.
    UPDATE public.knowledge_assertion SET status = 'revoked' WHERE subject_key = 'k-a';
    INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, source_type, status) VALUES ('conflictsWith', 'k-a', 'k-a', 'k-b', 'k-b', 'k-a', 'manual', 'approved');
    -- feature_permissions keeps edit_settings (all scope only) and view_uploads (including dept scopes).
    IF NOT public.fn_check_setting_feature_permissions('{"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["edit_settings", "view_uploads", "review_knowledge", "manage_departments"]}]}'::jsonb)
       OR NOT public.fn_check_setting_feature_permissions('{"rules": [{"who": {"roles": ["DEPT_ADMIN"]}, "scope": "own_dept", "actions": ["view_uploads", "review_knowledge"]}]}'::jsonb)
       OR NOT public.fn_check_setting_feature_permissions('{"rules": [{"who": {"roles": ["DEPT_ADMIN"]}, "scope": ["HR"], "actions": ["view_uploads"]}]}'::jsonb)
       OR public.fn_check_setting_feature_permissions('{"rules": [{"who": {"roles": ["DEPT_ADMIN"]}, "scope": "own_dept", "actions": ["edit_settings"]}]}'::jsonb) THEN
        RAISE EXCEPTION 'contract 20261231_05: feature_permissions check mismatch';
    END IF;
END;
$contract$;
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_05: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 4. Applied twice, and after the undo, everything is as before; the undo leaves the bodies and rights of the increments before it.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$undo_file" "$mig_file" "$mig_file"
    printf 'RESET search_path;\n%s\nROLLBACK;\n' "$catalog"
} | psql_fixture 2>/dev/null)
test "$after" = "$before"
body() { awk -v name="$2" '$0 ~ "^CREATE OR REPLACE FUNCTION public." name "\\(" {on = 1} on {print} on && /^\$[a-z]*\$;$/ {exit}' "infra/database/migrations/v2.1/$1"; }
undone=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
    cat "$undo_file"
    printf "SELECT count(*) FROM pg_proc WHERE proname = 'fn_check_setting_document_conflicts';\nSELECT has_any_column_privilege('rag_app', 'public.knowledge_assertion', 'UPDATE') OR has_any_column_privilege('rag_app', 'public.ontology_relation_type', 'INSERT, UPDATE') OR has_any_column_privilege('rag_app', 'public.department', 'INSERT');\n"
    printf "RESET ROLE;\nCREATE TEMP TABLE undone ON COMMIT DROP AS SELECT proname, prosrc FROM pg_proc WHERE proname IN ('fn_sync_doc_acl_to_semantics', 'v21_guard_audit_action', 'fn_check_setting_feature_permissions', 'fn_check_setting_answer_texts', 'fn_check_setting_ontology_policy');\nSET LOCAL ROLE rag_db_migrator;\n"
    body 20261230_02_llm_term_access.sql fn_sync_doc_acl_to_semantics
    body 20261229_01_offboarding_purge.sql v21_guard_audit_action
    body 20261227_07_feature_permissions.sql fn_check_setting_feature_permissions
    body 20261227_08_answer_rules.sql fn_check_setting_answer_texts
    body 20261227_05_account_roles.sql fn_check_setting_ontology_policy
    printf 'RESET ROLE;\nSELECT count(*) FROM undone u JOIN pg_proc p USING (proname) WHERE p.prosrc = u.prosrc;\nROLLBACK;\n'
} | psql_fixture 2>/dev/null)
test "$undone" = "0
f
5"

# 5. The undo stops while a stored setting uses a new item.
for stored in "'feature_permissions', '{\"rules\": [{\"who\": {\"roles\": [\"ADMIN\"]}, \"scope\": \"all\", \"actions\": [\"manage_departments\"]}]}'" \
              "'answer_texts', '{\"conflict_ask_owner\": \"{dept_names}\"}'" "'ontology_policy', '{\"recommend_documents_max\": 5}'" \
              "'ontology_policy', '{\"recommend_overlap_min\": 0.5}'"; do
    if output=$({
        printf "BEGIN;\nINSERT INTO public.system_setting (setting_key, setting_value) VALUES (%s) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;\nSET LOCAL ROLE rag_db_migrator;\n" "$stored"
        cat "$undo_file"
        printf 'ROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261231_05: the undo ran with stored $stored"
        exit 1
    fi
    grep -F 'uses an item of 20261231_05' <<<"$output"
done

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_05 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_05 pairs of conflicting rules, relation types and departments: rights by column, one pair at a time, grade A closes both rows, taking down keeps them, undo restores the bodies before\n'
