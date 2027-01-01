#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_01_embedding_swap.sql"
undo_file="infra/database/proposals/v2.4/embedding-swap.rollback.sql"
signature="public.fn_swap_embeddings(text,text[],public.halfvec[])"
asked="public.fn_stored_embedding_model()"

# 1. Only rag_pipeline may call it, it runs as its owner with a fixed search_path, and nobody gained UPDATE on a vector.
test "$(psql_fixture -c "SELECT string_agg(r, ',' ORDER BY r) FROM unnest(ARRAY['rag_app', 'rag_batch', 'rag_pipeline']) AS r WHERE has_function_privilege(r, '$signature', 'EXECUTE')")" = rag_pipeline
test "$(psql_fixture -c "SELECT prosecdef, proowner = (SELECT relowner FROM pg_class WHERE oid = 'public.chunk'::regclass), proconfig FROM pg_proc WHERE oid = '$signature'::regprocedure")" = 't|t|{"search_path=pg_catalog, pg_temp"}'
test "$(psql_fixture -c "SELECT count(*) FROM unnest(ARRAY['chunk', 'chunk_history', 'law_chunk']) AS t, unnest(ARRAY['rag_app', 'rag_batch', 'rag_pipeline']) AS r WHERE has_column_privilege(r, 'public.' || t, 'embedding', 'UPDATE')")" = 0
test "$(psql_fixture -c "SELECT string_agg(r, ',' ORDER BY r) FROM unnest(ARRAY['rag_app', 'rag_batch', 'rag_pipeline']) AS r WHERE has_function_privilege(r, '$asked', 'EXECUTE')")" = rag_app
test "$(psql_fixture -c "SELECT prosecdef, provolatile, proconfig FROM pg_proc WHERE oid = '$asked'::regprocedure")" = 't|s|{"search_path=pg_catalog, pg_temp"}'
test "$({
    printf '%s\n' 'BEGIN;' 'SET LOCAL ROLE rag_app;' 'SELECT count(*) FROM public.fn_stored_embedding_model();' 'RESET ROLE;'
    printf '%s\n' "INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('embedding-swap', '{\"status\": \"restoring\", \"current\": \"new\", \"old\": {\"reference_sha256\": \"a\"}, \"new\": {\"reference_sha256\": \"b\", \"name\": \"n\"}}');"
    printf '%s\n' 'SET LOCAL ROLE rag_app;' 'SELECT * FROM public.fn_stored_embedding_model();' 'RESET ROLE;'
    printf '%s\n' "UPDATE public.pipeline_checkpoint SET metadata_json = metadata_json || '{\"status\": \"closed\", \"current\": \"old\"}' WHERE pipeline_name = 'embedding-swap';"
    printf '%s\n' 'SET LOCAL ROLE rag_app;' 'SELECT * FROM public.fn_stored_embedding_model();' 'ROLLBACK;'
} | psql_fixture | paste -sd' ' -)" = '0 b|t a|f'

# 2. It answers only while vectors are being rewritten, changes the vector and nothing else, and refuses uneven input.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('swap-doc', 'swap', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash) VALUES ('00000000-0000-4000-8000-000000000031', 'swap-doc', 'v1', 'x', 'swap-hash');
INSERT INTO public.chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT 'swap-c1', 'swap-doc', '00000000-0000-4000-8000-000000000031', 1, 's', 'text', 'text'::tsvector, ('[1' || repeat(',0', 1023) || ']')::public.halfvec;
INSERT INTO public.chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT 'swap-c2', doc_id, version_id, 2, section_path, content, tsv, embedding FROM public.chunk WHERE chunk_id = 'swap-c1';
CREATE TEMP TABLE before_swap AS SELECT to_jsonb(c) - 'embedding' AS row FROM public.chunk c WHERE chunk_id = 'swap-c1';
SET LOCAL ROLE rag_pipeline;
DO $contract$
DECLARE
    v_new public.halfvec := ('[0,1' || repeat(',0', 1022) || ']')::public.halfvec;
    v_status TEXT;
BEGIN
    FOREACH v_status IN ARRAY ARRAY[NULL, 'preparing', 'backed_up', 'reembedded', 'finished', 'restored', 'closed'] LOOP
        IF v_status IS NOT NULL THEN
            INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('embedding-swap', jsonb_build_object('status', v_status))
            ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json;
        END IF;
        BEGIN
            PERFORM public.fn_swap_embeddings('documents', ARRAY['swap-c1'], ARRAY[v_new]);
            RAISE EXCEPTION 'contract 20261231_01: a vector changed while the status was %', v_status;
        EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
        END;
    END LOOP;
    UPDATE public.pipeline_checkpoint SET metadata_json = '{"status": "reembedding"}' WHERE pipeline_name = 'embedding-swap';
    IF public.fn_swap_embeddings('documents', ARRAY['swap-c1', 'swap-c2', 'swap-none'], ARRAY[v_new, v_new, v_new]) <> 2 THEN
        RAISE EXCEPTION 'contract 20261231_01: wrong number of chunks';
    END IF;
    BEGIN
        PERFORM public.fn_swap_embeddings('documents', ARRAY['swap-c1', 'swap-c2'], ARRAY[v_new]);
        RAISE EXCEPTION 'contract 20261231_01: uneven input was accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM public.fn_swap_embeddings('answers', ARRAY['swap-c1'], ARRAY[v_new]);
        RAISE EXCEPTION 'contract 20261231_01: an unknown kind was accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END;
$contract$;
RESET ROLE;
DO $contract$
BEGIN
    IF (SELECT row FROM before_swap) IS DISTINCT FROM (SELECT to_jsonb(c) - 'embedding' FROM public.chunk c WHERE chunk_id = 'swap-c1') THEN
        RAISE EXCEPTION 'contract 20261231_01: another column changed';
    END IF;
    IF (SELECT count(*) FROM (SELECT embedding FROM public.chunk WHERE chunk_id = 'swap-c1' UNION ALL SELECT embedding FROM public.chunk_history WHERE chunk_id = 'swap-c2') v
        WHERE embedding::text LIKE '[0,1,%') <> 2 THEN
        RAISE EXCEPTION 'contract 20261231_01: a vector did not change';
    END IF;
END;
$contract$;
ROLLBACK;
SQL

# 3. Undo, then apply twice.
test "$({
    printf '%s\n' 'BEGIN;' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$undo_file"
    printf '%s\n' "SELECT to_regprocedure('$signature') IS NULL AND to_regprocedure('$asked') IS NULL;"
    cat "$mig_file" "$mig_file"
    printf '%s\n' "SELECT has_function_privilege('rag_pipeline', '$signature', 'EXECUTE') AND has_function_privilege('rag_app', '$asked', 'EXECUTE');" 'ROLLBACK;'
} | psql_fixture 2>/dev/null | paste -sd' ' -)" = 't t'

# 4. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_01: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_01 vectors change only during a swap and only the vector, rag_pipeline only, rag_app learns only which model is stored, undo and apply twice, owner gate\n'
