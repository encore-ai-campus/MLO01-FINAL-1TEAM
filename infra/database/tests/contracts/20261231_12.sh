#!/bin/bash
set -euo pipefail
container=$1 database=$2
psql_fixture() { docker exec -i --user postgres "$container" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$database" "$@"; }
mig_file="infra/database/migrations/v2.1/20261231_12_pii_review.sql"
undo_file="infra/database/proposals/v2.4/pii-review.rollback.sql"
as_migrator() {
    printf 'SET LOCAL ROLE rag_db_migrator;\nSET LOCAL search_path = pg_catalog, pg_temp;\n'
    cat "$1"
    printf '\nRESET ROLE;\nRESET search_path;\n'
}
catalog="SELECT proname, proowner, proacl, prosecdef, provolatile, proconfig, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN ('fn_hide_rejected_text', 'fn_check_setting_input_pii_policy') ORDER BY proname;
SELECT relowner, relacl FROM pg_class WHERE oid = to_regclass('public.document_pii_finding');
SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = to_regclass('public.document_pii_finding') ORDER BY conname;
SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE tgname = 'trg_hide_rejected_text';"
pii_digest="SELECT encode(sha256(convert_to(prosrc, 'UTF8')), 'hex') FROM pg_proc WHERE oid = 'public.fn_check_setting_input_pii_policy(jsonb)'::regprocedure;"
# SHA-256 of the body in 20261231_10, which the undo file must bring back.
old_digest=e646df47535bf7a2889acf95c8f9e489aa7aa3d1e93d0ac3217adfa5696de2a6
# Three waiting versions with invented numbers: v1 has two places that overlap and one split over two cells, v2 one place, v3 none.
versions="INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
    SELECT 'C12-' || n, 'title', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP'] FROM generate_series(1, 3) AS n;
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status)
    SELECT ('00000000-0000-4000-8000-00000000c12' || n)::uuid, 'C12-' || n, 'v1.0', body, repeat(n::text, 64), 'pending_review'
    FROM (VALUES (1, E'머리 🙂 계좌 123456-12-123456 끝\n| 홍 | 900101 | 1234567 |'), (2, '계좌 123456-12-123456'), (3, '계좌 없음')) AS v(n, body);"
findings="INSERT INTO public.document_pii_finding (version_id, kind, start_at, end_at, found_by) VALUES
    ('00000000-0000-4000-8000-00000000c121', 'account_number', 8, 24, 'rule'), ('00000000-0000-4000-8000-00000000c121', 'salary', 10, 24, 'rule'),
    ('00000000-0000-4000-8000-00000000c121', 'resident_registration_number', 33, 49, 'rule'), ('00000000-0000-4000-8000-00000000c122', 'account_number', 3, 19, 'rule');"
texts="SELECT version_status, raw_markdown, left(content_hash, 1) FROM public.document_version WHERE doc_id LIKE 'C12-%' ORDER BY doc_id;"

# 1. Who may do what: the screen reads, the worker adds, nobody else, and nobody runs the function by hand.
test "$(psql_fixture <<'SQL'
SELECT string_agg(r || ':' || p, ',' ORDER BY r, p) FROM unnest(ARRAY['rag_app', 'rag_pipeline', 'rag_batch']) AS r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p
WHERE has_table_privilege(r, 'public.document_pii_finding', p);
SELECT proowner = 'rag_db_migrator'::regrole AND prosecdef AND proconfig = ARRAY['search_path=pg_catalog, pg_temp']
   AND NOT EXISTS (SELECT FROM aclexplode(proacl) AS a WHERE a.grantee <> proowner) FROM pg_proc WHERE oid = 'public.fn_hide_rejected_text()'::regprocedure;
SQL
)" = "rag_app:SELECT,rag_pipeline:INSERT
t"

