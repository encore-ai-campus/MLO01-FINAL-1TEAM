-- CHECK constraint for the setting key upload_review_permissions: rules saying who may upload, publish without a review and
-- review, on documents owned by which departments, of which types and grades; bans that win over the rules; and whether an
-- upload may replace a version that waits for review. Same judgement as
-- rag_shared/policy_settings/upload_review_permissions.py; the integration test test_system_setting_checks.py compares both
-- on generated values.
-- Refused, besides what 20261227_01 refuses in one rule: publishing or changing the document type without the matching
-- upload action in the same rule (filling it in would open an upload nobody wrote), a missing top-level item, and a ban
-- without its condition. An empty list of rules is accepted: nobody uploads and nobody reviews.
-- The check of one rule moves out of fn_check_setting_document_permissions into fn_setting_is_rule, used by both keys. That
-- function is replaced with the same judgement, so its constraint needs no new validation.
-- Adds three functions and one constraint. No table, column or grant on a table changes. The older key
-- document_workflow_policy keeps its row and its check: without a stored value for the new key the application reads the
-- older one. Save a value only after every application, intake and worker instance runs the release that reads this key.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $upload_review_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid = 'public.system_setting'::regclass AND relowner = current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The upload and review check requires public.system_setting to be owned by the migration role';
    END IF;
END;
$upload_review_contract$;

-- Who a rule or a ban is about: at least one role, and departments and accounts that are "*" or distinct codes.
CREATE OR REPLACE FUNCTION public.fn_setting_is_who(p_who JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    -- An account is written one way only (lower case), so that a duplicate is always seen.
    SELECT CASE WHEN public.fn_setting_is_object(p_who, ARRAY['roles', 'depts', 'users'], ARRAY['roles'])
                 AND public.fn_setting_is_list(p_who -> 'roles', ARRAY['ADMIN', 'DEPT_MANAGER', 'EMPLOYEE', 'NEW_HIRE'], 1)
                 AND public.fn_setting_is_codes(coalesce(p_who -> 'depts', '["*"]'), 32)
                 AND public.fn_setting_is_codes(coalesce(p_who -> 'users', '["*"]'), 36)
                THEN NOT EXISTS (SELECT FROM jsonb_array_elements_text(coalesce(p_who -> 'users', '["*"]')) AS u(id)
                                 WHERE u.id <> '*' AND u.id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
                ELSE false END
$$;

-- One permission rule whose actions are all in p_actions.
CREATE OR REPLACE FUNCTION public.fn_setting_is_rule(p_rule JSONB, p_actions TEXT[])
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_rule, ARRAY['who', 'actions', 'scope', 'doc_types', 'security_levels'], ARRAY['who', 'actions', 'scope'])
        AND public.fn_setting_is_who(p_rule -> 'who')
        AND public.fn_setting_is_list(p_rule -> 'actions', p_actions, 1)
        AND (public.fn_setting_is_choice(p_rule -> 'scope', ARRAY['all', 'own_dept'])
             OR (public.fn_setting_is_codes(p_rule -> 'scope', 32) AND NOT p_rule -> 'scope' ? '*'))
        AND public.fn_setting_is_list(coalesce(p_rule -> 'doc_types', '["ojt_guide"]'),
                                      ARRAY['official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference'], 1)
        AND public.fn_setting_is_list(coalesce(p_rule -> 'security_levels', '["C"]'), ARRAY['A', 'B', 'C', 'D'], 1), false)
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_document_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['rules'], ARRAY['rules'])
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    RETURN jsonb_array_length(p_value -> 'rules') > 0
       AND NOT EXISTS (
           SELECT FROM jsonb_array_elements(p_value -> 'rules') AS r(item)
           WHERE NOT public.fn_setting_is_rule(r.item, ARRAY['browse', 'view_rejections', 'abandon', 'unpublish', 'extend', 'expire',
                                                             'verify', 'set_discoverable', 'rollback', 'reactivate', 'update_acl', 'change_owner'])
       );
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_upload_review_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    items CONSTANT TEXT[] := ARRAY['rules', 'deny', 'block_overwrite_pending_review'];
    v_rule JSONB;
    v_deny JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, items, items)
            AND jsonb_typeof(p_value -> 'rules') = 'array'
            AND jsonb_typeof(p_value -> 'deny') = 'array'
            AND jsonb_typeof(p_value -> 'block_overwrite_pending_review') = 'boolean') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT public.fn_setting_is_rule(v_rule, ARRAY['upload_new', 'upload_version', 'change_doc_type', 'publish_new',
                                                       'publish_version', 'approve', 'reject']) THEN
            RETURN false;
        END IF;
        IF (v_rule -> 'actions' ? 'publish_new' AND NOT v_rule -> 'actions' ? 'upload_new')
           OR (v_rule -> 'actions' ?| ARRAY['publish_version', 'change_doc_type'] AND NOT v_rule -> 'actions' ? 'upload_version') THEN
            RETURN false;
        END IF;
    END LOOP;
    FOR v_deny IN SELECT value FROM jsonb_array_elements(p_value -> 'deny') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_deny, ARRAY['who', 'actions', 'when'], ARRAY['who', 'actions', 'when'])
            AND public.fn_setting_is_who(v_deny -> 'who')
            AND public.fn_setting_is_list(v_deny -> 'actions', ARRAY['approve', 'reject'], 1)
            AND public.fn_setting_is_choice(v_deny -> 'when', ARRAY['uploaded_by_me']), false) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_setting_is_who(JSONB), public.fn_setting_is_rule(JSONB, TEXT[]),
    public.fn_check_setting_document_permissions(JSONB), public.fn_check_setting_upload_review_permissions(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_setting_is_who(JSONB), public.fn_setting_is_rule(JSONB, TEXT[]),
    public.fn_check_setting_document_permissions(JSONB), public.fn_check_setting_upload_review_permissions(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_upload_review_permissions,
    ADD CONSTRAINT chk_system_setting_upload_review_permissions CHECK (
        setting_key <> 'upload_review_permissions'
        OR coalesce(public.fn_check_setting_upload_review_permissions(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_upload_review_permissions;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: upload_review_permissions. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
