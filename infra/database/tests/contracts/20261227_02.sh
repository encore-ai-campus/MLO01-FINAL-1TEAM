#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261227_02_upload_review_permissions.sql"
rollback_file="infra/database/proposals/v2.4/upload-formats-review.rollback.sql"
ours="'fn_setting_is_who', 'fn_setting_is_rule', 'fn_check_setting_document_permissions', 'fn_check_setting_upload_review_permissions'"
catalog() {
    psql_fixture -c "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname"
    psql_fixture -c "SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) ORDER BY proname"
}

# 1. One validated CHECK next to the seventeen earlier ones; the four functions belong to the migration role and only rag_app may run them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 18
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($ours) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 4

# 2. Behavior as rag_app inside a rolled-back transaction: the application default and company values pass, every wrong value is a
#    check violation (never a cast error). The replaced check of document_permissions still accepts and refuses.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_key text, p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES (p_key, p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261227_02 %=% : expected [%], got [%]', p_key, p_value, p_want, v_got;
    END IF;
END;
$f$;
-- One rule and one ban with every item, and a whole value around them.
CREATE FUNCTION pg_temp.rule(p_rule jsonb DEFAULT '{}', p_who jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"actions": ["upload_new", "approve"], "scope": "all", "doc_types": ["ojt_guide"], "security_levels": ["C", "D"]}'::jsonb
           || jsonb_build_object('who', '{"roles": ["EMPLOYEE"], "depts": ["HR"], "users": ["*"]}'::jsonb || p_who) || p_rule
