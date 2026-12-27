#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_06_doc_align.sql"
data_file="infra/database/proposals/v2.4/doc-align.data.sql"
state() {
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure) ORDER BY 1"
    psql_fixture -c "SELECT relname, relowner::regrole, relacl FROM pg_class WHERE oid IN ('public.ontology_concept'::regclass, 'public.knowledge_assertion'::regclass, 'public.review_task'::regclass) ORDER BY 1"
    psql_fixture -c "SELECT task_id, task_type, target_id, target_dept_owner, reason, status FROM public.review_task ORDER BY task_id"
    psql_fixture -c "SELECT doc_id, is_admin_review_needed, review_reason, updated_at FROM public.document ORDER BY 1"
    psql_fixture -c "SELECT assertion_id, subject_name, object_name FROM public.knowledge_assertion ORDER BY 1"
}

# 1. Owners and grants: both functions stay with the migration role; rag_pipeline reads and adds terms but changes none.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure) AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef")" = 2
test "$(psql_fixture -c "SELECT has_function_privilege('rag_app', 'public.fn_check_setting_document_review_cycle(jsonb)', 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', 'public.fn_check_setting_document_review_cycle(jsonb)', 'EXECUTE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline', 'public.ontology_concept', 'SELECT') AND has_table_privilege('rag_pipeline', 'public.ontology_concept', 'INSERT') AND NOT has_any_column_privilege('rag_pipeline', 'public.ontology_concept', 'UPDATE')")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_app', 'public.ontology_concept', 'canonical_term', 'UPDATE') AND has_column_privilege('rag_pipeline', 'public.law_chunk', 'tsv', 'UPDATE')")" = t

# 2. Behavior inside a rolled-back transaction: the audit guard and the values of the review cycle.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_role text, p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE format('SET LOCAL ROLE %I', p_role);
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_06 % "%" : expected [%], got [%]', p_role, p_sql, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.expect(role, format('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (%L, ''{}'')', action), want) FROM (VALUES
    ('rag_app', 'builder_publish', '42501'), ('rag_app', 'doc_upload', '42501'), ('rag_app', 'doc_view', ''), ('rag_app', 'pack_switch', ''), ('rag_app', 'golden_export', ''),
    ('rag_pipeline', 'builder_publish', ''), ('rag_pipeline', 'doc_upload', ''), ('rag_pipeline', 'acl_denied', ''), ('rag_pipeline', 'doc_expire', ''), ('rag_pipeline', 'doc_view', '42501')) AS c(role, action, want);
SELECT pg_temp.expect('rag_pipeline', 'UPDATE public.ontology_concept SET is_active = is_active', '42501');
SELECT pg_temp.expect('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''document_review_cycle'', %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value',
    '{"default_months": 6, "expiry_notice_days": 30, "rules": [{"doc_types": ["official_policy"], "chapters": ["ch01"], "months": 12}]}'::jsonb || change), want) FROM (VALUES
    ('{}'::jsonb, ''), ('{"doc_types": ["official_policy", "ojt_guide"]}', ''), ('{"doc_types": ["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]}', ''),
    ('{"doc_types": []}', '23514'), ('{"doc_types": null}', '23514'), ('{"doc_types": "ojt_guide"}', '23514'), ('{"doc_types": ["law"]}', '23514'), ('{"doc_types": ["ojt_guide", "ojt_guide"]}', '23514'), ('{"include_packs": true}', ''), ('{"include_packs": false}', ''), ('{"include_packs": null}', '23514'), ('{"include_packs": "true"}', '23514'), ('{"include_packs": 1}', '23514'), ('{"typo": 1}', '23514'), ('{"rules": null}', '23514')) AS c(change, want);
ROLLBACK;
SQL

