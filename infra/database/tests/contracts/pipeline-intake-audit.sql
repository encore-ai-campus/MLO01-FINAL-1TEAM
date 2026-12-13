SET LOCAL ROLE rag_pipeline;
DO $test$
DECLARE
    proposal boolean := current_setting('upmutok.pipeline_guard_proposal') = 'on';
    fixture_user uuid := '00000000-0000-4000-8000-000000000021';
    other_user uuid := '00000000-0000-4000-8000-000000000022';
    case_name text;
    expected boolean;
    accepted boolean;
    job uuid;
    intake uuid;
    hash text := repeat('a', 64);
BEGIN
    FOREACH case_name IN ARRAY ARRAY['doc_upload', 'acl_denied', 'doc_approve'] LOOP
        expected := case_name = 'doc_upload' OR (proposal AND case_name = 'acl_denied');
        accepted := false;
        BEGIN
            INSERT INTO public.auth_audit_log(action, actor_user_id, detail_json)
            VALUES (case_name, fixture_user, '{"fixture":"pipeline-guard"}');
            accepted := true;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        IF accepted IS DISTINCT FROM expected THEN
            RAISE EXCEPTION 'Unexpected pipeline audit decision for % (proposal=%)', case_name, proposal;
        END IF;
    END LOOP;

    FOREACH case_name IN ARRAY ARRAY['upload', 'reconcile', 'builder', 'wrong trace',
                                      'wrong uploader', 'wrong hash', 'wrong intake', 'no version'] LOOP
        job := gen_random_uuid();
        intake := gen_random_uuid();
        INSERT INTO public.pipeline_job (
            job_id, job_type, job_status, doc_lineage_key, trace_id,
            reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
            reservation_sha256, reservation_bytes, reservation_put_started_at
        ) VALUES (job, 'ingest', 'reserved', 'guard-test-' || case_name, 'expected',
                  CASE WHEN case_name = 'wrong intake' THEN gen_random_uuid() ELSE intake END,
                  fixture_user, 'official_policy', '{}'::text[], hash, 1, statement_timestamp());
        INSERT INTO public.document_intake (
            intake_id, kind, via, doc_lineage_key, trace_id, uploaded_by, source_type, file_hash,
            object_uri, object_version_id
        ) VALUES (intake, 'ingest', CASE WHEN case_name IN ('upload','builder') THEN case_name ELSE 'reconcile' END,
                  'guard-test-' || case_name, CASE WHEN case_name = 'wrong trace' THEN 'other' ELSE 'expected' END,
                  CASE WHEN case_name = 'wrong uploader' THEN other_user ELSE fixture_user END,
                  'official_policy', CASE WHEN case_name = 'wrong hash' THEN repeat('b',64) ELSE hash END,
                  'fixture/' || intake, CASE WHEN case_name <> 'no version' THEN 'version1' END);
        expected := case_name = 'upload' OR (proposal AND case_name = 'reconcile');
        accepted := false;
        BEGIN
            UPDATE public.pipeline_job
            SET intake_id = intake, job_status = 'pending',
                reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
                reservation_warnings = NULL, reservation_sha256 = NULL, reservation_bytes = NULL,
                reservation_put_started_at = NULL
            WHERE job_id = job;
            accepted := FOUND;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        IF accepted IS DISTINCT FROM expected THEN
            RAISE EXCEPTION 'Unexpected pipeline link decision for % (proposal=%)', case_name, proposal;
        END IF;
    END LOOP;
END;
$test$;
