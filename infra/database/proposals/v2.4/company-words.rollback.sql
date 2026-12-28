-- Undo 20261231_10, as the migration role and in one transaction. First stop the applications and put back the older ones.
-- The row question_words stays: an older application does not read it, and applying 20261231_10 again uses it again.
-- The row 20261231_10 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, so that the release tool knows it has to apply the file again:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_10';
-- Safe to run twice.
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_question_words;
DROP FUNCTION IF EXISTS public.fn_check_setting_question_words(JSONB);
DROP FUNCTION IF EXISTS public.fn_setting_is_words(JSONB);
