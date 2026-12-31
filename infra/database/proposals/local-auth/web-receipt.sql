-- Unnumbered opt-in proposal after direct-hire.sql. No automatic grants.
CREATE TABLE upmutok_accounts.identity_receipt (
    proof bytea PRIMARY KEY CHECK (octet_length(proof)=32),
    request_id uuid NOT NULL REFERENCES upmutok_accounts.hire,
    personnel_version uuid NOT NULL,
    prior_issue timestamptz,
    verified_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    closed_at timestamptz,
    CHECK (expires_at > verified_at AND expires_at <= verified_at + interval '5 minutes')
);
CREATE UNIQUE INDEX one_open_identity_receipt
    ON upmutok_accounts.identity_receipt (request_id) WHERE closed_at IS NULL;
REVOKE ALL ON upmutok_accounts.identity_receipt FROM PUBLIC;
