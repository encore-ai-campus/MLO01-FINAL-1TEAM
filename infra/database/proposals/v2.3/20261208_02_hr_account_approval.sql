-- LOCAL account operations. Requires 20261208_01_password_setup_links.sql.
BEGIN;
SET LOCAL ROLE rag_account_owner;

CREATE FUNCTION upmutok_accounts.approval_actor_role(actor uuid)
RETURNS text LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT a.role FROM public.user_account AS a
    WHERE a.user_id=actor AND a.status='active' AND a.auth_provider='local'
      AND (a.role='admin' OR (a.role='dept_manager' AND a.dept_code='HR'
           AND EXISTS (SELECT FROM public.department AS d WHERE d.dept_code='HR' AND d.is_active)))
$$;
REVOKE ALL ON FUNCTION upmutok_accounts.approval_actor_role(uuid) FROM PUBLIC;

CREATE OR REPLACE FUNCTION upmutok_accounts.pending(actor uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE staff_role text;
BEGIN
    staff_role := upmutok_accounts.approval_actor_role(actor);
    IF staff_role IS NULL THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    RETURN (SELECT coalesce(jsonb_agg(to_jsonb(item) ORDER BY login_id), '[]'::jsonb)
            FROM (SELECT user_id, login_id, name, requested_dept_code FROM public.user_account
                  WHERE status='pending' AND approved_at IS NULL AND auth_provider='local'
                    AND (staff_role='admin' OR requested_dept_code='HR')) AS item);
END;
$$;

CREATE OR REPLACE FUNCTION upmutok_accounts.approve(actor uuid, target uuid, department text, assigned_role text, address text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE identifier text; staff_role text;
BEGIN
    PERFORM FROM public.user_account AS a WHERE a.user_id=actor FOR UPDATE;
    staff_role := upmutok_accounts.approval_actor_role(actor);
    IF staff_role IS NULL OR actor = target THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    IF staff_role <> 'admin' AND (department IS DISTINCT FROM 'HR' OR NOT EXISTS (
        SELECT FROM public.user_account AS a WHERE a.user_id=target AND a.requested_dept_code='HR'
    )) THEN
        RAISE EXCEPTION 'Application is outside approval scope' USING ERRCODE='42501';
    END IF;
    IF assigned_role IS NULL OR assigned_role NOT IN ('employee', 'new_hire') THEN
        RAISE EXCEPTION 'Role is outside approval policy' USING ERRCODE='22023';
    END IF;
    UPDATE public.user_account AS a SET password_hash=NULL, dept_code=d.dept_code, role=assigned_role,
        approved_at=statement_timestamp(), approved_by=actor
    FROM public.department AS d
    WHERE a.user_id=target AND a.status='pending' AND a.approved_at IS NULL AND a.auth_provider='local'
      AND d.dept_code=department AND d.is_active
      AND (staff_role='admin' OR a.requested_dept_code='HR')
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
RESET ROLE;
COMMIT;
