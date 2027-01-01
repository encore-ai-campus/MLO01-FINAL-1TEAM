-- Undo 20261231_09, as the migration role and in one transaction. Put the earlier PIPE image back first: a worker of this release that has the
-- address of the text reading server keeps reading scanned documents. The row scan stays and an older application does not read it.
-- The wider check on document_version.convert_warnings stays too: versions already hold the new warnings, and an older application never
-- writes them and passes over them. Safe to run twice.
-- The row 20261231_09 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, or the next release leaves the file out:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_09';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_scan;
DROP FUNCTION IF EXISTS public.fn_check_setting_scan(JSONB);
