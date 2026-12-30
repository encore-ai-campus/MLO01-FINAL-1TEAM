#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_06_doc_align.sql"
data_file="infra/database/proposals/v2.4/doc-align.data.sql"
rollback_file="infra/database/proposals/v2.4/upload-formats-review.rollback.sql"
# SHA-256 of the v21_guard_audit_action() body in $mig_file, and of the one before it (20261226_04), which the undo brings back.
new_digest=3fe0db8f045b1d739740c7727cddf05bb70403af5598cde03cd31155482a27d6
old_digest=530646f00a9f9f57ed7176996b25412e075d735fa03439948b764c179fee0e65
digest="SELECT encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') FROM pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef;"
state() {
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure, 'public.fn_check_setting_upload_review_permissions(jsonb)'::regprocedure) ORDER BY 1"
    psql_fixture -c "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname IN ('chk_system_setting_upload_formats', 'chk_pipeline_job_accepted_basis') ORDER BY conname"
    psql_fixture -c "SELECT attname, attnum, format_type(atttypid, atttypmod), attnotnull, attacl FROM pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attnum > 0 ORDER BY attnum"
    psql_fixture -c "SELECT relname, relowner::regrole, relacl FROM pg_class WHERE oid IN ('public.ontology_concept'::regclass, 'public.knowledge_assertion'::regclass, 'public.review_task'::regclass, 'public.pipeline_job'::regclass) ORDER BY 1"
    psql_fixture -c "SELECT task_id, task_type, target_id, target_dept_owner, reason, status FROM public.review_task ORDER BY task_id"
    psql_fixture -c "SELECT doc_id, is_admin_review_needed, review_reason, updated_at FROM public.document ORDER BY 1"
    psql_fixture -c "SELECT assertion_id, subject_name, object_name FROM public.knowledge_assertion ORDER BY 1"
}

# 1. Owners and grants: both functions stay with the migration role; rag_pipeline reads and adds terms but changes none.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_check_setting_document_review_cycle(jsonb)'::regprocedure) AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef")" = 2
test "$(psql_fixture -c "SELECT has_function_privilege('rag_app', 'public.fn_check_setting_document_review_cycle(jsonb)', 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', 'public.fn_check_setting_document_review_cycle(jsonb)', 'EXECUTE')")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_pipeline', 'public.ontology_concept', 'SELECT') AND has_table_privilege('rag_pipeline', 'public.ontology_concept', 'INSERT') AND NOT has_any_column_privilege('rag_pipeline', 'public.ontology_concept', 'UPDATE')")" = t
test "$(psql_fixture -c "SELECT has_column_privilege('rag_app', 'public.ontology_concept', 'canonical_term', 'UPDATE') AND has_column_privilege('rag_pipeline', 'public.law_chunk', 'tsv', 'UPDATE')")" = t
#    The two columns of what the intake saw: rag_pipeline writes and reads them through its table grant and never changes them.
test "$(psql_fixture -c "SELECT string_agg(attname || ':' || format_type(atttypid, atttypmod) || ':' || attnotnull, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.pipeline_job'::regclass AND attname IN ('accepted_role', 'accepted_doc_type') AND attacl IS NULL")" = 'accepted_doc_type:character varying(32):false,accepted_role:character varying(32):false'
test "$(psql_fixture -c "SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.pipeline_job'::regclass AND conname = 'chk_pipeline_job_accepted_basis'")" = t
test "$(psql_fixture -c "SELECT bool_and(has_column_privilege('rag_pipeline', 'public.pipeline_job', c, 'SELECT') AND has_column_privilege('rag_pipeline', 'public.pipeline_job', c, 'INSERT') AND NOT has_column_privilege('rag_pipeline', 'public.pipeline_job', c, 'UPDATE') AND NOT has_column_privilege('rag_app', 'public.pipeline_job', c, 'SELECT, UPDATE')) FROM unnest(ARRAY['accepted_role', 'accepted_doc_type']) AS t(c)")" = t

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
SELECT pg_temp.expect('rag_pipeline', format('INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key, accepted_role, accepted_doc_type) VALUES (%L, ''pending'', ''AL-JOB'', %L, %L)', job, role, kind), want) FROM (VALUES
    ('ingest', NULL, NULL, ''), ('ingest', 'dept_manager', NULL, ''), ('ingest', 'company_admin', 'official_policy', ''), ('ingest', 'site_lead2', 'standard_template', ''), ('ingest', 'admin', 'ojt_guide', ''), ('ingest', 'admin', 'benchmark_reference', ''),
    ('ingest', NULL, 'ojt_guide', '23514'), ('ingest', 'ADMIN', NULL, '23514'), ('ingest', 'system', NULL, '23514'), ('ingest', '', NULL, '23514'), ('ingest', 'a', NULL, '23514'), ('ingest', 'has space', NULL, '23514'), ('ingest', 'admin', 'law', '23514'), ('ingest', 'admin', '', '23514'),
    ('delete', 'admin', NULL, '23514'), ('delete', NULL, NULL, '')) AS c(job, role, kind, want);
SELECT pg_temp.expect('rag_pipeline', 'UPDATE public.pipeline_job SET ' || c || ' = NULL', '42501') FROM unnest(ARRAY['accepted_role', 'accepted_doc_type']) AS t(c);
SELECT pg_temp.expect('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''document_review_cycle'', %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value',
    '{"default_months": 6, "expiry_notice_days": 30, "rules": [{"doc_types": ["official_policy"], "chapters": ["ch01"], "months": 12}]}'::jsonb || change), want) FROM (VALUES
    ('{}'::jsonb, ''), ('{"doc_types": ["official_policy", "ojt_guide"]}', ''), ('{"doc_types": ["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]}', ''),
    ('{"doc_types": []}', '23514'), ('{"doc_types": null}', '23514'), ('{"doc_types": "ojt_guide"}', '23514'), ('{"doc_types": ["law"]}', '23514'), ('{"doc_types": ["ojt_guide", "ojt_guide"]}', '23514'), ('{"include_packs": true}', ''), ('{"include_packs": false}', ''), ('{"include_packs": null}', '23514'), ('{"include_packs": "true"}', '23514'), ('{"include_packs": 1}', '23514'), ('{"typo": 1}', '23514'), ('{"rules": null}', '23514')) AS c(change, want);
