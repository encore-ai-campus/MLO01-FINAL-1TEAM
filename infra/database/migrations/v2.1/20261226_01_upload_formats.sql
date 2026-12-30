-- Uploads in Word (docx), Hangul (hwpx) and text PDF next to Markdown (md). The worker turns them into Markdown.
-- 1. system_setting upload_formats: which formats are taken, which always go to review, and the conversion limits. Same
--    rules as rag_shared/policy_settings/upload_formats.py; test_system_setting_checks.py compares both on generated values.
--    Every item is required, unknown items are refused, md is always taken and only taken formats can be sent to review.
-- 2. document_version.source_format and convert_warnings: the uploaded format and what the conversion changed or left out,
--    written with the version and shown to reviewers as long as the version exists. A warning is a code, a count and page
--    numbers, never text of the document. Names and form are the ones in rag_pipeline/convert/errors.py;
--    test_upload_format_checks.py compares both.
-- 3. document_intake.source_format and pipeline_job.reservation_source_format: the worker picks a job by its format without
--    reading the object, and an interrupted upload keeps its format. A reservation without it (an intake app from before
--    this increment) is Markdown, so the old app keeps working until it is replaced.
-- Release order: this increment, then the worker, then the intake app. Existing rows are Markdown without warnings.
-- rag_app and rag_pipeline read and insert the new columns through their table grants; only the reservation column needs one.
-- If a stored setting already fails the check the migration stops and names the key (never the value).
DO $upload_formats_contract$
BEGIN
    IF (
        SELECT count(*) FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, 'public.document_version'::regclass, 'public.document_intake'::regclass,
                      'public.pipeline_job'::regclass) AND relowner = current_user::regrole
    ) <> 4 THEN
        RAISE EXCEPTION 'Migration role must own public.system_setting, document_version, document_intake and pipeline_job';
    END IF;
END;
$upload_formats_contract$;

ALTER TABLE public.pipeline_job
    ADD COLUMN IF NOT EXISTS reservation_source_format TEXT,
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_reservation,
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_reservation_source_format,
    ADD CONSTRAINT chk_pipeline_job_reservation CHECK (
        num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
                     reservation_requires_review, reservation_source_format, reservation_sha256, reservation_bytes,
                     reservation_put_started_at) = 0
        OR (
            job_type = 'ingest' AND job_status = 'reserved'
            AND num_nonnulls(reservation_intake_id, reservation_uploaded_by, reservation_source_type,
                             reservation_warnings, reservation_requires_review) = 5
            AND num_nonnulls(reservation_sha256, reservation_bytes, reservation_put_started_at) IN (0, 3)
            AND (reservation_bytes IS NULL OR reservation_bytes >= 0)
            AND (reservation_sha256 IS NULL OR reservation_sha256 ~ '^[0-9a-f]{64}$')
        )
    ),
    ADD CONSTRAINT chk_pipeline_job_reservation_source_format CHECK (reservation_source_format IN ('md', 'docx', 'hwpx', 'pdf'));
GRANT UPDATE (reservation_source_format) ON public.pipeline_job TO rag_pipeline;

ALTER TABLE public.document_intake
    ADD COLUMN IF NOT EXISTS source_format TEXT NOT NULL DEFAULT 'md',
    DROP CONSTRAINT IF EXISTS chk_document_intake_source_format,
    ADD CONSTRAINT chk_document_intake_source_format CHECK (source_format IN ('md', 'docx', 'hwpx', 'pdf'));

-- The list is checked as lines of one text. An item with a line break in it could pass as two, so it is refused first.
-- CASE keeps array_position away from multi-dimensional arrays, and every result is true or false.
ALTER TABLE public.document_version
    ADD COLUMN IF NOT EXISTS source_format TEXT NOT NULL DEFAULT 'md',
    ADD COLUMN IF NOT EXISTS convert_warnings TEXT[] NOT NULL DEFAULT '{}',
    DROP CONSTRAINT IF EXISTS chk_document_version_source_format,
    DROP CONSTRAINT IF EXISTS chk_document_version_convert_warnings,
    ADD CONSTRAINT chk_document_version_source_format CHECK (source_format IN ('md', 'docx', 'hwpx', 'pdf')),
    ADD CONSTRAINT chk_document_version_convert_warnings CHECK (
        CASE WHEN cardinality(convert_warnings) = 0 THEN true
             WHEN array_ndims(convert_warnings) <> 1 THEN false
             ELSE array_position(convert_warnings, NULL) IS NULL
                  AND strpos(array_to_string(convert_warnings, ''), chr(10)) = 0
                  AND array_to_string(convert_warnings, chr(10)) || chr(10) ~ ('^(WARN:CONVERT_('
                      'BULLET|CHART|COMMENT|EMBEDDED|FILLED_FIELD|FORMULA|HEADER_FOOTER|HEADING_IN_TABLE|HIDDEN|IMAGE|MARGIN_LINE|'
                      'NUMBER_SHAPE|OCR_LAYER|OVERLAP|PII_ACCOUNT_NUMBER|PII_CARD_NUMBER|PII_DRIVER_LICENSE_NUMBER|'
                      'PII_PASSPORT_NUMBER|PII_PHONE_NUMBER|PII_RESIDENT_REGISTRATION_NUMBER|PLACEHOLDER|ROTATED|RUBY|SMARTART|'
                      'SYMBOL|TEXT_BESIDE_TABLE|TOC|TWO_COLUMNS|UNREADABLE|UNREAD_PAGE|UNUSED_HEADING|UNUSED_NOTE|WORD_ART'
                      '):[1-9][0-9]*(:p[0-9]+(-[0-9]+)?(,p[0-9]+(-[0-9]+)?)*)?\n)+$') END);

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_upload_formats,
    ADD CONSTRAINT chk_system_setting_upload_formats CHECK (
        setting_key <> 'upload_formats' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['allowed', 'review', 'max_pages', 'timeout_seconds'],
                                        ARRAY['allowed', 'review', 'max_pages', 'timeout_seconds'])
            AND public.fn_setting_is_list(setting_value -> 'allowed', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' ? 'md'
            AND public.fn_setting_is_list(setting_value -> 'review', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' @> (setting_value -> 'review')
            AND public.fn_setting_is_int(setting_value -> 'max_pages', 1, 600)
            AND public.fn_setting_is_int(setting_value -> 'timeout_seconds', 5, 300), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_upload_formats;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: upload_formats. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
