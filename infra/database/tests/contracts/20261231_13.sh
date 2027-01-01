#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_13_pii_and_copy_ban.sql"
undo_file="infra/database/proposals/v2.4/pii-and-copy-ban.rollback.sql"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
digests="SELECT string_agg(encode(sha256(convert_to(prosrc, 'UTF8')), 'hex'), ',' ORDER BY proname) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_hide_rejected_text()'::regprocedure, 'public.fn_check_setting_input_pii_policy(jsonb)'::regprocedure);"
catalog="SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_hide_rejected_text', 'v21_guard_audit_action', 'fn_check_setting_input_pii_policy') ORDER BY proname;
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname IN ('chk_system_setting_upload_formats', 'chk_document_pii_finding_score') ORDER BY conname;
SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute WHERE attrelid = 'public.document_pii_finding'::regclass AND attname = 'score' AND NOT attisdropped;
SELECT attacl::text LIKE '%rag_pipeline=r/%' FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attname = 'name';
SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE tgname IN ('trg_hide_rejected_text', 'trg_v21_guard_audit_action') ORDER BY tgname;"
# SHA-256 of the bodies in 20261231_12 (two) and 20261231_06, which the undo file must bring back.
old_digests=868558582b585c0590dcad05689163d4a11cbdbe9892ab5718f92f4443441189,ee244bcfba8149782ed913f5f3d829368df85e57f458230226bb753106116422,39dda070ca13c9c0752c48316e2ea4d00bcc3a2aa8ce7bc5827e37bf84d9ee3b

# 1. What the guard and the setting take. The other rows of the guard stay.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.tried(p_role text, p_sql text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE format('SET LOCAL ROLE %I', p_role);
        EXECUTE p_sql;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_13 % % : expected [%], got [%]', p_role, p_sql, p_want, v_got;
    END IF;
END;
$f$;
INSERT INTO public.user_account (user_id, login_id, name, role, status) VALUES ('00000000-0000-4000-8000-00000000c13a', 'c13_reader', 'reader', 'employee', 'pending');
SELECT pg_temp.tried(role, format('INSERT INTO public.auth_audit_log (action, actor_user_id, target_user_id, detail_json) VALUES (%L, %L, %L, %L)', action,
    CASE WHEN actor THEN '00000000-0000-4000-8000-00000000c13a' END, CASE WHEN target THEN '00000000-0000-4000-8000-00000000c13a' END, detail), want)
FROM (VALUES
    ('rag_pipeline', 'doc_view', true, false, '{"via": "version_original", "doc_id": "IT-HR-901"}', ''),
    ('rag_pipeline', 'doc_view', false, false, '{"via": "version_original", "doc_id": "IT-HR-901"}', '42501'),
    ('rag_pipeline', 'doc_view', true, true, '{"via": "version_original", "doc_id": "IT-HR-901"}', '42501'),
    ('rag_pipeline', 'doc_view', true, false, '{"via": "current", "doc_id": "IT-HR-901"}', '42501'),
    ('rag_pipeline', 'doc_view', true, false, '{"via": "version_original", "doc_id": ""}', '42501'),
    ('rag_pipeline', 'doc_view', true, false, '{"via": "version_original"}', '42501'), ('rag_pipeline', 'doc_view', true, false, '[]', '42501'),
    ('rag_pipeline', 'doc_view', true, false, NULL, '42501'), ('rag_pipeline', 'qa_answer', true, false, '{}', '42501'),
    ('rag_pipeline', 'doc_upload', true, false, '{}', ''), ('rag_pipeline', 'acl_denied', true, false, '{}', ''), ('rag_pipeline', 'doc_expire', false, false, '{}', ''),
    ('rag_app', 'doc_view', true, false, '{}', ''), ('rag_app', 'doc_upload', true, false, '{}', '42501')) AS cases(role, action, actor, target, detail, want);
