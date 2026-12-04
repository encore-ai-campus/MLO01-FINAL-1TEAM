-- DBA-reviewed candidate. Run the entire file in one transaction after creating
-- rag_account_ops LOGIN and rag_account_owner NOLOGIN without memberships.
GRANT USAGE ON SCHEMA public TO rag_account_owner;
GRANT SELECT (user_id, dept_code, status, role, auth_provider, login_id, name, requested_dept_code)
    ON public.user_account TO rag_account_owner;
GRANT INSERT (login_id, name, requested_dept_code, password_hash),
      UPDATE (status, dept_code, role, approved_at, approved_by)
    ON public.user_account TO rag_account_owner;
GRANT SELECT (dept_code, is_active) ON public.department TO rag_account_owner;
GRANT INSERT (actor_user_id, target_user_id, action, detail_json, ip_address)
    ON public.auth_audit_log TO rag_account_owner;
CREATE SCHEMA upmutok_accounts AUTHORIZATION rag_account_owner;
REVOKE ALL ON SCHEMA upmutok_accounts FROM PUBLIC;
GRANT USAGE ON SCHEMA upmutok_accounts TO rag_account_ops;

SET LOCAL ROLE rag_account_owner;

CREATE FUNCTION upmutok_accounts.register(actor uuid, identifier text, label text, secret text, address text)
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
       OR label IS NULL OR length(btrim(label)) NOT BETWEEN 1 AND 64
       OR secret IS NULL OR octet_length(secret) NOT BETWEEN 24 AND 72 THEN
        RAISE EXCEPTION 'Invalid registration data' USING ERRCODE='22023';
    END IF;
    INSERT INTO public.user_account(login_id, name, requested_dept_code, password_hash)
    VALUES (identifier, btrim(label), dept, public.crypt(secret, public.gen_salt('bf', 12)))
    RETURNING user_id INTO target;
    INSERT INTO public.auth_audit_log(actor_user_id, target_user_id, action, detail_json, ip_address)
    VALUES (actor, target, 'signup', jsonb_build_object('status','pending','requested_dept_code',dept), address);
    RETURN jsonb_build_object('user_id',target,'login_id',identifier,'requested_dept_code',dept,'status','pending');
END;
$$;

CREATE FUNCTION upmutok_accounts.pending(actor uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM public.user_account AS a
                   WHERE a.user_id=actor AND a.status='active' AND a.role='admin' AND a.auth_provider='local') THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    RETURN (SELECT coalesce(jsonb_agg(to_jsonb(item) ORDER BY login_id), '[]'::jsonb)
            FROM (SELECT user_id, login_id, name, requested_dept_code FROM public.user_account
                  WHERE status='pending' AND auth_provider='local') AS item);
END;
$$;

CREATE FUNCTION upmutok_accounts.approve(actor uuid, target uuid, department text, assigned_role text, address text)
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
    UPDATE public.user_account AS a SET status='active', dept_code=d.dept_code, role=assigned_role,
        approved_at=statement_timestamp(), approved_by=actor
    FROM public.department AS d
    WHERE a.user_id=target AND a.status='pending' AND a.auth_provider='local'
      AND d.dept_code=department AND d.is_active
    RETURNING a.login_id INTO identifier;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    INSERT INTO public.auth_audit_log(actor_user_id, target_user_id, action, detail_json, ip_address)
    VALUES (actor, target, 'approve',
            jsonb_build_object('from_status','pending','to_status','active','dept_code',department,'role',assigned_role),
            address);
    RETURN jsonb_build_object('user_id',target,'login_id',identifier,'dept_code',department,
                              'role',assigned_role,'status','active');
END;
$$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA upmutok_accounts FROM PUBLIC;
GRANT EXECUTE ON FUNCTION upmutok_accounts.register(uuid,text,text,text,text),
    upmutok_accounts.pending(uuid), upmutok_accounts.approve(uuid,uuid,text,text,text) TO rag_account_ops;
RESET ROLE;
