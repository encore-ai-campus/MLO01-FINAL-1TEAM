#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_06_document_entry.sql"
undo_file="infra/database/proposals/v2.4/document-entry.rollback.sql"
names="'fn_check_setting_original_reconcile', 'fn_check_setting_auto_classify', 'fn_check_setting_builder_limits'"
catalog="
SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conname = 'chk_document_version_convert_warnings';
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' ORDER BY conname;
SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace
   AND proname IN ($names, 'v21_guard_audit_action', 'fn_guard_pipeline_intake_link') ORDER BY proname;"

# 1. Three validated CHECKs; the functions belong to the migration role and only rag_app may run them.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname IN ('chk_system_setting_original_reconcile', 'chk_system_setting_auto_classify', 'chk_system_setting_builder_limits')")" = 3
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($names) AND proowner = 'rag_db_migrator'::regrole AND provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE')")" = 3

# The import reads the name of a department and none of its other columns.
names_only="SELECT string_agg(attname, ',' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'public.department'::regclass AND attnum > 0 AND NOT attisdropped AND has_column_privilege('rag_pipeline', attrelid, attnum, 'SELECT')"
test "$(psql_fixture -c "$names_only")" = default_name,dept_code,is_active

# 2. Behavior inside a rolled-back transaction.
psql_fixture <<'SQL'
BEGIN;
-- The settings as rag_app: the default and the ends pass, every wrong value is a check violation.
CREATE FUNCTION pg_temp.expect(p_key text, p_change jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_base jsonb := ('{"original_reconcile": {"close_removed": true, "confirm_minutes": 30, "max_removed": 5},
        "auto_classify": {"min_confidence": 0.60, "sensitive_depts": ["HR", "FIN"], "sensitive_share": 0.20, "publish_formats": ["md"], "hold_dept": "COMMON", "hold_words": ["극비", "기밀"], "rule_title_words": ["규정", "규칙"], "form_title_words": ["양식"]},
        "builder_limits": {"instructions_max_chars": 1000, "sources_max_items": 10, "sections_max_items": 50, "heading_max_chars": 200, "section_text_max_chars": 4000,
                           "evidence_max_chars": 12000, "markdown_max_chars": 20000}}'::jsonb) -> p_key;
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value)
        VALUES (p_key, CASE WHEN jsonb_typeof(p_change) = 'object' THEN jsonb_strip_nulls(v_base || p_change) ELSE p_change END)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_06 % % : expected [%], got [%]', p_key, p_change, p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(k, v, '') FROM (VALUES ('original_reconcile', '{}'::jsonb), ('original_reconcile', '{"close_removed": false, "confirm_minutes": 10, "max_removed": 1}'),
    ('original_reconcile', '{"confirm_minutes": 1440, "max_removed": 1000}'),
    ('auto_classify', '{}'), ('auto_classify', '{"min_confidence": 0.5, "sensitive_share": 0, "sensitive_depts": [], "hold_words": [], "rule_title_words": [], "form_title_words": []}'), ('auto_classify', '{"min_confidence": 1, "sensitive_share": 1, "publish_formats": []}'), ('auto_classify', '{"publish_formats": ["pdf", "md", "hwpx", "docx"]}'),
    ('builder_limits', '{}'), ('builder_limits', '{"instructions_max_chars": 100, "sources_max_items": 1}'), ('builder_limits', '{"markdown_max_chars": 200000, "sections_max_items": 200}')) AS ok(k, v);
SELECT pg_temp.expect(k, v, '23514') FROM (VALUES
    ('original_reconcile', '[]'::jsonb), ('original_reconcile', '{"adopt": true}'), ('original_reconcile', '{"close_removed": null}'), ('original_reconcile', '{"close_removed": "true"}'),
    ('original_reconcile', '{"confirm_minutes": 9}'), ('original_reconcile', '{"confirm_minutes": 1441}'), ('original_reconcile', '{"max_removed": 0}'), ('original_reconcile', '{"max_removed": 1001}'),
    ('auto_classify', '"x"'), ('auto_classify', '{"min_confidence": 0.49}'), ('auto_classify', '{"min_confidence": 1.01}'), ('auto_classify', '{"min_confidence": "0.6"}'), ('auto_classify', '{"sensitive_share": -0.1}'),
    ('auto_classify', '{"sensitive_share": 1.1}'), ('auto_classify', '{"sensitive_depts": ["HR", "HR"]}'), ('auto_classify', '{"sensitive_depts": ["*"]}'), ('auto_classify', '{"sensitive_depts": "HR"}'),
    ('auto_classify', '{"hold_dept": "PUBLIC"}'), ('auto_classify', '{"hold_dept": "ALL_EMP"}'), ('auto_classify', '{"hold_dept": "*"}'), ('auto_classify', '{"hold_dept": ["COMMON"]}'), ('auto_classify', '{"hold_dept": ""}'),
    ('auto_classify', '{"hold_words": ["x"]}'), ('auto_classify', '{"hold_words": [" 극비"]}'), ('auto_classify', '{"hold_words": [1]}'), ('auto_classify', '{"rule_title_words": ["규정", "규정"]}'), ('auto_classify', '{"form_title_words": ["x"]}'), ('auto_classify', '{"form_title_words": null}'),
    ('auto_classify', '{"publish_formats": null}'), ('auto_classify', '{"publish_formats": ["md", "md"]}'), ('auto_classify', '{"publish_formats": ["hwp"]}'), ('auto_classify', '{"publish_formats": "md"}'), ('auto_classify', '{"publish_clear": true}'), ('auto_classify', '{"typo": 1}'),
    ('builder_limits', '{"heading_max_chars": 99}'), ('builder_limits', '{"heading_max_chars": 200001}'), ('builder_limits', '{"sources_max_items": 0}'), ('builder_limits', '{"sections_max_items": 201}'),
    ('builder_limits', '{"evidence_max_chars": null}'), ('builder_limits', '{"typo": 1}')) AS bad(k, v);
