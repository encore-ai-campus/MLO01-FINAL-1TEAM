-- Stored values our code reads as flat lists or JSON objects are refused by the DB when they have another shape, instead
-- of breaking every reader later. One constraint per column so the name tells which column failed.
-- Flat lists (no NULL element, one dimension; an empty list passes and a nullable column still takes NULL as a whole):
--   document.allowed_depts (change-request scope; the sync trigger copies it onto concepts),
--   ontology_concept.synonyms, related_doc_ids and allowed_depts (concept list, search dictionary load, term checks),
--   pipeline_job.reservation_warnings (reservation reconcile), document_intake.warnings (upload job status).
-- JSON objects (any other JSON value is refused):
--   review_task.payload_json (candidate list, detail and decision), knowledge_assertion.condition_json (conflict edges of
--   the collaboration graph; clause_pair and priority_rule, the two keys the graph reads, are strings when present),
--   pipeline_job.restore_payload (restore jobs), pipeline_checkpoint.metadata_json (pack install checkpoints; the archive
--   guard reads keys from it).
-- CASE keeps array_position away from multi-dimensional arrays (it would raise 0A000 instead of a check violation) and
-- every result is true or false.
-- If a stored row already fails a new check the migration stops and names the table and column (never the value).
-- Re-running drops and re-adds the ten constraints.
-- Locks: the release runner takes SHARE on every app table first, so it can deadlock with an app transaction already
-- running; PG then cancels either that one request or the whole release, and neither is left half applied. The ALTER
-- order (document before concept and assertion, job before intake) only keeps a hand-run psql from crossing the app.
-- Prerequisite: the migration role owns the seven tables (review_task is moved to it before 20261209_01).

DO $stored_value_contract$
DECLARE
    v_table TEXT;
BEGIN
    FOREACH v_table IN ARRAY ARRAY['document', 'ontology_concept', 'knowledge_assertion', 'review_task', 'pipeline_job',
                                   'document_intake', 'pipeline_checkpoint'] LOOP
        IF NOT EXISTS (
            SELECT FROM pg_catalog.pg_class
            WHERE oid = ('public.' || v_table)::regclass AND relowner = current_user::regrole
        ) THEN
            RAISE EXCEPTION 'Stored value checks require public.% to be owned by the migration role', v_table;
        END IF;
    END LOOP;
END;
$stored_value_contract$;

ALTER TABLE public.document
    DROP CONSTRAINT IF EXISTS chk_document_allowed_depts_items,
    ADD CONSTRAINT chk_document_allowed_depts_items CHECK (
        CASE WHEN coalesce(array_ndims(allowed_depts), 1) = 1 THEN array_position(allowed_depts, NULL) IS NULL ELSE false END)
        NOT VALID;

ALTER TABLE public.ontology_concept
    DROP CONSTRAINT IF EXISTS chk_ontology_concept_synonyms_items,
    DROP CONSTRAINT IF EXISTS chk_ontology_concept_related_doc_ids_items,
    DROP CONSTRAINT IF EXISTS chk_ontology_concept_allowed_depts_items,
    ADD CONSTRAINT chk_ontology_concept_synonyms_items CHECK (
        CASE WHEN coalesce(array_ndims(synonyms), 1) = 1 THEN array_position(synonyms, NULL) IS NULL ELSE false END)
        NOT VALID,
    ADD CONSTRAINT chk_ontology_concept_related_doc_ids_items CHECK (
        CASE WHEN coalesce(array_ndims(related_doc_ids), 1) = 1 THEN array_position(related_doc_ids, NULL) IS NULL ELSE false END)
        NOT VALID,
    ADD CONSTRAINT chk_ontology_concept_allowed_depts_items CHECK (
        CASE WHEN coalesce(array_ndims(allowed_depts), 1) = 1 THEN array_position(allowed_depts, NULL) IS NULL ELSE false END)
        NOT VALID;

