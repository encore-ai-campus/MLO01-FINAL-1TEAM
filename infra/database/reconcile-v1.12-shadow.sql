-- Compare a migrated v2.1 shadow with its isolated v1.12 restore.
-- legacy_fixture must expose the eight restored tables using a local FDW.
\set ON_ERROR_STOP on
DO $guard$
BEGIN
    IF current_database() !~ '^rag_v21_[a-z0-9_]{1,40}$'
       OR (SELECT count(*) FROM pg_foreign_table t JOIN pg_class c ON c.oid=t.ftrelid
           JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_foreign_server s ON s.oid=t.ftserver
           WHERE n.nspname='legacy_fixture' AND s.srvname='restored_v112'
             AND s.srvoptions @> ARRAY['dbname=rag_legacy_restore','host=/var/run/postgresql']
             AND t.ftoptions @> ARRAY['schema_name=public','table_name='||c.relname]
             AND c.relname IN ('departments','users','auth_audit_logs','documents',
                               'document_versions','chunks','ontology_concepts','answer_feedbacks')) <> 8
    THEN RAISE EXCEPTION 'Reconciliation requires a v2.1 shadow and eight local-restore foreign tables'; END IF;
END
$guard$;

-- Output contains counts only. Seed overlaps and policy-dependent changes
-- are review findings even when the source and target have the same row count.
SELECT metric, rows
FROM (
    SELECT 'departments_missing' AS metric, count(*) AS rows
    FROM legacy_fixture.departments l LEFT JOIN public.department n USING (dept_code)
    WHERE n.dept_code IS NULL
    UNION ALL SELECT 'departments_changed', count(*)
    FROM legacy_fixture.departments l JOIN public.department n USING (dept_code)
    WHERE (l.default_name,l.layer_group,l.ad_group_name,l.is_active,l.ojt_questions,l.pack_labels)
       IS DISTINCT FROM (n.default_name,n.layer_group,n.ad_group_name,n.is_active,n.ojt_questions_json,n.pack_labels_json)
    UNION ALL SELECT 'users_missing', count(*)
    FROM legacy_fixture.users l LEFT JOIN public.user_account n USING (user_id)
    WHERE n.user_id IS NULL
    UNION ALL SELECT 'users_changed', count(*)
    FROM legacy_fixture.users l JOIN public.user_account n USING (user_id)
    WHERE (l.email,l.employee_no,lower(l.auth_provider),l.password_hash,l.external_ad_id,l.name,
           l.requested_dept_code,l.dept_code,l.extra_depts,lower(l.role),
           CASE l.status WHEN 'REVISION_REQ' THEN 'revision_requested' ELSE lower(l.status) END,l.approved_by,
           l.created_at AT TIME ZONE 'Asia/Seoul',l.approved_at AT TIME ZONE 'Asia/Seoul')
       IS DISTINCT FROM (n.email,n.employee_no,n.auth_provider,n.password_hash,n.external_ad_id,n.name,
           n.requested_dept_code,n.dept_code,n.extra_depts,n.role,n.status,n.approved_by,n.created_at,n.approved_at)
    UNION ALL SELECT 'audit_missing', count(*)
    FROM legacy_fixture.auth_audit_logs l LEFT JOIN public.auth_audit_log n
        ON n.log_id=l.log_id AND n.created_at=(l.created_at AT TIME ZONE 'Asia/Seoul')
    WHERE n.log_id IS NULL
    UNION ALL SELECT 'audit_changed', count(*)
    FROM legacy_fixture.auth_audit_logs l JOIN public.auth_audit_log n
        ON n.log_id=l.log_id AND n.created_at=(l.created_at AT TIME ZONE 'Asia/Seoul')
    WHERE (l.actor_user_id,l.target_user_id,l.detail_json,l.ip_address,
           CASE l.action WHEN 'SIGNUP_REV_REQ' THEN 'signup_revision_requested' ELSE lower(l.action) END)
       IS DISTINCT FROM (n.actor_user_id,n.target_user_id,n.detail_json,n.ip_address,n.action)
    UNION ALL SELECT 'documents_missing', count(*)
    FROM legacy_fixture.documents l LEFT JOIN public.document n USING (doc_id)
    WHERE n.doc_id IS NULL
    UNION ALL SELECT 'documents_changed', count(*)
    FROM legacy_fixture.documents l JOIN public.document n USING (doc_id)
    WHERE (l.title,l.doc_type,l.source_tier,l.knowledge_pack,l.dept_owner,l.allowed_depts,
           l.classification_method,l.current_version_id)
       IS DISTINCT FROM (n.title,n.doc_type,n.source_tier,n.knowledge_pack,n.dept_owner,n.allowed_depts,
           n.classification_method,n.current_version_id)
    UNION ALL SELECT 'document_access_review', count(*)
    FROM legacy_fixture.documents l JOIN public.document n USING (doc_id)
    WHERE (l.allowed_depts=ARRAY['PUBLIC'] AND n.security_level <> 'D')
       OR (l.allowed_depts=ARRAY['ALL_EMP'] AND n.security_level <> 'C')
       OR (l.allowed_depts<>ARRAY['PUBLIC'] AND l.allowed_depts<>ARRAY['ALL_EMP'] AND n.security_level NOT IN ('A','B'))
       OR l.is_discoverable IS DISTINCT FROM n.is_discoverable
    UNION ALL SELECT 'versions_missing', count(*)
    FROM legacy_fixture.document_versions l LEFT JOIN public.document_version n USING (version_id)
    WHERE n.version_id IS NULL
    UNION ALL SELECT 'versions_changed', count(*)
    FROM legacy_fixture.document_versions l JOIN public.document_version n USING (version_id)
    WHERE (l.doc_id,l.version_tag,l.sync_quarter,l.source_origin,l.snapshot_uri,l.raw_markdown,l.content_hash,
           l.version_status,l.effective_from,l.effective_to,l.source_org,l.source_url,l.created_at AT TIME ZONE 'Asia/Seoul')
       IS DISTINCT FROM (n.doc_id,n.doc_version,n.sync_quarter,n.source_origin,n.snapshot_uri,n.raw_markdown,
           n.content_hash,n.version_status,n.effective_from,n.effective_to,n.source_org,n.source_url,n.created_at)
    UNION ALL SELECT 'chunks_missing', count(*)
    FROM legacy_fixture.chunks l LEFT JOIN public.chunk n USING (chunk_id)
    WHERE n.chunk_id IS NULL
    UNION ALL SELECT 'chunks_changed', count(*)
    FROM legacy_fixture.chunks l JOIN public.chunk n USING (chunk_id)
    WHERE (l.doc_id,l.version_id,l.chunk_index,l.section_path,l.content,l.tsv,l.embedding::text,l.concept_ids,l.applied_dict_version)
       IS DISTINCT FROM (n.doc_id,n.version_id,n.chunk_index,n.section_path,n.content,n.tsv,n.embedding::text,
           n.concept_ids,n.applied_dict_version)
    UNION ALL SELECT 'ontology_missing', count(*)
    FROM legacy_fixture.ontology_concepts l LEFT JOIN public.ontology_concept n USING (concept_id)
    WHERE n.concept_id IS NULL
    UNION ALL SELECT 'ontology_changed', count(*)
    FROM legacy_fixture.ontology_concepts l JOIN public.ontology_concept n USING (concept_id)
    WHERE (l.dict_version,l.canonical_term,l.synonyms,l.term_type,l.dept_owner,l.parent_concept_id,
           l.related_doc_ids,l.description,l.knowledge_pack)
       IS DISTINCT FROM (n.dict_version,n.canonical_term,n.synonyms,n.term_type,n.dept_owner,n.parent_concept_id,
           n.related_doc_ids,n.description,n.knowledge_pack)
    UNION ALL SELECT 'feedback_missing', count(*)
    FROM legacy_fixture.answer_feedbacks l LEFT JOIN public.answer_feedback n
        ON n.feedback_id=l.feedback_id AND n.created_at=(l.created_at AT TIME ZONE 'Asia/Seoul')
    WHERE n.feedback_id IS NULL
    UNION ALL SELECT 'feedback_changed', count(*)
    FROM legacy_fixture.answer_feedbacks l JOIN public.answer_feedback n
        ON n.feedback_id=l.feedback_id AND n.created_at=(l.created_at AT TIME ZONE 'Asia/Seoul')
    WHERE (l.user_id,l.dept_code,l.knowledge_pack,l.query_text,l.answer_snapshot,l.cited_chunk_ids,
           l.feedback_type,l.comment,l.review_status,l.resolved_by,l.resolution_note,l.resolved_at AT TIME ZONE 'Asia/Seoul')
       IS DISTINCT FROM (n.user_id,n.dept_code,n.knowledge_pack,n.query_text,n.answer_snapshot,n.cited_chunk_ids,
           n.feedback_type,n.comment,n.review_status,n.resolved_by,n.resolution_note,n.resolved_at)
    UNION ALL SELECT 'feedback_cited_versions_changed', count(*)
    FROM public.answer_feedback n
    WHERE n.cited_version_ids IS DISTINCT FROM ARRAY(
        SELECT DISTINCT c.version_id FROM public.chunk c
        WHERE c.chunk_id=ANY(n.cited_chunk_ids) ORDER BY c.version_id)
) AS mismatches
ORDER BY metric;
