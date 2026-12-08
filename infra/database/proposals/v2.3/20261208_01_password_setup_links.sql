-- Standalone DBA migration for the reviewed v2.3 LOCAL account-operations schema.
BEGIN;
GRANT SELECT (approved_at, password_hash), UPDATE (password_hash) ON public.user_account TO rag_account_owner;

CREATE TABLE upmutok_accounts.password_setup_token (
    token_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.user_account(user_id),
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    issued_by uuid NOT NULL REFERENCES public.user_account(user_id),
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

ALTER TABLE upmutok_accounts.password_setup_token OWNER TO rag_account_owner;
CREATE TABLE upmutok_accounts.password_setup_rate (
    client inet PRIMARY KEY,
    window_start timestamptz NOT NULL,
    hits smallint NOT NULL CHECK (hits BETWEEN 1 AND 61)
);
ALTER TABLE upmutok_accounts.password_setup_rate OWNER TO rag_account_owner;
SET LOCAL ROLE rag_account_owner;
DROP FUNCTION upmutok_accounts.register(uuid,text,text,text,text);

CREATE FUNCTION upmutok_accounts.register(actor uuid, identifier text, label text, address text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE target uuid; dept text;
BEGIN
    SELECT a.dept_code INTO dept FROM public.user_account AS a
    JOIN public.department AS d ON d.dept_code = a.dept_code AND d.is_active
    WHERE a.user_id = actor AND a.status = 'active' AND a.role = 'dept_manager'
      AND a.auth_provider = 'local'
    FOR UPDATE OF a;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Registration actor is not eligible' USING ERRCODE='42501';
    END IF;
    IF identifier IS NULL OR identifier !~ '^[a-z0-9._-]{1,64}$'
       OR label IS NULL OR length(btrim(label)) NOT BETWEEN 1 AND 64 THEN
        RAISE EXCEPTION 'Invalid registration data' USING ERRCODE='22023';
    END IF;
    INSERT INTO public.user_account(login_id, name, requested_dept_code)
    VALUES (identifier, btrim(label), dept)
    RETURNING user_id INTO target;
    INSERT INTO public.auth_audit_log(actor_user_id, target_user_id, action, detail_json, ip_address)
    VALUES (actor, target, 'signup', jsonb_build_object('status','pending','requested_dept_code',dept), address);
    RETURN jsonb_build_object('user_id',target,'login_id',identifier,'requested_dept_code',dept,'status','pending');
END;
$$;

CREATE OR REPLACE FUNCTION upmutok_accounts.pending(actor uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM public.user_account AS a
                   WHERE a.user_id=actor AND a.status='active' AND a.role='admin' AND a.auth_provider='local') THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    RETURN (SELECT coalesce(jsonb_agg(to_jsonb(item) ORDER BY login_id), '[]'::jsonb)
            FROM (SELECT user_id, login_id, name, requested_dept_code FROM public.user_account
                  WHERE status='pending' AND approved_at IS NULL AND auth_provider='local') AS item);
END;
$$;

CREATE OR REPLACE FUNCTION upmutok_accounts.approve(actor uuid, target uuid, department text, assigned_role text, address text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE identifier text;
BEGIN
    PERFORM FROM public.user_account AS a
    WHERE a.user_id=actor AND a.status='active' AND a.role='admin' AND a.auth_provider='local'
    FOR UPDATE;
    IF NOT FOUND OR actor = target THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    IF assigned_role IS NULL OR assigned_role NOT IN ('employee', 'new_hire') THEN
        RAISE EXCEPTION 'Role is outside approval policy' USING ERRCODE='22023';
    END IF;
    UPDATE public.user_account AS a SET password_hash=NULL, dept_code=d.dept_code, role=assigned_role,
        approved_at=statement_timestamp(), approved_by=actor
    FROM public.department AS d
    WHERE a.user_id=target AND a.status='pending' AND a.approved_at IS NULL AND a.auth_provider='local'
      AND d.dept_code=department AND d.is_active
    RETURNING a.login_id INTO identifier;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    INSERT INTO public.auth_audit_log(actor_user_id, target_user_id, action, detail_json, ip_address)
    VALUES (actor, target, 'approve',
            jsonb_build_object('from_status','pending','to_status','password_setup_pending','dept_code',department,'role',assigned_role),
            address);
    RETURN jsonb_build_object('user_id',target,'login_id',identifier,'dept_code',department,
                              'role',assigned_role,'status','password_setup_pending');
END;
$$;



CREATE FUNCTION upmutok_accounts.link_status(
    used timestamptz, revoked timestamptz, expires timestamptz, now_at timestamptz
) RETURNS text LANGUAGE sql AS $$
    SELECT CASE WHEN used IS NOT NULL THEN 'used' WHEN revoked IS NOT NULL THEN 'revoked'
                WHEN expires IS NULL THEN 'unissued' WHEN expires <= now_at THEN 'expired' ELSE 'issued' END
$$;

CREATE FUNCTION upmutok_accounts.setup_list(actor uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE staff_role text; staff_dept text;
BEGIN
    SELECT a.role, a.dept_code INTO staff_role, staff_dept FROM public.user_account AS a
    WHERE a.user_id = actor AND a.status = 'active' AND a.auth_provider = 'local'
      AND a.role IN ('admin', 'dept_manager');
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Account manager is not eligible' USING ERRCODE='42501';
    END IF;
    RETURN (
        SELECT coalesce(jsonb_agg(to_jsonb(item) ORDER BY login_id), '[]'::jsonb)
        FROM (
            SELECT a.user_id, a.login_id, a.name, a.dept_code, a.status,
                   t.created_at, t.expires_at, t.used_at, t.revoked_at,
                   upmutok_accounts.link_status(t.used_at,t.revoked_at,t.expires_at,statement_timestamp()) AS link_status,
                   (a.status='pending' AND a.password_hash IS NULL AND d.is_active) AS can_issue
            FROM public.user_account AS a
            JOIN public.department AS d ON d.dept_code = a.dept_code
            LEFT JOIN LATERAL (
                SELECT created_at, expires_at, used_at, revoked_at
                FROM upmutok_accounts.password_setup_token AS h WHERE h.user_id=a.user_id
                ORDER BY h.created_at DESC, h.token_id DESC LIMIT 1
            ) AS t ON true
            WHERE a.approved_at IS NOT NULL AND a.auth_provider='local'
              AND a.role IN ('employee','new_hire')
              AND ((a.status='pending' AND a.password_hash IS NULL) OR t.created_at IS NOT NULL)
              AND (staff_role='admin' OR (a.dept_code=staff_dept AND d.is_active))
        ) AS item
    );
END
$$;

CREATE FUNCTION upmutok_accounts.setup_issue(actor uuid, target uuid, hash bytea, reissue boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE staff_role text; staff_dept text; target_dept text; issued timestamptz; deadline timestamptz;
BEGIN
    SELECT a.role, a.dept_code INTO staff_role, staff_dept FROM public.user_account AS a
    WHERE a.user_id=actor AND a.status='active' AND a.auth_provider='local'
      AND a.role IN ('admin', 'dept_manager')
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Account manager is not eligible' USING ERRCODE='42501';
    END IF;

    SELECT a.dept_code INTO target_dept FROM public.user_account AS a
    JOIN public.department AS d ON d.dept_code=a.dept_code AND d.is_active
    WHERE a.user_id=target AND a.auth_provider='local' AND a.role IN ('employee', 'new_hire')
      AND a.status='pending' AND a.approved_at IS NOT NULL AND a.password_hash IS NULL
    FOR UPDATE OF a;
    IF NOT FOUND OR (staff_role='dept_manager' AND target_dept IS DISTINCT FROM staff_dept) THEN
        RAISE EXCEPTION 'Account is outside issue scope' USING ERRCODE='42501';
    END IF;
    IF reissue IS DISTINCT FROM EXISTS (
        SELECT FROM upmutok_accounts.password_setup_token AS t WHERE t.user_id=target
    ) THEN
        RETURN jsonb_build_object('status','conflict');
    END IF;

    issued := clock_timestamp();
    IF (SELECT count(*) FROM upmutok_accounts.password_setup_token AS t
        WHERE t.issued_by=actor AND t.created_at > issued - interval '1 minute') >= 30 THEN
        RETURN jsonb_build_object('status','throttled');
    END IF;
    deadline := issued + interval '24 hours';
    UPDATE upmutok_accounts.password_setup_token AS t SET revoked_at=issued
    WHERE t.user_id=target AND t.used_at IS NULL AND t.revoked_at IS NULL;
    INSERT INTO upmutok_accounts.password_setup_token(user_id,token_hash,issued_by,created_at,expires_at)
    VALUES (target,hash,actor,issued,deadline);
    RETURN jsonb_build_object('status','issued','created_at',issued,'expires_at',deadline);
END
$$;

CREATE FUNCTION upmutok_accounts.setup_token(hash bytea, new_hash text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE target uuid; identifier text; token upmutok_accounts.password_setup_token%ROWTYPE;
        state text; eligible boolean; now_at timestamptz;
BEGIN
    SELECT t.user_id INTO target FROM upmutok_accounts.password_setup_token AS t WHERE t.token_hash=hash;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status','invalid');
    END IF;
    -- Global order for issue and completion: lock the target account before its token.
    SELECT a.login_id, a.status='pending' AND a.approved_at IS NOT NULL AND a.password_hash IS NULL
        AND a.auth_provider='local' AND a.role IN ('employee','new_hire') AND d.is_active
    INTO identifier, eligible
    FROM public.user_account AS a LEFT JOIN public.department AS d ON d.dept_code=a.dept_code
    WHERE a.user_id=target FOR UPDATE OF a;
    SELECT * INTO token FROM upmutok_accounts.password_setup_token AS t WHERE t.token_hash=hash FOR UPDATE;
    now_at := clock_timestamp();
    state := upmutok_accounts.link_status(token.used_at,token.revoked_at,token.expires_at,now_at);
    IF state <> 'issued' THEN
        RETURN jsonb_build_object('status',state);
    END IF;
    IF eligible IS DISTINCT FROM true THEN
        RETURN jsonb_build_object('status','invalid');
    END IF;
    IF new_hash IS NULL THEN
        RETURN jsonb_build_object('status','valid','login_id',identifier);
    END IF;
    IF new_hash !~ '^\$2a\$12\$[./A-Za-z0-9]{53}$' THEN
        RAISE EXCEPTION 'Invalid password verifier' USING ERRCODE='22023';
    END IF;

    UPDATE public.user_account SET password_hash=new_hash, status='active' WHERE user_id=target;
    UPDATE upmutok_accounts.password_setup_token SET used_at=now_at WHERE token_id=token.token_id;
    INSERT INTO public.auth_audit_log(actor_user_id,target_user_id,action,detail_json)
    VALUES (target,target,'password_setup_complete',jsonb_build_object('source','password_setup','from_status','pending','to_status','active'));
    RETURN jsonb_build_object('status','completed');
END
$$;


CREATE FUNCTION upmutok_accounts.setup_limit(address inet)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    INSERT INTO upmutok_accounts.password_setup_rate AS r (client, window_start, hits)
    VALUES (address, date_trunc('minute', statement_timestamp()), 1)
    ON CONFLICT (client) DO UPDATE
    SET window_start = greatest(r.window_start, EXCLUDED.window_start),
        hits = CASE WHEN EXCLUDED.window_start > r.window_start THEN 1 ELSE least(r.hits+1, 61) END
    RETURNING hits <= 60
$$;

REVOKE ALL ON TABLE upmutok_accounts.password_setup_token, upmutok_accounts.password_setup_rate FROM PUBLIC, rag_account_ops;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA upmutok_accounts FROM PUBLIC;
GRANT EXECUTE ON FUNCTION upmutok_accounts.register(uuid,text,text,text),
    upmutok_accounts.setup_list(uuid), upmutok_accounts.setup_issue(uuid,uuid,bytea,boolean),
    upmutok_accounts.setup_token(bytea,text), upmutok_accounts.setup_limit(inet) TO rag_account_ops;
RESET ROLE;
COMMIT;
