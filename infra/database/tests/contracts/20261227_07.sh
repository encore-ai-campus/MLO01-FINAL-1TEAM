#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_07_feature_permissions.sql"
data_file="infra/database/proposals/v2.4/feature-permissions.data.sql"
ours="'fn_check_setting_feature_permissions'"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
}

# 1. One validated CHECK; admin_features keeps its own; the function belongs to the migration role and only rag_app may run it.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN ('chk_system_setting_feature_permissions', 'chk_system_setting_admin_features')")" = 2
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 1

# 2. Behavior as rag_app inside a rolled-back transaction: the application default and company values pass, every wrong value is a
#    check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('feature_permissions', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_07 feature_permissions=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
-- One rule; p_rule and p_who change it.
CREATE FUNCTION pg_temp.rule(p_rule jsonb DEFAULT '{}', p_who jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"scope": "own_dept", "actions": ["review_feedback"]}'::jsonb || jsonb_build_object('who', '{"roles": ["EMPLOYEE"], "depts": ["HR"], "users": ["*"]}'::jsonb || p_who) || p_rule
$f$;
CREATE FUNCTION pg_temp.rules(VARIADIC p_rules jsonb[]) RETURNS jsonb LANGUAGE sql AS $f$ SELECT jsonb_build_object('rules', to_jsonb(p_rules)) $f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["view_audit", "edit_dictionary", "review_feedback", "export_golden", "manage_packs", "edit_dept_questions", "edit_public_questions", "edit_settings", "view_uploads"]},
                 {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["review_feedback", "edit_dept_questions"]}]}'::jsonb),
    ('{"rules": []}'), (pg_temp.rules(pg_temp.rule(), pg_temp.rule())), (pg_temp.rules(pg_temp.rule('{"scope": ["FIN", "LGL"], "actions": ["edit_dept_questions", "view_uploads"]}'))), (pg_temp.rules(pg_temp.rule('{"scope": "own_dept", "actions": ["view_uploads"]}'))),
    (pg_temp.rules(pg_temp.rule('{"scope": "all", "actions": ["view_audit"]}', '{"roles": ["AUDITOR"], "users": ["00000000-0000-4000-8000-0000000000aa"]}')))) AS ok(v);
SELECT pg_temp.expect(pg_temp.rules(pg_temp.rule(), pg_temp.rule(jsonb_build_object('scope', scope, 'actions', jsonb_build_array('review_feedback', action)))), '23514')
FROM unnest(ARRAY['view_audit', 'edit_dictionary', 'export_golden', 'manage_packs', 'edit_public_questions', 'edit_settings']) AS a(action), (VALUES ('"own_dept"'::jsonb), ('["FIN"]')) AS s(scope);
SELECT pg_temp.expect(pg_temp.rules(pg_temp.rule(), bad.v), '23514') FROM (VALUES  -- the second rule is wrong
    (pg_temp.rule() - 'who'), (pg_temp.rule() - 'actions'), (pg_temp.rule() - 'scope'), (pg_temp.rule('{"doc_types": ["ojt_guide"]}')), ('null'::jsonb), ('[]'),
    (pg_temp.rule('{"who": null}')), (pg_temp.rule('{"who": {}}')), (pg_temp.rule('{}', '{"typo": 1}')), (pg_temp.rule('{}', '{"roles": []}')), (pg_temp.rule('{}', '{"roles": ["COMPANY_ADMIN"]}')),
    (pg_temp.rule('{}', '{"roles": ["SYSTEM"]}')), (pg_temp.rule('{}', '{"depts": []}')), (pg_temp.rule('{}', '{"users": ["someone"]}')),
    (pg_temp.rule('{"actions": []}')), (pg_temp.rule('{"actions": ["browse"]}')), (pg_temp.rule('{"scope": "all", "actions": ["edit_setting"]}')), (pg_temp.rule('{"actions": ["review_feedback", "review_feedback"]}')), (pg_temp.rule('{"actions": [1]}')), (pg_temp.rule('{"actions": null}')),
    (pg_temp.rule('{"scope": 1}')), (pg_temp.rule('{"scope": null}')), (pg_temp.rule('{"scope": "FIN"}')), (pg_temp.rule('{"scope": []}')), (pg_temp.rule('{"scope": ["*"]}')),
    (pg_temp.rule('{"scope": ["all"]}')), (pg_temp.rule('{"scope": ["own_dept", "FIN"]}')), (pg_temp.rule('{"scope": ["FIN", "FIN"]}'))) AS bad(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('"x"'), ('{"rules": {}}'), ('{"rules": null}'), (pg_temp.rules(pg_temp.rule()) || '{"typo": 1}')) AS bad(v);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_07: a non-owner applied the migration'
    exit 1
fi
grep -F 'The feature permission check requires public.system_setting and public.review_task to be owned by the migration role' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_feature_permissions;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('feature_permissions', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_07: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: feature_permissions.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261227_07: the migration error printed the stored value'
    exit 1
fi

# 6. The migration alone keeps every request: the release tool would refuse a changed row. With the separate file waiting requests for a new grade B term get the department in front of the key; everything else keeps its key, and so does the
#    later of two long terms whose new keys are cut to the same 128 characters. Twice is the same.
rows=$({
    printf '%s\n' 'BEGIN;'
    cat <<'SQL'
INSERT INTO public.review_task (task_type, target_type, target_id, status, reason, payload_json)
SELECT 'ontology_candidate', target_type, target_id, status, 'contract_07', jsonb_build_object('op', 'create', 'origin', 'dept_manager', 'values',
       jsonb_build_object('security_level', level, 'allowed_depts', depts))
FROM (VALUES ('concept_request', 'one', 'pending', 'B', '["HR"]'::jsonb), ('concept_request', 'two', 'pending', 'C', '["ALL_EMP"]'),
             ('concept_request', 'three', 'rejected', 'B', '["HR"]'), ('concept', 'four', 'pending', 'B', '["HR"]'),
             ('concept_request', 'five', 'pending', 'B', '["HR"]'), ('concept_request', 'HR five', 'pending', 'B', '["HR"]'),
             ('concept_request', 'six', 'pending', 'B', '[]'), ('concept_request', repeat('x', 128), 'pending', 'B', '["HR"]'),
             ('concept_request', repeat('y', 126) || 'a', 'pending', 'B', '["HR"]'), ('concept_request', repeat('y', 126) || 'b', 'pending', 'B', '["HR"]')) AS v(target_type, target_id, status, level, depts);
SET LOCAL ROLE rag_db_migrator;
SQL
    keys="SELECT md5(string_agg(t::text, ' ' ORDER BY task_id)) FROM public.review_task t;"
    printf '%s\n' "$keys"
    cat "$mig_file"
    printf '%s\n' "$keys"
    cat "$data_file" "$data_file"
    printf '%s\n' "SELECT string_agg(left(target_id, 8), ',' ORDER BY left(target_id, 8) COLLATE \"C\") || ' ' || max(length(target_id)) FROM public.review_task WHERE reason = 'contract_07';" 'ROLLBACK;'
} | psql_fixture 2>/dev/null)
test "$(head -1 <<<"$rows")" = "$(sed -n 2p <<<"$rows")"
test "$(tail -1 <<<"$rows")" = 'HR five,HR one,HR xxxxx,HR yyyyy,five,four,six,three,two,yyyyyyyy 128'

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_07 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_07 feature_permissions check per item, actions without a department, function grants, owner gate, stop on a stored wrong value, existing requests kept, keyed by department by the separate file, idempotent\n'
