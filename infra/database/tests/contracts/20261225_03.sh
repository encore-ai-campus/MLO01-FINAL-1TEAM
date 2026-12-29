#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261225_03_law_sync.sql"
prepare_file="infra/database/releases/rag-v2.4.9.prepare.sql"

catalog() {
    psql_fixture -c "SELECT p.oid, p.proowner, p.proacl, p.prosecdef, encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex'),
            (SELECT string_agg(conname || pg_get_constraintdef(oid) || convalidated, ',' ORDER BY conname) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass)
        FROM pg_catalog.pg_proc p WHERE p.oid IN ('public.fn_purge_law_chunks()'::regprocedure, 'public.fn_check_setting_law_sync(jsonb)'::regprocedure) ORDER BY p.oid"
}

# 1. The purge function runs with the owner's rights and only rag_batch may call it. rag_batch cannot delete by itself, but may vacuum and reindex.
test "$(psql_fixture -c "SELECT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND has_function_privilege('rag_batch', oid, 'EXECUTE') AND NOT has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') FROM pg_proc WHERE oid = 'public.fn_purge_law_chunks()'::regprocedure")" = t
test "$(psql_fixture -c "SELECT has_table_privilege('rag_batch', 'public.law_chunk', 'MAINTAIN') AND NOT has_table_privilege('rag_batch', 'public.law_chunk', 'INSERT,UPDATE,DELETE,TRUNCATE')")" = t
# One CHECK and one check function next to the thirteen of the earlier increments; only rag_app may run it.
test "$(psql_fixture -c "SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c' AND convalidated AND conname LIKE 'chk\_system\_setting\_%'")" = 14
test "$(psql_fixture -c "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND (p.proname LIKE 'fn\_setting\_is\_%' OR p.proname LIKE 'fn\_check\_setting\_%')")" = 14
test "$(psql_fixture -c "SELECT provolatile = 'i' AND NOT prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp'] AND proowner = 'rag_db_migrator'::regrole AND has_function_privilege('rag_app', oid, 'EXECUTE') AND NOT has_function_privilege('rag_pipeline', oid, 'EXECUTE') AND NOT has_function_privilege('rag_batch', oid, 'EXECUTE') FROM pg_proc WHERE oid = 'public.fn_check_setting_law_sync(jsonb)'::regprocedure")" = t

# 2. As rag_batch: chunks go only for versions that never come back, versions stay, and nothing goes while a law pack is being installed.
#    old = a turned-off row of the first pack, used = an open old row, moved = a replaced version, out = a law the company excluded.
psql_fixture <<'SQL'
BEGIN;
UPDATE public.pipeline_checkpoint SET metadata_json = metadata_json || '{"status": "complete"}' WHERE pipeline_name LIKE 'external-pack:%';
CREATE TEMP TABLE law (name text, doc_code text, law_version text, status text, id uuid DEFAULT gen_random_uuid());
INSERT INTO law (name, doc_code, law_version, status) VALUES
    ('old', 'LAW-API-990001-P01', '2026-01-01', 'repealed'), ('used', 'LAW-API-990002-P01', '2026-01-01', 'active'),
    ('moved', 'LAW-API-990003', '20270101-990003', 'repealed'), ('now', 'LAW-API-990003', '20270101-990003.2', 'active'),
    ('out', 'LAW-API-ADM-990004', '20260101-990004', 'repealed');
INSERT INTO public.law_reference (law_version_id, doc_code, law_version, title, category, effective_from, source_type, content_markdown, status)
SELECT id, doc_code, law_version, 'law fixture', 'fixture', DATE '2026-01-01', 'pack', 'law fixture', status FROM law;
INSERT INTO public.law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)
SELECT name || '-fixture-' || n, id, doc_code, n, 'fixture', 'law fixture', to_tsvector('simple', 'fixture'), array_fill(0.1::real, ARRAY[1024])::halfvec FROM law, generate_series(1, 2) n;
CREATE FUNCTION pg_temp.left_over() RETURNS text LANGUAGE sql AS $f$
    SELECT string_agg(DISTINCT name, ',' ORDER BY name) FROM law JOIN public.law_chunk ON law_version_id = id
$f$;
INSERT INTO public.pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('external-pack:law-contract', '{"kind": "law", "status": "installing"}');
-- rag_batch may not use temporary tables, so the counts travel in a setting.
SET LOCAL ROLE rag_batch;
DO $first$ BEGIN PERFORM set_config('contract.purged', public.fn_purge_law_chunks()::text, true); END; $first$;
RESET ROLE;
UPDATE public.pipeline_checkpoint SET metadata_json = '{"kind": "law", "status": "complete"}' WHERE pipeline_name = 'external-pack:law-contract';
SET LOCAL ROLE rag_batch;
DO $again$
BEGIN
    FOR i IN 1..2 LOOP
        PERFORM set_config('contract.purged', current_setting('contract.purged') || ',' || public.fn_purge_law_chunks(), true);
    END LOOP;
