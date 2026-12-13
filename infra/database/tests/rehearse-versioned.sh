#!/usr/bin/env bash
set -euo pipefail

# The legacy migration is part of db/init.sql and is never replayed as v2.1.
legacy=infra/database/migrations/20261126_01_review_reason.sql
if [[ "$(git hash-object "$legacy")" != c9894f252c58ef3e64e21efc1367e5f9007d7c85 ]]; then
    echo '::error::The archived v1.12 migration is immutable; add a new migration.'
    exit 1
fi

work=$(mktemp -d)
plan="$work/plan"
state="$work/state"
mkdir "$plan"
db=rag_v21_teamdev
container="db-cd-fixture-$$-$RANDOM"
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH

PYTHONPATH=infra/database python3 - <<'PY'
from migrate_v21 import read_plan
from release_policy import verify_release

for name in ("20261202_01_rag_v22.sql", "20261203_01_rag_v23.sql", "20261204_01_rag_v23.sql"):
    candidate = read_plan({name: b"SELECT 1;\n"})
    try:
        verify_release(candidate)
    except ValueError as error:
        assert "Release held" in str(error)
    else:
        raise AssertionError(f"Incompatible migration accepted for release: {name}")
PY

cleanup() {
    status=$?
    if [[ $status != 0 ]]; then
        find "$state" -name deploy.log -exec grep -HE '^(ERROR|FATAL|DETAIL|HINT):' {} + 2>/dev/null || true
    fi
    docker rm -fv "$container" >/dev/null 2>&1 || true
    rm -rf -- "$work"
    exit "$status"
}
trap cleanup EXIT
bash infra/database/tests/start-fixture.sh "$container" --no-publish
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 "$@"; }
psql_fixture -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_auth LOGIN;
CREATE ROLE rag_db_migrator NOLOGIN NOINHERIT;
CREATE DATABASE rag_v21_teamdev TEMPLATE template0;
SQL
{
    cat db/init.sql infra/database/schema-v2.1-roles.sql
    printf '\n'
} | psql_fixture -d "$db"
psql_fixture -d "$db" <<'SQL'
GRANT USAGE, CREATE ON SCHEMA public TO rag_db_migrator;
ALTER TABLE public.document OWNER TO rag_db_migrator;
CREATE TABLE public.db_cicd_fixture (id integer PRIMARY KEY, payload text NOT NULL);
INSERT INTO public.db_cicd_fixture VALUES (1, 'pre-existing data');
ALTER TABLE public.db_cicd_fixture OWNER TO rag_db_migrator;
CREATE SCHEMA upmutok_auth;
CREATE TABLE upmutok_auth.db_cicd_identity (id integer PRIMARY KEY, handle text NOT NULL);
INSERT INTO upmutok_auth.db_cicd_identity VALUES (1, 'isolated-identity');
REVOKE ALL ON SCHEMA upmutok_auth FROM PUBLIC;
GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth;
GRANT SELECT ON upmutok_auth.db_cicd_identity TO rag_auth;
SQL
# The shared verifier also runs before the runner upgrades an old history table.
{
    printf '%s\n' 'BEGIN; CREATE SCHEMA db_release; CREATE TABLE db_release.migration_history (version text PRIMARY KEY);'
    cat infra/database/migration-verify.sql
    printf '\nROLLBACK;\n'
} | psql_fixture -d "$db"
apply() { python3 infra/database/migrate_v21.py --fixture "$plan" --state "$state" --container "$container"; }
v22=infra/database/migrations/v2.1/20261202_01_rag_v22.sql
if [[ -f "$v22" ]]; then
    psql_fixture -d "$db" <<'SQL'
