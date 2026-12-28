-- CHECK constraint for the setting key upload_review_permissions: rules saying who may upload, publish without a review and
-- review, on documents owned by which departments, of which types, grades and file formats; bans that win over the rules; and
-- whether an upload may replace a version that waits for review. Same judgement as
-- rag_shared/policy_settings/upload_review_permissions.py; the integration test test_system_setting_checks.py compares both
-- on generated values.
-- Refused, besides what 20261227_01 refuses in one rule: publishing or changing the document type without the matching
-- upload action in the same rule (filling it in would open an upload nobody wrote), a missing top-level item, and a ban
-- without its condition. An empty list of rules is accepted: nobody uploads and nobody reviews.
-- The check of one rule moves out of fn_check_setting_document_permissions into fn_setting_is_rule, used by both keys. That
-- function is replaced with the same judgement, so its constraint needs no new validation.
-- formats, the formats of the uploaded file a rule is about, belongs to this key only. A rule that publishes must write it: left
-- out it would mean every format, and converted documents would be published unread. A rule that approves or rejects must not.
-- With that, the review list of upload_formats is gone and its check of 20261226_01 is replaced by one without it: whether a
-- format goes to review is decided in one place.
-- Before stopping the applications, look for a stored upload_formats row:
--     SELECT setting_value FROM public.system_setting WHERE setting_key = 'upload_formats';
-- If there is one, write the value down and delete the row, deploy, and save it again through the policy API of the new release
-- without review. While the row is missing the defaults apply, and converted documents of everyone go to review. A row that
-- still has review stops this migration. It is not rewritten here: a deployment that changes a stored row is rolled back.
-- Adds three functions and one constraint, and replaces the upload_formats constraint. No table, column or grant on a table
-- changes. The older key document_workflow_policy keeps its row and its check: without a stored value for the new key the
-- application reads the older one. Save a value only after every application, intake and worker instance runs the release that reads this key.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.
-- Undo: infra/database/proposals/v2.4/upload-formats-review.rollback.sql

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
        IF jsonb_typeof(v_rule) <> 'object' THEN  -- removing a key from anything else is an error or changes it
            RETURN false;
        END IF;
        IF NOT public.fn_setting_is_rule(v_rule - 'formats', ARRAY['upload_new', 'upload_version', 'change_doc_type', 'publish_new',
                                                       'publish_version', 'approve', 'reject']) THEN
            RETURN false;
        END IF;
        IF (v_rule -> 'actions' ? 'publish_new' AND NOT v_rule -> 'actions' ? 'upload_new')
           OR (v_rule -> 'actions' ?| ARRAY['publish_version', 'change_doc_type'] AND NOT v_rule -> 'actions' ? 'upload_version') THEN
            RETURN false;
        END IF;
        IF v_rule ? 'formats' THEN
            IF v_rule -> 'actions' ?| ARRAY['approve', 'reject']
               OR NOT coalesce(public.fn_setting_is_list(v_rule -> 'formats', ARRAY['md', 'docx', 'hwpx', 'pdf'], 1), false) THEN
                RETURN false;
            END IF;
        ELSIF v_rule -> 'actions' ?| ARRAY['publish_new', 'publish_version'] THEN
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
    DROP CONSTRAINT IF EXISTS chk_system_setting_upload_formats,
    ADD CONSTRAINT chk_system_setting_upload_formats CHECK (
        setting_key <> 'upload_formats' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['allowed', 'max_pages', 'timeout_seconds'],
                                        ARRAY['allowed', 'max_pages', 'timeout_seconds'])
            AND public.fn_setting_is_list(setting_value -> 'allowed', ARRAY['md', 'docx', 'hwpx', 'pdf'])
            AND setting_value -> 'allowed' ? 'md'
            AND public.fn_setting_is_int(setting_value -> 'max_pages', 1, 600)
            AND public.fn_setting_is_int(setting_value -> 'timeout_seconds', 5, 300), false)) NOT VALID,
    DROP CONSTRAINT IF EXISTS chk_system_setting_upload_review_permissions,
    ADD CONSTRAINT chk_system_setting_upload_review_permissions CHECK (
        setting_key <> 'upload_review_permissions'
        OR coalesce(public.fn_check_setting_upload_review_permissions(setting_value), false)) NOT VALID;
-- One constraint at a time, so a stored row that fails is reported by key. The value is not printed.
DO $setting_validate$
DECLARE
    v_key TEXT;
    v_failed TEXT[] := '{}';
BEGIN
    FOREACH v_key IN ARRAY ARRAY['upload_formats', 'upload_review_permissions'] LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.system_setting VALIDATE CONSTRAINT %I', 'chk_system_setting_' || v_key);
        EXCEPTION WHEN check_violation THEN
            v_failed := v_failed || v_key;
        END;
    END LOOP;
    IF cardinality(v_failed) > 0 THEN
        RAISE EXCEPTION 'system_setting values fail the new checks for: %. Write each value down, fix or delete the row, then re-run; a deleted value is saved again through the policy API',
            array_to_string(v_failed, ', ');
    END IF;
END;
$setting_validate$;
