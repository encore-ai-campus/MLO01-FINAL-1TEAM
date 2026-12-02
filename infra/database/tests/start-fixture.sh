#!/usr/bin/env bash
set -euo pipefail
image=$(awk '$1 == "image:" {print $2}' infra/database/compose.yml)
docker run -d --name rag-postgres --shm-size 512m -p 127.0.0.1:54329:5432 \
    -e POSTGRES_PASSWORD=isolated-fixture "$image" \
    -c shared_preload_libraries=timescaledb,pg_textsearch -c timezone=Asia/Seoul
for attempt in $(seq 1 60); do
    if docker exec rag-postgres pg_isready -h 127.0.0.1 -U postgres; then exit 0; fi
    test "$attempt" != 60
    sleep 2
done