ALTER TABLE public.user_account ADD COLUMN login_id varchar(64);
INSERT INTO public.user_account (user_id, login_id, email, name) VALUES
 ('00000000-0000-4000-8000-000000000021', NULL, 'first@example.invalid', 'first fixture'),
 ('00000000-0000-4000-8000-000000000022', 'second', 'second@example.invalid', 'second fixture');
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('doc_view', '{"fixture":"preserve"}');
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
VALUES ('fixture-doc', 'fixture', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash)
VALUES ('00000000-0000-4000-8000-000000000024', 'fixture-doc', 'v1', 'fixture content', 'fixture-version-hash');
SQL
    cp "$v22" "$plan/"
    if apply; then echo 'Missing DDL ownership was accepted'; exit 1; fi
    grep -El '^ERROR: +Migration role must own answer_feedback' "$state"/backup-*/deploy.log
    # Archive maintenance is held, so the migrator does not need to own the audit table.
    sed '/^ALTER TABLE public.auth_audit_log OWNER TO /d' infra/rehearsal/fixtures/prepare-rag-v22-owners.sql |
        psql_fixture -d "$db"
    if apply; then echo 'Missing login mapping was accepted'; exit 1; fi
    grep -El '^ERROR: +Existing accounts require an approved login_id mapping' "$state"/backup-*/deploy.log
    for blank in "E'\\t\\n'" "U&'\\00A0\\2003\\3000'" "'   '"; do
        psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=$blank WHERE name='first fixture'"
        if apply; then echo 'Whitespace-only LOCAL login was accepted'; exit 1; fi
        grep -El '^ERROR: +Existing accounts require an approved login_id mapping' "$state"/backup-*/deploy.log
    done
    psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=U&'\\0009SECOND\\00A0' WHERE name='first fixture'"
    if apply; then echo 'Normalized login collision was accepted'; exit 1; fi
    grep -El '^ERROR: +Existing login_id values collide' "$state"/backup-*/deploy.log
    psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=U&'\\000Afirst\\202F' WHERE name='first fixture'"
    if apply; then echo 'Noncanonical LOCAL login was accepted'; exit 1; fi
    grep -El '^ERROR: +Existing login_id values require a reviewed mapping' "$state"/backup-*/deploy.log
    psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id='local@example.invalid', status='active' WHERE name='first fixture'"
    if apply; then echo 'Email-shaped LOCAL login was accepted'; exit 1; fi
    grep -El '^ERROR: +Existing LOCAL login_id values are not accepted' "$state"/backup-*/deploy.log
    test "$(psql_fixture -d "$db" -c "SELECT to_regclass('db_release.migration_history') IS NULL AND to_regclass('public.pipeline_job') IS NULL")" = t
    psql_fixture -d "$db" <<'SQL'
UPDATE public.user_account SET login_id='first' WHERE login_id='local@example.invalid';
INSERT INTO public.user_account(user_id,login_id,email,name,auth_provider)
VALUES ('00000000-0000-4000-8000-000000000023','AD.User@Example.Invalid','ad@example.invalid','AD fixture','ad');
INSERT INTO public.document_ingest_queue(doc_lineage_key,source_type,object_uri,file_hash,process_status)
VALUES ('old-pending','official_policy','fixture','fixture','pending'),
       ('old-processing','official_policy','fixture','fixture','processing');
SQL
    if psql_fixture -d "$db" <infra/database/v23-cutover-readiness.sql; then
        echo 'Legacy queue cutover readiness accepted outstanding work'
        exit 1
    fi
    # Simulate the old consumer completing both jobs before cutover.
    psql_fixture -d "$db" -c "UPDATE public.document_ingest_queue SET process_status='processed' WHERE doc_lineage_key IN ('old-pending','old-processing')"
    psql_fixture -d "$db" <infra/database/v23-cutover-readiness.sql
fi
check_acl_rejection() {
    local grant_sql=$1 message=$2 output
    if output=$({ printf 'BEGIN;\n%s\n' "$grant_sql"; cat infra/database/migration-verify.sql; } |
                    psql_fixture -d "$db" 2>&1); then
        echo "Unsafe fixture ACL passed: $grant_sql"
        exit 1
    fi
    grep -F "$message" <<<"$output"
}
for migration in infra/database/migrations/v2.1/*.sql; do
    [[ -f "$migration" ]] || continue
    name=${migration##*/}
    cp "$migration" "$plan/"
    case "$name" in
        20261208_00_rag_v24.sql)
            if apply; then echo 'Missing v2.4 ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role rag_db_migrator must own public[.]law_chunk' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" <<'SQL'
ALTER TABLE public.law_chunk OWNER TO rag_db_migrator;
ALTER FUNCTION public.update_updated_at_column() OWNER TO rag_db_migrator;
ALTER FUNCTION public.tsv_to_text(tsvector) OWNER TO rag_db_migrator;
SQL
            ;;
        20261208_03_api_rate_limits.sql)
            psql_fixture -d "$db" <<'SQL'
