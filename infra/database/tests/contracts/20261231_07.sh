#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_07_answer_llm_version.sql"
undo_file="infra/database/proposals/v2.4/answer-llm-version.rollback.sql"
first_undo="infra/database/proposals/v2.4/answer-record.rollback.sql"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
catalog="SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid IN ('public.fn_is_answer_run(jsonb)'::regprocedure, 'public.fn_is_qa_answer(jsonb)'::regprocedure) ORDER BY proname;
SELECT conrelid::regclass, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname IN ('chk_answer_run_run', 'chk_answer_pending_run') ORDER BY conname;"
# SHA-256 of the bodies in 20261226_04 (fn_is_answer_run, fn_is_qa_answer), which the undo file must bring back.
old_digest=7b584a6ae8df0976e4283cfdbf795a2f653fec770287c905acaf9f4706dff7ca,f3d79266fe5276302a82d76299a4322f08e28234fa43b1288f80c17f8ab46a06
digest="SELECT string_agg(encode(sha256(convert_to(prosrc, 'UTF8')), 'hex'), ',' ORDER BY proname) FROM pg_proc WHERE oid IN ('public.fn_is_answer_run(jsonb)'::regprocedure, 'public.fn_is_qa_answer(jsonb)'::regprocedure);"

# 1. Owner, grants and settings of the functions are those of 20261226_04, and the two CHECKs that use it stay validated.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE oid IN ('public.fn_is_answer_run(jsonb)'::regprocedure, 'public.fn_is_qa_answer(jsonb)'::regprocedure) AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND provolatile = 'i' AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conname IN ('chk_answer_run_run', 'chk_answer_pending_run') AND convalidated")" = 2

