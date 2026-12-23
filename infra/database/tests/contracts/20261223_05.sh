#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261223_05_stored_value_checks.sql"
names="'chk_document_allowed_depts_items','chk_ontology_concept_synonyms_items','chk_ontology_concept_related_doc_ids_items','chk_ontology_concept_allowed_depts_items','chk_review_task_payload_object','chk_knowledge_assertion_condition_object','chk_pipeline_job_reservation_warnings_items','chk_pipeline_job_restore_payload_object','chk_document_intake_warnings_items','chk_pipeline_checkpoint_metadata_object'"
tables="'public.document'::regclass, 'public.ontology_concept'::regclass, 'public.knowledge_assertion'::regclass, 'public.review_task'::regclass, 'public.pipeline_job'::regclass, 'public.document_intake'::regclass, 'public.pipeline_checkpoint'::regclass"

# 1. Ten validated CHECK constraints, one per column.
test "$(psql_fixture -c "SELECT string_agg(conrelid::regclass::text || ':' || conname, ',' ORDER BY conname) FROM pg_constraint WHERE contype = 'c' AND convalidated AND conname IN ($names)")" = \
    'document:chk_document_allowed_depts_items,document_intake:chk_document_intake_warnings_items,knowledge_assertion:chk_knowledge_assertion_condition_object,ontology_concept:chk_ontology_concept_allowed_depts_items,ontology_concept:chk_ontology_concept_related_doc_ids_items,ontology_concept:chk_ontology_concept_synonyms_items,pipeline_checkpoint:chk_pipeline_checkpoint_metadata_object,pipeline_job:chk_pipeline_job_reservation_warnings_items,pipeline_job:chk_pipeline_job_restore_payload_object,review_task:chk_review_task_payload_object'

# 2. Behavior as rag_app and rag_pipeline inside a rolled-back transaction: flat lists without NULL (empty included) and
#    JSON objects (empty included) pass; a NULL element, a multi-dimensional array or a non-object payload is a check
#    violation of the column's own constraint. pg_temp.attempt returns '' or "SQLSTATE constraint".
#    Each column within the real grants of the role that writes it.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.ontology_concept (concept_id, canonical_term, description, dept_owner, security_level, allowed_depts)
VALUES ('CON-CHK-BASE', '검사기준', '설명', NULL, 'B', '{X}');
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
VALUES ('DOC-CHK-BASE', '검사문서', 'official_policy', 'FIN', 'B', '{FIN}');
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash)
VALUES ('00000000-0000-4000-8000-0000000c0e01', 'DOC-CHK-BASE', 'v1', '검사', 'chk-hash');
INSERT INTO public.review_task (task_type, target_type, target_id) VALUES ('ontology_candidate', 'concept', 'chk-base');
INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key, reservation_intake_id, reservation_uploaded_by,
                                 reservation_source_type, reservation_warnings, reservation_requires_review)
VALUES ('ingest', 'reserved', 'chk-res-base', gen_random_uuid(), gen_random_uuid(), 'official_policy', '{}', false);
INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('chk-base', '{}');
CREATE FUNCTION pg_temp.attempt(p_role text, p_sql text) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE
    v_constraint text;
BEGIN
    BEGIN
        EXECUTE format('SET LOCAL ROLE %I', p_role);
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN
        RETURN '';
    WHEN OTHERS THEN
        GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
        RETURN SQLSTATE || ' ' || v_constraint;
    END;
END;
$f$;
CREATE FUNCTION pg_temp.expect(p_role text, p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := pg_temp.attempt(p_role, p_sql);
BEGIN
    IF v_got IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261223_05 % [%]: expected [%], got [%]', p_role, p_sql, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.concept(p_synonyms text, p_related text, p_allowed text) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.ontology_concept (concept_id, canonical_term, description, dept_owner, security_level,'
                  ' synonyms, related_doc_ids, allowed_depts) VALUES (''CON-CHK-NEW'', ''검사용어'', ''설명'', NULL, ''B'', %s, %s, %s)',
                  p_synonyms, p_related, p_allowed)
