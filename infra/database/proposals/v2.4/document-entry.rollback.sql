-- Undo of 20261231_06_document_entry: the audit guard goes back to the body of 20261231_05 and the intake link guard to that of 20261208_04.
-- Before this: save close_removed = false in original_reconcile, wait until no pipeline_job row has job_type delete and no reserved or
-- pending job came by builder or batch_import, then put the earlier images back in the order API, intake application, workers.
-- Documents that were taken down stay down; an administrator brings them back. The setting rows, receipts and audit rows stay: an older
-- application does not read those keys. The wider check on document_version.convert_warnings stays too: versions already hold the pay
-- and import warnings, and an older application never writes them and passes over them. Run in one transaction as the migration role. Safe to run twice.

DO $document_entry_undo$
BEGIN
    IF EXISTS (SELECT FROM public.pipeline_job WHERE job_type = 'delete') THEN
        RAISE EXCEPTION 'A job for a removed original is still open. Save close_removed = false and wait until the workers have ended it';
    END IF;
END;
$document_entry_undo$;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_original_reconcile,
    DROP CONSTRAINT IF EXISTS chk_system_setting_auto_classify,
    DROP CONSTRAINT IF EXISTS chk_system_setting_builder_limits;
REVOKE SELECT (default_name) ON public.department FROM rag_pipeline;
DROP FUNCTION IF EXISTS public.fn_check_setting_original_reconcile(JSONB);
DROP FUNCTION IF EXISTS public.fn_check_setting_auto_classify(JSONB);
DROP FUNCTION IF EXISTS public.fn_check_setting_builder_limits(JSONB);

CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action = 'doc_expire' AND NEW.actor_user_id IS NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'offboarding_purge' AND NEW.actor_user_id IS NOT NULL AND NEW.target_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'original_mark' AND NEW.actor_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, original_mark with an actor, and offboarding_purge with an actor and a target' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','pack_switch',
             'dict_update','relation_type_update','relation_update','dept_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    -- Nested on purpose: the other accounts may not execute fn_is_qa_answer, and that is checked even when an AND before it is false.
    IF NEW.action = 'qa_answer' THEN
        IF NEW.actor_user_id IS NULL OR NEW.target_user_id IS NOT NULL OR NOT public.fn_is_qa_answer(NEW.detail_json) THEN
            RAISE EXCEPTION 'A qa_answer audit needs the person who got the answer and only the agreed items' USING ERRCODE = '23514';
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