# 2. What rag_app may write: the name, null or nothing at all; the six other versions as before. A waiting row of an older application still moves.
helpers=$(cat <<'SQL'
CREATE FUNCTION pg_temp.tid(n int) RETURNS text LANGUAGE sql AS $f$ SELECT 'qa-' || lpad(n::text, 32, '0') $f$;
CREATE FUNCTION pg_temp.run(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('attempts', '[]'::jsonb, 'evidence', '["CS_OPS-01::v1.0::c001"]'::jsonb, 'rewrite', 'none', 'sentences', null, 'llm_error', null, 'ms', '{"total": 900}'::jsonb,
        'versions', '{"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": "v2.3", "embedding": "m", "data": null, "policy": {"qa_history": 2}}'::jsonb || p_change)
$f$;
CREATE FUNCTION pg_temp.expect(p_run jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (pg_temp.tid(1), now(), p_run);
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_07 % : expected [%], got [%]', p_run, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.wait_for_feedback(n int, p_run jsonb) RETURNS void LANGUAGE sql AS $f$
    INSERT INTO public.answer_pending (trace_id, user_id, answered_at, event, run)
    VALUES (pg_temp.tid(n), '00000000-0000-4000-8000-000000000021', now(),
            jsonb_build_object('trace_id', pg_temp.tid(n), 'answered_at', '2026-12-31T09:00:00.000+09:00', 'result', 'answered', 'llm', 'local', 'docs', '[]'::jsonb), p_run)
$f$;
CREATE FUNCTION pg_temp.move(n int) RETURNS void LANGUAGE sql AS $f$
    INSERT INTO public.answer_run (trace_id, answered_at, run)
    SELECT pg_temp.tid(n), answered_at, run FROM public.fn_take_answer_pending(pg_temp.tid(n), '00000000-0000-4000-8000-000000000021')
$f$;
SQL
)
moved="SELECT string_agg(right(trace_id, 1) || ':' || coalesce(run #>> '{versions,llm}', '-') || ':' || (run #>> '{versions,code}'), ' ' ORDER BY trace_id) FROM public.answer_run WHERE trace_id LIKE 'qa-000000%';"
result=$(psql_fixture <<SQL
BEGIN;
$helpers
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(pg_temp.run(v), '') FROM (VALUES ('{}'::jsonb), ('{"llm": null}'), ('{"llm": "compatible/model@0123456789abcdef"}'), (jsonb_build_object('llm', repeat('x', 200)))) AS ok(v);
SELECT pg_temp.expect(pg_temp.run(v), '23514') FROM (VALUES
    (jsonb_build_object('llm', repeat('x', 201))), ('{"llm": ""}'::jsonb), ('{"llm": "what was asked"}'), ('{"llm": 1}'), ('{"llm": true}'), ('{"llm": {"model": "x"}}'), ('{"llm": ["x"]}'),
    ('{"llm_url": "x"}'), ('{"LLM": "x"}'), ('{"question": "x"}'), ('{"code": "c"}'), ('{"code": 1}'), ('{"policy": null}'), (jsonb_build_object('dictionary', repeat('x', 201)))) AS bad(v);
SELECT pg_temp.expect(pg_temp.run() || '{"evidence": ["what was asked"]}'::jsonb, '23514');
SELECT pg_temp.expect(pg_temp.run() #- ARRAY['versions', name], '23514'), pg_temp.expect(pg_temp.run('{"llm": "x"}') #- ARRAY['versions', name], '23514')
FROM unnest(ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy']) AS name;
DO \$qa\$
BEGIN
    IF NOT public.fn_is_qa_answer(jsonb_build_object(
        'trace_id', pg_temp.tid(9), 'answered_at', '2026-12-31T09:00:00.000+09:00', 'result', 'answered', 'llm', 'local',
        'docs', jsonb_build_array(jsonb_build_object('doc_id', 'CS_OPS-01', 'version_id', '00000000-0000-4000-8000-000000000001', 'security_level', 'C', 'shown', true, 'sent', true)))) THEN
        RAISE EXCEPTION 'contract 20261231_07: fn_is_qa_answer rejected CS_OPS-01';
    END IF;
END;
\$qa\$;
SELECT pg_temp.wait_for_feedback(2, pg_temp.run()), pg_temp.wait_for_feedback(3, pg_temp.run('{"llm": "a/b@c"}'));
SELECT pg_temp.move(2), pg_temp.move(3);
RESET ROLE;
$moved
ROLLBACK;
SQL
)
test "$(tail -n 1 <<<"$result")" = '2:-:0123456789abcdef 3:a/b@c:0123456789abcdef'

# 3. A role that does not own the functions is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_07: a non-owner applied the migration'
    exit 1
fi
grep -F 'The migration role must own public.fn_is_answer_run and public.fn_is_qa_answer of 20261226_04' <<<"$output"

# 4. Undone: the bodies of 20261226_04, no name left in a row, and a row that waited with a name still moves. Applied again twice, everything is as before.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\n%s\n' "$helpers"
    printf '%s\n' "INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (pg_temp.tid(4), now(), pg_temp.run('{\"llm\": \"a/b@c\"}')), (pg_temp.tid(5), now(), pg_temp.run());" \
        "DO \$w\$ BEGIN PERFORM pg_temp.wait_for_feedback(6, pg_temp.run('{\"llm\": null}')); PERFORM pg_temp.wait_for_feedback(7, pg_temp.run('{\"llm\": \"a/b@c\"}')); END \$w\$;"
    as_migrator "$undo_file"
    as_migrator "$undo_file"
    printf '%s\n' "$digest" "DO \$m\$ BEGIN PERFORM pg_temp.expect(pg_temp.run('{\"llm\": \"a/b@c\"}'), '23514'); PERFORM pg_temp.move(6); PERFORM pg_temp.move(7); END \$m\$;" "$moved"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\nROLLBACK;\n' "$catalog"
} | psql_fixture)
test "$after" = "$old_digest
4:-:0123456789abcdef 5:-:0123456789abcdef 6:-:0123456789abcdef 7:-:0123456789abcdef
$before"

# 5. The undo of 20261226_04 is refused while this increment is in place, and runs after the undo of this one.
if output=$({ printf 'BEGIN;\n'; as_migrator "$first_undo"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_07: the undo of 20261226_04 ran over this increment'
    exit 1
fi
grep -F 'Undo 20261231_07 first (answer-llm-version.rollback.sql)' <<<"$output"
{ printf 'BEGIN;\n'; as_migrator "$undo_file"; as_migrator "$first_undo"; printf 'ROLLBACK;\n'; } | psql_fixture

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_07 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_07 an answer record may name the LLM, records without the name still go in and move, the six other versions required, undo without a lost row, idempotent\n'
