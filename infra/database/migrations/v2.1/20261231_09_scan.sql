-- Scanned PDF pages are read by a text reading server inside the company.
-- 1. CHECK constraint for the setting key scan: whether scanned pages are read, how many pages of one document and for how long in all.
--    Same judgement as rag_shared/policy_settings/scan.py; test_system_setting_checks.py compares both on generated values. Every item is
--    required.
-- 2. document_version.convert_warnings also takes WARN:CONVERT_ SCANNED_PAGE (read from a picture), STAMP (a red stamp may hide text),
--    MAYBE_TABLE (a table guessed from the places of the pieces) and CHART_READ (values read from a chart). The other forms stay as in
--    20261231_06. The form is the one in rag_pipeline/convert/errors.py; test_upload_format_checks.py compares both.
-- That a version read from a picture always waits for review is not a setting. The pictures are never stored, so there is no table.
-- No table, column, row or grant on a table changes.
-- Release order: this increment, then PIPE and API. A worker that runs before it fails the scanned documents. An older application ignores
-- the row and shows the new warnings as they are.
-- If a stored row already fails a check the migration stops and names the key (never the value).
-- Undo: infra/database/proposals/v2.4/scan.rollback.sql. Safe to run twice.

DO $scan_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) OR NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document_version'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The scan checks require public.system_setting and public.document_version to be owned by the migration role';
    END IF;
END;
$scan_contract$;

-- One text of lines, as in 20261226_01: an item with a line break is refused first, and CASE keeps array_position away from other shapes.
ALTER TABLE public.document_version
    DROP CONSTRAINT IF EXISTS chk_document_version_convert_warnings,
    ADD CONSTRAINT chk_document_version_convert_warnings CHECK (
        CASE WHEN cardinality(convert_warnings) = 0 THEN true
             WHEN array_ndims(convert_warnings) <> 1 THEN false
             ELSE array_position(convert_warnings, NULL) IS NULL
                  AND strpos(array_to_string(convert_warnings, ''), chr(10)) = 0
                  AND array_to_string(convert_warnings, chr(10)) || chr(10) ~ ('^(WARN:(DEPT_OWNER_DIFF|CHANGED_SINCE_IMPORT|CONVERT_('
                      'BULLET|CHART|CHART_READ|COMMENT|EMBEDDED|FILLED_FIELD|FORMULA|HEADER_FOOTER|HEADING_IN_TABLE|HIDDEN|IMAGE|'
                      'MARGIN_LINE|MAYBE_TABLE|NUMBER_SHAPE|OCR_LAYER|OVERLAP|PII_ACCOUNT_NUMBER|PII_CARD_NUMBER|'
                      'PII_DRIVER_LICENSE_NUMBER|PII_PASSPORT_NUMBER|PII_PHONE_NUMBER|PII_RESIDENT_REGISTRATION_NUMBER|PLACEHOLDER|'
                      'ROTATED|RUBY|SCANNED_PAGE|SMARTART|STAMP|SYMBOL|TEXT_BESIDE_TABLE|TOC|TWO_COLUMNS|UNREADABLE|UNREAD_PAGE|'
                      'UNUSED_HEADING|UNUSED_NOTE|WORD_ART'
                      '):[1-9][0-9]*(:p[0-9]+(-[0-9]+)?(,p[0-9]+(-[0-9]+)?)*)?|(SALARY_HIDDEN|SALARY_LEFT):[1-9][0-9]*)\n)+$') END);

CREATE OR REPLACE FUNCTION public.fn_check_setting_scan(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['enabled', 'max_pages', 'timeout_seconds'];
BEGIN
    RETURN coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND jsonb_typeof(p_value -> 'enabled') = 'boolean'
        AND public.fn_setting_is_int(p_value -> 'max_pages', 1, 600)
        AND public.fn_setting_is_int(p_value -> 'timeout_seconds', 10, 3600),
        false);
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_scan(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_scan(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_scan,
    ADD CONSTRAINT chk_system_setting_scan CHECK (
        setting_key <> 'scan' OR coalesce(public.fn_check_setting_scan(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_scan;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: scan. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
