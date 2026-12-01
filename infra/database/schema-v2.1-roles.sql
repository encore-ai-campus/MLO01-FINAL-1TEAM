-- v2.1 / 15th reply. Apply only to a newly initialized shadow database as its owner.
-- Existing administrative and monitoring roles are deliberately untouched.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO rag_app, rag_pipeline, rag_batch;

-- All service roles are independent logins. Reject inherited or SET ROLE
-- memberships so direct ACLs and the audit trigger cannot be bypassed.
DO $roles$
BEGIN
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('rag_app','rag_pipeline','rag_batch')
        AND rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) <> 3 THEN
        RAISE EXCEPTION 'Required unprivileged service logins missing';
    END IF;
    IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.member, m.roleid)
               WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch')) THEN
        RAISE EXCEPTION 'Service roles must not participate in role memberships';
    END IF;
    IF EXISTS (SELECT FROM pg_database d JOIN pg_roles r ON r.oid=d.datdba
               WHERE d.datname=current_database() AND r.rolname IN ('rag_app','rag_pipeline','rag_batch'))
       OR EXISTS (SELECT FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner
                  WHERE n.nspname='public' AND r.rolname IN ('rag_app','rag_pipeline','rag_batch')) THEN
        RAISE EXCEPTION 'A service login owns the database or schema';
    END IF;
    EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO rag_app, rag_pipeline, rag_batch, rag_admin, rag_monitor',
                   current_database());
END
$roles$;

-- For the managed tables and their partitions only, clear default/direct grants
-- before rebuilding the service ACLs. Extension objects are not modified.
DO $acl$
DECLARE table_name text;
BEGIN
    FOR table_name IN
        SELECT c.relname FROM pg_class c
        WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
        AND (c.relname IN ('department','user_account','auth_audit_log','document','document_version',
             'document_ingest_queue','chunk','ontology_concept','answer_feedback','ontology_relation_type',
             'knowledge_assertion','law_reference','law_chunk','review_task','data_sync_log','pipeline_checkpoint')
             OR c.relname ~ '^(auth_audit_log|answer_feedback)_(default|[0-9]{4}_q[1-4])$')
    LOOP
        EXECUTE format('REVOKE ALL ON public.%I FROM PUBLIC, rag_app, rag_pipeline, rag_batch', table_name);
        EXECUTE format('GRANT SELECT, MAINTAIN ON public.%I TO rag_batch', table_name);
        IF EXISTS (SELECT FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner
                   WHERE c.oid=to_regclass(format('public.%I',table_name))
                     AND r.rolname IN ('rag_app','rag_pipeline','rag_batch')) THEN
            RAISE EXCEPTION 'Unexpected service-owned table';
        END IF;
    END LOOP;
END
$acl$;

GRANT SELECT ON department, document, document_version, document_ingest_queue, chunk, ontology_concept,
    ontology_relation_type, knowledge_assertion, review_task, answer_feedback, law_reference, law_chunk,
    auth_audit_log TO rag_app;
-- A search API must not read credentials merely to resolve users.
GRANT SELECT (user_id, dept_code, extra_depts, role, status, name) ON user_account TO rag_app;
GRANT INSERT ON answer_feedback, ontology_concept, knowledge_assertion, review_task TO rag_app;
GRANT UPDATE (dept_owner, allowed_depts, security_level, is_discoverable, is_admin_review_needed,
              review_reason, last_verified_at, current_version_id) ON document TO rag_app;
GRANT UPDATE (version_status, effective_to) ON document_version TO rag_app;
GRANT UPDATE (status, dept_code, extra_depts, role, approved_by, approved_at) ON user_account TO rag_app;
GRANT UPDATE (status, allowed_depts) ON ontology_concept TO rag_app;

GRANT SELECT, INSERT ON document_ingest_queue, document, document_version, chunk, law_reference, law_chunk,
    ontology_concept, knowledge_assertion, review_task, data_sync_log, pipeline_checkpoint TO rag_pipeline;
-- The pipeline loads active department codes at startup for input validation.
GRANT SELECT (dept_code, is_active) ON department TO rag_pipeline;
GRANT UPDATE (process_status, error_message, processed_at, version_id) ON document_ingest_queue TO rag_pipeline;
GRANT UPDATE (title, classification_method, is_admin_review_needed, review_reason, sync_quarter,
              current_version_id) ON document TO rag_pipeline;
GRANT UPDATE (doc_version, sync_quarter, source_origin, uploaded_by, snapshot_uri, raw_markdown,
              pii_masked_count, chunk_archive_uri, content_hash, version_status, effective_from,
              effective_to, source_org, source_url) ON document_version TO rag_pipeline;
GRANT UPDATE (section_path, content, tsv, embedding, concept_ids, applied_dict_version) ON chunk TO rag_pipeline;
GRANT UPDATE ON law_reference, law_chunk, ontology_concept, knowledge_assertion, review_task,
    data_sync_log, pipeline_checkpoint TO rag_pipeline;
GRANT SELECT ON auth_audit_log TO rag_pipeline;
GRANT SELECT (user_id, status) ON user_account TO rag_pipeline;

GRANT INSERT (action, actor_user_id, target_user_id, detail_json, ip_address) ON auth_audit_log TO rag_app, rag_pipeline;
CREATE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $guard$
BEGIN
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action IS DISTINCT FROM 'doc_upload' THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload audits' USING ERRCODE='42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE='42501';
        END IF;
    END IF;
    RETURN NEW;
END
$guard$;
REVOKE ALL ON FUNCTION public.v21_guard_audit_action() FROM PUBLIC;
CREATE TRIGGER trg_v21_guard_audit_action BEFORE INSERT ON public.auth_audit_log
    FOR EACH ROW EXECUTE FUNCTION public.v21_guard_audit_action();

-- Conditional chunk deletion and batch destructive operations remain disabled.
-- Storage/archive proof is not represented in a DB grant; see the rollout gates.
