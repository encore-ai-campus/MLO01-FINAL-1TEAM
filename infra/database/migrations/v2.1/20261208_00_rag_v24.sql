-- v2.4 RAG schema expansion (v2.3 -> v2.4, 22nd reply / init_v2.4.sql).
-- Prerequisites before running as rag_db_migrator on the team sequence DB:
--   ALTER TABLE public.law_chunk OWNER TO rag_db_migrator;
--   ALTER FUNCTION public.update_updated_at_column() OWNER TO rag_db_migrator;
--   ALTER FUNCTION public.tsv_to_text(tsvector) OWNER TO rag_db_migrator;
-- Ontology data rows (53 concepts) are handled separately by migrate_ontology_v2.3.sql.

DO $gate$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = 'law_chunk'
          AND c.relowner = 'rag_db_migrator'::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.law_chunk before applying v2.4';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = 'update_updated_at_column'
          AND pg_catalog.pg_get_function_identity_arguments(p.oid) = ''
          AND p.proowner = 'rag_db_migrator'::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.update_updated_at_column() before applying v2.4';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = 'tsv_to_text'
          AND pg_catalog.pg_get_function_identity_arguments(p.oid) = 'tsvector'
          AND p.proowner = 'rag_db_migrator'::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role rag_db_migrator must own public.tsv_to_text(tsvector) before applying v2.4';
    END IF;
END;
$gate$;

ALTER TABLE public.document_version
    ADD COLUMN chunk_archive_version_id VARCHAR(128),
    ADD COLUMN chunk_archive_sha256 VARCHAR(64);

