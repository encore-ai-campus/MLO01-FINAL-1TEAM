#!/usr/bin/env bash
set -euo pipefail

unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH

report() {
    printf -- '- DB rehearsal %s, %ss, exit %s\n' "$1" "$SECONDS" "$2"
    if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
        printf -- '- DB rehearsal %s, %ss, exit %s\n' "$1" "$SECONDS" "$2" >>"$GITHUB_STEP_SUMMARY"
    fi
}

# Workers are fresh shells so handling their exit codes cannot disable errexit
# inside a test. Both suites must finish even if one of them fails.
case "$*" in
    ''|--serial)
        # The rejection suite depends on this immutable, already merged SQL.
        test -s infra/database/migrations/v2.1/20261202_01_rag_v22.sql
        image=$(awk '$1 == "image:" {print $2}' infra/database/compose.yml)
        [[ $image =~ @sha256:[0-9a-f]{64}$ ]]
        docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
        report image 0
        status=0
        trap 'for pid in $(jobs -pr); do kill "$pid" 2>/dev/null || true; done; wait; exit 143' TERM INT
        bash "$0" --worker rejections &
        rejects=$!
        if [[ ${1:-} == --serial ]]; then
            wait "$rejects" || status=$?
        fi
        bash "$0" --worker upgrade &
        upgrade=$!
        if [[ ${1:-} != --serial ]]; then
            wait "$rejects" || status=$?
        fi
        wait "$upgrade" || status=$?
        # Both suites can have an active restore container until the join.
        leaked=$(docker ps -aq --filter name=db-cd-restore-)
        if [[ -n $leaked ]]; then
            echo '::error::Isolated restore containers were left behind.'
            status=1
        fi
        report total "$status"
        exit "$status"
        ;;
    '--worker rejections'|'--worker upgrade') [[ $# == 2 ]]; suite=$2 ;;
    *) echo "Usage: $0 [--serial]" >&2; exit 2 ;;
esac

# The legacy migration is part of db/init.sql and is never replayed as v2.1.
legacy=infra/database/migrations/20261126_01_review_reason.sql
if [[ "$(git hash-object "$legacy")" != c9894f252c58ef3e64e21efc1367e5f9007d7c85 ]]; then
    echo '::error::The archived v1.12 migration is immutable; add a new migration.'
    exit 1
fi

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

work=$(mktemp -d)
plan="$work/plan"
state="$work/state"
mkdir "$plan"
db=rag_v21_teamdev
container="db-cd-fixture-$suite-$$-$RANDOM"
cleanup() {
    status=$?
    if [[ $status != 0 ]]; then
        find "$state" -name deploy.log -exec grep -HE '^(ERROR|FATAL|DETAIL|HINT):' {} + 2>/dev/null || true
    fi
    # Aggregate only the fixture's existing counters, never SQL or log content.
    if [[ $status == 0 && $suite == upgrade ]]; then
        awk '
          /^DB_TIMING stage=(backup|restore_ready|restore_verify|rehearse_sql|apply_sql|post_commit) elapsed_ms=[0-9]+ result=(ok|failed)$/ {
              n[$2]++; total[$2] += substr($3, 12)
          }
          END { for (k in n) printf "Fixture %s calls=%d total_ms=%d\n", k, n[k], total[k] }
        ' "$state"/backup-*/deploy.log || echo "::warning::No fixture timings available"
    fi
    docker rm -fv "$container" >/dev/null || status=1
    rm -rf -- "$work"
    report "$suite" "$status"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 143' TERM INT

# Several inputs reject with the same message. Only this invocation's new
# backup may prove the rejection, never an earlier successful assertion.
reject() {
    local pattern=$1 log
    local -A previous=()
    local -a fresh=()
    for log in "$state"/backup-*/deploy.log; do previous["$log"]=1; done
    if apply; then echo "Expected rejection matching $pattern" >&2; exit 1; fi
    test ! -e "$state/recovery-required"
    for log in "$state"/backup-*/deploy.log; do
        if [[ -f $log && ! ${previous[$log]+known} ]]; then fresh+=("$log"); fi
    done
    test "${#fresh[@]}" = 1
    grep -El "$pattern" "${fresh[0]}"
}

check_backups() {
    for backup in "$state"/backup-*; do
        (cd "$backup" && sha256sum -c before.dump.sha256)
    done
}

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
    if [[ $suite == rejections ]]; then
        reject '^ERROR: +Migration role must own answer_feedback'
    fi
    # Archive maintenance is held, so the migrator does not need to own the audit table.
    sed '/^ALTER TABLE public.auth_audit_log OWNER TO /d' infra/rehearsal/fixtures/prepare-rag-v22-owners.sql |
        psql_fixture -d "$db"
    if [[ $suite == rejections ]]; then
        reject '^ERROR: +Existing accounts require an approved login_id mapping'
        for blank in "E'\\t\\n'" "U&'\\00A0\\2003\\3000'" "'   '"; do
            psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=$blank WHERE name='first fixture'"
            reject '^ERROR: +Existing accounts require an approved login_id mapping'
        done
        psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=U&'\\0009SECOND\\00A0' WHERE name='first fixture'"
        reject '^ERROR: +Existing login_id values collide'
        psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id=U&'\\000Afirst\\202F' WHERE name='first fixture'"
        reject '^ERROR: +Existing login_id values require a reviewed mapping'
        psql_fixture -d "$db" -c "UPDATE public.user_account SET login_id='local@example.invalid', status='active' WHERE name='first fixture'"
        reject '^ERROR: +Existing LOCAL login_id values are not accepted'
    fi
    test "$(psql_fixture -d "$db" -c "SELECT to_regclass('db_release.migration_history') IS NULL AND to_regclass('public.pipeline_job') IS NULL")" = t
    if [[ $suite == rejections ]]; then
        check_backups
        exit 0
    fi
    psql_fixture -d "$db" <<'SQL'
UPDATE public.user_account SET login_id='first', status='active' WHERE name='first fixture';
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
admin_checked=false
reviewed_checked=false
end_date_checked=false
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
        20261208_04_pipeline_intake_audit.sql)
            pipeline_guard_catalog=$(bash infra/database/tests/contracts/20261208_04.sh "$container" "$db" --guard-catalog)
            ;;
        20261223_04_local_auth.sql)
            PYTHONPATH=infra/database python3 infra/database/tests/rehearse-local-auth.py "$container" "$db"
            ;;
        20261209_01_review_task_update_grant.sql)
            if apply; then echo 'Missing review_task ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role rag_db_migrator must own public[.]review_task' "$state"/backup-*/deploy.log
            PYTHONPATH=infra/database python3 infra/database/tests/rehearse-app-grants.py "$container" "$db"
            psql_fixture -d "$db" -c 'ALTER TABLE public.review_task OWNER TO rag_db_migrator'
            ;;
        20261209_03_settings.sql)
            PYTHONPATH=infra/database python3 infra/database/tests/rehearse-successors.py "$container" "$db" rag-v2.4.3
            if apply; then echo 'Missing settings ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role rag_db_migrator must own public[.]department' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" -c 'ALTER TABLE public.department OWNER TO rag_db_migrator'
            ;;
        20261220_02_audit_policy_ojt_actions.sql)
            PYTHONPATH=infra/database python3 infra/database/tests/rehearse-successors.py "$container" "$db" rag-v2.4.4
            ;;
        20261225_03_law_sync.sql)
            if apply; then echo 'Missing law_reference read privilege was accepted'; exit 1; fi
            grep -El '^ERROR: +Migration role must read public[.]law_reference' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" -c 'GRANT SELECT ON public.law_reference TO rag_db_migrator'
            ;;
        20261227_06_doc_align.sql)
            # A stored review list stops the deployment and stays as it was. After the row is deleted the deployment goes on.
            psql_fixture -d "$db" -c "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '{\"allowed\": [\"md\", \"pdf\"], \"review\": [\"pdf\"], \"max_pages\": 300, \"timeout_seconds\": 60}')"
            reject '^ERROR: +system_setting values fail the new checks for: upload_formats[.]'
            test "$(psql_fixture -d "$db" -c "SELECT setting_value ->> 'review' || version FROM public.system_setting WHERE setting_key = 'upload_formats'")" = '["pdf"]1'
            psql_fixture -d "$db" -c "DELETE FROM public.system_setting WHERE setting_key = 'upload_formats'"
            echo 'PASS: 20261227_06 stops on a stored review list and leaves it alone'
            ;;
        20261228_01_quarter_kst.sql)
            if apply; then echo 'Missing audit table ownership was accepted'; exit 1; fi
            grep -El '^ERROR: +Quarter bounds require the three partitioned tables' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" <<'SQL'
