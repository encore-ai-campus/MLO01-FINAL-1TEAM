#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261228_06_training_data.sql"
undo_file="infra/database/proposals/v2.4/training-data.rollback.sql"
as_owner() { printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$1"; }
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_training_answers', 'fn_purge_answer_runs') ORDER BY proname"
}

# 1. Grants: only rag_pipeline calls the new function, only rag_batch the purge; neither table can be read by rag_pipeline.
test "$(psql_fixture -c "SELECT string_agg(r || ' ' || p.proname, ',' ORDER BY r) FROM pg_proc p, unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('fn_training_answers', 'fn_purge_answer_runs') AND has_function_privilege(r, p.oid, 'EXECUTE')")" = 'rag_batch fn_purge_answer_runs,rag_pipeline fn_training_answers'
test "$(psql_fixture -c "SELECT has_any_column_privilege('rag_pipeline', 'public.answer_run', 'SELECT') OR has_any_column_privilege('rag_pipeline', 'public.answer_feedback', 'SELECT')")" = f
# The columns say nothing about who and when.
test "$(psql_fixture -c "SELECT pg_get_function_result('public.fn_training_answers()'::regprocedure)")" = 'TABLE(question text, evidence_label text, golden boolean, strategy text, is_fallback boolean, levels text[], candidates jsonb, versions jsonb)'

# 2. Behavior inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('training_data', p_value) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261228_06 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.expect(v, '') FROM (VALUES ('{"enabled": true}'::jsonb), ('{"enabled": false}')) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES ('null'::jsonb), ('{}'), ('{"enabled": 1}'), ('{"enabled": "true"}'), ('{"enabled": true, "min_labels": 5}'), ('true')) AS bad(v);
DO $$
DECLARE
    v_run CONSTANT jsonb := '{"attempts": [{"attempt_no": 0, "query": "question", "strategy": "hybrid", "is_fallback": false, "reason_codes": [], "hits": {}, "ms": {}, "judged": {"lacking": false, "chunks": 10, "pieces": []},
        "candidates": [{"chunk_id": "DOC-A::v1::c001", "grade": "C", "rrf": 0.01}, {"chunk_id": "DOC-B::v1::c001", "grade": "C", "rrf": 0.02}]}], "evidence": ["DOC-A::v1::c001"], "rewrite": "none", "sentences": null, "llm_error": null, "ms": {},
        "versions": {"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": null, "embedding": null, "data": null, "policy": {}}}';
    v_picked text[];
    v_want jsonb;
BEGIN
    INSERT INTO public.answer_run SELECT 'qa-' || repeat(n::text, 32), now() - interval '100 days', v_run FROM generate_series(1, 3) n;
    INSERT INTO public.answer_feedback (query_text, feedback_type, trace_id, evidence_label, labeled_at) VALUES
        ('old', 'like', 'qa-' || repeat('1', 32), 'partial', now() - interval '1 day'), ('new', 'like', 'qa-' || repeat('1', 32), 'sufficient', now()), ('unlabeled', 'like', 'qa-' || repeat('2', 32), NULL, NULL);
    IF EXISTS (SELECT FROM public.fn_training_answers()) THEN RAISE EXCEPTION 'contract 20261228_06: answers were given while it is off'; END IF;
    INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('training_data', '{"enabled": true}');
    IF (SELECT array_agg(question || ' ' || evidence_label) FROM public.fn_training_answers()) IS DISTINCT FROM ARRAY['new sufficient'] THEN
        RAISE EXCEPTION 'contract 20261228_06: each labeled answer once, with the newest label';
    END IF;
    IF (SELECT to_jsonb(t)::text ~ 'DOC-|qa-' FROM public.fn_training_answers() t) THEN RAISE EXCEPTION 'contract 20261228_06: a chunk or an answer is named'; END IF;
    IF (SELECT levels FROM public.fn_training_answers()) IS DISTINCT FROM ARRAY['C', NULL] THEN RAISE EXCEPTION 'contract 20261228_06: the grades then and now, null for a missing document'; END IF;
    FOR v_picked, v_want IN VALUES (NULL::text[], '[null, null]'::jsonb), ('{}', '[false, false]'), (ARRAY['DOC-B::v1::c001'], '[null, true]'), (ARRAY['GONE::v1::c001'], '[null, null]') LOOP
        UPDATE public.answer_feedback SET useful_chunk_ids = v_picked WHERE query_text = 'new';
        IF (SELECT jsonb_path_query_array(candidates, '$[*].useful') FROM public.fn_training_answers()) IS DISTINCT FROM v_want THEN
            RAISE EXCEPTION 'contract 20261228_06: picked % must teach %', v_picked, v_want;
        END IF;
    END LOOP;
    IF (SELECT golden FROM public.fn_training_answers()) IS DISTINCT FROM false THEN RAISE EXCEPTION 'contract 20261228_06: golden without a candidate'; END IF;
    INSERT INTO public.answer_feedback (query_text, feedback_type, is_golden_candidate) VALUES ('new', 'like', true);
    IF (SELECT golden FROM public.fn_training_answers()) IS DISTINCT FROM true THEN RAISE EXCEPTION 'contract 20261228_06: a question that is measured with'; END IF;
    IF public.fn_purge_answer_runs() <> 2 THEN RAISE EXCEPTION 'contract 20261228_06: the unlabeled answers must go'; END IF;
    IF (SELECT count(*) FROM public.answer_run) <> 1 THEN RAISE EXCEPTION 'contract 20261228_06: the labeled answer must stay'; END IF;
    UPDATE public.system_setting SET setting_value = '{"enabled": false}' WHERE setting_key = 'training_data';
    IF public.fn_purge_answer_runs() <> 1 THEN RAISE EXCEPTION 'contract 20261228_06: switched off, it must go'; END IF;
END;
$$;
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_06: a non-owner applied the migration'
    exit 1
fi
grep -F 'The training data check requires public.system_setting to be owned by the migration role' <<<"$output"

# 4. Second execution changes nothing. The undo gives the purge of 20261226_04 back; the migration after it gives the same objects.
before=$(catalog)
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
{ echo 'BEGIN;'; as_owner "$undo_file"; printf '\nCOMMIT;\n'; } | psql_fixture
undone=$(psql_fixture -c "SELECT md5(prosrc), proacl FROM pg_proc WHERE oid = 'public.fn_purge_answer_runs()'::regprocedure")
{ echo 'BEGIN;'; as_owner infra/database/migrations/v2.1/20261226_04_answer_record.sql; printf '\n'; echo "SELECT md5(prosrc), proacl FROM pg_proc WHERE oid = 'public.fn_purge_answer_runs()'::regprocedure;"; echo 'ROLLBACK;'; } | psql_fixture 2>/dev/null | grep -Fx "$undone"
{ echo 'BEGIN;'; as_owner "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"

# The undo of 04 waits for the undo of this one: alone it would leave a purge that fails every night.
if output=$({ echo 'BEGIN;'; as_owner infra/database/proposals/v2.4/answer-label.rollback.sql; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261228_06: 04 was undone first'
    exit 1
fi
grep -F 'Undo 20261228_06 first' <<<"$output"
{ echo 'BEGIN;'; as_owner "$undo_file"; as_owner infra/database/proposals/v2.4/answer-label.rollback.sql; printf '\nSELECT public.fn_purge_answer_runs();\nROLLBACK;\n'; } | psql_fixture > /dev/null
test "$(catalog)" = "$before"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261228_06 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261228_06 training_data check, answers without who and when, labeled answers kept while on, grants, owner gate, idempotent, undo\n'
