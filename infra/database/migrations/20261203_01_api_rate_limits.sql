-- D1 on v2.3. Apply as schema owner after DBA review.
BEGIN;

CREATE SCHEMA api_rate;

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
    WITH removed AS (
        DELETE FROM api_rate.counter AS c USING api_rate.policy AS p
        WHERE p.singleton AND c.retain_until <= statement_timestamp()
          AND c.last_seen + make_interval(secs => (p.settings->>'idle_retention_seconds')::double precision)
              <= statement_timestamp()
        RETURNING 1
    )
    SELECT count(*) FROM removed
$$;

REVOKE ALL ON SCHEMA api_rate FROM PUBLIC;
REVOKE ALL ON FUNCTION api_rate.purge_expired_counters() FROM PUBLIC;
GRANT USAGE ON SCHEMA api_rate TO rag_app, rag_pipeline, rag_batch;
GRANT SELECT, INSERT, UPDATE ON api_rate.counter TO rag_app, rag_pipeline;
GRANT SELECT ON api_rate.policy TO rag_app, rag_pipeline;
GRANT INSERT, UPDATE ON api_rate.policy TO rag_app;
GRANT EXECUTE ON FUNCTION api_rate.purge_expired_counters() TO rag_batch;

COMMIT;
