-- Verify the seed-only path with the protected legacy restore and a v2.1 shadow
-- in the same isolated PostgreSQL instance. Only aggregate evidence is printed.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL statement_timeout = '2min';
SET LOCAL search_path = pg_catalog, public;
DO $guard$
BEGIN
    IF current_database() !~ '^rag_v21_[a-z0-9_]{1,40}$' THEN
        RAISE EXCEPTION 'Seed comparison requires a v2.1 shadow database';
    END IF;
END
$guard$;

CREATE EXTENSION IF NOT EXISTS postgres_fdw;
CREATE SERVER v112_seed_restore FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (host '/var/run/postgresql', dbname 'rag_legacy_restore');
CREATE USER MAPPING FOR CURRENT_USER SERVER v112_seed_restore OPTIONS (user 'postgres');
CREATE SCHEMA legacy_seed_check;
IMPORT FOREIGN SCHEMA public LIMIT TO (departments, users, auth_audit_logs, documents,
    document_versions, chunks, ontology_concepts, answer_feedbacks)
    FROM SERVER v112_seed_restore INTO legacy_seed_check;

DO $verify$
BEGIN
    IF (SELECT count(*) FROM legacy_seed_check.departments) <> 10
       OR (SELECT count(*) FROM public.department) <> 10
       OR (SELECT count(*) FROM legacy_seed_check.ontology_concepts) <> 12
       OR (SELECT count(*) FROM public.ontology_concept) <> 13
       OR EXISTS (SELECT FROM legacy_seed_check.users)
       OR EXISTS (SELECT FROM legacy_seed_check.auth_audit_logs)
       OR EXISTS (SELECT FROM legacy_seed_check.documents)
       OR EXISTS (SELECT FROM legacy_seed_check.document_versions)
       OR EXISTS (SELECT FROM legacy_seed_check.chunks)
       OR EXISTS (SELECT FROM legacy_seed_check.answer_feedbacks)
       OR EXISTS (SELECT FROM public.user_account)
       OR EXISTS (SELECT FROM public.auth_audit_log)
       OR EXISTS (SELECT FROM public.document)
       OR EXISTS (SELECT FROM public.document_version)
       OR EXISTS (SELECT FROM public.chunk)
       OR EXISTS (SELECT FROM public.answer_feedback)
       OR EXISTS (SELECT FROM public.document_ingest_queue)
    THEN RAISE EXCEPTION 'Seed-only path rejected: unexpected record counts'; END IF;

    IF EXISTS (
        SELECT FROM legacy_seed_check.departments l FULL JOIN public.department n USING (dept_code)
        WHERE l.dept_code IS NULL OR n.dept_code IS NULL
           OR (l.default_name,l.layer_group,l.ad_group_name,l.is_active)
              IS DISTINCT FROM (n.default_name,n.layer_group,n.ad_group_name,n.is_active)
    ) THEN RAISE EXCEPTION 'Department identities or access attributes differ'; END IF;

    IF EXISTS (
        SELECT FROM legacy_seed_check.ontology_concepts l
        LEFT JOIN public.ontology_concept n USING (concept_id)
        WHERE n.concept_id IS NULL OR cardinality(l.related_doc_ids)=0
           OR (l.dept_owner,l.parent_concept_id,l.knowledge_pack)
              IS DISTINCT FROM (n.dept_owner,n.parent_concept_id,n.knowledge_pack)
    ) OR EXISTS (
        SELECT FROM public.ontology_concept n
        WHERE n.concept_id <> 'CON-HR-002B'
          AND NOT EXISTS (SELECT FROM legacy_seed_check.ontology_concepts l WHERE l.concept_id=n.concept_id)
    ) THEN RAISE EXCEPTION 'Ontology seed identity or ownership differs'; END IF;

    -- The approved payroll split relocates one document to its HR-only child.
    -- Compare exact (concept, document) pairs after just that explicit move.
    IF EXISTS (
        WITH expected AS (
            SELECT CASE WHEN l.concept_id='CON-HR-002' AND d.doc_id='IT-HR-007'
                        THEN 'CON-HR-002B' ELSE l.concept_id END AS concept_id, d.doc_id
            FROM legacy_seed_check.ontology_concepts l
            CROSS JOIN LATERAL unnest(l.related_doc_ids) AS d(doc_id)
        ), actual AS (
            SELECT n.concept_id, d.doc_id
            FROM public.ontology_concept n
            CROSS JOIN LATERAL unnest(n.related_doc_ids) AS d(doc_id)
        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
        UNION ALL
        (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
    ) THEN RAISE EXCEPTION 'Ontology document links differ from the approved split'; END IF;

    IF NOT EXISTS (
        SELECT FROM public.ontology_concept WHERE concept_id='CON-HR-002B'
          AND parent_concept_id='CON-HR-002' AND dept_owner='HR' AND knowledge_pack='base'
          AND security_level='B' AND allowed_depts=ARRAY['HR'] AND is_active AND status='approved'
    ) OR NOT EXISTS (
        SELECT FROM public.ontology_concept WHERE concept_id='CON-HR-002'
          AND security_level='C' AND allowed_depts=ARRAY['ALL_EMP'] AND is_active AND status='approved'
          AND NOT synonyms && ARRAY['연봉','연봉밴드','상여','성과상여','스톡옵션','인사평가','평가등급']
    ) OR EXISTS (SELECT FROM public.ontology_concept WHERE source_doc_id IS NOT NULL)
    THEN RAISE EXCEPTION 'Payroll access split or empty source-document state is invalid'; END IF;
END
$verify$;

SELECT 'departments' AS metric, count(*) AS records FROM public.department
UNION ALL SELECT 'concepts', count(*) FROM public.ontology_concept
UNION ALL SELECT 'ontology_document_links', count(*) FROM public.ontology_concept n
    CROSS JOIN LATERAL unnest(n.related_doc_ids);
ROLLBACK;
