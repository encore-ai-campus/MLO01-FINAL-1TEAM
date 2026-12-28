-- Personal data found in a document goes to a reviewer, and the text is no longer hidden when it is stored.
-- 1. Table document_pii_finding: one row for every place found in a version, by the characters of document_version.raw_markdown, header
--    included. The first character is 0 and end_at is the one after the last. The value itself is never stored here. rag_pipeline adds
--    rows, rag_app reads them. A version that was stored before has no row. Rows go away with their version.
-- 2. fn_hide_rejected_text(), run by one trigger on document_version. Nobody may call it.
--    When a waiting version is rejected, every place found in it is overwritten with the same number of signs and the chunks of that
--    version are deleted: the version row stays for good, so the values would too. Spaces, line ends, | and - stay, so lines and tables
--    keep their shape and the rows of the table still point at the right places. content_hash stays: it is the hash of what was sent.
--    The title of a new document was copied from that version, so what was found in the title is hidden in document.title too. A document
--    that was ever published keeps its title: it is the title of the published version.
--    When the text of a version changes (offboarding), its rows are deleted: they no longer point at the right places. rag_pipeline adds
--    new ones in the same transaction.
-- 3. Items of the setting input_pii_policy (rag_shared/policy_settings/input_pii_policy.py). Both may be missing, so every value that was
--    accepted still is.
--    feedback: off leaves a feedback as it was written, protect refuses or hides personal data in it. A missing item means off.
--    documents: only review for now, the same as a missing item.
--    test_system_setting_checks.py compares the judgement with the model.
-- No stored row changes and no older version is looked at again.
-- Release order: stop the intake, let the worker finish its queue, approve or reject every waiting version and wait for those jobs, stop the
-- other applications, this increment, every application, intake and worker, then save the setting. A version that still waits has no row
-- in the new table: it can be approved without a reason, and nothing in it is hidden when it is rejected. This finds them:
--   SELECT doc_id, doc_version FROM public.document_version WHERE version_status = 'pending_review';
-- An older application works on this database, but does not start on a stored input_pii_policy that names feedback or documents, and
-- publishes a waiting version without asking for the reason.
-- Undo: infra/database/proposals/v2.4/pii-review.rollback.sql. Safe to run twice.
DO $pii_review_contract$
BEGIN
    IF EXISTS (
        SELECT FROM unnest(ARRAY['public.system_setting', 'public.document', 'public.document_version', 'public.chunk_history']::regclass[]) AS t(name)
        JOIN pg_catalog.pg_class c ON c.oid = t.name WHERE c.relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The review of personal data requires system_setting, document, document_version and chunk_history to be owned by the migration role';
    END IF;
END;
$pii_review_contract$;

CREATE TABLE IF NOT EXISTS public.document_pii_finding (
    version_id UUID NOT NULL REFERENCES public.document_version (version_id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CONSTRAINT chk_document_pii_finding_kind CHECK (kind IN (
        'resident_registration_number', 'driver_license_number', 'card_number', 'account_number', 'passport_number', 'phone_number', 'salary')),
    start_at   INTEGER NOT NULL,
    end_at     INTEGER NOT NULL,
    found_by   TEXT NOT NULL CONSTRAINT chk_document_pii_finding_found_by CHECK (found_by = 'rule'),
    PRIMARY KEY (version_id, start_at, end_at, kind),
    CONSTRAINT chk_document_pii_finding_place CHECK (0 <= start_at AND start_at < end_at)
);
COMMENT ON TABLE public.document_pii_finding IS 'Places of personal data in document_version.raw_markdown, by characters from 0. Never the value.';
GRANT SELECT ON public.document_pii_finding TO rag_app;
GRANT INSERT ON public.document_pii_finding TO rag_pipeline;

CREATE OR REPLACE FUNCTION public.fn_hide_rejected_text()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_places INT4MULTIRANGE;
    v_words TEXT;
BEGIN
    IF NEW.raw_markdown IS DISTINCT FROM OLD.raw_markdown THEN
        DELETE FROM public.document_pii_finding WHERE version_id = NEW.version_id;
    END IF;
    IF NOT (OLD.version_status = 'pending_review' AND NEW.version_status = 'rejected') THEN
        RETURN NEW;
    END IF;
    SELECT range_agg(int4range(start_at + 1, end_at + 1)) INTO v_places
    FROM public.document_pii_finding WHERE version_id = NEW.version_id;
    FOR v_words IN
        SELECT substr(NEW.raw_markdown, start_at + 1, end_at - start_at) FROM public.document_pii_finding
        WHERE version_id = NEW.version_id AND end_at <= strpos(NEW.raw_markdown, E'\n---\n')  -- in the header: the title
        ORDER BY end_at - start_at DESC  -- one may be the end of another: the longer one first
    LOOP
        UPDATE public.document d SET title = replace(d.title, v_words, regexp_replace(v_words, '[^\s|-]', '●', 'g'))
        WHERE d.doc_id = NEW.doc_id AND strpos(d.title, v_words) > 0
          AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
    END LOOP;
    IF v_places IS NOT NULL THEN
        SELECT string_agg(CASE WHEN v_places @> place::int AND letter !~ '[\s|-]' THEN '●' ELSE letter END, '' ORDER BY place)
        INTO NEW.raw_markdown
        FROM unnest(string_to_array(NEW.raw_markdown, NULL)) WITH ORDINALITY AS t(letter, place);
        DELETE FROM public.chunk_history WHERE version_id = NEW.version_id;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_hide_rejected_text() FROM PUBLIC;

CREATE OR REPLACE TRIGGER trg_hide_rejected_text
    BEFORE UPDATE OF version_status, raw_markdown ON public.document_version
    FOR EACH ROW EXECUTE FUNCTION public.fn_hide_rejected_text();

-- The check of 20261231_10 with feedback and documents added.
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
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['block_types', 'mask_types', 'person_titles', 'questions', 'feedback', 'documents'])
            AND public.fn_setting_is_list(v_block, labels)
            AND public.fn_setting_is_list(v_mask, labels)
            AND public.fn_setting_is_words(coalesce(p_value -> 'person_titles', '[]'))
            AND coalesce(p_value -> 'questions', '"off"') IN ('"off"'::jsonb, '"mask"'::jsonb)
            AND coalesce(p_value -> 'feedback', '"off"') IN ('"off"'::jsonb, '"protect"'::jsonb)
            AND coalesce(p_value -> 'documents', '"review"') = '"review"'::jsonb) THEN
        RETURN false;
    END IF;
    RETURN v_block @> '["resident_registration_number", "driver_license_number", "card_number", "account_number",
                        "passport_number"]'
       AND NOT v_block ?| ARRAY(SELECT jsonb_array_elements_text(v_mask))
       AND jsonb_array_length(v_block) + jsonb_array_length(v_mask) = cardinality(labels);
END;
$$;
