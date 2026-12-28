#!/usr/bin/env bash
set -euo pipefail
image=$(awk '$1 == "image:" {print $2}' infra/database/compose.yml)
container=${1:-rag-postgres}
network=(-p 127.0.0.1:54329:5432)
settings=()
if [[ ${2:-} == --no-publish ]]; then
    network=(--network none)
    if [[ ${FIRST_ADMIN_CI:-} == required ]]; then
        settings=(-c cluster_name=local-init-disposable)
    fi
fi
docker run -d --name "$container" --shm-size 512m "${network[@]}" \
    -e POSTGRES_PASSWORD=isolated-fixture "$image" \
    -c shared_preload_libraries=timescaledb,pg_textsearch -c timezone=Asia/Seoul "${settings[@]}"
for attempt in $(seq 1 60); do
    if docker exec "$container" pg_isready -h 127.0.0.1 -U postgres; then exit 0; fi
    test "$attempt" != 60
    sleep 2
done
