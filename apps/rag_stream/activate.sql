-- 스트리밍을 켬. DBA 가 한 번 돌림: psql -v ON_ERROR_STOP=1 -f activate.sql
-- 앞에 있어야 하는 것: 증분 20261227_09, 역할 rag_cdc(LOGIN REPLICATION) · rag_ops_writer(LOGIN), wal_level = logical, max_slot_wal_keep_size 의 한도.
-- 하나라도 없으면 모두 되돌아감. 끄는 것은 deactivate.sql.
--
-- 보낼 칸은 여기에만 적음. connector.json 은 이 파일에서 만들고(python -m rag_stream.connector), 권한도 아래에서 발행을 보고 줌.
-- 표에 칸이 새로 생기면 시험이 실패함: 발행에 더하거나 아래 "보내지 않음"에 적음.
-- 보내지 않음(제목 · 본문 · 질문 · 답변 · 의견 · 메모 · 오류 글 · 주소 · 사람 · 부서):
--   auth_audit_log: target_user_id
--   document_intake: object_uri, object_version_id, uploaded_by, warnings, original_gone_at
--   pipeline_job_result: error_message
--   document_version: uploaded_by, snapshot_uri, raw_markdown, chunk_archive_uri, chunk_archive_version_id, source_org, source_url, convert_warnings
--   data_sync_log: raw_uri, executed_by
--   answer_feedback: user_id, dept_code, query_text, answer_snapshot, comment, resolved_by, resolution_note, golden_candidate_at, evidence_label, useful_chunk_ids, labeled_by, labeled_at
BEGIN;
CREATE PUBLICATION pub_rag_cdc FOR TABLE
    -- 사람(번호 · 접속 주소)과 문서를 관리한 사유의 글은 이 토픽에만 감. 줄도 거름: 스트리밍이 읽는 종류와, 사람이 원본을 두고 정한 일(offboarding_purge · original_mark)만.
    -- action::text 로 적음: varchar 칸을 그대로 IN 에 쓰면 PG 가 발행의 조건으로 받지 않음
    public.auth_audit_log (log_id, created_at, action, actor_user_id, ip_address, detail_json)
        WHERE (action::text IN (
            'doc_approve', 'doc_reject', 'doc_abandon', 'doc_unpublish', 'doc_verify', 'doc_extend', 'doc_expire', 'doc_reactivate',
            'doc_acl_update', 'doc_acl_rollback', 'doc_rollback', 'doc_view', 'acl_denied', 'qa_answer',
            'offboarding_purge', 'original_mark')),
    public.document_intake (intake_id, kind, via, doc_lineage_key, sync_quarter, source_type, file_hash, trace_id, created_at,
        requires_review, source_format),
    public.pipeline_job_result (job_id, job_type, intake_id, doc_lineage_key, outcome, result_code, version_id, attempt_count, trace_id,
        started_at, finished_at),
    public.document_version (version_id, doc_id, doc_version, sync_quarter, source_origin, pii_masked_count, content_hash, version_status,
        effective_from, effective_to, created_at, source_intake_id, pii_purged_at, chunk_archive_sha256, source_format),
    public.data_sync_log (sync_id, sync_kind, source_key, sync_version, file_hash, changed_count, status, executed_at),
    public.answer_feedback (feedback_id, created_at, knowledge_pack, cited_chunk_ids, cited_version_ids, feedback_type, review_status,
        resolved_at, is_golden_candidate, trace_id),
    public.answer_run (trace_id, answered_at, run),
    public.doc_lineage_event (event_id, occurred_at, trace_id, causation_id, doc_lineage_key, doc_id, version_id, intake_id, job_id, stage,
        outcome, code, metrics_json),
    public.cdc_heartbeat (id, last_beat_at)
WITH (publish = 'insert, update', publish_via_partition_root = true);

GRANT USAGE ON SCHEMA public TO rag_cdc, rag_ops_writer;
DO $grant$
DECLARE r record;
BEGIN
    FOR r IN SELECT format('%I.%I', schemaname, tablename) AS name, attnames FROM pg_catalog.pg_publication_tables WHERE pubname = 'pub_rag_cdc' LOOP
        EXECUTE format('GRANT SELECT (%s) ON %s TO rag_cdc', (SELECT string_agg(quote_ident(a), ', ') FROM unnest(r.attnames) AS a), r.name);
    END LOOP;
END;
$grant$;
GRANT INSERT (id, last_beat_at), UPDATE (last_beat_at) ON public.cdc_heartbeat TO rag_cdc;
GRANT SELECT, INSERT, UPDATE ON public.doc_lineage_index TO rag_ops_writer;
GRANT SELECT, INSERT ON public.ops_debug_incident TO rag_ops_writer;
GRANT EXECUTE ON FUNCTION public.fn_stream_settings() TO rag_ops_writer;

DO $check$
DECLARE missing text;
BEGIN
    IF current_setting('wal_level') <> 'logical' THEN
        RAISE EXCEPTION 'wal_level must be logical';
    END IF;
    IF (SELECT setting::bigint FROM pg_catalog.pg_settings WHERE name = 'max_slot_wal_keep_size') < 0 THEN
        RAISE EXCEPTION 'max_slot_wal_keep_size has no limit: a stopped connector would fill the database disk';
    END IF;
    SELECT string_agg(p.tablename || '.' || a.attname, ', ') INTO missing
    FROM pg_catalog.pg_publication_tables p
    JOIN pg_catalog.pg_index i ON i.indrelid = format('%I.%I', p.schemaname, p.tablename)::regclass AND i.indisprimary
    JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
    WHERE p.pubname = 'pub_rag_cdc' AND NOT a.attname = ANY (p.attnames);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'primary key columns are not in the publication, every UPDATE of that table would fail: %', missing;
    END IF;
END;
$check$;
COMMIT;
