#!/usr/bin/env bash
set -euo pipefail
sudo hostname db01
sudo install -d -m 0700 /opt/database
bash infra/database/tests/start-fixture.sh
db() { docker exec -i --user postgres rag-postgres psql -X -U postgres -v ON_ERROR_STOP=1 "$@"; }
db -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE ci_unprivileged LOGIN;
CREATE DATABASE rag_dev;
CREATE DATABASE rag_v21_ci;
CREATE DATABASE rag_v21_seed_ci;
CREATE DATABASE rag_legacy_restore;
SQL

# Check the seed-only cutover path in the disposable runner before adding
# business data for the broader migration rehearsal.
db -d rag_dev <db/legacy/init-v1.12.sql
sudo bash infra/database/prepare-v2.1-development.sh --check
if sudo bash infra/database/prepare-v2.1-development.sh --create-dev; then exit 1; fi
test "$(db -d postgres -Atc "SELECT count(*) FROM pg_database WHERE datname='rag_v21_teamdev'")" = 0
# This container belongs to the disposable runner. Make the named rules that a
# live administrator would need to approve available only in this fixture.
hba=$(db -d postgres -Atc 'SHOW hba_file')
docker exec -i --user postgres rag-postgres sh -c 'cat >> "$1"' sh "$hba" <<'HBA'
host rag_v21_teamdev rag_app 192.168.0.158/32 scram-sha-256
host rag_v21_teamdev rag_pipeline 192.168.0.157/32 scram-sha-256
HBA
db -d postgres -c 'SELECT pg_reload_conf()'
sudo bash infra/database/prepare-v2.1-development.sh --create-dev
test "$(db -d rag_v21_teamdev -Atc 'SELECT count(*) FROM user_account')" = 0
test "$(db -d rag_dev -Atc "SELECT (to_regclass('public.users') IS NOT NULL AND to_regclass('public.user_account') IS NULL)")" = t
if sudo bash infra/database/prepare-v2.1-development.sh --create-dev; then exit 1; fi
sudo bash <<'BASH'
set -euo pipefail
umask 077
backup=$(mktemp -d /opt/database/v21-source-backup.XXXXXXXX)
docker inspect -f '{{.Image}} {{.State.Status}}' rag-postgres >"$backup/container.txt"
read -r image state <"$backup/container.txt"
docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$image" >"$backup/image-digests.txt"
docker exec --user postgres rag-postgres pg_dump -U postgres -Fc rag_dev >"$backup/rag_dev.dump"
(cd "$backup" && sha256sum rag_dev.dump >rag_dev.dump.sha256)
bash infra/database/restore-v1.12-backup.sh "$backup" --verify-seeds | tee "$backup/ci-seed-rehearsal.txt"
grep -Fxq 'ontology_document_links|23' "$backup/ci-seed-rehearsal.txt"
grep -Fq 'PASS: protected-source seed comparison, isolated target role policy, and read-only live-role inventory' "$backup/ci-seed-rehearsal.txt"
grep -Fq 'rag_pipeline' "$backup"/restore-test.*/live-role-audit.txt
test -z "$(docker ps -aq --filter label=org.officemanlab.purpose=database-restore-verification)"
BASH

db -d rag_legacy_restore <db/legacy/init-v1.12.sql
db -d rag_v21_seed_ci <db/init.sql
if db -d rag_dev <infra/database/verify-v1.12-seed-transition.sql; then exit 1; fi
db -d rag_v21_seed_ci -qAt <infra/database/verify-v1.12-seed-transition.sql > /tmp/v21-seed-check.txt
grep -Fxq 'departments|10' /tmp/v21-seed-check.txt
grep -Fxq 'concepts|13' /tmp/v21-seed-check.txt
grep -Fxq 'ontology_document_links|23' /tmp/v21-seed-check.txt
db -d rag_v21_seed_ci -c "UPDATE ontology_concept SET related_doc_ids=ARRAY['IT-HR-005'] WHERE concept_id='CON-HR-002B'"
if db -d rag_v21_seed_ci <infra/database/verify-v1.12-seed-transition.sql; then exit 1; fi
db -d rag_v21_seed_ci -c "UPDATE ontology_concept SET related_doc_ids=ARRAY['IT-HR-007'] WHERE concept_id='CON-HR-002B'"
db -d rag_v21_seed_ci <infra/database/verify-v1.12-seed-transition.sql
db -d postgres -c 'DROP DATABASE rag_legacy_restore' -c 'CREATE DATABASE rag_legacy_restore'
echo 'PASS: seed-only cutover preserves approved ontology links and their access split'

# rag_dev is disposable here. Production initialization of this name is blocked.
db -d rag_dev <<'SQL'
INSERT INTO departments(dept_code,default_name,layer_group)
VALUES ('CI-TEAM','Fixture department','business');
INSERT INTO users(user_id,email,name,requested_dept_code,dept_code,status)
VALUES ('00000000-0000-0000-0000-000000000001','approver@example.invalid','Fixture approver','CI-TEAM','CI-TEAM','ACTIVE'),
       ('00000000-0000-0000-0000-000000000002','member@example.invalid','Fixture member','HR','HR','REVISION_REQ');
