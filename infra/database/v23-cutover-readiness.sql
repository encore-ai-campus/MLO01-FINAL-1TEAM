\set ON_ERROR_STOP on
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';

SELECT current_database() AS target_database, count(*) AS total_accounts,
       count(*) FILTER (WHERE auth_provider = 'local') AS local_accounts,
       count(*) FILTER (WHERE auth_provider = 'ad') AS ad_accounts
FROM public.user_account;

SELECT count(*) FILTER (WHERE process_status = 'pending') AS pending,
       count(*) FILTER (WHERE process_status = 'processing') AS processing
FROM public.document_ingest_queue;

DO $gate$
BEGIN
    IF current_database() <> 'rag_v21_teamdev' THEN
        RAISE EXCEPTION 'Expected the team development database';
    END IF;
    IF EXISTS (SELECT FROM public.document_ingest_queue WHERE process_status IN ('pending', 'processing')) THEN
        RAISE EXCEPTION 'Legacy intake queue must be drained before the approved cutover';
    END IF;
END;
$gate$;
ROLLBACK;
