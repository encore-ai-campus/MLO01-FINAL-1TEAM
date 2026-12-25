-- Law synchronization (python -m rag_pipeline.jobs law_sync) and the clean-up of law chunks nobody searches any more.
-- 1. fn_purge_law_chunks() deletes law_chunk rows of versions that are turned off (law_reference.status = 'repealed') and never
-- come back: rows of the first pack (doc_code ending in -Pnn, replaced by one row per version), and versions replaced by
-- another text while their law still has a version in use. A law the company excluded has no version in use, so its chunks
-- stay and it can be turned on again without embedding it once more. law_reference rows are never deleted.
-- Nothing is deleted while a law pack is being installed: the installer continues only when its earlier rows are unchanged.
-- 2. A CHECK for system_setting law_sync with the same rules as rag_shared/policy_settings/law_sync.py;
-- test_system_setting_checks.py compares both on generated values. If a stored row already fails, the migration stops
-- and names the key (never the value).
-- The right to read law_reference is given by the release prepare file, not here: only an administrator can do it.
DO $law_sync_contract$
BEGIN
    IF (
        SELECT count(*) FROM pg_catalog.pg_class
        WHERE oid IN ('public.law_chunk'::regclass, 'public.system_setting'::regclass) AND relowner = current_user::regrole
    ) <> 2 THEN
        RAISE EXCEPTION 'Migration role must own public.law_chunk and public.system_setting';
    END IF;
    IF NOT (pg_catalog.has_table_privilege(current_user, 'public.law_reference', 'SELECT')
            AND pg_catalog.has_table_privilege(current_user, 'public.pipeline_checkpoint', 'SELECT')) THEN
        RAISE EXCEPTION 'Migration role must read public.law_reference and public.pipeline_checkpoint';
    END IF;
END;
$law_sync_contract$;

CREATE OR REPLACE FUNCTION public.fn_purge_law_chunks()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_deleted INT;
BEGIN
    IF EXISTS (SELECT FROM public.pipeline_checkpoint WHERE pipeline_name LIKE 'external-pack:%'
               AND metadata_json ->> 'kind' = 'law' AND metadata_json ->> 'status' = 'installing') THEN
        RETURN 0;
    END IF;
    DELETE FROM public.law_chunk c
    USING public.law_reference r
    WHERE c.law_version_id = r.law_version_id
      AND r.status = 'repealed'
      AND (r.doc_code ~ '-P[0-9]+$'
           OR EXISTS (SELECT FROM public.law_reference n WHERE n.doc_code = r.doc_code AND n.status = 'active'));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_purge_law_chunks() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_purge_law_chunks() TO rag_batch;

-- All three items are required. A law number is six digits, an administrative rule is ADM- and digits without a leading zero.
-- An unknown number has a valid form and is accepted; the job reports it.
CREATE OR REPLACE FUNCTION public.fn_check_setting_law_sync(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['enabled', 'extra_law_ids', 'excluded_law_ids'],
                                        ARRAY['enabled', 'extra_law_ids', 'excluded_law_ids'])
            AND jsonb_typeof(p_value -> 'enabled') = 'boolean'
            AND public.fn_setting_is_list(p_value -> 'extra_law_ids', NULL)
            AND public.fn_setting_is_list(p_value -> 'excluded_law_ids', NULL)) THEN
        RETURN false;
    END IF;
    -- Every number has the right form, and none is in both lists (each list is already free of duplicates).
    RETURN NOT EXISTS (
        SELECT FROM jsonb_array_elements_text((p_value -> 'extra_law_ids') || (p_value -> 'excluded_law_ids')) AS e(law_id)
        GROUP BY e.law_id HAVING count(*) > 1 OR e.law_id !~ '^([0-9]{6}|ADM-[1-9][0-9]{0,19})$'
    );
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_law_sync(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_law_sync(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_law_sync,
    ADD CONSTRAINT chk_system_setting_law_sync CHECK (
        setting_key <> 'law_sync' OR coalesce(public.fn_check_setting_law_sync(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_law_sync;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: law_sync. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