$f$;
SELECT pg_temp.expect(r, s, w) FROM unnest(ARRAY['rag_app', 'rag_pipeline']) AS r CROSS JOIN (VALUES
    (pg_temp.concept('''{}''', '''{}''', '''{X}'''), ''),
    (pg_temp.concept('''{지결,지결서}''', '''{DOC-1}''', '''{X,Y}'''), ''),
    (pg_temp.concept('ARRAY[''지결'', NULL]', '''{}''', '''{X}'''), '23514 chk_ontology_concept_synonyms_items'),
    (pg_temp.concept('''{{지결,지결서}}''', '''{}''', '''{X}'''), '23514 chk_ontology_concept_synonyms_items'),
    (pg_temp.concept('''{}''', 'ARRAY[NULL]::text[]', '''{X}'''), '23514 chk_ontology_concept_related_doc_ids_items'),
    (pg_temp.concept('''{}''', '''{{DOC-1},{DOC-2}}''', '''{X}'''), '23514 chk_ontology_concept_related_doc_ids_items'),
    (pg_temp.concept('''{}''', '''{}''', 'ARRAY[''X'', NULL]'), '23514 chk_ontology_concept_allowed_depts_items'),
    (pg_temp.concept('''{}''', '''{}''', '''{{X}}'''), '23514 chk_ontology_concept_allowed_depts_items'),
    ('UPDATE public.ontology_concept SET synonyms = ''{}'', related_doc_ids = ''{}'', allowed_depts = ''{Y}'' WHERE concept_id = ''CON-CHK-BASE''', ''),
    ('UPDATE public.ontology_concept SET synonyms = ARRAY[NULL]::text[] WHERE concept_id = ''CON-CHK-BASE''',
     '23514 chk_ontology_concept_synonyms_items'),
    ('UPDATE public.ontology_concept SET related_doc_ids = ''{{a}}'' WHERE concept_id = ''CON-CHK-BASE''',
     '23514 chk_ontology_concept_related_doc_ids_items'),
    ('UPDATE public.ontology_concept SET allowed_depts = ARRAY[''Y'', NULL] WHERE concept_id = ''CON-CHK-BASE''',
     '23514 chk_ontology_concept_allowed_depts_items'),
    ('INSERT INTO public.review_task (task_type, target_type, target_id) VALUES (''dict_candidate'', ''concept'', ''chk-1'')', ''),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''dict_candidate'', ''concept'', ''chk-1'', ''{}'')', ''),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''dict_candidate'', ''concept'', ''chk-1'', ''{"op": "create", "values": {}}'')', ''),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''doc_classify'', ''document'', ''chk-1'', ''[]'')',
     '23514 chk_review_task_payload_object'),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''dict_candidate'', ''concept'', ''chk-1'', ''"x"'')',
     '23514 chk_review_task_payload_object'),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''dict_candidate'', ''concept'', ''chk-1'', ''null'')',
     '23514 chk_review_task_payload_object'),
    ('INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES (''dict_candidate'', ''concept'', ''chk-1'', ''1'')',
     '23514 chk_review_task_payload_object')
) AS c(s, w);
-- rag_app may not update payload_json at all; rag_pipeline may and gets the same check.
SELECT pg_temp.expect('rag_pipeline', 'UPDATE public.review_task SET payload_json = ''{}'' WHERE target_id = ''chk-base''', '');
SELECT pg_temp.expect('rag_pipeline', 'UPDATE public.review_task SET payload_json = ''[1]'' WHERE target_id = ''chk-base''',
                      '23514 chk_review_task_payload_object');
CREATE FUNCTION pg_temp.document(p_level text, p_allowed text) RETURNS text LANGUAGE sql AS $f$
    SELECT format('INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)'
                  ' VALUES (''DOC-CHK-NEW'', ''검사문서'', ''official_policy'', ''FIN'', %L, %s)', p_level, p_allowed)
