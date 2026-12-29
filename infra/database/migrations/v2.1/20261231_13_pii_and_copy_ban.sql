-- Follow-up of 20261231_12.
-- 1. fn_hide_rejected_text() names the blanks it leaves. \s follows the locale of the database: with some locales it also takes the wide
--    blank and the no-break space, and the application (rag_shared/cleanse.py, hide) leaves only the six of ASCII. Both now write the
--    same text everywhere. Nothing else in the function changes. test_pii_review.py compares both.
-- No stored row changes.
-- Release order: this increment, then the applications. An older application works on this database.
-- Undo: infra/database/proposals/v2.4/pii-and-copy-ban.rollback.sql. Safe to run twice.
DO $pii_contract$
BEGIN
    IF to_regprocedure('public.fn_hide_rejected_text()') IS NULL THEN
        RAISE EXCEPTION '20261231_12 must be applied first';
    END IF;
END;
$pii_contract$;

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
        UPDATE public.document d SET title = replace(d.title, v_words, regexp_replace(v_words, '[^ \t\n\v\f\r|-]', '●', 'g'))
        WHERE d.doc_id = NEW.doc_id AND strpos(d.title, v_words) > 0
          AND NOT EXISTS (SELECT FROM public.document_version v WHERE v.doc_id = d.doc_id AND v.version_status IN ('active', 'archived'));
    END LOOP;
    IF v_places IS NOT NULL THEN
        SELECT string_agg(CASE WHEN v_places @> place::int AND letter !~ '[ \t\n\v\f\r|-]' THEN '●' ELSE letter END, '' ORDER BY place)
        INTO NEW.raw_markdown
        FROM unnest(string_to_array(NEW.raw_markdown, NULL)) WITH ORDINALITY AS t(letter, place);
        DELETE FROM public.chunk_history WHERE version_id = NEW.version_id;
    END IF;
    RETURN NEW;
END;
$$;