# 3. Rows left by older releases. The migration alone changes none of them: the release tool would refuse it. With the separate file names become numbers, waiting versions and an old quarterly flag get one open task each, and nothing else changes.
#    Flags follow the open tasks of waiting versions: AL-NONE had lost its flag, AL-DONE had kept one, and the task left on the rejected version of AL-KEEP does not count.
#    Run twice in the same transaction: the second run adds nothing.
rows="SELECT md5(string_agg(line, ' ' ORDER BY line)) FROM (SELECT t::text AS line FROM public.review_task t UNION ALL SELECT d::text FROM public.document d UNION ALL SELECT k::text FROM public.knowledge_assertion k) AS r;"
got=$({
    cat <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts, updated_at, is_admin_review_needed, review_reason) VALUES
    ('AL-HEAD', 't', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'], '2026-01-01', true, 'quarterly_overdue'), ('AL-DOC', 't', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'], '2026-01-01', true, 'sensitive_dept'),
    ('AL-NONE', 't', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'], '2026-01-01', false, NULL), ('AL-DONE', 't', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'], '2026-01-01', true, 'quarterly_overdue'),
    ('AL-KEEP', 't', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'], '2026-01-01', false, NULL);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status) VALUES
    ('00000000-0000-4000-8000-0000000006a1', 'AL-HEAD', 'v1.0', E'---\ndoc_id: AL-HEAD\nreview_reason: low_confidence\n---\nx', 'h1', 'pending_review'),
    ('00000000-0000-4000-8000-0000000006a2', 'AL-DOC', 'v1.0', 'x', 'h2', 'pending_review'), ('00000000-0000-4000-8000-0000000006a3', 'AL-NONE', 'v1.0', 'x', 'h3', 'pending_review'),
    ('00000000-0000-4000-8000-0000000006a4', 'AL-NONE', 'v0.9', 'x', 'h4', 'rejected'),
    ('00000000-0000-4000-8000-0000000006a5', 'AL-KEEP', 'v1.0', 'x', 'h5', 'rejected');
INSERT INTO public.review_task (task_type, target_type, target_id, status) VALUES ('quarterly_overdue', 'document', 'AL-DONE', 'approved'),
    ('doc_classify', 'document_version', '00000000-0000-4000-8000-0000000006a5', 'pending');
INSERT INTO public.ontology_relation_type (relation_type, description) VALUES ('AL_PRECEDES', 't');
INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, source_doc_id, source_type, status) VALUES
    ('AL_PRECEDES', 'AL-NONE', 'a title', 'AL-A', 'marker_title_4b8e', 'AL-NONE', 'rule', 'approved'), ('AL_PRECEDES', 'AL-NONE', 'kept', 'AL-B', 'kept', 'AL-NONE', 'manual', 'approved');
SET LOCAL ROLE rag_db_migrator;
SQL
    printf 'SELECT %s || (%s);\n' "'kept '" "${rows%;}"
    cat "$mig_file"
    printf 'SELECT %s || (%s);\n' "'kept '" "${rows%;}"
    cat "$data_file" "$data_file"
    cat <<'SQL'
RESET ROLE;
SELECT 'task ' || concat_ws(' ', target_id, task_type, target_dept_owner, reason, status) FROM public.review_task WHERE target_id LIKE 'AL-%' OR target_id LIKE '00000000-0000-4000-8000-0000000006a%' ORDER BY target_id;
SELECT 'flag ' || concat_ws(' ', doc_id, is_admin_review_needed, review_reason, CASE WHEN updated_at = '2026-01-01' THEN 'untouched' END) FROM public.document WHERE doc_id LIKE 'AL-%' ORDER BY doc_id;
SELECT 'edge ' || concat_ws(' ', subject_name, object_name) FROM public.knowledge_assertion WHERE source_doc_id = 'AL-NONE' ORDER BY source_type;
ROLLBACK;
SQL
} | psql_fixture | grep -E '^(kept|task|flag|edge) ')
test "$(grep -c '^kept ' <<<"$got") $(grep '^kept ' <<<"$got" | sort -u | wc -l | tr -d ' ')" = '2 1'
test "$(grep -v '^kept ' <<<"$got")" = 'task 00000000-0000-4000-8000-0000000006a1 doc_classify HR low_confidence pending
task 00000000-0000-4000-8000-0000000006a2 doc_classify HR sensitive_dept pending
task 00000000-0000-4000-8000-0000000006a3 doc_classify HR manual_review pending
task 00000000-0000-4000-8000-0000000006a5 doc_classify pending
task AL-DONE quarterly_overdue approved
task AL-HEAD quarterly_overdue HR pending
flag AL-DOC t sensitive_dept untouched
flag AL-DONE f
flag AL-HEAD t low_confidence
flag AL-KEEP f untouched
flag AL-NONE t manual_review
edge kept kept
edge AL-NONE AL-A'

# 4. A role that does not own the objects is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_06: a non-owner applied the migration'
    exit 1
fi
grep -F 'The migration role must own the audit guard' <<<"$output"

# 5. UPDATE that reaches rag_pipeline by another way stops the migration.
if output=$({
    printf '%s\n' 'BEGIN;' 'GRANT UPDATE (is_active) ON public.ontology_concept TO PUBLIC;' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_06: a remaining UPDATE on ontology_concept did not stop the migration'
    exit 1
fi
grep -F 'rag_pipeline still has UPDATE on public.ontology_concept' <<<"$output"

# 6. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(state)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(state)" = "$before"

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_06 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_06 review cycle types and packs, audit guard, term update revoked, existing rows kept, names, open tasks and flags by the separate file, owner gate, idempotent\n'
