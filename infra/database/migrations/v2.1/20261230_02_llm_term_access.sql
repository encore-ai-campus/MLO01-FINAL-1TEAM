-- Words an LLM took from a document do not reach new readers once they are not words of the current version of the term's document.
-- fn_sync_doc_acl_to_semantics makes a term follow the access of its document. An approved LLM candidate puts words of one version of
-- one document into a term: a whole new term, or a synonym or description added to a term of a pack or a person. When the term's
-- document is opened to more people later, those words may be gone from it, or come from another document that stays closed. So a term
-- with such words keeps its access when the document is widened. When the document moves to other departments it keeps the departments
-- both have; with none in common it is turned off, and turned on again when the document comes back. Only where the words come from
-- counts, not who made the term. A term without added words follows its document exactly as in 20261225_02, and narrowing, grade A,
-- closing and reopening are the same for all terms.
-- The version is payload_json.source_version_id of the approved review_task, which python -m rag_pipeline.jobs llm_candidates writes.
-- Adds one function that no service role may run and replaces one function body. No table, column, row, owner or trigger changes.
-- Safe to run twice. Undo: proposals/v2.4/llm-term-access.rollback.sql (the body of 20261225_02).

DO $llm_term_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = 'public.fn_sync_doc_acl_to_semantics()'::regprocedure AND proowner = current_user::regrole AND prosecdef
    ) THEN
        RAISE EXCEPTION 'Term sync replacement requires the existing definer function to be owned by the migration role';
    END IF;
    IF NOT pg_catalog.has_table_privilege(current_user, 'public.review_task', 'SELECT') THEN
        RAISE EXCEPTION 'Migration role must read public.review_task';
    END IF;
END;
$llm_term_contract$;

-- Whether the term holds words an LLM took from anything but this version. A candidate without a recorded version counts as such.
-- An added synonym counts while it is in the term. A new term and a changed description always count: who edits them later is not known.
CREATE OR REPLACE FUNCTION public.fn_term_has_old_words(p_concept_id TEXT, p_version_id UUID)
RETURNS BOOLEAN
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT FROM public.review_task t
        WHERE t.status = 'approved' AND t.payload_json ->> 'origin' = 'llm'
          AND t.payload_json ->> 'source_version_id' IS DISTINCT FROM p_version_id::text
          AND ((t.task_type = 'ontology_candidate' AND t.payload_json #>> '{values,concept_id}' = p_concept_id)
               OR (t.task_type = 'dict_candidate' AND t.target_id = p_concept_id
                   AND (t.payload_json -> 'values' ? 'description'
                        OR EXISTS (SELECT FROM public.ontology_concept c, unnest(c.synonyms) AS word
                                   WHERE c.concept_id = p_concept_id AND t.payload_json #> '{values,synonyms}' ? word
                                     AND NOT coalesce(t.payload_json #> '{before,synonyms}' ? word, false))))))
$$;
REVOKE ALL ON FUNCTION public.fn_term_has_old_words(TEXT, UUID) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.fn_sync_doc_acl_to_semantics() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $sync$
DECLARE
    -- The reason for keeping terms off existed before this update. The branch below runs only when none is left after it.
    v_was_off BOOLEAN := OLD.current_version_id IS NULL;
    v_access_changed BOOLEAN := (NEW.security_level, NEW.allowed_depts) IS DISTINCT FROM (OLD.security_level, OLD.allowed_depts);
    v_old_words TEXT[] := '{}';  -- terms of this document with words not read from its current version
    v_apart TEXT[] := '{}';      -- those of them without a department in common with the document
BEGIN
    IF OLD.security_level = 'A' AND NOT v_was_off THEN
        SELECT coalesce(bool_or(setting_value -> 'turn_on_after_grade_a' = 'true'), false) INTO v_was_off
        FROM public.system_setting WHERE setting_key = 'document_terms';
    END IF;
    IF NEW.security_level = 'A' OR NEW.current_version_id IS NULL THEN
        UPDATE public.ontology_concept SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
        UPDATE public.knowledge_assertion SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
    ELSE
        -- One rule for every change of access and for reopening: a term with the document's access follows it, and a term
        -- set narrower moves only when it falls outside the new access. A term fits when the document is open to PUBLIC or
        -- ALL_EMP, or every department of the term is one of the document's (index_dictionary.py acl_subset).
        -- Old words never reach people who could not read them: such a term keeps its access when the document is widened, and
        -- when the document moves to other departments it keeps only those both have. With none in common it is turned off, and
        -- turned on again when the document comes back to one of its departments.
        IF v_was_off OR v_access_changed THEN
            v_old_words := ARRAY(SELECT concept_id FROM public.ontology_concept
                                 WHERE source_doc_id = NEW.doc_id AND public.fn_term_has_old_words(concept_id, NEW.current_version_id));
            v_apart := ARRAY(SELECT concept_id FROM public.ontology_concept
                             WHERE concept_id = ANY (v_old_words) AND security_level = 'B' AND NEW.security_level = 'B'
                               AND NOT allowed_depts && NEW.allowed_depts);
            UPDATE public.ontology_concept SET is_active = FALSE WHERE concept_id = ANY (v_apart) AND is_active = TRUE;
            IF NOT v_was_off AND OLD.security_level <> 'A' THEN
                UPDATE public.ontology_concept SET is_active = TRUE
                 WHERE source_doc_id = NEW.doc_id AND status = 'approved' AND is_active = FALSE AND concept_id <> ALL (v_apart)
                   AND security_level = 'B' AND OLD.security_level = 'B' AND NOT allowed_depts && OLD.allowed_depts;
            END IF;
            UPDATE public.ontology_concept
               SET security_level = NEW.security_level,
                   allowed_depts = CASE WHEN concept_id = ANY (v_old_words) AND security_level = 'B' AND NEW.security_level = 'B'
                                        THEN ARRAY(SELECT dept FROM unnest(NEW.allowed_depts) AS dept WHERE dept = ANY (allowed_depts))
                                        ELSE NEW.allowed_depts END
             WHERE source_doc_id = NEW.doc_id
               AND (security_level, allowed_depts) IS DISTINCT FROM (NEW.security_level, NEW.allowed_depts)
               AND concept_id <> ALL (v_apart)
               AND ((concept_id <> ALL (v_old_words)
                     AND security_level = OLD.security_level AND allowed_depts <@ OLD.allowed_depts AND allowed_depts @> OLD.allowed_depts)
                    OR NOT (security_level <= NEW.security_level
                            AND ('PUBLIC' = ANY (NEW.allowed_depts)
                                 OR ('ALL_EMP' = ANY (NEW.allowed_depts) AND 'PUBLIC' <> ALL (allowed_depts))
                                 OR allowed_depts <@ NEW.allowed_depts)));
        END IF;
        IF v_access_changed THEN
            UPDATE public.knowledge_assertion
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
        END IF;
        IF v_was_off THEN
            UPDATE public.ontology_concept SET is_active = TRUE
             WHERE source_doc_id = NEW.doc_id AND status = 'approved' AND is_active = FALSE AND concept_id <> ALL (v_apart);
        END IF;
        IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
            UPDATE public.knowledge_assertion
               SET is_active = FALSE
             WHERE source_doc_id = NEW.doc_id
               AND evidence_version_id IS NOT NULL
               AND evidence_version_id <> NEW.current_version_id
               AND is_active = TRUE;
        END IF;
    END IF;
    RETURN NEW;
END;
$sync$;
