#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_04_answer_label.sql"
undo_file="infra/database/proposals/v2.4/answer-label.rollback.sql"
catalog() {
    psql_fixture -c "SELECT conrelid::regclass, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.answer_feedback'::regclass OR conrelid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.answer_feedback'::regclass) ORDER BY 1, 2"
    psql_fixture -c "SELECT proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE oid = 'public.fn_answer_candidates(text)'::regprocedure"
    psql_fixture -c "SELECT attname, atttypid::regtype, attacl FROM pg_attribute WHERE attrelid = 'public.answer_feedback'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attname"
}

# 1. Grants: rag_app updates the four columns and calls the function, and still cannot read answer_run. Nobody else gets either.
test "$(psql_fixture -c "SELECT count(*) FROM unnest(ARRAY['evidence_label', 'useful_chunk_ids', 'labeled_by', 'labeled_at']) c WHERE has_column_privilege('rag_app', 'public.answer_feedback', c, 'UPDATE') AND NOT has_column_privilege('rag_pipeline', 'public.answer_feedback', c, 'UPDATE')")" = 4
test "$(psql_fixture -c "SELECT string_agg(r, ',' ORDER BY r) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch', 'rag_monitor']) r WHERE has_function_privilege(r, 'public.fn_answer_candidates(text)', 'EXECUTE')")" = rag_app
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_app', 'public.answer_run', 'SELECT') OR has_any_column_privilege('rag_pipeline', 'public.answer_run', 'SELECT')")" = f
test "$(psql_fixture -c "SELECT prosecdef AND proowner = 'rag_db_migrator'::regrole AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] FROM pg_proc WHERE oid = 'public.fn_answer_candidates(text)'::regprocedure")" = t

# 2. Behavior inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_set text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE 'UPDATE public.answer_feedback SET ' || p_set || ' WHERE feedback_id = ''00000000-0000-4000-8000-0000000000f1''';
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261228_04 % : expected [%], got [%]', p_set, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.attempt(p_no int, VARIADIC p_chunks text[]) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('attempt_no', p_no, 'query', 'question', 'strategy', 'hybrid', 'is_fallback', false, 'reason_codes', '[]'::jsonb, 'hits', '{}'::jsonb, 'ms', '{}'::jsonb,
        'judged', '{"lacking": false, "chunks": 10, "pieces": []}'::jsonb, 'candidates', (SELECT jsonb_agg(jsonb_build_object('chunk_id', c, 'grade', 'C', 'rrf', 0.01) ORDER BY n) FROM unnest(p_chunks) WITH ORDINALITY AS u(c, n)))
$f$;
CREATE FUNCTION pg_temp.run(VARIADIC p_attempts jsonb[]) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('attempts', to_jsonb(p_attempts), 'evidence', '["DOC-B::v1::c001"]'::jsonb, 'rewrite', 'none', 'sentences', null, 'llm_error', null, 'ms', '{}'::jsonb,
        'versions', '{"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": null, "embedding": null, "data": null, "policy": {}}'::jsonb)
$f$;
INSERT INTO public.answer_feedback (feedback_id, query_text, feedback_type, trace_id) VALUES ('00000000-0000-4000-8000-0000000000f1', 'q', 'like', 'qa-' || repeat('1', 32));
INSERT INTO public.answer_run VALUES ('qa-' || repeat('1', 32), now(), pg_temp.run(pg_temp.attempt(0, 'DOC-A::v1::c001', 'DOC-B::v1::c001'), pg_temp.attempt(1, 'DOC-B::v1::c001', 'DOC-C::v1::c001'))), ('qa-' || repeat('2', 32), now(), pg_temp.run(pg_temp.attempt(0, 'DOC-A::v1::c001')));
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES ('evidence_label = ''partial'', labeled_at = now()'), ('evidence_label = ''sufficient'', labeled_at = now(), useful_chunk_ids = ''{DOC-A::v1::c001,DOC-B::v1::c001}'', labeled_by = NULL'),
    ('evidence_label = ''insufficient'', labeled_at = now(), useful_chunk_ids = ''{}'''), ('evidence_label = NULL, useful_chunk_ids = NULL')) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES ('evidence_label = ''good'', labeled_at = now()'), ('evidence_label = ''partial'''), ('useful_chunk_ids = ''{DOC-A::v1::c001}'''), ('labeled_at = now()'),
    ('evidence_label = ''partial'', labeled_at = now(), useful_chunk_ids = ''{DOC-A::v1::c001,NULL}'''), ('evidence_label = ''partial'', labeled_at = now(), useful_chunk_ids = array_fill(''DOC-A::v1::c001''::text, ARRAY[101])')) AS bad(v);
DO $$
BEGIN
    IF (SELECT array_agg(chunk_id) FROM public.fn_answer_candidates('qa-' || repeat('1', 32))) IS DISTINCT FROM ARRAY['DOC-B::v1::c001', 'DOC-C::v1::c001', 'DOC-A::v1::c001'] THEN
        RAISE EXCEPTION 'contract 20261228_04: candidates of the last search first, each once';
    END IF;
    IF EXISTS (SELECT FROM public.fn_answer_candidates('qa-' || repeat('2', 32))) THEN
        RAISE EXCEPTION 'contract 20261228_04: an answer without a report gave its candidates';
    END IF;
END;
$$;
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_04: a non-owner applied the migration'
    exit 1
fi
grep -F 'Migration role must own public.answer_feedback and its partitions' <<<"$output"

# 4. Second execution changes nothing. The undo followed by the migration gives the same objects.
as_owner() { printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$1"; printf '\nCOMMIT;\n'; }
before=$(catalog)
as_owner "$mig_file" | psql_fixture
test "$(catalog)" = "$before"
as_owner "$undo_file" | psql_fixture
test "$(psql_fixture -c "SELECT to_regprocedure('public.fn_answer_candidates(text)') IS NULL AND NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'public.answer_feedback'::regclass AND attname = 'evidence_label' AND NOT attisdropped)")" = t
as_owner "$mig_file" | psql_fixture
test "$(catalog)" = "$before"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_04 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_04 label columns and their checks, column grants, candidates only for reported answers, owner gate, idempotent, undo\n'