SELECT format('ALTER TABLE %s OWNER TO rag_db_migrator', c.oid::regclass) FROM pg_class c
WHERE c.oid = 'public.auth_audit_log'::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass) \gexec
SQL
            ;;
        20261229_01_offboarding_purge.sql)
            if apply; then echo 'Missing account read privilege was accepted'; exit 1; fi
            grep -El '^ERROR: +rag_pipeline must read login_id, email and employee_no' "$state"/backup-*/deploy.log
            psql_fixture -d "$db" -c 'GRANT SELECT (user_id, login_id, email, employee_no, status) ON public.user_account TO rag_pipeline'
            ;;
    esac
    apply
    if [[ ${FIRST_ADMIN_CI:-} == required && $name == 20261223_04_local_auth.sql ]]; then
        # Clone the exact 17-entry LOCAL prefix before any later migrations.
        bash infra/database/tests/rehearse-first-admin.sh "$container" "$work"
        admin_checked=true
    elif [[ ${FIRST_ADMIN_CI:-} == required && $name == 20261227_02_upload_review_permissions.sql ]]; then
        # The opt-in proposal must only run on a copy of the full 27-entry prefix.
        bash infra/database/tests/rehearse-first-admin.sh "$container" "$work" reviewed
        reviewed_checked=true
    elif [[ ${FIRST_ADMIN_CI:-} == required && $name == 20261231_02_account_end_date.sql ]]; then
        # Exercise current LOCAL auth expiration against the latest schema with access_end_date.
        bash infra/database/tests/rehearse-first-admin.sh "$container" "$work" end_date
        end_date_checked=true
    fi
    if [[ $name == 20261208_03_api_rate_limits.sql ]]; then
        PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db"
        {
            printf '%s\n' 'BEGIN;' "SET LOCAL upmutok.pipeline_guard_proposal = 'off';"
            cat infra/database/tests/contracts/pipeline-intake-audit.sql
            printf '%s\n' 'ROLLBACK;'
        } | psql_fixture -d "$db"
        echo 'PASS: base v2.4 guards keep the pre-correction audit and intake contract'
    fi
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
            ;;
        20261208_04_pipeline_intake_audit.sql)
            if [[ $pipeline_guard_catalog != "$(bash infra/database/tests/contracts/20261208_04.sh "$container" "$db" --guard-catalog)" ]]; then
                echo 'PIPE guard migration changed function identity, ownership, ACL or invoker behavior'
                exit 1
            fi
            echo 'PASS: 20261208_04 preserves both PIPE guard identities, owners and ACLs'
            ;;
        20261209_01_review_task_update_grant.sql)
            check_acl_rejection 'GRANT UPDATE (reason) ON public.review_task TO rag_app;' 'review_task UPDATE grants'
            ;;
        20261209_02_pipeline_job_result_select_grant.sql)
            PYTHONPATH=.:infra/database python3 infra/database/tests/rehearse-app-grants.py "$container" "$db" --receipts
            ;;
        20261209_03_settings.sql)
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" settings
            ;;
        20261210_01_document_workflow_review.sql)
            check_acl_rejection 'REVOKE UPDATE (reservation_requires_review) ON public.pipeline_job FROM rag_pipeline;' 'pipeline_job ACLs'
            check_acl_rejection 'GRANT UPDATE (reservation_requires_review) ON public.pipeline_job TO rag_pipeline WITH GRANT OPTION;' 'pipeline_job ACLs'
            check_acl_rejection 'GRANT SELECT (reservation_requires_review) ON public.pipeline_job TO rag_app;' 'pipeline_job ACLs'
            check_acl_rejection "DELETE FROM db_release.migration_history WHERE version = '20261210_01';" 'pipeline_job ACLs'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" document-review
            ;;
        20261220_01_ingest_accepted_scope.sql)
            check_acl_rejection 'ALTER TABLE public.pipeline_job DROP CONSTRAINT chk_pipeline_job_accepted_scope;' '20261220_01 intake scope'
            check_acl_rejection "DELETE FROM db_release.migration_history WHERE version='20261208_04';" 'missing a prerequisite'
            check_acl_rejection 'GRANT UPDATE (accepted_allowed_depts) ON public.pipeline_job TO rag_pipeline;' 'pipeline_job ACLs'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" ingest_accepted_scope
            ;;
        20261220_02_audit_policy_ojt_actions.sql)
            check_acl_rejection 'ALTER TABLE public.auth_audit_log DISABLE TRIGGER trg_v21_guard_audit_action;' '20261220_02 audit guard'
            check_acl_rejection 'ALTER FUNCTION public.v21_guard_audit_action() RESET search_path;' '20261220_02 audit guard'
            ;;
        20261221_01_rag_app_feedback_ontology_update.sql)
            check_acl_rejection 'GRANT UPDATE (is_active) ON public.ontology_concept TO rag_app;' '20261221_01 column grants'
            check_acl_rejection 'GRANT UPDATE (status) ON public.ontology_concept TO rag_app WITH GRANT OPTION;' '20261221_01 column grants'
            check_acl_rejection 'REVOKE UPDATE (review_status) ON public.answer_feedback FROM rag_app;' '20261221_01 column grants'
            ;;
        20261223_01_retention_policy.sql)
            check_acl_rejection 'GRANT EXECUTE ON FUNCTION public.fn_purge_pipeline_job_results() TO rag_app;' '20261223_01 retention function'
            ;;
        20261223_02_system_setting_checks.sql)
            check_acl_rejection 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_retention_policy;' '20261223_02 setting checks'
            check_acl_rejection 'GRANT EXECUTE ON FUNCTION public.fn_check_setting_admin_features(jsonb) TO rag_app WITH GRANT OPTION;' '20261223_02 setting checks'
            check_acl_rejection 'ALTER FUNCTION public.fn_check_setting_admin_features(jsonb) RENAME TO fn_check_setting_unknown;' '20261223_02 setting checks'
            check_acl_rejection 'GRANT EXECUTE ON FUNCTION public.fn_check_setting_admin_features(jsonb) TO PUBLIC;' '20261223_02 setting checks'
            ;;
        20261225_02_scheduled_jobs.sql)
            # The previous guard body, one column too many and a missing increment stop the release here as well.
            check_acl_rejection "SET ROLE rag_db_migrator; $(cat infra/database/migrations/v2.1/20261220_02_*.sql) RESET ROLE;" '20261225_02 audit guard'
            check_acl_rejection 'GRANT UPDATE (is_active) ON public.ontology_concept TO rag_app;' '20261221_01 column grants'
            check_acl_rejection "DELETE FROM db_release.migration_history WHERE version='20261225_01';" 'missing a prerequisite for 20261225_02'
            ;;
        20261226_01_upload_formats.sql)
            check_acl_rejection 'REVOKE UPDATE (reservation_source_format) ON public.pipeline_job FROM rag_pipeline;' 'pipeline_job ACLs'
            check_acl_rejection 'GRANT SELECT (reservation_source_format) ON public.pipeline_job TO rag_app;' 'pipeline_job ACLs'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" upload-formats
            ;;
        20261227_06_doc_align.sql)
            check_acl_rejection 'ALTER TABLE public.pipeline_job DROP CONSTRAINT chk_pipeline_job_accepted_basis;' '20261227_06 intake basis'
            check_acl_rejection 'GRANT UPDATE (accepted_role) ON public.pipeline_job TO rag_pipeline;' 'pipeline_job ACLs'
            PYTHONPATH=infra/database:apps python3 infra/database/tests/verify-v24-image-contracts.py "$container" "$db" ingest_accepted_basis
            ;;
    esac
