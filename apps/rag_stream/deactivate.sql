-- 스트리밍을 끔. 커넥터를 먼저 멈춘 뒤 DBA 가 돌림: psql -v ON_ERROR_STOP=1 -f deactivate.sql
-- 슬롯 · 발행 · 권한이 켜기 전과 같아짐. 두 운영 표에 쌓인 줄과 역할 둘은 남음. 다시 켜면 첫 스냅샷부터 읽음.
DO $slot$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_replication_slots WHERE slot_name = 'rag_cdc' AND active) THEN
        RAISE EXCEPTION 'The slot rag_cdc is in use. Stop the connector first';
    END IF;
END;
$slot$;
-- 슬롯을 지우는 것은 트랜잭션으로 되돌아오지 않아 따로 함
SELECT pg_drop_replication_slot(slot_name) FROM pg_catalog.pg_replication_slots WHERE slot_name = 'rag_cdc' AND database = current_database();
BEGIN;
DROP PUBLICATION IF EXISTS pub_rag_cdc;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM rag_cdc, rag_ops_writer;
REVOKE EXECUTE ON FUNCTION public.fn_stream_settings() FROM rag_ops_writer;
REVOKE USAGE ON SCHEMA public FROM rag_cdc, rag_ops_writer;
DELETE FROM public.cdc_heartbeat;
COMMIT;
