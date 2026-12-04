-- Install in the disposable Stage 3 fixture only. The received function remains unchanged.
BEGIN;
REVOKE EXECUTE ON FUNCTION public.fn_purge_doc_chunks(varchar) FROM PUBLIC, rag_batch;

CREATE FUNCTION public.fn_local_purge_archived_chunks(p_doc_id varchar)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    current_id uuid;
    previous_id uuid;
    candidate record;
    blocked boolean := false;
BEGIN
    SELECT current_version_id INTO current_id FROM public.document
    WHERE doc_id = p_doc_id FOR UPDATE;
    -- The received function retains one archive with a NULL pointer; the contract retains two.
    IF current_id IS NULL THEN
        RETURN 0;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM public.document_version WHERE version_id=current_id AND doc_id=p_doc_id) THEN
        RETURN 0;
    END IF;

    SELECT old.version_id INTO previous_id
    FROM public.document_version old JOIN public.document_version curr ON curr.version_id=current_id
    WHERE old.doc_id=p_doc_id AND old.version_status='archived'
      AND public.fn_parse_doc_version_key(old.doc_version) < public.fn_parse_doc_version_key(curr.doc_version)
    ORDER BY public.fn_parse_doc_version_key(old.doc_version) DESC, old.created_at DESC
    LIMIT 1;

    -- Lock every version the received function can delete from, in a stable order.
    FOR candidate IN
        SELECT v.pii_purged_at,
               (v.chunk_archive_uri IS NOT NULL
                 AND (v.chunk_archive_version_id IS NULL OR v.chunk_archive_sha256 IS NULL)) AS unpinned
        FROM public.document_version v
        WHERE v.doc_id=p_doc_id AND v.version_id <> current_id
          AND v.version_id IS DISTINCT FROM previous_id
          AND (v.version_status='rejected' OR (v.version_status='archived' AND v.chunk_archive_uri IS NOT NULL))
        ORDER BY v.version_id FOR UPDATE
    LOOP
        blocked := blocked OR candidate.pii_purged_at IS NOT NULL OR candidate.unpinned;
    END LOOP;

    IF blocked THEN
        RETURN 0;
    END IF;
    RETURN public.fn_purge_doc_chunks(p_doc_id);
END;
$$;

REVOKE EXECUTE ON FUNCTION public.fn_local_purge_archived_chunks(varchar) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_local_purge_archived_chunks(varchar) TO rag_batch;
COMMIT;
