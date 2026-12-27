-- Changing the embedding model rewrites the vector of every chunk, and going back within three days puts the old ones back.
-- rag_pipeline lost the direct UPDATE of embedding together with content in v2.4: an unaudited rewrite of the text was the danger
-- (16th reply, 4 #9). This function changes the one column embedding and nothing else, so the text, tsv and concepts stay as they are.
-- It answers only while the swap record (pipeline_checkpoint 'embedding-swap', written by python -m rag_pipeline.embedding_swap) says
-- that vectors are being rewritten. At any other time a changed vector would only move search results.
-- p_kind: 'documents' = chunk and chunk_history (a version may move between them while the swap runs), 'laws' = law_chunk.
-- Returns the number of chunks changed; the caller compares it with what it sent. The caller holds the document rows.
-- Release order: this increment, then PIPE. An older application is not affected. Safe to run twice.
-- Undo: proposals/v2.4/embedding-swap.rollback.sql, only while no swap is under way.

DO $embedding_swap_contract$
BEGIN
    IF EXISTS (
        SELECT FROM unnest(ARRAY['public.chunk', 'public.chunk_history', 'public.law_chunk', 'public.pipeline_checkpoint']::regclass[]) AS t(oid)
        JOIN pg_catalog.pg_class c ON c.oid = t.oid WHERE c.relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The embedding swap requires the chunk tables and pipeline_checkpoint to be owned by the migration role';
    END IF;
END;
$embedding_swap_contract$;

CREATE OR REPLACE FUNCTION public.fn_swap_embeddings(p_kind TEXT, p_ids TEXT[], p_embeddings public.halfvec[])
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_changed INTEGER;
    v_total INTEGER := 0;
BEGIN
    -- The lock keeps the swap from being closed between this check and the caller's commit.
    PERFORM FROM public.pipeline_checkpoint
      WHERE pipeline_name = 'embedding-swap' AND metadata_json->>'status' IN ('reembedding', 'restoring') FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No embedding swap is rewriting vectors' USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
    IF p_kind IS NULL OR p_kind NOT IN ('documents', 'laws') OR p_ids IS NULL OR p_embeddings IS NULL
       OR cardinality(p_ids) <> cardinality(p_embeddings) OR array_position(p_embeddings, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'One vector per chunk is required' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_kind = 'laws' THEN
        UPDATE public.law_chunk c SET embedding = t.embedding
          FROM unnest(p_ids, p_embeddings) AS t(id, embedding) WHERE c.law_chunk_id = t.id;
        GET DIAGNOSTICS v_total = ROW_COUNT;
    ELSE
        UPDATE public.chunk c SET embedding = t.embedding
          FROM unnest(p_ids, p_embeddings) AS t(id, embedding) WHERE c.chunk_id = t.id;
        GET DIAGNOSTICS v_changed = ROW_COUNT;
        UPDATE public.chunk_history c SET embedding = t.embedding
          FROM unnest(p_ids, p_embeddings) AS t(id, embedding) WHERE c.chunk_id = t.id;
        GET DIAGNOSTICS v_total = ROW_COUNT;
        v_total := v_total + v_changed;
    END IF;
    RETURN v_total;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_swap_embeddings(TEXT, TEXT[], public.halfvec[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_swap_embeddings(TEXT, TEXT[], public.halfvec[]) TO rag_pipeline;
