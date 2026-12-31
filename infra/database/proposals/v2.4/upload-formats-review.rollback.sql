-- Undo what 20261227_06 changed for upload_formats and the audit guard, before going back to a release that still reads the review list
-- of upload_formats and does not start on the new guard. Run it by hand, as
-- the migration role, with every application stopped: the deployment tool rolls back a run that changes a stored row.
-- It is one transaction. Do not run its statements one by one: stopping after the first leaves the table without the check.
-- review gets every accepted format except md, so the older release keeps sending converted documents to review. An empty list
-- would publish the converted documents of an administrator unread. A row that already has review is left alone.
-- The audit guard goes back to the body of 20261226_04, the newest one the worker and intake of that release start on.
-- The rest of 20261227_06 stays: the release before it accepts the longer review cycle setting, the revoked update and the two columns
-- of pipeline_job, which it leaves empty. Jobs it accepted go to review if a newer worker publishes them.
-- It stops and changes nothing when the stored upload_review_permissions has a ban that names COMPANY_ADMIN, publish_new or publish_version,
-- because the older release does not start on it. Write the bans down and take them out through the settings API before the applications
-- are stopped. That turns the review of these people off:
--   SELECT setting_value -> 'deny' FROM public.system_setting WHERE setting_key = 'upload_review_permissions';
-- The row 20261227_06 stays in db_release.migration_history, so the deployment tool does not apply the file again and stops at its check of
-- the audit guard, and a newer application then does not start or cannot store upload_formats. Unless the file is applied again at once, an administrator deletes that row
-- (and only when it is the last one):
--   DELETE FROM db_release.migration_history WHERE version = '20261227_06';
-- Before deploying the newer release again, write down the stored value and delete the row. The undo filled in review, and 20261227_06 stops
-- on a row that has it. After the release, store the value again without review through the settings API:
--   SELECT setting_value FROM public.system_setting WHERE setting_key = 'upload_formats';
--   DELETE FROM public.system_setting WHERE setting_key = 'upload_formats';
BEGIN;
DO $stored_bans$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting s, jsonb_array_elements(s.setting_value -> 'deny') AS d(item)
               WHERE s.setting_key = 'upload_review_permissions'
                 AND (d.item -> 'who' -> 'roles' ? 'COMPANY_ADMIN' OR d.item -> 'actions' ?| ARRAY['publish_new', 'publish_version'])) THEN
        RAISE EXCEPTION 'The stored upload_review_permissions has a ban that names COMPANY_ADMIN, publish_new or publish_version. Save it without that ban first';
    END IF;
END;
$stored_bans$;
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
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, and doc_expire without an actor' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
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
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_upload_formats;
UPDATE public.system_setting
SET setting_value = setting_value || jsonb_build_object('review', (setting_value -> 'allowed') - 'md'), version = version + 1
WHERE setting_key = 'upload_formats' AND NOT setting_value ? 'review';
ALTER TABLE public.system_setting
    ADD CONSTRAINT chk_system_setting_upload_formats CHECK (
        setting_key <> 'upload_formats' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['allowed', 'review', 'max_pages', 'timeout_seconds'],
                                        ARRAY['allowed', 'review', 'max_pages', 'timeout_seconds'])
            AND public.fn_setting_is_list(setting_value -> 'allowed', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' ? 'md'
            AND public.fn_setting_is_list(setting_value -> 'review', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' @> (setting_value -> 'review')
            AND public.fn_setting_is_int(setting_value -> 'max_pages', 1, 600)
            AND public.fn_setting_is_int(setting_value -> 'timeout_seconds', 5, 300), false));
COMMIT;