$f$;
SELECT pg_temp.expect('rag_pipeline', s, w) FROM (VALUES
    (pg_temp.document('C', '''{ALL_EMP}'''), ''),
    (pg_temp.document('B', '''{FIN}'''), ''),
    (pg_temp.document('B', '''{FIN,HR}'''), ''),
    (pg_temp.document('B', 'ARRAY[''FIN'', NULL]'), '23514 chk_document_allowed_depts_items'),
    (pg_temp.document('B', 'ARRAY[NULL]::text[]'), '23514 chk_document_allowed_depts_items'),
    (pg_temp.document('B', '''{{FIN},{HR}}'''), '23514 chk_document_allowed_depts_items')
) AS c(s, w);
SELECT pg_temp.expect('rag_app', format('UPDATE public.document SET security_level = %L, allowed_depts = %s WHERE doc_id = ''DOC-CHK-BASE''', l, a), w)
FROM (VALUES
    ('C', '''{ALL_EMP}''', ''),
    ('B', '''{HR}''', ''),
    ('B', '''{HR,FIN}''', ''),
    ('B', 'ARRAY[''HR'', NULL]', '23514 chk_document_allowed_depts_items'),
    ('B', 'ARRAY[NULL]::text[]', '23514 chk_document_allowed_depts_items'),
    ('B', '''{{HR}}''', '23514 chk_document_allowed_depts_items')
) AS c(l, a, w);
-- Pipeline lists: rag_pipeline inserts receipts and reserved jobs; a job outside a reservation keeps NULL warnings.
SELECT pg_temp.expect('rag_pipeline', s, w) FROM (VALUES
    ('INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)'
     ' VALUES (''chk-1'', ''official_policy'', ''x'', ''x'', ''{}'')', ''),
    ('INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)'
     ' VALUES (''chk-1'', ''official_policy'', ''x'', ''x'', ''{WARN:A,WARN:B}'')', ''),
    ('INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)'
     ' VALUES (''chk-1'', ''official_policy'', ''x'', ''x'', ARRAY[''WARN:A'', NULL])', '23514 chk_document_intake_warnings_items'),
    ('INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)'
     ' VALUES (''chk-1'', ''official_policy'', ''x'', ''x'', ARRAY[NULL]::text[])', '23514 chk_document_intake_warnings_items'),
    ('INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings)'
     ' VALUES (''chk-1'', ''official_policy'', ''x'', ''x'', ''{{WARN:A},{WARN:B}}'')', '23514 chk_document_intake_warnings_items'),
    ('INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key) VALUES (''ingest'', ''pending'', ''chk-null'')', ''),
    ('UPDATE public.pipeline_job SET reservation_warnings = ''{WARN:A}'' WHERE doc_lineage_key = ''chk-res-base''', ''),
    ('UPDATE public.pipeline_job SET reservation_warnings = ARRAY[''WARN:A'', NULL] WHERE doc_lineage_key = ''chk-res-base''',
     '23514 chk_pipeline_job_reservation_warnings_items'),
    ('UPDATE public.pipeline_job SET reservation_warnings = ''{{WARN:A}}'' WHERE doc_lineage_key = ''chk-res-base''',
     '23514 chk_pipeline_job_reservation_warnings_items')
) AS c(s, w);
-- JSON objects: rag_app inserts restore jobs, rag_pipeline writes pack checkpoints, both roles insert assertions.
SELECT pg_temp.expect('rag_app', format('INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key, doc_id,'
                      ' target_version_id, restore_payload) VALUES (''restore'', ''pending'', ''DOC-CHK-BASE'', ''DOC-CHK-BASE'','
                      ' ''00000000-0000-4000-8000-0000000c0e01'', %L)', p), w)
FROM (VALUES ('{"kind": "rollback"}', ''), ('[]', '23514 chk_pipeline_job_restore_payload_object'),
             ('"x"', '23514 chk_pipeline_job_restore_payload_object'), ('null', '23514 chk_pipeline_job_restore_payload_object')
) AS c(p, w);
SELECT pg_temp.expect('rag_pipeline', s, w) FROM (VALUES
    ('INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES (''chk-1'', ''{"status": "installing"}'')', ''),
    ('INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES (''chk-1'', ''[]'')',
     '23514 chk_pipeline_checkpoint_metadata_object'),
    ('UPDATE public.pipeline_checkpoint SET metadata_json = ''{"status": "complete"}'' WHERE pipeline_name = ''chk-base''', ''),
    ('UPDATE public.pipeline_checkpoint SET metadata_json = ''null'' WHERE pipeline_name = ''chk-base''',
     '23514 chk_pipeline_checkpoint_metadata_object')
) AS c(s, w);
SELECT pg_temp.expect(r, format('INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key,'
                      ' object_name, condition_json, source_doc_id) VALUES (''conflictsWith'', ''DOC-CHK-BASE'', ''s'', ''DOC-CHK-2'','
                      ' ''o'', %L, ''DOC-CHK-BASE'')', p), w)
FROM unnest(ARRAY['rag_app', 'rag_pipeline']) AS r CROSS JOIN (VALUES
    ('{}', ''), ('{"clause_pair": "제1조 vs 제2조", "priority_rule": "세칙 우선"}', ''),
    ('{"clause_pair": "제1조 vs 제2조"}', ''), ('{"priority_rule": "세칙 우선"}', ''),
    ('[]', '23514 chk_knowledge_assertion_condition_object'), ('null', '23514 chk_knowledge_assertion_condition_object'),
    ('{"clause_pair": 1}', '23514 chk_knowledge_assertion_condition_object'),
    ('{"priority_rule": null}', '23514 chk_knowledge_assertion_condition_object')
) AS c(p, w);
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261223_05: a non-owner applied the migration'
    exit 1
fi
grep -F 'Stored value checks require public.document to be owned by the migration role' <<<"$output"

