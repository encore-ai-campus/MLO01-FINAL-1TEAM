-- Disable AUTH_ACCOUNT_DATABASE_URL and restart APP before this rollback.
-- Keep existing accounts and audit events.
DROP FUNCTION upmutok_accounts.approve(uuid,uuid,text,text,text);
DROP FUNCTION upmutok_accounts.pending(uuid);
DROP FUNCTION upmutok_accounts.register(uuid,text,text,text,text);
DROP SCHEMA upmutok_accounts;
REVOKE INSERT (actor_user_id, target_user_id, action, detail_json, ip_address)
    ON public.auth_audit_log FROM rag_account_owner;
REVOKE SELECT (dept_code, is_active) ON public.department FROM rag_account_owner;
REVOKE SELECT (user_id, dept_code, status, role, auth_provider, login_id, name, requested_dept_code),
    INSERT (login_id, name, requested_dept_code, password_hash),
    UPDATE (status, dept_code, role, approved_at, approved_by) ON public.user_account FROM rag_account_owner;
REVOKE USAGE ON SCHEMA public FROM rag_account_owner;
