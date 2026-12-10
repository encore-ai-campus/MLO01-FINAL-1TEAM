-- Document archive pin constraint and rag_pipeline column UPDATE grants on top of v2.4 (22nd reply 5-1, 5-3).
-- Columns chunk_archive_version_id (VARCHAR(128)) and chunk_archive_sha256 (VARCHAR(64)) are created by v2.4.
-- Table-level SELECT on public.document_version is already granted to rag_pipeline by schema-v2.1-roles.sql.

ALTER TABLE public.document_version
    ADD CONSTRAINT chk_document_version_archive_pin CHECK (
        (chunk_archive_version_id IS NULL AND chunk_archive_sha256 IS NULL)
        OR (chunk_archive_uri IS NOT NULL AND chunk_archive_version_id IS NOT NULL
            AND btrim(chunk_archive_version_id) NOT IN ('', 'null')
            AND chunk_archive_sha256 IS NOT NULL AND chunk_archive_sha256 ~ '^[0-9a-f]{64}$')
    );

GRANT UPDATE (chunk_archive_version_id, chunk_archive_sha256)
ON public.document_version TO rag_pipeline;