# 4. Stored rows that already fail a check stop the migration and name the table and column without printing the value.
catalog() {
    psql_fixture -c "
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint
        WHERE conrelid IN ($tables)
        ORDER BY 1, 2"
}
rows_sql="SELECT string_agg(h, '' ORDER BY n) FROM (
    SELECT 1, md5(coalesce(string_agg(d::text, ',' ORDER BY doc_id), '')) FROM public.document d
    UNION ALL SELECT 2, md5(coalesce(string_agg(c::text, ',' ORDER BY concept_id), '')) FROM public.ontology_concept c
    UNION ALL SELECT 3, md5(coalesce(string_agg(a::text, ',' ORDER BY assertion_id), '')) FROM public.knowledge_assertion a
    UNION ALL SELECT 4, md5(coalesce(string_agg(t::text, ',' ORDER BY task_id), '')) FROM public.review_task t
    UNION ALL SELECT 5, md5(coalesce(string_agg(j::text, ',' ORDER BY job_id), '')) FROM public.pipeline_job j
    UNION ALL SELECT 6, md5(coalesce(string_agg(i::text, ',' ORDER BY intake_id), '')) FROM public.document_intake i
    UNION ALL SELECT 7, md5(coalesce(string_agg(p::text, ',' ORDER BY pipeline_name), '')) FROM public.pipeline_checkpoint p
) AS r(n, h)"
owner=$(psql_fixture -c "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.ontology_concept'::regclass")
test "$(psql_fixture -c "SELECT count(DISTINCT relowner) FROM pg_class WHERE oid IN ($tables)")" = 1
reapply() {
    printf 'SET LOCAL ROLE %s;\nSET LOCAL search_path = pg_catalog, pg_temp;\n' "$owner"
    cat "$mig_file"
    printf '\nRESET ROLE;\n'
}
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.ontology_concept DROP CONSTRAINT chk_ontology_concept_synonyms_items;'
    printf '%s\n' 'ALTER TABLE public.review_task DROP CONSTRAINT chk_review_task_payload_object;'
    printf '%s\n' 'ALTER TABLE public.document DROP CONSTRAINT chk_document_allowed_depts_items;'
    printf '%s\n' 'ALTER TABLE public.knowledge_assertion DROP CONSTRAINT chk_knowledge_assertion_condition_object;'
    printf '%s\n' 'ALTER TABLE public.pipeline_job DROP CONSTRAINT chk_pipeline_job_reservation_warnings_items,'
    printf '%s\n' '    DROP CONSTRAINT chk_pipeline_job_restore_payload_object;'
    printf '%s\n' 'ALTER TABLE public.document_intake DROP CONSTRAINT chk_document_intake_warnings_items;'
    printf '%s\n' 'ALTER TABLE public.pipeline_checkpoint DROP CONSTRAINT chk_pipeline_checkpoint_metadata_object;'
    printf '%s\n' "INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('DOC-CHK-BAD', 't', 'official_policy', 'FIN', 'B', ARRAY['marker_value_7d2a', NULL]);"
    printf '%s\n' "INSERT INTO public.ontology_concept (concept_id, canonical_term, description, dept_owner, synonyms) VALUES ('CON-CHK-BAD', 'marker_value_7d2a', '설명', NULL, ARRAY['marker_value_7d2a', NULL]);"
    printf '%s\n' "INSERT INTO public.knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json, source_doc_id) VALUES ('conflictsWith', 'DOC-CHK-BAD', 's', 'DOC-CHK-2', 'o', '[\"marker_value_7d2a\"]', 'DOC-CHK-BAD');"
    printf '%s\n' "INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES ('dict_candidate', 'concept', 'chk-bad', '\"marker_value_7d2a\"');"
    printf '%s\n' "INSERT INTO public.pipeline_job (job_type, job_status, doc_lineage_key, restore_payload, reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings, reservation_requires_review) VALUES ('ingest', 'reserved', 'chk-bad', '\"marker_value_7d2a\"', gen_random_uuid(), gen_random_uuid(), 'official_policy', ARRAY['marker_value_7d2a', NULL], false);"
    printf '%s\n' "INSERT INTO public.document_intake (doc_lineage_key, source_type, object_uri, file_hash, warnings) VALUES ('chk-bad', 'official_policy', 'x', 'x', '{{marker_value_7d2a}}');"
    printf '%s\n' "INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('chk-bad', '\"marker_value_7d2a\"');"
    reapply
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>&1); then
    echo 'contract 20261223_05: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'Stored rows fail the new value checks for: document.allowed_depts, ontology_concept.synonyms, knowledge_assertion.condition_json, review_task.payload_json, pipeline_job.reservation_warnings, pipeline_job.restore_payload, document_intake.warnings, pipeline_checkpoint.metadata_json.' <<<"$output"
if grep -F marker_value_7d2a <<<"$output"; then
    echo 'contract 20261223_05: the migration error printed the stored value'
    exit 1
fi

# 5. Second execution as the owner under restricted search_path: same constraints; stored rows stay.
before=$(catalog)
rows=$(psql_fixture -c "$rows_sql")
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
test "$(psql_fixture -c "$rows_sql")" = "$rows"

# 6. Migration history: every versioned file up to this one, read from the folder so an earlier-numbered increment that
#    merges later needs no edit here. A missing or extra version still fails.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261223_05 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261223_05 stored list and JSON object checks per column under the writing roles, owner gate, stop on a stored wrong value, idempotent\n'
