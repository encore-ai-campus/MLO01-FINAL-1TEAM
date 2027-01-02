-- Undo 20261231_11, as the migration role and in one transaction. First put back the older applications: a newer one writes the item embedding
-- in every record of an answer, and from here on the database refuses that. If a newer one has to stay, store answer_record with mode off first.
-- Waiting rows lose the item embedding, otherwise they could not be moved to the audit when feedback comes. Rows of auth_audit_log keep it: the
-- audit is never changed, and the guard looks at new rows only.
-- Stops while the company has its own split numbers: older workers would split new documents by the old constants, next to chunks made with
-- the other numbers. Rows with the numbers of the
-- application may stay: older applications and workers do not read them.
-- The row 20261231_11 stays in db_release.migration_history. Unless the file is applied again at once, an administrator deletes that row
-- (and only when it is the last one):
--   DELETE FROM db_release.migration_history WHERE version = '20261231_11';
DO $index_profile_undo$
BEGIN
    IF EXISTS (SELECT FROM public.pipeline_checkpoint WHERE pipeline_name = 'index-profile' AND metadata_json <> '{"chunking": {"target_min_chars": 280, "target_max_chars": 880, "short_unit_chars": 220, "orphan_tail_chars": 150, "tail_merge_max_chars": 1050, "table_max_chars": 1100, "heading_extra_chars": 250, "tiny_chars": 40, "body_min_tokens": 250, "law_lead_max_chars": 120, "law_lead_min_chars": 12, "lead_repeat_max_chars": 40, "lead_repeat_prefix_chars": 15}}'::jsonb)
       OR EXISTS (SELECT FROM public.system_setting WHERE setting_key = 'index_profile' AND setting_value <> '{"chunking": {"target_min_chars": 280, "target_max_chars": 880, "short_unit_chars": 220, "orphan_tail_chars": 150, "tail_merge_max_chars": 1050, "table_max_chars": 1100, "heading_extra_chars": 250, "tiny_chars": 40, "body_min_tokens": 250, "law_lead_max_chars": 120, "law_lead_min_chars": 12, "lead_repeat_max_chars": 40, "lead_repeat_prefix_chars": 15}}'::jsonb) THEN
        RAISE EXCEPTION 'The company splits documents by its own numbers (index_profile); an older worker would mix them with the old constants';
    END IF;
END;
$index_profile_undo$;
LOCK TABLE public.answer_pending IN SHARE ROW EXCLUSIVE MODE;  -- no record with the item comes in between
UPDATE public.answer_pending SET event = event - 'embedding' WHERE event ? 'embedding';

-- The items of a qa_answer audit: exactly these, never text of the question or the answer.
CREATE OR REPLACE FUNCTION public.fn_is_qa_answer(p_event JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_event, ARRAY['trace_id', 'answered_at', 'result', 'llm', 'docs'],
                                    ARRAY['trace_id', 'answered_at', 'result', 'llm', 'docs'])
        AND jsonb_typeof(p_event -> 'trace_id') = 'string' AND p_event ->> 'trace_id' ~ '^[a-z]{1,8}-[0-9a-f]{32}$'
        AND jsonb_typeof(p_event -> 'answered_at') = 'string'
        AND p_event ->> 'answered_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{3}[+]09:00$'
        AND public.fn_setting_is_choice(p_event -> 'result', ARRAY['answered', 'insufficient', 'fallback', 'failed'])
        AND public.fn_setting_is_choice(p_event -> 'llm', ARRAY['none', 'local', 'remote'])
        AND CASE WHEN jsonb_typeof(p_event -> 'docs') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_event -> 'docs') AS d(doc) WHERE NOT coalesce(
                public.fn_setting_is_object(d.doc, ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'],
                                            ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'])
                AND jsonb_typeof(d.doc -> 'doc_id') = 'string' AND length(d.doc ->> 'doc_id') <= 64
                AND d.doc ->> 'doc_id' ~ '^[A-Z0-9_]+(?:-[A-Z0-9_]+)*$'
                AND jsonb_typeof(d.doc -> 'version_id') = 'string'
                AND d.doc ->> 'version_id' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
                AND (d.doc -> 'security_level' = 'null'
                     OR public.fn_setting_is_choice(d.doc -> 'security_level', ARRAY['A', 'B', 'C', 'D']))
                AND jsonb_typeof(d.doc -> 'shown') = 'boolean' AND jsonb_typeof(d.doc -> 'sent') = 'boolean', false)) END, false)
$$;

ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_index_profile;
DROP FUNCTION IF EXISTS public.fn_check_setting_index_profile(JSONB);
