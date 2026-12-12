-- Disposable CI only. Demonstrate mapping from a restored v1.12 snapshot.
BEGIN;
CREATE EXTENSION postgres_fdw;
CREATE SERVER restored_v112 FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (host '/var/run/postgresql', dbname 'rag_legacy_restore');
CREATE USER MAPPING FOR CURRENT_USER SERVER restored_v112 OPTIONS (user 'postgres');
CREATE SCHEMA legacy_fixture;
IMPORT FOREIGN SCHEMA public LIMIT TO (departments, users, auth_audit_logs, documents,
    document_versions, chunks, ontology_concepts, answer_feedbacks)
    FROM SERVER restored_v112 INTO legacy_fixture;

-- Only the declared fixture keys have approved mappings. Production
-- collisions with v2.1 seeds require a separate decision and comparison.
INSERT INTO department(dept_code, default_name, layer_group, ad_group_name, is_active, ojt_questions_json, pack_labels_json)
SELECT dept_code, default_name, layer_group, ad_group_name, is_active, ojt_questions, pack_labels
FROM legacy_fixture.departments WHERE dept_code='CI-TEAM';

INSERT INTO user_account(user_id,email,employee_no,auth_provider,password_hash,external_ad_id,name,
    requested_dept_code,dept_code,extra_depts,role,status,approved_by,approved_at,updated_at,created_at)
SELECT user_id,email,employee_no,lower(auth_provider),password_hash,external_ad_id,name,
    requested_dept_code,dept_code,extra_depts,lower(role),
    CASE status WHEN 'REVISION_REQ' THEN 'revision_requested' ELSE lower(status) END,
    approved_by,approved_at AT TIME ZONE 'Asia/Seoul',updated_at AT TIME ZONE 'Asia/Seoul',created_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.users;

INSERT INTO auth_audit_log(log_id,actor_user_id,target_user_id,action,detail_json,ip_address,created_at)
SELECT log_id,actor_user_id,target_user_id,
    CASE action WHEN 'SIGNUP_REV_REQ' THEN 'signup_revision_requested' END,
    detail_json,ip_address,created_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.auth_audit_logs;

CREATE TEMP TABLE fixture_document_acl(doc_id text PRIMARY KEY, security_level char(1) NOT NULL);
INSERT INTO fixture_document_acl VALUES ('CI-PUBLIC','D'),('CI-DEPT','B');
INSERT INTO document (doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,
                      allowed_depts,security_level,classification_method,is_admin_review_needed,
                      review_reason,is_discoverable,sync_quarter,last_verified_at,current_version_id,updated_at)
SELECT doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,
       a.security_level,
       classification_method,needs_admin_review,lower(review_reason),is_discoverable,sync_quarter,
       last_verified_at AT TIME ZONE 'Asia/Seoul',current_version_id,updated_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.documents LEFT JOIN fixture_document_acl a USING (doc_id);
INSERT INTO document_version (version_id,doc_id,doc_version,sync_quarter,source_origin,snapshot_uri,
                              raw_markdown,content_hash,version_status,effective_from,effective_to,
                              source_org,source_url,created_at)
SELECT version_id,doc_id,version_tag,sync_quarter,source_origin,snapshot_uri,raw_markdown,content_hash,
       version_status,effective_from,effective_to,source_org,source_url,created_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.document_versions;
INSERT INTO chunk (chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding,concept_ids,applied_dict_version)
SELECT chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding,concept_ids,applied_dict_version
FROM legacy_fixture.chunks;

INSERT INTO ontology_concept(concept_id,dict_version,canonical_term,synonyms,term_type,dept_owner,
    parent_concept_id,related_doc_ids,description,knowledge_pack,source_doc_id,security_level,allowed_depts)
SELECT concept_id,dict_version,canonical_term,synonyms,term_type,dept_owner,
    parent_concept_id,related_doc_ids,description,knowledge_pack,'CI-DEPT','B',ARRAY['HR']
FROM legacy_fixture.ontology_concepts WHERE concept_id='CI-ONTO';

INSERT INTO answer_feedback(feedback_id,user_id,dept_code,knowledge_pack,query_text,answer_snapshot,
    cited_chunk_ids,cited_version_ids,feedback_type,comment,review_status,resolved_by,resolution_note,created_at,resolved_at)
SELECT f.feedback_id,f.user_id,f.dept_code,f.knowledge_pack,f.query_text,f.answer_snapshot,
    f.cited_chunk_ids,ARRAY(SELECT DISTINCT c.version_id FROM chunk c
                             WHERE c.chunk_id=ANY(f.cited_chunk_ids) ORDER BY c.version_id),
    f.feedback_type,f.comment,f.review_status,f.resolved_by,f.resolution_note,
    f.created_at AT TIME ZONE 'Asia/Seoul',f.resolved_at AT TIME ZONE 'Asia/Seoul'
FROM legacy_fixture.answer_feedbacks f;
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
       OR NOT EXISTS (SELECT FROM department WHERE dept_code='CI-TEAM' AND default_name='Fixture department')
       OR (SELECT count(*) FROM user_account) <> (SELECT count(*) FROM legacy_fixture.users)
       OR NOT EXISTS (SELECT FROM user_account
            WHERE status='revision_requested' AND approved_by='00000000-0000-0000-0000-000000000001')
       OR NOT EXISTS (SELECT FROM auth_audit_log_2026_q4
            WHERE action='signup_revision_requested' AND created_at='2026-12-31 23:59:59+00')
       OR (SELECT count(*) FROM auth_audit_log) <> (SELECT count(*) FROM legacy_fixture.auth_audit_logs)
       OR NOT EXISTS (SELECT FROM ontology_concept WHERE concept_id='CI-ONTO'
            AND source_doc_id='CI-DEPT' AND security_level='B' AND allowed_depts=ARRAY['HR'])
       OR NOT EXISTS (SELECT FROM answer_feedback_2027_q1 f JOIN chunk c ON c.version_id=ANY(f.cited_version_ids)
            WHERE f.created_at='2027-01-01 00:00:00+00' AND c.chunk_id='CI-DEPT::c1')
       OR (SELECT count(*) FROM answer_feedback) <> (SELECT count(*) FROM legacy_fixture.answer_feedbacks)
    THEN RAISE EXCEPTION 'Restored data did not transfer with the expected mapping'; END IF;
END
$test$;
ROLLBACK;
