-- v2.2 DBA review draft. Integrate with the v2.2 migration; apply separately only in a disposable DB.
-- Before including this file, create and populate this session-local table from the approved mapping:
--   CREATE TEMP TABLE upmutok_login_id_map (user_id uuid PRIMARY KEY, login_id varchar(64) NOT NULL UNIQUE);
-- The bootstrap table is optional on a fresh DB with no accounts.

BEGIN;

ALTER TABLE public.user_account ADD COLUMN login_id varchar(64);

DO $$
BEGIN
    IF EXISTS (SELECT FROM public.user_account) THEN
        IF to_regclass('pg_temp.upmutok_login_id_map') IS NULL THEN
            RAISE EXCEPTION 'Approved login-ID mapping is required for existing accounts';
        END IF;
        UPDATE public.user_account AS account
           SET login_id = mapping.login_id
          FROM pg_temp.upmutok_login_id_map AS mapping
         WHERE account.user_id = mapping.user_id;
        IF EXISTS (SELECT FROM public.user_account WHERE login_id IS NULL) THEN
            RAISE EXCEPTION 'Login-ID mapping does not cover every existing account';
        END IF;
    END IF;
END
$$;

ALTER TABLE public.user_account
    ALTER COLUMN login_id SET NOT NULL,
    ADD CONSTRAINT uq_user_account_login_id UNIQUE (login_id),
    ADD CONSTRAINT chk_user_account_login_id
        CHECK (login_id <> '' AND login_id = lower(btrim(login_id)) AND position('@' IN login_id) = 0),
    ALTER COLUMN email DROP NOT NULL,
    ADD CONSTRAINT chk_user_account_email_nonempty CHECK (email IS NULL OR btrim(email) <> '');

CREATE SCHEMA upmutok_auth;
REVOKE ALL ON SCHEMA upmutok_auth FROM PUBLIC;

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
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('upmutok-login-user:' || NEW.user_id::text, 0));
    UPDATE upmutok_auth.session SET revoked_at = clock_timestamp(), token_hash = NULL
     WHERE user_id = NEW.user_id AND revoked_at IS NULL AND expires_at > clock_timestamp();
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION upmutok_auth.revoke_inactive_session() FROM PUBLIC;
CREATE TRIGGER revoke_inactive_session AFTER UPDATE OF status ON public.user_account
    FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'inactive')
    EXECUTE FUNCTION upmutok_auth.revoke_inactive_session();

-- Invoke as rag_batch at 03:00 Asia/Seoul from the existing scheduler.
CREATE FUNCTION upmutok_auth.purge_expired_records() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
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

-- The DBA integrates these grants with the existing role validation and audit rules.
CREATE FUNCTION upmutok_auth.guard_auth_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF (session_user = 'rag_auth' OR current_user = 'rag_auth')
       AND (NEW.action IS NULL OR NEW.action NOT IN (
           'signup', 'login', 'approve', 'deactivate', 'reactivate',
           'role_dept_change', 'signup_revision_requested', 'signup_reject'
       )) THEN
        RAISE EXCEPTION 'Audit action is outside the authentication policy' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION upmutok_auth.guard_auth_audit_action() FROM PUBLIC;
CREATE TRIGGER guard_auth_audit_action BEFORE INSERT ON public.auth_audit_log
    FOR EACH ROW EXECUTE FUNCTION upmutok_auth.guard_auth_audit_action();
GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth, rag_batch;
GRANT SELECT (user_id, login_id, email, password_hash, status, auth_provider, name, dept_code,
              extra_depts, role, employee_no, requested_dept_code, updated_at, approved_by, approved_at)
    ON public.user_account TO rag_auth;
GRANT INSERT (login_id, email, password_hash, auth_provider, name, employee_no, requested_dept_code)
    ON public.user_account TO rag_auth;
GRANT UPDATE (name, employee_no, requested_dept_code, status, dept_code, extra_depts, role, approved_by, approved_at)
    ON public.user_account TO rag_auth;
GRANT SELECT (dept_code, is_active) ON public.department TO rag_auth;
GRANT INSERT (action, actor_user_id, target_user_id, detail_json, ip_address)
    ON public.auth_audit_log TO rag_auth;
GRANT SELECT (user_id, login_id, email, employee_no, status) ON public.user_account TO rag_pipeline;
GRANT SELECT, INSERT, UPDATE ON upmutok_auth.session TO rag_auth;
GRANT SELECT, INSERT ON upmutok_auth.login_failure TO rag_auth;
GRANT SELECT, INSERT, UPDATE, DELETE ON upmutok_auth.failure_state TO rag_auth;
GRANT SELECT, INSERT, UPDATE (unblocked_at) ON upmutok_auth.ip_limit TO rag_auth;
GRANT EXECUTE ON FUNCTION upmutok_auth.purge_expired_records() TO rag_batch;

COMMIT;
