#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261230_02_llm_term_access.sql"
undo_file="infra/database/proposals/v2.4/llm-term-access.rollback.sql"
body="SELECT md5(prosrc) FROM pg_proc WHERE oid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure;"

# 1. The term sync keeps its definer rights, owner, search_path and trigger, and no service role may call it.
test "$(psql_fixture -c "SELECT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND NOT EXISTS (SELECT FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) FROM pg_proc p WHERE oid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure")" = t
test "$(psql_fixture -c "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.document'::regclass AND tgname = 'trg_document_sync_semantics' AND tgenabled IN ('O', 'A') AND tgfoid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure")" = 1

test "$(psql_fixture -c "SELECT NOT prosecdef AND provolatile = 's' AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND NOT EXISTS (SELECT FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) FROM pg_proc p WHERE oid = 'public.fn_term_has_old_words(text,uuid)'::regprocedure")" = t

# 2. A document is opened to everyone after a new version: only terms with words of the old version, of another document or
#    of an unknown version stay with their readers, whoever made the term.
behavior=$(cat <<'SQL'
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('LLM-CONTRACT', 'fixture', 'official_policy', 'HR', 'B', ARRAY['HR']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash) VALUES
    ('00000000-0000-4000-8000-0000000e3001', 'LLM-CONTRACT', 'v1', '-', 'llm-1'), ('00000000-0000-4000-8000-0000000e3002', 'LLM-CONTRACT', 'v2', '-', 'llm-2');
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-0000000e3001' WHERE doc_id = 'LLM-CONTRACT';
INSERT INTO public.ontology_concept (concept_id, canonical_term, synonyms, description, source_doc_id, source_type, security_level, allowed_depts)
SELECT 'LLMC-' || n, 'llm contract ' || n, ARRAY['added word'], 'd', 'LLM-CONTRACT', t, 'B', ARRAY['HR'] FROM (VALUES ('new', 'llm_approved'), ('old', 'llm_approved'), ('pack', 'pack'), ('person', 'manual'), ('personold', 'manual'), ('personnew', 'manual'), ('unknown', 'llm_approved')) AS v(n, t);
INSERT INTO public.review_task (task_type, target_type, target_id, status, payload_json)
SELECT 'ontology_candidate', 'concept', 'llmc ' || n, 'approved', jsonb_build_object('op', 'create', 'origin', 'llm', 'source_version_id', '00000000-0000-4000-8000-0000000e300' || v, 'values', jsonb_build_object('concept_id', 'LLMC-' || n))
FROM (VALUES ('old', 1), ('new', 2)) AS c(n, v);
INSERT INTO public.review_task (task_type, target_type, target_id, status, payload_json)
SELECT 'dict_candidate', 'concept', 'LLMC-' || n, 'approved', jsonb_build_object('op', 'update', 'origin', 'llm', 'source_version_id', v, 'values', '{"synonyms": ["added word"]}'::jsonb, 'before', '{"synonyms": []}'::jsonb)
FROM (VALUES ('personold', '00000000-0000-4000-8000-0000000e3001'), ('personnew', '00000000-0000-4000-8000-0000000e3002'), ('unknown', NULL)) AS c(n, v);
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-0000000e3002' WHERE doc_id = 'LLM-CONTRACT';
UPDATE public.document SET security_level = 'C', allowed_depts = ARRAY['ALL_EMP'] WHERE doc_id = 'LLM-CONTRACT';
SELECT string_agg(substr(concept_id, 6) || security_level || is_active::int, ',' ORDER BY concept_id) FROM public.ontology_concept WHERE source_doc_id = 'LLM-CONTRACT';
SQL
)
test "$(printf 'BEGIN;\n%s\nROLLBACK;\n' "$behavior" | psql_fixture)" = 'newC1,oldB1,packC1,personC1,personnewC1,personoldB1,unknownB1'

# 3. Undo gives the behavior of 20261225_02 back; applying again twice gives this one, the same body each time.
test "$({
    printf '%s\n' 'BEGIN;' "$body" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$undo_file"
    printf '%s\n' 'RESET ROLE;' 'SAVEPOINT s;' "$behavior" 'ROLLBACK TO s;' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file" "$mig_file"
    printf '%s\n' "$body" 'ROLLBACK;'
} | psql_fixture | awk 'NR == 1 {first = $0; next} $0 == first {print "same"; next} {print}' | paste -sd' ' -)" = 'newC1,oldC1,packC1,personC1,personnewC1,personoldC1,unknownC1 same'
sed -n '/^CREATE OR REPLACE FUNCTION public.fn_sync_doc_acl_to_semantics/,/^\$sync\$;/p' infra/database/migrations/v2.1/20261225_02_scheduled_jobs.sql | diff - <(sed -e '1d' -e '/^DROP FUNCTION/d' "$undo_file")

# 4. A role that does not own the function is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261230_02: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261230_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261230_02 terms an LLM took from an old version are not widened, others follow the document, undo and apply again, owner gate, idempotent\n'
