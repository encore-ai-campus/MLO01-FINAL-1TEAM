#!/usr/bin/env bash
set -euo pipefail
container=$1 database=$2
app_image=${APP_REHEARSAL_V24_IMAGE:?missing verified APP image}
pipe_image=${PIPE_REHEARSAL_V24_IMAGE:?missing verified PIPE image}
[[ "$container" == db-cd-fixture-* && "$database" == rag_v21_teamdev ]]
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" = none
app_password=$(openssl rand -hex 24)
pipe_password=$(openssl rand -hex 24)
docker exec -i --user postgres "$container" psql -Xwq -U postgres -v ON_ERROR_STOP=1 -d "$database" \
    -v app="$app_password" -v pipe="$pipe_password" <<'SQL'
ALTER ROLE rag_app PASSWORD :'app';
ALTER ROLE rag_pipeline PASSWORD :'pipe';
SQL

run_probe() {
    local role=$1 password=$2 contract=$3 image_name=$4
    docker run --rm --pull=never --network="container:$container" -i \
        -e "DATABASE_URL=postgresql://$role:$password@127.0.0.1:5432/$database" \
        -e "RAG_DB_NAME=$database" -e "RAG_DB_CONTRACT=$contract" \
        --entrypoint python "$image_name" -
}
run_probe rag_app "$app_password" v2.4 "$app_image" <infra/app/verify_database.py
if output=$(run_probe rag_app "$app_password" v2.3 "$app_image" <infra/app/verify_database.py 2>&1); then
    echo 'v2.4 APP accepted a v2.3 deployment contract'
    exit 1
fi
grep -Fq 'Image and configured database contract differ' <<<"$output"
run_probe rag_pipeline "$pipe_password" v2.4 "$pipe_image" <<'PY'
import asyncio
import os
import asyncpg
from rag_shared.db_contract_v24 import verify_pipeline_release

async def verify():
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=1) as pool:
        await verify_pipeline_release(pool)

asyncio.run(verify())
PY
echo 'PASS: built v2.4 APP and PIPE images use the scoped service roles'
