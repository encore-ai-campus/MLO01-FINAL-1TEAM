#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }

# Column set rag_app may UPDATE on $1 (before 20261221_01 plus the columns it grants), and nothing else.
only_update_columns() {
    local table=$1 columns=$2
    test "$(psql_fixture -c "SELECT bool_and(has_column_privilege('rag_app', a.attrelid, a.attnum, 'UPDATE') = (a.attname = ANY ('{$columns}'::text[]))) AND count(*) FILTER (WHERE a.attname = ANY ('{$columns}'::text[])) = cardinality('{$columns}'::text[]) FROM pg_attribute a WHERE a.attrelid = 'public.$table'::regclass AND a.attnum > 0 AND NOT a.attisdropped")" = t
}

# 1. Owner gate objects, unchanged table-level privileges and column-level UPDATE privileges for rag_app.
test "$(psql_fixture -c "SELECT count(*) FROM pg_class c WHERE c.oid IN ('public.answer_feedback'::regclass, 'public.ontology_concept'::regclass) AND c.relowner = 'rag_db_migrator'::regrole")" = 2
test "$(psql_fixture -c "SELECT bool_and(has_table_privilege('rag_app', t, 'SELECT') AND has_table_privilege('rag_app', t, 'INSERT') AND NOT has_table_privilege('rag_app', t, 'UPDATE') AND NOT has_table_privilege('rag_app', t, 'DELETE,TRUNCATE')) FROM unnest(ARRAY['public.answer_feedback', 'public.ontology_concept']) AS t")" = t
only_update_columns answer_feedback 'is_golden_candidate,golden_candidate_at,review_status,resolved_by,resolved_at,resolution_note'
only_update_columns ontology_concept 'status,allowed_depts,canonical_term,synonyms,description,term_type,dept_owner,related_doc_ids,knowledge_pack,security_level'

# 2. Behavioral check inside a rolled-back transaction: granted columns succeed, closed columns fail with 42501.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.answer_feedback (feedback_id, query_text, feedback_type, comment)
VALUES ('00000000-0000-4000-8000-000000000092', 'fixture', 'error_report', 'fixture');
INSERT INTO public.ontology_concept (concept_id, canonical_term, description)
VALUES ('fixture-20261221-01', 'fixture term', 'fixture');

SET LOCAL ROLE rag_app;
DO $check$
BEGIN
    UPDATE public.answer_feedback
    SET review_status = 'resolved', resolved_by = NULL, resolved_at = NOW(), resolution_note = 'checked'
    WHERE feedback_id = '00000000-0000-4000-8000-000000000092';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rag_app column UPDATE on answer_feedback did not match fixture row';
    END IF;
    UPDATE public.ontology_concept
    SET canonical_term = 'fixture term 2', synonyms = '{fixture}', description = 'changed', term_type = 'process',
        dept_owner = NULL, related_doc_ids = '{}', knowledge_pack = 'base', security_level = 'C'
    WHERE concept_id = 'fixture-20261221-01';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rag_app column UPDATE on ontology_concept did not match fixture row';
    END IF;

    BEGIN
        UPDATE public.answer_feedback SET comment = 'disallowed'
        WHERE feedback_id = '00000000-0000-4000-8000-000000000092';
        RAISE EXCEPTION 'rag_app unexpectedly updated answer_feedback.comment';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        UPDATE public.ontology_concept SET is_active = false WHERE concept_id = 'fixture-20261221-01';
        RAISE EXCEPTION 'rag_app unexpectedly updated ontology_concept.is_active';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        UPDATE public.ontology_concept SET source_doc_id = NULL WHERE concept_id = 'fixture-20261221-01';
        RAISE EXCEPTION 'rag_app unexpectedly updated ontology_concept.source_doc_id';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        DELETE FROM public.ontology_concept WHERE concept_id = 'fixture-20261221-01';
        RAISE EXCEPTION 'rag_app unexpectedly deleted from ontology_concept';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$check$;
ROLLBACK;
SQL

# 3. Second execution as rag_db_migrator under restricted search_path keeps table and column ACLs.
acl_catalog() {
    psql_fixture -c "
        SELECT c.relname, c.relacl::text, a.attname, a.attacl::text
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE c.oid IN ('public.answer_feedback'::regclass, 'public.ontology_concept'::regclass)
        ORDER BY c.relname, a.attnum"
}
before=$(acl_catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat infra/database/migrations/v2.1/20261221_01_rag_app_feedback_ontology_update.sql
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(acl_catalog)" = "$before"

# 4. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01,20261220_02,20261221_01' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261221_01 rag_app column UPDATE grants on public.answer_feedback and public.ontology_concept\n'
