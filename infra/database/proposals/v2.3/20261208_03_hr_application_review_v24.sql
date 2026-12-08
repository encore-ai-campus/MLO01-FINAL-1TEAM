-- LOCAL v2.4 policy alignment. Apply after the HR approval migration.
BEGIN;
SET LOCAL ROLE rag_account_owner;

CREATE FUNCTION upmutok_accounts.application_role_denied(actor uuid, target uuid, address text, operation text)
RETURNS jsonb LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    INSERT INTO public.auth_audit_log(actor_user_id,target_user_id,action,detail_json,ip_address)
    VALUES (actor,target,'acl_denied',jsonb_build_object('reason','role_required','operation',operation),address);
    RETURN jsonb_build_object('status','role_required');
END;
$$;
REVOKE ALL ON FUNCTION upmutok_accounts.application_role_denied(uuid,uuid,text,text) FROM PUBLIC;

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
                    AND (staff_role='admin' OR role IN ('employee','new_hire'))) AS item);
END;
$$;

CREATE OR REPLACE FUNCTION upmutok_accounts.approve(actor uuid, target uuid, department text, assigned_role text, address text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE identifier text; staff_role text; target_role text;
BEGIN
    PERFORM FROM public.user_account AS a WHERE a.user_id=actor FOR UPDATE;
    staff_role := upmutok_accounts.approval_actor_role(actor);
    IF staff_role IS NULL OR actor=target THEN
        RAISE EXCEPTION 'Approval actor is not eligible' USING ERRCODE='42501';
    END IF;
    SELECT a.role INTO target_role FROM public.user_account AS a
    WHERE a.user_id=target AND a.status='pending' AND a.approved_at IS NULL AND a.auth_provider='local'
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF staff_role='dept_manager' AND (target_role NOT IN ('employee','new_hire') OR COALESCE(assigned_role,'') NOT IN ('employee','new_hire')) THEN
        RETURN upmutok_accounts.application_role_denied(actor,target,address,'approve');
    END IF;
    IF assigned_role IS NULL OR assigned_role NOT IN ('employee','new_hire') THEN
        RAISE EXCEPTION 'Role is outside approval policy' USING ERRCODE='22023';
    END IF;
    UPDATE public.user_account AS a SET password_hash=NULL, dept_code=d.dept_code, role=assigned_role,
        approved_at=statement_timestamp(), approved_by=actor
    FROM public.department AS d
    WHERE a.user_id=target AND d.dept_code=department AND d.is_active
    RETURNING a.login_id INTO identifier;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    INSERT INTO public.auth_audit_log(actor_user_id,target_user_id,action,detail_json,ip_address)
    VALUES (actor,target,'approve',
            jsonb_build_object('from_status','pending','to_status','password_setup_pending','dept_code',department,'role',assigned_role),
            address);
    RETURN jsonb_build_object('user_id',target,'login_id',identifier,'dept_code',department,
                              'role',assigned_role,'status','password_setup_pending');
END;
$$;

CREATE FUNCTION upmutok_accounts.review_application(actor uuid, target uuid, decision text, reason text, address text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE staff_role text; target_role text; new_status text; audit_action text;
BEGIN
    PERFORM FROM public.user_account AS a WHERE a.user_id=actor FOR UPDATE;
    staff_role := upmutok_accounts.approval_actor_role(actor);
    IF staff_role IS NULL OR actor=target THEN
        RAISE EXCEPTION 'Review actor is not eligible' USING ERRCODE='42501';
    END IF;
    CASE decision
        WHEN 'request_revision' THEN
            new_status := 'revision_requested';
            audit_action := 'signup_revision_requested';
        WHEN 'reject' THEN
            new_status := 'rejected';
            audit_action := 'signup_reject';
        ELSE
            RAISE EXCEPTION 'Invalid review decision' USING ERRCODE='22023';
    END CASE;
    IF reason IS NULL OR char_length(btrim(reason)) NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'Invalid review reason' USING ERRCODE='22023';
    END IF;
    SELECT a.role INTO target_role FROM public.user_account AS a
    WHERE a.user_id=target AND a.status='pending' AND a.approved_at IS NULL AND a.auth_provider='local'
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF staff_role='dept_manager' AND target_role NOT IN ('employee','new_hire') THEN
        RETURN upmutok_accounts.application_role_denied(actor,target,address,decision);
    END IF;

    UPDATE public.user_account SET status=new_status WHERE user_id=target;
    INSERT INTO public.auth_audit_log(actor_user_id,target_user_id,action,detail_json,ip_address)
    VALUES (actor,target,audit_action,jsonb_build_object('from_status','pending','to_status',new_status,'reason',btrim(reason)),address);
    RETURN jsonb_build_object('user_id',target,'status',new_status);
END;
$$;

REVOKE ALL ON FUNCTION upmutok_accounts.review_application(uuid,uuid,text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION upmutok_accounts.review_application(uuid,uuid,text,text,text) TO rag_account_ops;
RESET ROLE;
COMMIT;
