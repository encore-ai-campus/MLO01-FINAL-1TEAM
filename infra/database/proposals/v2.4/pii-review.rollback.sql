-- Undo 20261231_12, as the migration role and in one transaction. First stop the applications and the workers and put back the older ones.
-- It changes nothing and stops in two cases.
-- 1. The stored input_pii_policy names feedback or documents: an older application does not start on it. They are not removed here,
--    because without them a feedback is no longer protected. An administrator saves the setting with feedback off through the policy API
--    first; the application then leaves both items out.
-- 2. A waiting version has places of personal data: an older application publishes it without showing them. Approve or reject those
--    versions first. A rejected version is hidden by the trigger that this file removes.
-- The rows of document_pii_finding are lost: they hold places, not values. Versions that were approved stay as they were written, and
-- rejected ones stay hidden, as do the titles of their documents.
-- The row 20261231_12 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, so that the release tool knows it has to apply the file again:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_12';
-- Safe to run twice.
DO $undo_order$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_attribute
        WHERE attrelid = to_regclass('public.document_pii_finding') AND attname = 'score' AND NOT attisdropped
    ) OR has_column_privilege('rag_pipeline', 'public.user_account', 'name', 'SELECT') THEN
        RAISE EXCEPTION 'Undo 20261231_13 first (pii-and-copy-ban.rollback.sql): it extends document_pii_finding and grants user_account.name';
    END IF;
END;
$undo_order$;
DO $stored_items$
DECLARE
    v_waiting BOOLEAN := false;
BEGIN
    IF EXISTS (SELECT FROM public.system_setting WHERE setting_key = 'input_pii_policy' AND setting_value ?| ARRAY['feedback', 'documents']) THEN
        RAISE EXCEPTION 'The stored input_pii_policy names feedback or documents. Save it with feedback off through the policy API first, then run this again';
    END IF;
    IF to_regclass('public.document_pii_finding') IS NOT NULL THEN
        LOCK TABLE public.document_pii_finding IN ACCESS EXCLUSIVE MODE;
        SELECT EXISTS (SELECT FROM public.document_pii_finding f JOIN public.document_version v USING (version_id)
                       WHERE v.version_status = 'pending_review') INTO v_waiting;
    END IF;
    IF v_waiting THEN
        RAISE EXCEPTION 'A waiting version has places of personal data. Approve or reject it first, then run this again';
    END IF;
END;
$stored_items$;

DROP TRIGGER IF EXISTS trg_hide_rejected_text ON public.document_version;
DROP FUNCTION IF EXISTS public.fn_hide_rejected_text();
DROP TABLE IF EXISTS public.document_pii_finding;

-- The check of 20261231_10.
CREATE OR REPLACE FUNCTION public.fn_check_setting_input_pii_policy(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    labels CONSTANT TEXT[] := ARRAY['resident_registration_number', 'driver_license_number', 'card_number', 'account_number',
                                    'passport_number', 'phone_number', 'salary'];
    v_block JSONB := coalesce(p_value -> 'block_types', '["resident_registration_number", "driver_license_number",
                                                          "card_number", "account_number", "passport_number"]');
    v_mask JSONB := coalesce(p_value -> 'mask_types', '["phone_number", "salary"]');
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types', 'person_titles', 'questions'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)
            AND public.fn_setting_is_words(coalesce(p_value -> 'person_titles', '[]'))
            AND coalesce(p_value -> 'questions', '"off"') IN ('"off"'::jsonb, '"mask"'::jsonb)) THEN
        RETURN false;
    END IF;
    RETURN v_block @> '["resident_registration_number", "driver_license_number", "card_number", "account_number",
                        "passport_number"]'
       AND NOT v_block ?| ARRAY(SELECT jsonb_array_elements_text(v_mask))
       AND jsonb_array_length(v_block) + jsonb_array_length(v_mask) = cardinality(labels);
END;
$$;
