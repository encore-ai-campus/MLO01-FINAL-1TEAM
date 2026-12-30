-- Unnumbered, review only. Run in a single transaction on an isolated copy.
-- Fail closed on installations with an existing alternative account schema.
CREATE SCHEMA upmutok_accounts;
REVOKE ALL ON SCHEMA upmutok_accounts FROM PUBLIC;

CREATE TABLE upmutok_accounts.current_personnel (
    company uuid NOT NULL,
    recipient uuid PRIMARY KEY,
    version uuid NOT NULL,
    login text NOT NULL CHECK (login ~ '^[a-z0-9._-]{1,64}$'),
    name text NOT NULL,
    employee text NOT NULL,
    department text NOT NULL REFERENCES public.department(dept_code),
    position text NOT NULL,
    manager uuid,
    hire_date date NOT NULL,
    role text NOT NULL CHECK (role IN ('admin','dept_manager','employee','new_hire')),
    active boolean NOT NULL,
    UNIQUE (company,employee),
    UNIQUE (company,login)
);
CREATE TABLE upmutok_accounts.approved_enrollment (
    approval uuid PRIMARY KEY,
    target uuid NOT NULL REFERENCES upmutok_accounts.current_personnel(recipient),
    reviewer uuid NOT NULL,
    requester uuid NOT NULL,
    snapshot text NOT NULL CHECK (snapshot ~ '^[0-9a-f]{64}$'),
    expires timestamptz NOT NULL,
    deadline timestamptz NOT NULL CHECK (deadline <= expires),
    predecessor uuid UNIQUE REFERENCES upmutok_accounts.approved_enrollment(approval),
    department_owner uuid,
    hr_department text NOT NULL REFERENCES public.department(dept_code),
    revoked_at timestamptz,
    CHECK (reviewer <> requester AND reviewer <> target AND requester <> target)
);
CREATE TABLE upmutok_accounts.application (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    recipient uuid NOT NULL REFERENCES upmutok_accounts.current_personnel(recipient),
    requester uuid NOT NULL REFERENCES public.user_account(user_id),
    snapshot text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled')),
    decided_by uuid REFERENCES public.user_account(user_id),
    approval uuid UNIQUE REFERENCES upmutok_accounts.approved_enrollment(approval),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((status='approved') = (approval IS NOT NULL)),
    CHECK ((status='pending') = (decided_by IS NULL)),
    CHECK (status NOT IN ('approved','rejected') OR decided_by NOT IN (requester,recipient)),
    CHECK (status <> 'cancelled' OR decided_by=requester),
    CHECK (requester <> recipient)
);
CREATE UNIQUE INDEX one_open_request ON upmutok_accounts.application(recipient)
    WHERE status IN ('pending','approved');
