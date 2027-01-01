#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261229_01_offboarding_purge.sql"
undo_file="infra/database/proposals/v2.4/offboarding-purge.rollback.sql"
catalog="
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname LIKE 'chk\_%offboarding\_purge%' ORDER BY conname;
SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_check_setting_offboarding_purge', 'fn_redact_offboarded_section', 'v21_guard_audit_action') ORDER BY proname;
SELECT relowner, relacl FROM pg_class WHERE oid = 'public.offboarding_purge'::regclass;
SELECT attname, format_type(atttypid, atttypmod), attnotnull, attacl FROM pg_attribute WHERE attrelid = 'public.offboarding_purge'::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum;"

# 1. Who may do what: rag_pipeline alone uses the table and never deletes, reads the three columns of an account and never the password,
#    and changes no column of the intake ledger but the one of 20261227_11.
test "$(psql_fixture -c "SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_batch', 'rag_pipeline']) AS r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p WHERE has_table_privilege(r, 'public.offboarding_purge', p)")" = rag_pipeline:INSERT,rag_pipeline:SELECT,rag_pipeline:UPDATE
test "$(psql_fixture -c "SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_pipeline', attrelid, attnum, 'SELECT')")" = dept_code,email,employee_no,extra_depts,login_id,role,status,user_id
test "$(psql_fixture -c "SELECT string_agg(attname, ',') FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_pipeline', attrelid, attnum, 'UPDATE')")" = original_gone_at
test "$(psql_fixture -c "SELECT format_type(atttypid, atttypmod) || attnotnull || has_column_privilege('rag_pipeline', attrelid, attnum, 'SELECT') || has_column_privilege('rag_app', attrelid, attnum, 'SELECT') FROM pg_attribute WHERE attrelid = 'public.offboarding_purge'::regclass AND attname = 'removed_originals'")" = 'uuid[]truetruefalse'
test "$(psql_fixture -c "SELECT prosecdef AND proowner = 'rag_db_migrator'::regrole AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE') FROM pg_proc WHERE proname = 'fn_redact_offboarded_section'")" = t

# 2. The setting: the default and company values pass, every wrong value is a check violation. The heading path changes only in a version
#    that is already marked removed.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_change jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value)
        VALUES ('offboarding_purge', '{"enabled": true, "reasons": ["access_end_date_expired"], "wait_days": 30, "min_digits": 8, "max_documents": 20}'::jsonb || p_change)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261229_01 % : expected [%], got [%]', p_change, p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES ('{}'::jsonb), ('{"enabled": false}'), ('{"wait_days": 0}'), ('{"wait_days": 365}'), ('{"min_digits": 7}'), ('{"min_digits": 20}'), ('{"max_documents": 1}'), ('{"max_documents": 100000}'), ('{"reasons": ["access_end_date_expired", "left"]}')) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES ('{"typo": 1}'::jsonb), ('{"enabled": "true"}'), ('{"wait_days": 366}'), ('{"wait_days": -1}'), ('{"wait_days": "30"}'),
    ('{"wait_days": 1.5}'), ('{"min_digits": 6}'), ('{"min_digits": 21}'), ('{"min_digits": null}'), ('{"max_documents": 0}'), ('{"max_documents": 100001}'), ('{"max_documents": "20"}'), ('{"reasons": []}'), ('{"reasons": "left"}'), ('{"reasons": ["a", "a"]}'), ('{"reasons": [" a"]}'), ('{"reasons": [""]}'), ('{"reasons": [1]}'), ('{"reasons": null}')) AS bad(v);
