#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261226_03_narrow_document_access.sql"
rollback_file="infra/database/proposals/v2.4/narrow-document-access.rollback.sql"
signature='public.fn_narrow_document_access(varchar,text,text[])'

ours="'fn_access_within', 'fn_narrow_document_access', 'fn_keep_last_published_version'"
catalog() {
    psql_fixture -c "SELECT p.oid, p.proname, p.proowner, p.proacl, p.prosecdef, p.proconfig, encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') FROM pg_catalog.pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ($ours) ORDER BY p.proname"
    psql_fixture -c "SELECT 'trigger', tgenabled, pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = 'public.document'::regclass AND tgname = 'trg_document_last_published'"
    psql_fixture -c "SELECT 'column', atttypid::regtype, attnotnull, attacl FROM pg_attribute WHERE attrelid = 'public.document'::regclass AND attname = 'last_published_version_id' AND NOT attisdropped"
}
others() {
    psql_fixture -c "SELECT md5(string_agg(p.oid || p.proowner::text || coalesce(p.proacl::text, '-') || md5(p.prosrc), ',' ORDER BY p.oid)) FROM pg_catalog.pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname NOT IN ($ours)"
    psql_fixture -c "SELECT relowner, relacl, (SELECT string_agg(attname || coalesce(attacl::text, '-'), ',' ORDER BY attnum) FROM pg_attribute WHERE attrelid = c.oid AND NOT attisdropped AND attname <> 'last_published_version_id'),
        (SELECT string_agg(pg_get_triggerdef(oid), ',' ORDER BY tgname) FROM pg_trigger WHERE tgrelid = c.oid AND NOT tgisinternal AND tgname <> 'trg_document_last_published') FROM pg_class c WHERE oid = 'public.document'::regclass"
}

# 1. The narrowing function runs with the owner's rights, only rag_pipeline may call it, and rag_pipeline still cannot write the columns itself.
test "$(psql_fixture -c "SELECT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE') AND NOT EXISTS (SELECT FROM aclexplode(proacl) a WHERE a.grantee = 0) FROM pg_proc WHERE oid = '$signature'::regprocedure")" = t
test "$(psql_fixture -c "SELECT bool_or(has_column_privilege('rag_pipeline', 'public.document', name, 'UPDATE')) FROM unnest(ARRAY['security_level', 'allowed_depts', 'is_discoverable', 'dept_owner']) AS c(name)")" = f
#    The comparison and the trigger function belong to the owner and nobody else may call them. No service account writes the column, both apps read it.
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('fn_access_within', 'fn_keep_last_published_version') AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND NOT EXISTS (SELECT FROM aclexplode(coalesce(proacl, acldefault('f', proowner))) a WHERE a.grantee <> proowner)")" = 2
test "$(psql_fixture -c "SELECT bool_or(has_column_privilege(r, 'public.document', 'last_published_version_id', 'UPDATE')) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r")" = f
test "$(psql_fixture -c "SELECT has_table_privilege('rag_app', 'public.document', 'SELECT') AND has_table_privilege('rag_pipeline', 'public.document', 'SELECT')")" = t

# 2. As rag_pipeline: the same or narrower passes, anything wider or malformed is refused and changes nothing. Every pair of
#    values is compared with the Python rule in tests/integration/test_restore_access.py.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts, classification_method, is_discoverable)
VALUES ('NARROW-FIXTURE', 'narrow fixture', 'official_policy', 1, 'base', 'HR', 'B', '{HR,FIN}', 'manual_frontmatter', true);
CREATE FUNCTION pg_temp.expect(p_level text, p_depts text[], p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text;
BEGIN
    BEGIN
        PERFORM public.fn_narrow_document_access('NARROW-FIXTURE', p_level, p_depts);
        SELECT security_level || allowed_depts::text || is_discoverable INTO v_got FROM public.document WHERE doc_id = 'NARROW-FIXTURE';
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got IS DISTINCT FROM p_want THEN
        RAISE EXCEPTION 'contract 20261226_03 % %: expected [%], got [%]', p_level, p_depts, p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_pipeline;
SELECT pg_temp.expect('B', '{HR,FIN}', 'B{HR,FIN}true'), pg_temp.expect('B', '{HR}', 'B{HR}true'), pg_temp.expect('A', '{HR}', 'A{HR}false');
SELECT pg_temp.expect(level, depts, '23514') FROM (VALUES
    ('B', '{HR,LGL}'::text[]), ('C', '{ALL_EMP}'), ('D', '{PUBLIC}'), ('A', '{ALL_EMP}'), ('A', '{LGL}'), ('A', '{}'), ('A', '{HR,""}'), ('A', '{"  "}'), ('Z', '{HR}'), (NULL, '{HR}'), ('A', NULL)) AS bad(level, depts);
ROLLBACK;
SQL

#    The trigger: publishing remembers the version, closing and narrowing keep it, widening clears it unless a version is current.
psql_fixture <<'SQL'
BEGIN;
INSERT INTO public.document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts, classification_method)
VALUES ('CLOSED-FIXTURE', 'closed fixture', 'official_policy', 1, 'base', 'HR', 'B', '{HR,FIN}', 'manual_frontmatter');
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)
VALUES ('00000000-0000-4000-8000-00000000c103', 'CLOSED-FIXTURE', 'v1.0', 'fixture', repeat('a', 64), 'active', DATE '2026-01-01');
CREATE FUNCTION pg_temp.expect_last(p_step text, p_want boolean) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
    IF (SELECT last_published_version_id IS NOT NULL FROM public.document WHERE doc_id = 'CLOSED-FIXTURE') <> p_want THEN
        RAISE EXCEPTION 'contract 20261226_03 %: expected the last published version to be kept = %', p_step, p_want;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_pipeline;
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-00000000c103' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('published', true);
RESET ROLE;
SET LOCAL ROLE rag_app;
UPDATE public.document SET allowed_depts = '{HR,FIN,LGL}' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('widened while current', true);
UPDATE public.document SET current_version_id = NULL WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('closed', true);
UPDATE public.document SET allowed_depts = '{HR}' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('narrowed', true);
UPDATE public.document SET allowed_depts = '{HR,FIN}' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('widened', false);
UPDATE public.document SET allowed_depts = '{HR}' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('narrowed again', false);
RESET ROLE;
UPDATE public.document_version SET effective_to = (now() AT TIME ZONE 'Asia/Seoul')::date - 1 WHERE doc_id = 'CLOSED-FIXTURE';
UPDATE public.document SET current_version_id = '00000000-0000-4000-8000-00000000c103' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('published again', true);
SET LOCAL ROLE rag_app;
UPDATE public.document SET allowed_depts = '{HR,FIN}' WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('widened past the end date', false);
UPDATE public.document SET current_version_id = NULL WHERE doc_id = 'CLOSED-FIXTURE';
SELECT pg_temp.expect_last('closed after that', false);
ROLLBACK;
SQL