UPDATE users SET approved_by='00000000-0000-0000-0000-000000000001'
WHERE user_id='00000000-0000-0000-0000-000000000002';
INSERT INTO auth_audit_logs(actor_user_id,target_user_id,action,created_at)
VALUES ('00000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-000000000002',
        'SIGNUP_REV_REQ','2027-01-01 08:59:59');
INSERT INTO documents(doc_id,title,doc_type,dept_owner,allowed_depts,updated_at)
VALUES ('CI-PUBLIC','Fixture','official_policy','COMMON',ARRAY['PUBLIC'],'2026-11-01 09:00'),
       ('CI-DEPT','Fixture','ojt_guide','HR',ARRAY['HR'],'2026-11-02 09:00');
INSERT INTO document_versions(doc_id,version_tag,raw_markdown,content_hash)
SELECT doc_id,'v1.0','synthetic CI body','fixture' FROM documents;
INSERT INTO chunks(chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding)
SELECT doc_id||'::c1',doc_id,version_id,1,'section','synthetic',to_tsvector('simple','synthetic'),
       array_fill(0.25::real,ARRAY[1024])::halfvec FROM document_versions;
UPDATE documents d SET current_version_id=v.version_id FROM document_versions v WHERE v.doc_id=d.doc_id;
INSERT INTO ontology_concepts(concept_id,canonical_term,dept_owner,description,related_doc_ids)
VALUES ('CI-ONTO','Fixture concept','HR','synthetic',ARRAY['CI-DEPT']);
INSERT INTO answer_feedbacks(user_id,dept_code,query_text,feedback_type,cited_chunk_ids,created_at)
VALUES ('00000000-0000-0000-0000-000000000002','HR','synthetic','like',ARRAY['CI-DEPT::c1'],'2027-01-01 09:00:00');
SQL
sudo bash infra/database/deploy-schema.sh --check
if sudo bash infra/database/deploy-schema.sh --apply rag_dev; then exit 1; fi
fixture_backup=$(mktemp -d)
docker exec --user postgres rag-postgres pg_dump -U postgres -Fc rag_dev >"$fixture_backup/legacy.dump"
(cd "$fixture_backup" && sha256sum legacy.dump > legacy.sha256 && sha256sum -c legacy.sha256)
db -d rag_legacy_restore -c 'CREATE EXTENSION IF NOT EXISTS timescaledb' -c 'SELECT timescaledb_pre_restore()'
docker exec -i --user postgres rag-postgres pg_restore -U postgres -d rag_legacy_restore \
    --exit-on-error --single-transaction <"$fixture_backup/legacy.dump"
db -d rag_legacy_restore -c 'SELECT timescaledb_post_restore()'
test "$(db -d rag_legacy_restore -Atc 'SELECT count(*) FROM documents')" = 2
if db -d rag_dev <infra/database/profile-v1.12-restore.sql; then exit 1; fi
db -d rag_legacy_restore -qAt <infra/database/profile-v1.12-restore.sql >"$fixture_backup/source-profile.txt"
grep -Fxq 'department_acl_requiring_grade_review|1' "$fixture_backup/source-profile.txt"
grep -Fxq 'broken_current_version_references|0' "$fixture_backup/source-profile.txt"
grep -Fxq 'feedback_entries|1' "$fixture_backup/source-profile.txt"
grep -Fxq 'feedback_entries_with_unknown_chunks|0' "$fixture_backup/source-profile.txt"
echo 'PASS: aggregate migration profile is restricted to the restored database'

# Exercise the same operator tool with the DB01-style bundle on this runner.
db -d rag_dev -c 'CREATE EXTENSION IF NOT EXISTS timescaledb'
sudo bash <<'BASH'
set -euo pipefail
umask 077
backup=$(mktemp -d /opt/database/v21-source-backup.XXXXXXXX)
docker inspect -f '{{.Image}} {{.State.Status}}' rag-postgres >"$backup/container.txt"
read -r image state <"$backup/container.txt"
docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$image" >"$backup/image-digests.txt"
docker exec --user postgres rag-postgres pg_dump -U postgres -Fc rag_dev >"$backup/rag_dev.dump"
(cd "$backup" && sha256sum rag_dev.dump >rag_dev.dump.sha256)
cp "$backup/rag_dev.dump.sha256" "$backup/checksum.original"
printf '%064d  rag_dev.dump\n' 0 >"$backup/rag_dev.dump.sha256"
if bash infra/database/restore-v1.12-backup.sh "$backup"; then exit 1; fi
mv "$backup/checksum.original" "$backup/rag_dev.dump.sha256"
cp "$backup/image-digests.txt" "$backup/digests.original"
printf 'unexpected-digest\n' >"$backup/image-digests.txt"
if bash infra/database/restore-v1.12-backup.sh "$backup"; then exit 1; fi
mv "$backup/digests.original" "$backup/image-digests.txt"
test -z "$(find "$backup" -maxdepth 1 -name 'restore-test.*' -print -quit)"