done
if [[ ${FIRST_ADMIN_CI:-} == required && ( $admin_checked != true || $reviewed_checked != true || $end_date_checked != true ) ]]; then
    echo '::error::The first administrator exercise was selected but did not run'
    exit 1
fi
if [[ -n ${APP_REHEARSAL_V24_IMAGE:-} || -n ${PIPE_REHEARSAL_V24_IMAGE:-} ]]; then
    # Only APP CI overlaps image preparation with this disposable migration.
    # Do not inspect stale/missing tags if the independent checks failed.
    if [[ -n ${APP_CI_IMAGE_GATE:-} ]]; then
        deadline=$((SECONDS + 600))
        until [[ -s $APP_CI_IMAGE_GATE ]]; do
            (( SECONDS < deadline )) || { echo '::error::Image preparation timed out'; exit 1; }
            sleep 1
        done
        [[ $(<"$APP_CI_IMAGE_GATE") == 0 ]] || { echo '::error::Image verification failed'; exit 1; }
    fi
    bash infra/database/tests/verify-v24-app-container.sh "$container" "$db" "$plan"
fi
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
check_backups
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
reject 'Migration modified or removed existing application data'
test "$(psql_fixture -d "$db" -c 'SELECT payload FROM public.db_cicd_fixture')" = 'pre-existing data'
test "$(psql_fixture -d "$db" -c "SELECT count(*) FROM information_schema.columns WHERE table_name='db_cicd_fixture' AND column_name='must_roll_back'")" = 0
test "$(psql_fixture -d "$db" -c 'SELECT count(*) FROM db_release.migration_history')" = "$((base_count + 2))"
touch "$state/recovery-required"
if apply; then echo 'Recovery hold did not stop a retry'; exit 1; fi
rm "$state/recovery-required" "$plan/99991231_01_mutates_existing_data.sql"
PYTHONPATH=infra/database python3 infra/database/tests/verify_deployment_safety.py "$container" "$state" "$plan"