SELECT pg_temp.expect('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''upload_formats'', %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value',
    '{"allowed": ["md", "pdf"], "max_pages": 300, "timeout_seconds": 60}'::jsonb || change), want) FROM (VALUES
    ('{}'::jsonb, ''), ('{"allowed": ["md"]}', ''), ('{"review": []}', '23514'), ('{"review": ["pdf"]}', '23514'), ('{"allowed": ["pdf"]}', '23514'),
    ('{"allowed": ["md", "hwp"]}', '23514'), ('{"max_pages": 601}', '23514'), ('{"timeout_seconds": 4}', '23514')) AS c(change, want);
SELECT pg_temp.expect('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''upload_review_permissions'', %L) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value',
    jsonb_build_object('rules', rules, 'deny', jsonb_build_array('{"who": {"roles": ["COMPANY_ADMIN"]}, "actions": ["publish_new", "publish_version"], "when": "uploaded_by_me"}'::jsonb || ban), 'block_overwrite_pending_review', true)), want) FROM (VALUES
    ('[]'::jsonb, '{}'::jsonb, ''), ('[]', '{"actions": ["publish_new", "approve"]}', ''), ('[]', '{"who": {"roles": ["DEPT_MANAGER", "COMPANY_ADMIN"], "depts": ["FIN"]}}', ''), ('[]', '{"who": {"roles": ["ADMIN"]}}', ''),
    ('[]', '{"who": {"roles": ["COMPANY_ADMIN", "COMPANY_ADMIN"]}}', '23514'), ('[]', '{"who": {"roles": ["COMPANY_ADMIN", "SYSTEM"]}}', '23514'), ('[]', '{"who": {"roles": []}}', '23514'), ('[]', '{"who": {"roles": "COMPANY_ADMIN"}}', '23514'), ('[]', '{"who": {}}', '23514'),
    ('[]', '{"who": "COMPANY_ADMIN"}', '23514'), ('[]', '{"who": {"roles": ["COMPANY_ADMIN"], "depts": []}}', '23514'), ('[]', '{"actions": ["upload_new"]}', '23514'), ('[]', '{"when": "always"}', '23514'),
    ('[{"who": {"roles": ["COMPANY_ADMIN"]}, "scope": "all", "actions": ["upload_new"]}]', '{}', '23514')) AS c(rules, ban, want);
SELECT pg_temp.expect('rag_app', 'INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''document_permissions'', ''{"rules": [{"who": {"roles": ["COMPANY_ADMIN"]}, "scope": "all", "actions": ["browse"]}]}'')', '23514');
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

