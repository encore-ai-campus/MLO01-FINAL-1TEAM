-- API rate limiting tables and counter cleanup function (22nd reply 5-1).
-- Requires DBA-precreated api_rate schema with USAGE, CREATE granted to rag_db_migrator
-- and USAGE granted to rag_app, rag_pipeline, rag_batch.

CREATE TABLE api_rate.policy (
    singleton boolean PRIMARY KEY CHECK (singleton),
    version bigint NOT NULL CHECK (version > 0),
    digest text NOT NULL,
    settings jsonb NOT NULL,
    key_fingerprint text
);

CREATE TABLE api_rate.counter (
    subject_key text PRIMARY KEY,
    state jsonb NOT NULL DEFAULT '{}',
    last_seen timestamptz NOT NULL DEFAULT clock_timestamp(),
    retain_until timestamptz NOT NULL DEFAULT '-infinity'
);
CREATE INDEX api_rate_counter_last_seen ON api_rate.counter (last_seen);

CREATE FUNCTION api_rate.purge_expired_counters() RETURNS bigint
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
    WITH policy AS MATERIALIZED (
        SELECT input.seconds,
               CASE WHEN EXTRACT(EPOCH FROM safe.retention) <= bounds.available_seconds
                    THEN statement_timestamp() - safe.retention
               END AS cutoff
        FROM api_rate.policy AS p
        CROSS JOIN LATERAL (VALUES (p.settings->>'idle_retention_seconds')) AS input(seconds)
        -- Compare against PostgreSQL's lower bound before constructing and subtracting an interval.
        CROSS JOIN LATERAL (VALUES (EXTRACT(EPOCH FROM statement_timestamp())
            - EXTRACT(EPOCH FROM TIMESTAMPTZ '4714-11-24 00:00:00+00 BC'))) AS bounds(available_seconds)
        CROSS JOIN LATERAL (VALUES (CASE WHEN input.seconds::numeric <= bounds.available_seconds
            THEN make_interval(secs => input.seconds::double precision) END)) AS safe(retention)
        WHERE p.singleton
    ), removed AS (
        DELETE FROM api_rate.counter AS c USING policy AS p
        WHERE c.retain_until <= statement_timestamp()
          AND c.last_seen <= COALESCE(p.cutoff, 'infinity'::timestamptz)
          AND CASE WHEN p.cutoff IS NOT NULL THEN true
                   WHEN c.retain_until <= statement_timestamp()
                   THEN c.last_seen + make_interval(secs => p.seconds::double precision) <= statement_timestamp()
                   ELSE false END
        RETURNING 1
    )
    SELECT count(*) FROM removed
$$;

REVOKE ALL ON FUNCTION api_rate.purge_expired_counters() FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON api_rate.counter TO rag_app, rag_pipeline;
GRANT SELECT ON api_rate.policy TO rag_app, rag_pipeline;
GRANT INSERT, UPDATE ON api_rate.policy TO rag_app;
GRANT EXECUTE ON FUNCTION api_rate.purge_expired_counters() TO rag_batch;
