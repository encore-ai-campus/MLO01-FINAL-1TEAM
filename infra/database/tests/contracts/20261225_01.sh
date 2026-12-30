#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261225_01_request_limits_check.sql"
names="'chk_system_setting_request_limits','chk_system_setting_qa_history'"

# 1. Two validated CHECK constraints next to the nine of 20261223_02, and no new check function.
test "$(psql_fixture -c "SELECT string_agg(conname, ',' ORDER BY conname) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN ($names)")" = \
    'chk_system_setting_qa_history,chk_system_setting_request_limits'
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 11
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND (p.proname LIKE 'fn\_setting\_is\_%' OR p.proname LIKE 'fn\_check\_setting\_%')")" = 12

# 2. Behavior as rag_app inside a rolled-back transaction: the application defaults pass; for every item a missing value,
#    a string, a fraction, null, one below and one above its range, and each of the nine pairs out of order are check
#    violations (never a cast error). pg_temp.attempt returns '' or the SQLSTATE.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.attempt(p_key text, p_value jsonb) RETURNS text LANGUAGE plpgsql AS $f$
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES (p_key, p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN
        RETURN '';
    WHEN OTHERS THEN
        RETURN SQLSTATE;
    END;
END;
$f$;
CREATE FUNCTION pg_temp.expect(p_key text, p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := pg_temp.attempt(p_key, p_value);
BEGIN
    IF v_got IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261225_01 %=% : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.limits() RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"max_body_bytes": 65536, "upload_max_bytes": 2097152, "search_query_max_chars": 200,
             "search_dept_filter_max_items": 10, "search_limit_default": 10, "search_limit_max": 30,
             "archive_limit_default": 20, "archive_limit_max": 50, "qa_question_max_chars": 500,
             "qa_previous_query_max_chars": 500, "qa_history_max_turns": 6, "qa_history_item_max_chars": 500,
             "qa_doc_ids_max_items": 10, "feedback_answer_max_chars": 8000, "feedback_comment_max_chars": 1000,
             "feedback_cited_chunk_ids_max_items": 20, "feedback_review_limit_default": 50,
             "feedback_review_limit_max": 200, "ojt_dept_questions_max": 10, "ojt_public_questions_min": 3,
             "ojt_public_questions_max": 5, "ojt_question_max_chars": 500, "reason_max_chars": 200,
             "audit_limit_default": 100, "audit_limit_max": 500, "audit_range_max_days": 366,
             "audit_export_max_rows": 100000, "concept_term_max_chars": 128, "concept_synonyms_max_items": 50,
             "concept_description_max_chars": 2000, "concept_query_max_chars": 100,
             "concept_candidate_limit_default": 50, "concept_candidate_limit_max": 200,
             "document_query_max_chars": 100}'::jsonb
$f$;
SET LOCAL ROLE rag_app;
DO $items$
BEGIN
    IF (SELECT count(*) FROM jsonb_object_keys(pg_temp.limits())) <> 34 THEN
        RAISE EXCEPTION 'contract 20261225_01: the fixture does not have 34 items';
    END IF;
END;
$items$;
SELECT pg_temp.expect('request_limits', v, '') FROM (VALUES
    (pg_temp.limits()),
    (pg_temp.limits() || '{"qa_question_max_chars": 1000, "qa_previous_query_max_chars": 1000, "qa_history_item_max_chars": 1000}'),
    (pg_temp.limits() || '{"max_body_bytes": 16384, "upload_max_bytes": 1, "ojt_public_questions_min": 0, "concept_term_max_chars": 1}'),
    (pg_temp.limits() || '{"max_body_bytes": 1048576, "upload_max_bytes": 20971520, "audit_range_max_days": 3652059, "audit_export_max_rows": 999999999}')
) AS ok(v);
SELECT pg_temp.expect('request_limits', bad.v, '23514')
FROM jsonb_each(pg_temp.limits()) AS item(k, value)
LEFT JOIN (VALUES ('max_body_bytes', 16384, 1048576), ('upload_max_bytes', 1, 20971520), ('concept_term_max_chars', 1, 128),
                  ('audit_range_max_days', 1, 3652059), ('ojt_public_questions_min', 0, 999999999),
                  ('ojt_public_questions_max', 0, 999999999)) AS special(k, lo, hi) USING (k)
CROSS JOIN LATERAL (VALUES
    (pg_temp.limits() - k),
    (pg_temp.limits() || jsonb_build_object(k, value::text)),
    (pg_temp.limits() || jsonb_build_object(k, 7.5)),
    (pg_temp.limits() || jsonb_build_object(k, NULL)),
    (pg_temp.limits() || jsonb_build_object(k, true)),
    (pg_temp.limits() || jsonb_build_object(k, coalesce(lo, 1) - 1)),
    (pg_temp.limits() || jsonb_build_object(k, coalesce(hi, 999999999)::bigint + 1))) AS bad(v);
SELECT pg_temp.expect('request_limits', pg_temp.limits() || jsonb_build_object(low, (pg_temp.limits() ->> high)::int + 1), '23514')
FROM (VALUES ('search_limit_default', 'search_limit_max'), ('archive_limit_default', 'archive_limit_max'),
             ('feedback_review_limit_default', 'feedback_review_limit_max'), ('audit_limit_default', 'audit_limit_max'),
             ('concept_candidate_limit_default', 'concept_candidate_limit_max'),
             ('ojt_public_questions_min', 'ojt_public_questions_max'), ('ojt_question_max_chars', 'qa_question_max_chars'),
             ('qa_question_max_chars', 'qa_previous_query_max_chars'), ('qa_question_max_chars', 'qa_history_item_max_chars')
) AS pair(low, high);
SELECT pg_temp.expect('request_limits', v, '23514') FROM (VALUES
    ('{}'::jsonb), ('[]'), ('null'), ('"x"'), ('1'), (pg_temp.limits() || '{"typo": 1}'),
    (pg_temp.limits() || '{"qa_question_max_chars": 1000, "qa_previous_query_max_chars": 1000}')  -- the history item stays 500
) AS bad(v);
SELECT pg_temp.expect('qa_history', v, '') FROM (VALUES
    ('{"prompt_turns": 4, "include_assistant": true, "rewrite_mode": "always"}'::jsonb),
    ('{"prompt_turns": 0, "include_assistant": false, "rewrite_mode": "off"}'),
    ('{"prompt_turns": 999999999, "include_assistant": false, "rewrite_mode": "heuristic"}')
) AS ok(v);
SELECT pg_temp.expect('qa_history', v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'),
    ('{"include_assistant": true, "rewrite_mode": "always"}'),
    ('{"prompt_turns": 4, "rewrite_mode": "always"}'),
    ('{"prompt_turns": 4, "include_assistant": true}'),
    ('{"prompt_turns": -1, "include_assistant": true, "rewrite_mode": "always"}'),
    ('{"prompt_turns": "4", "include_assistant": true, "rewrite_mode": "always"}'),
    ('{"prompt_turns": 4, "include_assistant": 1, "rewrite_mode": "always"}'),
    ('{"prompt_turns": 4, "include_assistant": true, "rewrite_mode": "ALWAYS"}'),
    ('{"prompt_turns": 4, "include_assistant": true, "rewrite_mode": null}'),
    ('{"prompt_turns": 4, "include_assistant": true, "rewrite_mode": "always", "typo": 1}')
) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261225_01: a non-owner applied the migration'
    exit 1
fi
grep -F 'Request limit checks require public.system_setting to be owned by the migration role' <<<"$output"

# 4. Stored rows that already fail a check stop the migration and name the keys without printing the value.
catalog() {
    psql_fixture -c "
        SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint
        WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
}
owner=$(psql_fixture -c "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.system_setting'::regclass")
reapply() {
    printf 'SET LOCAL ROLE %s;\nSET LOCAL search_path = pg_catalog, pg_temp;\n' "$owner"
    cat "$mig_file"
    printf '\nRESET ROLE;\n'
}
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_request_limits, DROP CONSTRAINT chk_system_setting_qa_history;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('request_limits', '{\"marker_value_4b8e\": 1}'), ('qa_history', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    reapply
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>&1); then
    echo 'contract 20261225_01: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: request_limits, qa_history.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261225_01: the migration error printed the stored value'
    exit 1
fi

# 5. Second execution as the owner under restricted search_path: same constraints; stored rows stay.
before=$(catalog)
rows=$(psql_fixture -c "SELECT string_agg(setting_key || '=' || md5(setting_value::text) || '@' || version, ',' ORDER BY setting_key) FROM public.system_setting")
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
test "$(psql_fixture -c "SELECT string_agg(setting_key || '=' || md5(setting_value::text) || '@' || version, ',' ORDER BY setting_key) FROM public.system_setting")" = "$rows"

# 6. Migration history: every versioned file up to this one, read from the folder so an earlier-numbered increment that
#    merges later needs no edit here. A missing or extra version still fails.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261225_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261225_01 request limit and answer history checks per item and pair, owner gate, stop on a stored wrong value, idempotent\n'
