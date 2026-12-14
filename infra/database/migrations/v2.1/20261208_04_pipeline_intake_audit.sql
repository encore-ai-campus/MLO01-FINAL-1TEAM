-- Preserve the owner, existing ACLs and invoker behavior of both v2.2 guards.
DO $guard_contract$
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure,
                      'public.fn_guard_pipeline_intake_link()'::regprocedure)
          AND proowner = current_user::regrole AND NOT prosecdef
    ) <> 2 THEN
        RAISE EXCEPTION 'PIPE guard replacement requires both existing invoker functions to be owned by the migration role';
    END IF;
END;
$guard_contract$;

CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload and acl_denied audits' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;

CREATE OR REPLACE FUNCTION public.fn_guard_pipeline_intake_link() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
BEGIN
    IF current_user = 'rag_pipeline' AND NEW.intake_id IS DISTINCT FROM OLD.intake_id AND (
        OLD.job_type IS DISTINCT FROM 'ingest' OR OLD.job_status IS DISTINCT FROM 'reserved'
        OR OLD.intake_id IS NOT NULL OR NEW.job_status IS DISTINCT FROM 'pending'
        OR NOT EXISTS (
            SELECT FROM public.document_intake i
            WHERE i.intake_id = NEW.intake_id AND i.kind = 'ingest'
              AND i.doc_lineage_key = OLD.doc_lineage_key AND i.trace_id IS NOT DISTINCT FROM OLD.trace_id
              AND (i.via = 'upload' OR (
                  i.via = 'reconcile' AND i.intake_id = OLD.reservation_intake_id
                  AND i.uploaded_by = OLD.reservation_uploaded_by AND i.source_type = OLD.reservation_source_type
                  AND i.file_hash = OLD.reservation_sha256 AND OLD.reservation_put_started_at IS NOT NULL
                  AND i.object_version_id IS NOT NULL
              ))
        )
    ) THEN
        RAISE EXCEPTION 'Intake link must finalize a matching reserved ingest job' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$guard$;