# 2. What the setting and the table take.
psql_fixture <<'SQL'
BEGIN;
CREATE FUNCTION pg_temp.expect(p_value jsonb, p_want text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
    v_got text := '';
BEGIN
    BEGIN
        INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('input_pii_policy', p_value)
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
        RAISE EXCEPTION USING ERRCODE = 'P0099';
    EXCEPTION WHEN SQLSTATE 'P0099' THEN NULL;
    WHEN OTHERS THEN v_got := SQLSTATE;
    END;
    IF v_got <> p_want THEN
        RAISE EXCEPTION 'contract 20261231_12 % : expected [%], got [%]', p_value, p_want, v_got;
    END IF;
END;
$f$;
SET LOCAL ROLE rag_app;
SELECT pg_temp.expect(v, '') FROM (VALUES
    ('{}'::jsonb), ('{"feedback": "off"}'), ('{"feedback": "protect"}'), ('{"documents": "review"}'),
    ('{"feedback": "protect", "documents": "review", "questions": "mask", "person_titles": ["매니저"]}')) AS ok(v);
SELECT pg_temp.expect(v, '23514') FROM (VALUES
    ('{"feedback": "mask"}'::jsonb), ('{"feedback": null}'), ('{"feedback": true}'), ('{"feedback": ["protect"]}'), ('{"feedback": ""}'),
    ('{"documents": "mask"}'), ('{"documents": "off"}'), ('{"documents": null}'), ('{"documents": {}}'), ('{"feedbacks": "off"}'),
    ('{"feedback": "protect", "mask_types": []}')) AS bad(v);
ROLLBACK;
SQL
for bad in "'name', 0, 1, 'rule'" "'salary', -1, 1, 'rule'" "'salary', 3, 3, 'rule'" "'salary', 0, 1, 'model'" "NULL, 0, 1, 'rule'"; do
    if psql_fixture -c "BEGIN; $versions INSERT INTO public.document_pii_finding (version_id, kind, start_at, end_at, found_by) VALUES ('00000000-0000-4000-8000-00000000c121', $bad); ROLLBACK;" 2>/dev/null; then
        echo "contract 20261231_12: a wrong row was taken: $bad"
        exit 1
    fi
done

# 3. Rejected: every place is hidden in the same length, the shape of the lines and the hash stay. Nothing found, approved: as written.
# The application changes the state only, and may still not change the text.
result=$(psql_fixture <<SQL
BEGIN;
$versions
SET LOCAL ROLE rag_pipeline;
$findings
RESET ROLE;
SET LOCAL ROLE rag_app;
UPDATE public.document_version SET version_status = 'rejected' WHERE doc_id IN ('C12-1', 'C12-3');
UPDATE public.document_version SET version_status = 'active' WHERE doc_id = 'C12-2';
RESET ROLE;
$texts
ROLLBACK;
SQL
)
test "$result" = "rejected|머리 🙂 계좌 ●●●●●●-●●-●●●●●● 끝
| 홍 | ●●●●●● | ●●●●●●● ||1
active|계좌 123456-12-123456|2
rejected|계좌 없음|3"

# 3-1. What was found in the title goes from the title of a document that was never published, and only there. No other column changes.
titled="INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
    SELECT 'C12-T' || n, '홍산 연봉 5200만원 통지 200만원', 'official_policy', 'HR', 'B', ARRAY['HR'] FROM generate_series(1, 3) AS n;
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status)
    SELECT ('00000000-0000-4000-8000-0000000c12' || n || '0')::uuid, 'C12-T' || n, 'v1.1', E'---\ntitle: 홍산 연봉 5200만원 통지 200만원\n---\n본문 5200만원', repeat(n::text, 64), 'pending_review' FROM generate_series(1, 3) AS n;
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status) VALUES
    ('00000000-0000-4000-8000-0000000c1211', 'C12-T2', 'v1.0', '본문', repeat('4', 64), 'archived');
INSERT INTO public.document_pii_finding SELECT version_id, 'salary', at, at + size, 'rule' FROM public.document_version, (VALUES (27, 5), (17, 6)) AS f(at, size) WHERE doc_id IN ('C12-T1', 'C12-T2');
INSERT INTO public.document_pii_finding SELECT version_id, 'salary', 40, 46, 'rule' FROM public.document_version WHERE doc_id = 'C12-T3' AND version_status = 'pending_review';"
result=$(psql_fixture <<SQL
BEGIN;
$titled
CREATE TEMP TABLE was ON COMMIT DROP AS SELECT to_jsonb(d) - 'title' - 'updated_at' AS rest FROM public.document d WHERE doc_id LIKE 'C12-T%';
SET LOCAL ROLE rag_app;
UPDATE public.document_version SET version_status = 'rejected' WHERE doc_id LIKE 'C12-T%' AND version_status = 'pending_review';
RESET ROLE;
SELECT d.title, split_part(v.raw_markdown, E'\n', 2), split_part(v.raw_markdown, E'\n', 4) FROM public.document d JOIN public.document_version v USING (doc_id)
WHERE d.doc_id LIKE 'C12-T%' AND v.version_status = 'rejected' ORDER BY d.doc_id;
SELECT count(*) FROM (SELECT to_jsonb(d) - 'title' - 'updated_at' FROM public.document d WHERE doc_id LIKE 'C12-T%' EXCEPT TABLE was) AS changed;
ROLLBACK;
SQL
)
test "$result" = "홍산 연봉 ●●●●●● 통지 ●●●●●|title: 홍산 연봉 ●●●●●● 통지 ●●●●●|본문 5200만원
홍산 연봉 5200만원 통지 200만원|title: 홍산 연봉 ●●●●●● 통지 ●●●●●|본문 5200만원
홍산 연봉 5200만원 통지 200만원|title: 홍산 연봉 5200만원 통지 200만원|본문 ●●●●●●
0"

# 4. A changed text loses its places, and a version that goes away takes its places with it.
test "$(psql_fixture <<SQL
BEGIN;
$versions
$findings
UPDATE public.document_version SET raw_markdown = '고침' WHERE doc_id = 'C12-1';
UPDATE public.document_version SET raw_markdown = raw_markdown WHERE doc_id = 'C12-2';
SELECT count(*) FROM public.document_pii_finding;
DELETE FROM public.document_version WHERE doc_id = 'C12-2';
SELECT count(*) FROM public.document_pii_finding;
ROLLBACK;
SQL
)" = "1
0"

