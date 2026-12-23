#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261223_03_ontology_value_checks.sql"
names="'chk_ontology_concept_synonyms_items','chk_ontology_concept_related_doc_ids_items','chk_ontology_concept_allowed_depts_items','chk_review_task_payload_object'"

# 1. Four validated CHECK constraints, three on ontology_concept and one on review_task.
test "$(psql_fixture -c "SELECT string_agg(conrelid::regclass::text || ':' || conname, ',' ORDER BY conname) FROM pg_constraint WHERE contype = 'c' AND convalidated AND conname IN ($names)")" = \
    'ontology_concept:chk_ontology_concept_allowed_depts_items,ontology_concept:chk_ontology_concept_related_doc_ids_items,ontology_concept:chk_ontology_concept_synonyms_items,review_task:chk_review_task_payload_object'

# 2. Behavior as rag_app and rag_pipeline inside a rolled-back transaction: flat lists without NULL (empty included) and
#    JSON objects (empty included) pass; a NULL element, a multi-dimensional array or a non-object payload is a check
#    violation of the column's own constraint. pg_temp.attempt returns '' or "SQLSTATE constraint".
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.ontology_concept (concept_id, canonical_term, description, dept_owner, security_level, allowed_depts)
VALUES ('CON-CHK-BASE', '검사기준', '설명', NULL, 'B', '{X}');
INSERT INTO public.review_task (task_type, target_type, target_id) VALUES ('ontology_candidate', 'concept', 'chk-base');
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
        RAISE EXCEPTION 'contract 20261223_03 % [%]: expected [%], got [%]', p_role, p_sql, p_want, v_got;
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
ROLLBACK;
SQL

# 3. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261223_03: a non-owner applied the migration'
    exit 1
fi
grep -F 'Ontology value checks require public.ontology_concept to be owned by the migration role' <<<"$output"

# 4. Stored rows that already fail a check stop the migration and name the table and column without printing the value.
catalog() {
    psql_fixture -c "
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint
        WHERE conrelid IN ('public.ontology_concept'::regclass, 'public.review_task'::regclass) ORDER BY 1, 2"
}
owner=$(psql_fixture -c "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.ontology_concept'::regclass")
test "$(psql_fixture -c "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.review_task'::regclass")" = "$owner"
reapply() {
    printf 'SET LOCAL ROLE %s;\nSET LOCAL search_path = pg_catalog, pg_temp;\n' "$owner"
    cat "$mig_file"
    printf '\nRESET ROLE;\n'
}
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.ontology_concept DROP CONSTRAINT chk_ontology_concept_synonyms_items;'
    printf '%s\n' 'ALTER TABLE public.review_task DROP CONSTRAINT chk_review_task_payload_object;'
    printf '%s\n' "INSERT INTO public.ontology_concept (concept_id, canonical_term, description, dept_owner, synonyms) VALUES ('CON-CHK-BAD', 'marker_value_7d2a', '설명', NULL, ARRAY['marker_value_7d2a', NULL]);"
    printf '%s\n' "INSERT INTO public.review_task (task_type, target_type, target_id, payload_json) VALUES ('dict_candidate', 'concept', 'chk-bad', '\"marker_value_7d2a\"');"
    reapply
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>&1); then
    echo 'contract 20261223_03: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'Stored rows fail the new value checks for: ontology_concept.synonyms, review_task.payload_json.' <<<"$output"
if grep -F marker_value_7d2a <<<"$output"; then
    echo 'contract 20261223_03: the migration error printed the stored value'
    exit 1
fi

# 5. Second execution as the owner under restricted search_path: same constraints; stored rows stay.
before=$(catalog)
rows=$(psql_fixture -c "SELECT (SELECT md5(coalesce(string_agg(c::text, ',' ORDER BY concept_id), '')) FROM public.ontology_concept c) || (SELECT md5(coalesce(string_agg(t::text, ',' ORDER BY task_id), '')) FROM public.review_task t)")
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
test "$(psql_fixture -c "SELECT (SELECT md5(coalesce(string_agg(c::text, ',' ORDER BY concept_id), '')) FROM public.ontology_concept c) || (SELECT md5(coalesce(string_agg(t::text, ',' ORDER BY task_id), '')) FROM public.review_task t)")" = "$rows"

# 6. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01,20261220_02,20261221_01,20261223_01,20261223_02,20261223_03' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261223_03 ontology list and candidate payload checks per column, owner gate, stop on a stored wrong value, idempotent\n'
