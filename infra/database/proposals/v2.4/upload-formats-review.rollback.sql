-- Undo what 20261227_06 changed for upload_formats, before going back to a release that still reads its review list. Run it by hand, as
-- the migration role, with every application stopped: the deployment tool rolls back a run that changes a stored row.
-- It is one transaction. Do not run its statements one by one: stopping after the first leaves the table without the check.
-- review gets every accepted format except md, so the older release keeps sending converted documents to review. An empty list
-- would publish the converted documents of an administrator unread. A row that already has review is left alone.
-- It also takes back what 20261227_05 gave rag_pipeline to read of user_account (role, dept_code, extra_depts): the older worker does not
-- ask who uploaded. 20261227_05 is not applied again, so before the newer worker starts, give it back as the migration role:
--   GRANT SELECT (role, dept_code, extra_depts) ON public.user_account TO rag_pipeline;
-- The rest of 20261227_06 stays: the release before it accepts the longer review cycle setting, the audit guard and the revoked update.
-- It stops and changes nothing when the stored upload_review_permissions has a ban that names COMPANY_ADMIN, publish_new or publish_version,
-- because the older release does not start on it. Write the bans down and take them out through the settings API before the applications
-- are stopped. That turns the review of these people off:
--   SELECT setting_value -> 'deny' FROM public.system_setting WHERE setting_key = 'upload_review_permissions';
-- The row 20261227_06 stays in db_release.migration_history, so the deployment tool does not apply the file again, and a newer application
-- then does not start or cannot store upload_formats. Unless the file is applied again at once, an administrator deletes that row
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
REVOKE SELECT (role, dept_code, extra_depts) ON public.user_account FROM rag_pipeline;
COMMIT;
