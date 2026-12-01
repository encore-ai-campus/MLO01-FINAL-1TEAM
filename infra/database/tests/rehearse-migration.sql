-- Disposable CI only. Demonstrate mapping from a restored v1.12 snapshot.
BEGIN;
CREATE EXTENSION postgres_fdw;
CREATE SERVER restored_v112 FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (host '/var/run/postgresql', dbname 'rag_legacy_restore');
CREATE USER MAPPING FOR CURRENT_USER SERVER restored_v112 OPTIONS (user 'postgres');
CREATE SCHEMA legacy_fixture;
IMPORT FOREIGN SCHEMA public LIMIT TO (documents, document_versions, chunks)
    FROM SERVER restored_v112 INTO legacy_fixture;

-- v1.12 does not encode grade A. Unclassified ACLs must be reviewed before
-- any actual migration. These fixtures deliberately cover only D and B.
INSERT INTO document (doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,
                      allowed_depts,security_level,classification_method,is_admin_review_needed,
                      review_reason,is_discoverable,sync_quarter,last_verified_at,current_version_id,updated_at)
SELECT doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,
       CASE WHEN allowed_depts=ARRAY['PUBLIC'] THEN 'D'
            WHEN allowed_depts=ARRAY['ALL_EMP'] THEN 'C' ELSE 'B' END,
       classification_method,needs_admin_review,lower(review_reason),is_discoverable,sync_quarter,
       last_verified_at AT TIME ZONE 'Asia/Seoul',current_version_id,updated_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.documents;
INSERT INTO document_version (version_id,doc_id,doc_version,sync_quarter,source_origin,snapshot_uri,
                              raw_markdown,content_hash,version_status,effective_from,effective_to,
                              source_org,source_url,created_at)
SELECT version_id,doc_id,version_tag,sync_quarter,source_origin,snapshot_uri,raw_markdown,content_hash,
       version_status,effective_from,effective_to,source_org,source_url,created_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.document_versions;
INSERT INTO chunk (chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding,concept_ids,applied_dict_version)
SELECT chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding,concept_ids,applied_dict_version
FROM legacy_fixture.chunks;
DO $test$
BEGIN
    IF (SELECT count(*) FROM document) <> 2 OR (SELECT count(*) FROM document_version) <> 2
       OR (SELECT count(*) FROM chunk) <> 2
       OR NOT EXISTS (SELECT FROM document WHERE doc_id='CI-PUBLIC' AND security_level='D')
       OR NOT EXISTS (SELECT FROM document WHERE doc_id='CI-DEPT' AND security_level='B')
       OR EXISTS (SELECT FROM document d JOIN legacy_fixture.documents l USING(doc_id)
                  WHERE d.current_version_id IS DISTINCT FROM l.current_version_id
                     OR d.updated_at IS DISTINCT FROM (l.updated_at AT TIME ZONE 'Asia/Seoul'))
       OR EXISTS (SELECT FROM chunk c JOIN legacy_fixture.chunks l USING(chunk_id)
                  WHERE c.embedding::text <> l.embedding::text OR c.content <> l.content)
       OR EXISTS (SELECT FROM document_version v JOIN legacy_fixture.document_versions l USING(version_id)
                  WHERE v.doc_version <> l.version_tag OR v.raw_markdown <> l.raw_markdown)
    THEN RAISE EXCEPTION 'Restored data did not transfer with the expected mapping'; END IF;
END
$test$;
ROLLBACK;
