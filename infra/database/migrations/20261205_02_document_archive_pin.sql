-- Local v2.3 Stage 3 increment. Apply as owner in the disposable fixture.
BEGIN;

ALTER TABLE document_version
    ADD COLUMN chunk_archive_version_id text,
    ADD COLUMN chunk_archive_sha256 varchar(64),
    ADD CONSTRAINT chk_document_version_archive_pin CHECK (
        (chunk_archive_version_id IS NULL AND chunk_archive_sha256 IS NULL)
        OR (chunk_archive_uri IS NOT NULL AND chunk_archive_version_id IS NOT NULL
            AND btrim(chunk_archive_version_id) NOT IN ('', 'null')
            AND chunk_archive_sha256 IS NOT NULL AND chunk_archive_sha256 ~ '^[0-9a-f]{64}$')
    );

GRANT SELECT (chunk_archive_version_id, chunk_archive_sha256),
      UPDATE (chunk_archive_version_id, chunk_archive_sha256)
ON document_version TO rag_pipeline;

COMMIT;
