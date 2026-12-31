-- Review candidate only. Apply atomically after reviewed-enrollment.sql.
-- No role grants, ledger numbering, changes to existing users or approvals.
CREATE TABLE upmutok_accounts.hire (
    request_id uuid PRIMARY KEY,
    recipient uuid NOT NULL UNIQUE REFERENCES upmutok_accounts.current_personnel(recipient),
    registered_by uuid NOT NULL REFERENCES public.user_account(user_id),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload_digest bytea NOT NULL CHECK (octet_length(payload_digest)=32),
    personnel_version uuid NOT NULL,
    organization_version text NOT NULL,
    last_name text NOT NULL,
    first_name text NOT NULL,
    job_title text NOT NULL,
    email text,
    provider text NOT NULL CHECK (provider IN ('local','ad')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision>0),
    ad_result text NOT NULL CHECK (ad_result IN ('unneeded','queued','accepted','created','failed')),
    CHECK ((provider='local')=(ad_result='unneeded')),
    CHECK (recipient<>registered_by)
);
CREATE TABLE upmutok_accounts.hire_setup (
    request_id uuid PRIMARY KEY REFERENCES upmutok_accounts.hire,
    proof bytea NOT NULL UNIQUE CHECK (octet_length(proof)=32),
    issued_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    CHECK (expires_at-issued_at=interval '86400 seconds'),
    CHECK (used_at IS NULL OR (used_at>=issued_at AND used_at<expires_at))
);
CREATE TABLE upmutok_accounts.hire_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id uuid NOT NULL REFERENCES upmutok_accounts.hire,
    kind text NOT NULL CHECK (kind IN ('registered','created','failed')),
    audience text NOT NULL CHECK (audience IN ('hr','it')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (request_id,kind,audience)
);
CREATE TABLE upmutok_accounts.hire_seen (
    event uuid REFERENCES upmutok_accounts.hire_event,
    viewer uuid REFERENCES public.user_account(user_id),
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(event,viewer)
);
REVOKE ALL ON upmutok_accounts.hire, upmutok_accounts.hire_setup,
    upmutok_accounts.hire_event, upmutok_accounts.hire_seen FROM PUBLIC;