RESET ROLE;

-- The audit guard: rag_pipeline takes a named document down only without an actor or a target person and only for a removed original. The rows of before stay.
CREATE FUNCTION pg_temp.audited(p_role text, p_action text, p_actor boolean, p_detail jsonb, p_want text, p_target boolean DEFAULT false) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_user uuid := (SELECT user_id FROM public.user_account LIMIT 1);
    v_got text := '';
BEGIN
    BEGIN
        EXECUTE format('SET LOCAL ROLE %I', p_role);
        INSERT INTO public.auth_audit_log (action, actor_user_id, target_user_id, detail_json) VALUES (p_action, CASE WHEN p_actor THEN v_user END, CASE WHEN p_target THEN v_user END, p_detail);
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_06 % % % : expected [%], got [%]', p_role, p_action, p_detail, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.audited(role, action, actor, detail::jsonb, want) FROM (VALUES
    ('rag_pipeline', 'doc_unpublish', false, '{"trigger": "original_removed", "doc_id": "IT-HR-901"}', ''), ('rag_pipeline', 'doc_unpublish', true, '{"trigger": "original_removed", "doc_id": "IT-HR-901"}', '42501'),
    ('rag_pipeline', 'doc_unpublish', false, '{"trigger": "original_removed"}', '42501'), ('rag_pipeline', 'doc_unpublish', false, '{"trigger": "original_removed", "doc_id": ""}', '42501'),
    ('rag_pipeline', 'doc_unpublish', false, '{"trigger": "original_removed", "doc_id": null}', '42501'), ('rag_pipeline', 'doc_unpublish', false, '[{"trigger": "original_removed", "doc_id": "IT-HR-901"}]', '42501'),
    ('rag_pipeline', 'doc_unpublish', false, '{"trigger": "other", "doc_id": "IT-HR-901"}', '42501'), ('rag_pipeline', 'doc_unpublish', false, '{}', '42501'), ('rag_pipeline', 'doc_unpublish', false, NULL, '42501'),
    ('rag_app', 'doc_unpublish', true, '{}', ''), ('rag_pipeline', 'doc_expire', false, '{}', ''), ('rag_pipeline', 'original_mark', true, '{}', ''), ('rag_pipeline', 'builder_publish', true, '{}', ''),
    ('rag_pipeline', 'doc_view', true, '{}', '42501'), ('rag_app', 'builder_publish', true, '{}', '42501'), ('rag_app', 'policy_update', true, '{}', '')) AS c(role, action, actor, detail, want);
SELECT pg_temp.audited('rag_pipeline', 'doc_unpublish', false, '{"trigger": "original_removed", "doc_id": "IT-HR-901"}', '42501', true);

-- The intake link guard: a reserved job is linked to a receipt of an upload, the builder or the import, and of nothing else.
CREATE FUNCTION pg_temp.linked(p_via text, p_type text, p_lineage text, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_job uuid := gen_random_uuid();
    v_intake uuid := gen_random_uuid();
    v_got text := '';
BEGIN
    BEGIN
        SET LOCAL ROLE rag_pipeline;
        INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key, trace_id) VALUES (v_job, 'ingest', 'reserved', 'IT-HR-901', 'contract');
        INSERT INTO public.document_intake (intake_id, kind, via, doc_lineage_key, source_type, object_uri, object_version_id, file_hash, trace_id)
        VALUES (v_intake, 'ingest', p_via, p_lineage, p_type, 'store://original/IT-HR-901.md', v_intake::text, repeat('0', 64), 'contract');
        UPDATE public.pipeline_job SET job_status = 'pending', intake_id = v_intake WHERE job_id = v_job;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_06 link % % % : expected [%], got [%]', p_via, p_type, p_lineage, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.linked(via, kind, lineage, want) FROM (VALUES
    ('upload', 'official_policy', 'IT-HR-901', ''), ('builder', 'builder', 'IT-HR-901', ''), ('batch_import', 'ojt_guide', 'IT-HR-901', ''),
    ('builder', 'official_policy', 'IT-HR-901', '42501'), ('reconcile', 'official_policy', 'IT-HR-901', '42501'),
    ('builder', 'builder', 'IT-HR-902', '42501'), ('batch_import', 'ojt_guide', 'batch/a.md', '42501')) AS c(via, kind, lineage, want);

