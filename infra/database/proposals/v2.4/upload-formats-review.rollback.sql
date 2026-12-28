-- Undo what 20261227_02 changed for upload_formats, before going back to a release that still reads its review list. Run it by hand
-- with every application stopped: the deployment tool rolls back a run that changes a stored row.
-- review gets every accepted format except md, so the older release keeps sending converted documents to review. An empty list
-- would publish the converted documents of an administrator unread. A row that already has review is left alone.
-- The rules in upload_review_permissions stay: the release before 20261227_02 does not read that key, and its check does no harm.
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
