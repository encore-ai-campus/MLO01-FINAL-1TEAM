BEGIN;
SET LOCAL ROLE rag_pipeline;
INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, trace_id)
VALUES ('00000000-0000-4000-8000-000000000031', 'ingest', 'reserved', 'fixture-doc', 'fixture-trace');
INSERT INTO public.document_intake (intake_id, kind, via, doc_lineage_key, source_type, object_uri, file_hash, trace_id)
VALUES ('00000000-0000-4000-8000-000000000032', 'ingest', 'upload', 'fixture-doc', 'builder',
        's3://fixture.invalid/v23-worker.md', 'fixture-hash', 'fixture-trace'),
       ('00000000-0000-4000-8000-000000000033', 'ingest', 'upload', 'fixture-private', 'builder',
        's3://fixture.invalid/other.md', 'fixture-hash', 'fixture-trace');
DO $check$
BEGIN
    BEGIN
        UPDATE public.pipeline_job SET job_status = 'pending', intake_id = '00000000-0000-4000-8000-000000000033'
        WHERE job_id = '00000000-0000-4000-8000-000000000031' AND job_status = 'reserved';
        RAISE EXCEPTION 'cross-document intake accepted';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    UPDATE public.pipeline_job SET job_status = 'pending', intake_id = '00000000-0000-4000-8000-000000000032'
    WHERE job_id = '00000000-0000-4000-8000-000000000031' AND job_status = 'reserved';
    IF NOT FOUND THEN RAISE EXCEPTION 'reserved job did not finalize'; END IF;
    UPDATE public.pipeline_job SET job_status = 'pending', intake_id = '00000000-0000-4000-8000-000000000032'
    WHERE job_id = '00000000-0000-4000-8000-000000000031' AND job_status = 'reserved';
    IF FOUND THEN RAISE EXCEPTION 'replayed intake updated the finalized job'; END IF;

    UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-000000000024', title = 'published',
        doc_type = 'official_policy', source_tier = source_tier, knowledge_pack = knowledge_pack,
        classification_method = 'manual_frontmatter', sync_quarter = sync_quarter,
        is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = 'fixture-doc';
    IF NOT FOUND THEN RAISE EXCEPTION 'document publish updated no row'; END IF;
    PERFORM public.fn_parse_doc_version_key('v1');
    BEGIN
        UPDATE public.document SET dept_owner = 'HR' WHERE doc_id = 'fixture-doc';
        RAISE EXCEPTION 'worker may change the document owning department';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM public.fn_redact_offboarded_version('00000000-0000-4000-8000-000000000025', '', NULL);
        RAISE EXCEPTION 'worker may invoke offboarding without authorization';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$check$;
ROLLBACK;