CREATE TABLE upmutok_accounts.account_lock (
    user_id uuid PRIMARY KEY REFERENCES public.user_account(user_id),
    actor uuid NOT NULL REFERENCES public.user_account(user_id),
    locked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE upmutok_accounts.password_setup_token (
    token_id uuid PRIMARY KEY REFERENCES upmutok_accounts.approved_enrollment(approval),
    user_id uuid NOT NULL REFERENCES public.user_account(user_id),
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    review_digest bytea NOT NULL CHECK (octet_length(review_digest)=32),
    issued_by uuid REFERENCES public.user_account(user_id),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
    used_at timestamptz,
    revoked_at timestamptz,
    CHECK (used_at IS NULL OR revoked_at IS NULL)
);
CREATE UNIQUE INDEX password_setup_token_current ON upmutok_accounts.password_setup_token(user_id)
    WHERE used_at IS NULL AND revoked_at IS NULL;
CREATE INDEX password_setup_token_history ON upmutok_accounts.password_setup_token(user_id, created_at DESC);
CREATE INDEX password_setup_token_issuer ON upmutok_accounts.password_setup_token(issued_by, created_at);

CREATE TABLE upmutok_accounts.password_setup_rate (
    client inet PRIMARY KEY,
    window_start timestamptz NOT NULL,
    hits smallint NOT NULL CHECK (hits BETWEEN 1 AND 61)
);
CREATE FUNCTION upmutok_accounts.setup_limit(address inet)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    INSERT INTO upmutok_accounts.password_setup_rate AS r (client, window_start, hits)
    VALUES (address, date_trunc('minute', statement_timestamp()), 1)
    ON CONFLICT (client) DO UPDATE
    SET window_start = greatest(r.window_start, EXCLUDED.window_start),
        hits = CASE WHEN EXCLUDED.window_start > r.window_start THEN 1 ELSE least(r.hits+1, 61) END
    RETURNING hits <= 60
$$;


-- The external reviewer is an approval principal, not a pre-existing LOCAL account.
-- Keep the LOCAL issuer FK for every non-bootstrap issuance.
CREATE FUNCTION upmutok_accounts.check_issuer() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM upmutok_accounts.approved_enrollment a
        JOIN upmutok_accounts.current_personnel h ON h.recipient=a.target
        JOIN public.user_account u ON u.user_id=h.recipient AND u.role=h.role
        WHERE a.approval=NEW.token_id AND a.target=NEW.user_id AND a.revoked_at IS NULL
          AND h.active AND a.deadline=NEW.expires_at AND a.deadline>clock_timestamp()
          AND u.status='pending' AND u.password_hash IS NULL AND u.auth_provider='local'
          AND (h.role IN ('admin','dept_manager') OR EXISTS (
              SELECT FROM upmutok_accounts.application r
              WHERE r.recipient=h.recipient AND r.requester=a.requester AND r.status='approved'
                AND r.snapshot=a.snapshot AND (a.predecessor IS NOT NULL OR r.approval=a.approval)))
          AND ((h.role='admin' AND NEW.issued_by IS NULL
                AND NOT EXISTS (SELECT FROM public.user_account WHERE user_id<>NEW.user_id))
               OR (h.role<>'admin' AND NEW.issued_by=a.requester))
    ) THEN
        RAISE EXCEPTION 'unapproved issuer' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_issuer BEFORE INSERT OR UPDATE OF issued_by,token_id,user_id
ON upmutok_accounts.password_setup_token FOR EACH ROW EXECUTE FUNCTION upmutok_accounts.check_issuer();

-- Withdrawal is terminal. Pending proofs are invalidated without an APP round trip.
CREATE FUNCTION upmutok_accounts.withdraw() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF OLD.revoked_at IS NOT NULL THEN
        RAISE EXCEPTION 'withdrawn approval' USING ERRCODE='23514';
    END IF;
    IF NEW.revoked_at IS NOT NULL THEN
        UPDATE upmutok_accounts.password_setup_token SET revoked_at=clock_timestamp()
         WHERE token_id=OLD.approval AND revoked_at IS NULL AND used_at IS NULL;
        INSERT INTO public.auth_audit_log(action,detail_json)
        VALUES ('signup', jsonb_build_object('event','approval_withdrawn','approval',OLD.approval));
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER withdraw BEFORE UPDATE OF revoked_at ON upmutok_accounts.approved_enrollment
    FOR EACH ROW EXECUTE FUNCTION upmutok_accounts.withdraw();

-- Serialize competing removals by writing the same guard row. A stale snapshot
-- must abort under repeatable read rather than permitting two last removals.
CREATE TABLE upmutok_accounts.admin_guard (singleton boolean PRIMARY KEY CHECK (singleton));
INSERT INTO upmutok_accounts.admin_guard VALUES (true);
CREATE FUNCTION upmutok_accounts.keep_admin() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF OLD.role='admin' AND OLD.status='active' AND OLD.auth_provider='local'
       AND (TG_OP='DELETE' OR NEW.role<>'admin' OR NEW.status<>'active'
            OR NEW.auth_provider<>'local' OR NEW.password_hash IS NULL) THEN
        UPDATE upmutok_accounts.admin_guard SET singleton=true;
        IF NOT FOUND OR NOT EXISTS (SELECT FROM public.user_account
            WHERE user_id<>OLD.user_id AND role='admin' AND status='active'
            AND auth_provider='local' AND password_hash IS NOT NULL) THEN
            RAISE EXCEPTION 'last active LOCAL administrator' USING ERRCODE='23514';
        END IF;
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER keep_local_admin BEFORE UPDATE OR DELETE ON public.user_account
    FOR EACH ROW EXECUTE FUNCTION upmutok_accounts.keep_admin();
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA upmutok_accounts FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA upmutok_accounts FROM PUBLIC;
