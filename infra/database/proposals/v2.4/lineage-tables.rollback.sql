-- Undo 20261227_09. Not needed to go back to an older application: it does not use these objects. Switch the streaming off first.
-- Run only after PIPE and the API are back on the older release: the newer nightly jobs call these functions and the newer PIPE
-- writes doc_lineage_event. The rows of the four tables are deleted, and so is a stored anomaly_rules row.
DROP TABLE IF EXISTS public.doc_lineage_event, public.cdc_heartbeat, public.doc_lineage_index, public.ops_debug_incident;
DROP FUNCTION IF EXISTS public.fn_ensure_doc_lineage_partitions(), public.fn_detach_doc_lineage_partition(TEXT),
    public.fn_purge_ops_debug_incidents(), public.fn_stream_settings();
DELETE FROM public.system_setting WHERE setting_key = 'anomaly_rules';
ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS chk_system_setting_anomaly_rules;
DROP FUNCTION IF EXISTS public.fn_check_setting_anomaly_rules(JSONB);