SELECT pg_temp.tried('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''upload_formats'', %L)
    ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value', '{"allowed": ["md", "pdf"], "max_pages": 10, "timeout_seconds": 60' || item || '}'), want)
FROM (VALUES ('', ''), (', "copy_ban_words": []', ''), (', "copy_ban_words": ["복사 금지", "COPY"]', ''), (', "copy_ban_words": null', '23514'),
    (', "copy_ban_words": "복사 금지"', '23514'), (', "copy_ban_words": ["가"]', '23514'), (', "copy_ban_words": [" 복사"]', '23514'),
    (', "copy_ban_words": ["복사", "복사"]', '23514'), (', "review": []', '23514')) AS cases(item, want);
SELECT pg_temp.tried('rag_app', format('INSERT INTO public.system_setting (setting_key, setting_value) VALUES (''input_pii_policy'', %L)
    ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value', item), want)
FROM (VALUES ('{}', ''), ('{"document_score": 0.01, "hide_score": 0.05, "salary_check_score": 0.01, "salary_person_score": 0.3}', ''),
    ('{"document_score": 0.4, "hide_score": 0.4, "salary_check_score": 0.3, "salary_person_score": 0.7}', ''), ('{"document_score": 0.41}', '23514'), ('{"document_score": 0}', '23514'),
    ('{"hide_score": 0.04}', '23514'), ('{"salary_check_score": 0.31}', '23514'), ('{"salary_person_score": 0.71}', '23514'), ('{"document_score": "0.05"}', '23514'),
    ('{"document_score": null}', '23514'), ('{"score": 0.1}', '23514')) AS cases(item, want);
SELECT pg_temp.tried('rag_pipeline', 'SELECT name, employee_no FROM public.user_account', '');
SELECT pg_temp.tried('rag_pipeline', 'SELECT password_hash FROM public.user_account', '42501');
SELECT pg_temp.tried('rag_pipeline', 'UPDATE public.user_account SET name = name', '42501');
ROLLBACK;
SQL

# 2. Only the six blanks of ASCII, | and - stay in a rejected text. The wide blank and the no-break space are letters. The two source
# columns of the version are hidden with the header. A score is empty or from 0.01 to 1.
result=$(psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('C13-1', 'title', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status, source_org, source_url)
VALUES ('00000000-0000-4000-8000-00000000c131', 'C13-1', 'v1.0', E'010\u30001\u00A02-3 4|5\t6\n7\r8', repeat('1', 64), 'pending_review', NULL, NULL),
    ('00000000-0000-4000-8000-00000000c132', 'C13-1', 'v1.1', E'---\nsource_org: 010-1\n---\nbody', repeat('2', 64), 'pending_review', 'team 010-1', 'https://a/010-1');
INSERT INTO public.document_pii_finding (version_id, kind, start_at, end_at, found_by) VALUES ('00000000-0000-4000-8000-00000000c131', 'phone_number', 0, 19, 'rule');
INSERT INTO public.document_pii_finding VALUES ('00000000-0000-4000-8000-00000000c132', 'phone_number', 16, 21, 'rule', 0.75);
UPDATE public.document_version SET version_status = 'rejected' WHERE doc_id = 'C13-1';
SELECT string_agg(concat_ws(',', raw_markdown, source_org, source_url), ';' ORDER BY doc_version)
     = E'●●●●●●●-● ●|●\t●\n●\r●;---\nsource_org: ●●●-●\n---\nbody,team ●●●-●,https://a/●●●-●' FROM public.document_version WHERE doc_id = 'C13-1';
DO $scores$
BEGIN
    INSERT INTO public.document_pii_finding VALUES ('00000000-0000-4000-8000-00000000c132', 'phone_number', 0, 1, 'rule', 0);
    RAISE EXCEPTION 'contract 20261231_13: a score of 0 was stored';
EXCEPTION WHEN check_violation THEN NULL;
END;
$scores$;
ROLLBACK;
SQL
)
test "$result" = t

# 3. A role that does not own the functions is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_13: a non-owner applied the migration'
    exit 1
fi
grep -F 'The migration role must own' <<<"$output"

# 4. The undo stops on a stored item of either setting.
if output=$({ printf 'BEGIN;\n%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('input_pii_policy', '{\"hide_score\": 0.3}')
    ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"; as_migrator "$undo_file"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_13: the undo ran over a stored score'
    exit 1
fi
grep -F 'names a score' <<<"$output"
if output=$({ printf 'BEGIN;\n%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('upload_formats', '{\"allowed\": [\"md\"], \"max_pages\": 10, \"timeout_seconds\": 60, \"copy_ban_words\": []}')
    ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"; as_migrator "$undo_file"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_13: the undo ran over a stored item'
    exit 1
fi
grep -F 'names copy_ban_words' <<<"$output"

# 5. Undone and applied again, both twice: no setting is lost and the catalog is as before.
before=$(psql_fixture -c "$catalog")
result=$({
    printf '%s\n' 'BEGIN;' "CREATE TEMP TABLE kept ON COMMIT DROP AS SELECT setting_key, setting_value::text AS held FROM public.system_setting;"
    as_migrator "$undo_file"
    as_migrator "$undo_file"
    printf '%s\n' "$digests"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\n' "SELECT count(*) FROM (TABLE kept EXCEPT SELECT setting_key, setting_value::text FROM public.system_setting) AS lost;" "$catalog" 'ROLLBACK;'
} | psql_fixture)
test "$result" = "$old_digests
0
$before"

# 6. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_13 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_13 the views of originals that the intake may write, copy_ban_words of upload_formats, the scores of input_pii_policy and of a place that was found, the names of the staff for the worker, only ASCII blanks kept in a rejected text, owner gate, undo that stops on a stored item and loses nothing, idempotent\n'