CREATE SCHEMA api_rate AUTHORIZATION rag_db_migrator;
REVOKE ALL ON SCHEMA api_rate FROM PUBLIC;
GRANT USAGE ON SCHEMA api_rate TO rag_app, rag_pipeline, rag_batch;
SQL
            ;;
        20261209_01_review_task_update_grant.sql)
            if apply; then echo 'Missing review_task ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role rag_db_migrator must own public[.]review_task' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" -c 'ALTER TABLE public.review_task OWNER TO rag_db_migrator'
            ;;
        20261209_03_settings.sql)
            if apply; then echo 'Missing settings ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role rag_db_migrator must own public[.]department' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" -c 'ALTER TABLE public.department OWNER TO rag_db_migrator'
            ;;
    esac
    apply
    bash "infra/database/tests/contracts/${name:0:11}.sh" "$container" "$db"
    case "$name" in
        20261202_01_rag_v22.sql|20261203_01_rag_v23.sql)
            check_acl_rejection 'GRANT UPDATE (tsv) ON public.chunk TO rag_pipeline;' 'v2.2 schema or its privilege contract'
            ;;
        20261208_00_rag_v24.sql)
            check_acl_rejection 'GRANT UPDATE (content) ON public.chunk TO rag_app;' 'chunk or law_chunk privileges'
            check_acl_rejection 'GRANT UPDATE (tsv) ON public.chunk TO rag_pipeline WITH GRANT OPTION;' 'chunk or law_chunk privileges'
            check_acl_rejection 'GRANT UPDATE (content) ON public.chunk TO rag_pipeline;' 'chunk or law_chunk privileges'
            check_acl_rejection 'GRANT SELECT (content) ON public.chunk_history TO PUBLIC;' 'chunk_history grants'
            check_acl_rejection 'GRANT EXECUTE ON FUNCTION public.fn_purge_doc_chunks(varchar) TO rag_pipeline;' 'v2.2 schema or its privilege contract'
            check_acl_rejection 'GRANT EXECUTE ON FUNCTION public.tsv_to_text(tsvector) TO PUBLIC;' 'function EXECUTE grants'
            ;;
        20261208_01_ingest_reservation_recovery.sql)
            check_acl_rejection 'GRANT UPDATE ON public.pipeline_job TO rag_pipeline;' 'v2.4 pipeline_job ACLs'
            check_acl_rejection 'GRANT UPDATE (doc_lineage_key) ON public.pipeline_job TO rag_pipeline;' 'v2.4 pipeline_job ACLs'
            check_acl_rejection 'REVOKE INSERT ON public.pipeline_job FROM rag_pipeline;' 'v2.4 pipeline_job ACLs'
            check_acl_rejection 'REVOKE UPDATE (next_run_at) ON public.pipeline_job FROM rag_pipeline;' 'v2.4 pipeline_job ACLs'
            check_acl_rejection 'GRANT SELECT (reservation_bytes) ON public.pipeline_job TO rag_app;' 'v2.4 pipeline_job ACLs'
            check_acl_rejection 'GRANT INSERT (reservation_sha256) ON public.pipeline_job TO rag_app;' 'v2.4 pipeline_job ACLs'
            echo 'PASS: 20261208_01 staged pipeline_job ACL regression checks'
            ;;
        20261208_03_api_rate_limits.sql)
            check_acl_rejection 'GRANT UPDATE (settings) ON api_rate.policy TO rag_pipeline;' 'api_rate table or purge grants'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db"
            {
                printf '%s\n' 'BEGIN;' "SET LOCAL upmutok.pipeline_guard_proposal = 'off';"
                cat infra/database/tests/contracts/pipeline-intake-audit.sql
                printf '%s\n' 'ROLLBACK;' 'BEGIN;'
                cat infra/database/proposals/v2.4/pipeline-intake-audit.sql
                printf '%s\n' "SET LOCAL upmutok.pipeline_guard_proposal = 'on';"
                cat infra/database/tests/contracts/pipeline-intake-audit.sql
                printf '%s\n' 'ROLLBACK;'
            } | psql_fixture -d "$db"
            echo 'PASS: pipeline audit and reconcile proposal preserves denied actions and mismatched reservations'
            ;;
        20261209_01_review_task_update_grant.sql)
            check_acl_rejection 'GRANT UPDATE (reason) ON public.review_task TO rag_app;' 'review_task UPDATE grants'
            ;;
        20261210_01_document_workflow_review.sql)
            check_acl_rejection 'GRANT UPDATE (reservation_requires_review) ON public.pipeline_job TO rag_pipeline WITH GRANT OPTION;' 'pipeline_job ACLs'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" followups
            if [[ -n ${APP_REHEARSAL_V24_IMAGE:-} || -n ${PIPE_REHEARSAL_V24_IMAGE:-} ]]; then
                bash infra/database/tests/verify-v24-container-contracts.sh "$container" "$db"
            fi
            ;;
    esac
