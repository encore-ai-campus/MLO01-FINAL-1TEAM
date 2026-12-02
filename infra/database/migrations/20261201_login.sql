BEGIN;

-- Assign the agreed login IDs explicitly when provisioning or transferring accounts.
ALTER TABLE public.user_account ADD COLUMN IF NOT EXISTS login_id VARCHAR(128)
    CHECK (login_id IS NULL OR (login_id <> '' AND login_id = lower(btrim(login_id))));
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_account_login_id
    ON public.user_account (login_id) WHERE login_id IS NOT NULL;

CREATE SCHEMA IF NOT EXISTS upmutok_auth;
REVOKE ALL ON SCHEMA upmutok_auth FROM PUBLIC;

CREATE TABLE IF NOT EXISTS upmutok_auth.session (
    user_id UUID PRIMARY KEY REFERENCES public.user_account(user_id) ON DELETE CASCADE,
    token_hash BYTEA UNIQUE NOT NULL,
    last_seen TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS upmutok_auth.failure (
    identifier BYTEA PRIMARY KEY,
    first_failure TIMESTAMPTZ NOT NULL,
    failures INTEGER NOT NULL,
    locked_until TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS upmutok_auth.ip_request (
    address INET NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_ip_window
    ON upmutok_auth.ip_request (address, requested_at);
CREATE INDEX IF NOT EXISTS auth_ip_cleanup
    ON upmutok_auth.ip_request (requested_at);

-- Provision rag_auth as a dedicated unprivileged login before running these grants.
GRANT USAGE ON SCHEMA public, upmutok_auth TO rag_auth;
GRANT SELECT (user_id, login_id, password_hash, auth_provider, status, name, dept_code,
    extra_depts, role, updated_at, employee_no, requested_dept_code)
    ON public.user_account TO rag_auth;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA upmutok_auth TO rag_auth;

CREATE OR REPLACE FUNCTION upmutok_auth.revoke_inactive_session() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('upmutok-login-user:' || NEW.user_id::text, 0));
    DELETE FROM upmutok_auth.session WHERE user_id = NEW.user_id;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION upmutok_auth.revoke_inactive_session() FROM PUBLIC;
DROP TRIGGER IF EXISTS revoke_inactive_session ON public.user_account;
CREATE TRIGGER revoke_inactive_session AFTER UPDATE OF status ON public.user_account
    FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'inactive')
    EXECUTE FUNCTION upmutok_auth.revoke_inactive_session();

COMMIT;
