#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261223_02_system_setting_checks.sql"
keys="'active_packs','public_ojt_questions','pack_gate_mode','document_workflow_policy','admin_features','feedback_policy','input_pii_policy','ontology_policy','retention_policy'"
functions="SELECT p.oid FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND (p.proname LIKE 'fn\_setting\_is\_%' OR p.proname LIKE 'fn\_check\_setting\_%')"

# 1. Nine validated CHECK constraints, one per key. Twelve IMMUTABLE invoker functions owned by the table owner with a
#    restricted search_path; only rag_app (the writer of system_setting) may execute them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN (SELECT 'chk_system_setting_' || k FROM unnest(ARRAY[$keys]) k)")" = 9
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.oid IN ($functions) AND p.provolatile = 'i' AND NOT p.prosecdef AND p.proowner = (SELECT relowner FROM pg_class WHERE oid = 'public.system_setting'::regclass) AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp']")" = 12
test "$(psql_fixture -c "SELECT NOT EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl WHERE p.oid IN ($functions) AND acl.grantee <> p.proowner AND (acl.grantee <> 'rag_app'::regrole OR acl.is_grantable))")" = t
test "$(psql_fixture -c "SELECT bool_and(has_function_privilege('rag_app', p.oid, 'EXECUTE')) AND bool_and(NOT has_function_privilege(r, p.oid, 'EXECUTE')) FROM pg_proc p CROSS JOIN unnest(ARRAY['rag_pipeline','rag_batch','rag_auth','rag_admin','rag_monitor']) AS r WHERE p.oid IN ($functions)")" = t

# 2. Behavior as rag_app inside a rolled-back transaction: today's defaults and seeds pass, one wrong item per key is a
#    check violation, a key without a check takes any JSON. pg_temp.attempt returns '' or the SQLSTATE.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.attempt(p_key text, p_value text) RETURNS text LANGUAGE plpgsql AS $f$
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES (p_key, p_value::jsonb)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN
        RETURN '';
    WHEN OTHERS THEN
        RETURN SQLSTATE;
    END;
