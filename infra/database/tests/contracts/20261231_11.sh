#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_11_index_profile.sql"
undo_file="infra/database/proposals/v2.4/index-profile.rollback.sql"
first_undo="infra/database/proposals/v2.4/answer-record.rollback.sql"
llm_undo="infra/database/proposals/v2.4/answer-llm-version.rollback.sql"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
catalog="SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_is_qa_answer', 'fn_check_setting_index_profile', 'v21_guard_audit_action') ORDER BY proname;
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname IN ('chk_answer_pending_event', 'chk_system_setting_index_profile') ORDER BY conname;"
# SHA-256 of the body in 20261231_07, which the undo file must bring back.
old_digest=74d0d803511c77f7c0b196377b26a7d4ab6afeed861814617be609c71255dc1d
digest="SELECT encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') FROM pg_proc WHERE oid = 'public.fn_is_qa_answer(jsonb)'::regprocedure;"

# 1. Both functions belong to the migration role and only rag_app may run them. The two CHECKs are validated.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid IN ('public.fn_is_qa_answer(jsonb)'::regprocedure, 'public.fn_check_setting_index_profile(jsonb)'::regprocedure) AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND provolatile = 'i' AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conname IN ('chk_answer_pending_event', 'chk_system_setting_index_profile') AND convalidated")" = 2