# 7. upload_formats as the release before stored it, with the review list: the migration stops, names the key and leaves the row and
#    the old check as they were. After the row is deleted it applies. The undo then gives a row of the new shape the review list the
#    older release needs, every accepted format but md, under the old check, and leaves a row that already has one alone. It brings back the audit guard that release starts on.
review_row='{"allowed": ["md", "pdf", "docx"], "review": ["pdf"], "max_pages": 7, "timeout_seconds": 60}'
undo() { sed -e '/^BEGIN;$/d' -e '/^COMMIT;$/d' "$rollback_file"; }  # its statements inside the transaction of this test
test "$(grep -cxE 'BEGIN;|COMMIT;' "$rollback_file")" = 2
as_before() {  # the state of 20261227_05, reached with the undo
    undo
    printf "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '%s') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;\n" "$review_row"
}
stored="SELECT setting_value::text FROM public.system_setting WHERE setting_key = 'upload_formats';"
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'; as_before; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_06: a stored review list did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: upload_formats.' <<<"$output"
output=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
    as_before
    printf 'SAVEPOINT deploy;\n\\set ON_ERROR_STOP off\n'
    cat "$mig_file"
    printf '\nROLLBACK TO deploy;\n\\set ON_ERROR_STOP on\n%s\n' "$stored"
    printf "DELETE FROM public.system_setting WHERE setting_key = 'upload_formats';\n"
    cat "$mig_file" "$mig_file"
    printf "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '%s'::jsonb - 'review');\n" "$review_row"
    printf '%s\n' "$digest"
    undo
    printf '%s\n' "$stored"
    undo
    printf '%s\n%s\nROLLBACK;\n' "$stored" "$digest"
} | psql_fixture 2>/dev/null)
undone='{"review": ["pdf", "docx"], "allowed": ["md", "pdf", "docx"], "max_pages": 7, "timeout_seconds": 60}'
test "$output" = "$(psql_fixture -c "SELECT '$review_row'::jsonb::text")"$'\n'"$new_digest"$'\n'"$undone"$'\n'"$undone"$'\n'"$old_digest"
test "$(state)" = "$before"
#    A ban the older release cannot read stops the undo, which names the setting and changes no row. An ordinary ban does not stop it.
both="SELECT string_agg(setting_key || ' ' || version || ' ' || setting_value, E'\n' ORDER BY setting_key) FROM public.system_setting WHERE setting_key IN ('upload_formats', 'upload_review_permissions');"
undo_with() {  # the bans of the stored rules; prints both rows before and after the undo
    {
        printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
        printf "DELETE FROM public.system_setting WHERE setting_key IN ('upload_formats', 'upload_review_permissions');\n"
        printf "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '%s'::jsonb - 'review'), ('upload_review_permissions', '{\"rules\": [], \"block_overwrite_pending_review\": true, \"deny\": [%s]}');\n" "$review_row" "$1"
        printf '%s\nSAVEPOINT undo;\n\\set ON_ERROR_STOP off\n' "$both"
        undo
        printf '\n\\if :ERROR\nROLLBACK TO undo;\n\\endif\n%s\nROLLBACK;\n' "$both"
    } | psql_fixture 2>&1
}
ban() { printf '{"who": {"roles": ["%s"]}, "actions": ["%s"], "when": "uploaded_by_me"}' "$1" "$2"; }
for bans in "$(ban COMPANY_ADMIN approve)" "$(ban ADMIN publish_new)" "$(ban EMPLOYEE approve), $(ban DEPT_MANAGER publish_version)"; do
    output=$(undo_with "$bans")
    grep -F 'The stored upload_review_permissions has a ban that names COMPANY_ADMIN, publish_new or publish_version' <<<"$output"
    rows=$(grep -E '^upload_(formats|review_permissions) ' <<<"$output")
    test "$(wc -l <<<"$rows" | tr -d ' ')" = 4
    test "$(head -2 <<<"$rows")" = "$(tail -2 <<<"$rows")"
done
output=$(undo_with "$(ban ADMIN approve)")
if grep -F ERROR <<<"$output"; then echo 'contract 20261227_06: an ordinary ban stopped the undo'; exit 1; fi
grep -F 'upload_formats 2 {"review": ["pdf", "docx"]' <<<"$output"
test "$(state)" = "$before"

# 8. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_06 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_06 review cycle types and packs, audit guard, term update revoked, existing rows kept, names, open tasks and flags by the separate file, upload_formats without review, a stored review list stops it, undo, a ban the older release cannot read stops the undo, bans that turn the review on and name the company administrator, role and kind an upload was accepted with, owner gate, idempotent\n'
