-- Review only. Reuse v2.4 identity columns and provision neither accounts nor credentials.
DO $role$
BEGIN
    IF current_user <> 'rag_db_migrator' OR session_user <> 'postgres'
       OR NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='upmutok_auth' AND nspowner='postgres'::regrole)
       OR EXISTS (SELECT FROM pg_class WHERE relnamespace='upmutok_auth'::regnamespace)
       OR EXISTS (SELECT FROM pg_proc WHERE pronamespace='upmutok_auth'::regnamespace) THEN
        RAISE EXCEPTION 'Unexpected execution identity';
    END IF;
END;
$role$;
CREATE TABLE upmutok_auth.session (
    session_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.user_account(user_id) ON DELETE RESTRICT,
    token_hash bytea UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > last_seen AND last_seen >= created_at),
    CHECK (revoked_at IS NULL OR (revoked_at >= created_at AND token_hash IS NULL)),
    CHECK (token_hash IS NULL OR octet_length(token_hash) = 32)
);
-- On login, revoke the preceding row in the same transaction before inserting.
CREATE UNIQUE INDEX uq_auth_session_current
    ON upmutok_auth.session (user_id) WHERE revoked_at IS NULL AND token_hash IS NOT NULL;
CREATE INDEX idx_auth_session_recent ON upmutok_auth.session (created_at DESC);
CREATE INDEX idx_auth_session_by_user ON upmutok_auth.session (user_id, created_at DESC);
CREATE INDEX idx_auth_session_purge ON upmutok_auth.session ((coalesce(revoked_at, expires_at)));

CREATE TABLE upmutok_auth.login_failure (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    identifier_key bytea NOT NULL CHECK (octet_length(identifier_key) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    request_kind text NOT NULL CHECK (request_kind IN ('login', 'application_status')),
    failed_count integer NOT NULL CHECK (failed_count BETWEEN 1 AND 5),
    window_started_at timestamptz NOT NULL,
    locked_until timestamptz,
    CHECK (window_started_at <= created_at),
    CHECK (locked_until IS NULL OR locked_until > created_at)
);
CREATE INDEX idx_auth_failure_recent ON upmutok_auth.login_failure (created_at DESC);
CREATE INDEX idx_auth_failure_identifier ON upmutok_auth.login_failure (identifier_key, created_at DESC);

-- Operational counters may be reset without removing retained failure events.
CREATE TABLE upmutok_auth.failure_state (
    identifier_key bytea PRIMARY KEY CHECK (octet_length(identifier_key) = 32),
    window_started_at timestamptz NOT NULL,
    failed_count integer NOT NULL CHECK (failed_count BETWEEN 1 AND 5),
    locked_until timestamptz
);

CREATE TABLE upmutok_auth.ip_limit (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    address inet NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    is_allowed boolean NOT NULL,
    expires_at timestamptz,
    unblocked_at timestamptz,
    CHECK (expires_at IS NULL OR expires_at >= created_at),
    CHECK (unblocked_at IS NULL OR unblocked_at >= created_at)
);
CREATE INDEX idx_auth_ip_window ON upmutok_auth.ip_limit (address, created_at DESC) WHERE is_allowed;
CREATE UNIQUE INDEX uq_auth_ip_block ON upmutok_auth.ip_limit (address, expires_at) WHERE NOT is_allowed;
CREATE INDEX idx_auth_ip_recent ON upmutok_auth.ip_limit (created_at DESC);
CREATE INDEX idx_auth_ip_purge ON upmutok_auth.ip_limit ((coalesce(unblocked_at, expires_at, created_at)));

CREATE FUNCTION upmutok_auth.revoke_inactive_session() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    -- Serialize with session issuance for this user.
    PERFORM pg_advisory_xact_lock(hashtextextended('upmutok-login-user:' || NEW.user_id::text, 0));
    UPDATE upmutok_auth.session SET revoked_at = clock_timestamp(), token_hash = NULL
     WHERE user_id = NEW.user_id AND revoked_at IS NULL AND token_hash IS NOT NULL;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION upmutok_auth.revoke_inactive_session() FROM PUBLIC;
CREATE TRIGGER revoke_inactive_session AFTER UPDATE OF status, password_hash, auth_provider ON public.user_account
    FOR EACH ROW WHEN ((OLD.status IS DISTINCT FROM NEW.status AND NEW.status <> 'active')
                       OR OLD.password_hash IS DISTINCT FROM NEW.password_hash
                       OR OLD.auth_provider IS DISTINCT FROM NEW.auth_provider)
    EXECUTE FUNCTION upmutok_auth.revoke_inactive_session();

-- Invoke as rag_batch at 03:00 Asia/Seoul from the existing scheduler.
CREATE FUNCTION upmutok_auth.purge_expired_records() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    reference_time timestamptz := clock_timestamp();
    cutoff timestamptz := reference_time - interval '8760 hours';
BEGIN
    DELETE FROM upmutok_auth.session WHERE coalesce(revoked_at, expires_at) < cutoff;
    DELETE FROM upmutok_auth.login_failure WHERE created_at < cutoff;
    DELETE FROM upmutok_auth.ip_limit WHERE coalesce(unblocked_at, expires_at, created_at) < cutoff;
    DELETE FROM upmutok_auth.failure_state
     WHERE coalesce(locked_until, window_started_at + interval '15 minutes') <= reference_time;
END
$$;
REVOKE ALL ON FUNCTION upmutok_auth.purge_expired_records() FROM PUBLIC;

CREATE FUNCTION upmutok_auth.record_login(account_id uuid, trace_id text, client_ip text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    INSERT INTO public.auth_audit_log (action, actor_user_id, target_user_id, detail_json, ip_address)
    VALUES ('login', account_id, account_id, jsonb_strip_nulls(jsonb_build_object('trace_id', trace_id)), client_ip);
$$;
REVOKE ALL ON FUNCTION upmutok_auth.record_login(uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION upmutok_auth.record_login(uuid, text, text) TO rag_auth;

GRANT SELECT (user_id, token_hash, last_seen, expires_at, revoked_at),
      INSERT (user_id, token_hash, created_at, last_seen, expires_at),
      UPDATE (token_hash, last_seen, expires_at, revoked_at)
    ON upmutok_auth.session TO rag_auth;
GRANT INSERT (identifier_key, created_at, request_kind, failed_count, window_started_at, locked_until)
    ON upmutok_auth.login_failure TO rag_auth;
GRANT SELECT, INSERT, UPDATE, DELETE ON upmutok_auth.failure_state TO rag_auth;
GRANT SELECT (address, created_at, is_allowed, expires_at),
      INSERT (address, created_at, is_allowed, expires_at)
    ON upmutok_auth.ip_limit TO rag_auth;
GRANT EXECUTE ON FUNCTION upmutok_auth.purge_expired_records() TO rag_batch;