END;
$again$;
RESET ROLE;
DO $purged$
BEGIN
    IF current_setting('contract.purged') <> '0,4,0' OR pg_temp.left_over() <> 'now,out,used'
       OR (SELECT count(*) FROM law JOIN public.law_reference r ON r.law_version_id = law.id) <> 5 THEN
        RAISE EXCEPTION 'contract 20261225_03: purged law chunks % left %', current_setting('contract.purged'), pg_temp.left_over();
    END IF;
END;
$purged$;
ROLLBACK;
SQL

# 3. law_sync as rag_app: valid values pass, everything else is a check violation (never a cast error).
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('law_sync', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261225_03 law_sync=% : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
CREATE FUNCTION pg_temp.laws(p_change jsonb DEFAULT '{}') RETURNS jsonb LANGUAGE sql AS $f$
    SELECT '{"enabled": true, "extra_law_ids": ["001872"], "excluded_law_ids": ["ADM-21828"]}'::jsonb || p_change
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    (pg_temp.laws()), (pg_temp.laws('{"enabled": false, "extra_law_ids": [], "excluded_law_ids": []}')), (pg_temp.laws('{"extra_law_ids": ["ADM-1", "000001"]}'))) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{}'::jsonb), ('null'), ('[]'), ('"x"'), (pg_temp.laws() - 'enabled'), (pg_temp.laws() - 'extra_law_ids'), (pg_temp.laws() - 'excluded_law_ids'),
    (pg_temp.laws('{"typo": 1}')), (pg_temp.laws('{"enabled": "true"}')), (pg_temp.laws('{"enabled": null}')), (pg_temp.laws('{"extra_law_ids": null}')),
    (pg_temp.laws('{"extra_law_ids": {}}')), (pg_temp.laws('{"extra_law_ids": [1872]}')), (pg_temp.laws('{"extra_law_ids": ["1872"]}')),
    (pg_temp.laws('{"extra_law_ids": ["ADM-021828"]}')), (pg_temp.laws('{"extra_law_ids": ["001872\n"]}')), (pg_temp.laws('{"extra_law_ids": ["001872", "001872"]}')),
    (pg_temp.laws('{"excluded_law_ids": ["ADM-21828", "001872"]}'))) AS bad(v);
ROLLBACK;
SQL

# 4. Second execution idempotency as rag_db_migrator under restricted search_path keeps identity, owner and ACLs.
before=$(catalog)
{
    printf 'BEGIN;\nSET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$mig_file"
    printf '\nCOMMIT;\n'
} | psql_fixture
test "$(catalog)" = "$before"

# 5. A stored value that already fails stops the migration, names the key and does not print the value.
if output=$({
    printf '%s\n' 'BEGIN;' 'ALTER TABLE public.system_setting DROP CONSTRAINT chk_system_setting_law_sync;'
    printf '%s\n' "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('law_sync', '\"marker_value_4b8e\"') ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"
    printf '%s\n' 'SET LOCAL ROLE rag_db_migrator;'
    cat "$mig_file"
    printf '\nROLLBACK;\n'
} | psql_fixture 2>&1); then
    echo 'contract 20261225_03: a stored wrong value did not stop the migration'
    exit 1
fi
grep -F 'system_setting values fail the new checks for: law_sync.' <<<"$output"
if grep -F marker_value_4b8e <<<"$output"; then
    echo 'contract 20261225_03: the migration error printed the stored value'
    exit 1
fi

# 6. Without the right to read law_reference the migration stops; the release prepare file gives exactly that right, twice is
#    the same, and it stops outside the release runner.
must_stop() {
    local pattern=$1 output
    if output=$(psql_fixture 2>&1); then
        echo "contract 20261225_03: expected a stop matching: $pattern"
        exit 1
    fi
    grep -E "$pattern" <<<"$output"
}
revoke='REVOKE SELECT ON public.law_reference FROM rag_db_migrator;'
{ printf '%s\n' 'BEGIN;' "$revoke" 'SET LOCAL ROLE rag_db_migrator;'; cat "$mig_file"; } | must_stop 'Migration role must read public.law_reference'
{ echo 'BEGIN;'; cat "$prepare_file"; } | must_stop 'Unexpected DB01 law sync target or law_reference owner'
{
    printf '%s\n' 'BEGIN;' "$revoke" "CREATE FUNCTION pg_temp.fingerprint(layout jsonb) RETURNS jsonb LANGUAGE sql AS 'SELECT layout';"
    cat "$prepare_file" "$prepare_file"
    cat <<'SQL'
DO $granted$
BEGIN
    IF NOT has_table_privilege('rag_db_migrator', 'public.law_reference', 'SELECT')
       OR has_table_privilege('rag_db_migrator', 'public.law_reference', 'INSERT,UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'contract 20261225_03: unexpected law_reference privileges after the prepare file';
    END IF;
END;
$granted$;
SET LOCAL ROLE rag_batch;
SELECT public.fn_purge_law_chunks();
ROLLBACK;
SQL
} | psql_fixture

# 7. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261225_03 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261225_03 law chunk purge keeps versions in use and excluded laws, stops while a pack is installing, the law_sync check, idempotent\n'