# 3. Second execution as rag_db_migrator keeps identity, owner and ACLs. The undo file removes only what this increment added.
before=$(catalog) rest=$(others)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"
{ printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'; cat "$rollback_file" "$rollback_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test -z "$(catalog)"
test "$(others)" = "$rest"
{ printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\n'; cat "$mig_file"; printf '\nCOMMIT;\n'; } | psql_fixture
test "$(catalog | sed -E 's/^[0-9]+[|]//')" = "$(sed -E 's/^[0-9]+[|]//' <<<"$before")"
test "$(others)" = "$rest"

#    Adding the column fills in documents that have a current version, without touching updated_at. A second run fills in nothing.
{
    printf 'BEGIN;\n'; cat "$rollback_file"
    cat <<'SQL'
INSERT INTO public.document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts, classification_method, updated_at)
SELECT 'FILL-' || name, name, 'official_policy', 1, 'base', 'HR', 'B', '{HR}', 'manual_frontmatter', '2026-01-02 03:04:05+09' FROM unnest(ARRAY['OPEN', 'TODAY', 'ENDED', 'ARCHIVED', 'CLOSED']) AS n(name);
INSERT INTO public.document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to)
SELECT 'FILL-' || name, 'v1.0', 'fixture', md5(name) || md5(name), status, DATE '2026-01-01', (now() AT TIME ZONE 'Asia/Seoul')::date + days
  FROM (VALUES ('OPEN', 'active', NULL), ('TODAY', 'active', 0), ('ENDED', 'active', -1), ('ARCHIVED', 'archived', NULL), ('CLOSED', 'archived', -1)) AS f(name, status, days);
SET LOCAL session_replication_role = replica;
UPDATE public.document d SET current_version_id = v.version_id FROM public.document_version v WHERE v.doc_id = d.doc_id AND d.doc_id LIKE 'FILL-%' AND d.doc_id <> 'FILL-CLOSED';
SET LOCAL session_replication_role = origin;
SET CONSTRAINTS ALL IMMEDIATE;
CREATE FUNCTION pg_temp.expect_filled(p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := (SELECT string_agg(substr(doc_id, 6), ',' ORDER BY doc_id) FROM public.document WHERE doc_id LIKE 'FILL-%' AND last_published_version_id = current_version_id);
BEGIN
    IF v_got IS DISTINCT FROM p_want OR EXISTS (SELECT FROM public.document WHERE doc_id LIKE 'FILL-%' AND updated_at <> '2026-01-02 03:04:05+09')
       OR (SELECT tgenabled FROM pg_trigger WHERE tgrelid = 'public.document'::regclass AND tgname = 'trg_document_updated_at') <> 'O' THEN
        RAISE EXCEPTION 'contract 20261226_03 fill: expected [%], got [%], or updated_at changed, or its trigger is off', p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_db_migrator;
SQL
    cat "$mig_file"
    printf "\nRESET ROLE;\nSELECT pg_temp.expect_filled('OPEN,TODAY');\n"
    printf "SET LOCAL session_replication_role = replica;\nUPDATE public.document SET last_published_version_id = NULL WHERE doc_id = 'FILL-OPEN';\nSET LOCAL session_replication_role = origin;\nSET LOCAL ROLE rag_db_migrator;\n"
    cat "$mig_file"
    printf "\nRESET ROLE;\nSELECT pg_temp.expect_filled('TODAY');\nROLLBACK;\n"
} | psql_fixture
test "$(others)" = "$rest"

# 4. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261226_03 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261226_03 document access can only be narrowed, only by rag_pipeline, the last published version is remembered and filled in once, the undo file removes it cleanly, idempotent\n'
