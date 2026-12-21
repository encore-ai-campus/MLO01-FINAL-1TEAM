#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261220_02_audit_policy_ojt_actions.sql"
# SHA-256 of the v21_guard_audit_action() body in $mig_file; apps/rag_shared/db_contract_v24.py accepts it next to 20261208_04's.
new_digest=34ebc8ed9dce0f7b8ecdde398b1a6b8f2b8ef63c0dda2237a3b4268869f98c41

guard_catalog() {
    psql_fixture -c "
        SELECT oid, proname, proowner, proacl, prosecdef, encode(sha256(convert_to(prosrc, 'UTF8')), 'hex')
        FROM pg_catalog.pg_proc
        WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure,
                      'public.fn_guard_pipeline_intake_link()'::regprocedure)
        ORDER BY proname"
}

# 1. Same owner, invoker rights and trigger; the audit guard body is the reviewed one.
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') = '$new_digest'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_trigger WHERE tgrelid = 'public.auth_audit_log'::regclass AND tgname = 'trg_v21_guard_audit_action' AND tgenabled IN ('O', 'A') AND tgfoid = 'public.v21_guard_audit_action()'::regprocedure")" = 1
before=$(guard_catalog)

# 2. Behavioral checks inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
SET LOCAL ROLE rag_app;
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('policy_update', '{"key": "fixture"}');
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('ojt_update', '{"scope": "public"}');
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('golden_export', '{"format": "jsonl"}');
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('pack_switch', '{}');
DO $app_check$
BEGIN
    BEGIN
        INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('policy_delete', '{}');
        RAISE EXCEPTION 'rag_app wrote an audit action outside the API policy';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$app_check$;
RESET ROLE;
SET LOCAL ROLE rag_pipeline;
DO $pipe_check$
BEGIN
    BEGIN
        INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('policy_update', '{}');
        RAISE EXCEPTION 'rag_pipeline wrote policy_update';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('golden_export', '{}');
        RAISE EXCEPTION 'rag_pipeline wrote golden_export';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('acl_denied', '{}');
END;
$pipe_check$;
ROLLBACK;
SQL

# 3. Second execution idempotency as rag_db_migrator under restricted search_path keeps identity, owner and ACL.
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(guard_catalog)" = "$before"

# 4. Migration history.
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) = '20261202_01,20261203_01,20261208_00,20261208_01,20261208_02,20261208_03,20261208_04,20261209_01,20261209_02,20261209_03,20261210_01,20261220_01,20261220_02' FROM db_release.migration_history WHERE result='success'")" = t

printf 'PASS: 20261220_02 audit guard adds policy_update, ojt_update and golden_export for rag_app only, idempotent\n'