# 2. What rag_app may write: the four words or no item at all, and numbers in order. A waiting row of an older application still moves to the audit.
sizes='{"target_min_chars": 280, "target_max_chars": 880, "short_unit_chars": 220, "orphan_tail_chars": 150, "tail_merge_max_chars": 1050, "table_max_chars": 1100, "heading_extra_chars": 250, "tiny_chars": 40, "body_min_tokens": 250, "law_lead_max_chars": 120, "law_lead_min_chars": 12, "lead_repeat_max_chars": 40, "lead_repeat_prefix_chars": 15}'
helpers=$(cat <<SQL
CREATE FUNCTION pg_temp.tid(n int) RETURNS text LANGUAGE sql AS \$f\$ SELECT 'qa-' || lpad(n::text, 32, '0') \$f\$;
CREATE FUNCTION pg_temp.event(n int, p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS \$f\$
    SELECT jsonb_build_object('trace_id', pg_temp.tid(n), 'answered_at', '2026-12-31T09:00:00.000+09:00', 'result', 'answered', 'llm', 'local', 'docs', '[]'::jsonb) || p_change
\$f\$;
CREATE FUNCTION pg_temp.expect(p_sql text, p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS \$f\$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE p_sql USING p_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_11 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
\$f\$;
CREATE FUNCTION pg_temp.audit(p_change jsonb, p_want text) RETURNS void LANGUAGE sql AS \$f\$
    SELECT pg_temp.expect('INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES (''qa_answer'', ''00000000-0000-4000-8000-000000000021'', \$1)', pg_temp.event(1, p_change), p_want)
\$f\$;
CREATE FUNCTION pg_temp.numbers(p_change jsonb, p_want text) RETURNS void LANGUAGE sql AS \$f\$
    SELECT pg_temp.expect('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''index_profile'', \$1)', jsonb_build_object('chunking', '$sizes'::jsonb || p_change), p_want)
\$f\$;
CREATE FUNCTION pg_temp.wait_for_feedback(n int, p_change jsonb) RETURNS void LANGUAGE sql AS \$f\$
    INSERT INTO public.answer_pending (trace_id, user_id, answered_at, event, run)
    VALUES (pg_temp.tid(n), '00000000-0000-4000-8000-000000000021', now(), pg_temp.event(n, p_change),
            '{"attempts": [], "evidence": [], "rewrite": "none", "sentences": null, "llm_error": null, "ms": {}, "versions": {"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": "v", "embedding": "m", "data": null, "policy": {}}}')
\$f\$;
CREATE FUNCTION pg_temp.move(n int) RETURNS void LANGUAGE sql AS \$f\$
    INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json)
    SELECT 'qa_answer', '00000000-0000-4000-8000-000000000021', event FROM public.fn_take_answer_pending(pg_temp.tid(n), '00000000-0000-4000-8000-000000000021')
\$f\$;
SQL
)
moved="SELECT string_agg(right(detail_json->>'trace_id', 1) || ':' || coalesce(detail_json->>'embedding', '-'), ' ' ORDER BY detail_json->>'trace_id') FROM public.auth_audit_log WHERE action = 'qa_answer' AND detail_json->>'trace_id' LIKE 'qa-000000%';"
result=$(psql_fixture <<SQL
BEGIN;
$helpers
SET LOCAL ROLE rag_app;
SELECT pg_temp.audit(v, '') FROM (VALUES ('{}'::jsonb), ('{"embedding": "none"}'), ('{"embedding": "question"}'), ('{"embedding": "history"}'), ('{"embedding": "blocked"}'),
    ('{"docs": [{"doc_id": "CS_OPS-01", "version_id": "00000000-0000-4000-8000-000000000001", "security_level": "B", "shown": true, "sent": false}]}')) AS ok(v);
SELECT pg_temp.audit(v, '23514') FROM (VALUES ('{"embedding": "sent"}'::jsonb), ('{"embedding": null}'), ('{"embedding": true}'), ('{"embedding": ["question"]}'),
    ('{"embedding": "question", "question": "x"}'), ('{"embedded": "question"}'), ('{"llm": "history"}'),
    ('{"docs": [{"doc_id": "what was asked", "version_id": "00000000-0000-4000-8000-000000000001", "security_level": "B", "shown": true, "sent": false}]}')) AS bad(v);
SELECT pg_temp.numbers(v, '') FROM (VALUES ('{}'::jsonb), ('{"target_max_chars": 1050}'), ('{"target_min_chars": 879}'), ('{"table_max_chars": 10000}'), ('{"tiny_chars": 1}')) AS ok(v);
SELECT pg_temp.numbers(v, '23514') FROM (VALUES ('{"target_max_chars": 1051}'::jsonb), ('{"target_min_chars": 880}'), ('{"table_max_chars": 1049}'), ('{"table_max_chars": 10001}'),
    ('{"tiny_chars": 0}'), ('{"tiny_chars": "40"}'), ('{"tiny_chars": 1.5}'), ('{"tiny_chars": null}'), ('{"embed_max_tokens": 1024}')) AS bad(v);
SELECT pg_temp.wait_for_feedback(2, '{}'), pg_temp.wait_for_feedback(3, '{"embedding": "history"}');
SELECT pg_temp.move(2), pg_temp.move(3);
RESET ROLE;
$moved
ROLLBACK;
SQL
)
test "$(tail -n 1 <<<"$result")" = '2:- 3:history'

# 3. A role that does not own the function is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_11: a non-owner applied the migration'
    exit 1
fi
grep -F 'The migration role must own public.fn_is_qa_answer of 20261226_04' <<<"$output"

# 4. A stored value that does not pass stops the migration and is named without its value.
if output=$({
    printf "BEGIN;\nALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_index_profile;\nINSERT INTO public.system_setting (setting_key, setting_value) VALUES ('index_profile', '{\"chunking\": {\"secret\": 7}}');\n"
    as_migrator "$mig_file"
    printf 'ROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261231_11: a wrong stored value was accepted'
    exit 1
fi
grep -F 'system_setting values fail the new check for: index_profile' <<<"$output"
if grep -F 'secret' <<<"$output"; then exit 1; fi

# 5. The undo stops while the company has its own numbers, stored or recorded.
for own in "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('index_profile', jsonb_build_object('chunking', '$sizes'::jsonb || '{\"tiny_chars\": 30}'));" \
           "INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('index-profile', jsonb_build_object('chunking', '$sizes'::jsonb || '{\"tiny_chars\": 30}'));"; do
    if output=$({ printf 'BEGIN;\n%s\n' "$own"; as_migrator "$undo_file"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
        echo 'contract 20261231_11: the undo ran over the numbers of the company'
        exit 1
    fi
    grep -F 'The company splits documents by its own numbers' <<<"$output"
done

# 6. Undone, with the default numbers in both rows: the body of 20261226_04, and rows that waited with the item still move. Applied again twice, everything is as before.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\n%s\n' "$helpers"
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('index_profile', jsonb_build_object('chunking', '$sizes'::jsonb));" \
        "INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('index-profile', jsonb_build_object('chunking', '$sizes'::jsonb));" \
        "DO \$w\$ BEGIN PERFORM pg_temp.wait_for_feedback(6, '{}'); PERFORM pg_temp.wait_for_feedback(7, '{\"embedding\": \"question\"}'); END \$w\$;"
    as_migrator "$undo_file"
    as_migrator "$undo_file"
    printf '%s\n' "$digest" 'SET LOCAL ROLE rag_app;' "DO \$m\$ BEGIN PERFORM pg_temp.audit('{\"embedding\": \"none\"}', '23514'); PERFORM pg_temp.move(6); PERFORM pg_temp.move(7); END \$m\$;" 'RESET ROLE;' "$moved"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\nROLLBACK;\n' "$catalog"
} | psql_fixture)
test "$after" = "$old_digest
6:- 7:-
$before"

# 7. The undos of 20261231_07 and 20261226_04 are both refused while this increment is in place, 20261226_04 is still refused until 20261231_07 is undone, and all three run in order.
for earlier in "$llm_undo" "$first_undo"; do
    if output=$({ printf 'BEGIN;\n'; as_migrator "$earlier"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
        echo "contract 20261231_11: $earlier ran over this increment"
        exit 1
    fi
    grep -F 'Undo 20261231_11 first (index-profile.rollback.sql)' <<<"$output"
done
if output=$({ printf 'BEGIN;\n'; as_migrator "$undo_file"; as_migrator "$first_undo"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo "contract 20261231_11: $first_undo ran before $llm_undo"
    exit 1
fi
grep -F 'Undo 20261231_07 first (answer-llm-version.rollback.sql)' <<<"$output"
{ printf 'BEGIN;\n'; as_migrator "$undo_file"; as_migrator "$llm_undo"; as_migrator "$first_undo"; printf 'ROLLBACK;\n'; } | psql_fixture

# 8. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_11 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_11 an answer audit may say what left for the embedding server, records without the item still go in and move, split numbers in order, undo refused over the numbers of a company, idempotent\n'