ALTER TABLE public.knowledge_assertion
    DROP CONSTRAINT IF EXISTS chk_knowledge_assertion_condition_object,
    ADD CONSTRAINT chk_knowledge_assertion_condition_object CHECK (coalesce(
        jsonb_typeof(condition_json) = 'object'
        AND coalesce(jsonb_typeof(condition_json -> 'clause_pair'), 'string') = 'string'
        AND coalesce(jsonb_typeof(condition_json -> 'priority_rule'), 'string') = 'string', false))
        NOT VALID;

ALTER TABLE public.review_task
    DROP CONSTRAINT IF EXISTS chk_review_task_payload_object,
    ADD CONSTRAINT chk_review_task_payload_object CHECK (coalesce(jsonb_typeof(payload_json) = 'object', false)) NOT VALID;

ALTER TABLE public.pipeline_job
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_reservation_warnings_items,
    DROP CONSTRAINT IF EXISTS chk_pipeline_job_restore_payload_object,
    ADD CONSTRAINT chk_pipeline_job_reservation_warnings_items CHECK (
        CASE WHEN coalesce(array_ndims(reservation_warnings), 1) = 1 THEN array_position(reservation_warnings, NULL) IS NULL
        ELSE false END)
        NOT VALID,
    ADD CONSTRAINT chk_pipeline_job_restore_payload_object CHECK (coalesce(jsonb_typeof(restore_payload) = 'object', false))
        NOT VALID;

ALTER TABLE public.document_intake
    DROP CONSTRAINT IF EXISTS chk_document_intake_warnings_items,
    ADD CONSTRAINT chk_document_intake_warnings_items CHECK (
        CASE WHEN coalesce(array_ndims(warnings), 1) = 1 THEN array_position(warnings, NULL) IS NULL ELSE false END)
        NOT VALID;

ALTER TABLE public.pipeline_checkpoint
    DROP CONSTRAINT IF EXISTS chk_pipeline_checkpoint_metadata_object,
    ADD CONSTRAINT chk_pipeline_checkpoint_metadata_object CHECK (coalesce(jsonb_typeof(metadata_json) = 'object', false))
        NOT VALID;

-- Validate one constraint at a time so stored rows that fail are reported by table and column. Values are not printed.
DO $stored_value_validate$
DECLARE
    v_check RECORD;
    v_failed TEXT[] := '{}';
BEGIN
    FOR v_check IN SELECT * FROM (VALUES
        ('document', 'allowed_depts', 'chk_document_allowed_depts_items'),
        ('ontology_concept', 'synonyms', 'chk_ontology_concept_synonyms_items'),
        ('ontology_concept', 'related_doc_ids', 'chk_ontology_concept_related_doc_ids_items'),
        ('ontology_concept', 'allowed_depts', 'chk_ontology_concept_allowed_depts_items'),
        ('knowledge_assertion', 'condition_json', 'chk_knowledge_assertion_condition_object'),
        ('review_task', 'payload_json', 'chk_review_task_payload_object'),
        ('pipeline_job', 'reservation_warnings', 'chk_pipeline_job_reservation_warnings_items'),
        ('pipeline_job', 'restore_payload', 'chk_pipeline_job_restore_payload_object'),
        ('document_intake', 'warnings', 'chk_document_intake_warnings_items'),
        ('pipeline_checkpoint', 'metadata_json', 'chk_pipeline_checkpoint_metadata_object')) AS c(tbl, col, con) LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', v_check.tbl, v_check.con);
        EXCEPTION WHEN check_violation THEN
            v_failed := v_failed || (v_check.tbl || '.' || v_check.col);
        END;
    END LOOP;
    IF cardinality(v_failed) > 0 THEN
        RAISE EXCEPTION 'Stored rows fail the new value checks for: %. Fix those rows by hand, then re-run',
            array_to_string(v_failed, ', ');
    END IF;
END;
$stored_value_validate$;
