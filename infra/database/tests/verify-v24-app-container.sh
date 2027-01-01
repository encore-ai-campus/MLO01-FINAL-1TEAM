#!/usr/bin/env bash
# Only the disposable DB and the target contract come from outside the image.
set -euo pipefail
container=$1 database=$2 plan=$3
app_image=${APP_REHEARSAL_V24_IMAGE:?missing APP image}
pipe_image=${PIPE_REHEARSAL_V24_IMAGE:?missing PIPE image}
[[ "$container" == db-cd-fixture-* && "$database" == rag_v21_teamdev ]]
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" = none
app_password=$(openssl rand -hex 24)
pipe_password=$(openssl rand -hex 24)
docker exec -i --user postgres "$container" psql -Xwq -U postgres -v ON_ERROR_STOP=1 -d "$database" \
    -v app="$app_password" -v pipe="$pipe_password" <<'SQL'
ALTER ROLE rag_app PASSWORD :'app';
ALTER ROLE rag_pipeline PASSWORD :'pipe';
SQL

# Check the actual image metadata against the fixture independently of source detection.
app=() pipe=()
# A DB may be prepared before rollout of the new intake code.
if grep -Fq '"acl_denied"' apps/rag_pipeline/*.py; then pipe+=(pipe-guards); fi
if [[ -f "$plan/20261209_01_review_task_update_grant.sql" ]]; then app+=(review-tasks); fi
if [[ -f "$plan/20261209_02_pipeline_job_result_select_grant.sql" ]]; then app+=(restore-results); fi
if [[ -f "$plan/20261209_03_settings.sql" ]]; then app+=(settings); pipe+=(settings); fi
if [[ -f "$plan/20261210_01_document_workflow_review.sql" ]]; then app+=(document-review); pipe+=(document-review); fi
if [[ -f "$plan/20261220_01_ingest_accepted_scope.sql" ]]; then pipe+=(ingest_accepted_scope); fi
if [[ -f "$plan/20261226_01_upload_formats.sql" ]]; then app+=(upload-formats); pipe+=(upload-formats); fi
if [[ -f "$plan/20261227_06_doc_align.sql" ]]; then pipe+=(ingest_accepted_basis); fi
metadata() {
    local image=$1 service=$2 expected=$3
    docker image inspect --format '{{json .Config.Env}}' "$image" |
        python3 -c '
import json, sys
service, features = sys.argv[1:]
variables = json.load(sys.stdin)
for name, value in (("CONTRACT", "v2.4"), ("FEATURES", features)):
    key = service + "_IMAGE_DB_" + name + "="
    if [x for x in variables if x.startswith(key)] != [key + value]:
        raise SystemExit("Unexpected image declaration: " + key)
print("Verified", service, "v2.4", features or "base")
' "$service" "$expected"
}
metadata "$app_image" APP "$(IFS=,; echo "${app[*]}")"
metadata "$pipe_image" PIPE "$(IFS=,; echo "${pipe[*]}")"

probe() {
    local image=$1 login=$2 target=$3
    docker run --rm --pull=never --network="container:$container" -i \
        -e "DATABASE_URL=postgresql://$login@127.0.0.1:5432/$database" \
        -e "RAG_DB_NAME=$database" -e "RAG_DB_CONTRACT=$target" \
        --entrypoint python "$image" -
}
app_probe() { probe "$app_image" "rag_app:$app_password" "$1"; }
pipe_probe() {
    probe "$pipe_image" "rag_pipeline:$pipe_password" "$1" <<'PY'
import asyncio
import os

import asyncpg
from rag_shared.db_contract_v24 import verify_pipeline_release


async def verify():
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=1, timeout=10) as pool:
        await verify_pipeline_release(pool)


asyncio.run(verify())
PY
}
app_probe v2.4 <infra/app/verify_database.py
pipe_probe v2.4
if output=$(app_probe v2.3 <infra/app/verify_database.py 2>&1); then exit 1; fi
grep -Fq 'Image and configured database contract differ' <<<"$output"
if output=$(pipe_probe v2.3 2>&1); then exit 1; fi
grep -Fq 'PIPE image and configured database contract differ' <<<"$output"
echo 'PASS: both images verified their DB roles and rejected the v2.3 target'
if [[ -f "$plan/20261209_03_settings.sql" ]]; then
    app_probe v2.4 <<'PY'
import asyncio
import os

import asyncpg
from rag_api.settings.snapshot import load_app_snapshot


async def verify():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10)
    try:
        snapshot = await load_app_snapshot(conn)
        assert snapshot.active_pack and snapshot.public_ojt_questions
        assert snapshot.active_packs_version > 0 and snapshot.policy_versions["pack_gate_mode"] > 0
    finally:
        await conn.close()


asyncio.run(verify())
PY
    echo 'PASS: APP loaded the settings snapshot as rag_app'
fi