$f$;
CREATE FUNCTION pg_temp.ban(p_ban jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"who": {"roles": ["EMPLOYEE"], "depts": ["*"]}, "actions": ["approve", "reject"], "when": "uploaded_by_me"}'::jsonb || p_ban
$f$;
CREATE FUNCTION pg_temp.whole(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT jsonb_build_object('rules', jsonb_build_array(pg_temp.rule()), 'deny', jsonb_build_array(pg_temp.ban()), 'block_overwrite_pending_review', true) || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect('upload_review_permissions', v, '') FROM (VALUES
    ('{"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["upload_new", "upload_version", "change_doc_type", "approve", "reject"]},
                 {"who": {"roles": ["ADMIN"]}, "scope": "all", "formats": ["md"], "actions": ["upload_new", "upload_version", "publish_new", "publish_version"]},
                 {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["upload_new", "upload_version", "approve", "reject"]},
                 {"who": {"roles": ["EMPLOYEE", "NEW_HIRE"]}, "scope": "own_dept", "doc_types": ["ojt_guide", "standard_template", "benchmark_reference"], "security_levels": ["B", "C"], "actions": ["upload_new", "upload_version"]}],
       "deny": [{"who": {"roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "actions": ["approve"], "when": "uploaded_by_me"}],
       "block_overwrite_pending_review": true}'::jsonb),
    (pg_temp.whole()), (pg_temp.whole('{"rules": [], "deny": [], "block_overwrite_pending_review": false}')),
    (pg_temp.whole(jsonb_build_object('rules', jsonb_build_array(pg_temp.rule('{"actions": ["publish_version", "upload_version"], "scope": ["FIN", "LGL"], "formats": ["pdf", "md", "hwpx", "docx"]}', '{"users": ["00000000-0000-4000-8000-0000000000aa"]}'))))),
    (pg_temp.whole(jsonb_build_object('rules', jsonb_build_array(pg_temp.rule('{"actions": ["upload_new"], "formats": ["docx"]}')))))) AS ok(v);
SELECT pg_temp.expect('upload_review_permissions', pg_temp.whole(jsonb_build_object('rules', jsonb_build_array(pg_temp.rule(), bad.v))), '23514') FROM (VALUES  -- the second rule is wrong
    -- formats: required where a rule publishes, refused where it approves or rejects, and a non-empty list of distinct known names.
    (pg_temp.rule('{"actions": ["upload_new", "publish_new"]}')), (pg_temp.rule('{"actions": ["upload_version", "publish_version"]}')),
    (pg_temp.rule('{"formats": ["md"]}')), (pg_temp.rule('{"actions": ["reject"], "formats": ["md"]}')),
    (pg_temp.rule('{"actions": ["upload_new", "publish_new", "approve"], "formats": ["md"]}')), (pg_temp.rule('{"actions": ["upload_new"], "formats": []}')),
    (pg_temp.rule('{"actions": ["upload_new"], "formats": ["md", "md"]}')), (pg_temp.rule('{"actions": ["upload_new"], "formats": ["hwp"]}')),
    (pg_temp.rule('{"actions": ["upload_new"], "formats": "md"}')), (pg_temp.rule('{"actions": ["upload_new"], "formats": null}')), ('"formats"'), ('["formats"]'), ('7'),
    (pg_temp.rule('{"actions": ["publish_new"], "formats": ["md"]}')), (pg_temp.rule('{"actions": ["publish_new", "upload_version"], "formats": ["md"]}')), (pg_temp.rule('{"actions": ["publish_version", "upload_new"], "formats": ["md"]}')),
    (pg_temp.rule('{"actions": ["change_doc_type", "upload_new"]}')), (pg_temp.rule('{"actions": ["upload_new", "upload_version", "publish_new", "browse"], "formats": ["md"]}')),
    (pg_temp.rule('{"actions": []}')), (pg_temp.rule('{"actions": ["approve", "approve"]}')), (pg_temp.rule() - 'who'), (pg_temp.rule() - 'actions'), (pg_temp.rule() - 'scope'),
    (pg_temp.rule('{"note": "x"}')), ('null'::jsonb), (pg_temp.rule('{"who": {}}')), (pg_temp.rule('{}', '{"roles": []}')), (pg_temp.rule('{}', '{"depts": ["*", "HR"]}')),
    (pg_temp.rule('{}', '{"users": ["00000000-0000-4000-8000-0000000000AA"]}')), (pg_temp.rule('{"scope": ["own_dept"]}')), (pg_temp.rule('{"doc_types": []}')),
    (pg_temp.rule('{"security_levels": ["E"]}'))) AS bad(v);
SELECT pg_temp.expect('upload_review_permissions', pg_temp.whole(jsonb_build_object('deny', jsonb_build_array(pg_temp.ban(), bad.v))), '23514') FROM (VALUES
    (pg_temp.ban() - 'who'), (pg_temp.ban() - 'actions'), (pg_temp.ban() - 'when'), (pg_temp.ban('{"when": "always"}')), (pg_temp.ban('{"when": null}')), (pg_temp.ban('{"actions": ["upload_new"]}')),
    (pg_temp.ban('{"actions": []}')), (pg_temp.ban('{"who": {"roles": []}}')), (pg_temp.ban('{"scope": "all"}')), ('null'::jsonb)) AS bad(v);
SELECT pg_temp.expect('upload_review_permissions', v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), (pg_temp.whole() - 'rules'), (pg_temp.whole() - 'deny'), (pg_temp.whole() - 'block_overwrite_pending_review'), (pg_temp.whole('{"typo": 1}')),
    (pg_temp.whole('{"rules": {}}')), (pg_temp.whole('{"deny": null}')), (pg_temp.whole('{"block_overwrite_pending_review": "true"}'))) AS bad(v);
SELECT pg_temp.expect('document_permissions', jsonb_build_object('rules', v), want) FROM (VALUES
    (jsonb_build_array(pg_temp.rule('{"actions": ["browse", "extend"]}')), ''), ('[]'::jsonb, '23514'), (jsonb_build_array(pg_temp.rule()), '23514'),
    (jsonb_build_array(pg_temp.rule('{"actions": ["extend"], "formats": ["md"]}')), '23514'),  -- formats belongs to uploads only
    (jsonb_build_array(pg_temp.rule('{"actions": ["extend"]}'), pg_temp.rule('{"actions": ["extend"], "scope": []}')), '23514')) AS old(v, want);
SELECT pg_temp.expect('upload_formats', '{"allowed": ["md", "pdf"], "max_pages": 300, "timeout_seconds": 60}'::jsonb || change, want) FROM (VALUES
    ('{}'::jsonb, ''), ('{"allowed": ["md"]}', ''), ('{"review": []}', '23514'), ('{"review": ["pdf"]}', '23514'), ('{"allowed": ["pdf"]}', '23514'),
    ('{"allowed": ["md", "hwp"]}', '23514'), ('{"max_pages": 601}', '23514'), ('{"timeout_seconds": 4}', '23514')) AS formats(change, want);
ROLLBACK;
SQL

# 3. A role that does not own the table is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_02: a non-owner applied the migration'
    exit 1
fi
grep -F 'The upload and review check requires public.system_setting to be owned by the migration role' <<<"$output"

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
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_upload_review_permissions;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_review_permissions', '\"marker_value_7c1d\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261227_02: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: upload_review_permissions.' <<<"$output"
if grep -F marker_value_7c1d <<<"$output"; then
    echo 'contract 20261227_02: the migration error printed the stored value'
    exit 1
fi

# 6. upload_formats as the release before stored it, with the review list: the migration stops, names the key and leaves the row and
#    the old check as they were. After the row is deleted it applies. The undo then gives a row of the new shape the review list the
#    older release needs, every accepted format but md, under the old check, and leaves a row that already has one alone.
review_row='{"allowed": ["md", "pdf", "docx"], "review": ["pdf"], "max_pages": 7, "timeout_seconds": 60}'
undo() { sed -e '/^BEGIN;$/d' -e '/^COMMIT;$/d' "$rollback_file"; }  # its statements inside the transaction of this test
test "$(grep -cxE 'BEGIN;|COMMIT;' "$rollback_file")" = 2
as_before() {  # the state of 20261226_01, reached with the undo
    undo
    printf "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '%s') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;\n" "$review_row"
}
stored="SELECT setting_value::text FROM public.system_setting WHERE setting_key = 'upload_formats';"
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'; as_before; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261227_02: a stored review list did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: upload_formats.' <<<"$output"
output=$({
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'
    as_before
    printf 'SAVEPOINT deploy;\n\\set ON_ERROR_STOP off\n'
    cat "$mig_file"
    printf '\nROLLBACK TO deploy;\n\\set ON_ERROR_STOP on\n%s\n' "$stored"
    printf "DELETE FROM public.system_setting WHERE setting_key = 'upload_formats';\n"
    cat "$mig_file" "$mig_file"
    printf "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '%s'::jsonb - 'review');\n" "$review_row"
    undo
    printf '%s\n' "$stored"
    undo
    printf '%s\nROLLBACK;\n' "$stored"
} | psql_fixture 2>/dev/null)
undone='{"review": ["pdf", "docx"], "allowed": ["md", "pdf", "docx"], "max_pages": 7, "timeout_seconds": 60}'
test "$output" = "$(psql_fixture -c "SELECT '$review_row'::jsonb::text")"$'\n'"$undone"$'\n'"$undone"
test "$(catalog)" = "$before"

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261227_02 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261227_02 upload_review_permissions check per item with formats, upload_formats without review, a stored review list stops it, undo, document_permissions unchanged, function grants, owner gate, stop on a stored wrong value, idempotent\n'
