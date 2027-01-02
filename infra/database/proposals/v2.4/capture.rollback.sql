-- Undo 20261231_08, as the migration role and in one transaction. The applications may stay: without the check the API still refuses a
-- wrong value. The row capture stays and an older application does not read it. Safe to run twice.
-- The row 20261231_08 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, or the next release leaves the file out:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_08';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_capture;
DROP FUNCTION IF EXISTS public.fn_check_setting_capture(JSONB);