bash infra/database/restore-v1.12-backup.sh "$backup" | tee "$backup/ci-restore.txt"
grep -Fxq 'feedback_entries|1' "$backup/ci-restore.txt"
test -z "$(docker ps -aq --filter label=org.officemanlab.purpose=database-restore-verification)"
echo 'PASS: operator restore rejected bad archive checksum and image digest, then restored and cleaned up'
BASH

# This applies schema, ACLs and assertions atomically and tests its own empty-db backup.
sudo bash infra/database/deploy-schema.sh --check rag_v21_ci
db -d postgres -c 'GRANT rag_pipeline TO ci_unprivileged'
if sudo bash infra/database/deploy-schema.sh --apply rag_v21_ci; then exit 1; fi
test "$(db -d rag_v21_ci -Atc "SELECT to_regclass('public.document') IS NULL")" = t
db -d postgres -c 'REVOKE rag_pipeline FROM ci_unprivileged'
sudo bash infra/database/deploy-schema.sh --apply rag_v21_ci
test "$(db -d postgres -Atc "SELECT NOT has_database_privilege('ci_unprivileged','rag_v21_ci','CONNECT,TEMP')")" = t
test "$(db -d postgres -Atc "SELECT has_database_privilege('rag_admin','rag_v21_ci','CONNECT') AND has_database_privilege('rag_monitor','rag_v21_ci','CONNECT')")" = t
if db -d rag_dev <infra/database/reconcile-v1.12-shadow.sql; then exit 1; fi
{
    sed '/^ROLLBACK;$/d' infra/database/tests/rehearse-migration.sql
    cat infra/database/reconcile-v1.12-shadow.sql
    printf "UPDATE public.document SET title='Intentional fixture mismatch' WHERE doc_id='CI-PUBLIC';\n"
    cat infra/database/reconcile-v1.12-shadow.sql
    printf 'ROLLBACK;\n'
} | db -d rag_v21_ci -qAt >"$fixture_backup/reconciliation.txt"
for table in audit chunks documents feedback users versions; do
    grep -Fxq "${table}_missing|0" "$fixture_backup/reconciliation.txt"
    grep -Fxq "${table}_changed|0" "$fixture_backup/reconciliation.txt"
done
grep -Fxq 'documents_changed|1' "$fixture_backup/reconciliation.txt"
grep -Fxq 'feedback_cited_versions_changed|0' "$fixture_backup/reconciliation.txt"
echo 'PASS: reconciliation detects value drift even when row counts match'
test "$(db -d rag_v21_ci -Atc 'SELECT count(*) FROM document')" = 0
test "$(db -d rag_v21_ci -Atc 'SELECT count(*) FROM user_account')" = 0
test "$(db -d rag_v21_ci -Atc 'SELECT count(*) FROM answer_feedback')" = 0
test "$(db -d rag_dev -Atc 'SELECT count(*) FROM documents')" = 2
echo 'PASS: backup checksum, restore, all eight synthetic v1.12 table mappings and rollback'

db -d rag_v21_ci <<'SQL'
SET ROLE rag_pipeline;
SELECT dept_code, is_active FROM department;
INSERT INTO document_ingest_queue(doc_lineage_key,source_type,object_uri,file_hash)
VALUES ('fixture','benchmark','fixture/sample','test');
INSERT INTO auth_audit_log(action) VALUES ('doc_upload');
UPDATE document_ingest_queue SET process_status='processing' WHERE doc_lineage_key='fixture';
RESET ROLE;
SET ROLE rag_app;
SELECT process_status FROM document_ingest_queue WHERE doc_lineage_key='fixture';
INSERT INTO auth_audit_log(action) VALUES ('doc_view');
RESET ROLE;
SET ROLE rag_batch;
SELECT count(*) FROM document_ingest_queue;
VACUUM (ANALYZE) document_ingest_queue;
RESET ROLE;
SQL
deny() {
    local role=$1 statement=$2
    if db -d rag_v21_ci -v VERBOSITY=verbose -c "SET ROLE $role; $statement" >"$fixture_backup/deny.log" 2>&1; then
        echo "Unexpected permission for $role" >&2; exit 1
    fi
    grep -q '42501' "$fixture_backup/deny.log"
}
deny rag_pipeline "INSERT INTO auth_audit_log(action) VALUES ('login')"
deny rag_pipeline "UPDATE document SET dept_owner='COMMON'"
deny rag_pipeline 'DELETE FROM chunk'
deny rag_pipeline 'SELECT password_hash FROM user_account'
deny rag_pipeline 'SELECT ad_group_name FROM department'
deny rag_pipeline 'UPDATE department SET is_active=false'
deny rag_app "INSERT INTO document_ingest_queue(doc_lineage_key,source_type,object_uri,file_hash) VALUES ('x','benchmark','x','x')"
deny rag_app "INSERT INTO auth_audit_log(action) VALUES ('doc_upload')"
deny rag_batch 'DELETE FROM document'
deny rag_batch 'TRUNCATE document_ingest_queue'
test "$(db -d rag_v21_ci -Atc "SELECT string_agg(action,',' ORDER BY action) FROM auth_audit_log")" = 'doc_upload,doc_view'
echo 'PASS: service-role allow/deny and audit action policy'