END;
$f$;
CREATE FUNCTION pg_temp.expect(p_key text, p_value text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := pg_temp.attempt(p_key, p_value);
BEGIN
    IF v_got IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261223_02 %=% : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(k, v, '') FROM (VALUES
    ('active_packs', '{"active_pack": "it_service", "active_packs": ["base", "it_service"]}'),
    ('active_packs', '{"active_pack": "hr", "active_packs": ["hr", "base"]}'),
    ('public_ojt_questions', '["첫 주 준비 사항을 알려주세요.", "계정 등록 절차는 어떻게 되나요?"]'),
    ('public_ojt_questions', '[]'),
    ('pack_gate_mode', '{"enforce": false}'),
    ('document_workflow_policy', '{"upload": {"roles": {"ADMIN": {"enabled": true, "allowed_doc_types": ["ojt_guide"], "auto_publish_doc_types": ["ojt_guide"]}, "DEPT_MANAGER": {"enabled": true}, "EMPLOYEE": {"enabled": false}, "NEW_HIRE": {"enabled": false}}}, "review": {"roles": {"ADMIN": {"scope": "all", "doc_types": ["ojt_guide"], "can_approve": true, "can_reject": true}}, "designated_reviewers": [{"user_id": "00000000-0000-4000-8000-000000000001", "dept_codes": ["HR"], "doc_types": ["ojt_guide"], "can_approve": false, "can_reject": true}]}}'),
    ('admin_features', '{}'),
    ('admin_features', '{"feedback_review": {"roles": {"ADMIN": {"scope": "all"}, "DEPT_MANAGER": {"scope": "own_dept"}}}, "golden_export": {"roles": ["ADMIN"]}}'),
    ('feedback_policy', '{}'),
    ('feedback_policy', '{"transitions": {"open": ["resolved"]}, "final_states": ["resolved"], "golden_export_levels": ["C"]}'),
    ('input_pii_policy', '{}'),
    ('input_pii_policy', '{"mask_types": ["salary"], "block_types": ["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number", "phone_number"]}'),
    ('ontology_policy', '{"create_defaults": {"term_type": "policy"}, "change_requests": {"enabled": false, "roles": []}}'),
    ('retention_policy', '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}'),
    ('some_future_key', '[null, "anything"]')
) AS ok(k, v);
SELECT pg_temp.expect(k, v, '23514') FROM (VALUES
    ('active_packs', 'null'),
    ('active_packs', '{"active_pack": "hr", "active_packs": ["base", "it_service"]}'),
    ('active_packs', '{"active_pack": " hr", "active_packs": ["base", " hr"]}'),
    ('active_packs', '{"active_pack": "hr", "active_packs": ["base", "hr", "hr"]}'),
    ('active_packs', '{"active_pack": "hr", "active_packs": ["base", "hr"], "note": 1}'),
    ('pack_gate_mode', '{"enforce": true, "note": 1}'),
    ('public_ojt_questions', '["a", "a"]'),
    ('public_ojt_questions', '[" a"]'),
    ('public_ojt_questions', '[1]'),
    ('pack_gate_mode', '{"enforce": "true"}'),
    ('pack_gate_mode', '[]'),
    ('document_workflow_policy', '{"upload": {"roles": {}}, "review": {"roles": {}}}'),
    ('document_workflow_policy', '{"upload": {"roles": {"ADMIN": {"enabled": false, "auto_publish_modes": ["new"], "allowed_modes": ["new"]}, "DEPT_MANAGER": {"enabled": true}, "EMPLOYEE": {"enabled": true}, "NEW_HIRE": {"enabled": true}}}, "review": {"roles": {}}}'),
    ('document_workflow_policy', '{"upload": {"roles": {"ADMIN": {"enabled": true, "auto_publish_doc_types": ["ojt_guide"]}, "DEPT_MANAGER": {"enabled": true}, "EMPLOYEE": {"enabled": true}, "NEW_HIRE": {"enabled": true}}}, "review": {"roles": {}}}'),
    ('document_workflow_policy', '{"upload": {"roles": {"ADMIN": {"enabled": true}, "DEPT_MANAGER": {"enabled": true}, "EMPLOYEE": {"enabled": true}, "NEW_HIRE": {"enabled": true}}}, "review": {"roles": {}, "designated_reviewers": [{"user_id": "x", "dept_codes": ["HR"], "doc_types": ["ojt_guide"], "can_approve": true, "can_reject": true}]}}'),
    ('document_workflow_policy', '{"upload": {"roles": {"ADMIN": {"enabled": true}, "DEPT_MANAGER": {"enabled": true}, "EMPLOYEE": {"enabled": true}, "NEW_HIRE": {"enabled": true}}}, "review": {"roles": {}, "designated_reviewers": [{"user_id": "00000000-0000-4000-8000-000000000001", "dept_codes": ["DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD"], "doc_types": ["ojt_guide"], "can_approve": true, "can_reject": true}]}}'),
    ('admin_features', '{"feedback_review": {"roles": {"DEPT_MANAGER": {"scope": "all"}}}}'),
    ('admin_features', '{"audit_logs": {"roles": ["ADMIN", "ADMIN"]}}'),
    ('feedback_policy', '{"transitions": {"in_review": ["resolved"]}}'),
    ('feedback_policy', '{"final_states": ["in_review", "resolved", "dismissed"]}'),
    ('feedback_policy', '{"golden_export_levels": ["B"]}'),
    ('input_pii_policy', '{"block_types": ["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number", "salary"]}'),
    ('input_pii_policy', '{"mask_types": []}'),
    ('ontology_policy', '{"change_requests": {"enabled": 1}}'),
    ('ontology_policy', '{"create_defaults": {"security_level": "A"}}'),
    ('retention_policy', '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4}'),
    ('retention_policy', '{"chunk_keep_versions": 5.0, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}'),
    ('retention_policy', '{"chunk_keep_versions": 51, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}'),
    ('retention_policy', '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90, "typo": 1}')
) AS bad(k, v);
-- retention_policy: each of the four items alone missing, one below and one above its range (the other three valid).
SELECT pg_temp.expect('retention_policy', bad.v::text, '23514')
FROM (VALUES ('chunk_keep_versions', 1, 50), ('chunk_keep_years', 1, 10), ('audit_db_keep_quarters', 2, 20),
             ('job_result_keep_days', 7, 365)) AS item(k, lo, hi)
CROSS JOIN (SELECT '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}'::jsonb AS base) d
CROSS JOIN LATERAL (VALUES (d.base - item.k), (jsonb_set(d.base, ARRAY[item.k], to_jsonb(item.lo - 1))),
                           (jsonb_set(d.base, ARRAY[item.k], to_jsonb(item.hi + 1)))) AS bad(v);
ROLLBACK;
SQL

# 3. A stored row that already fails a check stops the migration and names the key without printing the value.
catalog() {
    psql_fixture -c "
        SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint
        WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "
        SELECT p.oid::regprocedure::text, p.prosrc, p.proowner::regrole::text, p.provolatile, p.proconfig::text, p.proacl::text
        FROM pg_proc p WHERE p.oid IN ($functions) ORDER BY 1"
}
owner=$(psql_fixture -c "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'public.system_setting'::regclass")
reapply() {
    printf 'SET LOCAL ROLE %s;\nSET LOCAL search_path = pg_catalog, pg_temp;\n' "$owner"
    cat "$mig_file"
    printf '\nRESET ROLE;\n'
}
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_feedback_policy, DROP CONSTRAINT chk_system_setting_pack_gate_mode;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('feedback_policy', '{\"marker_value_9f3c\": 1}'), ('pack_gate_mode', '\"marker_value_9f3c\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    reapply
    printf '%s\n' 'ROLLBACK;'
} | psql_fixture 2>&1); then
    echo 'contract 20261223_02: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: pack_gate_mode, feedback_policy.' <<<"$output"
if grep -F marker_value_9f3c <<<"$output"; then
    echo 'contract 20261223_02: the migration error printed the stored value'
    exit 1
fi

# 4. Second execution as the owner under restricted search_path: same constraints, functions and ACLs; stored rows stay.
before=$(catalog)
rows=$(psql_fixture -c "SELECT string_agg(setting_key || '=' || md5(setting_value::text) || '@' || version, ',' ORDER BY setting_key) FROM public.system_setting")
{ printf 'BEGIN;\n'; reapply; printf 'COMMIT;\n'; } | psql_fixture
test "$(catalog)" = "$before"
test "$(psql_fixture -c "SELECT string_agg(setting_key || '=' || md5(setting_value::text) || '@' || version, ',' ORDER BY setting_key) FROM public.system_setting")" = "$rows"

# 5. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01,20261220_02,20261221_01,20261223_01,20261223_02' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261223_02 system_setting checks per key, privileges, stop on a stored wrong value, idempotent\n'
