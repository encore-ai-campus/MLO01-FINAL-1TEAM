\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '2min';
SET LOCAL search_path = pg_catalog, public;

DO $guard$
BEGIN
    IF current_database() <> 'rag_legacy_restore' THEN
        RAISE EXCEPTION 'Profile must run inside the isolated legacy restore';
    END IF;
END
$guard$;

-- Keep the output aggregate-only. The profile identifies decisions and
-- broken references; individual rows remain in the protected restore.
SELECT metric, rows
FROM (
    SELECT 'departments' AS metric, count(*) AS rows FROM public.departments
    UNION ALL SELECT 'users', count(*) FROM public.users
    UNION ALL SELECT 'local_accounts_without_hash', count(*) FROM public.users
        WHERE auth_provider='LOCAL' AND nullif(password_hash,'') IS NULL
    UNION ALL SELECT 'audit_events', count(*) FROM public.auth_audit_logs
    UNION ALL SELECT 'audit_events_requiring_policy', count(*) FROM public.auth_audit_logs
        WHERE CASE action WHEN 'SIGNUP_REV_REQ' THEN 'signup_revision_requested' ELSE lower(action) END
          NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login','acl_denied',
            'signup_revision_requested','signup_reject','doc_approve','doc_reject','doc_unpublish',
            'doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update','doc_acl_rollback',
            'doc_rollback','review_revoke','builder_publish','pack_switch','dict_update',
            'relation_type_update','doc_view','doc_upload','audit_log_view')
    UNION ALL SELECT 'documents', count(*) FROM public.documents
    UNION ALL SELECT 'department_acl_requiring_grade_review', count(*) FROM public.documents
        WHERE allowed_depts <> ARRAY['PUBLIC'] AND allowed_depts <> ARRAY['ALL_EMP']
    UNION ALL SELECT 'documents_with_graph_data', count(*) FROM public.documents
        WHERE ontology_graph_meta <> '{}'::jsonb
    UNION ALL SELECT 'broken_current_version_references', count(*) FROM public.documents d
        WHERE current_version_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM public.document_versions v WHERE v.version_id=d.current_version_id AND v.doc_id=d.doc_id)
    UNION ALL SELECT 'versions', count(*) FROM public.document_versions
    UNION ALL SELECT 'chunks', count(*) FROM public.chunks
    UNION ALL SELECT 'chunks_with_cross_document_versions', count(*) FROM public.chunks c
        JOIN public.document_versions v USING (version_id) WHERE c.doc_id <> v.doc_id
    UNION ALL SELECT 'ontology_concepts', count(*) FROM public.ontology_concepts
    UNION ALL SELECT 'ontology_concepts_with_document_links', count(*) FROM public.ontology_concepts
        WHERE cardinality(related_doc_ids)>0
    UNION ALL SELECT 'feedback_entries', count(*) FROM public.answer_feedbacks
    UNION ALL SELECT 'feedback_entries_with_unknown_chunks', count(*) FROM public.answer_feedbacks f
        WHERE EXISTS (SELECT FROM unnest(f.cited_chunk_ids) AS cited(chunk_id)
            WHERE NOT EXISTS (SELECT FROM public.chunks c WHERE c.chunk_id=cited.chunk_id))
) counts ORDER BY metric;
ROLLBACK;