CREATE TABLE public.chunk_history (
    chunk_id VARCHAR(128) PRIMARY KEY,
    doc_id VARCHAR(64) NOT NULL REFERENCES public.document(doc_id) ON DELETE CASCADE,
    version_id UUID NOT NULL REFERENCES public.document_version(version_id) ON DELETE CASCADE,
    chunk_index INT NOT NULL,
    section_path TEXT NOT NULL,
    content TEXT NOT NULL,
    tsv TSVECTOR NOT NULL,
    embedding public.HALFVEC(1024) NOT NULL,
    concept_ids TEXT[] NOT NULL DEFAULT '{}',
    applied_dict_version VARCHAR(32) NOT NULL DEFAULT 'v1.0',
    moved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_chunk_history_doc_version ON public.chunk_history (doc_id, version_id);
CREATE INDEX idx_chunk_history_version_doc ON public.chunk_history (version_id, doc_id);
CREATE INDEX idx_chunk_history_dict_ver ON public.chunk_history (applied_dict_version);
CREATE INDEX idx_chunk_history_embedding_hnsw ON public.chunk_history USING hnsw (embedding public.halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);
CREATE INDEX idx_chunk_history_tsv_gin ON public.chunk_history USING gin (tsv);
CREATE INDEX idx_chunk_history_concepts_gin ON public.chunk_history USING gin (concept_ids);
CREATE INDEX idx_chunk_history_bm25 ON public.chunk_history USING bm25 (public.tsv_to_text(tsv))
    WITH (text_config = 'simple', k1 = 1.2, b = 0.75);

ALTER TABLE public.ontology_concept
    ALTER COLUMN dict_version SET DEFAULT 'v2.3',
    ALTER COLUMN schema_version SET DEFAULT 'v2.3';
ALTER TABLE public.ontology_relation_type
    ALTER COLUMN schema_version SET DEFAULT 'v2.3';

CREATE OR REPLACE FUNCTION public.fn_purge_doc_chunks(p_doc_id VARCHAR(64))
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_curr_ver_id UUID;
    v_keep_ids UUID[];
    v_del_hist INT := 0;
    v_del_curr INT := 0;
BEGIN
    SELECT d.current_version_id INTO v_curr_ver_id
    FROM public.document d
    WHERE d.doc_id = p_doc_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 0;
    END IF;

    SELECT COALESCE(ARRAY(
        SELECT dv.version_id
        FROM public.document_version dv
        WHERE dv.doc_id = p_doc_id
          AND dv.version_status = 'archived'
          AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id)
        ORDER BY public.fn_parse_doc_version_key(dv.doc_version) DESC, dv.created_at DESC
        LIMIT 5
    ), ARRAY[]::UUID[]) INTO v_keep_ids;

    DELETE FROM public.chunk_history ch
    USING public.document_version dv
    WHERE ch.version_id = dv.version_id
      AND dv.doc_id = p_doc_id
      AND ch.doc_id = p_doc_id
      AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id)
      AND (
          dv.version_status = 'rejected'
          OR (
              dv.version_status = 'archived'
              AND NOT (dv.version_id = ANY(v_keep_ids))
              AND dv.created_at < NOW() - INTERVAL '3 years'
              AND dv.chunk_archive_uri IS NOT NULL
              AND dv.chunk_archive_version_id IS NOT NULL
              AND dv.chunk_archive_sha256 IS NOT NULL
          )
      );
    GET DIAGNOSTICS v_del_hist = ROW_COUNT;

    DELETE FROM public.chunk c
    USING public.document_version dv
    WHERE c.version_id = dv.version_id
      AND dv.doc_id = p_doc_id
      AND c.doc_id = p_doc_id
      AND dv.version_status = 'rejected'
      AND (v_curr_ver_id IS NULL OR dv.version_id <> v_curr_ver_id);
    GET DIAGNOSTICS v_del_curr = ROW_COUNT;

    RETURN v_del_hist + v_del_curr;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_redact_offboarded_chunk(
    p_chunk_id VARCHAR(128),
    p_redacted_content TEXT,
    p_new_tsv TSVECTOR,
    p_new_embedding public.HALFVEC(1024)
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE public.chunk c
       SET content = p_redacted_content,
           tsv = p_new_tsv,
           embedding = p_new_embedding
      FROM public.document_version dv
     WHERE c.chunk_id = p_chunk_id
       AND c.version_id = dv.version_id
       AND dv.pii_purged_at IS NOT NULL;

    IF FOUND THEN
        RETURN TRUE;
    END IF;

    UPDATE public.chunk_history ch
       SET content = p_redacted_content,
           tsv = p_new_tsv,
           embedding = p_new_embedding
      FROM public.document_version dv
     WHERE ch.chunk_id = p_chunk_id
       AND ch.version_id = dv.version_id
       AND dv.pii_purged_at IS NOT NULL;

    RETURN FOUND;
END;
$$;

REVOKE ALL ON FUNCTION public.update_updated_at_column() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_parse_doc_version_key(TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tsv_to_text(TSVECTOR) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_block_grade_a_semantic_leak() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_sync_doc_acl_to_semantics() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_guard_pipeline_job_insert() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_purge_doc_chunks(VARCHAR) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_redact_offboarded_version(UUID, TEXT, VARCHAR, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_redact_offboarded_chunk(VARCHAR, TEXT, TSVECTOR, public.HALFVEC) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_ensure_next_quarter_partitions() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.fn_detach_archived_partition(TEXT, TEXT) FROM PUBLIC;

REVOKE ALL ON public.chunk_history FROM PUBLIC, rag_app, rag_pipeline, rag_batch;
GRANT SELECT ON public.chunk_history TO rag_app;
GRANT SELECT, INSERT, DELETE ON public.chunk_history TO rag_pipeline;
GRANT SELECT, MAINTAIN ON public.chunk_history TO rag_batch;

GRANT DELETE ON public.chunk TO rag_pipeline;
REVOKE UPDATE ON public.chunk, public.chunk_history, public.law_chunk FROM rag_pipeline;
GRANT UPDATE (tsv, concept_ids, applied_dict_version) ON public.chunk, public.chunk_history TO rag_pipeline;
GRANT UPDATE (tsv) ON public.law_chunk TO rag_pipeline;

GRANT EXECUTE ON FUNCTION public.fn_parse_doc_version_key(TEXT) TO rag_app, rag_pipeline, rag_batch;
GRANT EXECUTE ON FUNCTION public.tsv_to_text(TSVECTOR) TO rag_app, rag_pipeline, rag_batch;
GRANT EXECUTE ON FUNCTION public.fn_redact_offboarded_version(UUID, TEXT, VARCHAR, TEXT) TO rag_pipeline;
GRANT EXECUTE ON FUNCTION public.fn_redact_offboarded_chunk(VARCHAR, TEXT, TSVECTOR, public.HALFVEC) TO rag_pipeline;
GRANT EXECUTE ON FUNCTION public.fn_purge_doc_chunks(VARCHAR) TO rag_batch;
GRANT EXECUTE ON FUNCTION public.fn_ensure_next_quarter_partitions() TO rag_batch;
GRANT EXECUTE ON FUNCTION public.fn_detach_archived_partition(TEXT, TEXT) TO rag_batch;
