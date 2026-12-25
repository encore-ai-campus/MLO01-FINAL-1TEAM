#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261225_02_scheduled_jobs.sql"
prepare_file="infra/database/releases/rag-v2.4.8.prepare.sql"
# SHA-256 of the v21_guard_audit_action() body in $mig_file; apps/rag_shared/db_contract_v24.py accepts it.
new_digest=1c67be48753ace9cb6fbe14cd955da9df164e829d8792795665e3665272e82b5

catalog() {
    psql_fixture -c "SELECT p.oid, p.proowner, p.proacl, p.prosecdef, encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex'),
            (SELECT a.attacl FROM pg_attribute a WHERE a.attrelid = 'public.document'::regclass AND a.attname = 'replaced_by_doc_id')
        FROM pg_catalog.pg_proc p WHERE p.oid = 'public.v21_guard_audit_action()'::regprocedure"
}

# 1. Same owner, invoker rights and trigger; the audit guard body is the reviewed one.
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = 'rag_db_migrator'::regrole AND NOT prosecdef AND encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') = '$new_digest'")" = 1
test "$(psql_fixture -c "SELECT count(*) FROM pg_catalog.pg_trigger WHERE tgrelid = 'public.auth_audit_log'::regclass AND tgname = 'trg_v21_guard_audit_action' AND tgenabled IN ('O', 'A') AND tgfoid = 'public.v21_guard_audit_action()'::regprocedure")" = 1
test "$(psql_fixture -c "SELECT has_column_privilege('rag_pipeline', 'public.document', 'replaced_by_doc_id', 'UPDATE') AND NOT has_column_privilege('rag_pipeline', 'public.document', 'replaced_by_doc_id', 'UPDATE WITH GRANT OPTION') AND NOT has_column_privilege('rag_pipeline', 'public.document', 'dept_owner', 'UPDATE') AND NOT has_column_privilege('rag_batch', 'public.document', 'replaced_by_doc_id', 'UPDATE')")" = t

# 2. Behavioral checks inside a rolled-back transaction: doc_expire without a person only, builder_publish with one.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.user_account (user_id, login_id, name) VALUES ('00000000-0000-4000-8000-0000000e0201', 'jobs-contract', 'jobs fixture');
SET LOCAL ROLE rag_pipeline;
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('doc_expire', '{"trigger": "scheduled_expire"}');
INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES
    ('builder_publish', '00000000-0000-4000-8000-0000000e0201', '{}'), ('doc_upload', '00000000-0000-4000-8000-0000000e0201', '{}');
DO $pipe_check$
DECLARE
    v_action text;
BEGIN
    BEGIN
        INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_expire', '00000000-0000-4000-8000-0000000e0201', '{}');
        RAISE EXCEPTION 'rag_pipeline wrote doc_expire for a person';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    FOREACH v_action IN ARRAY ARRAY['doc_verify', 'doc_extend', 'policy_update', 'approve'] LOOP
        BEGIN
            INSERT INTO public.auth_audit_log (action, detail_json) VALUES (v_action, '{}');
            RAISE EXCEPTION 'rag_pipeline wrote %', v_action;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
    END LOOP;
END;
$pipe_check$;
RESET ROLE;
SET LOCAL ROLE rag_app;
INSERT INTO public.auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_expire', '00000000-0000-4000-8000-0000000e0201', '{}');
ROLLBACK;
SQL

# 3. Audit table owner: with an administrator-owned audit table a removed partition cannot come back; after the release
#    prepare file it does, for both tables. The prepare file stops on another owner and outside the release runner.
audit_owner_sql="SELECT format('ALTER TABLE %s OWNER TO postgres', c.oid::regclass) FROM pg_class c WHERE c.oid = 'public.auth_audit_log'::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass) \\gexec"
fingerprint="CREATE FUNCTION pg_temp.fingerprint(layout jsonb) RETURNS jsonb LANGUAGE sql AS 'SELECT layout';"
drop_last_partition() {
    cat <<'SQL'
SELECT format('DROP TABLE IF EXISTS public.%s_%s', parent, to_char(date_trunc('quarter', NOW(), 'UTC') AT TIME ZONE 'UTC' + interval '6 months', 'YYYY"_q"Q'))
FROM unnest(ARRAY['auth_audit_log', 'answer_feedback']) AS parent \gexec
SQL
}
must_stop() {
    local pattern=$1 output
    if output=$(psql_fixture 2>&1); then
        echo "contract 20261225_02: expected a stop matching: $pattern"
        exit 1
    fi
    grep -F "$pattern" <<<"$output"
}
{ echo 'BEGIN;'; echo "$audit_owner_sql"; drop_last_partition; echo 'SET LOCAL ROLE rag_batch; SELECT public.fn_ensure_next_quarter_partitions();'; } |
    must_stop 'must be owner of table auth_audit_log'
{ echo 'BEGIN;'; cat "$prepare_file"; } | must_stop 'Unexpected DB01 scheduled jobs target or audit table owner'
{ echo 'BEGIN;'; echo "$fingerprint"; echo 'ALTER TABLE public.auth_audit_log_default OWNER TO rag_admin;'; cat "$prepare_file"; } |
    must_stop 'Unexpected DB01 scheduled jobs target or audit table owner'
{
    echo 'BEGIN;'
    echo "$audit_owner_sql"
    echo "$fingerprint"
    cat "$prepare_file" "$prepare_file"
    drop_last_partition
    cat <<'SQL'
SET LOCAL ROLE rag_batch;
DO $created$
BEGIN
    IF cardinality(public.fn_ensure_next_quarter_partitions()) < 2 OR cardinality(public.fn_ensure_next_quarter_partitions()) <> 0 THEN
        RAISE EXCEPTION 'The removed quarter was not created exactly once for both tables';
    END IF;
END;
$created$;
RESET ROLE;
DO $owners$
BEGIN
    IF EXISTS (SELECT FROM pg_class c WHERE c.relowner <> 'rag_db_migrator'::regrole
               AND (c.oid = 'public.auth_audit_log'::regclass
                    OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'public.auth_audit_log'::regclass)))
       OR NOT has_table_privilege('rag_batch', 'public.auth_audit_log', 'SELECT')
       OR has_table_privilege('rag_app', 'public.auth_audit_log', 'UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('rag_pipeline', 'public.auth_audit_log', 'UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('rag_batch', 'public.auth_audit_log', 'INSERT,UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'Unexpected audit table owner or service privileges after the prepare file';
    END IF;
END;
$owners$;
SET LOCAL ROLE rag_app;
INSERT INTO public.auth_audit_log (action, detail_json) VALUES ('login', '{}');
ROLLBACK;
SQL
} | psql_fixture

# 4. Second execution idempotency as rag_db_migrator under restricted search_path keeps identity, owner and ACLs.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261225_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261225_02 rag_pipeline writes doc_expire without a person and builder_publish, audit partitions need the prepared owner, idempotent\n'
