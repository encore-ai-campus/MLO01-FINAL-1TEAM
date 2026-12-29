#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261226_04_answer_record.sql"
rollback_file="infra/database/proposals/v2.4/answer-record.rollback.sql"
# SHA-256 of the v21_guard_audit_action() body in $mig_file; apps/rag_shared/db_contract_v24.py accepts it next to the older ones.
new_digest=530646f00a9f9f57ed7176996b25412e075d735fa03439948b764c179fee0e65
old_digest=1c67be48753ace9cb6fbe14cd955da9df164e829d8792795665e3665272e82b5
guard_digest() { psql_fixture -c "SELECT encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') FROM pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef"; }

ours="'fn_is_qa_answer', 'fn_is_number_map', 'fn_is_answer_run', 'fn_take_answer_pending', 'fn_link_pending_feedback', 'fn_purge_answer_runs', 'fn_purge_answer_pending'"
catalog() {
    psql_fixture -c "SELECT p.proname, p.proowner, p.proacl, p.prosecdef, p.proconfig, encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ($ours) ORDER BY p.proname"
    psql_fixture -c "SELECT relname, relkind, relowner, relacl FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname ~ '^(idx_)?answer_(run|pending)' ORDER BY relname"
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname LIKE 'chk\\_answer\\_%' OR conname = 'chk_system_setting_answer_record' ORDER BY conname, conrelid::regclass::text"
}
# Everything else in the schema: owners, grants, columns, constraints, functions and triggers. The undo file must bring it back.
others() {
    psql_fixture <<SQL
SELECT md5(string_agg(line, E'\n' ORDER BY line)) FROM (
    SELECT 'table ' || relname || relowner || coalesce(relacl::text, '-') AS line FROM pg_class
     WHERE relnamespace = 'public'::regnamespace AND relname !~ '^(idx_)?answer_(run|pending)'
    UNION ALL SELECT 'column ' || attrelid::regclass || attname || atttypid::regtype || attnotnull || coalesce(attacl::text, '-') FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
     WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND attnum > 0 AND NOT attisdropped AND c.relname !~ '^answer_(run|pending)'
       AND NOT (c.relname ~ '^answer_feedback' AND attname = 'trace_id')
    UNION ALL SELECT 'constraint ' || conrelid::regclass || conname || pg_get_constraintdef(oid) || convalidated FROM pg_constraint
     WHERE connamespace = 'public'::regnamespace AND conrelid::regclass::text !~ '^answer_(run|pending)' AND conname NOT IN ('chk_answer_feedback_trace_id', 'chk_system_setting_answer_record')
    UNION ALL SELECT 'function ' || oid::regprocedure || proowner || coalesce(proacl::text, '-') || prosecdef || md5(prosrc) FROM pg_proc
     WHERE pronamespace = 'public'::regnamespace AND proname NOT IN ($ours) AND proname <> 'v21_guard_audit_action'
    UNION ALL SELECT 'trigger ' || pg_get_triggerdef(oid) || tgenabled::text FROM pg_trigger WHERE NOT tgisinternal) AS all_lines
SQL
}

# 1. Guard, owners and grants. rag_app may only insert, rag_batch may only purge, and no service account reads the tables.
test "$(guard_digest)" = "$new_digest"
test "$(psql_fixture -c "SELECT string_agg(r || ' ' || t || ' ' || p, ',' ORDER BY r, t, p) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r, unnest(ARRAY['answer_run', 'answer_pending', 'answer_pending_feedback']) t, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN']) p WHERE has_table_privilege(r, 'public.' || t, p)")" = 'rag_app answer_pending INSERT,rag_app answer_pending_feedback INSERT,rag_app answer_run INSERT'
test "$(psql_fixture -c "SELECT string_agg(r || ' ' || p.proname, ',' ORDER BY r, p.proname) FROM pg_proc p, unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ($ours) AND has_function_privilege(r, p.oid, 'EXECUTE')")" = 'rag_app fn_is_answer_run,rag_app fn_is_number_map,rag_app fn_is_qa_answer,rag_app fn_link_pending_feedback,rag_app fn_take_answer_pending,rag_batch fn_purge_answer_pending,rag_batch fn_purge_answer_runs'
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND prosecdef = (p.proname ~ '^fn_(take|link|purge)') AND NOT EXISTS (SELECT FROM aclexplode(proacl) a WHERE a.grantee = 0)")" = 7

