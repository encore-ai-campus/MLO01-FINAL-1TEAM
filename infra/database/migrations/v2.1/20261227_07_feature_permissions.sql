-- CHECK constraint for the setting key feature_permissions: rules saying who may use the management screens (audit log, term
-- dictionary, feedback review, Golden QA export, packs, suggested questions), and for which departments. It takes the place of
-- admin_features. Same judgement as rag_shared/policy_settings/feature_permissions.py; the integration test
-- test_system_setting_checks.py compares both on generated values.
-- Refused, besides what fn_setting_is_who (20261227_05) refuses in "who": a missing or unknown item, an empty or repeated list,
-- "*" or a word of scope inside a department list, and any scope but "all" together with an action that has no department (only
-- review_feedback and edit_dept_questions have one). No rule at all is accepted: then only the company administrator does it all.
-- A rule opens the screen, not the documents: what the person may not see is hidden by the application.
-- Whether a role or a department exists is asked by the policy API, not here: a CHECK reads no other table.
-- Also rewrites the target of waiting requests for a new department-only (grade B) term: "term" becomes "DEPT term", the key the
-- application of this release writes (candidate_key in rag_api/contracts/ontology_candidates.py), so that departments no longer
-- block each other and the same department still has one waiting request per term. A term key never contains a space. A row stays
-- as it is when the new key is already waiting; of two long terms cut to the same key the older one gets it. Reviewed requests are not touched.
-- Adds one function and one constraint. No table, column or grant on a table changes. The row admin_features and its CHECK stay:
-- the application reads that row until feature_permissions is saved for the first time.
-- Release order: this increment, then every application instance, then save a value. A grade B request sent to an old instance in
-- between keeps the old key; it can be reviewed as usual, and run this file again to rewrite it. An application of release rag-v2.4.19
-- refuses to start while a feature_permissions row exists. Undo: write the same meaning into admin_features first, then delete the
-- feature_permissions row; otherwise a right the company took away is open again.
-- If a stored row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $feature_permissions_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, 'public.review_task'::regclass) AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The feature permission check requires public.system_setting and public.review_task to be owned by the migration role';
    END IF;
END;
$feature_permissions_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_feature_permissions(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    by_dept CONSTANT TEXT[] := ARRAY['review_feedback', 'edit_dept_questions'];
    v_rule JSONB;
BEGIN
    IF NOT (public.fn_setting_is_object(p_value, ARRAY['rules'], ARRAY['rules'])
            AND jsonb_typeof(p_value -> 'rules') = 'array') THEN
        RETURN false;
    END IF;
    FOR v_rule IN SELECT value FROM jsonb_array_elements(p_value -> 'rules') LOOP
        IF NOT coalesce(
            public.fn_setting_is_object(v_rule, ARRAY['who', 'scope', 'actions'], ARRAY['who', 'scope', 'actions'])
            AND public.fn_setting_is_who(v_rule -> 'who')
            AND public.fn_setting_is_list(v_rule -> 'actions', by_dept || ARRAY['view_audit', 'edit_dictionary', 'export_golden',
                                          'manage_packs', 'edit_public_questions'], 1)
            AND (v_rule -> 'scope' = '"all"'::jsonb
                 OR ((v_rule -> 'scope' = '"own_dept"'::jsonb
                      OR (public.fn_setting_is_codes(v_rule -> 'scope', 32) AND NOT v_rule -> 'scope' ? '*'))
                     AND public.fn_setting_is_list(v_rule -> 'actions', by_dept, 1))), false) THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_check_setting_feature_permissions(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_feature_permissions(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_feature_permissions,
    ADD CONSTRAINT chk_system_setting_feature_permissions CHECK (
        setting_key <> 'feature_permissions' OR coalesce(public.fn_check_setting_feature_permissions(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_feature_permissions;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: feature_permissions. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;

UPDATE public.review_task AS t
SET target_id = k.new_id
FROM (SELECT DISTINCT ON (new_id) task_id, left((payload_json #>> '{values,allowed_depts,0}') || ' ' || target_id, 128) AS new_id
      FROM public.review_task
      WHERE status = 'pending' AND task_type = 'ontology_candidate' AND target_type = 'concept_request'
        AND payload_json ->> 'op' = 'create' AND payload_json #>> '{values,security_level}' = 'B'
        AND strpos(target_id, ' ') = 0
      ORDER BY new_id, created_at, task_id) AS k
WHERE t.task_id = k.task_id AND t.status = 'pending' AND k.new_id IS NOT NULL
  AND NOT EXISTS (SELECT FROM public.review_task AS w
                  WHERE w.status = 'pending' AND w.task_type = t.task_type AND w.target_type = t.target_type AND w.target_id = k.new_id);