-- The warnings of a version: the two about pay with a count and nothing more. The conversion warnings of before stay.
CREATE FUNCTION pg_temp.warned(p_warnings text[], p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        SET LOCAL ROLE rag_pipeline;
        INSERT INTO public.document_version (doc_id, doc_version, raw_markdown, content_hash, convert_warnings) VALUES ('fixture-doc', 'v9.9', 'x', 'x', p_warnings);
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_06 warnings % : expected [%], got [%]', p_warnings, p_want, v_got;
    END IF;
END;
$f$;
SELECT pg_temp.warned(w, e) FROM (VALUES
    ('{}'::text[], ''), (ARRAY['WARN:SALARY_HIDDEN:3', 'WARN:SALARY_LEFT:1'], ''), (ARRAY['WARN:CONVERT_IMAGE:1:p3', 'WARN:SALARY_HIDDEN:12'], ''),
    (ARRAY['WARN:DEPT_OWNER_DIFF', 'WARN:CHANGED_SINCE_IMPORT'], ''), (ARRAY['WARN:DEPT_OWNER_DIFF:1'], '23514'), (ARRAY['WARN:DEPT_OWNER_DIFFER'], '23514'),
    (ARRAY['WARN:SALARY_HIDDEN:0'], '23514'), (ARRAY['WARN:SALARY_HIDDEN:1:p3'], '23514'), (ARRAY['WARN:SALARY_HIDDEN:52,000,000'], '23514'), (ARRAY['WARN:SALARY:1'], '23514')) AS c(w, e);
ROLLBACK;
SQL

# 3. A role that owns neither guard is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_06: a non-owner applied the migration'
    exit 1
fi
grep -F 'The migration role must own the audit guard and the intake link guard' <<<"$output"

# 4. Second execution as rag_db_migrator under the restricted search_path changes nothing.
before=$(psql_fixture -c "$catalog")
as_migrator() { { printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'; cat "$1"; printf '\nCOMMIT;\n'; } | psql_fixture; }
as_migrator "$mig_file"
test "$(psql_fixture -c "$catalog")" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
for key in original_reconcile auto_classify builder_limits; do
    if output=$({
        printf '%s\n' 'BEGIN;' "ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_$key;"
        printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('$key', '\"marker_value_7c1d\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
        printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
        cat "$mig_file"
        printf '\nROLLBACK;\n'
    } | psql_fixture 2>&1); then
        echo "contract 20261231_06: a stored wrong $key did not stop the migration"
        exit 1
    fi
    grep -F "system_setting values fail the new checks for: $key." <<<"$output"
    if grep -F marker_value_7c1d <<<"$output"; then
        echo 'contract 20261231_06: the migration error printed the stored value'
        exit 1
    fi
done

# 6. Undo: refused while a removal is open; then the two guards of before and no check of this increment. Forward again gives the same.
if output=$({ printf '%s\n' 'BEGIN;' "INSERT INTO public.pipeline_job (job_id, job_type, job_status, doc_lineage_key) VALUES (gen_random_uuid(), 'delete', 'pending', 'IT-HR-901');" 'SET LOCAL ROLE rag_db_migrator;'; cat "$undo_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_06: the undo ran over an open removal'
    exit 1
fi
grep -F 'A job for a removed original is still open' <<<"$output"
as_migrator "$undo_file"
as_migrator "$undo_file"
test "$(psql_fixture -c "SELECT string_agg(encode(sha256(convert_to(prosrc, 'UTF8')), 'hex'), ',' ORDER BY proname) FROM pg_proc WHERE oid IN ('public.v21_guard_audit_action()'::regprocedure, 'public.fn_guard_pipeline_intake_link()'::regprocedure)")" = 2effe99cbd9c116ee638f31bf0c277b8298a6f47a132625318285ea1771ebfaf,1027657628b7dc086d75412cdfee488459992d9b05c472cfc9a83f459b8c5553
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ($names)")" = 0
test "$(psql_fixture -c "$names_only")" = dept_code,is_active
as_migrator "$mig_file"
test "$(psql_fixture -c "$catalog")" = "$before"

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_06 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_06 document_entry guards, checks per item, function grants, owner gate, stop on a stored wrong value, idempotent, undo and forward\n'
