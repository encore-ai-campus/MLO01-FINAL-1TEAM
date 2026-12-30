#!/usr/bin/env bash
# One disposable hosted runner. Keep the image tags and Dockerfiles under test.
set -euo pipefail

app=$(python3 -I apps/rag_shared/image_db.py APP)
pipe=$(python3 -I apps/rag_shared/image_db.py PIPE)
pg=$(awk '$1 == "image:" {sub(/\r$/, "", $2); print $2}' infra/database/compose.yml)
[[ $pg =~ ^[^[:space:]]+@sha256:[0-9a-f]{64}$ ]]

timed() {
    local target=$1 rc=0
    shift
    SECONDS=0
    "$@" || rc=$?
    printf 'Rehearsal image %s: %ds, exit %d\n' "$target" "$SECONDS" "$rc"
    return "$rc"
}

# Start the exact pinned PG pull while BuildKit resolves the two build graphs.
timed postgres docker pull "$pg" &
pg_pid=$!
timed APP docker build --build-arg "DB_FEATURES=$app" -f infra/app/Dockerfile -t rag-api:ci . &
app_pid=$!
timed PIPE docker build --build-arg "DB_FEATURES=$pipe" -f infra/pipeline/Dockerfile -t upmutok-pipe:db-ci . &
pipe_pid=$!
rc=0
for pid in "$pg_pid" "$app_pid" "$pipe_pid"; do
    wait "$pid" || rc=$?
done
exit "$rc"
