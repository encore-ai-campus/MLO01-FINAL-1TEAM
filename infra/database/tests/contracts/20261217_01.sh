#!/usr/bin/env bash
set -euo pipefail
container=$1 database=$2
[[ "$container" == db-cd-fixture-upgrade-* && "$database" == rag_v21_teamdev ]]
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" = none
docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" <<'SQL'
BEGIN;
DO $check$
BEGIN
    IF NOT EXISTS (SELECT FROM db_release.migration_history
                   WHERE version='20261217_01' AND filename='20261217_01_local_auth.sql' AND result='success')
       OR has_schema_privilege('rag_db_migrator','upmutok_auth','CREATE')
       OR has_schema_privilege('rag_auth','upmutok_auth','CREATE')
       OR has_schema_privilege('rag_app','upmutok_auth','USAGE')
       OR has_schema_privilege('rag_pipeline','upmutok_auth','USAGE')
       OR has_column_privilege('rag_auth','public.user_account','password_hash','UPDATE')
       OR has_any_column_privilege('rag_auth','public.auth_audit_log','INSERT')
       OR has_function_privilege('rag_auth','upmutok_auth.purge_expired_records()','EXECUTE')
       OR NOT has_function_privilege('rag_batch','upmutok_auth.purge_expired_records()','EXECUTE')
    THEN RAISE EXCEPTION 'Unexpected LOCAL authentication privileges or history'; END IF;
END;
$check$;

SET LOCAL ROLE rag_auth;
INSERT INTO upmutok_auth.session(user_id, token_hash, expires_at)
SELECT user_id, sha256('ci-local'::bytea), now() + interval '1 hour'
FROM public.user_account WHERE login_id='second';
SELECT upmutok_auth.record_login(user_id, 'ci-local-auth', '192.0.2.1')
FROM public.user_account WHERE login_id='second';
RESET ROLE;

UPDATE public.user_account SET status='inactive' WHERE login_id='second';
DO $check$
DECLARE subject uuid;
BEGIN
    SELECT user_id INTO STRICT subject FROM public.user_account WHERE login_id='second';
    IF NOT EXISTS (SELECT FROM upmutok_auth.session
                   WHERE user_id=subject AND token_hash IS NULL AND revoked_at IS NOT NULL)
       OR NOT EXISTS (SELECT FROM public.auth_audit_log WHERE action='login'
                      AND actor_user_id=subject AND target_user_id=subject
                      AND detail_json->>'trace_id'='ci-local-auth')
    THEN RAISE EXCEPTION 'Missing session revocation or login audit'; END IF;
END;
$check$;
ROLLBACK;
SQL
echo 'PASS: LOCAL login audit as rag_auth and deactivation revocation'