# 2. What each account can write. Shared by the steps below: two valid records and a probe that reports the error code.
helpers=$(cat <<'SQL'
CREATE FUNCTION pg_temp.tid(n int) RETURNS text LANGUAGE sql AS $f$ SELECT 'qa-' || lpad(n::text, 32, '0') $f$;
CREATE FUNCTION pg_temp.event(n int, p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('trace_id', pg_temp.tid(n), 'answered_at', '2026-12-26T09:00:00.000+09:00', 'result', 'answered', 'llm', 'local',
        'docs', '[{"doc_id": "IT-FIN-008", "version_id": "00000000-0000-4000-8000-000000000024", "security_level": "A", "shown": true, "sent": true}]'::jsonb) || p_change
$f$;
CREATE FUNCTION pg_temp.run(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"attempts": [{"attempt_no": 0, "query": "question", "strategy": "hybrid", "is_fallback": true, "reason_codes": ["EMBEDDING_UNAVAILABLE"],
              "hits": {"keyword": 1, "vector": 0}, "ms": {"total": 12}, "judged": {"lacking": false, "chunks": 10, "pieces": [{"piece": "coverage", "value": 0.5, "min": 0.4}, {"piece": "cosine", "value": null, "min": 0.21}]},
              "candidates": [{"chunk_id": "IT-FIN-008::v1.2::c004", "grade": "A", "bm25": 1.5, "keyword_rank": 1, "rrf": 0.016}]}],
             "evidence": ["IT-FIN-008::v1.2::c004"], "rewrite": "none", "sentences": {"written": 1, "kept": 1}, "llm_error": null, "ms": {"total": 900},
             "versions": {"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": "v2.3", "embedding": "m", "data": null, "policy": {"qa_history": 2}}}'::jsonb || p_change
$f$;
CREATE FUNCTION pg_temp.versions(p_change jsonb) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT pg_temp.run(jsonb_build_object('versions', pg_temp.run() -> 'versions' || p_change))
$f$;
CREATE FUNCTION pg_temp.attempt(p_change jsonb) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT pg_temp.run(jsonb_build_object('attempts', jsonb_build_array(pg_temp.run() #> '{attempts,0}' || p_change)))
$f$;
CREATE FUNCTION pg_temp.pieces(p_pieces jsonb) RETURNS jsonb LANGUAGE sql AS $f$
    SELECT pg_temp.attempt(jsonb_build_object('judged', jsonb_build_object('lacking', false, 'chunks', 5, 'pieces', p_pieces)))
$f$;
CREATE FUNCTION pg_temp.expect(p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261226_04 [%]: expected [%], got [%]', p_sql, p_want, v_got;
    END IF;
END;
$f$;
SQL
)
psql_fixture <<SQL
BEGIN;
$helpers
CREATE FUNCTION pg_temp.audit(p_event jsonb, p_want text, p_actor text DEFAULT '''00000000-0000-4000-8000-000000000021''', p_target text DEFAULT 'NULL') RETURNS void LANGUAGE sql AS \$f\$
    SELECT pg_temp.expect(format('INSERT INTO public.auth_audit_log (action, actor_user_id, target_user_id, detail_json) VALUES (''qa_answer'', %s, %s, %L)', p_actor, p_target, p_event), p_want)
\$f\$;
CREATE FUNCTION pg_temp.record(p_run jsonb, p_want text) RETURNS void LANGUAGE sql AS \$f\$
    SELECT pg_temp.expect(format('INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (%L, now(), %L)', pg_temp.tid(1), p_run), p_want)
\$f\$;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (''doc_upload'', ''{}'')', '');
SELECT pg_temp.audit(pg_temp.event(1), '42501');
SELECT pg_temp.expect('INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (''x'', now(), ''{}'')', '42501');
SET LOCAL ROLE rag_batch;
SELECT pg_temp.expect('INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (''x'', now(), ''{}'')', '42501');
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (''policy_update'', ''{}'')', '');
SELECT pg_temp.expect('INSERT INTO public.auth_audit_log (action, detail_json) VALUES (''doc_upload'', ''{}'')', '42501');
SELECT pg_temp.expect('SELECT FROM public.answer_run', '42501'), pg_temp.expect('SELECT FROM public.answer_pending', '42501'),
       pg_temp.expect('SELECT FROM public.answer_pending_feedback', '42501'), pg_temp.expect('DELETE FROM public.answer_pending_feedback', '42501'),
       pg_temp.expect('INSERT INTO public.answer_pending_feedback (trace_id, feedback_id, created_at, user_id) VALUES (''question'', gen_random_uuid(), now(), ''00000000-0000-4000-8000-000000000021'')', '23514'),
       pg_temp.expect('DELETE FROM public.answer_pending', '42501'), pg_temp.expect('UPDATE public.answer_run SET run = run', '42501');
SELECT pg_temp.audit(v, '') FROM (VALUES
    (pg_temp.event(1)), (pg_temp.event(1, '{"docs": [], "llm": "none", "result": "insufficient"}')), (pg_temp.event(1, '{"llm": "remote", "result": "fallback"}')), (pg_temp.event(1, '{"result": "failed"}')),
    (jsonb_set(pg_temp.event(1), '{docs,0,security_level}', 'null'))) AS ok(v);
SELECT pg_temp.audit(pg_temp.event(1), '23514', 'NULL'), pg_temp.audit(pg_temp.event(1), '23514', p_target => '''00000000-0000-4000-8000-000000000021''');
SELECT pg_temp.audit(v, '23514') FROM (VALUES
    ('null'::jsonb), ('[]'), ('{}'), (pg_temp.event(1) - 'llm'), (pg_temp.event(1, '{"question": "x"}')), (pg_temp.event(1, '{"trace_id": "qa-1"}')),
    (pg_temp.event(1, '{"answered_at": "2026-12-26T00:00:00.000Z"}')), (pg_temp.event(1, '{"result": "ok"}')), (pg_temp.event(1, '{"llm": true}')), (pg_temp.event(1, '{"llm": "external"}')),
    (pg_temp.event(1, '{"docs": {}}')), (pg_temp.event(1, '{"docs": [1]}')), (jsonb_set(pg_temp.event(1), '{docs,0,title}', '"x"')),
    (jsonb_set(pg_temp.event(1), '{docs,0,shown}', '1')), (jsonb_set(pg_temp.event(1), '{docs,0,security_level}', '"E"')),
    (pg_temp.event(1) #- '{docs,0,sent}'), (jsonb_set(pg_temp.event(1), '{docs,0,version_id}', '"v1.2"')),
    (jsonb_set(pg_temp.event(1), '{docs,0,doc_id}', '"what was asked"')), (jsonb_set(pg_temp.event(1), '{docs,0,doc_id}', '"it-fin-008"')),
    (jsonb_set(pg_temp.event(1), '{docs,0,doc_id}', to_jsonb(repeat('X', 65))))) AS bad(v);
SELECT pg_temp.record(v, '') FROM (VALUES
    (pg_temp.run()), (pg_temp.run('{"attempts": [], "evidence": [], "sentences": null, "llm_error": "LLM_TIMEOUT"}')), (pg_temp.attempt('{"candidates": [], "reason_codes": []}')),
    (pg_temp.attempt('{"judged": {"lacking": true, "chunks": 5, "pieces": []}, "ms": {"a_new_step": 1}}')),
    (pg_temp.pieces('[{"piece": "coverage_min", "value": 0.3, "min": 0.55}, {"piece": "multi_hop", "value": true, "min": null}, {"piece": "coverage_min", "value": 0.3, "min": 0.25}]')),
    (pg_temp.versions('{"data": "2026-12-26T09:00:00+09:00"}')), (pg_temp.versions('{"data": "2026-12-26T09:00:00.000001+09:00"}')),
    (pg_temp.versions('{"dictionary": null, "embedding": null}')), (pg_temp.versions(jsonb_build_object('embedding', repeat('x', 200))))) AS ok(v);
SELECT pg_temp.record(v, '23514') FROM (VALUES
    ('null'::jsonb), ('{}'), (pg_temp.run() - 'versions'), (pg_temp.run('{"user_id": "x"}')), (pg_temp.run('{"attempts": {}}')), (pg_temp.run('{"evidence": "x"}')),
    (pg_temp.run('{"rewrite": "the rewritten question"}')), (pg_temp.run('{"llm_error": "why it failed"}')), (pg_temp.run('{"ms": {"total": "x"}}')),
    (pg_temp.run('{"versions": {}}')), (pg_temp.run('{"versions": null}')), (pg_temp.run() #- '{versions,data}'), (pg_temp.versions('{"question": "x"}')), (pg_temp.versions('{"user_id": null}')),
    (pg_temp.versions('{"policy": {"x": "y"}}')), (pg_temp.versions('{"policy": null}')), (pg_temp.versions('{"policy": "x"}')), (pg_temp.versions('{"code": 1}')), (pg_temp.versions('{"code": {"x": 1}}')),
    (pg_temp.versions(jsonb_build_object('embedding', repeat('x', 201)))),
    (pg_temp.versions('{"code": "what was asked"}')), (pg_temp.versions('{"prompt": "what was asked"}')), (pg_temp.versions('{"dictionary": "what was asked"}')),
    (pg_temp.versions('{"embedding": "what was asked"}')), (pg_temp.versions('{"data": "what was asked"}')), (pg_temp.versions('{"code": null}')), (pg_temp.versions('{"prompt": null}')),
    (pg_temp.versions('{"code": "0123456789ABCDEF"}')), (pg_temp.versions('{"data": "2026-12-26T00:00:00Z"}')), (pg_temp.versions('{"dictionary": ""}')),
    (pg_temp.run('{"evidence": ["what was asked"]}')), (pg_temp.run('{"evidence": ["IT-FIN-008::v1.2"]}')), (pg_temp.attempt('{"candidates": [{"chunk_id": "what was asked", "grade": "A"}]}')),
    (pg_temp.attempt('{"text": "x"}')), (pg_temp.attempt('{"query": "what was asked"}')), (pg_temp.attempt('{"reason_codes": ["what was asked"]}')),
    (pg_temp.attempt('{"judged": {"lacking": false, "pieces": []}}')), (pg_temp.attempt('{"judged": {"lacking": false, "chunks": "10", "pieces": []}}')),
    (pg_temp.pieces('{}')), (pg_temp.pieces('["x"]')), (pg_temp.pieces('[{"piece": "a", "value": 1}]')), (pg_temp.pieces('[{"piece": "a", "value": "x", "min": 1}]')),
    (pg_temp.pieces('[{"piece": "a", "value": 1, "min": true}]')), (pg_temp.pieces('[{"piece": "what was asked", "value": 1, "min": 1}]')),
    (pg_temp.pieces('[{"piece": "a", "value": 1, "min": 1, "text": "x"}]')), (pg_temp.attempt('{"candidates": [{"chunk_id": "IT-FIN-008::v1.2::c004", "grade": "A", "text": "x"}]}')),
    (pg_temp.attempt('{"candidates": [{"grade": "A"}]}'))) AS bad(v);
SELECT pg_temp.expect(format('INSERT INTO public.answer_run (trace_id, answered_at, run) VALUES (''question'', now(), %L)', pg_temp.run()), '23514');
SELECT pg_temp.expect(format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''answer_record'', %L)', v), w) FROM (VALUES
    ('{"mode": "all", "pending_hours": 1, "keep_days": 7}', ''), ('{"mode": "off", "pending_hours": 168, "keep_days": 365}', ''),
    ('{"mode": "feedback_only", "pending_hours": 24, "keep_days": 90}', ''), ('{"mode": "all", "pending_hours": 0, "keep_days": 90}', '23514'),
    ('{"mode": "all", "pending_hours": 169, "keep_days": 90}', '23514'), ('{"mode": "all", "pending_hours": 24, "keep_days": 6}', '23514'),
    ('{"mode": "all", "pending_hours": 24, "keep_days": 366}', '23514'), ('{"mode": "some", "pending_hours": 24, "keep_days": 90}', '23514'),
    ('{"mode": "all", "pending_hours": 24}', '23514'), ('{"mode": "all", "pending_hours": 24, "keep_days": 90, "typo": 1}', '23514'),
    ('{"mode": "all", "pending_hours": "24", "keep_days": 90}', '23514'), ('null', '23514')) AS s(v, w);
ROLLBACK;
SQL

# 3. Taking, linking and purging pending rows: only the same person, only within pending_hours; the setting is read each time.
psql_fixture <<SQL
BEGIN;
$helpers
CREATE FUNCTION pg_temp.want(p_what text, p_got text, p_want text) RETURNS void LANGUAGE plpgsql AS \$f\$
BEGIN
    IF p_got IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261226_04 %: expected [%], got [%]', p_what, p_want, p_got;
    END IF;
END;
\$f\$;
INSERT INTO public.user_account (user_id, login_id, email, name) VALUES ('00000000-0000-4000-8000-0000000e0401', 'reader', 'reader@example.invalid', 'reader'),
    ('00000000-0000-4000-8000-0000000e0402', 'other', 'other@example.invalid', 'other');
-- Two reports of the reader came before answer 21 was saved, one of somebody else for it and one of the reader for answer 22.
CREATE TEMP TABLE reports AS SELECT n, gen_random_uuid() AS feedback_id, now() - make_interval(secs => n) AS created_at, who::uuid AS user_id, answer FROM (VALUES
    (1, '00000000-0000-4000-8000-0000000e0401', 21), (2, '00000000-0000-4000-8000-0000000e0401', 21),
    (3, '00000000-0000-4000-8000-0000000e0402', 21), (4, '00000000-0000-4000-8000-0000000e0401', 22)) AS r(n, who, answer);
GRANT SELECT ON reports TO rag_app;
SET LOCAL ROLE rag_app;
INSERT INTO public.answer_pending (trace_id, user_id, ip_address, answered_at, event, run)
SELECT pg_temp.tid(n), '00000000-0000-4000-8000-0000000e0401', '192.0.2.1', now() - age, pg_temp.event(n), pg_temp.run()
FROM (VALUES (1, interval '23 hours'), (2, interval '25 hours'), (3, interval '1 minute'), (4, interval '2 hours')) AS p(n, age);
SELECT pg_temp.expect(format('INSERT INTO public.answer_pending (trace_id, user_id, answered_at, event, run) VALUES (%L, ''00000000-0000-4000-8000-0000000e0401'', now(), %L, %L)', pg_temp.tid(9), pg_temp.event(8), pg_temp.run()), '23514');
SELECT pg_temp.want('another person', (SELECT count(*)::text FROM public.fn_take_answer_pending(pg_temp.tid(1), '00000000-0000-4000-8000-000000000021')), '0');
SELECT pg_temp.want('too old', (SELECT count(*)::text FROM public.fn_take_answer_pending(pg_temp.tid(2), '00000000-0000-4000-8000-0000000e0401')), '0');
SELECT pg_temp.want('the reader', (SELECT string_agg(ip_address || (event ->> 'trace_id' = pg_temp.tid(1)) || (run = pg_temp.run()), ',') FROM public.fn_take_answer_pending(pg_temp.tid(1), '00000000-0000-4000-8000-0000000e0401')), '192.0.2.1truetrue');
SELECT pg_temp.want('only once', (SELECT count(*)::text FROM public.fn_take_answer_pending(pg_temp.tid(1), '00000000-0000-4000-8000-0000000e0401')), '0');
INSERT INTO public.answer_feedback (feedback_id, created_at, user_id, dept_code, knowledge_pack, query_text, feedback_type)
SELECT feedback_id, created_at, user_id, (SELECT min(dept_code) FROM public.department), 'it_service', 'x', 'like' FROM reports;
INSERT INTO public.answer_pending_feedback (trace_id, feedback_id, created_at, user_id) SELECT pg_temp.tid(answer), feedback_id, created_at, user_id FROM reports;
SELECT pg_temp.want('waiting reports', public.fn_link_pending_feedback(pg_temp.tid(21), '00000000-0000-4000-8000-0000000e0401')::text, '2');
SELECT pg_temp.want('linked once', public.fn_link_pending_feedback(pg_temp.tid(21), '00000000-0000-4000-8000-0000000e0401')::text, '0');
SELECT pg_temp.want('only the same person and answer', (SELECT string_agg(r.n::text, ',' ORDER BY r.n) FROM reports r JOIN public.answer_feedback f USING (feedback_id) WHERE f.trace_id = pg_temp.tid(21)), '1,2');
RESET ROLE;
SELECT pg_temp.want('the others still wait', (SELECT count(*)::text FROM public.answer_pending_feedback), '2');
UPDATE public.answer_pending_feedback SET created_at = now() - interval '25 hours' WHERE trace_id = pg_temp.tid(21);
SET LOCAL ROLE rag_app;
INSERT INTO public.answer_run (trace_id, answered_at, run)
SELECT pg_temp.tid(n), now() - make_interval(days => days), pg_temp.run() FROM (VALUES (11, 6), (12, 8), (13, 89), (14, 91)) AS r(n, days);
SET LOCAL ROLE rag_batch;
SELECT pg_temp.want('defaults', public.fn_purge_answer_pending() || ',' || public.fn_purge_answer_runs(), '2,1');
SET LOCAL ROLE rag_app;
INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('answer_record', '{"mode": "feedback_only", "pending_hours": 1, "keep_days": 7}');
SELECT pg_temp.want('shorter setting', (SELECT count(*)::text FROM public.fn_take_answer_pending(pg_temp.tid(4), '00000000-0000-4000-8000-0000000e0401')), '0');
SET LOCAL ROLE rag_batch;
SELECT pg_temp.want('company values', public.fn_purge_answer_pending() || ',' || public.fn_purge_answer_runs(), '1,2');
SET LOCAL ROLE rag_app;
UPDATE public.system_setting SET setting_value = '{"mode": "off", "pending_hours": 1, "keep_days": 7}' WHERE setting_key = 'answer_record';
SET LOCAL ROLE rag_batch;
SELECT pg_temp.want('off', public.fn_purge_answer_pending() || ',' || public.fn_purge_answer_runs(), '2,0');
ROLLBACK;
SQL

# 4. Second execution as rag_db_migrator changes nothing. The undo file brings back everything but the answer_feedback column.
before=$(catalog) rest=$(others)
as_migrator() { { printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$@"; printf '\nCOMMIT;\n'; } | psql_fixture; }
as_migrator "$mig_file"
test "$(catalog)" = "$before"
test "$(others)" = "$rest"
as_migrator "$rollback_file" "$rollback_file"
test "$(guard_digest)" = "$old_digest"
test -z "$(psql_fixture -c "SELECT proname FROM pg_proc WHERE proname IN ($ours) UNION ALL SELECT relname FROM pg_class WHERE relname ~ '^(idx_)?answer_(run|pending)' UNION ALL SELECT conname FROM pg_constraint WHERE conname = 'chk_system_setting_answer_record'")"
test "$(others)" = "$rest"
as_migrator "$mig_file"
test "$(catalog)" = "$before"
test "$(others)" = "$rest"
test "$(guard_digest)" = "$new_digest"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_answer_record;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('answer_record', '\"marker_value_4b8e\"');"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261226_04: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: answer_record.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261226_04: the migration error printed the stored value'
    exit 1
fi

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261226_04 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261226_04 qa_answer only from rag_app with the agreed items, answer records without text or user, pending rows only for their reader, waiting reports linked only to their person, purge, the undo file, idempotent\n'
