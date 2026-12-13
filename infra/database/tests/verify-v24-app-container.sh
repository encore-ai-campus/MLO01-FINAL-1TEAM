#!/usr/bin/env bash
set -euo pipefail
container=$1 database=$2 features=$3
app_image=${APP_REHEARSAL_V24_IMAGE:?missing verified APP image}
[[ "$container" == db-cd-fixture-* && "$database" == rag_v21_teamdev ]]
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" = none
app_password=$(openssl rand -hex 24)
docker exec -i --user postgres "$container" psql -Xwq -U postgres -v ON_ERROR_STOP=1 -d "$database" \
    -v app="$app_password" <<'SQL'
ALTER ROLE rag_app PASSWORD :'app';
SQL

run_probe() {
    local contract=$1
    docker run --rm --pull=never --network="container:$container" -i \
        -e "DATABASE_URL=postgresql://rag_app:$app_password@127.0.0.1:5432/$database" \
        -e "RAG_DB_NAME=$database" -e "RAG_DB_CONTRACT=$contract" \
        -e APP_IMAGE_DB_CONTRACT=v2.4 -e "APP_IMAGE_DB_FEATURES=$features" \
        --entrypoint python "$app_image" -
}
run_probe v2.4 <infra/app/verify_database.py
if output=$(run_probe v2.3 <infra/app/verify_database.py 2>&1); then
    echo 'v2.4 APP accepted a v2.3 deployment contract'
    exit 1
fi
grep -Fq 'Image and configured database contract differ' <<<"$output"
run_probe v2.4 <<'PY'
import asyncio
import os

import asyncpg
from rag_api.settings.snapshot import load_app_snapshot


async def verify():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=10)
    try:
        snapshot = await load_app_snapshot(conn)
        assert snapshot.active_pack and snapshot.public_ojt_questions
        assert snapshot.active_packs_version > 0 and snapshot.pack_gate_version > 0
    finally:
        await conn.close()


asyncio.run(verify())
PY
echo 'PASS: built v2.4 APP image checks its contract and loads settings as rag_app'