RESET ROLE;
-- The audit guard: rag_pipeline writes offboarding_purge only with an actor and a target and original_mark only with an actor, rag_app neither; the rest is as before.
CREATE FUNCTION pg_temp.audited(p_role text, p_action text, p_actor boolean, p_target boolean, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_user uuid := (SELECT user_id FROM public.user_account LIMIT 1);
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE format('SET LOCAL ROLE %I', p_role);
        INSERT INTO public.auth_audit_log (action, actor_user_id, target_user_id, detail_json)
        VALUES (p_action, CASE WHEN p_actor THEN v_user END, CASE WHEN p_target THEN v_user END, '{}');
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261229_01 % % : expected [%], got [%]', p_role, p_action, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.audited(role, action, actor, target, want) FROM (VALUES
    ('rag_pipeline', 'offboarding_purge', true, true, ''), ('rag_pipeline', 'offboarding_purge', false, true, '42501'), ('rag_pipeline', 'offboarding_purge', true, false, '42501'),
    ('rag_pipeline', 'original_mark', true, false, ''), ('rag_pipeline', 'original_mark', false, false, '42501'), ('rag_app', 'original_mark', true, false, '42501'),
    ('rag_app', 'offboarding_purge', true, true, '42501'), ('rag_pipeline', 'doc_expire', false, false, ''), ('rag_pipeline', 'doc_expire', true, false, '42501'),
    ('rag_pipeline', 'doc_upload', true, false, ''), ('rag_pipeline', 'doc_view', true, false, '42501'), ('rag_app', 'policy_update', true, false, ''), ('rag_app', 'builder_publish', true, false, '42501')
) AS c(role, action, actor, target, want);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash) VALUES
    ('00000000-0000-4000-8000-0000000002a1', 'fixture-doc', 'v91', 'x', 'x'), ('00000000-0000-4000-8000-0000000002a2', 'fixture-doc', 'v92', 'x', 'x');
UPDATE public.document_version SET pii_purged_at = now() WHERE doc_version = 'v92';
INSERT INTO public.chunk_history (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
SELECT v.doc_id || '::' || v.doc_version, v.doc_id, v.version_id, 1, 'old', 'x', ''::tsvector, array_fill(0.1::real, ARRAY[1024])::halfvec
FROM public.document_version v WHERE v.doc_version IN ('v91', 'v92');
SET LOCAL ROLE rag_pipeline;
DO $section$
BEGIN
    IF public.fn_redact_offboarded_section('fixture-doc::v91', 'new') OR NOT public.fn_redact_offboarded_section('fixture-doc::v92', 'new') THEN
        RAISE EXCEPTION 'contract 20261229_01: the answer about a changed heading path is wrong';
    END IF;
    IF (SELECT string_agg(section_path, ',' ORDER BY chunk_id) FROM public.chunk_history WHERE chunk_id LIKE 'fixture-doc::v9_') <> 'old,new' THEN
        RAISE EXCEPTION 'contract 20261229_01: the heading path of the wrong version changed';
    END IF;
END;
$section$;
ROLLBACK;
SQL

# 3. The migration stops when the account columns are not readable, the password is, or the column of 20261227_11 is missing.
for wrong in 'ALTER TABLE public.document_intake DROP COLUMN original_gone_at|requires document_intake.original_gone_at' 'REVOKE SELECT (email) ON public.user_account FROM rag_pipeline|rag_pipeline must read login_id' 'GRANT SELECT (password_hash) ON public.user_account TO rag_pipeline|rag_pipeline must not read'; do
    if output=$({ printf 'BEGIN;\n%s;\nSET LOCAL ROLE rag_db_migrator;\n' "${wrong%%|*}"; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
        echo "contract 20261229_01: accepted after: ${wrong%%|*}"
        exit 1
    fi
    grep -F "${wrong##*|}" <<<"$output"
done

# 4. A role that does not own the tables is refused, and a stored wrong value stops the migration without being printed.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261229_01: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_offboarding_purge;' \
        "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('offboarding_purge', '\"marker_value_7c1d\"');" 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261229_01: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: offboarding_purge.' <<<"$output"
if grep -F marker_value_7c1d <<<"$output"; then
    echo 'contract 20261229_01: the migration error printed the stored value'
    exit 1
fi

# 5. Applied twice, and after the undo, everything is as before. The undo keeps the table.
before=$(psql_fixture -c "$catalog")
after=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file" "$undo_file" "$mig_file"
    printf 'RESET search_path;\n%s\nROLLBACK;\n' "$catalog"
} | psql_fixture)
test "$after" = "$before"

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261229_01 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261229_01 offboarding_purge setting check, record table for rag_pipeline only, the ledger as before, heading path of removed versions, audit of a picked account and of a marked original, account columns without the password, undo and apply again\n'
