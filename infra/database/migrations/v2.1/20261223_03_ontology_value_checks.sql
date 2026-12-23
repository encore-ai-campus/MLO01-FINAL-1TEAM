-- Values the ontology code cannot read are refused by the DB instead of breaking every reader later.
-- ontology_concept.synonyms, related_doc_ids and allowed_depts are read as flat lists of strings (concept list, the
-- search dictionary load, new-concept term checks): a NULL element or a multi-dimensional array is refused.
-- document.allowed_depts gets the same check: the change-request scope sorts a source document's reading depts, and the
-- document sync trigger copies them onto concepts.
-- review_task.payload_json is read as a JSON object by the candidate list, detail and decision: any other JSON value is
-- refused for every task type (the pipeline writes the '{}' default, the change-request API writes an object).
-- One constraint per column so the name tells which column failed. CASE keeps array_position away from
-- multi-dimensional arrays (it would raise 0A000 instead of a check violation) and every result is true or false.
-- If a stored row already fails a new check the migration stops and names the table and column (never the value).
-- Re-running drops and re-adds the five constraints.
-- Lock order: document before ontology_concept, as the app does (a document update fires the trigger that updates
-- concepts). The release runner applies this in one transaction with lock_timeout, so a lock wait that still fails
-- rolls everything back and the migration is simply run again.
-- Prerequisite: the migration role owns the three tables (review_task is moved to it before 20261209_01).

DO $ontology_value_contract$
DECLARE
    v_table TEXT;
BEGIN
    FOREACH v_table IN ARRAY ARRAY['document', 'ontology_concept', 'review_task'] LOOP
        IF NOT EXISTS (
            SELECT FROM pg_catalog.pg_class
            WHERE oid = ('public.' || v_table)::regclass AND relowner = current_user::regrole
        ) THEN
            RAISE EXCEPTION 'Ontology value checks require public.% to be owned by the migration role', v_table;
        END IF;
    END LOOP;
END;
$ontology_value_contract$;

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

ALTER TABLE public.review_task
    DROP CONSTRAINT IF EXISTS chk_review_task_payload_object,
    ADD CONSTRAINT chk_review_task_payload_object CHECK (coalesce(jsonb_typeof(payload_json) = 'object', false)) NOT VALID;

-- Validate one constraint at a time so stored rows that fail are reported by table and column. Values are not printed.
DO $ontology_value_validate$
DECLARE
    v_check RECORD;
    v_failed TEXT[] := '{}';
BEGIN
    FOR v_check IN SELECT * FROM (VALUES
        ('document', 'allowed_depts', 'chk_document_allowed_depts_items'),
        ('ontology_concept', 'synonyms', 'chk_ontology_concept_synonyms_items'),
        ('ontology_concept', 'related_doc_ids', 'chk_ontology_concept_related_doc_ids_items'),
        ('ontology_concept', 'allowed_depts', 'chk_ontology_concept_allowed_depts_items'),
        ('review_task', 'payload_json', 'chk_review_task_payload_object')) AS c(tbl, col, con) LOOP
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
$ontology_value_validate$;