done
applied_before=$(psql_fixture -d "$db" -c "SELECT to_regclass('db_release.migration_history') IS NOT NULL")
base_count=0
if [[ $applied_before == t ]]; then
    base_count=$(psql_fixture -d "$db" -c 'SELECT count(*) FROM db_release.migration_history')
fi
cat >"$plan/99991230_01_add_fixture_note.sql" <<'SQL'
ALTER TABLE public.db_cicd_fixture ADD COLUMN note text;
DO $verify$
BEGIN
    IF NOT EXISTS (SELECT FROM public.db_cicd_fixture WHERE id=1 AND payload='pre-existing data')
       OR current_user <> 'rag_db_migrator' THEN
        RAISE EXCEPTION 'Unexpected fixture, data or migration identity';
    END IF;
END;
$verify$;
SQL
cat >"$plan/99991230_02_add_fixture_index.sql" <<'SQL'
CREATE INDEX db_cicd_fixture_note_idx ON public.db_cicd_fixture(note);
SQL
apply
apply
test "$(psql_fixture -d "$db" -c 'SELECT count(*) FROM db_release.migration_history')" = "$((base_count + 2))"
test "$(psql_fixture -d "$db" -c "SELECT count(*) FROM db_release.migration_history WHERE duration_ms >= 0 AND result='success'")" = "$((base_count + 2))"
test "$(psql_fixture -d "$db" -c 'SELECT handle FROM upmutok_auth.db_cicd_identity')" = isolated-identity
test "$(psql_fixture -d "$db" -c "SELECT to_regclass('public.db_cicd_fixture_note_idx') IS NOT NULL")" = t
test "$(psql_fixture -d "$db" -c 'SELECT payload FROM public.db_cicd_fixture WHERE note IS NULL')" = 'pre-existing data'
for backup in "$state"/backup-*; do
    (cd "$backup" && sha256sum -c before.dump.sha256)
done
(
    flock -x 9
    if apply; then echo 'An overlapping deploy was accepted'; exit 1; fi
) 9>"$state/deploy.lock"
printf '\n-- edited\n' >>"$plan/99991230_01_add_fixture_note.sql"
if apply; then echo 'Edited historical migration was accepted'; exit 1; fi
sed -i '$d' "$plan/99991230_01_add_fixture_note.sql"
sed -i '$d' "$plan/99991230_01_add_fixture_note.sql"
cat >"$plan/99991231_01_mutates_existing_data.sql" <<'SQL'
ALTER TABLE public.db_cicd_fixture ADD COLUMN must_roll_back integer;
UPDATE public.db_cicd_fixture SET payload='changed';
SQL
if apply; then echo 'Data-changing migration was accepted'; exit 1; fi
test ! -e "$state/recovery-required"
grep -Fl 'Migration modified or removed existing application data' "$state"/backup-*/deploy.log
test "$(psql_fixture -d "$db" -c 'SELECT payload FROM public.db_cicd_fixture')" = 'pre-existing data'
test "$(psql_fixture -d "$db" -c "SELECT count(*) FROM information_schema.columns WHERE table_name='db_cicd_fixture' AND column_name='must_roll_back'")" = 0
test "$(psql_fixture -d "$db" -c 'SELECT count(*) FROM db_release.migration_history')" = "$((base_count + 2))"
touch "$state/recovery-required"
if apply; then echo 'Recovery hold did not stop a retry'; exit 1; fi
test -z "$(docker ps -aq --filter name=db-cd-restore-)"
rm "$state/recovery-required" "$plan/99991231_01_mutates_existing_data.sql"
PYTHONPATH=infra/database python3 infra/database/tests/verify_deployment_safety.py "$container" "$state" "$plan"