# 5. A role that does not own the tables is refused before any change.
if output=$({ printf 'BEGIN;\nSET LOCAL ROLE rag_app;\n'; cat "$mig_file"; printf '\nROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_12: a non-owner applied the migration'
    exit 1
fi
grep -F 'to be owned by the migration role' <<<"$output"

# 6. The undo stops on a stored item and on a waiting version with places, and goes on once that version is rejected.
undo_with() { { printf 'BEGIN;\n%s\n' "$1"; as_migrator "$undo_file"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1; }
for item in '"feedback": "protect"' '"documents": "review"'; do
    if output=$(undo_with "INSERT INTO public.system_setting (setting_key, setting_value) VALUES ('input_pii_policy', '{$item}')
        ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;"); then
        echo "contract 20261231_12: the undo ran over a stored item: $item"
        exit 1
    fi
    grep -F 'names feedback or documents' <<<"$output"
done
if output=$(undo_with "$versions $findings"); then
    echo 'contract 20261231_12: the undo ran over a waiting version with places'
    exit 1
fi
grep -F 'A waiting version has places of personal data' <<<"$output"
undo_with "$versions $findings UPDATE public.document_version SET version_status = 'rejected' WHERE doc_id IN ('C12-1', 'C12-2');"

# 7. Undone and applied again, both twice: no version or setting is lost and the catalog is as before.
before=$(psql_fixture -c "$catalog")
result=$({
    printf '%s\n' 'BEGIN;' "$versions" "UPDATE public.document_version SET version_status = 'active' WHERE doc_id LIKE 'C12-%';" "CREATE TEMP TABLE kept ON COMMIT DROP AS SELECT version_id::text, version_status || raw_markdown AS held FROM public.document_version UNION ALL SELECT setting_key, setting_value::text FROM public.system_setting;"
    as_migrator "$undo_file"
    as_migrator "$undo_file"
    printf '%s\n' "SELECT to_regclass('public.document_pii_finding') IS NULL AND to_regprocedure('public.fn_hide_rejected_text()') IS NULL;" "$pii_digest"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\n' "SELECT count(*) FROM (TABLE kept EXCEPT (SELECT version_id::text, version_status || raw_markdown FROM public.document_version UNION ALL SELECT setting_key, setting_value::text FROM public.system_setting)) AS lost;" "$catalog" 'ROLLBACK;'
} | psql_fixture)
test "$result" = "t
$old_digest
0
$before"

# 7-1. Initial apply refuses legacy pending_review versions and creates nothing; after resolving them, apply succeeds and re-apply stays idempotent with pending_review findings.
legacy_row="INSERT INTO public.document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)
    VALUES ('C12-LEGACY', 'legacy', 'official_policy', 'HR', 'C', ARRAY['ALL_EMP']);
INSERT INTO public.document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status)
    VALUES ('00000000-0000-4000-8000-00000000c129', 'C12-LEGACY', 'v1.0', 'legacy text', repeat('9', 64), 'pending_review');"
if output=$({ printf 'BEGIN;\n'; as_migrator "$undo_file"; printf '%s\n' "$legacy_row"; as_migrator "$mig_file"; printf 'ROLLBACK;\n'; } | psql_fixture 2>&1); then
    echo 'contract 20261231_12: initial apply ran over a legacy pending_review version'
    exit 1
fi
grep -F 'Approve or reject every pending_review version before applying 20261231_12' <<<"$output"
result=$({
    printf '%s\n' 'BEGIN;'
    as_migrator "$undo_file"
    printf '%s\n' "$legacy_row" \
        "UPDATE public.document_version SET version_status = 'active' WHERE doc_id = 'C12-LEGACY';"
    as_migrator "$mig_file"
    printf '%s\n' "SELECT to_regclass('public.document_pii_finding') IS NOT NULL;" "$versions" "$findings"
    as_migrator "$mig_file"
    as_migrator "$mig_file"
    printf '%s\n' "SELECT count(*) FROM public.document_pii_finding;" 'ROLLBACK;'
} | psql_fixture)
test "$result" = "t
4"

# 8. Migration history: every versioned file up to this one, read from the folder.
expected=$(for f in infra/database/migrations/v2.1/*.sql; do f=${f##*/}; [[ ${f:0:11} > 20261231_12 ]] || printf '%s,' "${f:0:11}"; done)
test "$(psql_fixture -c "SELECT string_agg(version, ',' ORDER BY version) FROM db_release.migration_history WHERE result='success'")" = "${expected%,}"

printf 'PASS: 20261231_12 places of personal data per role, setting items, hidden on rejection in the same length with the title of a new document, places dropped with a changed text, owner gate, undo that stops on stored items and waiting versions and loses nothing, idempotent\n'
