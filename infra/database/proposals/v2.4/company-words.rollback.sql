-- Undo 20261231_10, as the migration role and in one transaction. First stop the applications and put back the older ones.
-- It changes nothing and stops while the stored input_pii_policy names person_titles or questions, because an older application does not
-- start on it. They are not removed here: without them the pay of the people who carry the titles and the personal data in questions are
-- no longer hidden. An administrator saves input_pii_policy with an empty person_titles and questions off through the policy API first;
-- the application then leaves both items out.
-- The row question_words stays: an older application does not read it, and applying 20261231_10 again uses it again.
-- The row 20261231_10 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- too, so that the release tool knows it has to apply the file again:
--   DELETE FROM db_release.migration_history WHERE version = '20261231_10';
-- Safe to run twice.
DO $undo_order$
BEGIN
    IF to_regclass('public.document_pii_finding') IS NOT NULL
       OR EXISTS (
           SELECT FROM pg_catalog.pg_proc
           WHERE oid = to_regprocedure('public.fn_check_setting_input_pii_policy(jsonb)') AND prosrc LIKE '%''feedback''%'
       ) THEN
        RAISE EXCEPTION 'Undo 20261231_13 and 20261231_12 first (pii-and-copy-ban.rollback.sql, pii-review.rollback.sql): they depend on fn_setting_is_words and input_pii_policy';
    END IF;
END;
$undo_order$;
DO $stored_items$
BEGIN
    IF EXISTS (SELECT FROM public.system_setting WHERE setting_key = 'input_pii_policy' AND setting_value ?| ARRAY['person_titles', 'questions']) THEN
        RAISE EXCEPTION 'The stored input_pii_policy names person_titles or questions. Save it with an empty person_titles and questions off through the policy API first, then run this again';
    END IF;
END;
$stored_items$;

-- The check of 20261223_02.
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
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)) THEN
        RETURN false;
    END IF;
    RETURN v_block @> '["resident_registration_number", "driver_license_number", "card_number", "account_number",
                        "passport_number"]'
       AND NOT v_block ?| ARRAY(SELECT jsonb_array_elements_text(v_mask))
       AND jsonb_array_length(v_block) + jsonb_array_length(v_mask) = cardinality(labels);
END;
$$;

ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_question_words;
DROP FUNCTION IF EXISTS public.fn_check_setting_question_words(JSONB);
DROP FUNCTION IF EXISTS public.fn_setting_is_words(JSONB);
